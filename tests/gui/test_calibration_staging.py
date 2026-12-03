import json

import pandas as pd
import pytest

from optical_trap_gui import cli
from optical_trap_gui.core import CalibrationMissing, StagingError, StagingImport

from .synthetic_import import make_legacy, make_raw, write_cal


@pytest.fixture
def raw(tmp_path):
    return make_raw(tmp_path / "raw_session")


@pytest.fixture
def imp(db, raw):
    return StagingImport.scan(db, raw, "2026-11-19", import_id="c1")


K = "Bead_2/cal100mw"


def approve_commit(imp, keys=(K,)):
    for k in keys:
        imp.preview(k)
        imp.process(k)
        imp.approve(k)
    return imp.commit()


def test_process_writes_fit_and_figure_but_not_the_store(db, imp):
    imp.preview(K)
    assert imp.preview(K)["figure_path"] is None
    it = imp.process(K)
    p = it["payload"]
    assert p["kind"] == "raw_calibration" and p["cal_flag"] == "" and "fc = " in p["caption"]
    pdir = imp.dir / p["dir"]
    assert {f.name for f in pdir.iterdir()} == {"fit_record.json", "psd.parquet", "psd_fit.png"}
    assert (pdir / "psd_fit.png").read_bytes()[:4] == b"\x89PNG"
    assert db.list_sessions() == []
    assert imp.preview(K)["figure_path"] == str(pdir / "psd_fit.png")


def test_plot_does_not_change_status(imp, tmp_path):
    path = imp.plot(K)
    assert path.is_file() and imp.item(K)["status"] == "pending"
    out = imp.plot(K, tmp_path / "copy.png")
    assert out.read_bytes() == path.read_bytes()
    with pytest.raises(StagingError, match="not a calibration"):
        imp.plot("Bead_2/tether1_target")


def test_commit_stores_versioned_record_with_figure(db, imp):
    res = approve_commit(imp)
    assert res["calibration_versions"] == {K: "v001"}
    s = db.session("2026-11-19")
    rec = s.active_calibration("Bead_2")
    assert rec["cal_version"] == "v001" and rec["source"] == "raw_fit" and rec["approved_item"] == K
    fig = s.calibration_figure("Bead_2")
    assert fig == s.dir / "calibration" / "figures" / "Bead_2_v001.png" and fig.read_bytes()[:4] == b"\x89PNG"
    assert (s.dir / rec["psd_rel"]).is_file() and "k/mW = " in rec["figure_caption"]
    assert db.catalog_query("select bead, cal_version, figure_rel, is_active from calibrations") == [
        {"bead": "Bead_2", "cal_version": "v001", "figure_rel": "calibration/figures/Bead_2_v001.png", "is_active": 1}]


def test_second_fit_is_a_new_version_and_v001_is_untouched(db, raw, imp):
    approve_commit(imp)
    s = db.session("2026-11-19")
    v1_fig = s.calibration_figure("Bead_2", "v001").read_bytes()
    v1 = s.active_calibration("Bead_2")
    again = StagingImport.scan(db, raw, "2026-11-19", import_id="c2", cal_settings={"max_rms_log10": 0.01})
    res = approve_commit(again)
    assert res["calibration_versions"] == {K: "v002"}
    assert s.calibration_versions("Bead_2") == ["v001", "v002"]
    assert s.active_calibration("Bead_2")["cal_version"] == "v002"
    assert "fit residual" in s.active_calibration("Bead_2")["cal_flag"]
    assert s.calibration_figure("Bead_2", "v001").read_bytes() == v1_fig
    old = s.read_calibration().set_index("cal_version").loc["v001"]
    assert old["k_pn_nm_clean"] == v1["k_pn_nm_clean"] and old["cal_flag"] == v1["cal_flag"]


def test_flagged_calibration_can_be_approved_and_keeps_its_flag(db, tmp_path):
    raw = tmp_path / "raw"
    write_cal(raw / "Bead_4", n=8192, seed=10, sentinels=2)
    imp = StagingImport.scan(db, raw, "s2")
    k = "Bead_4/cal100mw"
    imp.preview(k)
    assert imp.process(k)["payload"]["cal_flag"].startswith("2 sentinel")
    imp.approve(k)
    assert "approved with calibration flag: 2 sentinel" in imp.history(k)[-1]["detail"]
    imp.commit()
    assert db.session("s2").active_calibration("Bead_4")["cal_flag"].startswith("2 sentinel")


def test_own_calibration_only_no_fallback(db, raw, imp, tmp_path):
    approve_commit(imp)
    s = db.session("2026-11-19")
    with pytest.raises(CalibrationMissing, match="never borrowed"):
        s.active_calibration("Bead_1")  # Bead_1 was not approved; Bead_2's record must not be offered
    other = tmp_path / "other"
    write_cal(other / "Bead_2", n=8192, seed=5, fc=45.0, k=0.009)
    imp2 = StagingImport.scan(db, other, "2026-12-02")
    approve_commit(imp2)
    a = db.session("2026-11-19").active_calibration("Bead_2")
    b = db.session("2026-12-02").active_calibration("Bead_2")
    assert a["session"] == "2026-11-19" and b["session"] == "2026-12-02"
    assert a["k_pn_nm_clean"] != b["k_pn_nm_clean"] and a["file_sha256"] != b["file_sha256"]


def test_failed_fit_cannot_be_committed(db, tmp_path):
    from .synthetic_import import CAL, write_run

    raw = tmp_path / "raw"
    write_run(raw / "Bead_5", "cal100mw", CAL)  # 30 rows: too short for 64 PSD blocks
    imp = StagingImport.scan(db, raw, "s3")
    k = "Bead_5/cal100mw"
    imp.preview(k)
    p = imp.process(k)["payload"]
    assert p["kind"] == "none" and "PSD fit failed" in p["detail"]
    imp.approve(k)
    with pytest.raises(StagingError, match="no calibration to commit"):
        imp.commit()
    with pytest.raises(StagingError, match="PSD fit failed"):
        StagingImport(db, imp.import_id).plot(k)


def test_legacy_row_is_v001_with_a_refit_figure_and_is_not_replaced(db, raw, tmp_path):
    legacy = make_legacy(tmp_path / "legacy")
    imp = StagingImport.scan(db, raw, "2026-11-19", legacy_root=legacy)
    it = imp.preview(K)
    it = imp.process(K)
    assert it["payload"]["kind"] == "legacy_calibration" and it["payload"]["cal_flag"] == "B2_cal_refit"
    imp.approve(K)
    imp.commit()
    s = db.session("2026-11-19")
    v1 = s.active_calibration("Bead_2")
    assert v1["cal_version"] == "v001" and v1["cal_flag"] == "B2_cal_refit" and v1["source"] == "legacy_import"
    assert v1["refit_fc_clean_hz"] > 0 and s.calibration_figure("Bead_2").is_file()
    assert v1["figure_caption"].startswith("Imported values; figure is a raw refit")
    raw_imp = StagingImport.scan(db, raw, "2026-11-19", import_id="refit")
    approve_commit(raw_imp)
    cals = s.read_calibration().set_index("cal_version")
    assert cals.loc["v001", "cal_flag"] == "B2_cal_refit" and cals.loc["v002", "source"] == "raw_fit"


def test_pr47_staging_and_inventory_names_are_read_as_aliases(db, raw, imp):
    path = imp.dir / "staging.json"
    data = json.loads(path.read_text())
    for it in data["items"]:
        it.pop("suggested_subtype", None)
        it.pop("run_subtype", None)
        if it["suggested_type"] == "tether_formation":
            it["suggested_type"] = "step_voltage"
        elif it["suggested_type"] == "puppet":
            it["suggested_type"] = it.get("suggested_subtype") or ("constant" if "constant" in it["run"] else "dynamic")
    path.write_text(json.dumps(data))
    old = StagingImport(db, "c1")
    by = {i["id"]: i for i in old.items()}
    assert by["Bead_2/tether1_target"]["suggested_type"] == "tether_formation"
    assert (by["Bead_2/tether2_ppt_constant"]["suggested_type"], by["Bead_2/tether2_ppt_constant"]["suggested_subtype"]) == (
        "puppet", "constant")
    s = db.add_session("legacy_names", raw, files=["Bead_2/tether1_target.dat"])
    from optical_trap_gui.core.store import write_parquet

    write_parquet(pd.DataFrame({"session": ["legacy_names"] * 3, "kind": ["run"] * 3, "bead": ["Bead_2"] * 3,
                                "tether": ["tether1"] * 3, "run": ["a", "b", "c"],
                                "run_type": ["step_voltage", "dynamic", "constant"], "commanded_rate": [None, 100.0, None],
                                "dat_rel": ["x"] * 3, "flags": [""] * 3, "import_id": ["old"] * 3}), s.inventory_path)
    inv = s.read_inventory().set_index("run")
    assert inv["run_type"].tolist() == ["tether_formation", "puppet", "puppet"]
    assert inv["run_subtype"].tolist() == [None, "dynamic", "constant"]
    db.rebuild_catalog()
    assert db.catalog_query("select run_type, run_subtype from inventory where session='legacy_names' order by run") == [
        {"run_type": "tether_formation", "run_subtype": None}, {"run_type": "puppet", "run_subtype": "dynamic"},
        {"run_type": "puppet", "run_subtype": "constant"}]


def test_cli_preview_plot_process_and_calibration_show(raw, tmp_path, capsys):
    base = ["--db", str(tmp_path / "db")]
    assert cli.main(base + ["scan", "--create-db", "--raw-dir", str(raw), "--session", "s9", "--import-id", "x",
                            "--cal-setting", "max_rms_log10=0.3"]) == 0
    capsys.readouterr()
    assert cli.main(base + ["preview", "x", K, "--plot", "--plot-dir", str(tmp_path / "pngs")]) == 0
    out = capsys.readouterr().out
    png = tmp_path / "pngs" / "Bead_2__cal100mw_psd_fit.png"
    assert f"figure: {png}" in out and png.is_file()
    assert cli.main(base + ["process", "x", K]) == 0
    out = capsys.readouterr().out
    assert "fc = " in out and "figure: " in out
    assert cli.main(base + ["approve", "x", K]) == 0
    assert cli.main(base + ["commit", "x"]) == 0
    capsys.readouterr()
    assert cli.main(base + ["calibration", "--session", "s9", "--bead", "Bead_2", "--plot-out", str(tmp_path / "a.png")]) == 0
    out = capsys.readouterr().out
    assert "v001" in out and (tmp_path / "a.png").is_file()
    assert cli.main(base + ["calibration", "--session", "s9", "--bead", "Bead_7"]) == 2
    assert "never borrowed" in capsys.readouterr().err
    assert cli.main(base + ["label-type", "x", "Bead_2/tether1_mystery", "puppet", "--subtype", "constant"]) == 0
    assert "puppet/constant" in capsys.readouterr().out
    from optical_trap_gui.core import Database

    assert StagingImport(Database.open(tmp_path / "db"), "x").cal_settings.max_rms_log10 == 0.3
