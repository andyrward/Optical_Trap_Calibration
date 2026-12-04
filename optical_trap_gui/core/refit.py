"""Refit of one cycle after a moved event time (an ``override_event_time`` edit).

The rupture force and the measured loading rate are recomputed from the stored full FE trace of a processing version,
with the settings recorded for that version and the same code :class:`~optical_trap_gui.core.processing.RunProcessor`
uses: the cycle's search-window indices are rebuilt from the times stored in its cycle row, and
:func:`~optical_trap_gui.core.processing.loading_fit` gives the rupture-force window, the rupture force and the loading
rate from the measured force before the event. For a constant-force cycle the lifetime is recomputed from the hold
start when the moved event is at or after it. Nothing here changes a stored table. The result is a derived record that
:meth:`Session.add_edit` keeps next to the edit (``refits/edit_<id>.json``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np
import pandas as pd

from . import processing as proc

METHOD = "optical_trap_gui.core.refit.refit_cycle: RunProcessor search-window indices and processing.loading_fit"
REFIT_FIELDS = ("event", "event_time_s", "rupture_force_pn", "loading_rate_pn_s", "lr_r2", "lr_window_ms", "lr_n",
                "lr_window_F_start", "lr_window_F_end", "lr_flags", "lr_window_dF_target_pn", "event_extension_nm",
                "lifetime_s", "censored", "event_before_hold_start", "event_minus_hold_start_s", "hold_mean_force_pn",
                "already_open", "no_event")


class RefitError(ValueError):
    """The moved event time cannot be refitted (outside the cycle's search window, or no such cycle)."""


@dataclass
class CycleWindow:
    """The arrays and indices RunProcessor used for one puppet cycle, rebuilt from the stored FE trace."""

    t: np.ndarray
    vi: np.ndarray
    tv: np.ndarray
    Fv: np.ndarray
    Xv: np.ndarray
    a: int
    is_const: bool
    hold_start_i: int | None
    hold_end_i: int
    dt: float


def _index_of(t: np.ndarray, value: Any, what: str) -> int:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        raise RefitError(f"The cycle row has no {what}; it was not processed as a puppet cycle.")
    hit = np.flatnonzero(t == float(value))
    if not len(hit):
        raise RefitError(f"{what} {value!r} is not a sample time of the stored FE trace.")
    return int(hit[0])


def cycle_window(fe: pd.DataFrame, row: Mapping[str, Any]) -> CycleWindow:
    """Rebuild ``vi`` (valid indices from 105 frames before the end of the top hold to the end of the search) and the
    search start ``a`` exactly as :meth:`RunProcessor.process` does, from the times stored in the cycle row."""
    if row.get("experiment_type") not in ("dynamic", "constant"):
        raise RefitError("Only puppet dynamic and constant-force cycles have an event to refit.")
    t = fe["time_s"].to_numpy(float)
    F = fe["force_pN"].to_numpy(float)
    X = fe["extension_nm"].to_numpy(float)
    valid = fe["valid"].astype(bool).to_numpy()
    e_top = _index_of(t, row.get("top_hold_end_s"), "top_hold_end_s")
    a_search = _index_of(t, row.get("search_t0_s"), "search_t0_s")
    b_full = _index_of(t, row.get("search_t1_s"), "search_t1_s") + 1
    vi = np.arange(e_top - 105, b_full)
    vi = vi[(vi >= 0) & valid[vi]]
    is_const = row.get("experiment_type") == "constant"
    hs = _index_of(t, row.get("hold_start_s"), "hold_start_s") if is_const else None
    return CycleWindow(t=t, vi=vi, tv=t[vi], Fv=F[vi], Xv=X[vi], a=int(np.searchsorted(vi, a_search)), is_const=is_const,
                       hold_start_i=hs, hold_end_i=b_full - 1, dt=float(np.median(np.diff(t))))


def refit_cycle(fe: pd.DataFrame, row: Mapping[str, Any], settings: proc.ProcessingSettings | Mapping[str, Any],
                event_time_s: float) -> dict[str, Any]:
    """Recompute one cycle's event values with the event at the valid sample nearest ``event_time_s``.

    Returns ``outputs`` (the cycle-row fields that change), ``inputs`` (the sample used and the window indices) and
    ``windows`` (times of the search, rupture-force and loading-rate windows and the fitted line), all JSON-safe.
    """
    if not isinstance(settings, proc.ProcessingSettings):
        settings = proc.ProcessingSettings.from_record(settings)
    P = settings.params()
    w = cycle_window(fe, row)
    tv, Fv, Xv, a = w.tv, w.Fv, w.Xv, w.a
    try:
        x = float(event_time_s)
    except (TypeError, ValueError):
        raise RefitError(f"The new event time must be a number of seconds, not {event_time_s!r}.") from None
    if not math.isfinite(x) or x < tv[a] or x > tv[-1]:
        raise RefitError(f"The new event time {event_time_s!r} s is outside this cycle's search window "
                         f"({tv[a]:.4f} to {tv[-1]:.4f} s).")
    ev = int(np.argmin(np.abs(tv - x)))
    if ev - P["rup_win"][1] <= a:
        raise RefitError(f"The new event time {event_time_s!r} s is too close to the start of the search window: the "
                         f"rupture-force window needs at least {P['rup_win'][1] + 1} valid frames after the search start.")
    lr, Frup, (s, e) = proc.loading_fit(P, tv, Fv, ev, a)
    out: dict[str, Any] = {"event": True, "event_time_s": float(tv[ev]), "rupture_force_pn": float(Frup),
                           "event_extension_nm": float(np.mean(Xv[max(ev - 16, 0):ev - 2])),
                           "already_open": False, "no_event": False}
    if not w.is_const:
        out.update({k: v for k, v in lr.items() if not k.startswith("lr_fit")})
        out["lr_window_dF_target_pn"] = P["lr_dF_pn"]
    else:
        t = w.t
        hs, he = t[w.hold_start_i], t[w.hold_end_i]
        settle = hs + P["hold_settle_s"]
        if tv[ev] >= hs:
            m = (tv >= settle) & (tv < tv[ev] - P["rup_win"][1] * w.dt)
            out.update(lifetime_s=float(tv[ev] - hs), censored=False, event_before_hold_start=False,
                       event_minus_hold_start_s=None, hold_mean_force_pn=float(np.mean(Fv[m])) if m.any() else None)
        else:
            out.update(lifetime_s=None, censored=False, event_before_hold_start=True,
                       event_minus_hold_start_s=float(tv[ev] - hs), hold_mean_force_pn=None)
    rs = max(ev - P["rup_win"][0], a)
    windows = {
        "search_t0_s": float(tv[a]), "search_t1_s": float(tv[-1]),
        "rupture_window_t0_s": float(tv[rs]), "rupture_window_t1_s": float(tv[e - 1]),
        "lr_window_t0_s": float(tv[s]) if not w.is_const else None,
        "lr_window_t1_s": float(tv[e - 1]) if not w.is_const else None,
        "lr_fit_slope_pn_s": float(lr["lr_fit_slope"]) if not w.is_const and "lr_fit_slope" in lr else None,
        "lr_fit_intercept_pn": float(lr["lr_fit_icpt"]) if not w.is_const and "lr_fit_icpt" in lr else None,
        "hold_start_s": float(w.t[w.hold_start_i]) if w.is_const else None,
    }
    inputs = {"requested_event_time_s": x, "sample_time_s": float(tv[ev]), "event_index_in_window": ev,
              "search_start_index_in_window": a, "window_first_frame": int(w.vi[0]), "window_last_frame": int(w.vi[-1]),
              "rup_win": list(P["rup_win"]), "lr_dF_pn": P["lr_dF_pn"], "lr_smooth": P["lr_smooth"],
              "lr_min_samples": P["lr_min_samples"]}
    return {"outputs": _json_safe(out), "inputs": _json_safe(inputs), "windows": _json_safe(windows)}


def automatic_values(row: Mapping[str, Any]) -> dict[str, Any]:
    """The stored automatic values of the fields a refit replaces."""
    return _json_safe({k: row.get(k) for k in REFIT_FIELDS if k in row})


def _json_safe(d: Mapping[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in d.items():
        if isinstance(v, (np.bool_, bool)):
            v = bool(v)
        elif isinstance(v, (np.integer,)):
            v = int(v)
        elif isinstance(v, (np.floating, float)):
            v = None if not math.isfinite(float(v)) else float(v)
        elif v is pd.NA:
            v = None
        out[k] = v
    return out


def find_cycle_row(cycles: pd.DataFrame, bead: str, tether: str | None, run: str, cycle: int) -> dict[str, Any]:
    m = (cycles["bead"] == bead) & (cycles["run"] == run) & (cycles["cycle"].astype(int) == int(cycle))
    if tether is not None and "tether" in cycles.columns:
        m &= cycles["tether"] == tether
    hit = cycles[m]
    if hit.empty:
        raise RefitError(f"There is no cycle {cycle} of {bead}/{run} in this processing version.")
    return hit.iloc[0].to_dict()
