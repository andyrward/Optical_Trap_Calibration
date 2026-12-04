"""Raw processing through staging: process writes only staging, commit writes immutable versions, calibration rules."""

import hashlib
import json
import warnings

import pandas as pd
import pytest

from optical_trap_gui import cli
from optical_trap_gui.core import CalibrationMissing, StagingError, StagingImport
from optical_trap_gui.core import store as store_mod

from . import synthetic_processing as sp
from .synthetic_import import write_cal

S1, S2 = "2026-01-05", "2026-01-06"
DYN, CONST, TF = "Bead_2/tether1_ppt_1000", "Bead_2/tether1_ppt_constant_8pN", "Bead_2/tether1_target"


@pytest.fixture
def raw(tmp_path):
    root = tmp_path / "raw_s1"
    sp.puppet_dynamic(root / "Bead_2")
    sp.puppet_constant(root / "Bead_2")
    sp.tether_formation(root / "Bead_2")
    sp.puppet_dynamic(root / "Bead_3", seed=9)
    return root


def calibrated_session(db, raw, label=S1, bead="Bead_2", **kw):
    """Register the session and give ``bead`` its own accepted calibration (as a committed calibration would)."""
    sess = db.session(label) if label in db.list_sessions() else db.add_session(label, raw, files=[])
    sess.add_calibration_version(sp.calibration_record(label, bead, **kw))
    return sess


def stage(db, raw, label=S1, import_id="p1", items=(DYN,), **kw):
    imp = StagingImport.scan(db, raw, label, import_id=import_id, **kw)
    for k in items:
        imp.preview(k)
        imp.process(k)
        imp.approve(k)
    return imp


def tree_digest(path):
    return {p.relative_to(path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(path.rglob("*")) if p.is_file()}


def test_process_builds_payload_in_staging_only(db, raw):
    sess = calibrated_session(db, raw)
    before = (db.catalog_digest(), sess.processing_versions(), tree_digest(db.root / "sessions"))
    imp = StagingImport.scan(db, raw, S1, import_id="p1")
    imp.preview(DYN)
    it = imp.process(DYN)
    p = it["payload"]
    assert it["status"] == "processed" and p["kind"] == "raw_run"
    assert p["rows"]["cycles"] == 4 and p["n_events"] == 3 and p["calibration"]["cal_version"] == "v001"
    assert p["settings"]["det_min_extension_nm"] is None and p["settings"]["lr_dF_pn"] == 2.0
    assert set(p["sources"]) == {"Bead_2/tether1_ppt_1000.dat", "Bead_2/tether1_ppt_1000_Voltage.dat",
                                 "Bead_2/tether1_ppt_1000_params.dat"}
    assert {f.name for f in (imp.dir / p["dir"]).iterdir()} == {"fe.parquet", "cycles.parquet", "meta.parquet", "meta.json"}
    assert (db.catalog_digest(), sess.processing_versions(), tree_digest(db.root / "sessions")) == before


def test_commit_writes_version_with_settings_and_calibration(db, raw):
    calibrated_session(db, raw)
    imp = stage(db, raw, items=(DYN, TF))
    res = imp.commit()
    assert res["version"] == "v001"
    s = db.session(S1)
    info = s.processing_info("v001")
    prm = info["parameters"]
    assert prm["source"] == "raw_processing" and prm["recomputed"] is True
    assert prm["calibration"]["Bead_2"]["cal_version"] == "v001" and prm["settings"]["det_drop_pn"] == 1.5
    assert sorted(prm["runs_added"]) == [DYN, TF] and len(prm["source_sha256"]) == 6
    names = {t["name"] for t in info["tables"]}
    assert names == {"cycles", "runs_meta", "rupture_table", "run_summary", "constant_lifetimes",
                     "fe/Bead_2_tether1_ppt_1000", "fe/Bead_2_tether1_target"}
    assert len(s.read_table("constant_lifetimes")) == 0  # no constant-force run in this commit
    assert prm["lifetime_policy"]["lifetime"].startswith("event time minus hold start")
    fe = s.read_table("fe/Bead_2_tether1_ppt_1000")
    assert len(fe) == 4 * (1500 + 200 + 300 + 1400 + 400 + 300) + 1500  # every raw frame of the synthetic run
    assert (fe["session"] == S1).all() and (fe["cal_flag"] == "").all()
    cyc = s.read_table("cycles")
    assert len(cyc) == 4 and cyc["event"].sum() == 3 and (cyc["session"] == S1).all()
    assert len(s.read_table("rupture_table")) == 4 and len(s.read_table("run_summary")) == 1
    inv = s.read_inventory()
    assert set(inv["run"]) == {"tether1_ppt_1000", "tether1_target"}


def test_missing_calibration_is_never_borrowed(db, raw, tmp_path):
    # no session in the store yet
    imp = StagingImport.scan(db, raw, S1, import_id="p0")
    imp.preview(DYN)
    with pytest.raises(CalibrationMissing, match="not in the store yet"):
        imp.process(DYN)
    # Bead_2 calibrated in S1 does not help Bead_3 in S1
    calibrated_session(db, raw)
    imp = StagingImport.scan(db, raw, S1, import_id="p1")
    imp.preview("Bead_3/tether1_ppt_1000")
    with pytest.raises(CalibrationMissing, match="never borrowed"):
        imp.process("Bead_3/tether1_ppt_1000")
    # the same bead name calibrated in another session does not help either
    raw2 = tmp_path / "raw_s2"
    sp.puppet_dynamic(raw2 / "Bead_2", seed=11)
    db.add_session(S2, raw2, files=[])
    imp2 = StagingImport.scan(db, raw2, S2, import_id="p2")
    imp2.preview(DYN)
    with pytest.raises(CalibrationMissing, match="never borrowed"):
        imp2.process(DYN)
    assert imp2.item(DYN)["status"] == "viewed" and imp2.item(DYN)["payload"] is None


def test_two_sessions_with_bead_2_never_share_keys(db, raw, tmp_path):
    calibrated_session(db, raw)
    stage(db, raw).commit()
    raw2 = tmp_path / "raw_s2"
    sp.puppet_dynamic(raw2 / "Bead_2", seed=11)
    calibrated_session(db, raw2, label=S2, k_per_mw=1.1e-4, cal_flag="flagged in S2")
    stage(db, raw2, label=S2, import_id="p2").commit()
    a, b = db.session(S1).read_table("cycles"), db.session(S2).read_table("cycles")
    ka = set(zip(a.session, a.bead, a.tether, a.run, a.cycle))
    kb = set(zip(b.session, b.bead, b.tether, b.run, b.cycle))
    assert ka and kb and not (ka & kb)
    assert (a["cal_flag"].fillna("") == "").all() and (b["cal_flag"] == "flagged in S2").all()
    assert (a["k_per_mw"] == sp.K_PER_MW).all() and (b["k_per_mw"] == 1.1e-4).all()
    fe_b = db.session(S2).read_table("fe/Bead_2_tether1_ppt_1000")
    assert (fe_b["cal_flag"] == "flagged in S2").all() and (fe_b["k_per_mw_track1"] == 1.1e-4).all()


def test_new_calibration_then_reprocess_writes_v002_and_leaves_v001(db, raw):
    sess = calibrated_session(db, raw)
    stage(db, raw).commit()
    v1 = tree_digest(sess.processing_dir / "v001")
    calibrated_session(db, raw, k_per_mw=1.2e-4)  # Bead_2 calibration v002
    imp = stage(db, raw, import_id="p2")
    assert imp.item(DYN)["payload"]["calibration"]["cal_version"] == "v002"
    assert imp.commit()["version"] == "v002"
    assert tree_digest(sess.processing_dir / "v001") == v1 and sess.verify_processing_version("v001")
    info = sess.processing_info("v002")
    assert info["parameters"]["runs_replaced"] == [DYN] and info["parameters"]["carried_forward_from"] == "v001"
    cyc = sess.read_table("cycles")
    assert len(cyc) == 4 and (cyc["k_per_mw"] == 1.2e-4).all()  # replaced, not duplicated
    assert (sess.read_table("cycles", "v001")["k_per_mw"] == sp.K_PER_MW).all()
    assert len(sess.read_inventory()) == 1


def test_calibration_change_after_processing_blocks_commit(db, raw):
    calibrated_session(db, raw)
    imp = stage(db, raw)
    calibrated_session(db, raw, k_per_mw=1.2e-4)
    with pytest.raises(StagingError, match="Process it again"):
        imp.commit()
    imp.process(DYN)
    assert imp.commit()["version"] == "v001"


def test_flagged_calibration_is_processed_and_flag_follows_rows(db, raw):
    calibrated_session(db, raw, cal_flag="B2 refit after 2 sentinel frames")
    imp = stage(db, raw)
    assert imp.item(DYN)["payload"]["cal_flag"] == "B2 refit after 2 sentinel frames"
    imp.commit()
    s = db.session(S1)
    assert (s.read_table("fe/Bead_2_tether1_ppt_1000")["cal_flag"] == "B2 refit after 2 sentinel frames").all()
    assert (s.read_table("cycles")["cal_flag"] == "B2 refit after 2 sentinel frames").all()
    assert (s.read_table("rupture_table")["cal_flag"] == "B2 refit after 2 sentinel frames").all()


def test_constant_run_records_template_runs(db, raw):
    calibrated_session(db, raw)
    imp = stage(db, raw, items=(CONST,))
    p = imp.item(CONST)["payload"]
    # tether1_ppt_1000 sorts before tether1_ppt_constant_8pN in the 9NT order, so its templates are pooled
    assert p["template_runs"] == [DYN] and "Bead_2/tether1_ppt_1000.dat" in p["sources"]
    imp.commit()
    prm = db.session(S1).processing_info()["parameters"]
    assert prm["template_runs"] == {CONST: [DYN]}


def test_constant_lifetimes_table_is_versioned_and_rebuilt(db, raw):
    """Ruptured holds only; carried forward by rebuilding from the full cycle table when another run is added."""
    calibrated_session(db, raw)
    stage(db, raw, items=(CONST,)).commit()
    s = db.session(S1)
    lt = s.read_table("constant_lifetimes")
    assert list(lt["cycle"]) == [0] and list(lt.columns)[:5] == ["session", "bead", "tether", "run", "cycle"]
    assert lt.loc[0, "lifetime_s"] == pytest.approx(0.8, abs=0.01)
    cyc = s.read_table("cycles")
    assert pd.isna(cyc.loc[cyc.cycle == 1, "lifetime_s"]).all() and cyc.loc[cyc.cycle == 1, "censored"].tolist() == [True]
    stage(db, raw, import_id="p2", items=(DYN,)).commit()
    assert s.active_version() == "v002"
    assert s.read_table("constant_lifetimes").equals(lt)
    assert set(s.read_table("rupture_table")["run"]) == {"tether1_ppt_1000", "tether1_ppt_constant_8pN"}
    assert s.read_table("constant_lifetimes", "v001").equals(lt)


def test_cli_writes_constant_lifetimes(db, raw, tmp_path, capsys):
    calibrated_session(db, raw)
    stage(db, raw, items=(CONST,)).commit()
    out_csv = tmp_path / "lt.csv"
    assert cli.main(["--db", str(db.root), "cycles", "--session", S1, "--table", "constant_lifetimes", "--out", str(out_csv)]) == 0
    back = pd.read_csv(out_csv)
    assert list(back["cycle"]) == [0] and back.loc[0, "run"] == "tether1_ppt_constant_8pN"


def test_approve_requires_a_preview_even_after_process(db, raw):
    calibrated_session(db, raw)
    imp = StagingImport.scan(db, raw, S1, import_id="p1")
    assert imp.process(DYN)["status"] == "processed"
    with pytest.raises(StagingError, match="not been viewed"):
        imp.approve(DYN)
    imp.preview(DYN)
    assert imp.approve(DYN)["status"] == "approved"


def test_settings_change_withdraws_raw_proposals(db, raw):
    calibrated_session(db, raw)
    imp = stage(db, raw)
    imp.set_processing_settings({"det_min_extension_nm": 3500})
    it = imp.item(DYN)
    assert it["status"] == "viewed" and it["payload"] is None
    imp.process(DYN)
    assert imp.item(DYN)["payload"]["n_events"] == 0
    imp.approve(DYN)
    imp.commit()
    assert db.session(S1).processing_info()["parameters"]["settings"]["det_min_extension_nm"] == 3500


def test_failed_v002_write_leaves_v001_and_active_unchanged(db, raw, monkeypatch):
    sess = calibrated_session(db, raw)
    stage(db, raw).commit()
    v1 = tree_digest(sess.processing_dir / "v001")
    active = (sess.processing_dir / "active.json").read_bytes()
    imp = stage(db, raw, import_id="p2", items=(TF,))
    real = store_mod.write_parquet
    calls = {"n": 0}

    def failing(df, path, **kw):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk full (simulated)")
        return real(df, path, **kw)

    monkeypatch.setattr(store_mod, "write_parquet", failing)
    with pytest.raises(OSError, match="simulated"):
        imp.commit()
    monkeypatch.setattr(store_mod, "write_parquet", real)
    assert sess.processing_versions() == ["v001"] and not (sess.processing_dir / "v002").exists()
    assert (sess.processing_dir / "active.json").read_bytes() == active
    assert tree_digest(sess.processing_dir / "v001") == v1


def test_commit_concat_raises_no_future_warning(db, raw):
    calibrated_session(db, raw)
    stage(db, raw).commit()
    imp = stage(db, raw, import_id="p2", items=(TF,))  # runs_meta rows with all-NA columns on both sides
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        imp.commit()
    meta = db.session(S1).read_table("runs_meta")
    assert list(meta["run"]) == ["tether1_ppt_1000", "tether1_target"]


def test_end_to_end_with_staged_calibration(db, tmp_path):
    raw = tmp_path / "raw_e2e"
    write_cal(raw / "Bead_2", k=0.01013, fc=60.0, n=8192, seed=10)  # fits to about 1.02e-4 pN/nm/mW, no flag
    sp.puppet_dynamic(raw / "Bead_2")
    imp = StagingImport.scan(db, raw, S1, import_id="e1")
    with pytest.raises(CalibrationMissing):
        imp.preview(DYN); imp.process(DYN)
    imp.preview("Bead_2/cal100mw"); imp.process("Bead_2/cal100mw"); imp.approve("Bead_2/cal100mw")
    imp.commit()
    it = imp.process(DYN)
    assert it["payload"]["calibration"]["cal_version"] == "v001"
    assert abs(it["payload"]["calibration"]["k_per_mw_clean"] / sp.K_PER_MW - 1) < 0.05
    imp.approve(DYN)
    assert imp.commit()["version"] == "v001"
    assert db.session(S1).read_table("cycles")["event"].sum() == 3


def test_cli_process_cycles_and_qc_plot(db, raw, tmp_path, capsys):
    calibrated_session(db, raw)
    base = ["--db", str(db.root)]
    assert cli.main(base + ["scan", "--raw-dir", str(raw), "--session", S1, "--import-id", "c1",
                            "--det-setting", "det_drop_pn=1.5", "--det-min-extension", "Bead_9:tether1=9999"]) == 0
    imp = StagingImport(db, "c1")
    assert imp.processing_settings.det_min_extension_by_key == {("Bead_9", "tether1"): 9999.0}
    assert cli.main(base + ["preview", "c1", DYN]) == 0
    assert cli.main(base + ["process", "c1", DYN]) == 0
    assert "3 events" in capsys.readouterr().out
    assert cli.main(base + ["approve", "c1", DYN]) == 0
    assert cli.main(base + ["commit", "c1"]) == 0
    capsys.readouterr()
    assert cli.main(base + ["cycles", "--session", S1]) == 0
    assert "tether1_ppt_1000" in capsys.readouterr().out
    out_csv = tmp_path / "out" / "rupture_table.csv"
    assert cli.main(base + ["cycles", "--session", S1, "--out", str(out_csv), "--rounded"]) == 0
    assert len(pd.read_csv(out_csv)) == 4
    assert cli.main(base + ["qc-plot", "--session", S1, "--bead", "Bead_2", "--run", "tether1_ppt_1000",
                            "--cycle", "0", "--out-dir", str(tmp_path / "qc")]) == 0
    assert (tmp_path / "qc" / "qc_events/Bead_2_tether1_ppt_1000/cycle00_event.png").is_file()
    assert cli.main(base + ["qc-plot", "--session", S1, "--bead", "Bead_2", "--run", "nope", "--out-dir", str(tmp_path)]) == 2
