"""Optional check against real session folders. Skipped unless OTC_LEGACY_9NT_ROOT points at the folder that holds
``2026_11_19_9Zipper_unzipping`` and ``2026_12_02_9Zipper_unzipping``. No real data is read otherwise or committed."""

import os
from pathlib import Path

import pandas as pd
import pytest

from optical_trap_gui.core import StagingImport

ROOT = os.environ.get("OTC_LEGACY_9NT_ROOT")
pytestmark = pytest.mark.skipif(not ROOT, reason="set OTC_LEGACY_9NT_ROOT to run the real-folder check")


def _run_all(db, raw, session, legacy_root, cal_csv=None):
    imp = StagingImport.scan(db, raw, session, legacy_root=legacy_root, legacy_cal_csv=cal_csv)
    assert not any(i["type_uncertain"] for i in imp.items())
    for it in imp.items():
        imp.preview(it["id"])
        imp.process(it["id"])
        imp.approve(it["id"])
    imp.commit()
    return db.session(session)


def test_real_1202(db):
    base = Path(ROOT) / "2026_12_02_9Zipper_unzipping"
    s = _run_all(db, base / "raw", "2026-12-02", base)
    src = pd.read_csv(base / "results" / "_all_cycles_raw.csv", low_memory=False)
    assert len(s.read_table("cycles")) == len(src)
    assert s.verify_raw().shape[0] == len(s.manifest)


def test_real_1119_keeps_cal_flag_on_bead_2_only(db):
    base = Path(ROOT) / "2026_11_19_9Zipper_unzipping"
    s = _run_all(db, base / "raw", "2026-11-19", base / "session_aware_outputs", base / "calibration" / "calibration_track1_per_bead.csv")
    cal = s.read_calibration().set_index("bead")
    assert cal.loc["Bead_2", "cal_flag"] and not cal.drop(index="Bead_2")["cal_flag"].astype(bool).any()
    src = pd.read_csv(base / "session_aware_outputs" / "results" / "_all_cycles_raw.csv", low_memory=False)
    assert len(s.read_table("cycles")) == len(src)


# ---------------------------------------------------------------- calibration from raw (issue #48)
CAL_TOL = {"k_pn_nm_clean": 1e-6, "k_per_mw_clean": 1e-9, "fc_clean_hz": 0.01}


def _cal_cases():
    if not ROOT:
        return []
    base = Path(ROOT)
    out = []
    c12 = base / "2026_12_02_9Zipper_unzipping"
    for r in pd.read_csv(c12 / "calibration" / "calibration_track1_per_bead_2026_12_02.csv").to_dict("records"):
        out.append(pytest.param("2026-12-02", c12 / "raw", r, id=f"2026-12-02-{r['bead']}"))
    c19 = base / "2026_11_19_9Zipper_unzipping"
    for r in pd.read_csv(c19 / "calibration" / "calibration_track1_per_bead.csv").to_dict("records"):
        out.append(pytest.param("2026-11-19", c19 / "raw", r, id=f"2026-11-19-{r['bead']}"))
    return out


@pytest.mark.parametrize("session,raw,expected", _cal_cases())
def test_real_calibration_reproduces_the_csv(session, raw, expected):
    from optical_trap_gui.core.calibration import calibrate_bead

    rec = calibrate_bead(session, expected["bead"], raw, expected["file"]).record
    assert rec["power_mw"] == 101.3 == expected["power_mw"]
    for key, tol in CAL_TOL.items():
        assert abs(rec[key] - expected[key]) <= tol, (key, rec[key], expected[key])
    assert rec["n_sentinel_frames"] == expected["n_sentinel_frames"]
    # default thresholds flag only 11/19 Bead 2 (two sentinel frames)
    assert bool(rec["cal_flag"]) == (session == "2026-11-19" and expected["bead"] == "Bead_2"), rec["cal_flag"]
