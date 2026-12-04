"""Trace viewer, processing screen, processing versions, per-cycle overrides and the refit of a moved event time
(PR 8), on synthetic raw folders only. The routes and the library must keep every rule: a run is processed only with
its own bead's calibration, the stored automatic tables never change, an override is a separate record with its reason
and processing version, and a moved event time is refitted by the processing library's own code."""

import json

import numpy as np
import pandas as pd
import pytest

from optical_trap_gui.core import CalibrationMissing, StagingError, StagingImport
from optical_trap_gui.core import analysis as A
from optical_trap_gui.core import processing as proc
from optical_trap_gui.core import refit as rf
from optical_trap_gui.core import traces as tr
from optical_trap_gui.core.rawfiles import raw_trace
from optical_trap_gui.core.store import EditError

from . import synthetic_processing as sp
from .test_processing_staging import calibrated_session, stage, tree_digest

S1 = "2026-01-05"
DYN, CONST = "Bead_2/tether1_ppt_1000", "Bead_2/tether1_ppt_constant_8pN"
FE_DYN, FE_CONST = "fe/Bead_2_tether1_ppt_1000", "fe/Bead_2_tether1_ppt_constant_8pN"


@pytest.fixture
def raw(tmp_path):
    root = tmp_path / "raw_s1"
    sp.puppet_dynamic(root / "Bead_2")
    sp.puppet_constant(root / "Bead_2", rupture_after_s=[0.8, None, 1.2])
    sp.tether_formation(root / "Bead_2")
    sp.puppet_dynamic(root / "Bead_3", seed=9)
    return root


@pytest.fixture
def v1(db, raw):
    calibrated_session(db, raw)
    stage(db, raw, items=(DYN, CONST)).commit()
    return db.session(S1)


def _cyc(s, run, version="v001"):
    c = s.read_table("cycles", version)
    return c[c["run"] == run].sort_values("cycle").reset_index(drop=True)


def _edit_override(s, run, cycle, t, version="v001", reason="detector picked a later step"):
    return s.add_edit("override_event_time", reason, bead="Bead_2", tether="tether1", run=run, cycle=cycle, event_id=cycle,
                      old_value=None, new_value={"event_time_s": t}, processing_version=version)


# ---------------------------------------------------------------- FE traces for the viewer
def test_fe_trace_windows_cycles_and_decimation(v1):
    fe = v1.read_table(FE_DYN)
    full = tr.fe_trace(fe, max_points=500)
    assert full["decimated"] and full["n_points"] <= 500 and full["n_samples"] == int(fe["valid"].sum())
    assert [c["cycle"] for c in full["cycles"]] == sorted(fe["cycle"].dropna().unique().astype(int).tolist())
    assert {0, 1, 2, 3} <= {c["cycle"] for c in full["cycles"]}
    assert max(full["force_pN"]) == pytest.approx(fe.loc[fe["valid"], "force_pN"].max())  # the envelope keeps the peaks
    one = tr.fe_trace(fe, cycle=1, max_points=10**6)
    sel = fe[(fe["cycle"] == 1) & fe["valid"]]
    assert not one["decimated"] and one["time_s"] == sel["time_s"].tolist()
    t0, t1 = one["time_s"][100], one["time_s"][400]
    win = tr.fe_trace(fe, t0=t0, t1=t1, max_points=10**6)
    assert win["time_s"][0] == t0 and win["time_s"][-1] == t1 and win["n_samples"] == 301


def test_raw_trace_with_three_columns_is_a_clear_error(tmp_path):
    p = tmp_path / "x.dat"
    p.write_text("0\t1\t2\n0.001\t1\t2\n")
    with pytest.raises(ValueError, match="expected at least 4 columns .* found 3"):
        raw_trace(p, None)


# ---------------------------------------------------------------- staged runs: viewable and processable before approval
def test_staged_run_is_viewable_before_approval_and_writes_nothing(db, raw):
    s = calibrated_session(db, raw)
    before = tree_digest(db.root / "sessions")
    imp = StagingImport.scan(db, raw, S1, import_id="p1")
    with pytest.raises(StagingError, match="Process it first"):
        imp.payload_fe(DYN)
    imp.preview(DYN)
    imp.process(DYN)
    fe, cyc = imp.payload_fe(DYN), imp.payload_cycles(DYN)
    assert imp.item(DYN)["status"] == "processed" and len(cyc) == 4 and len(fe) > 0
    m = tr.cycle_marks(fe, cyc.iloc[0].to_dict(), imp.item(DYN)["payload"]["settings"])
    assert m["label"] == "event" and m["reproduces_stored"] is True
    assert tree_digest(db.root / "sessions") == before and s.processing_versions() == []


def test_processing_without_own_calibration_is_refused(db, raw):
    calibrated_session(db, raw)  # Bead_2 only
    imp = StagingImport.scan(db, raw, S1, import_id="p1")
    imp.preview("Bead_3/tether1_ppt_1000")
    with pytest.raises(CalibrationMissing):
        imp.process("Bead_3/tether1_ppt_1000")


def test_settings_change_withdraws_approval_and_mixed_settings_are_refused(db, raw):
    calibrated_session(db, raw)
    imp = stage(db, raw, items=(DYN, CONST))
    imp.set_processing_settings({**imp.processing_settings.as_record(), "lr_dF_pn": 3.0})
    assert imp.item(DYN)["status"] != "approved" and imp.item(CONST)["status"] != "approved"
    imp.process(DYN)
    imp.approve(DYN)
    assert imp.item(DYN)["payload"]["settings"]["lr_dF_pn"] == 3.0
    res = imp.commit()
    assert res["committed"] == [DYN]
    assert db.session(S1).processing_info("v001")["parameters"]["settings"]["lr_dF_pn"] == 3.0


# ---------------------------------------------------------------- process again: a new version, the old one unchanged
def test_process_again_writes_v002_and_leaves_v001_unchanged(db, raw, v1):
    v1_dir = v1.dir / "processing" / "v001"
    before = tree_digest(v1_dir)
    settings = {**v1.processing_info("v001")["parameters"]["settings"], "lr_dF_pn": 3.0}
    imp = StagingImport.scan(db, raw, S1, import_id="again", processing_settings=settings)
    imp.preview(DYN)
    imp.process(DYN)
    imp.approve(DYN)
    assert imp.commit()["version"] == "v002"
    assert tree_digest(v1_dir) == before and v1.verify_processing_version("v001") and v1.verify_processing_version("v002")
    p2 = v1.processing_info("v002")["parameters"]
    assert p2["carried_forward_from"] == "v001" and p2["runs_replaced"] == [DYN] and p2["settings"]["lr_dF_pn"] == 3.0
    assert v1.active_version() == "v002"
    old, new = _cyc(v1, "tether1_ppt_1000", "v001"), _cyc(v1, "tether1_ppt_1000", "v002")
    assert not np.allclose(old["loading_rate_pn_s"].dropna(), new["loading_rate_pn_s"].dropna())
    assert _cyc(v1, "tether1_ppt_constant_8pN", "v002").equals(_cyc(v1, "tether1_ppt_constant_8pN", "v001"))  # carried forward
    v1.set_active_version("v001")
    assert v1.active_version() == "v001" and tree_digest(v1_dir) == before


# ---------------------------------------------------------------- overrides and the refit of a moved event time
def test_override_needs_reason_and_keys(v1):
    row = _cyc(v1, "tether1_ppt_1000").iloc[0]
    with pytest.raises(EditError, match="reason"):
        _edit_override(v1, "tether1_ppt_1000", 0, float(row["event_time_s"]), reason=" ")
    with pytest.raises(EditError, match="event_id"):
        v1.add_edit("override_event_time", "why", bead="Bead_2", tether="tether1", run="tether1_ppt_1000", cycle=0,
                    new_value={"event_time_s": float(row["event_time_s"])})
    assert len(v1.edits()) == 0 and not v1.refits_dir.exists()


def test_refit_at_the_automatic_time_reproduces_every_dynamic_event_exactly(v1):
    cyc = _cyc(v1, "tether1_ppt_1000")
    for row in cyc[cyc["event"] == True].to_dict("records"):  # noqa: E712
        eid = _edit_override(v1, "tether1_ppt_1000", int(row["cycle"]), float(row["event_time_s"]))
        r = v1.refit(eid)
        assert r["status"] == "ok" and r["processing_version"] == "v001" and r["method"] == rf.METHOD
        o = r["outputs"]
        assert o["event_time_s"] == row["event_time_s"]
        assert o["rupture_force_pn"] == row["rupture_force_pn"] and o["loading_rate_pn_s"] == row["loading_rate_pn_s"]
        for k in ("lr_r2", "lr_window_ms", "lr_n", "event_extension_nm"):
            assert o[k] == pytest.approx(row[k], rel=0, abs=0), k
        assert r["automatic"]["rupture_force_pn"] == row["rupture_force_pn"]
        assert r["inputs"]["fe_table"] == FE_DYN and r["inputs"]["settings"] == v1.processing_info("v001")["parameters"]["settings"]
        assert r["inputs"]["calibration"]["cal_version"] == "v001" and r["code"]


def test_moved_time_gives_the_expected_window_and_tables_stay_byte_identical(v1):
    before = tree_digest(v1.dir / "processing")
    row = _cyc(v1, "tether1_ppt_1000").iloc[0].to_dict()
    fe = v1.read_table(FE_DYN)
    settings = v1.processing_info("v001")["parameters"]["settings"]
    P = proc.ProcessingSettings.from_record(settings).params()
    w = rf.cycle_window(fe, row)
    ev_auto = int(np.searchsorted(w.tv, row["event_time_s"]))
    new_t = float(w.tv[ev_auto - 60])
    eid = _edit_override(v1, "tether1_ppt_1000", 0, new_t)
    r = v1.refit(eid)
    ev = ev_auto - 60
    lr, frup, (s, e) = proc.loading_fit(P, w.tv, w.Fv, ev, w.a)
    assert r["outputs"]["event_time_s"] == new_t
    assert r["outputs"]["rupture_force_pn"] == float(frup) and r["outputs"]["loading_rate_pn_s"] == lr["loading_rate_pn_s"]
    assert r["windows"]["rupture_window_t1_s"] == float(w.tv[ev - P["rup_win"][1] - 1])
    assert r["windows"]["rupture_window_t0_s"] == float(w.tv[max(ev - P["rup_win"][0], w.a)])
    assert r["windows"]["lr_window_t0_s"] == float(w.tv[s]) and r["windows"]["lr_window_t1_s"] == float(w.tv[e - 1])
    assert r["outputs"]["rupture_force_pn"] != row["rupture_force_pn"]
    assert tree_digest(v1.dir / "processing") == before  # stored tables byte-identical
    assert (v1.refits_dir / f"edit_{eid}.json").stat().st_mode & 0o222 == 0  # written once, read-only


def test_out_of_window_time_is_refused_and_nothing_is_written(v1):
    row = _cyc(v1, "tether1_ppt_1000").iloc[0]
    for bad in (float(row["search_t0_s"]) - 1.0, float(row["search_t1_s"]) + 1.0):
        with pytest.raises(EditError, match="search window|outside"):
            _edit_override(v1, "tether1_ppt_1000", 0, bad)
    assert len(v1.edits()) == 0 and not v1.refits_dir.exists()


def test_constant_refit_recomputes_the_lifetime_from_hold_start(v1):
    cyc = _cyc(v1, "tether1_ppt_constant_8pN")
    row = cyc[cyc["event"] == True].iloc[0].to_dict()  # noqa: E712
    same = v1.refit(_edit_override(v1, "tether1_ppt_constant_8pN", int(row["cycle"]), float(row["event_time_s"])))["outputs"]
    assert same["lifetime_s"] == row["lifetime_s"] and same["rupture_force_pn"] == row["rupture_force_pn"]
    assert same["hold_mean_force_pn"] == row["hold_mean_force_pn"] and "loading_rate_pn_s" not in same
    t2 = float(row["event_time_s"]) - 0.25
    moved = v1.refit(_edit_override(v1, "tether1_ppt_constant_8pN", int(row["cycle"]), t2, reason="earlier step"))["outputs"]
    assert moved["lifetime_s"] == pytest.approx(row["lifetime_s"] - 0.25, abs=2e-3)
    assert moved["censored"] is False and moved["event_before_hold_start"] is False


def test_undo_removes_the_refit_and_analysis_uses_the_refit_with_provenance(v1):
    sel = A.default_selection(v1.db, [S1])
    base = {(r["run"], r["cycle"]): r for r in A.load_rows(v1.db, sel)[0]}
    row = _cyc(v1, "tether1_ppt_1000").iloc[1].to_dict()
    fe = v1.read_table(FE_DYN)
    w = rf.cycle_window(fe, row)
    new_t = float(w.tv[int(np.searchsorted(w.tv, row["event_time_s"])) - 40])
    eid = _edit_override(v1, "tether1_ppt_1000", 1, new_t)
    ref = v1.refit(eid)
    res = A.analyse(v1.db, sel)
    rows, _, log = A.load_rows(v1.db, sel)
    got = {(r["run"], r["cycle"]): r for r in rows}
    k = ("tether1_ppt_1000", 1)
    assert k in got and got[k]["_raw"]["rupture_force_pn"] == ref["outputs"]["rupture_force_pn"]
    assert got[k]["_raw"]["loading_rate_pn_s"] == ref["outputs"]["loading_rate_pn_s"]
    assert res.n_rows == len(base)
    rec = [e for e in res.record()["edits"] if e["edit_id"] == eid][0]
    assert rec["effect"].startswith("refit applied") and rec["refit"]["outputs"] == ref["outputs"]
    assert rec["refit"]["inputs"]["fe_table_sha256"] and rec["refit"]["processing_version"] == "v001"
    json.dumps(A._jsonable(res.record()))
    v1.undo_edit(eid, "the automatic call was right")
    assert v1.effective_refits("v001") == {}
    again = {(r["run"], r["cycle"]): r for r in A.load_rows(v1.db, sel)[0]}
    assert again[k]["_raw"]["rupture_force_pn"] == base[k]["_raw"]["rupture_force_pn"]
    assert v1.refit(eid) is not None  # the derived record stays in the history


def test_override_on_another_version_is_check_and_not_applied(db, raw, v1):
    row = _cyc(v1, "tether1_ppt_1000").iloc[0].to_dict()
    eid = _edit_override(v1, "tether1_ppt_1000", 0, float(row["event_time_s"]))
    imp = StagingImport.scan(db, raw, S1, import_id="again", processing_settings=v1.processing_info("v001")["parameters"]["settings"])
    imp.preview(DYN); imp.process(DYN); imp.approve(DYN)
    assert imp.commit()["version"] == "v002"
    rows, _, log = A.load_rows(db, A.default_selection(db, [S1]))
    rec = [e for e in log if e["edit_id"] == eid][0]
    assert "not applied" in rec["effect"] and "v001" in rec["effect"]
    assert v1.effective_refits("v002") == {}


def test_imported_version_has_no_refit_and_analysis_keeps_excluding(db, tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    s = db.add_session(S1, raw, files=[])
    cyc = pd.DataFrame([{"session": S1, "bead": "Bead_2", "tether": "tether1", "run": "tether1_ppt_100", "cycle": 0,
                         "experiment_type": "dynamic", "commanded_rate_param": 100, "event": True, "event_time_s": 1.0,
                         "rupture_force_pn": 10.0, "loading_rate_pn_s": 100.0}])
    t = cyc.copy()
    for c in proc.RUPTURE_TABLE_COLUMNS:
        if c not in t.columns:
            t[c] = np.nan
    s.new_processing_version({"source": "legacy_9nt"}, {"cycles": cyc, "rupture_table": t[proc.RUPTURE_TABLE_COLUMNS]})
    eid = s.add_edit("override_event_time", "later step", bead="Bead_2", tether="tether1", run="tether1_ppt_100", cycle=0,
                     event_id=0, new_value={"event_time_s": 1.1})
    r = s.refit(eid)
    assert r["status"] == "unavailable" and "imported" in r["reason"]
    sel = A.Selection(sessions={S1: "v001"}, experiment_types=("dynamic",), rate_groups=(A.RateGroup(100, (100,)),),
                      include_cal_flagged=True, include_qc_flagged=True)
    rows, _, log = A.load_rows(db, sel)
    assert rows == [] and "no refit available" in [e for e in log if e["edit_id"] == eid][0]["effect"]


def test_marks_reproduce_stored_values(v1):
    fe = v1.read_table(FE_DYN)
    settings = v1.processing_info("v001")["parameters"]["settings"]
    for row in _cyc(v1, "tether1_ppt_1000").to_dict("records"):
        m = tr.cycle_marks(fe, row, settings)
        if row["event"]:
            assert m["reproduces_stored"] is True and m["windows"]["lr_window_t0_s"] < m["event_time_s"]
        else:
            assert m["label"] != "event" and m["windows"] is None


def test_cycle_labels_treat_missing_and_text_false_as_false(v1):
    fe = v1.read_table(FE_DYN)
    row = _cyc(v1, "tether1_ppt_1000").iloc[3].to_dict()  # the synthetic no-event cycle
    assert not row["event"]
    for v in (np.nan, None, pd.NA, "False", "false", 0):
        assert tr.cycle_marks(fe, {**row, "already_open": v}, None)["label"] == "no_event", v
    for v in (True, np.bool_(True), "True", 1):
        assert tr.cycle_marks(fe, {**row, "already_open": v}, None)["label"] == "already_open", v
    assert tr.cycle_marks(fe, {**row, "event": "False", "already_open": np.nan}, None)["label"] == "no_event"


# ---------------------------------------------------------------- routes
fastapi = pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from optical_trap_gui.core import config as cfg  # noqa: E402
from optical_trap_gui.server import app as server  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch, raw):
    monkeypatch.delenv(cfg.DB_ROOT_ENV_VAR, raising=False)
    app = server.create_app(config_path=tmp_path / "conf" / "config.toml", local_overrides_path=tmp_path / "local_overrides.json")
    c = TestClient(app)
    assert c.post("/api/settings", json={"db_root": str(tmp_path / "otc_db")}).status_code == 200
    assert c.post("/api/database/create").status_code == 200
    from optical_trap_gui.core import Database
    db = Database.open(tmp_path / "otc_db", local_overrides_path=tmp_path / "local_overrides.json")
    calibrated_session(db, raw)
    return c


def test_routes_process_view_commit_override_and_reprocess(client, raw):
    c = client
    assert c.post("/api/imports", json={"raw_dir": str(raw), "session": S1, "import_id": "w1"}).status_code == 200
    st = c.get("/api/imports/w1/settings").json()
    assert st["settings"] == st["defaults"]
    assert c.get("/api/imports/w1/fe", params={"item": DYN}).status_code == 409  # not processed yet
    for a in ("preview", "process"):
        assert c.post(f"/api/imports/w1/items/{a}", json={"item": DYN}).status_code == 200
    run = c.get("/api/imports/w1/run", params={"item": DYN}).json()
    assert run["source"] == "staging" and len(run["cycles"]) == 4 and run["calibration"]["cal_version"] == "v001"
    assert "qc_flags" in run["cycles"][0]
    m = c.get("/api/imports/w1/marks", params={"item": DYN, "cycle": 0}).json()
    assert m["reproduces_stored"] is True
    fe = c.get("/api/imports/w1/fe", params={"item": DYN, "max_points": 300}).json()
    assert fe["decimated"] and len(fe["time_s"]) <= 300
    # a settings change withdraws the processed proposal's approval route
    assert c.post("/api/imports/w1/items/approve", json={"item": DYN}).status_code == 200
    assert c.post("/api/imports/w1/commit", json={}).json()["version"] == "v001"
    vs = c.get(f"/api/sessions/{S1}/versions").json()
    assert [v["version"] for v in vs] == ["v001"] and vs[0]["active"] and vs[0]["verified"]
    runs = c.get(f"/api/sessions/{S1}/runs").json()
    assert runs["version"] == "v001" and runs["runs"][0]["n_events"] == 3 and runs["runs"][0]["has_fe"]
    q = {"bead": "Bead_2", "run": "tether1_ppt_1000"}
    sr = c.get(f"/api/sessions/{S1}/run", params=q).json()
    assert sr["provenance"]["fe_table"] == FE_DYN and all(sr["provenance"]["sha256"].values())
    raw_t = c.get(f"/api/sessions/{S1}/raw-trace", params=q).json()
    assert raw_t["file"] == "tether1_ppt_1000.dat" and raw_t["power_mw"]
    row = sr["cycles"][0]
    body = {"action": "override_event_time", "reason": "test", "bead": "Bead_2", "tether": "tether1", "run": "tether1_ppt_1000",
            "cycle": 0, "event_id": 0, "new_value": {"event_time_s": row["event_time_s"]}, "processing_version": "v001"}
    assert c.post(f"/api/sessions/{S1}/edits", json={**body, "reason": ""}).status_code == 400
    r = c.post(f"/api/sessions/{S1}/edits", json=body).json()
    assert r["refit"]["outputs"]["rupture_force_pn"] == row["rupture_force_pn"]
    bad = c.post(f"/api/sessions/{S1}/edits", json={**body, "new_value": {"event_time_s": row["search_t1_s"] + 5}})
    assert bad.status_code == 400
    ed = c.get(f"/api/sessions/{S1}/run", params=q).json()["edits"]
    assert len(ed) == 1 and ed[0]["effective"] and not ed[0]["check"] and ed[0]["refit"]["status"] == "ok"
    assert c.post(f"/api/sessions/{S1}/edits/{r['edit']['edit_id']}/undo", json={"reason": "ok"}).status_code == 200
    assert c.get(f"/api/sessions/{S1}/run", params=q).json()["edits"][0]["undone"]
    rp = c.post(f"/api/sessions/{S1}/reprocess", json={}).json()
    assert rp["settings"] == st["defaults"]
    for a in ("preview", "process", "approve"):
        assert c.post(f"/api/imports/{rp['import_id']}/items/{a}", json={"item": DYN}).status_code == 200
    assert c.post(f"/api/imports/{rp['import_id']}/commit", json={}).json()["version"] == "v002"
    assert c.post(f"/api/sessions/{S1}/versions/active", json={"version": "v001"}).json()["active"] == "v001"
    assert c.get(f"/api/sessions/{S1}/runs", params={"version": "v009"}).status_code == 409


def test_new_screens_are_in_the_page(client):
    html = client.get("/").text
    for needle in ('id="view-processing"', 'id="view-trace"', 'href="#/trace"', 'id="ov-record"'):
        assert needle in html
    js = client.get("/static/runs.js")
    assert js.status_code == 200 and "showTrace" in js.text
