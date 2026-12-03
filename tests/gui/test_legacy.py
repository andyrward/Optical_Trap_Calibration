import pandas as pd
import pytest

from optical_trap_gui.core import StagingImport
from optical_trap_gui.core.legacy import LegacySource, LegacySourceError

from .synthetic_import import make_legacy, make_raw


@pytest.fixture
def raw(tmp_path):
    return make_raw(tmp_path / "raw_session")


@pytest.fixture
def legacy(tmp_path):
    return make_legacy(tmp_path / "legacy_out")


@pytest.fixture
def imp(db, raw, legacy):
    return StagingImport.scan(db, raw, "2026-11-19", import_id="leg", legacy_root=legacy)


def stage_all(imp, keys):
    for k in keys:
        imp.preview(k)
        imp.process(k)
        imp.approve(k)


def test_process_builds_proposed_payload_without_writing_to_the_store(db, imp):
    k = "Bead_2/tether1_ppt_100"
    imp.preview(k)
    it = imp.process(k)
    assert it["payload"]["kind"] == "legacy_run" and it["payload"]["rows"] == {"fe": 5, "meta": 1, "cycles": 2}
    assert db.list_sessions() == []  # the other session's cycle row was left out and nothing is in the store
    assert len(it["payload"]["sources"]) == 3 and all(len(v) == 64 for v in it["payload"]["sources"].values())


def test_commit_converts_old_outputs_as_v001_with_provenance(db, imp):
    keys = ["Bead_1/cal100mw", "Bead_2/cal100mw", "Bead_2/tether1_ppt_100", "Bead_2/tether1_ppt_1000"]
    stage_all(imp, keys)
    res = imp.commit()
    assert res["version"] == "v001" and res["n_calibrations"] == 2
    s = db.session("2026-11-19")
    assert s.processing_versions() == ["v001"] and s.verify_processing_version("v001")
    cycles = s.read_table("cycles")
    assert len(cycles) == 3 and set(cycles["session"]) == {"2026-11-19"}
    assert sorted(cycles["rupture_force_pn"]) == [8.0, 9.0, 10.0]
    assert s.read_table("fe/Bead_2_tether1_ppt_100").shape[0] == 5
    rm = s.read_table("runs_meta")
    assert sorted(rm["run"]) == ["tether1_ppt_100", "tether1_ppt_1000"] and (rm["source"] == "legacy_import").all()
    assert "det_drop_pn" in rm.iloc[0]["params"]  # nested params kept as JSON text
    info = s.processing_info("v001")
    p = info["parameters"]
    assert p["recomputed"] is False and p["source"] == "legacy_import" and p["carried_forward_from"] is None
    assert len(p["source_sha256"]) >= 4 and info["raw_manifest_sha256"]
    # CAL_FLAG stays on Bead 2 only
    cal = s.read_calibration().set_index("bead")
    assert cal.loc["Bead_2", "cal_flag"] == "B2_cal_refit" and cal.loc["Bead_1", "cal_flag"] == ""
    assert set(cal["session"]) == {"2026-11-19"} and cal.loc["Bead_2", "k_per_mw_clean"] == pytest.approx(6.0e-5)
    assert db.catalog_query("select bead from calibrations where cal_flag != ''") == [{"bead": "Bead_2"}]


def test_second_commit_makes_v002_that_carries_forward_and_leaves_v001_unchanged(db, imp):
    stage_all(imp, ["Bead_2/tether1_ppt_100"])
    imp.commit()
    s = db.session("2026-11-19")
    v1 = {t["name"]: t["sha256"] for t in s.processing_info("v001")["tables"]}
    stage_all(imp, ["Bead_2/tether1_ppt_1000"])
    res = imp.commit()
    assert res["version"] == "v002" and s.active_version() == "v002"
    assert {t["name"]: t["sha256"] for t in s.processing_info("v001")["tables"]} == v1
    assert s.verify_processing_version("v001") and s.verify_processing_version("v002")
    assert sorted(s.read_table("runs_meta", "v002")["run"]) == ["tether1_ppt_100", "tether1_ppt_1000"]
    assert len(s.read_table("cycles", "v002")) == 3 and len(s.read_table("cycles", "v001")) == 2
    assert s.processing_info("v002")["parameters"]["carried_forward_from"] == "v001"


def test_run_without_old_outputs_is_imported_as_a_raw_reference_only(db, imp):
    stage_all(imp, ["Bead_2/tether1_target"])
    it = imp.item("Bead_2/tether1_target")
    assert it["payload"]["kind"] == "none"
    res = imp.commit()
    assert res["version"] is None
    s = db.session("2026-11-19")
    assert s.processing_versions() == [] and len(s.read_inventory()) == 1 and len(s.manifest) == 3


def test_approve_without_process_builds_the_payload_at_commit(db, imp):
    k = "Bead_2/tether1_ppt_100"
    imp.preview(k)
    imp.approve(k)
    assert imp.commit()["version"] == "v001"


def test_calibration_without_old_row_falls_back_to_its_own_raw_fit(db, raw, tmp_path):
    legacy = make_legacy(tmp_path / "lg2")
    imp = StagingImport.scan(db, raw, "2026-11-19", legacy_root=legacy)
    k = "Bead_2/cal100mw"
    imp.preview(k)
    pd.DataFrame({"bead": ["Bead_1"], "k_per_mw_clean": [5e-5]}).to_csv(legacy / "calibration" / "calibration_track1_per_bead.csv", index=False)
    payload = imp.process(k)["payload"]
    assert payload["kind"] == "raw_calibration"  # Bead 2's own file, never Bead 1's old row
    assert (imp.dir / payload["figure"]).stat().st_size > 10_000


def test_legacy_session_value_may_differ_from_the_label(db, raw, tmp_path):
    legacy = make_legacy(tmp_path / "lg3", session_value="2026-11-19")
    imp = StagingImport.scan(db, raw, "session_a", legacy_root=legacy, legacy_session_value="2026-11-19")
    stage_all(imp, ["Bead_2/tether1_ppt_100"])
    imp.commit()
    assert set(db.session("session_a").read_table("cycles")["session"]) == {"session_a"}


def test_old_meta_from_another_session_is_refused(db, raw, tmp_path):
    legacy = make_legacy(tmp_path / "lg4", session_value="2026-12-02")
    imp = StagingImport.scan(db, raw, "2026-11-19", legacy_root=legacy)
    imp.preview("Bead_2/tether1_ppt_100")
    with pytest.raises(LegacySourceError, match="belongs to session"):
        imp.process("Bead_2/tether1_ppt_100")


def test_meta_with_other_session_raises(tmp_path):
    legacy = make_legacy(tmp_path / "lg5", session_value="2026-12-02")
    src = LegacySource(legacy, "2026-11-19")
    with pytest.raises(LegacySourceError, match="belongs to session"):
        src.run_payload("Bead_2", "tether1", "tether1_ppt_100", "x")


def test_legacy_source_errors(tmp_path):
    with pytest.raises(LegacySourceError):
        LegacySource(tmp_path / "missing", "s")
    with pytest.raises(LegacySourceError):
        LegacySource(tmp_path, "s", cal_csv=tmp_path / "missing.csv")


def test_cal_flag_column_is_used_when_the_old_table_has_one(tmp_path):
    legacy = make_legacy(tmp_path / "lg6")
    pd.DataFrame({"session": ["2026-11-19"], "bead": ["Bead_2"], "cal_flag": ["from_csv"]}).to_csv(
        legacy / "calibration" / "calibration_track1_per_bead.csv", index=False)
    row = LegacySource(legacy, "2026-11-19").cal_payload("Bead_2", "2026-11-19")
    assert row["cal_flag"].iloc[0] == "from_csv"


def test_cal_payload_records_cycles_table_source(tmp_path):
    legacy = make_legacy(tmp_path / "lg7")
    src = LegacySource(legacy, "2026-11-19")
    src.cal_payload("Bead_2", "2026-11-19")
    cycles = src.cycles_path()
    assert cycles is not None
    assert str(cycles) in src.sources_used
    assert len(src.sources_used[str(cycles)]) == 64
