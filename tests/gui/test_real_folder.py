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


# ---------------------------------------------------------------- processing from raw (PR 4)
# Both sessions are processed from raw through scan -> preview -> process -> approve -> commit, each bead with its own
# calibration record (the stored per-bead CSV; 11/19 Bead_2's flag text from the combined per-session CSV), and every
# output is compared byte for byte with the stored 9NT outputs, written with the scripts' own CSV writers.
import gzip  # noqa: E402
import io  # noqa: E402

from optical_trap_gui.core import Database  # noqa: E402


def _cal_records(session, csv, flag_csv=None):
    c = pd.read_csv(csv)
    flags = {}
    if flag_csv is not None:
        f = pd.read_csv(flag_csv)
        f = f[f["session"].astype(str) == session]
        flags = {r.bead: ("" if pd.isna(r.cal_flag) else r.cal_flag) for r in f.itertuples()}
    out = {}
    for r in c.to_dict("records"):
        r["session"] = session
        if flag_csv is not None:
            r["cal_flag"] = flags.get(r["bead"], "")
        r["cal_flag"] = "" if r.get("cal_flag") is None or (not isinstance(r["cal_flag"], str) and pd.isna(r["cal_flag"])) else r["cal_flag"]
        out[r["bead"]] = r
    return out


def _processing_cases():
    if not ROOT:
        return {}
    base = Path(ROOT)
    c19, c12 = base / "2026_11_19_9Zipper_unzipping", base / "2026_12_02_9Zipper_unzipping"
    combined = base / "9Zipper_9NT_combined" / "calibration" / "calibration_track1_per_session_bead.csv"
    return {
        "2026-11-19": dict(raw=c19 / "raw", stored=c19 / "session_aware_outputs",
                           cal=_cal_records("2026-11-19", c19 / "calibration" / "calibration_track1_per_bead.csv", combined)),
        "2026-12-02": dict(raw=c12 / "raw", stored=c12,
                           cal=_cal_records("2026-12-02", c12 / "calibration" / "calibration_track1_per_bead_2026_12_02.csv")),
    }


@pytest.fixture(scope="module")
def processed(tmp_path_factory):
    db = Database.create(tmp_path_factory.mktemp("proc_db") / "otc_db",
                         local_overrides_path=tmp_path_factory.mktemp("ovr") / "local_overrides.json")
    out = {}
    for session, case in _processing_cases().items():
        sess = db.add_session(session, case["raw"], files=[])
        imp = StagingImport.scan(db, case["raw"], session, import_id=f"proc-{session}")
        runs = [i for i in imp.items() if i["kind"] == "run"]
        assert not any(i["type_uncertain"] for i in runs)
        for bead in sorted({i["bead"] for i in runs}):
            if bead in case["cal"]:
                sess.add_calibration_version(case["cal"][bead])
        done = []
        for it in sorted(runs, key=lambda i: (i["bead"], i["run"] + "_params.dat")):
            if it["bead"] not in case["cal"]:
                continue  # the scripts skip a bead with no calibration row; nothing is borrowed
            imp.preview(it["id"])
            imp.process(it["id"])
            imp.approve(it["id"])
            done.append(it)
        imp.commit()
        out[session] = (db.session(session), imp, done)
    return db, out


def _csv(df, **kw):
    buf = io.StringIO()
    df.to_csv(buf, index=False, **kw)
    return buf.getvalue().encode()


@pytest.mark.parametrize("session", ["2026-11-19", "2026-12-02"])
def test_real_processing_reproduces_cycle_tables_exactly(processed, session):
    _, out = processed
    sess, _, _ = out[session]
    stored = _processing_cases()[session]["stored"] / "results"
    cycles = sess.read_table("cycles")
    assert _csv(cycles) == (stored / "_all_cycles_raw.csv").read_bytes()
    assert _csv(sess.read_table("rupture_table"), float_format="%.4g") == (stored / "rupture_table_9NT.csv").read_bytes()
    assert _csv(sess.read_table("run_summary"), float_format="%.4g") == (stored / "rupture_summary_by_run_9NT.csv").read_bytes()
    src = pd.read_csv(stored / "_all_cycles_raw.csv", low_memory=False)
    assert pd.read_csv(io.BytesIO(_csv(cycles)), low_memory=False).equals(src)
    if session == "2026-11-19":
        assert len(cycles) == 143 and (cycles.experiment_type == "dynamic").sum() == 113
        assert set(cycles.loc[cycles.cal_flag.fillna("") != "", "bead"]) == {"Bead_2"}
    else:
        assert len(cycles) == 35 and (cycles.cal_flag.fillna("") == "").all()


@pytest.mark.parametrize("session", ["2026-11-19", "2026-12-02"])
def test_real_processing_reproduces_fe_traces_and_meta_exactly(processed, session):
    _, out = processed
    sess, imp, done = out[session]
    fe_dir = _processing_cases()[session]["stored"] / "fe_data"
    stored = sorted(p.name[: -len("_fe.csv.gz")] for p in fe_dir.glob("*_fe.csv.gz"))
    assert sorted(f"{i['bead']}_{i['run']}" for i in done) == stored
    assert len(stored) == (20 if session == "2026-11-19" else 3)
    for it in done:
        name = f"{it['bead']}_{it['run']}"
        fe = sess.read_table(f"fe/{name}")
        assert _csv(fe, float_format="%.5g") == gzip.open(fe_dir / f"{name}_fe.csv.gz").read(), name
        meta = (imp.dir / imp.item(it["id"])["payload"]["dir"] / "meta.json").read_bytes()
        assert meta == (fe_dir / f"{name}_meta.json").read_bytes(), name


def test_real_processing_keeps_the_two_bead_2_sessions_apart(processed):
    _, out = processed
    if set(out) != {"2026-11-19", "2026-12-02"}:
        pytest.skip("needs both sessions")
    keys = {}
    for session, (sess, _, _) in out.items():
        c = sess.read_table("cycles")
        keys[session] = set(zip(c.session, c.bead, c.tether, c.run, c.cycle))
        assert (c.session == session).all()
    assert not (keys["2026-11-19"] & keys["2026-12-02"])
    b19 = out["2026-11-19"][0].read_table("cycles").query("bead == 'Bead_2'")
    b12 = out["2026-12-02"][0].read_table("cycles").query("bead == 'Bead_2'")
    assert set(b19.k_per_mw) != set(b12.k_per_mw)  # each session used its own Bead_2 calibration
