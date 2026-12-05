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
    from optical_trap_gui.core.calibration import LEGACY_FIT, CalibrationSettings, calibrate_bead

    # The CSV was made with the toolbox fit, selected explicitly since the noise-floor fit became the default (#64).
    rec = calibrate_bead(session, expected["bead"], raw, expected["file"], CalibrationSettings(fit_model=LEGACY_FIT)).record
    assert rec["power_mw"] == 101.3 == expected["power_mw"]
    for key, tol in CAL_TOL.items():
        assert abs(rec[key] - expected[key]) <= tol, (key, rec[key], expected[key])
    assert rec["n_sentinel_frames"] == expected["n_sentinel_frames"]


@pytest.mark.parametrize("session,raw,expected", _cal_cases())
def test_real_noisefloor_fit_of_each_beads_own_file(session, raw, expected):
    """The default noise-floor fit (issue #64) on each bead's own calibration file: sigma is a few nm and well
    constrained, the weights converge, the residuals are smaller than the previous fit's, and k moves by a few percent.
    The only flag is the one the previous fit already had (11/19 Bead_2's interpolated sentinel frames)."""
    from optical_trap_gui.core.calibration import LEGACY_FIT, NOISE_FIT, CalibrationSettings, calibrate_bead

    rec = calibrate_bead(session, expected["bead"], raw, expected["file"]).record
    old = calibrate_bead(session, expected["bead"], raw, expected["file"], CalibrationSettings(fit_model=LEGACY_FIT)).record
    assert rec["fit_model"] == NOISE_FIT and rec["file_sha256"] == old["file_sha256"]
    assert 3.0 < rec["sigma_noise_nm"] < 6.0 and rec["sigma_noise_se_nm"] / rec["sigma_noise_nm"] < 0.25
    assert rec["weights_converged"] and rec["rms_log10_clean"] < old["rms_log10_clean"]
    assert abs(rec["k_pn_nm_clean"] / old["k_pn_nm_clean"] - 1) < 0.05
    assert rec["k_equipartition_pn_nm"] > rec["k_equipartition_uncorrected_pn_nm"]
    assert rec["cal_flag"] == old["cal_flag"]
    # default thresholds flag only 11/19 Bead 2 (two sentinel frames)
    assert bool(rec["cal_flag"]) == (session == "2026-11-19" and expected["bead"] == "Bead_2"), rec["cal_flag"]


# ---------------------------------------------------------------- processing from raw (PR 4)
# Both sessions are processed from raw through scan -> preview -> process -> approve -> commit, each bead with its own
# calibration record (the stored per-bead CSV; 11/19 Bead_2's flag text from the combined per-session CSV), and every
# output is compared byte for byte with the stored 9NT outputs, written with the scripts' own CSV writers.
import gzip  # noqa: E402
import json  # noqa: E402
import io  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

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


# ---------------------------------------------------------------- constant-force lifetime policy (PR 5)
# The one intended change from the stored 9NT outputs: the 11/19 hold that survived (Bead_3 tether2_ppt_constant_5pN
# cycle 0) no longer has a lifetime. The script stored its hold duration as a censored lifetime; under the PR 5 policy
# its lifetime_s is empty and the run summary no longer lists it as "5.004+". Every other byte must match.
SURVIVED = ("Bead_3", "tether2_ppt_constant_5pN", "0")


def _cell_diffs(new: bytes, stored: bytes, key: tuple[str, ...]) -> list[tuple[tuple[str, ...], str, str, str]]:
    """Every cell that differs between two CSV files with the same header and row order: (row key, column, stored, new)."""
    import csv

    a = list(csv.reader(io.StringIO(stored.decode())))
    b = list(csv.reader(io.StringIO(new.decode())))
    assert a[0] == b[0], "headers differ"
    assert len(a) == len(b), "row counts differ"
    ki = [a[0].index(k) for k in key]
    out = []
    for ra, rb in zip(a[1:], b[1:]):
        assert len(ra) == len(rb)
        assert [ra[i] for i in ki] == [rb[i] for i in ki], "row order differs"
        out += [(tuple(ra[i] for i in ki), col, x, y) for col, x, y in zip(a[0], ra, rb) if x != y]
    return out


def _assert_only_survived_lifetime_cleared(new: bytes, stored: bytes, session: str, rounded_old: str | None = None):
    diffs = _cell_diffs(new, stored, ("bead", "run", "cycle"))
    if session != "2026-11-19":
        assert diffs == []
        return
    assert len(diffs) == 1, diffs
    (k, col, old, new_v), = diffs
    assert (k, col, new_v) == (SURVIVED, "lifetime_s", "")
    src = pd.read_csv(io.BytesIO(stored), low_memory=False)
    row = src[(src.bead == SURVIVED[0]) & (src.run == SURVIVED[1]) & (src.cycle == int(SURVIVED[2]))].iloc[0]
    assert float(old) == row.hold_duration_s and row.event == False and row.censored == True  # noqa: E712
    if rounded_old is not None:
        assert old == rounded_old


@pytest.mark.parametrize("session", ["2026-11-19", "2026-12-02"])
def test_real_processing_reproduces_rounded_tables_exactly(processed, session):
    """Runs on every Python: the rounded tables (``%.4g``) and the row counts match the stored 9NT outputs byte for byte."""
    _, out = processed
    sess, _, _ = out[session]
    stored = _processing_cases()[session]["stored"] / "results"
    cycles = sess.read_table("cycles")
    _assert_only_survived_lifetime_cleared(_csv(sess.read_table("rupture_table"), float_format="%.4g"),
                                           (stored / "rupture_table_9NT.csv").read_bytes(), session, rounded_old="5.004")
    sdiff = _cell_diffs(_csv(sess.read_table("run_summary"), float_format="%.4g"),
                        (stored / "rupture_summary_by_run_9NT.csv").read_bytes(), ("bead", "run"))
    if session == "2026-11-19":
        assert sdiff == [(SURVIVED[:2], "lifetimes_s", "5.004+, 4.233", "4.233")]
    else:
        assert sdiff == []
    if session == "2026-11-19":
        assert len(cycles) == 143 and (cycles.experiment_type == "dynamic").sum() == 113
        assert set(cycles.loc[cycles.cal_flag.fillna("") != "", "bead"]) == {"Bead_2"}
    else:
        assert len(cycles) == 35 and (cycles.cal_flag.fillna("") == "").all()


# numpy.polyfit (the loading-rate fit) gives different last bits under the BLAS bundled with numpy for Python 3.10
# (numpy 2.2.6, OpenBLAS 0.3.29) than under the one the stored tables were made with (numpy 2.5, Python 3.13, OpenBLAS
# 0.3.34): loading_rate_pn_s and lr_r2 differ by at most about 3e-12 relative. The original rupture_pipeline.py does the
# same on that Python, so the exact comparison with the stored file only applies on Python >= 3.11; on 3.10 the port is
# compared with the original script run on the same machine instead (test_real_processing_matches_original_script...).
PY310 = sys.version_info < (3, 11)


@pytest.mark.skipif(PY310, reason="full-precision loading_rate_pn_s / lr_r2 depend on the numpy BLAS build (numpy.polyfit "
                                  "last bits differ on Python 3.10); there the port is compared with the original script instead")
@pytest.mark.parametrize("session", ["2026-11-19", "2026-12-02"])
def test_real_processing_reproduces_full_precision_cycles_exactly(processed, session):
    _, out = processed
    sess, _, _ = out[session]
    stored = _processing_cases()[session]["stored"] / "results"
    cycles = sess.read_table("cycles")
    _assert_only_survived_lifetime_cleared(_csv(cycles), (stored / "_all_cycles_raw.csv").read_bytes(), session)
    src = pd.read_csv(stored / "_all_cycles_raw.csv", low_memory=False)
    if session == "2026-11-19":
        m = (src.bead == SURVIVED[0]) & (src.run == SURVIVED[1]) & (src.cycle == int(SURVIVED[2]))
        assert m.sum() == 1
        src.loc[m, "lifetime_s"] = float("nan")
    assert pd.read_csv(io.BytesIO(_csv(cycles)), low_memory=False).equals(src)


@pytest.fixture(scope="module")
def original_runs(tmp_path_factory):
    """Run the original ``rupture_pipeline.py`` (from the session's ``scripts/`` folder, unchanged) on this Python."""
    out = {}
    for session, folder, cal_csv in (("2026-11-19", "2026_11_19_9Zipper_unzipping", "calibration/calibration_track1_per_bead.csv"),
                                     ("2026-12-02", "2026_12_02_9Zipper_unzipping", "calibration/calibration_track1_per_bead_2026_12_02.csv")):
        base = Path(ROOT) / folder
        script = Path(ROOT) / "2026_11_19_9Zipper_unzipping" / "scripts" / "rupture_pipeline.py"
        dest = tmp_path_factory.mktemp(f"orig_{session}")
        proc_ = subprocess.run([sys.executable, str(script), "--session", session, "--data-root", str(base), "--out-root", str(dest),
                                "--cal-csv", str(base / cal_csv)], capture_output=True, text=True, timeout=1500)
        assert proc_.returncode == 0, proc_.stderr[-2000:]
        out[session] = dest
    return out


@pytest.mark.parametrize("session", ["2026-11-19", "2026-12-02"])
def test_real_processing_matches_original_script_run_on_this_machine(processed, original_runs, session):
    """Same Python, same numpy: the port and the original script give identical bytes (full precision included)."""
    _, out = processed
    sess, imp, done = out[session]
    dest = original_runs[session]
    _assert_only_survived_lifetime_cleared(_csv(sess.read_table("cycles")), (dest / "results" / "_all_cycles_raw.csv").read_bytes(),
                                           session)
    for it in done:
        name = f"{it['bead']}_{it['run']}"
        assert _csv(sess.read_table(f"fe/{name}"), float_format="%.5g") == gzip.open(dest / "fe_data" / f"{name}_fe.csv.gz").read(), name
        meta = (imp.dir / imp.item(it["id"])["payload"]["dir"] / "meta.json").read_bytes()
        assert meta == (dest / "fe_data" / f"{name}_meta.json").read_bytes(), name
    assert len(list((dest / "fe_data").glob("*_fe.csv.gz"))) == len(done)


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


@pytest.mark.parametrize("session", ["2026-11-19", "2026-12-02"])
def test_real_constant_lifetime_table(processed, session):
    """Ruptured holds only, with the stored lifetimes and hold mean forces exactly; survived, already-open and
    before-hold-start rows are left out. Runs on every Python (these values do not go through numpy.polyfit)."""
    _, out = processed
    sess, _, _ = out[session]
    lt = sess.read_table("constant_lifetimes")
    info = sess.processing_info(sess.active_version())
    assert info["parameters"]["lifetime_policy"]["version"] == 1
    src = pd.read_csv(_processing_cases()[session]["stored"] / "results" / "_all_cycles_raw.csv", low_memory=False)
    c = src[src.experiment_type == "constant"]
    if session == "2026-12-02":
        assert len(c) == 0 and len(lt) == 0
        return
    exp = c[(c.event == True) & c.lifetime_s.notna()].reset_index(drop=True)  # noqa: E712
    assert len(c) == 30 and len(exp) == 19 and len(lt) == 19
    assert list(zip(lt.bead, lt.run, lt.cycle)) == list(zip(exp.bead, exp.run, exp.cycle))
    for col in ("hold_start_s", "hold_duration_s", "event_time_s", "lifetime_s", "hold_mean_force_pn",
                "hold_force_after_event_pn", "rupture_force_pn"):
        assert lt[col].astype(float).equals(exp[col].astype(float)), col
    assert (lt.lifetime_s > 0).all()
    keys = set(zip(lt.run, lt.cycle))
    assert (SURVIVED[1], 0) not in keys
    left_out = c[~c.set_index(["run", "cycle"]).index.isin(list(keys))]
    assert len(left_out) == 11
    assert int(left_out.already_open.sum()) == 8
    assert int(left_out.event_minus_hold_start_s.notna().sum()) == 2
    cyc = sess.read_table("cycles")
    sv = cyc[(cyc.run == SURVIVED[1]) & (cyc.cycle == 0)].iloc[0]
    assert pd.isna(sv.lifetime_s) and sv.censored == True and not sv.event  # noqa: E712


# ---------------------------------------------------------------- analysis library (PR 6)
# The stored DFS files were written by make_rupture_viewer.py (dfs_analysis.run_all three times: default filters,
# excluding calibration-flagged rows, unweighted) from the 9NT viewer's rows, whose floats its clean() rounds to six
# significant digits. The selections below are the library's offered defaults (input_sig_digits=6 is part of them);
# the 11/19-only files name replicates "<bead> <tether>" because that table had no session column.
from optical_trap_gui.core import analysis as ana  # noqa: E402

DFS_STORED = {
    "9NT": ("2026_11_19_9Zipper_unzipping", ("2026-11-19",), "bead_tether"),
    "9NT_combined": ("9Zipper_9NT_combined", ("2026-11-19", "2026-12-02"), "session_bead_tether"),
}
DFS_GROUPS = {"9NT": ([20, 31, 21, 17], [19, 18, 21, 8]), "9NT_combined": ([28, 47, 21, 17], None)}
FIT_KEYS = ("fit_default", "sensitivity_excluding_calibration_flagged", "sensitivity_unweighted")


@pytest.fixture(scope="module")
def dfs_results(processed):
    db, out = processed
    res = {}
    for tag, (folder, sessions, label) in DFS_STORED.items():
        if not all(s in out for s in sessions):
            continue
        base = ana.default_selection(db, sessions).replace(replicate_label=label)
        d, e, u = (ana.analyse(db, s) for s in ana.nine_nt_selections(base))
        stored = Path(ROOT) / folder / "results"
        res[tag] = dict(db=db, base=base, results=(d, e, u), files=ana.nine_nt_dfs_files(d, e, u), stored=stored,
                        fit=json.loads((stored / f"dfs_fit_{tag}.json").read_text()))
    return res


def _tag(dfs_results, tag):
    if tag not in dfs_results:
        pytest.skip("needs both sessions")
    return dfs_results[tag]


@pytest.mark.parametrize("tag", list(DFS_STORED))
def test_real_dfs_summary_and_transform_reproduce_the_stored_files_exactly(dfs_results, tag):
    """Runs on every Python: the summary and lifetime-transform files, both scenarios, byte for byte."""
    r = _tag(dfs_results, tag)
    d, e, _ = r["results"]
    assert [g["rate"] for g in d.dfs["groups"]] == [100, 1000, 4000, 10000]
    assert [g["n"] for g in d.dfs["groups"]] == DFS_GROUPS[tag][0]
    if DFS_GROUPS[tag][1]:
        assert [g["n"] for g in e.dfs["groups"]] == DFS_GROUPS[tag][1]
    assert r["files"]["summary"] == (r["stored"] / f"dfs_summary_{tag}.csv").read_bytes()
    assert r["files"]["transform"] == (r["stored"] / f"dfs_lifetime_transform_{tag}.csv").read_bytes()
    assert len(r["files"]["summary"].decode().splitlines()) - 1 == (23 if tag == "9NT" else 27)
    assert len(r["files"]["transform"].decode().splitlines()) - 1 == (58 if tag == "9NT" else 62)


@pytest.mark.parametrize("tag", list(DFS_STORED))
def test_real_dfs_groups_and_replicates_in_the_fit_file_are_exact(dfs_results, tag):
    """Runs on every Python: every part of dfs_fit_*.json except the fits and the old constant_force_runs block."""
    r = _tag(dfs_results, tag)
    doc, stored = r["files"]["fit"], dict(r["fit"])
    assert "constant_force_runs" in stored and "constant_force_runs" not in doc  # the old censored MLE is not reproduced
    stored.pop("constant_force_runs")
    assert list(doc) == list(stored)
    for k in stored:
        if k == "fit_default":
            assert list(doc[k]) == list(stored[k])  # same fields; the values are checked below and against the script
        elif k in FIT_KEYS:  # the sensitivity blocks: params (and groups) exact here, the fit below
            assert {kk: v for kk, v in doc[k].items() if kk != "fit"} == {kk: v for kk, v in stored[k].items() if kk != "fit"}, k
        else:
            assert doc[k] == stored[k], k


@pytest.mark.skipif(PY310, reason="the Bell-Evans fit (numpy.polyfit start, scipy curve_fit) differs in the last bits under the "
                                  "numpy/scipy builds for Python 3.10, as the original dfs_analysis.py does there; on 3.10 the "
                                  "port is compared with the original script run on the same machine instead")
@pytest.mark.parametrize("tag", list(DFS_STORED))
def test_real_dfs_fit_file_reproduces_the_stored_file_exactly(dfs_results, tag):
    r = _tag(dfs_results, tag)
    stored = dict(r["fit"])
    stored.pop("constant_force_runs")
    assert r["files"]["fit"]["fit_default"] == stored["fit_default"]
    assert r["files"]["fit"] == stored
    assert json.dumps(r["files"]["fit"], indent=1, allow_nan=False) == json.dumps(stored, indent=1)


def test_real_exclude_cal_flagged_scenario_is_a_selection(dfs_results):
    """The stored second scenario is the default selection with include_cal_flagged=False, nothing else."""
    r = _tag(dfs_results, "9NT")
    _, e, _ = r["results"]
    assert e.selection == r["base"].replace(include_cal_flagged=False)
    assert sum(g["n"] for g in e.dfs["groups"]) == 66
    rows = ana.load_rows(r["db"], r["base"])[0]
    assert {x["bead"] for x in rows if x["calflag"]} == {"Bead_2"}
    assert not any(x["calflag"] for x in ana.load_rows(r["db"], e.selection)[0])
    scen = "excluding rows with a calibration flag"
    ours = [ln for ln in r["files"]["summary"].decode().splitlines() if ln.startswith(scen)]
    stored = [ln for ln in (r["stored"] / "dfs_summary_9NT.csv").read_text().splitlines() if ln.startswith(scen)]
    assert ours == stored and len(stored) == 10
    ours = [ln for ln in r["files"]["transform"].decode().splitlines() if ln.startswith(scen)]
    stored = [ln for ln in (r["stored"] / "dfs_lifetime_transform_9NT.csv").read_text().splitlines() if ln.startswith(scen)]
    assert ours == stored and stored
    st = r["fit"]["sensitivity_excluding_calibration_flagged"]
    assert st["params"] == {"dF": 1.0, "min_dz": 20.0, "min_n": 3, "weighted": True, "exclude_cal_flagged": True}
    if not PY310:
        assert r["files"]["fit"]["sensitivity_excluding_calibration_flagged"]["fit"] == st["fit"]


@pytest.mark.parametrize("tag", list(DFS_STORED))
def test_real_dfs_matches_original_script_run_on_this_machine(dfs_results, tag, tmp_path):
    """Same Python, same numpy/scipy: make_rupture_viewer.run_dfs (dfs_analysis.py, unchanged) on the same rows writes
    the same three files, fits included, byte for byte."""
    import argparse
    import importlib

    r = _tag(dfs_results, tag)
    scripts = Path(ROOT) / "2026_11_19_9Zipper_unzipping" / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        mrv = importlib.import_module("make_rupture_viewer")
        rows = ana.load_rows(r["db"], r["base"])[0]
        if r["base"].replicate_label == "bead_tether":
            rows = [{**x, "session": None} for x in rows]  # the original 11/19 table had no session column
        mrv.run_dfs(rows, argparse.Namespace(dfs_bin=1.0, dfs_min_n=3, no_dfs_files=False, dfs_out_dir=str(tmp_path),
                                             out=str(tmp_path / "x.html"), dfs_tag=tag))
    finally:
        sys.path.remove(str(scripts))
    assert r["files"]["summary"] == (tmp_path / f"dfs_summary_{tag}.csv").read_bytes()
    assert r["files"]["transform"] == (tmp_path / f"dfs_lifetime_transform_{tag}.csv").read_bytes()
    orig = json.loads((tmp_path / f"dfs_fit_{tag}.json").read_text())
    orig.pop("constant_force_runs")
    assert json.dumps(r["files"]["fit"], indent=1, allow_nan=False) == json.dumps(orig, indent=1)


def test_real_constant_force_output_is_the_pr5_lifetime_table(dfs_results):
    r = _tag(dfs_results, "9NT")
    d, _, _ = r["results"]
    lt = r["db"].session("2026-11-19").read_table("constant_lifetimes")
    c = d.constant
    assert len(c) == len(lt) == 19
    assert list(zip(c.bead, c.run, c.cycle)) == list(zip(lt.bead, lt.run, lt.cycle))
    assert c.lifetime_s.equals(lt.lifetime_s.astype(float)) and c.hold_mean_force_pn.equals(lt.hold_mean_force_pn.astype(float))
    assert (SURVIVED[1], 0) not in set(zip(c.run, c.cycle))


def test_real_analysis_result_can_be_saved_and_rerun(dfs_results):
    r = _tag(dfs_results, "9NT_combined")
    d, _, _ = r["results"]
    p = ana.save_result(r["db"], d, "combined default")
    rec, tabs = ana.load_result(p)
    assert {k: v["processing_version"] for k, v in rec["sources"].items()} == {"2026-11-19": "v001", "2026-12-02": "v001"}
    again = ana.rerun(r["db"], p)
    for name, df in again.tables().items():
        pd.testing.assert_frame_equal(df.reset_index(drop=True), tabs[name].reset_index(drop=True), check_dtype=False)


# ---------------------------------------------------------------- local app routes on the real folders (PR 7)
def _app_client(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from optical_trap_gui.server import create_app

    c = TestClient(create_app(db_root=tmp_path / "otc_db", local_overrides_path=tmp_path / "local_overrides.json"))
    assert c.post("/api/database/create").status_code == 200
    return c


def _app_scan(c, raw, session, cal_settings=None):
    body = {"raw_dir": str(raw), "session": session, "import_id": f"w-{session}"}
    if cal_settings:
        body["cal_settings"] = cal_settings
    r = c.post("/api/imports", json=body)
    assert r.status_code == 200, r.text
    iid = f"w-{session}"
    return iid, {i["id"]: i for i in c.get(f"/api/imports/{iid}").json()["items"]}


def _app(c, iid, action, item, **kw):
    return c.post(f"/api/imports/{iid}/items/{action}", json={"item": item, **kw})


@pytest.mark.parametrize("session,folder,flagged", [("2026-11-19", "2026_11_19_9Zipper_unzipping", {"Bead_2"}),
                                                    ("2026-12-02", "2026_12_02_9Zipper_unzipping", set())])
def test_real_pr7_app_import_flags_and_view_before_approve(tmp_path, session, folder, flagged):
    c = _app_client(tmp_path)
    # The flagged set is the previous fit's (selected explicitly since the noise-floor fit became the default, #64).
    iid, items = _app_scan(c, Path(ROOT) / folder / "raw", session, {"fit_model": "aliased_lorentzian"})
    assert list((tmp_path / "otc_db" / "sessions").iterdir()) == []  # scanning writes only staging
    cals = sorted(i for i, it in items.items() if it["kind"] == "calibration")
    assert cals
    first = cals[0]
    r = _app(c, iid, "approve", first)
    assert r.status_code == 409 and "has not been viewed" in r.json()["error"]
    got = set()
    for item in cals:
        assert _app(c, iid, "preview", item).json()["status"] == "viewed"
        tr = c.get(f"/api/imports/{iid}/trace", params={"item": item}).json()
        assert tr["n_samples"] > 0 and tr["n_points"] <= 4000 and tr["power_mw"]
        p = _app(c, iid, "process", item)
        assert p.status_code == 200, p.text
        assert c.get(f"/api/imports/{iid}/figure", params={"item": item}).status_code == 200
        assert len(c.get(f"/api/imports/{iid}/psd", params={"item": item}).json()["freq_hz"]) > 10
        assert p.json()["payload"]["kind"] == "raw_calibration"
        if p.json()["payload"]["cal_flag"]:
            got.add(item.split("/")[0])
    assert got == flagged


def test_real_pr7_app_commit_1202_bead_2_calibration_and_read_it_back(tmp_path):
    c = _app_client(tmp_path)
    # Compared with the CSV, so the previous fit is selected explicitly (the default is the noise-floor fit, #64).
    iid, items = _app_scan(c, Path(ROOT) / "2026_12_02_9Zipper_unzipping" / "raw", "2026-12-02", {"fit_model": "aliased_lorentzian"})
    item = "Bead_2/cal100mw"
    assert item in items
    _app(c, iid, "preview", item)
    rec = _app(c, iid, "process", item).json()["payload"]["fit"]
    _app(c, iid, "approve", item)
    assert c.post(f"/api/imports/{iid}/commit", json={"items": [item]}).json()["committed"] == [item]
    expected = pd.read_csv(Path(ROOT) / "2026_12_02_9Zipper_unzipping" / "calibration"
                           / "calibration_track1_per_bead_2026_12_02.csv").set_index("bead").loc["Bead_2"]
    d = c.get("/api/sessions/2026-12-02/calibration/Bead_2").json()
    assert d["active"]["cal_version"] == "v001" and d["has_figure"] and d["has_psd"]
    assert abs(d["active"]["k_per_mw_clean"] - rec["k_per_mw_clean"]) < 1e-15
    assert abs(d["active"]["k_per_mw_clean"] - expected["k_per_mw_clean"]) < CAL_TOL["k_per_mw_clean"]
    assert c.get("/api/sessions/2026-12-02/calibration/Bead_3").status_code == 409  # not committed: never borrowed
    # a tether run of Bead_2 now processes with Bead_2's own calibration
    run = "Bead_2/tether1_ppt_1000"
    _app(c, iid, "preview", run)
    p = _app(c, iid, "process", run)
    assert p.status_code == 200 and p.json()["payload"]["calibration"]["bead"] == "Bead_2", p.text


# ---------------------------------------------------------------- trace viewer, processing, overrides and refit (PR 8)
def _pr8_client_with_csv_calibration(tmp_path, session, raw, cal):
    """The app on a scratch database, with the session's stored per-bead calibration CSV rows committed as each bead's
    own calibration (so processing reproduces the stored tables exactly)."""
    c = _app_client(tmp_path)
    db = Database.open(tmp_path / "otc_db", local_overrides_path=tmp_path / "local_overrides.json")
    sess = db.add_session(session, raw, files=[])
    for rec in cal.values():
        sess.add_calibration_version(rec)
    return c, db


def _tree(path):
    import hashlib
    return {p.relative_to(path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(path).rglob("*")) if p.is_file()}


def test_real_pr8_1202_bead_2_process_view_override_refit_and_reprocess(tmp_path):
    session, case = "2026-12-02", _processing_cases()["2026-12-02"]
    c, db = _pr8_client_with_csv_calibration(tmp_path, session, case["raw"], {"Bead_2": case["cal"]["Bead_2"]})
    iid, items = _app_scan(c, case["raw"], session)
    run, q = "Bead_2/tether1_ppt_1000", {"bead": "Bead_2", "run": "tether1_ppt_1000"}
    assert _app(c, iid, "preview", run).status_code == 200
    assert _app(c, iid, "process", run).status_code == 200
    staged = pd.DataFrame(c.get(f"/api/imports/{iid}/run", params={"item": run}).json()["cycles"])
    src = pd.read_csv(case["stored"] / "results" / "_all_cycles_raw.csv", low_memory=False)
    src = src[(src.bead == "Bead_2") & (src.run == "tether1_ppt_1000")].reset_index(drop=True)
    assert len(staged) == len(src) == 24 and staged["event"].tolist() == src["event"].tolist()
    ev = src[src["event"]]
    st = staged[staged["event"]].reset_index(drop=True)
    assert st["event_time_s"].tolist() == ev["event_time_s"].tolist()
    assert st["rupture_force_pn"].tolist() == ev["rupture_force_pn"].tolist()
    if PY310:  # numpy.polyfit last bits (see test_real_processing_reproduces_full_precision_cycles_exactly)
        assert st["loading_rate_pn_s"].tolist() == pytest.approx(ev["loading_rate_pn_s"].tolist(), rel=1e-9)
    else:
        assert st["loading_rate_pn_s"].tolist() == ev["loading_rate_pn_s"].tolist()
    for cyc in ev["cycle"]:
        assert c.get(f"/api/imports/{iid}/marks", params={"item": run, "cycle": int(cyc)}).json()["reproduces_stored"] is True
    assert _app(c, iid, "approve", run).status_code == 200
    assert c.post(f"/api/imports/{iid}/commit", json={"items": [run]}).json()["version"] == "v001"
    sess = db.session(session)
    v1 = _tree(sess.dir / "processing" / "v001")
    stored = pd.DataFrame(c.get(f"/api/sessions/{session}/run", params=q).json()["cycles"])
    fe = c.get(f"/api/sessions/{session}/fe", params={**q, "max_points": 3000}).json()
    assert fe["n_points"] <= 3000 and len(fe["cycles"]) >= 24
    assert c.get(f"/api/sessions/{session}/raw-trace", params=q).json()["file"] == "tether1_ppt_1000.dat"
    base = {"reason": "pr8 smoke", "bead": "Bead_2", "tether": "tether1", "run": "tether1_ppt_1000", "processing_version": "v001"}
    assert c.post(f"/api/sessions/{session}/edits", json={**base, "action": "exclude_cycle", "cycle": 2}).status_code == 200
    for row in stored[stored["event"]].to_dict("records"):
        r = c.post(f"/api/sessions/{session}/edits", json={**base, "action": "override_event_time", "cycle": row["cycle"],
                                                            "event_id": row["cycle"], "new_value": {"event_time_s": row["event_time_s"]}})
        assert r.status_code == 200, r.text
        o = r.json()["refit"]["outputs"]
        assert o["rupture_force_pn"] == row["rupture_force_pn"] and o["loading_rate_pn_s"] == row["loading_rate_pn_s"], row["cycle"]
        assert o["lr_r2"] == row["lr_r2"] and o["lr_window_ms"] == row["lr_window_ms"]
    assert _tree(sess.dir / "processing" / "v001") == v1 and sess.verify_processing_version("v001")
    # process again with a changed setting: v002, and v001 is unchanged
    settings = {**c.get(f"/api/imports/{iid}/settings").json()["settings"], "lr_dF_pn": 3.0}
    rp = c.post(f"/api/sessions/{session}/reprocess", json={"settings": settings}).json()
    for a in ("preview", "process", "approve"):
        assert _app(c, rp["import_id"], a, run).status_code == 200
    assert c.post(f"/api/imports/{rp['import_id']}/commit", json={"items": [run]}).json()["version"] == "v002"
    assert _tree(sess.dir / "processing" / "v001") == v1 and sess.verify_processing_version("v002")
    v2 = pd.DataFrame(c.get(f"/api/sessions/{session}/run", params={**q, "version": "v002"}).json()["cycles"])
    assert v2["loading_rate_pn_s"].dropna().tolist() != stored["loading_rate_pn_s"].dropna().tolist()
    eds = c.get(f"/api/sessions/{session}/run", params={**q, "version": "v002"}).json()["edits"]
    assert eds and all(e["check"] for e in eds)  # made on v001: shown for review, not applied to v002


def test_real_pr8_1119_flag_shown_and_survived_hold_has_no_lifetime(tmp_path):
    session, case = "2026-11-19", _processing_cases()["2026-11-19"]
    c, db = _pr8_client_with_csv_calibration(tmp_path, session, case["raw"],
                                             {b: case["cal"][b] for b in ("Bead_2", "Bead_3")})
    iid, items = _app_scan(c, case["raw"], session)
    survived = f"{SURVIVED[0]}/{SURVIVED[1]}"
    b2 = sorted(i for i, it in items.items() if it["kind"] == "run" and i.startswith("Bead_2/")
                and (it["run_type"] or it["suggested_type"]) == "puppet")[0]
    for item in (survived, b2):
        assert _app(c, iid, "preview", item).status_code == 200
        assert _app(c, iid, "process", item).status_code == 200, item
    r2 = c.get(f"/api/imports/{iid}/run", params={"item": b2}).json()
    assert r2["calibration"]["cal_flag"] and r2["cycles"][0]["cal_flag"]
    r3 = c.get(f"/api/imports/{iid}/run", params={"item": survived}).json()
    assert not r3["calibration"]["cal_flag"]
    row = [x for x in r3["cycles"] if x["cycle"] == int(SURVIVED[2])][0]
    assert row["event"] is False and row["censored"] is True and row.get("lifetime_s") is None
    m = c.get(f"/api/imports/{iid}/marks", params={"item": survived, "cycle": int(SURVIVED[2])}).json()
    assert m["label"] == "no_event" and m["lifetime_s"] is None and m["windows"] is None


# ---------------------------------------------------------------- analysis workspace routes (PR 9); select with -k pr9
@pytest.fixture
def pr9_client(processed, tmp_path):
    """The app on a copy of the module's processed database, so edits and saved results never reach other tests."""
    import shutil

    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from optical_trap_gui.server import create_app

    db, out = processed
    if not all(s in out for s in ("2026-11-19", "2026-12-02")):
        pytest.skip("needs both sessions")
    root = tmp_path / "otc_db"
    shutil.copytree(db.root, root)
    ovr = tmp_path / "local_overrides.json"
    return TestClient(create_app(db_root=root, local_overrides_path=ovr)), Database.open(root, local_overrides_path=ovr)


def _pr9_jsonable(x):
    return json.loads(json.dumps(ana._jsonable(x)))


PR9_BOTH = {"2026-11-19": "v001", "2026-12-02": "v001"}


def test_real_pr9_combined_9nt_through_the_routes(pr9_client, dfs_results):
    c, _ = pr9_client
    sel = c.post("/api/analysis/default-selection", json={"sessions": PR9_BOTH}).json()
    assert sel["replicate_label"] == "session_bead_tether"
    out = c.post("/api/analysis/run", json={"selection": sel}).json()
    d = _tag(dfs_results, "9NT_combined")["results"][0]  # the library result the stored-file tests check exactly
    assert [g["n"] for g in out["tables"]["dfs_groups"]] == [28, 47, 21, 17]
    assert out["record"]["fit"] == _pr9_jsonable(d.dfs["fit"])
    assert [g["fstar"] for g in out["tables"]["dfs_groups"]] == [g["fstar"] for g in d.dfs["groups"]]
    assert out["tables"]["dfs_replicates"] == _pr9_jsonable(d.tables()["dfs_replicates"].to_dict("records"))
    assert len(out["tables"]["dfs_events"]) == 28 + 47 + 21 + 17
    for i in (1, 2, 3, 4):
        assert out["captions"][f"fig{i}"].startswith(f"Figure {i}.") and f"Figure {i}" in out["captions"]["summary"]


def test_real_pr9_1119_bead_tether_groups_and_cal_exclusion(pr9_client):
    c, _ = pr9_client
    sel = c.post("/api/analysis/default-selection", json={"sessions": {"2026-11-19": "v001"}}).json()
    sel["replicate_label"] = "bead_tether"
    a = c.post("/api/analysis/run", json={"selection": sel}).json()
    b = c.post("/api/analysis/run", json={"selection": dict(sel, include_cal_flagged=False)}).json()
    assert [g["n"] for g in a["tables"]["dfs_groups"]] == [20, 31, 21, 17]
    assert [g["n"] for g in b["tables"]["dfs_groups"]] == [19, 18, 21, 8]
    assert "calibration-flagged rows excluded" in b["captions"]["fig1"]


def test_real_pr9_constant_force_figure_leaves_off_holds_without_a_hold_force(pr9_client):
    c, _ = pr9_client
    sel = c.post("/api/analysis/default-selection", json={"sessions": PR9_BOTH}).json()
    out = c.post("/api/analysis/run", json={"selection": sel}).json()
    cl, f4 = out["tables"]["constant_lifetimes"], out["series"]["fig4"]
    assert len(cl) == 19 and {x["session"] for x in cl} == {"2026-11-19"}
    assert len(f4["lifetimes"]) == 16 and len(f4["left_off"]) == 3 and f4["n_left_off"] == 3
    assert all(x["hold_mean_force_pn"] is not None for x in f4["lifetimes"])
    assert "3 of the 19 ruptured holds are left off this figure" in out["captions"]["fig4"]
    for rows in (cl, f4["lifetimes"], f4["left_off"]):
        assert (SURVIVED[0], SURVIVED[1], int(SURVIVED[2])) not in {(x["bead"], x["run"], x["cycle"]) for x in rows}


def test_real_pr9_links_resolve_to_the_cycle(pr9_client):
    c, _ = pr9_client
    sel = c.post("/api/analysis/default-selection", json={"sessions": PR9_BOTH}).json()
    out = c.post("/api/analysis/run", json={"selection": sel}).json()
    for e in (out["tables"]["dfs_events"][0], out["tables"]["dfs_events"][-1], out["tables"]["constant_lifetimes"][0]):
        r = c.get(f"/api/sessions/{e['session']}/run", params={"bead": e["bead"], "run": e["run"], "version": e["processing_version"]}).json()
        assert r["version"] == "v001" and e["cycle"] in [x["cycle"] for x in r["cycles"]]


def test_real_pr9_refit_at_the_automatic_time_changes_nothing_and_a_moved_time_one_row(pr9_client):
    from optical_trap_gui.core import refit as rf

    c, db = pr9_client
    session = "2026-12-02"
    sel = c.post("/api/analysis/default-selection", json={"sessions": PR9_BOTH}).json()
    base = c.post("/api/analysis/run", json={"selection": sel}).json()
    s = db.session(session)
    cyc = s.read_table("cycles", "v001")
    row = cyc[(cyc.bead == "Bead_2") & (cyc.run == "tether1_ppt_1000") & (cyc.event == True)].sort_values("cycle").iloc[0].to_dict()  # noqa: E712
    ed = {"reason": "pr9 smoke", "bead": "Bead_2", "tether": row["tether"], "run": "tether1_ppt_1000", "processing_version": "v001",
          "action": "override_event_time", "cycle": int(row["cycle"]), "event_id": int(row["cycle"])}
    r = c.post(f"/api/sessions/{session}/edits", json={**ed, "new_value": {"event_time_s": row["event_time_s"]}})
    assert r.status_code == 200, r.text
    eid = r.json()["edit"]["edit_id"]
    same = c.post("/api/analysis/run", json={"selection": sel}).json()
    assert same["tables"]["dfs_groups"] == base["tables"]["dfs_groups"] and same["record"]["fit"] == base["record"]["fit"]
    assert [e for e in same["record"]["edits"] if e["edit_id"] == eid][0]["effect"].startswith("refit applied")
    k = lambda e: (e["session"], e["bead"], e["run"], e["cycle"])  # noqa: E731
    assert [e["refit_edit_id"] for e in same["tables"]["dfs_events"] if k(e) == (session, "Bead_2", "tether1_ppt_1000", int(row["cycle"]))] == [eid]
    # undo it, then move the time: only that event's row changes
    assert c.post(f"/api/sessions/{session}/edits/{eid}/undo", json={"reason": "pr9 smoke"}).status_code == 200
    w = rf.cycle_window(s.read_table("fe/Bead_2_tether1_ppt_1000", "v001"), row)
    import numpy as np
    new_t = float(w.tv[int(np.searchsorted(w.tv, row["event_time_s"])) - 40])
    assert c.post(f"/api/sessions/{session}/edits", json={**ed, "new_value": {"event_time_s": new_t}}).status_code == 200
    moved = c.post("/api/analysis/run", json={"selection": sel}).json()
    a = {k(e): e for e in base["tables"]["dfs_events"]}
    b = {k(e): e for e in moved["tables"]["dfs_events"]}
    changed = [x for x in a if x in b and (a[x]["rupture_force_pn"], a[x]["loading_rate_pn_s"]) != (b[x]["rupture_force_pn"], b[x]["loading_rate_pn_s"])]
    assert changed == [(session, "Bead_2", "tether1_ppt_1000", int(row["cycle"]))]


def test_real_pr9_save_reopen_and_rerun(pr9_client):
    c, _ = pr9_client
    sel = c.post("/api/analysis/default-selection", json={"sessions": PR9_BOTH, "name": "combined"}).json()
    n = c.post("/api/analysis/results", json={"selection": sel, "figure_options": {"colour_by": "session"}}).json()["name"]
    live = c.post("/api/analysis/run", json={"selection": sel}).json()
    o = c.get(f"/api/analysis/results/{n}").json()
    assert o["series"] == live["series"] and o["record"]["figure_options"] == {"colour_by": "session"}
    assert c.post(f"/api/analysis/results/{n}/rerun").json()["tables_match"] is True


# ---------------------------------------------------------------- exports and the offline viewer (PR 10); select with -k pr10
def test_real_pr10_export_of_the_saved_combined_result(pr9_client, tmp_path):
    import re

    import pandas as pd

    c, db = pr9_client
    sel = c.post("/api/analysis/default-selection", json={"sessions": PR9_BOTH, "name": "combined_9NT"}).json()
    n = c.post("/api/analysis/results", json={"selection": sel, "figure_options": {"colour_by": "session"}}).json()["name"]
    before = _tree(db.root)
    dest = tmp_path / "export_combined"
    r = c.post(f"/api/analysis/results/{n}/export", json={"dest": str(dest)})
    assert r.status_code == 200, r.text
    assert _tree(db.root) == before and not (db.root / "analysis" / "exports").exists()
    files = r.json()["files"]
    assert {f.split("/")[0] for f in files} == {"README.md", "analysis.json", "viewer.html", "figures", "tables"}
    assert all(f.split(".")[-1] in ("md", "json", "html", "png", "svg", "pdf", "csv", "parquet") for f in files)  # no raw files
    res = db.root / "analysis" / "results" / n
    assert (dest / "analysis.json").read_bytes() == (res / "analysis.json").read_bytes()
    assert pd.read_csv(dest / "tables" / "dfs_groups.csv")["n"].tolist() == [28, 47, 21, 17]
    cl = pd.read_csv(dest / "tables" / "constant_lifetimes.csv")
    left = pd.read_csv(dest / "tables" / "figure4_left_off.csv")
    assert len(cl) == 19 and len(left) == 3 and set(left["session"]) == {"2026-11-19"}
    for rows in (cl, left):
        assert (SURVIVED[0], SURVIVED[1], int(SURVIVED[2])) not in set(zip(rows["bead"], rows["run"], rows["cycle"]))
    html = (dest / "viewer.html").read_text()
    data = json.loads(re.search(r'<script id="otc-export-data" type="application/json">(.*?)</script>', html, re.S).group(1))
    assert len(data["series"]["fig4"]["lifetimes"]) == 16 and data["series"]["fig4"]["n_left_off"] == 3
    assert "3 of the 19 ruptured holds are left off this figure" in data["captions"]["fig4"]
    readme = (dest / "README.md").read_text()
    for i in (1, 2, 3, 4):
        assert f"Figure {i}" in data["captions"]["summary"]
        assert readme.index(f"![Figure {i}]") < readme.index(data["captions"][f"fig{i}"])
    rec = json.loads((res / "analysis.json").read_text())
    for s, v in rec["sources"].items():
        assert v["tables"]["rupture_table"] in readme
