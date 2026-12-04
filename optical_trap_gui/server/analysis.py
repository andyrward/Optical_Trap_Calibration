"""Routes for the analysis workspace (PR 9).

Every route calls the PR 6 analysis library (:mod:`optical_trap_gui.core.analysis`) and the figure helpers
(:mod:`optical_trap_gui.core.analysis_figures`). The selection is always the one the user sent: the library only offers
defaults (``default-selection``), and no selection rule, KDE, fit, transform, lifetime rule or refit is computed here.
"""

from __future__ import annotations

from typing import Any

from fastapi import Body, FastAPI

from ..core import analysis as A
from ..core import analysis_figures as AF


def _clean(v):
    from .app import _clean as c
    return c(v)


def _frame(df):
    from .app import _frame as f
    return f(df)


def _payload(record: dict, tables: dict, *, name: str | None = None) -> dict:
    series = AF.figure_series(record, tables)
    return _clean({"name": name, "record": record, "series": series, "captions": AF.captions(record, series),
                   "tables": {k: _frame(v) for k, v in tables.items()}})


def _sessions_arg(body: dict) -> dict[str, str]:
    s = body.get("sessions")
    if not isinstance(s, dict) or not s:
        raise ValueError("Name the sessions and the processing version of each, for example {\"2026-12-02\": \"v001\"}.")
    return {str(k): str(v) for k, v in s.items()}


def register(app: FastAPI, state) -> None:
    @app.post("/api/analysis/inventory")
    def inventory(body: dict = Body(...)):
        return _clean(A.selection_inventory(state.db(), _sessions_arg(body)))

    @app.post("/api/analysis/default-selection")
    def offer_defaults(body: dict = Body(...)):
        """The offered defaults for these sessions and versions. Nothing is run or written."""
        s = _sessions_arg(body)
        sel = A.default_selection(state.db(), list(s), versions=s, name=body.get("name") or "")
        return _clean(sel.to_dict())

    @app.post("/api/analysis/split-rate-group")
    def split(body: dict = Body(...)):
        groups = [A.RateGroup.from_dict(g) for g in body.get("rate_groups") or []]
        out = A.split_rate_group(groups, int(body["rate"]), body.get("by") or "bead", body.get("values") or [])
        return _clean([g.to_dict() for g in out])

    @app.post("/api/analysis/run")
    def run(body: dict = Body(...)):
        """Run exactly the selection sent (``Selection.from_dict`` refuses one that does not state the required fields).
        Nothing is written."""
        sel = A.Selection.from_dict(body.get("selection") or {})
        res = A.analyse(state.db(), sel)
        return _payload(A._jsonable(res.record()), res.tables())

    # ------------------------------------------------------------------ saved results (immutable)
    def _result_path(name: str):
        db = state.db()
        if name not in A.list_results(db):
            raise LookupError(f"No saved result named {name!r}.")
        return db.root / "analysis" / "results" / name

    @app.get("/api/analysis/results")
    def results():
        db = state.db()
        out = []
        for n in A.list_results(db):
            try:
                rec, _ = A.load_result(db.root / "analysis" / "results" / n)
                out.append({"name": n, "created": rec.get("created"), "selection_name": rec["selection"].get("name"),
                            "sessions": {s: v["processing_version"] for s, v in rec["sources"].items()},
                            "n_rows": rec.get("n_rows_selected"), "ok": True})
            except Exception as exc:  # a result whose checksums no longer match is listed, not hidden
                out.append({"name": n, "ok": False, "error": str(exc)})
        return _clean(out)

    @app.post("/api/analysis/results")
    def save(body: dict = Body(...)):
        sel = A.Selection.from_dict(body.get("selection") or {})
        res = A.analyse(state.db(), sel)
        p = A.save_result(state.db(), res, body.get("name") or None, figure_options=body.get("figure_options"))
        return {"name": p.name}

    @app.get("/api/analysis/results/{name}")
    def open_result(name: str):
        rec, tabs = A.load_result(_result_path(name))  # refuses a table whose checksum changed
        return _payload(rec, tabs, name=name)

    @app.post("/api/analysis/results/{name}/rerun")
    def rerun(name: str):
        p = _result_path(name)
        rec, tabs = A.load_result(p)
        res = A.rerun(state.db(), p)  # refuses if a source table changed
        new = res.tables()
        diffs = []
        for t, df in tabs.items():
            other = new.get(t)
            if other is None or not other.reset_index(drop=True).astype(object).equals(df.reset_index(drop=True).astype(object)):
                diffs.append(t)
        return {"name": name, "tables_match": not diffs, "tables_differing": diffs}

    # ------------------------------------------------------------------ presets
    @app.get("/api/analysis/presets")
    def presets():
        return A.list_presets(state.db())

    @app.post("/api/analysis/presets")
    def save_preset(body: dict = Body(...)):
        name = (body.get("name") or "").strip()
        if not name:
            raise ValueError("A preset needs a name.")
        sel = A.Selection.from_dict(body.get("selection") or {})
        p = A.save_preset(state.db(), sel, name, figure_options=body.get("figure_options"))
        return {"name": p.stem}

    @app.get("/api/analysis/presets/{name}")
    def load_preset(name: str):
        db = state.db()
        if name not in A.list_presets(db):
            raise LookupError(f"No preset named {name!r}.")
        return _clean({"name": name, "selection": A.load_preset(db, name).to_dict(),
                       "figure_options": A.load_preset_figure_options(db, name)})
