"""Plottable, decimated series of a processed run's full FE trace, and the marks of one cycle, for the trace viewer.

The series come from a staged proposal (``StagingImport.payload_fe``) or a stored processing version
(``Session.read_table(fe_table_name(bead, run))``). Nothing is written and no detection is run. The rupture-force and
loading-rate windows of a cycle come from :func:`optical_trap_gui.core.refit.refit_cycle` evaluated at the stored
automatic event time, which is the same code RunProcessor used; ``reproduces_stored`` says whether it gave back the
stored rupture force and loading rate exactly.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

import numpy as np
import pandas as pd

from . import refit as rf
from .rawfiles import _envelope_index


def _list(a) -> list:
    out = []
    for v in a:
        if isinstance(v, (float, np.floating)):
            out.append(None if not math.isfinite(float(v)) else float(v))
        elif isinstance(v, (np.integer,)):
            out.append(int(v))
        else:
            out.append(None if v is None or (isinstance(v, float) and math.isnan(v)) else v)
    return out


def fe_trace(fe: pd.DataFrame, *, cycle: int | None = None, t0: float | None = None, t1: float | None = None,
             max_points: int = 4000) -> dict[str, Any]:
    """Valid frames of one run's FE table (whole run, one cycle, or a time window), decimated to about ``max_points``
    points by keeping each bucket's minimum and maximum force. Cycle boundaries are always for the whole run."""
    d = fe[fe["valid"].astype(bool)] if "valid" in fe.columns else fe
    cyc_all = d["cycle"].to_numpy() if "cycle" in d.columns else np.full(len(d), -1)
    tt = d["time_s"].to_numpy(float)
    bounds = []
    for c in sorted({int(c) for c in cyc_all if c is not None and not pd.isna(c) and int(c) >= 0}):
        m = cyc_all == c
        bounds.append({"cycle": c, "t_start": float(tt[m].min()), "t_end": float(tt[m].max())})
    if cycle is not None:
        d = d[d["cycle"] == int(cycle)]
    if t0 is not None:
        d = d[d["time_s"] >= float(t0)]
    if t1 is not None:
        d = d[d["time_s"] <= float(t1)]
    F = d["force_pN"].to_numpy(float)
    idx = _envelope_index(np.nan_to_num(F, nan=0.0), max_points) if len(d) else np.arange(0)
    sub = d.iloc[idx]
    out: dict[str, Any] = {"n_samples": int(len(d)), "n_points": int(len(sub)), "decimated": bool(len(sub) < len(d)),
                           "cycle": None if cycle is None else int(cycle), "cycles": bounds,
                           "time_s": _list(sub["time_s"].to_numpy(float)), "force_pN": _list(sub["force_pN"].to_numpy(float)),
                           "extension_nm": _list(sub["extension_nm"].to_numpy(float))}
    for col in ("power_mw", "voltage_v"):
        out[col] = _list(sub[col].to_numpy(float)) if col in sub.columns else None
    out["cycle_of_point"] = _list(sub["cycle"].to_numpy()) if "cycle" in sub.columns else None
    out["phase"] = [None if pd.isna(p) else str(p) for p in sub["phase"]] if "phase" in sub.columns else None
    return out


def _flag(v: Any) -> bool:
    """True only for a real true value (bool, numpy bool, 1, or the text "true"/"1" from a CSV); missing values (None,
    NaN, NA) and "False" are false."""
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1")
    if isinstance(v, (int, np.integer)):
        return int(v) == 1
    return False


def cycle_marks(fe: pd.DataFrame, row: Mapping[str, Any], settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """Times to mark for one cycle: search window, top-hold end, hold start, event, and (when the version's settings
    are known and the cycle has an event) the rupture-force and loading-rate windows with the fitted line."""
    g = lambda k: rf._json_safe({k: row.get(k)})[k]  # noqa: E731
    marks: dict[str, Any] = {k: g(k) for k in ("search_t0_s", "search_t1_s", "top_hold_end_s", "hold_start_s",
                                              "event_time_s", "rupture_force_pn", "loading_rate_pn_s", "lr_r2",
                                              "lr_window_ms", "lifetime_s")}
    marks["label"] = ("event" if _flag(row.get("event")) else "already_open" if _flag(row.get("already_open"))
                      else "no_event")
    marks["windows"] = None
    marks["reproduces_stored"] = None
    if settings and marks["label"] == "event" and marks["event_time_s"] is not None and \
            row.get("experiment_type") in ("dynamic", "constant"):
        try:
            res = rf.refit_cycle(fe, row, settings, marks["event_time_s"])
        except rf.RefitError as exc:
            marks["windows_error"] = str(exc)
        else:
            marks["windows"] = res["windows"]
            o = res["outputs"]
            same = o["rupture_force_pn"] == marks["rupture_force_pn"]
            if row.get("experiment_type") == "dynamic":
                same = same and o.get("loading_rate_pn_s") == marks["loading_rate_pn_s"]
            marks["reproduces_stored"] = bool(same)
    return marks
