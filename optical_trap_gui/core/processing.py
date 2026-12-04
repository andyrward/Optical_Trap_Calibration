"""Processing core: full force-extension traces, rupture detection and loading rate, from raw files.

This is the 9NT ``rupture_pipeline.py`` / ``build_results.py`` logic moved into the package with no behaviour change.
The numbers it produces for the 2026-11-19 and 2026-12-02 zipper sessions are checked against the stored tables by
``tests/gui/test_real_folder.py`` (skipped unless ``OTC_LEGACY_9NT_ROOT`` is set).

Differences from the scripts are in plumbing only:

* There is no ``sys.path`` insert, no default analysis folder, and no hard-coded calibration flag. Every run uses the
  record of its own bead's calibration (``k_per_mw_clean``, ``file``, ``fc_clean_hz``, ``cal_flag``), which in the GUI
  comes from :meth:`Session.active_calibration`. Another bead's or session's calibration is never used.
* Run types are the toolbox names: ``tether_formation`` (mode 1), ``oscillator`` (mode 2), and ``puppet`` (mode 3)
  with subtype ``dynamic`` or ``constant``. The subtype is passed in (the scripts read it from the run name; the
  importer's suggestion agrees with that rule on every 11/19 and 12/02 run). Mode 2 traces get a full FE table with the
  toolbox oscillator labelling; there is no rupture detection for them.
* Nothing is written to disk. QC figures are drawn on demand (:func:`plot_cycle`). The ``qc_plot`` column keeps the
  relative path the scripts used, which is where :func:`export_qc_plots` writes a figure if asked.
* The detection settings are a :class:`ProcessingSettings`; the optional absolute pre-event extension floor
  (``det_min_extension_nm`` and the per-bead/tether ``det_min_extension_by_key``) stays off by default.

Constant-force runs are processed exactly as the script does, including the lifetime columns it writes in the same
pass. Lifetime policy (hold start, lifetimes only for holds that broke, events before hold start) is settled in the
next PR; censored lifetimes are not analysed.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from .calibration import CalibrationError, apply_k_per_mw, check_calibration_bead
from .manifest import sha256_file

RUN_TYPES_PROCESSED = ("tether_formation", "oscillator", "puppet")
METHOD = "rupture_pipeline.py (9NT) moved into optical_trap_gui.core.processing, no behaviour change"


class ProcessingError(ValueError):
    """A run that cannot be processed as asked (missing file, wrong type, no detection window for its rate...)."""


def _default_windows() -> dict[Any, tuple[int, int, int]]:
    return {100: (100, 3, 30), 1000: (60, 3, 20), 4000: (30, 2, 12), 10000: (20, 2, 8), "constant": (60, 3, 20)}


@dataclass(frozen=True)
class ProcessingSettings:
    """Detection and loading-rate settings. Defaults are the values the 9NT tables were made with.

    ``det_min_extension_nm`` (an absolute pre-event extension floor in nm) and ``det_min_extension_by_key``
    (``{(bead, tether or None): nm}``, for example ``{("Bead_3", "tether2"): 3250}``) are off by default. The
    taut-extension gate (7.2 V plateau minus ``taut_margin_nm``) is always on.
    """

    dv_threshold: float = 2e-5
    top_hold_tol_v: float = 0.005
    min_top_hold_samples: int = 1000
    zero_window_s: float = 2.0
    det_drop_pn: float = 1.5
    det_rise_nm: float = 20.0
    det_windows: Mapping[Any, tuple[int, int, int]] = field(default_factory=_default_windows)
    det_min_force_pn: float = 1.5
    det_min_force_frac: float = 0.50
    taut_margin_nm: float = 200.0
    det_confirm_min_samples: int = 10
    det_min_extension_nm: float | None = None
    det_min_extension_by_key: Mapping[tuple[str | None, str | None], float] = field(default_factory=dict)
    rup_win: tuple[int, int] = (16, 2)
    lr_dF_pn: float = 2.0
    lr_smooth: int = 15
    lr_min_samples: int = 15
    hold_settle_s: float = 0.010
    big_drop_pn: float = 8.0
    det2_min_force_pn: float = 3.0

    def params(self) -> dict[str, Any]:
        """The settings as the scripts' ``P`` dict (same keys, same order); this is what each run's meta records."""
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def as_record(self) -> dict[str, Any]:
        """JSON-safe settings for ``processing.json``."""
        p = self.params()
        p["det_windows"] = [[k, *map(int, v)] for k, v in p["det_windows"].items()]  # a list keeps the order in sorted JSON
        p["det_min_extension_by_key"] = [{"bead": k[0], "tether": k[1], "nm": v} for k, v in p["det_min_extension_by_key"].items()]
        p["rup_win"] = list(p["rup_win"])
        return p

    @classmethod
    def from_record(cls, rec: Mapping[str, Any] | None) -> "ProcessingSettings":
        if not rec:
            return cls()
        kw = dict(rec)
        if "det_windows" in kw:
            w = kw["det_windows"]
            items = [(e[0], e[1:]) for e in w] if isinstance(w, list) else list(w.items())
            kw["det_windows"] = {(k if k == "constant" else int(k)): tuple(int(x) for x in v) for k, v in items}
        if "det_min_extension_by_key" in kw:
            v = kw["det_min_extension_by_key"]
            kw["det_min_extension_by_key"] = ({(d.get("bead"), d.get("tether")): float(d["nm"]) for d in v}
                                              if isinstance(v, list) else dict(v))
        if "rup_win" in kw:
            kw["rup_win"] = tuple(kw["rup_win"])
        names = {f.name for f in fields(cls)}
        unknown = set(kw) - names
        if unknown:
            raise ProcessingError(f"Unknown processing setting(s): {sorted(unknown)}.")
        return cls(**kw)


def parse_min_extension_spec(spec: str) -> tuple[tuple[str, str | None], float]:
    """Parse ``Bead_3:tether2=3250`` or ``Bead_3=3250`` into ``((bead, tether or None), nm)``."""
    if "=" not in spec:
        raise ValueError(f"expected Bead[:tether]=nm, got {spec!r}")
    key, val = spec.split("=", 1)
    nm = float(val)
    if ":" in key:
        bead, tether = key.split(":", 1)
        return (bead, tether), nm
    return (key, None), nm


# --------------------------------------------------------------------------- helpers (moved unchanged)
def contiguous(mask: np.ndarray) -> list[tuple[int, int]]:
    m = np.concatenate([[False], mask, [False]]).astype(int); d = np.diff(m)
    return list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)))  # [start, end)


def resolve_min_extension(P: Mapping[str, Any], bead: str, tether: str) -> float | None:
    """Per-bead/tether pre-event extension floor, or the global ``det_min_extension_nm`` (default off)."""
    by = P.get("det_min_extension_by_key") or {}
    for k in ((bead, tether), (bead, None), (None, tether)):
        if k in by and by[k] is not None:
            return float(by[k])
    v = P.get("det_min_extension_nm")
    return float(v) if v is not None else None


def detect_event(P, t, F, X, a, b, win, min_force=None, xmin_taut=None, min_extension=None, V=None):
    """Branch-switch event search on valid-only arrays between indices ``a`` and ``b`` (see the module docstring)."""
    L, g, M = win
    n = len(F)
    minf = P["det_min_force_pn"] if min_force is None else min_force
    C = max(40, 3 * M)
    cF = np.concatenate([[0], np.cumsum(F)]); cX = np.concatenate([[0], np.cumsum(X)])
    idx = np.arange(n); cxF = np.concatenate([[0], np.cumsum(idx * F)]); cxX = np.concatenate([[0], np.cumsum(idx * X)])
    cx = np.concatenate([[0], np.cumsum(idx)]); cxx = np.concatenate([[0], np.cumsum(idx * idx)])
    lo = max(a + L, L); hi = min(b, n - g - 2 * M)
    if hi <= lo:
        return None, {}
    i = np.arange(lo, hi)
    s0 = L; sx = cx[i] - cx[i - L]; sxx = cxx[i] - cxx[i - L]
    den = s0 * sxx - sx ** 2

    def fit(cy, cxy):
        sy = cy[i] - cy[i - L]; sxy = cxy[i] - cxy[i - L]
        slope = (s0 * sxy - sx * sy) / den; icpt = (sy - slope * sx) / s0
        return slope, icpt, sy / s0

    sF, iF, mF = fit(cF, cxF); sX, iX, mX = fit(cX, cxX)
    cA = i + g + (M - 1) / 2; cB = i + g + M + (M - 1) / 2
    mFA = (cF[i + g + M] - cF[i + g]) / M; mFB = (cF[i + g + 2 * M] - cF[i + g + M]) / M
    mXA = (cX[i + g + M] - cX[i + g]) / M; mXB = (cX[i + g + 2 * M] - cX[i + g + M]) / M
    dropA = iF + sF * cA - mFA; dropB = iF + sF * cB - mFB
    riseA = mXA - (iX + sX * cA); riseB = mXB - (iX + sX * cB)
    medF = pd.Series(F).rolling(L).median().to_numpy()[i - 1]
    medX = pd.Series(X).rolling(L).median().to_numpy()[i - 1]
    fracF = pd.Series((F >= (minf - 0.5)).astype(float)).rolling(L).mean().to_numpy()[i - 1]
    post_end = i + g + 2 * M
    n_left = n - post_end
    C_use = np.minimum(C, n_left)
    have_c = C_use >= P["det_confirm_min_samples"]
    c_end = post_end + np.maximum(C_use, 1)
    mXC = np.where(C_use > 0, (cX[c_end] - cX[post_end]) / np.maximum(C_use, 1), np.nan)
    cC = post_end + (np.maximum(C_use, 1) - 1) / 2
    riseC = mXC - (iX + sX * cC)
    mFC = np.where(C_use > 0, (cF[c_end] - cF[post_end]) / np.maximum(C_use, 1), np.nan)
    hold_like = np.zeros(len(i), dtype=bool)
    if V is not None and have_c.any():
        hold_like = np.array([
            (np.ptp(V[pe:pe + int(cu)]) <= 0.03) if hc else False
            for pe, cu, hc in zip(post_end, C_use, have_c)
        ], dtype=bool)
    step_persist = mXC >= (medX + P["det_rise_nm"])
    force_stays_down = mFC <= (medF - 1.0)
    confirm_ok = (~have_c) | (riseC >= P["det_rise_nm"]) | (hold_like & step_persist & force_stays_down)
    xmin = None
    if xmin_taut is not None and np.isfinite(xmin_taut):
        xmin = float(xmin_taut)
    if min_extension is not None and np.isfinite(min_extension):
        xmin = float(min_extension) if xmin is None else max(xmin, float(min_extension))
    ok = ((dropA >= P["det_drop_pn"]) & (dropB >= P["det_drop_pn"])
          & (riseA >= P["det_rise_nm"]) & (riseB >= P["det_rise_nm"])
          & (mF >= minf) & (medF >= minf) & (fracF >= P["det_min_force_frac"])
          & confirm_ok)
    if xmin is not None:
        ok = ok & (medX >= xmin)
    if not ok.any():
        return None, dict(n_candidates=0)
    js = np.flatnonzero(ok)
    j = int(js[0]); i0 = int(i[j])
    later = []
    for jj in js[1:js.size]:
        later.append(dict(t=float(t[int(i[jj])]), drop=float((dropA[jj] + dropB[jj]) / 2),
                          rise=float((riseA[jj] + riseB[jj]) / 2), Fpre=float(medF[jj]), Xpre=float(medX[jj])))
        if len(later) >= 8:
            break
    s = pd.Series(F).rolling(3, center=True, min_periods=1).mean().to_numpy()
    w0, w1 = max(i0 - 5, 1), min(i0 + g + M, n - 1)
    k = w0 + int(np.argmin(s[w0 + 1:w1 + 1] - s[w0:w1]))
    return k, dict(det_drop_pn=float((dropA[j] + dropB[j]) / 2), det_rise_nm=float((riseA[j] + riseB[j]) / 2),
                   n_candidates=int(ok.sum()), n_later_candidates=len(later),
                   later_candidates=later if later else None,
                   det_confirm_samples=int(C_use[j]) if have_c[j] else 0,
                   det_confirm_mode=("hold" if (have_c[j] and hold_like[j] and not (riseC[j] >= P["det_rise_nm"])) else "extrap"),
                   xmin_taut_nm=float(xmin) if xmin is not None else np.nan,
                   det_min_extension_nm=float(min_extension) if min_extension is not None and np.isfinite(min_extension) else np.nan)


def loading_fit(P, t, F, ev, a):
    """Linear fit of measured force against time over the last ``lr_dF_pn`` of rise before ``ev`` (window ends at ev-2)."""
    e = ev - P["rup_win"][1]
    Fs = pd.Series(F).rolling(P["lr_smooth"], center=True, min_periods=1).mean().to_numpy()
    Frup = np.mean(F[max(ev - P["rup_win"][0], a):e])
    target = Frup - P["lr_dF_pn"]
    below = np.flatnonzero(Fs[a:e] <= target)
    flags = []
    if len(below):
        s = a + int(below[-1]) + 1
    else:
        s = a; flags.append("lr_window_hit_search_start")
    if e - s < P["lr_min_samples"]:
        s = max(a, e - P["lr_min_samples"]); flags.append("lr_window_extended_to_min_samples")
    tt, ff = t[s:e], F[s:e]
    if len(tt) < 3:
        return dict(loading_rate_pn_s=np.nan, lr_r2=np.nan, lr_window_ms=np.nan, lr_n=len(tt), lr_flags="lr_too_few"), Frup, (s, e)
    b, a0 = np.polyfit(tt, ff, 1); pred = a0 + b * tt
    r2 = 1 - np.sum((ff - pred) ** 2) / np.sum((ff - ff.mean()) ** 2) if np.var(ff) > 0 else np.nan
    return dict(loading_rate_pn_s=float(b), lr_r2=float(r2), lr_window_ms=float((tt[-1] - tt[0]) * 1000), lr_n=int(len(tt)),
                lr_window_F_start=float(ff[:5].mean()), lr_window_F_end=float(ff[-5:].mean()), lr_flags=";".join(flags),
                lr_fit_slope=b, lr_fit_icpt=a0), Frup, (s, e)


# --------------------------------------------------------------------------- results
@dataclass
class RunResult:
    """One processed run: the full FE table, its cycle rows (puppet runs only), and the run's meta record."""

    bead: str
    tether: str
    run: str
    run_type: str
    run_subtype: str | None
    fe: pd.DataFrame
    cycles: list[dict[str, Any]]
    meta: dict[str, Any]
    contexts: dict[int, dict[str, Any]] = field(default_factory=dict, repr=False)  # per-cycle arrays for QC figures

    def cycles_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.cycles)

    def meta_json(self) -> str:
        """The meta record as the script wrote ``<bead>_<run>_meta.json`` (byte-identical with default settings).

        A per-bead/tether floor has tuple keys, which the script could not write; it is written as a list here.
        """
        return json.dumps(_json_safe_meta(self.meta), indent=1, default=str)


def _json_safe_meta(meta: Mapping[str, Any]) -> dict[str, Any]:
    m = dict(meta)
    prm = m.get("params")
    if isinstance(prm, Mapping) and prm.get("det_min_extension_by_key"):
        prm = dict(prm)
        prm["det_min_extension_by_key"] = [{"bead": k[0], "tether": k[1], "nm": v} for k, v in prm["det_min_extension_by_key"].items()]
        m["params"] = prm
    return m


def calibration_inputs(cal: Mapping[str, Any], session: str, bead: str) -> dict[str, Any]:
    """Check that a calibration record is this session's and this bead's own, and return what processing uses."""
    if str(cal.get("bead")) != bead:
        raise CalibrationError(f"Calibration record is for {cal.get('bead')!r}, not {bead!r}. Calibrations are never borrowed.")
    if cal.get("session") is not None and str(cal["session"]) != str(session):
        raise CalibrationError(f"Calibration record is from session {cal['session']!r}, not {session!r}. Calibrations are never borrowed.")
    file = str(cal.get("file") or "")
    if file:
        check_calibration_bead(bead, file)
    kpm = cal.get("k_per_mw_clean")
    if kpm is None or not np.isfinite(float(kpm)) or float(kpm) <= 0:
        raise CalibrationError(f"Calibration record for {session} {bead} has no usable k_per_mw_clean.")
    flag = cal.get("cal_flag")
    flag = "" if flag is None or (not isinstance(flag, str) and pd.isna(flag)) else str(flag)
    fc = cal.get("fc_clean_hz")
    return {"k_per_mw": float(kpm), "file": file, "fc_hz": float(fc) if fc is not None else float("nan"),
            "cal_flag": flag, "cal_version": cal.get("cal_version")}


class RunProcessor:
    """Processes the runs of one session in order.

    The scripts process every run of a session in sorted order and pool the zipped/open branch templates of each
    tether's dynamic runs, which the constant runs of that tether fall back on. Keep one processor per session and
    feed it runs in :func:`run_sort_key` order to get the same result.
    """

    def __init__(self, session: str, raw_root: str | Path, settings: ProcessingSettings | None = None):
        self.session = session
        self.raw_root = Path(raw_root)
        self.settings = settings or ProcessingSettings()
        self.P = self.settings.params()
        self.tether_templates: dict[tuple[str, str], tuple[list, list]] = {}

    def process(self, bead: str, dat_rel: str, calibration: Mapping[str, Any], run_type: str,
                run_subtype: str | None = None) -> RunResult:
        from optical_trap_toolbox import read_companion_params
        from optical_trap_puppet import read_puppet
        import optical_trap_tidy as T

        P = self.P
        SESSION = self.session
        dat = self.raw_root / dat_rel
        stem = dat.name[: -len(".dat")] if dat.name.endswith(".dat") else dat.stem
        if run_type not in RUN_TYPES_PROCESSED:
            raise ProcessingError(f"{bead}/{stem}: run type {run_type!r} is not processed into FE traces "
                                  f"(processed types: {RUN_TYPES_PROCESSED}; calibrations use the calibration step).")
        if run_type == "puppet" and run_subtype not in ("dynamic", "constant"):
            raise ProcessingError(f"{bead}/{stem}: a puppet run needs subtype dynamic or constant.")
        if not dat.is_file():
            raise ProcessingError(f"{dat_rel!r} is missing.")
        ci = calibration_inputs(calibration, SESSION, bead)
        kpm = ci["k_per_mw"]; cal_flag = ci["cal_flag"]
        pr = read_companion_params(dat)
        expected = {"tether_formation": 1, "oscillator": 2, "puppet": 3}[run_type]
        if pr.get("mode_code") is not None and pr["mode_code"] != expected:
            raise ProcessingError(f"{bead}/{stem}: params mode {pr['mode_code']} does not match run type {run_type!r}.")
        tether = stem.split("_")[0]
        meta = dict(session=SESSION, bead=bead, tether=tether, run=stem, params_mode_code=pr["mode_code"], params_mode=pr["mode"],
                    schedule=pr["schedule_rows"] if pr["mode_code"] == 3 else pr["tether_voltages"],
                    cal_file=ci["file"], k_per_mw_track1=kpm, cal_fc_hz=ci["fc_hz"], cal_flag=cal_flag, params=P)
        rows: list[dict[str, Any]] = []
        contexts: dict[int, dict[str, Any]] = {}
        if run_type in ("tether_formation", "oscillator"):
            df = T.load_tidy(dat, k_per_mw=kpm)
            if run_type == "tether_formation":
                df = T.find_routine_segments(df, mode="tether_detection"); df = T.label_cycles(df); df = T.apply_valid_mask(df)
                df = T.compute_force_reference(df, "measure_ref")
                cyc = df.fe_attempt
            else:
                df = T.find_routine_segments(df, mode="oscillator"); df = T.label_cycles(df); df = T.apply_valid_mask(df)
                df = T.compute_force_reference(df, "high_hold_tail")
                cyc = df.cycle
            _check_stiffness(df.stiffness_pn_per_nm.to_numpy(), kpm, dat)
            raw = np.loadtxt(dat); vm = df["valid"].to_numpy(bool)
            r1 = np.abs(np.median(raw[vm, 3] - raw[vm, 1])) / 2; r2 = np.abs(np.median(raw[vm, 4] - raw[vm, 2])) / 2
            out = pd.DataFrame(dict(time_s=df.time_s, cycle=cyc, segment=df.state_code, phase=df.phase, voltage_v=df.voltage_v, power_mw=df.power_mw,
                                    k_eff_pn_per_nm=df.stiffness_pn_per_nm, trap1_nm=df.trap1_pos_nm, force_ref_nm=df.force_ref_nm, force_pN=df.force_pn,
                                    extension_nm_raw=df.extension_nm, extension_nm=df.extension_nm - r1 - r2, valid=df["valid"]))
            if run_type == "tether_formation":
                meta.update(force_zero='toolkit compute_force_reference(method="measure_ref"): mean trap1 over the state-27 measure-reference hold before each pull (fe_attempt = cycle); force NaN outside attempts',
                            segment_column="instrument state code", bead1_radius_nm=float(r1), bead2_radius_nm=float(r2))
            else:
                meta.update(force_zero='toolkit compute_force_reference(method="high_hold_tail"): mean trap1 over the tail of the preceding high-voltage hold (oscillator default)',
                            segment_column="instrument state code", bead1_radius_nm=float(r1), bead2_radius_nm=float(r2))
        else:
            df = read_puppet(dat, stiffness=kpm, dv_threshold=P["dv_threshold"])
            t = df.time_s.to_numpy(); V = df.voltage_v.to_numpy(); t1 = df.trap1_nm.to_numpy(); k = df.k_eff.to_numpy(); valid = df.valid.to_numpy(bool)
            _check_stiffness(k, kpm, dat)
            dt = float(np.median(np.diff(t)))
            sch = pr["puppet_schedule"]; Vtop = sch[0]["target_v"]; V3 = sch[2]["target_v"]
            tops = [(s, e) for s, e in contiguous(np.abs(V - Vtop) < P["top_hold_tol_v"]) if e - s >= P["min_top_hold_samples"]]
            cyc = np.full(len(df), -1); ref = np.full(len(df), np.nan)
            nz = int(P["zero_window_s"] / dt)
            refs = []
            for c, (s, e) in enumerate(tops):
                zs = max(s, e - nz); m = np.arange(zs, e); m = m[valid[m]]; r = float(np.mean(t1[m])); refs.append(r)
                nxt = tops[c + 1][0] if c + 1 < len(tops) else len(df)
                cyc[s:nxt] = c; ref[s:nxt] = r
            if tops:
                ref[:tops[0][0]] = refs[0]
            F = (t1 - ref) * k
            out = pd.DataFrame(dict(time_s=t, cycle=cyc, segment=df.segment_id, phase=df.phase, voltage_v=V, power_mw=df.power_mw, k_eff_pn_per_nm=k, trap1_nm=t1,
                                    force_ref_nm=ref, force_pN=F, extension_nm_raw=df.extension_nm, extension_nm=df.extension_nm_corrected, valid=valid))
            meta.update(force_zero=f'per cycle: mean trap1 (valid frames) over the last {P["zero_window_s"]} s of the {Vtop} V hold that starts the cycle; frames before the first such hold use the first hold',
                        segment_column="read_puppet segment_id (dv_threshold=2e-5)", bead1_radius_nm=float(df.bead1_radius_nm.iloc[0]), bead2_radius_nm=float(df.bead2_radius_nm.iloc[0]),
                        n_top_holds=len(tops))
            is_const = run_subtype == "constant"
            Xc = out.extension_nm.to_numpy()
            for c in range(len(tops)):
                s_top, e_top = tops[c]; nxt = tops[c + 1][0] if c + 1 < len(tops) else None
                if nxt is None:
                    continue  # trailing top hold without a following pull
                seg_idx = np.arange(e_top, nxt)
                low = seg_idx[V[seg_idx] <= min(V[seg_idx]) + 0.005]
                V3_meas = float(np.median(V[low]))
                a_full, b_full = e_top, int(low[-1]) + 1
                hold_start_i = int(low[0]); hold_end_i = int(low[-1])
                V2 = float(sch[1]["target_v"]) if len(sch) > 1 else 7.2
                plat = (np.abs(V[e_top:hold_end_i + 1] - V2) <= 0.015) & valid[e_top:hold_end_i + 1]
                x72 = float(np.median(Xc[e_top:hold_end_i + 1][plat])) if plat.any() else np.nan
                xmin_taut = (x72 - P["taut_margin_nm"]) if np.isfinite(x72) else None
                a_search = a_full
                if not is_const:
                    at72 = np.flatnonzero((np.abs(V[e_top:hold_end_i + 1] - V2) <= 0.015) & valid[e_top:hold_end_i + 1])
                    if len(at72):
                        a_search = e_top + int(at72[0])
                vi = np.arange(a_full - 105, b_full); vi = vi[(vi >= 0) & valid[vi]]
                tv, Fv, Xv = t[vi], F[vi], Xc[vi]
                a = int(np.searchsorted(vi, a_search)); b = len(vi)
                wkey = "constant" if is_const else int(sch[2]["hold_length"])
                if wkey not in P["det_windows"]:
                    raise ProcessingError(f"{bead}/{stem}: no detection window for commanded rate {wkey!r}; "
                                          f"add one to det_windows (have {sorted(map(str, P['det_windows']))}).")
                win = P["det_windows"][wkey]
                min_ext = resolve_min_extension(P, bead, tether)
                ev, diag = detect_event(P, tv, Fv, Xv, a, b, win, xmin_taut=xmin_taut, min_extension=min_ext, V=V[vi])
                if ev is None and is_const:  # second pass: fast windows, approach ramp + first 50 ms of the hold
                    win = P["det_windows"][10000]
                    b2 = int(np.searchsorted(vi, hold_start_i + 70)) + win[1] + 2 * win[2]
                    ev, diag = detect_event(P, tv, Fv, Xv, a, min(b, b2), win, min_force=P["det2_min_force_pn"], xmin_taut=xmin_taut, min_extension=min_ext, V=V[vi])
                    if ev is not None:
                        diag["det_second_pass_fast_windows"] = True
                diag["det_window_samples"] = f"pre{win[0]}/gap{win[1]}/post{win[2]}x2"
                diag["search_t0_s"] = float(t[a_search]); diag["search_t1_s"] = float(t[b_full - 1])
                diag["top_hold_end_s"] = float(t[e_top])
                diag["step2_ext_nm"] = x72
                rate_lab = sch[2]["hold_length"]
                later = diag.pop("later_candidates", None)
                row = dict(session=SESSION, bead=bead, tether=tether, run=stem, cycle=c, experiment_type="constant" if is_const else "dynamic",
                           commanded_rate_param=rate_lab, commanded_step3_V_params=V3, step3_V_measured=V3_meas,
                           cycle_t0_s=float(t[s_top]), cal_flag=cal_flag, k_per_mw=kpm, power_mw=float(np.nanmedian(df.power_mw)))
                row["cycle_Fmax_pn"] = float(np.nanmax(Fv[a:b])) if b > a else np.nan
                row["n_invalid_in_window"] = int((~valid[a_full:b_full]).sum())
                row["search_t0_s"] = diag.get("search_t0_s", float(t[a_search]))
                row["search_t1_s"] = diag.get("search_t1_s", float(t[b_full - 1]))
                row["top_hold_end_s"] = diag.get("top_hold_end_s", float(t[e_top]))
                row["step2_ext_nm"] = diag.get("step2_ext_nm", x72)
                row["xmin_taut_nm"] = diag.get("xmin_taut_nm", (xmin_taut if xmin_taut is not None else np.nan))
                row["det_min_extension_nm"] = diag.get("det_min_extension_nm", (min_ext if min_ext is not None else np.nan))
                if later:
                    row["later_candidates"] = json.dumps(later)
                lrw = None
                if ev is not None:
                    lr, Frup, lrw = loading_fit(P, tv, Fv, ev, a)
                    row.update(event=True, event_time_s=float(tv[ev]), rupture_force_pn=float(Frup), **diag)
                    row["event_voltage_v"] = float(V[vi[ev]])
                    row["post_event_force_pn"] = float(np.mean(Fv[ev + win[1]:ev + win[1] + 2 * win[2]]))
                    row["event_extension_nm"] = float(np.mean(Xv[max(ev - 16, 0):ev - 2]))
                    if not is_const:
                        row.update({kk: vv for kk, vv in lr.items() if not kk.startswith("lr_fit")})
                        row["lr_window_dF_target_pn"] = P["lr_dF_pn"]
                    row["big_drop_flag"] = diag.get("det_drop_pn", 0) >= P["big_drop_pn"]
                else:
                    row.update(event=False, det_window_samples=f"pre{win[0]}/gap{win[1]}/post{win[2]}x2")
                if is_const:
                    hs = t[hold_start_i]; he = t[hold_end_i]
                    row["hold_start_s"] = float(hs); row["hold_duration_s"] = float(he - hs)
                    settle = hs + P["hold_settle_s"]
                    if ev is not None and tv[ev] >= hs:
                        row["lifetime_s"] = float(tv[ev] - hs); row["censored"] = False
                        m = (tv >= settle) & (tv < tv[ev] - P["rup_win"][1] * dt)
                        row["hold_mean_force_pn"] = float(np.mean(Fv[m])) if m.any() else np.nan
                        m2 = (tv > tv[ev] + 0.05) & (tv <= he); row["hold_force_after_event_pn"] = float(np.mean(Fv[m2])) if m2.any() else np.nan
                    elif ev is not None:
                        row["lifetime_s"] = np.nan; row["censored"] = False; row["event_before_hold_start"] = True
                        row["event_minus_hold_start_s"] = float(tv[ev] - hs)
                        m2 = (tv >= settle) & (tv <= he); row["hold_force_after_event_pn"] = float(np.mean(Fv[m2])) if m2.any() else np.nan
                    else:
                        # PR 5 lifetime policy: a hold that survived has no lifetime (the 9NT script stored the hold
                        # duration here as a censored lifetime). ``censored`` stays True as the "survived" label.
                        row["lifetime_s"] = np.nan; row["censored"] = True
                        m = (tv >= settle) & (tv <= he); row["hold_mean_force_pn"] = float(np.mean(Fv[m]))
                row["_vi"] = vi; row["_ev"] = ev; row["_lrw"] = lrw; row["_a"] = a; row["_b"] = b
                rows.append(row)
            # ---------- classify no-event cycles: already open vs zipped-without-event ----------
            evc = [r for r in rows if r["event"]]
            TETHER_TPL = self.tether_templates
            if is_const:
                zl = [r["hold_mean_force_pn"] for r in rows if r["event"] and np.isfinite(r.get("hold_mean_force_pn", np.nan)) and r.get("lifetime_s", 0) >= 0.2]
                ol = [r["hold_force_after_event_pn"] for r in rows if r["event"] and np.isfinite(r.get("hold_force_after_event_pn", np.nan))]
                zlev, olev = (np.median(zl) if zl else np.nan), (np.median(ol) if ol else np.nan)
                meta.update(const_zipped_level_pn=float(zlev) if np.isfinite(zlev) else None, const_open_level_pn=float(olev) if np.isfinite(olev) else None)
            else:
                bins = np.arange(1.5, 30, 0.25)
                zX, oX = [[] for _ in bins], [[] for _ in bins]
                for r in evc:
                    vi, ev, a, b = r["_vi"], r["_ev"], r["_a"], r["_b"]
                    Fv, Xv = F[vi], Xc[vi]
                    for sl, store in ((slice(a, ev - 2), zX), (slice(ev + 30, b), oX)):
                        bi = np.digitize(Fv[sl], bins) - 1
                        for q in np.unique(bi):
                            if 0 <= q < len(bins):
                                store[q].extend(Xv[sl][bi == q].tolist())
                zmed = np.array([np.median(x) if len(x) > 50 else np.nan for x in zX]); omed = np.array([np.median(x) if len(x) > 50 else np.nan for x in oX])
                tk = (bead, tether); pz, po = TETHER_TPL.setdefault(tk, ([[] for _ in bins], [[] for _ in bins]))
                for q in range(len(bins)):
                    pz[q].extend(zX[q]); po[q].extend(oX[q])
            for r in rows:
                r["already_open"] = False; r["no_event"] = not r["event"]; r["open_class_basis"] = ""
                if r["event"]:
                    continue
                vi, a, b = r["_vi"], r["_a"], r["_b"]
                if is_const:
                    hf = r.get("hold_mean_force_pn", np.nan)
                    if np.isfinite(zlev) and np.isfinite(olev):
                        r["already_open"] = bool(abs(hf - olev) < abs(hf - zlev)); r["open_class_basis"] = f"hold force {hf:.2f} vs zipped {zlev:.2f} / open {olev:.2f} pN"
                    elif (bead, tether) in TETHER_TPL:
                        bins = np.arange(1.5, 30, 0.25); pz, po = TETHER_TPL[(bead, tether)]
                        zm = np.array([np.median(x) if len(x) > 50 else np.nan for x in pz]); om = np.array([np.median(x) if len(x) > 50 else np.nan for x in po])
                        hs_, he_ = r["hold_start_s"] + P["hold_settle_s"], r["hold_start_s"] + r["hold_duration_s"]
                        vi = r["_vi"]; tv_ = t[vi]; m = (tv_ >= hs_) & (tv_ <= he_)
                        Fh, Xh = F[vi][m], Xc[vi][m]; bi = np.digitize(Fh, bins) - 1; ok = (bi >= 0) & (bi < len(bins))
                        dz = Xh[ok] - zm[bi[ok]]; do = Xh[ok] - om[bi[ok]]; both = np.isfinite(dz) & np.isfinite(do)
                        if both.sum() > 50:
                            mdz, mdo = np.median(dz[both]), np.median(do[both])
                            r["already_open"] = bool(abs(mdo) < abs(mdz))
                            r["open_class_basis"] = f"tether-level dynamic templates: ext offset vs zipped {mdz:.0f} nm, vs open {mdo:.0f} nm (n={both.sum()})"
                        else:
                            r["open_class_basis"] = "unclassified (hold force outside tether templates)"
                    else:
                        r["open_class_basis"] = "unclassified (no event cycles to build zipped/open levels)"
                else:
                    Fv, Xv = F[vi][a:b], Xc[vi][a:b]
                    bi = np.digitize(Fv, bins) - 1; ok = (bi >= 0) & (bi < len(bins)) & (Fv >= 2.0)
                    if ok.sum() > 50 and np.isfinite(zmed).any() and np.isfinite(omed).any():
                        dz = Xv[ok] - zmed[bi[ok]]; do = Xv[ok] - omed[bi[ok]]
                        both = np.isfinite(dz) & np.isfinite(do)
                        if both.sum() > 50:
                            mdz, mdo = np.median(dz[both]), np.median(do[both])
                            r["already_open"] = bool(abs(mdo) < abs(mdz)); r["open_class_basis"] = f"median ext offset vs zipped {mdz:.0f} nm, vs open {mdo:.0f} nm (n={both.sum()})"
                        else:
                            r["open_class_basis"] = "unclassified (force range of cycle does not overlap both templates)"
                    else:
                        r["open_class_basis"] = "unclassified (no templates or too few frames)"
                if not r["already_open"] and not is_const:
                    r["censored"] = True  # zipped through the whole pull without a detected event; censored at cycle Fmax
                if r["already_open"] and is_const:
                    r["censored"] = np.nan; r["lifetime_s"] = np.nan
            for r in rows:
                lab = "event" if r["event"] else ("already_open" if r["already_open"] else "no_event")
                r["qc_plot"] = f"qc_events/{bead}_{stem}/cycle{r['cycle']:02d}_{lab}.png"
                contexts[int(r["cycle"])] = {"vi": r["_vi"], "ev": r["_ev"], "lrw": r["_lrw"], "is_const": is_const}
            for r in rows:
                for kk in ("_vi", "_ev", "_lrw", "_a", "_b"):
                    r.pop(kk)
        for kk in ("k_per_mw_track1", "cal_flag"):
            out[kk] = meta[kk]
        out.insert(0, "run", stem); out.insert(0, "tether", tether); out.insert(0, "bead", bead); out.insert(0, "session", SESSION)
        return RunResult(bead=bead, tether=tether, run=stem, run_type=run_type, run_subtype=run_subtype, fe=out,
                         cycles=rows, meta=meta, contexts=contexts)


def _check_stiffness(k: np.ndarray, kpm: float, dat: Path) -> None:
    """Per-sample stiffness must equal ``apply_k_per_mw`` (bead's k per mW times the run's own per-sample power)."""
    vf = dat.with_name(dat.name[: -len(".dat")] + "_Voltage.dat")
    if not vf.is_file():
        raise ProcessingError(f"{dat.name}: no _Voltage.dat next to the run; per-sample stiffness needs it.")
    kc = apply_k_per_mw(kpm, vf)["k_eff_pn_per_nm"].to_numpy(float)
    if len(kc) != len(k) or not np.array_equal(np.asarray(k, float), kc, equal_nan=True):
        raise ProcessingError(f"{dat.name}: per-sample stiffness from the reader does not match apply_k_per_mw.")


def run_sort_key(bead_folder: str, stem: str) -> tuple[str, str]:
    """The scripts' run order: ``sorted(raw.glob('Bead_*/*_params.dat'))``."""
    return (bead_folder, stem + "_params.dat")


# --------------------------------------------------------------------------- session tables (build_results.py)
_QC_CLEAN = "fmax_outlier|tether_break|big_drop|lr_r2_lt|params_mismatch"
RUPTURE_TABLE_COLUMNS = [
    "session", "bead", "tether", "run", "cycle", "experiment_type", "commanded_rate_param", "commanded_step3_V_params",
    "step3_V_measured", "event", "event_time_s", "rupture_force_pn", "loading_rate_pn_s", "lr_window_ms", "lr_n",
    "lr_window_dF_target_pn", "lr_r2", "hold_start_s", "hold_duration_s", "lifetime_s", "event_minus_hold_start_s",
    "censored", "hold_mean_force_pn", "hold_force_after_event_pn", "already_open", "no_event", "cal_flag", "qc_flags",
    "post_event_force_pn", "det_drop_pn", "det_rise_nm", "det_window_samples", "event_extension_nm", "search_t0_s",
    "search_t1_s", "top_hold_end_s", "step2_ext_nm", "xmin_taut_nm", "det_min_extension_nm", "n_candidates",
    "n_later_candidates", "cycle_Fmax_pn", "k_per_mw", "power_mw", "open_class_basis", "qc_plot"]


def cycles_csv_roundtrip(cycles: pd.DataFrame) -> pd.DataFrame:
    """The cycle rows as ``build_results.py`` saw them: written to ``_all_cycles_raw.csv`` and read back."""
    buf = io.StringIO()
    cycles.to_csv(buf, index=False)
    buf.seek(0)
    boolean_columns = ("event", "censored", "already_open", "no_event", "big_drop_flag")
    dtype = {column: "object" for column in boolean_columns if column in cycles.columns}
    d = pd.read_csv(buf, dtype=dtype)
    for column in boolean_columns:
        if column not in d.columns:
            continue
        d[column] = d[column].map(
            lambda value: True if isinstance(value, str) and value.strip().lower() == "true"
            else False if isinstance(value, str) and value.strip().lower() == "false"
            else value
        )
        if d[column].notna().all():
            d[column] = d[column].astype(bool)
    return d


def build_rupture_tables(cycles: pd.DataFrame, session: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The rupture table (one row per puppet cycle, with QC flags) and the per-run summary, as ``build_results.py``.

    The input is the session's full cycle table (``_all_cycles_raw``). The script's table holds every dynamic run and
    every run whose raw file name contains ``const`` or ``contant``; here it holds every puppet run, which is the same
    set for the 9NT sessions.
    """
    d = cycles_csv_roundtrip(cycles) if len(cycles) else cycles.copy()
    if len(d) == 0:
        return pd.DataFrame(columns=RUPTURE_TABLE_COLUMNS), pd.DataFrame()
    if "session" not in d.columns:
        d.insert(0, "session", session)
    d = d[d.session.astype(str) == session].copy()
    d["in_table"] = d["experiment_type"].isin(["dynamic", "constant"])
    fl = []
    med_fmax = d.groupby(["bead", "run"]).cycle_Fmax_pn.transform("median")
    for i, r in d.iterrows():
        f = []
        if r.experiment_type == "dynamic" and abs(r.cycle_Fmax_pn - med_fmax[i]) > 0.10 * med_fmax[i]: f.append("fmax_outlier_gt10pct_vs_run_median")
        if r.event and r.post_event_force_pn < 1.0: f.append("tether_break_suspect_post_force_lt1pN")
        if r.event and r.get("big_drop_flag", False) is True: f.append("big_drop_ge8pN")
        if abs(r.step3_V_measured - r.commanded_step3_V_params) > 0.02: f.append(f"params_mismatch_step3_V_params{r.commanded_step3_V_params}_measured{r.step3_V_measured:.2f}")
        if r.event and isinstance(r.get("lr_flags"), str) and r.lr_flags: f.append(r.lr_flags)
        if r.event and r.experiment_type == "dynamic" and r.lr_r2 < 0.5: f.append("lr_r2_lt_0.5")
        if r.experiment_type == "constant" and r.get("event_before_hold_start") is True: f.append("event_before_hold_start")
        if not r.event and not r.already_open and str(r.open_class_basis).startswith("unclassified"): f.append("no_event_open_state_unclassified")
        fl.append(";".join(f))
    d["qc_flags"] = fl
    if "censored" in d.columns:
        d["censored"] = d["censored"].map(lambda v: v if isinstance(v, bool) else (str(v) == "True") if str(v) in ("True", "False") else np.nan)
    cols = list(RUPTURE_TABLE_COLUMNS)
    for _c in cols:
        if _c not in d.columns:
            d[_c] = np.nan
    tab = d[d.in_table][cols].copy()
    tab.loc[tab.experiment_type == "dynamic", ["hold_start_s", "hold_duration_s", "lifetime_s", "event_minus_hold_start_s", "hold_mean_force_pn", "hold_force_after_event_pn"]] = np.nan
    tab["cal_flag"] = tab.cal_flag.astype(object).fillna(""); tab["commanded_rate_param"] = tab.commanded_rate_param.astype(int)
    S = []
    for (b, run), g in tab.groupby(["bead", "run"], sort=False):
        ev = g[g.event]; clean = ev[~ev.qc_flags.str.contains(_QC_CLEAN, na=False)]
        s = dict(session=session, bead=b, run=run, type=g.experiment_type.iloc[0], commanded_rate_param=g.commanded_rate_param.iloc[0], n_cycles=len(g), n_events=len(ev),
                 n_already_open=int(g.already_open.sum()), n_no_event_not_open=int((~g.event & ~g.already_open).sum()), cal_flag=g.cal_flag.iloc[0])
        if s["type"] == "dynamic":
            s.update(median_rupture_force_pn=ev.rupture_force_pn.median(), median_loading_rate_pn_s=ev.loading_rate_pn_s.median(), median_lr_r2=ev.lr_r2.median(),
                     median_lr_window_ms=ev.lr_window_ms.median(), n_events_without_qc_flags=len(clean),
                     median_rupture_force_pn_unflagged=clean.rupture_force_pn.median(), median_loading_rate_pn_s_unflagged=clean.loading_rate_pn_s.median())
        else:
            h = g[~g.already_open]
            s.update(step3_V_params=g.commanded_step3_V_params.iloc[0] if "commanded_step3_V_params" in g else np.nan,
                     step3_V_measured_per_hold=", ".join(f"{x:.2f}" for x in g.step3_V_measured),
                     # Survived holds have no lifetime and are not listed (the script listed them as "<duration>+").
                     lifetimes_s=", ".join("nan" if pd.isna(x) else f"{x:.3f}" for x, c in zip(h.lifetime_s, h.censored) if pd.isna(c) or c == False),  # noqa: E712
                     n_censored=int((h.censored == True).sum()), n_event_before_hold_start=int(g.event_minus_hold_start_s.notna().sum()),  # noqa: E712
                     median_lifetime_uncensored_s=h[(h.censored == False)].lifetime_s.median(),  # noqa: E712
                     mean_hold_force_pn=", ".join("nan" if pd.isna(x) else f"{x:.2f}" for x in h.hold_mean_force_pn),
                     median_event_force_pn=g[g.event].rupture_force_pn.median())
        S.append(s)
    return tab.reset_index(drop=True), pd.DataFrame(S)


CONSTANT_LIFETIME_COLUMNS = [
    "session", "bead", "tether", "run", "cycle", "commanded_rate_param", "commanded_step3_V_params", "step3_V_measured",
    "hold_start_s", "hold_duration_s", "event_time_s", "lifetime_s", "hold_mean_force_pn", "hold_force_after_event_pn",
    "rupture_force_pn", "post_event_force_pn", "cal_flag", "k_per_mw", "qc_flags", "qc_plot"]

# Recorded in every processing version that holds raw-processed runs (processing.json ``params.lifetime_policy``).
LIFETIME_POLICY = {
    "version": 1,
    "hold_start": "first frame of the cycle at its lowest measured voltage (within 0.005 V)",
    "hold_end": "last frame at that voltage",
    "lifetime": "event time minus hold start, for holds that ruptured during the hold only",
    "survived_holds": "no lifetime (lifetime_s empty, censored=True as a label); left out of constant_lifetimes",
    "events_before_hold_start": "labelled event_before_hold_start, with event_minus_hold_start_s; no lifetime",
    "events_inside_settle": "lifetime kept; hold_mean_force_pn empty when no frame lies between the settle and the event",
    "already_open": "hold force nearer the run's open level than its zipped level (zipped level from events with lifetime >= 0.2 s)",
    "hold_settle_s_setting": "hold_settle_s",
    "hold_mean_force": "mean force from hold start + hold_settle_s to 2 samples (measured median dt) before the event",
    "calibration": "each bead's own active calibration only",
}


def build_constant_lifetimes(rupture_table: pd.DataFrame) -> pd.DataFrame:
    """The constant-force lifetime table: one row per hold that ruptured during the hold, nothing else.

    Built from the rupture table, so it carries its QC flags. Survived holds, already-open holds and events before
    hold start have no lifetime and are left out.
    """
    t = rupture_table
    if len(t) == 0 or "experiment_type" not in t.columns:
        return pd.DataFrame(columns=CONSTANT_LIFETIME_COLUMNS)
    m = (t.experiment_type == "constant") & (t.event == True) & t.lifetime_s.notna()  # noqa: E712
    out = t.loc[m].copy()
    for c in CONSTANT_LIFETIME_COLUMNS:
        if c not in out.columns:
            out[c] = np.nan
    return out[CONSTANT_LIFETIME_COLUMNS].reset_index(drop=True)


# --------------------------------------------------------------------------- whole session
@dataclass
class SessionResult:
    session: str
    runs: list[RunResult]
    settings: ProcessingSettings

    def cycles(self) -> pd.DataFrame:
        """All cycle rows (the script's ``_all_cycles_raw.csv``), full precision."""
        rows = [r for run in self.runs for r in run.cycles]
        return pd.DataFrame(rows)

    def tables(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        """(rupture table, per-run summary), as ``build_results.py``."""
        return build_rupture_tables(self.cycles(), self.session)

    def fe(self, bead: str, run: str) -> pd.DataFrame:
        for r in self.runs:
            if r.bead == bead and r.run == run:
                return r.fe
        raise KeyError(f"{bead}/{run} was not processed.")


def find_runs(raw_root: str | Path) -> list[tuple[str, str, str]]:
    """The runs the scripts process: ``(bead folder, stem, dat_rel)`` for every ``Bead_*/*_params.dat`` except calibrations."""
    raw_root = Path(raw_root)
    out = []
    for pf in sorted(raw_root.glob("Bead_*/*_params.dat")):
        stem = pf.name[: -len("_params.dat")]
        if stem.lower().startswith("cal"):
            continue
        out.append((pf.parent.name, stem, f"{pf.parent.name}/{stem}.dat"))
    return out


def process_session(session: str, raw_root: str | Path, calibrations: Mapping[str, Mapping[str, Any]],
                    settings: ProcessingSettings | None = None,
                    runs: Iterable[tuple[str, str, str]] | None = None,
                    run_types: Mapping[tuple[str, str], tuple[str, str | None]] | None = None,
                    skip_missing_calibration: bool = False) -> SessionResult:
    """Process every run of a session in the scripts' order, each with its own bead's calibration.

    ``calibrations`` maps bead to that bead's calibration record (in the GUI, ``Session.active_calibration``). A bead
    with no record raises ``CalibrationMissing`` (or is skipped with ``skip_missing_calibration``); no other bead's
    calibration is used. ``run_types`` maps ``(bead, stem)`` to ``(run_type, subtype)``; by default the importer's
    params-based suggestion is used and an uncertain type is refused.
    """
    from . import rawfiles as rf
    from .store import CalibrationMissing

    raw_root = Path(raw_root)
    proc = RunProcessor(session, raw_root, settings)
    runs = sorted(find_runs(raw_root) if runs is None else runs, key=lambda x: run_sort_key(x[0], x[1]))
    results = []
    for bead, stem, dat_rel in runs:
        if bead not in calibrations:
            if skip_missing_calibration:
                continue
            raise CalibrationMissing(f"No calibration for {session} {bead} (run {stem}). Calibrations are never borrowed from another bead.")
        if run_types and (bead, stem) in run_types:
            rtype, sub = run_types[(bead, stem)]
        else:
            pf = raw_root / Path(dat_rel).with_name(stem + "_params.dat")
            params = rf.read_params(pf) if pf.is_file() else None
            det = rf.detect_run_type(stem, params)
            if det.uncertain or det.suggested_type is None:
                raise ProcessingError(f"{bead}/{stem}: run type is uncertain ({'; '.join(det.reasons)}); pass run_types.")
            rtype, sub = det.suggested_type, det.suggested_subtype
        if rtype == "calibration":
            continue
        results.append(proc.process(bead, dat_rel, calibrations[bead], rtype, sub))
    return SessionResult(session, results, proc.settings)


def source_hashes(raw_root: str | Path, dat_rel: str) -> dict[str, str]:
    """SHA-256 of a run's ``.dat`` and its ``_Voltage.dat`` / ``_params.dat`` companions (those that exist)."""
    raw_root = Path(raw_root)
    dat = raw_root / dat_rel
    stem = dat.name[: -len(".dat")]
    out = {}
    for p in (dat, dat.with_name(stem + "_Voltage.dat"), dat.with_name(stem + "_params.dat")):
        if p.is_file():
            out[p.relative_to(raw_root).as_posix()] = sha256_file(p)
    return out


def flatten_meta(meta: Mapping[str, Any]) -> dict[str, Any]:
    """A run's meta as one table row (nested values as JSON text), like the legacy importer's ``runs_meta``."""
    return {k: (json.dumps(v, default=str) if isinstance(v, (dict, list, tuple)) else v) for k, v in _json_safe_meta(meta).items()}


# --------------------------------------------------------------------------- QC figures (on demand)
def plot_cycle(fe: pd.DataFrame, row: Mapping[str, Any], path: str | Path, *, rup_win: tuple[int, int] = (16, 2)) -> Path:
    """Draw one cycle from the stored FE table and its cycle row: force and extension against time, and force against
    extension, with the search window, the event, the rupture-force window and the hold start marked."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = fe[(fe["cycle"] == row["cycle"]) & fe["valid"].astype(bool)]
    t = c["time_s"].to_numpy(float); F = c["force_pN"].to_numpy(float); X = c["extension_nm"].to_numpy(float)
    ev_t = row.get("event_time_s") if bool(row.get("event")) else None
    if ev_t is not None and np.isfinite(ev_t):
        m = (t >= ev_t - 0.6) & (t <= ev_t + 0.3)
    else:
        t0, t1 = row.get("search_t0_s"), row.get("search_t1_s")
        m = (t >= t0 - 0.1) & (t <= t1) if t0 is not None and t1 is not None else np.ones(len(t), bool)
    fig, ax = plt.subplots(1, 3, figsize=(15, 3.8))
    ax[0].plot(t[m], F[m], lw=.4, color="C0"); ax[0].set_xlabel("Time (s)"); ax[0].set_ylabel("Force (pN)")
    ax[1].plot(t[m], X[m], lw=.4, color="C2"); ax[1].set_xlabel("Time (s)"); ax[1].set_ylabel("Extension (nm, bead corrected)")
    ax[2].plot(X[m], F[m], ",", alpha=.6); ax[2].set_xlabel("Extension (nm, bead corrected)"); ax[2].set_ylabel("Force (pN)")
    if row.get("search_t0_s") is not None:
        for a_ in ax[:2]:
            a_.axvspan(row["search_t0_s"], row["search_t1_s"], color="C0", alpha=0.08, zorder=0)
    if ev_t is not None and np.isfinite(ev_t):
        k = int(np.argmin(np.abs(t - ev_t)))
        for a_ in ax[:2]:
            a_.axvline(ev_t, color="r", lw=.8)
        rs, re_ = max(k - rup_win[0], 0), max(k - rup_win[1], 0)
        ax[0].plot(t[rs:re_], F[rs:re_], "r.", ms=2)
        ax[2].plot(X[k], F[k], "rv")
    hs = row.get("hold_start_s")
    if hs is not None and not (isinstance(hs, float) and np.isnan(hs)):
        for a_ in ax[:2]:
            a_.axvline(hs, color="m", ls="--", lw=.8)
    lab = "event" if row.get("event") else ("already_open" if row.get("already_open") else "no_event")
    extra = f" | {lab}"
    if row.get("event"):
        extra += f" F_rup={row.get('rupture_force_pn', np.nan):.2f} pN"
        lr = row.get("loading_rate_pn_s")
        if lr is not None and np.isfinite(lr):
            extra += f" LR={lr:.2f} pN/s R2={row.get('lr_r2', np.nan):.2f}"
    fig.suptitle(f"{row.get('session', '')} {row['bead']} {row['run']} cycle {row['cycle']}{extra}", fontsize=9)
    fig.tight_layout(); fig.savefig(path, dpi=90); plt.close(fig)
    return path


def export_qc_plots(fe_by_run: Mapping[tuple[str, str], pd.DataFrame], cycles: pd.DataFrame, out_root: str | Path) -> list[Path]:
    """Write one QC figure per cycle to ``out_root / qc_plot`` (the path stored in each cycle row)."""
    out_root = Path(out_root)
    paths = []
    for _, r in cycles.iterrows():
        fe = fe_by_run.get((r["bead"], r["run"]))
        if fe is None:
            continue
        paths.append(plot_cycle(fe, r.to_dict(), out_root / str(r["qc_plot"])))
    return paths


_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def fe_table_name(bead: str, run: str) -> str:
    """Name of a run's FE table in a processing version (``fe/<bead>_<run>``, as the legacy importer uses)."""
    return f"fe/{_SAFE.sub('_', bead)}_{_SAFE.sub('_', run)}"
