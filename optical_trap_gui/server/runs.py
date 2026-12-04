"""Routes for the trace viewer, the run processing screen, processing versions and per-cycle overrides (PR 8).

Every route calls the library: ``StagingImport`` (settings, process, staged FE and cycles), ``Session`` (versions,
tables, edits and their refits, raw files), :mod:`optical_trap_gui.core.traces` and :mod:`optical_trap_gui.core.rawfiles`.
No detection, fitting or rule is reimplemented here.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
from fastapi import Body, FastAPI

from ..core import StagingImport
from ..core import processing as proc
from ..core import rawfiles as rf
from ..core import traces as tr


def _clean(v):
    from .app import _clean as c
    return c(v)


def _frame(df):
    from .app import _frame as f
    return f(df)


def _int(v: Any) -> int | None:
    return None if v is None or v == "" else int(v)


def _flt(v: Any) -> float | None:
    return None if v is None or v == "" else float(v)


def _with_qc(cycles: pd.DataFrame, session: str) -> pd.DataFrame:
    """Cycle rows of a puppet run with the rupture table's ``qc_flags`` (built by the library, as at commit)."""
    if cycles.empty or "experiment_type" not in cycles.columns:
        return cycles
    tab, _ = proc.build_rupture_tables(cycles, session)
    if tab.empty:
        return cycles
    q = tab[["bead", "run", "cycle", "qc_flags"]].copy()
    q["cycle"] = q["cycle"].astype(int)
    c = cycles.copy()
    c["cycle"] = c["cycle"].astype(int)
    return c.drop(columns=[x for x in ("qc_flags",) if x in c.columns]).merge(q, on=["bead", "run", "cycle"], how="left")


def _row(cycles: pd.DataFrame, cycle: int) -> dict:
    hit = cycles[cycles["cycle"].astype(int) == int(cycle)]
    if hit.empty:
        raise LookupError(f"No cycle {cycle} in this run.")
    return hit.iloc[0].to_dict()


def register(app: FastAPI, state) -> None:
    # ------------------------------------------------------------------ staged runs
    @app.get("/api/imports/{import_id}/settings")
    def import_settings(import_id: str):
        imp = StagingImport(state.db(), import_id)
        return _clean({"settings": imp.processing_settings.as_record(), "defaults": proc.ProcessingSettings().as_record()})

    @app.post("/api/imports/{import_id}/settings")
    def set_import_settings(import_id: str, body: dict = Body(...)):
        imp = StagingImport(state.db(), import_id)
        s = imp.set_processing_settings(body.get("settings") or {})
        return _clean({"settings": s.as_record(), "items": imp.items()})

    def _staged(import_id: str, item: str):
        imp = StagingImport(state.db(), import_id)
        it = imp.item(item)
        return imp, it

    @app.get("/api/imports/{import_id}/run")
    def staged_run(import_id: str, item: str):
        imp, it = _staged(import_id, item)
        cycles = _with_qc(imp.payload_cycles(item), imp.session_label)
        p = it["payload"]
        return _clean({"source": "staging", "import_id": import_id, "session": imp.session_label, "item": it["id"],
                       "bead": it["bead"], "tether": it["tether"], "run": it["run"], "status": it["status"],
                       "run_type": p.get("run_type"), "run_subtype": p.get("run_subtype"),
                       "calibration": p.get("calibration"), "settings": p.get("settings"), "detail": p.get("detail"),
                       "provenance": {"raw_dir": str(imp.raw_dir), "files": it["files"], "sources_sha256": p.get("sources"),
                                      "changed_files": imp.changed_files(item), "processing_version": None},
                       "cycles": _frame(cycles), "edits": []})

    @app.get("/api/imports/{import_id}/fe")
    def staged_fe(import_id: str, item: str, cycle: int | None = None, t0: float | None = None,
                  t1: float | None = None, max_points: int = 4000):
        imp, _ = _staged(import_id, item)
        return tr.fe_trace(imp.payload_fe(item), cycle=cycle, t0=t0, t1=t1, max_points=max_points)

    @app.get("/api/imports/{import_id}/marks")
    def staged_marks(import_id: str, item: str, cycle: int):
        imp, it = _staged(import_id, item)
        return _clean(tr.cycle_marks(imp.payload_fe(item), _row(imp.payload_cycles(item), cycle),
                                     (it["payload"] or {}).get("settings")))

    # ------------------------------------------------------------------ stored versions and runs
    @app.get("/api/sessions/{session}/versions")
    def versions(session: str):
        s = state.db().session(session)
        act = s.active_version()
        out = []
        for v in s.processing_versions():
            info = s.processing_info(v)
            p = info.get("parameters") or {}
            out.append({"version": v, "active": v == act, "created": info.get("created"), "notes": info.get("notes"),
                        "source": p.get("source"), "settings": p.get("settings"), "carried_forward_from": p.get("carried_forward_from"),
                        "runs_added": p.get("runs_added"), "runs_replaced": p.get("runs_replaced"),
                        "calibration": p.get("calibration"), "code": info.get("code"),
                        "tables": [t["name"] for t in info.get("tables", [])], "verified": s.verify_processing_version(v)})
        return _clean(out)

    @app.post("/api/sessions/{session}/versions/active")
    def set_active(session: str, body: dict = Body(...)):
        s = state.db().session(session)
        s.set_active_version(body.get("version"))
        return {"session": session, "active": s.active_version()}

    def _version(s, version: str | None) -> str:
        v = version or s.active_version()
        s.processing_info(v)  # raises ProcessingVersionError for an unknown version
        return v

    @app.get("/api/sessions/{session}/runs")
    def runs(session: str, version: str | None = None):
        s = state.db().session(session)
        v = _version(s, version)
        names = {t["name"] for t in s.processing_info(v)["tables"]}
        meta = s.read_table("runs_meta", v) if "runs_meta" in names else pd.DataFrame()
        cyc = s.read_table("cycles", v) if "cycles" in names else pd.DataFrame()
        keys = []
        if not meta.empty:
            keys = [(r["bead"], r.get("tether"), r["run"], r.get("run_type"), r.get("run_subtype"), r.get("cal_flag"))
                    for r in meta.to_dict("records")]
        elif not cyc.empty:
            keys = [(b, t, r, None, None, None) for (b, t, r) in cyc[["bead", "tether", "run"]].drop_duplicates().itertuples(index=False)]
        out = []
        for bead, tether, run, rt, rst, flag in keys:
            c = cyc[(cyc["bead"] == bead) & (cyc["run"] == run)] if not cyc.empty else cyc
            out.append({"bead": bead, "tether": tether, "run": run, "run_type": rt, "run_subtype": rst, "cal_flag": flag,
                        "experiment_type": c["experiment_type"].iloc[0] if len(c) and "experiment_type" in c else None,
                        "n_cycles": int(len(c)), "n_events": int((c["event"] == True).sum()) if len(c) else 0,  # noqa: E712
                        "has_fe": proc.fe_table_name(bead, run) in names})
        return _clean({"session": session, "version": v, "runs": out})

    def _run_edits(s, bead: str, run: str, version: str) -> list[dict]:
        allx = s.edits()
        undone = {int(x) for x in allx.loc[allx["action"] == "undo", "reverses_edit_id"].dropna()}
        out = []
        for e in allx.to_dict("records"):
            if e["action"] == "undo" or e["bead"] != bead or (e["run"] is not None and not pd.isna(e["run"]) and e["run"] != run):
                continue
            pv = e.get("processing_version")
            pv = None if pv is None or pd.isna(pv) else pv
            eid = int(e["edit_id"])
            out.append({**e, "edit_id": eid, "effective": eid not in undone, "undone": eid in undone,
                        "check": pv is not None and pv != version, "refit": s.refit(eid)})
        return _clean(out)

    @app.get("/api/sessions/{session}/run")
    def stored_run(session: str, bead: str, run: str, version: str | None = None):
        s = state.db().session(session)
        v = _version(s, version)
        info = s.processing_info(v)
        params = info.get("parameters") or {}
        names = {t["name"]: t for t in info["tables"]}
        cyc = s.read_table("cycles", v) if "cycles" in names else pd.DataFrame()
        if not cyc.empty:
            cyc = _with_qc(cyc[(cyc["bead"] == bead) & (cyc["run"] == run)], session)
        inv = s.read_inventory()
        inv = inv[(inv["bead"] == bead) & (inv["run"] == run)] if not inv.empty else inv
        files = {}
        if len(inv):
            r = inv.iloc[0].to_dict()
            files = {k: r.get(k) for k in ("dat_rel", "voltage_rel", "params_rel") if r.get(k) and not pd.isna(r.get(k))}
        man = s.manifest.set_index("rel_path") if len(s.manifest) else None
        sha = {rel: (man.loc[rel, "sha256"] if man is not None and rel in man.index else None) for rel in files.values()}
        fe_name = proc.fe_table_name(bead, run)
        return _clean({"source": "store", "session": session, "version": v, "active_version": s.active_version(),
                       "bead": bead, "run": run, "tether": cyc["tether"].iloc[0] if len(cyc) and "tether" in cyc else None,
                       "calibration": (params.get("calibration") or {}).get(bead), "settings": params.get("settings"),
                       "processing_source": params.get("source"),
                       "provenance": {"raw_root": str(s.raw_root), "files": files, "sha256": sha, "processing_version": v,
                                      "processing_created": info.get("created"), "code": info.get("code"),
                                      "fe_table": fe_name if fe_name in names else None,
                                      "fe_table_sha256": names.get(fe_name, {}).get("sha256")},
                       "cycles": _frame(cyc), "edits": _run_edits(s, bead, run, v)})

    def _stored_fe(s, v, bead, run):
        return s.read_table(proc.fe_table_name(bead, run), v)

    @app.get("/api/sessions/{session}/fe")
    def stored_fe(session: str, bead: str, run: str, version: str | None = None, cycle: int | None = None,
                  t0: float | None = None, t1: float | None = None, max_points: int = 4000):
        s = state.db().session(session)
        v = _version(s, version)
        return tr.fe_trace(_stored_fe(s, v, bead, run), cycle=cycle, t0=t0, t1=t1, max_points=max_points)

    @app.get("/api/sessions/{session}/marks")
    def stored_marks(session: str, bead: str, run: str, cycle: int, version: str | None = None):
        s = state.db().session(session)
        v = _version(s, version)
        cyc = s.read_table("cycles", v)
        cyc = cyc[(cyc["bead"] == bead) & (cyc["run"] == run)]
        settings = (s.processing_info(v).get("parameters") or {}).get("settings")
        return _clean(tr.cycle_marks(_stored_fe(s, v, bead, run), _row(cyc, cycle), settings))

    @app.get("/api/sessions/{session}/raw-trace")
    def stored_raw_trace(session: str, bead: str, run: str, max_points: int = 4000):
        s = state.db().session(session)
        inv = s.read_inventory()
        hit = inv[(inv["bead"] == bead) & (inv["run"] == run)]
        if hit.empty:
            raise LookupError(f"{bead}/{run} is not in session {session}.")
        r = hit.iloc[0].to_dict()
        dat = s.resolve_raw(r["dat_rel"])  # checks the manifest SHA-256; a changed or missing file is an error
        vol = r.get("voltage_rel")
        vpath = s.resolve_raw(vol) if isinstance(vol, str) and vol else None
        return rf.raw_trace(dat, vpath, max_points=max_points)

    # ------------------------------------------------------------------ overrides
    @app.post("/api/sessions/{session}/edits")
    def add_edit(session: str, body: dict = Body(...)):
        s = state.db().session(session)
        eid = s.add_edit(body.get("action"), body.get("reason") or "", bead=body.get("bead") or None,
                         tether=body.get("tether") or None, run=body.get("run") or None, cycle=_int(body.get("cycle")),
                         event_id=_int(body.get("event_id")), old_value=body.get("old_value"),
                         new_value=body.get("new_value"), processing_version=body.get("processing_version") or None)
        e = s.edits()
        return _clean({"edit": e[e["edit_id"] == eid].iloc[0].to_dict(), "refit": s.refit(eid)})

    @app.post("/api/sessions/{session}/edits/{edit_id}/undo")
    def undo_edit(session: str, edit_id: int, body: dict = Body(...)):
        s = state.db().session(session)
        uid = s.undo_edit(edit_id, body.get("reason") or "")
        return {"undo_edit_id": uid, "reverses": edit_id}

    # ------------------------------------------------------------------ process again
    @app.post("/api/sessions/{session}/reprocess")
    def reprocess(session: str, body: dict = Body(default_factory=dict)):
        db = state.db()
        s = db.session(session)
        settings = body.get("settings")
        if settings is None and s.active_version():
            settings = (s.processing_info().get("parameters") or {}).get("settings")
        imp = StagingImport.scan(db, s.raw_root, session, import_id=body.get("import_id") or None,
                                 notes=body.get("notes") or f"process again from {s.active_version() or 'no version'}",
                                 processing_settings=settings)
        return _clean({"import_id": imp.import_id, "session": session, "settings": imp.processing_settings.as_record(),
                       "items": imp.items()})
