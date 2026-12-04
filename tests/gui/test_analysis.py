"""Analysis library (PR 6) on synthetic rupture tables: explicit selections, rate groups and splits, the KDE peak, the
lifetime transform, constant-force lifetimes, calibration-flag exclusion, replicates across sessions, edits as a view,
saved results and reruns, and the CLI. No experimental data is used."""

import json
import math

import numpy as np
import pandas as pd
import pytest

from optical_trap_gui import cli
from optical_trap_gui.core import analysis as A
from optical_trap_gui.core import processing as proc

S1, S2 = "2026-01-05", "2026-01-06"


def _rows(session, bead, tether, run, rate, forces, lrs, *, cal_flag="", qc="", start=0, kind="dynamic"):
    out = []
    for i, (f, lr) in enumerate(zip(forces, lrs)):
        out.append(dict(session=session, bead=bead, tether=tether, run=run, cycle=start + i, experiment_type=kind,
                        commanded_rate_param=float(rate), event=True, rupture_force_pn=f, loading_rate_pn_s=lr,
                        det_rise_nm=40.0, event_extension_nm=3500.0, lifetime_s=np.nan, censored=np.nan,
                        hold_mean_force_pn=np.nan, already_open=False, no_event=False, cal_flag=cal_flag, qc_flags=qc))
    return out


def _table(rows):
    t = pd.DataFrame(rows)
    for c in proc.RUPTURE_TABLE_COLUMNS:
        if c not in t.columns:
            t[c] = np.nan
    return t[proc.RUPTURE_TABLE_COLUMNS]


def s1_rows():
    rows = []
    rows += _rows(S1, "Bead_2", "tether1", "tether1_ppt_100", 100, [9.1, 9.6, 10.2, 10.4, 11.0], [80, 95, 100, 105, 120],
                  cal_flag="cal: 2 sentinel frames")
    rows += _rows(S1, "Bead_3", "tether1", "tether1_ppt_100", 100, [8.2, 8.8, 9.3, 9.9], [90, 98, 101, 110])
    rows += _rows(S1, "Bead_2", "tether1", "tether1_ppt_1000", 1000, [13.0, 13.5, 14.2, 14.8], [900, 950, 1010, 1100],
                  cal_flag="cal: 2 sentinel frames")
    rows += _rows(S1, "Bead_3", "tether1", "tether1_ppt_1000", 1000, [12.1, 12.4, 13.3, 13.9, 14.4], [850, 930, 1000, 1040, 1200],
                  qc="lr_r2_lt_0.5")
    # an event with a small extension jump, a non-event, and an event with no loading rate: never in DFS
    small = _rows(S1, "Bead_3", "tether1", "tether1_ppt_1000", 1000, [30.0], [1000], start=5)[0]
    small["det_rise_nm"] = 5.0
    small["event_extension_nm"] = -1.0
    none = _rows(S1, "Bead_3", "tether1", "tether1_ppt_1000", 1000, [31.0], [1000], start=6)[0]
    none.update(event=False, no_event=True)
    nolr = _rows(S1, "Bead_3", "tether1", "tether1_ppt_1000", 1000, [32.0], [np.nan], start=7)[0]
    rows += [small, none, nolr]
    # constant force: a ruptured hold, a survived hold, an already-open hold
    c = _rows(S1, "Bead_3", "tether2", "tether2_ppt_constant_5pN", 0, [6.0, np.nan, np.nan], [np.nan] * 3, kind="constant")
    c[0].update(lifetime_s=0.8, censored=False, hold_mean_force_pn=5.123456789)
    c[1].update(event=False, censored=True, hold_duration_s=5.0)
    c[2].update(event=False, already_open=True)
    return rows + c


def s2_rows():
    return (_rows(S2, "Bead_2", "tether1", "tether1_ppt_100", 100, [10.5, 11.1, 11.7], [100, 102, 104])
            + _rows(S2, "Bead_2", "tether1", "tether1_ppt_1000", 1000, [15.0, 15.5, 16.1], [1000, 1020, 1050]))


@pytest.fixture
def adb(db, tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    for label, rows in ((S1, s1_rows()), (S2, s2_rows())):
        s = db.add_session(label, raw, files=[])
        t = _table(rows)
        s.new_processing_version({"source": "synthetic"}, {"rupture_table": t, "cycles": t})
    return db


def sel(db, *sessions, **kw):
    s = A.default_selection(db, sessions or (S1,))
    return s.replace(**kw) if kw else s


# ---------------------------------------------------------------- the selection is explicit
def test_analysis_refuses_a_call_without_a_selection(adb):
    with pytest.raises(A.AnalysisError):
        A.analyse(adb, None)
    with pytest.raises(A.AnalysisError, match="include_cal_flagged"):
        A.Selection.from_dict({"sessions": {S1: "v001"}, "experiment_types": ["dynamic"], "rate_groups": [{"label": 100, "rates": [100]}],
                               "include_qc_flagged": True})
    with pytest.raises(A.AnalysisError, match="processing version"):
        A.Selection(sessions={S1: ""}, experiment_types=("dynamic",), rate_groups=(A.RateGroup(100, (100,)),),
                    include_cal_flagged=True, include_qc_flagged=True)
    with pytest.raises(A.AnalysisError, match="rate groups"):
        A.Selection(sessions={S1: "v001"}, experiment_types=("dynamic",), rate_groups=(), include_cal_flagged=True,
                    include_qc_flagged=True)


def test_two_selections_give_two_event_sets_and_two_group_sets(adb):
    a = A.analyse(adb, sel(adb))
    b = A.analyse(adb, sel(adb, rate_groups=[A.RateGroup(1000, (1000,))], replicates=[(S1, "Bead_3", "tether1")]))
    assert [(g["rate"], g["n"]) for g in a.dfs["groups"]] == [(100, 9), (1000, 9)]
    assert [(g["rate"], g["n"]) for g in b.dfs["groups"]] == [(1000, 5)]
    assert b.dfs["groups"][0]["replicates"] == f"{S1} Bead_3 tether1"


def test_defaults_are_the_stored_9nt_defaults(adb):
    s = sel(adb)
    assert s.sessions == {S1: "v001"} and s.experiment_types == ("dynamic", "constant")
    assert s.rate_groups == (A.RateGroup(100, (100,)), A.RateGroup(1000, (1000,)))
    assert (s.include_cal_flagged, s.include_qc_flagged, s.min_dz_nm, s.min_pre_event_extension_nm) == (True, True, 20.0, None)
    assert (s.bin_width_pn, s.min_n_fit, s.weighted_fit, s.kbt_pn_nm) == (1.0, 3, True, 4.11)
    assert s.replicate_label == "session_bead_tether"
    assert A.Selection.from_dict(json.loads(json.dumps(s.to_dict()))) == s


# ---------------------------------------------------------------- grouping
def test_group_by_rate_and_a_custom_split(adb):
    groups = A.split_rate_group(sel(adb).rate_groups, 1000, by="bead", values=["Bead_2", "Bead_3"])
    assert [g.label for g in groups] == [100, "1000 Bead_2", "1000 Bead_3"]
    r = A.analyse(adb, sel(adb, rate_groups=groups))
    by = {g["rate"]: g for g in r.dfs["groups"]}
    assert by["1000 Bead_2"]["n"] == 4 and by["1000 Bead_3"]["n"] == 5
    assert by["1000 Bead_2"]["median_lr"] == float(np.median([900, 950, 1010, 1100]))
    assert by["1000 Bead_3"]["median_lr"] == float(np.median([850, 930, 1000, 1040, 1200]))
    assert by[100]["median_lr"] == float(np.median([80, 95, 100, 105, 120, 90, 98, 101, 110]))
    # a custom group that pools two rates
    r2 = A.analyse(adb, sel(adb, rate_groups=[A.RateGroup("all", (100, 1000))]))
    assert [(g["rate"], g["n"]) for g in r2.dfs["groups"]] == [("all", 18)]


def test_overlapping_rate_groups_are_refused(adb):
    s = sel(adb, rate_groups=[A.RateGroup("a", (100,)), A.RateGroup("b", (100, 1000))])
    with pytest.raises(A.AnalysisError, match="one group only"):
        A.analyse(adb, s)


def test_min_dz_and_pre_event_extension_are_selection_fields(adb):
    assert sum(g["n"] for g in A.analyse(adb, sel(adb)).dfs["groups"]) == 18
    assert sum(g["n"] for g in A.analyse(adb, sel(adb, min_dz_nm=None)).dfs["groups"]) == 19  # the 5 nm jump comes back
    assert sum(g["n"] for g in A.analyse(adb, sel(adb, min_dz_nm=None, min_pre_event_extension_nm=0.0)).dfs["groups"]) == 18
    assert A.analyse(adb, sel(adb, min_pre_event_extension_nm=4000.0)).dfs["groups"] == []


# ---------------------------------------------------------------- estimators
def test_fstar_is_the_kde_peak_and_its_error_is_the_bandwidth():
    x = np.random.default_rng(3).normal(10.0, 1.0, 200)
    k = A.ksdensity(x)
    bw = A.ks_bandwidth(x)
    assert k["bw"] == bw == float(np.median(np.abs(x - np.median(x))) / 0.6745) * (4 / 600) ** 0.2
    lo, hi = x.min() - 3 * bw, x.max() + 3 * bw
    fine = np.linspace(lo, hi, 200001)
    peak = fine[np.argmax(A.kde_at(x, bw, fine))]
    assert abs(k["fstar"] - peak) <= (hi - lo) / 4000  # one step of the 4001-point grid
    assert len(k["grid"]) == len(k["dens"]) == 100
    assert A.ks_bandwidth([5.0, 5.0, 5.0]) == 1.0
    assert A.ks_bandwidth([5.0, 5.0, 5.0, 6.0]) == 1.0 * (4 / 12) ** 0.2  # MAD 0 -> range


def test_lifetime_transform_is_exact_and_keeps_single_event_bins():
    F = [0.2, 0.5, 1.3, 1.4, 1.6, 2.7]
    rows = [dict(mode="dynamic", event=True, det_rise_nm=50.0, loading_rate_pn_s=100.0, rupture_force_pn=f, rate=100, bead="B",
                 tether="t", _rep="B t") for f in F]
    d = A.run_dfs(rows, [A.RateGroup(100, (100,))], dF=1.0, min_n=3)
    t = [(x["bin_centre_pn"], x["n_i"], x["n_tail"], x["tau_s"]) for x in d["transform"]]
    assert t == [(0.5, 2, 6, 1.0 / 100.0 * 6 / 2), (1.5, 3, 4, 1.0 / 100.0 * 4 / 3), (2.5, 1, 1, 1.0 / 100.0 * 1 / 1)]
    h = [(x["bin_centre_pn"], x["n_i"], x["density_per_pn"]) for x in d["histograms"]]
    assert h == [(0.5, 2, 2 / 6), (1.5, 3, 3 / 6), (2.5, 1, 1 / 6)]
    d2 = A.run_dfs(rows, [A.RateGroup(100, (100,))], dF=0.5, min_n=3)
    assert [x["n_i"] for x in d2["transform"]] == [1, 1, 2, 1, 1]


def test_bell_fit_and_notes(adb):
    r = A.analyse(adb, sel(adb))
    fit = r.dfs["fit"]
    assert fit["n_groups"] == 2 and fit["f_beta_pn"] > 0 and fit["x_beta_nm"] == 4.11 / fit["f_beta_pn"]
    for x in r.dfs["transform"]:
        assert x["tau_bell_fit_s"] == math.exp(-x["bin_centre_pn"] / fit["f_beta_pn"]) / fit["koff_per_s"]
    r3 = A.analyse(adb, sel(adb, min_n_fit=6, replicates=[(S1, "Bead_3", "tether1")]))
    assert r3.dfs["fit"] is None and all("not used in the fit" in g["note"] for g in r3.dfs["groups"])
    assert all("single replicate" in g["note"] for g in r3.dfs["groups"])
    assert r3.dfs["transform"] == []


# ---------------------------------------------------------------- calibration flag, QC flags, constant force
def test_excluding_cal_flagged_rows_drops_those_rows_only(adb):
    a = A.load_rows(adb, sel(adb))[0]
    b = A.load_rows(adb, sel(adb, include_cal_flagged=False))[0]
    key = lambda r: (r["session"], r["bead"], r["run"], r["cycle"])  # noqa: E731
    assert {key(r) for r in a} - {key(r) for r in b} == {key(r) for r in a if r["calflag"]}
    assert all(r["bead"] == "Bead_2" for r in a if r["calflag"]) and not any(r["calflag"] for r in b)
    q = A.load_rows(adb, sel(adb, include_qc_flagged=False))[0]
    assert {key(r) for r in a} - {key(r) for r in q} == {key(r) for r in a if r["flags"]}


def test_constant_force_uses_ruptured_in_hold_lifetimes_only(adb):
    r = A.analyse(adb, sel(adb))
    c = r.constant
    assert list(zip(c.run, c.cycle)) == [("tether2_ppt_constant_5pN", 0)]
    assert c.lifetime_s.tolist() == [0.8] and c.hold_mean_force_pn.tolist() == [5.123456789]  # full precision
    assert r.constant_bins is None
    rb = A.analyse(adb, sel(adb, hold_force_bin_pn=0.5))
    assert rb.constant_bins.to_dict("records") == [dict(bin_width_pn=0.5, bin_centre_pn=5.25, n=1, median_hold_force_pn=5.123456789,
                                                        median_lifetime_s=0.8, mean_lifetime_s=0.8)]
    assert A.analyse(adb, sel(adb, experiment_types=["dynamic"])).constant.empty
    assert A.analyse(adb, sel(adb, experiment_types=["constant"])).dfs["groups"] == []


# ---------------------------------------------------------------- replicates across sessions
def test_same_bead_name_in_two_sessions_is_two_replicates_unless_pooled(adb):
    r = A.analyse(adb, sel(adb, S1, S2))
    g100 = r.dfs["groups"][0]
    assert g100["n_replicates"] == 3
    assert g100["replicates"] == f"{S1} Bead_2 tether1; {S1} Bead_3 tether1; {S2} Bead_2 tether1"
    pooled = A.analyse(adb, sel(adb, S1, S2, replicate_pools={"Bead_2 both days": [(S1, "Bead_2", "tether1"), (S2, "Bead_2", "tether1")]}))
    assert pooled.dfs["groups"][0]["replicates"] == f"{S1} Bead_3 tether1; Bead_2 both days"
    reps = {(x["rate"], x["replicate"]): x["n"] for x in pooled.dfs["replicates"]}
    assert reps[(100, "Bead_2 both days")] == 8
    with pytest.raises(A.AnalysisError, match="more than one pool"):
        sel(adb, S1, S2, replicate_pools={"a": [(S1, "Bead_2", "tether1")], "b": [(S1, "Bead_2", "tether1")]})


# ---------------------------------------------------------------- edits as a view
def test_exclude_cycle_edit_is_applied_as_a_view_and_recorded(adb):
    s = adb.session(S1)
    before = s.processing_info("v001")["tables"]
    eid = s.add_edit("exclude_cycle", "bad trace", bead="Bead_3", tether="tether1", run="tether1_ppt_100", cycle=0,
                     processing_version="v001")
    r = A.analyse(adb, sel(adb))
    assert [(g["rate"], g["n"]) for g in r.dfs["groups"]] == [(100, 8), (1000, 9)]
    rec = [e for e in r.edits if e["edit_id"] == eid][0]
    assert rec["effect"] == "cycle excluded" and rec["n_rows"] == 1
    assert s.processing_info("v001")["tables"] == before and s.verify_processing_version("v001")
    assert len(s.read_table("rupture_table", "v001")) == len(s1_rows())
    # the view can be switched off, and an undone edit has no effect
    assert sum(g["n"] for g in A.analyse(adb, sel(adb, apply_edits=False)).dfs["groups"]) == 18
    s.undo_edit(eid, "trace is fine")
    assert sum(g["n"] for g in A.analyse(adb, sel(adb)).dfs["groups"]) == 18


def test_other_edits(adb):
    s = adb.session(S1)
    s.add_edit("mark_no_event", "noise", bead="Bead_3", tether="tether1", run="tether1_ppt_1000", cycle=0)
    s.add_edit("flag_calibration", "drift", bead="Bead_3")
    t = s.read_table("rupture_table", "v001")
    s.new_processing_version({"source": "synthetic"}, {"rupture_table": t, "cycles": t}, activate=False)
    s.add_edit("exclude_run", "wrong buffer", bead="Bead_2", tether="tether1", run="tether1_ppt_100", processing_version="v002")
    r = A.analyse(adb, sel(adb))
    assert [(g["rate"], g["n"]) for g in r.dfs["groups"]] == [(100, 9), (1000, 8)]
    eff = {e["action"]: e["effect"] for e in r.edits}
    assert eff["exclude_run"].startswith("not applied: made on v002")
    assert eff["mark_no_event"] == "mark_no_event" and eff["flag_calibration"] == "flag_calibration"
    rows = A.load_rows(adb, sel(adb, include_cal_flagged=False))[0]
    assert not any(r["bead"] == "Bead_3" for r in rows) and not any(r["bead"] == "Bead_2" for r in rows)


# ---------------------------------------------------------------- results, reruns, presets
def test_saved_results_are_immutable_and_can_be_rerun(adb):
    s = sel(adb, S1, S2, name="both days")
    r = A.analyse(adb, s)
    p1 = A.save_result(adb, r)
    p2 = A.save_result(adb, A.analyse(adb, s.replace(bin_width_pn=0.5)))
    assert p1 != p2 and p1.parent == p2.parent == adb.root / "analysis" / "results"
    rec, tabs = A.load_result(p1)
    assert rec["selection"] == s.to_dict()
    assert {k: v["processing_version"] for k, v in rec["sources"].items()} == {S1: "v001", S2: "v001"}
    assert rec["sources"][S1]["tables"]["rupture_table"] == [t for t in adb.session(S1).processing_info("v001")["tables"]
                                                             if t["name"] == "rupture_table"][0]["sha256"]
    assert rec["code_version"]["package"] and rec["fit"]["f_beta_pn"] == r.dfs["fit"]["f_beta_pn"]
    assert set(tabs) == {"dfs_groups", "dfs_replicates", "lifetime_transform", "histograms", "kde_curves", "constant_lifetimes",
                         "dfs_events"}
    assert len(tabs["kde_curves"]) == 200
    again = A.rerun(adb, p1)
    for name, df in again.tables().items():
        pd.testing.assert_frame_equal(df.reset_index(drop=True), tabs[name].reset_index(drop=True), check_dtype=False)
    assert A.load_result(p1)[0] == rec  # the second result left the first unchanged


def test_preset_roundtrip(adb):
    s = sel(adb, S1, S2, rate_groups=A.split_rate_group(sel(adb).rate_groups, 1000, "session", [S1, S2]))
    A.save_preset(adb, s, "split 1000 by day")
    assert A.load_preset(adb, "split 1000 by day") == s


def test_nine_nt_files_shape(adb):
    d, e, u = (A.analyse(adb, x) for x in A.nine_nt_selections(sel(adb)))
    f = A.nine_nt_dfs_files(d, e, u)
    sm = pd.read_csv(pd.io.common.BytesIO(f["summary"]))
    assert list(sm.columns)[:4] == ["scenario", "level", "rate", "replicate"]
    assert set(sm.scenario) == {"default filters", "excluding rows with a calibration flag"}
    assert f["fit"]["default_filters"] == dict(dF=1.0, min_dz=20.0, min_n=3, weighted=True, exclude_cal_flagged=False)
    assert f["fit"]["sensitivity_excluding_calibration_flagged"]["params"]["exclude_cal_flagged"] is True
    assert "constant_force_runs" not in f["fit"]
    json.dumps(f["fit"], allow_nan=False)


# ---------------------------------------------------------------- CLI
def test_cli_selection_then_analyze(adb, tmp_path, capsys):
    selp, out = tmp_path / "sel.json", tmp_path / "tables"
    base = ["--db", str(adb.root)]
    assert cli.main(base + ["analysis-selection", "--session", S1, "--session", S2, "--name", "cli", "--out", str(selp)]) == 0
    d = json.loads(selp.read_text())
    d["include_cal_flagged"] = False
    selp.write_text(json.dumps(d))
    assert cli.main(base + ["analyze", "--selection", str(selp), "--save", "--out-dir", str(out),
                            "--nine-nt-files", str(tmp_path / "nine"), "--tag", "T"]) == 0
    text = capsys.readouterr().out
    assert "Bell-Evans" in text and "saved:" in text
    g = pd.read_csv(out / "dfs_groups.csv")
    assert g.n.tolist() == [7, 8]  # Bead_3 of day 1 and Bead_2 of day 2
    assert (tmp_path / "nine" / "dfs_fit_T.json").is_file()
    assert len(list((adb.root / "analysis" / "results").iterdir())) == 1
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"sessions": {S1: "v001"}}))
    assert cli.main(base + ["analyze", "--selection", str(bad)]) == 2
