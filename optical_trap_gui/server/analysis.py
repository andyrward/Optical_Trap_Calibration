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
from ..core import export as EX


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


_BOOL_FIELDS = ("include_cal_flagged", "include_qc_flagged", "weighted_fit", "apply_edits")


def _selection(body: dict) -> A.Selection:
    """The selection sent, as a Selection. A malformed one (a yes/no field that is not true or false, a number that is
    not a number, a rate group without its rates) is refused with a 400 and a message, never a server error."""
    if not isinstance(body, dict):
        raise ValueError("The request body must be an object.")
    d = body.get("selection") or {}
    if not isinstance(d, dict):
        raise ValueError("The selection must be an object.")
    for k in _BOOL_FIELDS:
        if k in d and not isinstance(d[k], bool):
            raise ValueError(f"{k} must be true or false, not {d[k]!r}.")
    import math
    for k in ("min_dz_nm", "min_pre_event_extension_nm", "hold_force_bin_pn"):
        if k in d and d[k] is not None:
            v = d[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{k} must be a number or null, not {v!r}.")
            if k == "hold_force_bin_pn" and v <= 0:
                raise ValueError("hold_force_bin_pn must be positive or null.")
    for k in ("bin_width_pn", "kbt_pn_nm"):
        if k in d:
            v = d[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
                raise ValueError(f"{k} must be a positive number, not {v!r}.")
    for k in ("min_n_fit", "replicate_min_n_kde", "input_sig_digits"):
        if k in d and d[k] is not None:
            v = d[k]
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ValueError(f"{k} must be a positive whole number or null.")
    try:
        return A.Selection.from_dict(d)
    except A.AnalysisError:
        raise
    except (TypeError, KeyError, ValueError) as exc:
        raise ValueError(f"The selection is not valid ({type(exc).__name__}: {exc}).") from exc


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
        if not isinstance(body, dict):
            raise ValueError("The request body must be an object.")
        rate = body.get("rate")
        if isinstance(rate, bool) or not isinstance(rate, (int, float, str)):
            raise ValueError("Give the commanded rate to split as a whole number, for example 100.")
        text = str(rate).strip()
        if not text or (text.startswith("-") and not text[1:].isdigit()) or (not text.startswith("-") and not text.isdigit()):
            raise ValueError("Give the commanded rate to split as a whole number, for example 100.")
        try:
            groups = [A.RateGroup.from_dict(g) for g in body.get("rate_groups") or []]
        except (TypeError, KeyError, ValueError) as exc:
            raise ValueError(f"A rate group is not valid ({type(exc).__name__}: {exc}).") from exc
        out = A.split_rate_group(groups, int(str(rate).strip()), body.get("by") or "bead", body.get("values") or [])
        return _clean([g.to_dict() for g in out])

    @app.post("/api/analysis/run")
    def run(body: dict = Body(...)):
        """Run exactly the selection sent (``Selection.from_dict`` refuses one that does not state the required fields).
        Nothing is written."""
        sel = _selection(body)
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
        sel = _selection(body)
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

    @app.post("/api/analysis/results/{name}/export")
    def export(name: str, body: dict = Body(...)):
        """Write the export bundle of a saved result to the folder the user chose (never under the database)."""
        if not isinstance(body, dict):
            raise ValueError("The request body must be an object with the export folder in \"dest\".")
        dest = body.get("dest")
        if not isinstance(dest, str) or not dest.strip():
            raise ValueError("Choose the folder to export to (\"dest\"); there is no default.")
        return EX.export_result(_result_path(name), dest)

    # ------------------------------------------------------------------ presets
    @app.get("/api/analysis/presets")
    def presets():
        return A.list_presets(state.db())

    @app.post("/api/analysis/presets")
    def save_preset(body: dict = Body(...)):
        name = (body.get("name") or "").strip()
        if not name:
            raise ValueError("A preset needs a name.")
        sel = _selection(body)
        p = A.save_preset(state.db(), sel, name, figure_options=body.get("figure_options"))
        return {"name": p.stem}

    @app.get("/api/analysis/presets/{name}")
    def load_preset(name: str):
        db = state.db()
        if name not in A.list_presets(db):
            raise LookupError(f"No preset named {name!r}.")
        return _clean({"name": name, "selection": A.load_preset(db, name).to_dict(),
                       "figure_options": A.load_preset_figure_options(db, name)})
