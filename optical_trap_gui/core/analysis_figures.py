"""Plottable series and captions for the analysis workspace's Figures 1-4, built from a result's record and tables.

The input is ``(record, tables)``: for a live result ``(_jsonable(result.record()), result.tables())``, for a saved one
:func:`~optical_trap_gui.core.analysis.load_result`. Both give the same figures, and nothing here recomputes a KDE, a
fit, a transform or a lifetime; the only computation is drawing the Bell-Evans curves and their standard-error bands
from the stored fit (:func:`~optical_trap_gui.core.analysis.bell_F`, ``bell_F_se``, ``bell_tau``, ``bell_ln_tau_se``).

Figures (numbered 1-4 in the workspace; for traceability, they are the 9NT viewer's Figures 1, 8, 9 and 10):

1. Rupture force against loading rate for the dynamic events used in the DFS, with the per-group medians.
2. Rupture-force histograms per rate group (probability density) with the KDE curve and its peak F*.
3. Pooled F* per rate group against the nominal loading rate, with the Bell-Evans fit and its +-1 SE band.
4. Lifetime against force: the Bell prediction with its +-1 SE band, the lifetime transform per rate group, and the
   single constant-force lifetimes of holds that broke (plotted at their hold mean force; ruptured holds without one are
   left off the figure and counted in the caption, and they stay in the constant-force table).
"""

from __future__ import annotations

import math
from typing import Any, Mapping

import numpy as np
import pandas as pd

from . import analysis as A

FIGURES = ("fig1", "fig2", "fig3", "fig4")


def _num(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _records(df: pd.DataFrame | None) -> list[dict]:
    if df is None or df.empty:
        return []
    out = []
    for r in df.to_dict("records"):
        out.append({k: (None if (v is None or (isinstance(v, float) and not math.isfinite(v)) or v is pd.NA
                                 or (not isinstance(v, (str, list, dict)) and pd.isna(v))) else
                        (int(v) if isinstance(v, (np.integer,)) else float(v) if isinstance(v, np.floating) else
                         bool(v) if isinstance(v, np.bool_) else v)) for k, v in r.items()})
    return out


def _keys(r: Mapping[str, Any]) -> dict:
    return {k: r.get(k) for k in ("session", "processing_version", "bead", "tether", "run", "cycle")}


def _good_fit(fit) -> bool:
    return bool(fit) and not fit.get("bad") and fit.get("f_beta_pn") is not None


def figure_series(record: Mapping[str, Any], tables: Mapping[str, pd.DataFrame]) -> dict[str, Any]:
    """Series for Figures 1-4 (plain lists and dicts, ready for JSON)."""
    groups = _records(tables.get("dfs_groups"))
    fit = record.get("fit")
    ev = _records(tables.get("dfs_events"))
    hist = _records(tables.get("histograms"))
    kde = _records(tables.get("kde_curves"))
    reps = _records(tables.get("dfs_replicates"))
    tr = _records(tables.get("lifetime_transform"))
    const = _records(tables.get("constant_lifetimes"))
    lab = lambda v: str(v)  # noqa: E731  (labels are ints or text; saved tables may hold them as text)

    fig1 = {"points": [dict(_keys(e), group=lab(e["group"]), loading_rate_pn_s=e["loading_rate_pn_s"],
                            rupture_force_pn=e["rupture_force_pn"], replicate=e["replicate"], cal_flag=e.get("cal_flag") or "",
                            qc_flags=e.get("qc_flags") or "", refit_edit_id=e.get("refit_edit_id")) for e in ev],
            "medians": [dict(group=lab(g["rate"]), median_lr=g["median_lr"], median_F=g["median_F"], n=g["n"]) for g in groups]}

    fig2 = {"panels": []}
    for g in groups:
        L = lab(g["rate"])
        fig2["panels"].append(dict(
            group=L, n=g["n"], fstar=g["fstar"], bandwidth=g["bandwidth"], used=bool(g["used"]), note=g.get("note") or "",
            bars=[dict(bin_centre_pn=h["bin_centre_pn"], bin_width_pn=h["bin_width_pn"], density_per_pn=h["density_per_pn"],
                       n_i=h["n_i"]) for h in hist if lab(h["rate"]) == L],
            kde=dict(force_pn=[k["force_pn"] for k in kde if lab(k["rate"]) == L],
                     density_per_pn=[k["density_per_pn"] for k in kde if lab(k["rate"]) == L])))

    fig3: dict[str, Any] = {"groups": [dict(group=lab(g["rate"]), median_lr=g["median_lr"], lr_q1=g["lr_q1"], lr_q3=g["lr_q3"],
                                            fstar=g["fstar"], bandwidth=g["bandwidth"], n=g["n"], used=bool(g["used"]),
                                            note=g.get("note") or "") for g in groups],
                            "replicates": [dict(group=lab(r["rate"]), replicate=r["replicate"], n=r["n"], median_lr=r["median_lr"],
                                                fstar=r["fstar"], bandwidth=r["bandwidth"]) for r in reps if r.get("fstar") is not None],
                            "fit": fit, "curve": None}
    if _good_fit(fit) and groups:
        lo = min(g["lr_q1"] for g in groups) * 0.6
        hi = max(g["lr_q3"] for g in groups) * 1.6
        rs = np.logspace(math.log10(lo), math.log10(hi), 60)
        F = [A.bell_F(float(r), fit) for r in rs]
        se = [A.bell_F_se(float(r), fit) for r in rs]
        fig3["curve"] = dict(loading_rate_pn_s=rs.tolist(), force_pn=F, lower_pn=[f - s for f, s in zip(F, se)],
                             upper_pn=[f + s for f, s in zip(F, se)])

    plotted = [c for c in const if c.get("hold_mean_force_pn") is not None]
    left_off = [c for c in const if c.get("hold_mean_force_pn") is None]
    fig4: dict[str, Any] = {
        "transform": [dict(group=lab(t["rate"]), bin_centre_pn=t["bin_centre_pn"], tau_s=t["tau_s"], n_i=t["n_i"],
                           n_tail=t["n_tail"], single_event_bin=(t["n_i"] == 1)) for t in tr],
        "lifetimes": [dict(_keys(c), hold_mean_force_pn=c["hold_mean_force_pn"], lifetime_s=c["lifetime_s"],
                           replicate=c.get("replicate"), cal_flag=c.get("cal_flag") or "", qc_flags=c.get("qc_flags") or "")
                      for c in plotted],
        "left_off": [dict(_keys(c), lifetime_s=c["lifetime_s"], rupture_force_pn=c.get("rupture_force_pn"),
                          reason="no hold mean force (the hold broke before any settled hold samples)") for c in left_off],
        "n_lifetimes": len(const), "n_left_off": len(left_off), "curve": None}
    if _good_fit(fit):
        xs = [t["bin_centre_pn"] for t in tr] + [c["hold_mean_force_pn"] for c in plotted]
        f0, f1 = (min(xs), max(xs)) if xs else (0.0, 20.0)
        pad = max(1.0, 0.1 * (f1 - f0))
        Fg = np.linspace(max(0.0, f0 - pad), f1 + pad, 80)
        tau = [A.bell_tau(float(f), fit) for f in Fg]
        se = [A.bell_ln_tau_se(float(f), fit) for f in Fg]
        fig4["curve"] = dict(force_pn=Fg.tolist(), tau_s=tau, lower_s=[t * math.exp(-s) for t, s in zip(tau, se)],
                             upper_s=[t * math.exp(s) for t, s in zip(tau, se)])
    return {"fig1": fig1, "fig2": fig2, "fig3": fig3, "fig4": fig4}


def _pooling(sel: Mapping[str, Any]) -> str:
    lab = sel.get("replicate_label")
    txt = ("replicates are session + bead + tether" if lab == "session_bead_tether"
           else "replicates are bead + tether (the same bead name in two sessions is pooled)")
    pools = sel.get("replicate_pools") or {}
    if pools:
        txt += "; named pools: " + "; ".join(f"{k} = {', '.join(' '.join(m) for m in v)}" for k, v in pools.items())
    return txt


def captions(record: Mapping[str, Any], series: Mapping[str, Any]) -> dict[str, str]:
    """Caption of each figure (to go below it) and a summary paragraph that cites every figure by number."""
    sel = record.get("selection") or {}
    src = record.get("sources") or {}
    vers = ", ".join(f"{s} {v.get('processing_version')}" for s, v in src.items())
    flags = (f"calibration-flagged rows {'included' if sel.get('include_cal_flagged') else 'excluded'}, "
             f"QC-flagged rows {'included' if sel.get('include_qc_flagged') else 'excluded'}")
    pool = _pooling(sel)
    groups = series["fig3"]["groups"]
    ns = ", ".join(f"{g['group']}: n = {g['n']}" for g in groups) or "no groups"
    dz = sel.get("min_dz_nm")
    fit = series["fig3"]["fit"]
    if _good_fit(fit):
        fit_txt = (f"f_beta = {fit['f_beta_pn']:.3g} ± {fit['f_beta_se_pn']:.2g} pN, k_off = {fit['koff_per_s']:.3g} ± "
                   f"{fit['koff_se_per_s']:.2g} s^-1, x_beta = {fit['x_beta_nm']:.3g} ± {fit['x_beta_se_nm']:.2g} nm "
                   f"(kBT = {fit['kbt_pn_nm']} pN nm, {'weighted by the bandwidth' if fit.get('weighted') else 'unweighted'})")
    else:
        fit_txt = (fit or {}).get("bad") or "no Bell-Evans fit (fewer than two rate groups with enough events)"
    f4 = series["fig4"]
    common = f" Data: {vers}; {flags}; {pool}."
    cap = {
        "fig1": (f"Figure 1. Rupture force against measured loading rate for the dynamic events used in the analysis "
                 f"(detected event, positive loading rate, extension jump of at least {dz} nm), coloured by the chosen key. "
                 f"Calibration-flagged and QC-flagged points are marked, and open diamonds are the median loading rate and "
                 f"median rupture force of each rate group ({ns}).{common}"),
        "fig2": (f"Figure 2. Rupture-force histograms (probability density, bin width {sel.get('bin_width_pn')} pN) of each rate "
                 f"group, with the Gaussian kernel density estimate (line) and its peak F* (dashed line). Each panel title "
                 f"gives n, F* and the kernel bandwidth, which is the error on F*.{common}"),
        "fig3": (f"Figure 3. Most probable rupture force F* of each rate group (pooled over its replicates) against the nominal "
                 f"loading rate (median of the measured loading rates), on a logarithmic axis. Vertical bars are the kernel "
                 f"bandwidth and horizontal bars the loading-rate interquartile range. The line is the Bell–Evans fit with a "
                 f"dotted ±1 standard-error band: {fit_txt}. Groups with fewer than {sel.get('min_n_fit')} events are not used "
                 f"in the fit.{common}"),
        "fig4": (f"Figure 4. Lifetime against force on a logarithmic axis. The line is the Bell prediction "
                 f"τ(F) = exp(−F/f_beta)/k_off from the Figure 3 fit, with a dotted ±1 standard-error band. Circles (no "
                 f"connecting lines) are the lifetime transform τ(F_i) = (ΔF/r) Σ_j≥i n_j / n_i of each rate group (bins "
                 f"with a single event are open circles and are hidden unless shown), and black squares are the single "
                 f"constant-force lifetimes of holds that broke, plotted at their hold mean force. Holds that survived have no lifetime and are not shown. "
                 + (f"{f4['n_left_off']} of the {f4['n_lifetimes']} ruptured holds are left off this figure because they "
                    f"broke before any settled hold samples were recorded and so have no hold mean force; they are listed in the constant-force "
                    f"table. " if f4["n_left_off"] else "")
                 + f"{common.strip()}"),
    }
    n_ev = len(series["fig1"]["points"])
    cap["summary"] = (f"This analysis uses {n_ev} dynamic events in {len(groups)} rate group(s) and {f4['n_lifetimes']} "
                      f"constant-force lifetimes ({vers}). Figure 1 shows each event's rupture force against its measured "
                      f"loading rate, and Figure 2 shows the rupture-force distribution of each rate group with its most "
                      f"probable force F*. Figure 3 plots F* against the nominal loading rate with the Bell–Evans fit, and "
                      f"Figure 4 compares the Bell lifetime prediction with the lifetime transform and the measured "
                      f"constant-force lifetimes.")
    return cap
