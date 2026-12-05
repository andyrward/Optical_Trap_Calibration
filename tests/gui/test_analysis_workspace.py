"""Analysis workspace (PR 9): the /api/analysis/* routes, the event keys and dfs_events table, the figure series and
captions, links to the trace viewer, presets with figure options, and saved results. Synthetic data only: the rupture
tables of test_analysis.py and synthetic raw folders processed through staging. The routes must return exactly what
the PR 6 library returns for the selection sent."""

import json
import math

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from optical_trap_gui.core import analysis as A
from optical_trap_gui.core import analysis_figures as AF
from optical_trap_gui.core import refit as rf
from optical_trap_gui.server import create_app

from . import synthetic_processing as sp
from .test_analysis import S1, S2, _rows, _table, s1_rows, s2_rows
from .test_processing_staging import calibrated_session, stage, tree_digest

V = {S1: "v001", S2: "v001"}


def _extra_constant_rows():
    """A ruptured hold with no hold mean force (it broke before any settled sample) and an event before hold start."""
    c = _rows(S1, "Bead_3", "tether2", "tether2_ppt_constant_5pN", 0, [7.0, 6.5], [np.nan] * 2, kind="constant", start=3)
    c[0].update(lifetime_s=0.05, censored=False, hold_mean_force_pn=np.nan)
    c[1].update(lifetime_s=np.nan, censored=False, event_before_hold_start=True)
    return c


@pytest.fixture
def wdb(db, tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    for label, rows in ((S1, s1_rows() + _extra_constant_rows()), (S2, s2_rows())):
        s = db.add_session(label, raw, files=[])
        t = _table(rows)
        s.new_processing_version({"source": "synthetic"}, {"rupture_table": t, "cycles": t})
    return db


@pytest.fixture
def client(wdb, tmp_path):
    return TestClient(create_app(db_root=wdb.root, local_overrides_path=tmp_path / "local_overrides.json"))


def _sel(db, **kw):
    s = A.default_selection(db, [S1, S2])
    return s.replace(**kw) if kw else s


def _frames_equal(route_rows, df):
    got = pd.DataFrame(route_rows, columns=list(df.columns)) if route_rows else pd.DataFrame(columns=list(df.columns))
    want = pd.DataFrame(json.loads(json.dumps(A._jsonable(df.to_dict("records")), allow_nan=True)), columns=list(df.columns))
    assert len(got) == len(want)
    for c in df.columns:
        for a, b in zip(got[c].tolist(), want[c].tolist()):
            if isinstance(b, float) and (b is None or math.isnan(b)):
                assert a is None or (isinstance(a, float) and math.isnan(a)), c
            else:
                assert a == b, (c, a, b)


# ---------------------------------------------------------------- explicit selection; nothing written by a run
def test_run_refuses_a_selection_without_the_required_fields(client, wdb):
    full = _sel(wdb).to_dict()
    for k in ("sessions", "experiment_types", "rate_groups", "include_cal_flagged", "include_qc_flagged"):
        bad = {kk: vv for kk, vv in full.items() if kk != k}
        r = client.post("/api/analysis/run", json={"selection": bad})
        assert r.status_code == 400 and k in r.json()["error"]


def test_offer_defaults_returns_the_library_defaults_and_writes_nothing(client, wdb):
    before = tree_digest(wdb.root)
    r = client.post("/api/analysis/default-selection", json={"sessions": V})
    assert r.status_code == 200 and r.json() == A.default_selection(wdb, [S1, S2], versions=V).to_dict()
    assert client.post("/api/analysis/run", json={"selection": r.json()}).status_code == 200
    assert client.post("/api/analysis/inventory", json={"sessions": V}).status_code == 200
    assert tree_digest(wdb.root) == before
    assert client.post("/api/analysis/default-selection", json={}).status_code == 400


def test_route_numbers_equal_the_library_exactly(client, wdb):
    sel = _sel(wdb, include_cal_flagged=False)
    out = client.post("/api/analysis/run", json={"selection": sel.to_dict()}).json()
    res = A.analyse(wdb, sel)
    assert out["record"]["fit"] == json.loads(json.dumps(A._jsonable(res.record()["fit"])))
    for name, df in res.tables().items():
        _frames_equal(out["tables"][name], df)


# ---------------------------------------------------------------- event keys
def test_dfs_events_rows_match_rupture_table_rows_and_old_tables_are_unchanged(wdb):
    res = A.analyse(wdb, _sel(wdb))
    ev = res.tables()["dfs_events"]
    assert len(ev) == sum(g["n"] for g in res.dfs["groups"])
    for s in (S1, S2):
        rt = wdb.session(s).read_table("rupture_table", "v001")
        for e in ev[ev.session == s].to_dict("records"):
            m = rt[(rt.bead == e["bead"]) & (rt.run == e["run"]) & (rt.cycle == e["cycle"])]
            assert len(m) == 1 and e["processing_version"] == "v001"
            assert float(m.rupture_force_pn.iloc[0]) == e["rupture_force_pn"]
            assert float(m.loading_rate_pn_s.iloc[0]) == e["loading_rate_pn_s"]
            assert pd.isna(e["refit_edit_id"])
    # the estimators read F, LR and replicate only: the same events stripped to those keys give identical statistics
    full = A.group_events(A.load_rows(wdb, res.selection)[0], res.selection.rate_groups, res.selection.min_dz_nm)
    bare = {k: [dict(F=e["F"], lr=e["lr"], rep=e["rep"]) for e in v] for k, v in full.items()}
    same = lambda a, b: json.dumps(A._jsonable(a), sort_keys=True, default=list) == json.dumps(A._jsonable(b), sort_keys=True, default=list)  # noqa: E731
    assert same(A.group_stats(full, 3), A.group_stats(bare, 3))
    assert same(A.replicate_stats(full, 4), A.replicate_stats(bare, 4))
    assert {e["group"] for e in ev.to_dict("records")} == {str(g["rate"]) for g in res.dfs["groups"]}


def test_malformed_requests_are_refused_with_a_message_not_a_server_error(client, wdb):
    groups = [g.to_dict() for g in _sel(wdb).rate_groups]
    for rate in (None, "abc", True, 1.5, [100]):
        body = {"rate_groups": groups, "by": "bead", "values": ["Bead_2"]}
        if rate is not None:
            body["rate"] = rate
        r = client.post("/api/analysis/split-rate-group", json=body)
        assert r.status_code == 400 and "whole number" in r.json()["error"], rate
    r = client.post("/api/analysis/split-rate-group", json={"rate_groups": [{"label": 1}], "rate": 100, "values": ["Bead_2"]})
    assert r.status_code == 400 and "rate group" in r.json()["error"]
    full = _sel(wdb).to_dict()
    for k, v in (("include_cal_flagged", None), ("weighted_fit", "yes"), ("min_n_fit", None), ("bin_width_pn", None),
                 ("kbt_pn_nm", None), ("replicate_min_n_kde", None),
                 ("hold_force_bin_pn", -1), ("rate_groups", [{"label": 1}])):
        for route in ("/api/analysis/run", "/api/analysis/results"):
            r = client.post(route, json={"selection": {**full, k: v}, "name": "x"})
            assert r.status_code == 400 and r.json()["error"], (k, route)
    assert client.post("/api/analysis/presets", json={"selection": {**full, "min_n_fit": None}, "name": "x"}).status_code == 400
    assert client.get("/api/analysis/presets").json() == [] and client.get("/api/analysis/results").json() == []


# ---------------------------------------------------------------- rate groups, pooling, flags
def test_split_route_and_overlap_refused(client, wdb):
    groups = [g.to_dict() for g in _sel(wdb).rate_groups]
    r = client.post("/api/analysis/split-rate-group", json={"rate_groups": groups, "rate": 100, "by": "bead", "values": ["Bead_2", "Bead_3"]})
    assert r.status_code == 200
    labels = [g["label"] for g in r.json()]
    assert "100 Bead_2" in labels and "100 Bead_3" in labels and 100 not in labels
    sel = _sel(wdb).to_dict()
    sel["rate_groups"] = r.json()
    out = client.post("/api/analysis/run", json={"selection": sel}).json()
    assert {g["group"] for g in out["series"]["fig3"]["groups"]} >= {"100 Bead_2", "100 Bead_3"}
    sel["rate_groups"] = groups + [{"label": "dup", "rates": [100]}]
    assert client.post("/api/analysis/run", json={"selection": sel}).status_code == 400


def test_pooling_keeps_sessions_apart_unless_a_named_pool(client, wdb):
    sel = _sel(wdb).to_dict()
    reps = {r["replicate"] for r in client.post("/api/analysis/run", json={"selection": sel}).json()["tables"]["dfs_replicates"]}
    assert any(S1 in r and "Bead_2" in r for r in reps) and any(S2 in r and "Bead_2" in r for r in reps)
    out = client.post("/api/analysis/run", json={"selection": sel}).json()
    assert "session + bead + tether" in out["captions"]["fig1"]
    sel2 = dict(sel, replicate_label="bead_tether")
    out2 = client.post("/api/analysis/run", json={"selection": sel2}).json()
    assert "bead + tether" in out2["captions"]["fig1"] and "session + bead" not in out2["captions"]["fig1"]


def test_cal_flag_exclusion_drops_those_rows_only(client, wdb):
    a = client.post("/api/analysis/run", json={"selection": _sel(wdb).to_dict()}).json()["tables"]["dfs_events"]
    b = client.post("/api/analysis/run", json={"selection": _sel(wdb, include_cal_flagged=False).to_dict()}).json()["tables"]["dfs_events"]
    key = lambda e: (e["session"], e["bead"], e["run"], e["cycle"])  # noqa: E731
    assert {key(e) for e in a} - {key(e) for e in b} == {key(e) for e in a if e["cal_flag"]}
    kept = {key(e): e for e in a}
    for e in b:
        assert kept[key(e)] == e  # nothing else changed


# ---------------------------------------------------------------- constant force and Figure 4
def test_figure4_holds_only_broken_holds_with_a_hold_force_and_counts_the_rest(client, wdb):
    out = client.post("/api/analysis/run", json={"selection": _sel(wdb).to_dict()}).json()
    cl = out["tables"]["constant_lifetimes"]
    f4 = out["series"]["fig4"]
    assert [(c["run"], c["cycle"]) for c in cl] == [("tether2_ppt_constant_5pN", 0), ("tether2_ppt_constant_5pN", 3)]
    assert [(c["run"], c["cycle"]) for c in f4["lifetimes"]] == [("tether2_ppt_constant_5pN", 0)]
    assert [(c["cycle"], c["reason"].startswith("no hold mean force")) for c in f4["left_off"]] == [(3, True)]
    assert f4["n_lifetimes"] == 2 and f4["n_left_off"] == 1
    assert "1 of the 2 ruptured holds are left off this figure" in out["captions"]["fig4"]
    assert "survived" in out["captions"]["fig4"]
    # the survived hold (cycle 1), the already-open hold (2) and the event before hold start (4) appear nowhere
    assert not {1, 2, 4} & {c["cycle"] for c in cl + f4["lifetimes"] + f4["left_off"]}


def test_figure4_marks_single_event_bins(wdb):
    res = A.analyse(wdb, _sel(wdb))
    s = AF.figure_series(A._jsonable(res.record()), res.tables())
    assert s["fig4"]["transform"] and all(t["single_event_bin"] == (t["n_i"] == 1) for t in s["fig4"]["transform"])
    assert any(t["single_event_bin"] for t in s["fig4"]["transform"])


# ---------------------------------------------------------------- figure series, SE bands, captions
def test_live_and_saved_results_give_identical_series(wdb):
    res = A.analyse(wdb, _sel(wdb, name="series"))
    live = AF.figure_series(A._jsonable(res.record()), res.tables())
    rec, tabs = A.load_result(A.save_result(wdb, res, figure_options={"colour_by": "bead"}))
    saved = AF.figure_series(rec, tabs)
    assert json.dumps(A._jsonable(live), sort_keys=True) == json.dumps(A._jsonable(saved), sort_keys=True)
    assert rec["figure_options"] == {"colour_by": "bead"}
    assert AF.captions(rec, saved) == AF.captions(A._jsonable(res.record()), live)


def test_se_band_helpers_match_the_delta_method():
    fit = dict(f_beta_pn=2.5, ln_koff=-3.0, f_beta_se_pn=0.2, ln_koff_se=0.4, cov_fbeta_lnkoff=-0.03)
    J = lambda f, x, h=1e-6: ((f(x + h) - f(x - h)) / (2 * h))  # noqa: E731
    C = np.array([[0.04, -0.03], [-0.03, 0.16]])
    for r in (50.0, 1000.0, 12000.0):
        Fs = lambda fb, lk: fb * (math.log(r) - lk - math.log(fb))  # noqa: E731
        g = np.array([J(lambda fb: Fs(fb, -3.0), 2.5), J(lambda lk: Fs(2.5, lk), -3.0)])
        assert A.bell_F_se(r, fit) == pytest.approx(math.sqrt(g @ C @ g), rel=1e-6)
    for F in (0.0, 5.0, 15.0):
        lt = lambda fb, lk: -F / fb - lk  # noqa: E731
        g = np.array([J(lambda fb: lt(fb, -3.0), 2.5), J(lambda lk: lt(2.5, lk), -3.0)])
        assert A.bell_ln_tau_se(F, fit) == pytest.approx(math.sqrt(g @ C @ g), rel=1e-6)
    zero = dict(fit, f_beta_se_pn=0.0, ln_koff_se=0.0, cov_fbeta_lnkoff=0.0)
    assert A.bell_F_se(1000.0, zero) == 0.0 and A.bell_ln_tau_se(10.0, zero) == 0.0


def test_captions_are_numbered_and_the_summary_cites_every_figure(wdb):
    res = A.analyse(wdb, _sel(wdb, include_qc_flagged=False))
    rec = A._jsonable(res.record())
    s = AF.figure_series(rec, res.tables())
    cap = AF.captions(rec, s)
    for i in (1, 2, 3, 4):
        assert cap[f"fig{i}"].startswith(f"Figure {i}.") and f"Figure {i}" in cap["summary"]
        assert "session + bead + tether" in cap[f"fig{i}"] and "QC-flagged rows excluded" in cap[f"fig{i}"]
        assert f"{S1} v001" in cap[f"fig{i}"]
    c = s["fig3"]["curve"]
    assert all(lo <= f <= up for lo, f, up in zip(c["lower_pn"], c["force_pn"], c["upper_pn"]))


# ---------------------------------------------------------------- presets and saved results through the routes
def test_presets_and_results_through_the_routes(client, wdb):
    sel = _sel(wdb, name="both").to_dict()
    fo = {"axes": {"fig3": {"xmin": "50", "xmax": "20000"}}, "colour_by": "session", "replicate_overlay": False}
    assert client.post("/api/analysis/presets", json={"selection": sel, "name": "both days", "figure_options": fo}).json() == {"name": "both_days"}
    assert client.get("/api/analysis/presets").json() == ["both_days"]
    p = client.get("/api/analysis/presets/both_days").json()
    assert p["selection"] == A.Selection.from_dict(sel).to_dict() and p["figure_options"] == fo
    assert client.get("/api/analysis/presets/nope").status_code == 404
    assert client.post("/api/analysis/presets", json={"selection": sel, "name": " "}).status_code == 400

    n1 = client.post("/api/analysis/results", json={"selection": sel, "name": "both", "figure_options": fo}).json()["name"]
    n2 = client.post("/api/analysis/results", json={"selection": sel, "name": "both"}).json()["name"]
    assert n1 != n2
    lst = client.get("/api/analysis/results").json()
    assert [r["name"] for r in lst] == sorted([n1, n2]) and all(r["ok"] for r in lst)
    o = client.get(f"/api/analysis/results/{n1}").json()
    live = client.post("/api/analysis/run", json={"selection": sel}).json()
    assert o["series"] == live["series"] and o["record"]["figure_options"] == fo
    assert client.post(f"/api/analysis/results/{n1}/rerun").json() == {"name": n1, "tables_match": True, "tables_differing": []}
    assert client.get("/api/analysis/results/..%2Fpresets").status_code == 404
    assert client.get("/api/analysis/results/missing").status_code == 404

    # a changed table makes load_result refuse, and the list still shows the result as not ok
    pq = wdb.root / "analysis" / "results" / n2 / "dfs_groups.parquet"
    pq.chmod(0o644)
    pq.write_bytes(pq.read_bytes() + b"x")
    assert client.get(f"/api/analysis/results/{n2}").status_code == 400
    assert [r["ok"] for r in client.get("/api/analysis/results").json() if r["name"] == n2] == [False]


def test_rerun_refuses_after_a_source_table_changes(client, wdb):
    sel = _sel(wdb).to_dict()
    n = client.post("/api/analysis/results", json={"selection": sel}).json()["name"]
    s = wdb.session(S2)
    t = s.read_table("rupture_table", "v001")
    path = [p for p in s.processing_dir.rglob("rupture_table.parquet") if "v001" in str(p)][0]
    path.chmod(0o644)
    from optical_trap_gui.core.store import write_parquet
    t.loc[0, "rupture_force_pn"] = 99.0
    write_parquet(t, path)
    r = client.post(f"/api/analysis/results/{n}/rerun")
    assert r.status_code == 400 and "changed" in r.json()["error"]


def test_inventory_lists_runs_with_counts(client, wdb):
    inv = client.post("/api/analysis/inventory", json={"sessions": V}).json()
    row = [r for r in inv if r["session"] == S1 and r["bead"] == "Bead_3" and r["run"] == "tether1_ppt_1000"][0]
    assert row["experiment_type"] == "dynamic" and row["rates"] == [1000] and row["n_qc_flagged"] >= 5
    const = [r for r in inv if r["run"] == "tether2_ppt_constant_5pN"][0]
    assert const["experiment_type"] == "constant" and const["n_lifetimes"] == 2
    assert client.post("/api/analysis/inventory", json={"sessions": {S1: "v009"}}).status_code == 400


def test_page_serves_the_analysis_screen(client):
    html = client.get("/").text
    for needle in ('id="view-analysis"', 'href="#/analysis"', 'id="an-run"', 'id="an-defaults"', 'id="an-figs"'):
        assert needle in html
    js = client.get("/static/analysis.js")
    assert js.status_code == 200 and "showAnalysis" in js.text and "/api/analysis/run" in js.text
    assert "analysis.js" in client.get("/static/app.js").text


# ---------------------------------------------------------------- processed synthetic runs: refits and links
@pytest.fixture
def processed(db, tmp_path):
    raw = tmp_path / "raw_s1"
    sp.puppet_dynamic(raw / "Bead_2")
    sp.puppet_constant(raw / "Bead_2", rupture_after_s=[0.8, None, 1.2])
    calibrated_session(db, raw)
    stage(db, raw, items=("Bead_2/tether1_ppt_1000", "Bead_2/tether1_ppt_constant_8pN")).commit()
    c = TestClient(create_app(db_root=db.root, local_overrides_path=tmp_path / "local_overrides.json"))
    return db.session(S1), c


def test_refit_values_and_edit_ids_reach_dfs_events_and_undo_restores(processed):
    s, c = processed
    sel = A.default_selection(s.db, [S1]).to_dict()
    base = c.post("/api/analysis/run", json={"selection": sel}).json()
    cyc = s.read_table("cycles", "v001")
    row = cyc[(cyc.run == "tether1_ppt_1000") & (cyc.event == True)].sort_values("cycle").iloc[1].to_dict()  # noqa: E712
    w = rf.cycle_window(s.read_table("fe/Bead_2_tether1_ppt_1000"), row)
    new_t = float(w.tv[int(np.searchsorted(w.tv, row["event_time_s"])) - 40])
    eid = s.add_edit("override_event_time", "detector picked a later step", bead="Bead_2", tether="tether1",
                     run="tether1_ppt_1000", cycle=int(row["cycle"]), event_id=int(row["cycle"]), old_value=None,
                     new_value={"event_time_s": new_t}, processing_version="v001")
    ref = s.refit(eid)
    base_ev = {(x["run"], x["cycle"]): x for x in base["tables"]["dfs_events"]}
    out = c.post("/api/analysis/run", json={"selection": sel}).json()
    ev = {(e["run"], e["cycle"]): e for e in out["tables"]["dfs_events"]}
    e = ev[("tether1_ppt_1000", int(row["cycle"]))]
    # dfs_events holds the values the estimators used (rounded to the 9NT input precision)
    assert e["refit_edit_id"] == eid and e["rupture_force_pn"] == pytest.approx(ref["outputs"]["rupture_force_pn"], rel=1e-4)
    assert e["rupture_force_pn"] != base_ev[("tether1_ppt_1000", int(row["cycle"]))]["rupture_force_pn"]
    log = [x for x in out["record"]["edits"] if x["edit_id"] == eid][0]
    assert log["effect"].startswith("refit applied") and log["refit"]["processing_version"] == "v001"
    others = [x for k, x in ev.items() if x["refit_edit_id"] is None]
    assert len(others) == len(ev) - 1
    p = [x for x in out["series"]["fig1"]["points"] if x["refit_edit_id"] == eid]
    assert len(p) == 1
    s.undo_edit(eid, "the automatic call was right")
    again = c.post("/api/analysis/run", json={"selection": sel}).json()
    assert again["tables"]["dfs_events"] == base["tables"]["dfs_events"]


def test_links_resolve_to_the_cycle_at_the_recorded_version(processed):
    s, c = processed
    out = c.post("/api/analysis/run", json={"selection": A.default_selection(s.db, [S1]).to_dict()}).json()
    rows = out["tables"]["dfs_events"][:2] + out["tables"]["constant_lifetimes"]
    assert out["tables"]["constant_lifetimes"]
    for e in rows:
        q = {"bead": e["bead"], "run": e["run"], "version": e["processing_version"]}
        r = c.get(f"/api/sessions/{e['session']}/run", params=q).json()
        assert r["version"] == "v001" and e["cycle"] in [x["cycle"] for x in r["cycles"]]
        m = c.get(f"/api/sessions/{e['session']}/marks", params=dict(q, cycle=e["cycle"]))
        assert m.status_code == 200
