"""Session-aware track-1 calibration of one bead from that bead's own calibration file.

The method is the one in the 9NT ``cal_session.py`` script, moved into the package without its hard-coded ``sys.path``:
track-1 position ``x = (col1 + col3) / 2`` in nm, lost-edge sentinel frames (an edge column within 0.01 of -30.27)
linearly interpolated, the toolbox ``compute_averaged_psd`` and ``fit_aliased_psd`` with their defaults, ``k = 2 pi gamma
fc``, k per mW from the calibration file's ``_Voltage.dat`` (toolbox ``load_voltage_file``), and an equipartition check
``kBT / var(detrended x)``. Positions are already in nm, so no detector sensitivity is applied.

Two fit models are available (``CalibrationSettings.fit_model``):

* ``"aliased_lorentzian_noise_floor"`` (the default for new calibrations, issue #64): the same aliased, exposure-filtered
  Lorentzian plus a white detector-noise floor ``2 sigma^2 dt`` with ``sigma`` (nm) fitted, by weighted least squares on
  the PSD with model-based weights ``S_fit(f) / sqrt(blocks)``. Equipartition uses ``kBT / (var - sigma^2)``.
* ``"aliased_lorentzian"``: the toolbox fit exactly as before (selected explicitly).

Bad fits are flagged with a reason against :class:`CalibrationSettings` thresholds. They are never dropped or replaced
with another bead's calibration. Every fit can be drawn as a PSD-fit PNG (:func:`write_psd_figure`).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.signal import detrend

from optical_trap_calibration import compute_averaged_psd, fit_aliased_psd, load_voltage_file

from .manifest import sha256_file

SENSITIVITY_NOTE = "not used: edge-tracker positions are already in nm"

LEGACY_FIT = "aliased_lorentzian"
NOISE_FIT = "aliased_lorentzian_noise_floor"
FIT_MODELS = (NOISE_FIT, LEGACY_FIT)
NOISE_OBJECTIVE = "weighted_model_psd_over_sqrt_blocks"
# The toolbox model's constants (filtpsdaliased): kBT used in the model amplitude, camera exposure, number of aliases.
MODEL_KBT = 4.1
MODEL_EXPOSURE_S = 0.650e-3
MODEL_N_ALIAS = 40


class CalibrationError(ValueError):
    """A calibration that cannot be computed or looked up (for example a missing file or no accepted record)."""


@dataclass(frozen=True)
class CalibrationSettings:
    """PSD parameters and flag thresholds. Every value is written into the calibration record."""

    blocks: int = 64
    low_freq_cutoff_hz: float = 20.0
    notch_low_hz: float = 90.0
    notch_high_hz: float = 120.0
    kbt_pn_nm: float = 4.114
    sentinel_value: float = -30.27
    sentinel_tol: float = 0.01
    max_rms_log10: float = 0.25
    equipartition_min: float = 0.90
    equipartition_max: float = 1.10
    max_sentinel_frames: int = 0
    gamma_lower_bound: float = 1e-6
    fit_model: str = NOISE_FIT
    sigma_max_rel_se: float = 0.25
    sigma_bound_nm: float = 1e-3
    weight_max_rounds: int = 20

    def __post_init__(self) -> None:
        if self.fit_model not in FIT_MODELS:
            raise CalibrationError(f"fit_model must be one of {', '.join(FIT_MODELS)}, not {self.fit_model!r}.")

    def as_record(self) -> dict[str, Any]:
        return {f"setting_{k}": v for k, v in asdict(self).items()}


@dataclass
class CalibrationResult:
    record: dict[str, Any]
    psd: pd.DataFrame
    flags: list[str] = field(default_factory=list)

    @property
    def caption(self) -> str:
        return self.record["figure_caption"]


def settings_from_mapping(m: Any) -> CalibrationSettings:
    """``CalibrationSettings`` from a mapping, refusing unknown keys and values of the wrong type with a message."""
    import dataclasses
    import math

    if not isinstance(m, dict):
        raise CalibrationError("Calibration settings must be an object of setting names and values.")
    kinds = {f.name: f.type for f in dataclasses.fields(CalibrationSettings)}
    out: dict[str, Any] = {}
    for k, v in m.items():
        if k not in kinds:
            raise CalibrationError(f"Unknown calibration setting {k!r}; use one of {', '.join(sorted(kinds))}.")
        t = kinds[k]
        if t in (str, "str"):
            if not isinstance(v, str):
                raise CalibrationError(f"{k} must be text, not {v!r}.")
        elif isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise CalibrationError(f"{k} must be a finite number, not {v!r}.")
        elif t in (int, "int"):
            if float(v) != int(v):
                raise CalibrationError(f"{k} must be a whole number, not {v!r}.")
            v = int(v)
        else:
            v = float(v)
        out[k] = v
    return CalibrationSettings(**out)


def aliased_psd_model(freq: np.ndarray, gamma: float, fc: float, fs: float, sigma_nm: float = 0.0, *,
                      kbt: float = MODEL_KBT, exposure_s: float = MODEL_EXPOSURE_S, n_alias: int = MODEL_N_ALIAS) -> np.ndarray:
    """One-sided PSD (nm^2/Hz): the toolbox's aliased, exposure-filtered Lorentzian plus a white floor ``2 sigma^2 / fs``.

    ``S(f) = sum_j kBT / (pi^2 gamma ((f + j fs)^2 + fc^2)) sinc^2((f + j fs) exposure) + 2 sigma^2 dt``, ``dt = 1/fs``.
    The floor is not filtered by the exposure and does not fold: detector noise is added after the camera averages the
    position, and white noise stays white when sampled. With ``sigma_nm = 0`` and ``fs = 2 * freq[-1]`` this equals
    ``filtpsdaliased``."""
    f = np.asarray(freq, dtype=float)
    total = np.zeros_like(f)
    for j in range(-n_alias, n_alias + 1):
        ft = f + j * fs
        total += kbt / ((np.pi ** 2) * gamma * (ft ** 2 + fc ** 2)) * np.sinc(ft * exposure_s) ** 2
    return total + 2.0 * float(sigma_nm) ** 2 / fs


def fit_aliased_psd_noise_floor(freq: np.ndarray, psd: np.ndarray, fs: float, mask: np.ndarray, *, blocks: int,
                                sigma_upper_nm: float, gamma_lower: float = 1e-6, max_rounds: int = 20) -> dict[str, Any]:
    """Fit gamma, fc and sigma to the PSD inside ``mask`` by weighted least squares with model-based weights.

    The averaged PSD point i is the mean of ``blocks`` periodogram values, so its standard deviation is about
    ``S(f_i) / sqrt(blocks)``. The first round uses the measured PSD for ``S``; each later round uses the previous fit,
    until the parameters change by less than 1e-7 (relative) or ``max_rounds`` rounds have run. Standard errors come
    from the final round's covariance with ``absolute_sigma=True``."""
    from scipy.optimize import curve_fit

    f, y = np.asarray(freq, float)[mask], np.asarray(psd, float)[mask]
    if f.size < 6:
        raise CalibrationError("Too few PSD points in the fit window for the noise-floor fit.")
    if not np.all(np.isfinite(y) & (y > 0)):
        # The weights are S/sqrt(blocks); a zero or non-finite PSD value (e.g. a constant trace) has no usable weight.
        raise CalibrationError("The PSD has zero or non-finite values in the fit window; the noise-floor fit needs "
                               "positive PSD values (is the calibration trace constant?).")
    nb = np.sqrt(float(blocks))

    def model(ff, g, fc, sig):
        return aliased_psd_model(ff, g, fc, fs, sig)

    lb = [gamma_lower, 0.0, 0.0]
    ub = [1e-4, 1000.0, max(float(sigma_upper_nm), 1e-6)]
    p = np.array([2e-5, 100.0, min(1.0, ub[2] / 2)], dtype=float)
    w = y / nb
    converged, rounds, cov = False, 0, None
    for rounds in range(1, max_rounds + 1):
        try:
            pn, cov = curve_fit(model, f, y, p0=p, bounds=(lb, ub), sigma=w, absolute_sigma=True, maxfev=100000)
        except Exception as exc:  # pragma: no cover - fallback error path
            raise RuntimeError(f"PSD noise-floor fitting failed: {exc}") from exc
        done = rounds > 1 and np.all(np.abs(pn - p) <= 1e-7 * np.maximum(np.abs(p), 1e-12))
        p = pn
        if done:
            converged = True
            break
        w = model(f, *p) / nb
        # The model is the Lorentzian plus a non-negative floor, so it should stay positive. If a point is not, refuse
        # rather than clipping the weight to a tiny value (which would give that point an enormous curve_fit weight).
        if not np.all(np.isfinite(w) & (w > 0)):
            raise CalibrationError("The fitted PSD model is not positive at every frequency in the fit window, so the "
                                   "model-based weights cannot be used.")
    with np.errstate(invalid="ignore"):
        se = np.sqrt(np.diag(cov)) if cov is not None else np.full(3, np.nan)
    resid = (y - model(f, *p)) / w
    return {"gamma": float(p[0]), "fc": float(p[1]), "sigma": float(p[2]), "se_gamma": float(se[0]), "se_fc": float(se[1]),
            "se_sigma": float(se[2]), "rounds": int(rounds), "converged": bool(converged),
            "chi2_reduced": float(np.sum(resid ** 2) / max(1, f.size - 3)), "fs": float(fs)}


def _fit(signal: np.ndarray, s: CalibrationSettings) -> dict[str, Any]:
    if s.fit_model == NOISE_FIT:
        return _fit_noise(signal, s)
    fr, ps, _ = compute_averaged_psd(signal, blocks=s.blocks)
    p, fit, k = fit_aliased_psd(fr, ps, low_freq_cutoff=s.low_freq_cutoff_hz, notch_low=s.notch_low_hz, notch_high=s.notch_high_hz)
    m = window_mask(fr, s)
    rms = float(np.sqrt(np.mean(np.log10(ps[m] / fit[m]) ** 2)))
    return {"gamma": float(p[0]), "fc": float(p[1]), "k": float(k), "rms": rms, "fr": fr, "ps": ps, "fit": fit}


def _fit_noise(signal: np.ndarray, s: CalibrationSettings) -> dict[str, Any]:
    fr, ps, _ = compute_averaged_psd(signal, blocks=s.blocks)
    m = window_mask(fr, s)
    fs = 2.0 * float(fr[-1])
    r = fit_aliased_psd_noise_floor(fr, ps, fs, m, blocks=s.blocks, sigma_upper_nm=float(np.std(detrend(signal))),
                                    gamma_lower=s.gamma_lower_bound, max_rounds=s.weight_max_rounds)
    lor = aliased_psd_model(fr, r["gamma"], r["fc"], fs, 0.0)
    floor = np.full_like(fr, 2.0 * r["sigma"] ** 2 / fs)
    fit = lor + floor
    rms = float(np.sqrt(np.mean(np.log10(ps[m] / fit[m]) ** 2)))
    k = 2.0 * np.pi * r["gamma"] * r["fc"]
    return {**r, "k": float(k), "rms": rms, "fr": fr, "ps": ps, "fit": fit, "lorentzian": lor, "floor": floor}


def window_mask(freq: np.ndarray, s: CalibrationSettings) -> np.ndarray:
    """Frequencies inside the fit window (the same points the toolbox fit uses)."""
    m = (freq >= s.low_freq_cutoff_hz) & ~((freq > s.notch_low_hz) & (freq < s.notch_high_hz))
    m[0] = False
    m[-1] = False
    return m


def evaluate_flags(record: dict[str, Any], s: CalibrationSettings) -> list[str]:
    """Reasons the fit fails the thresholds. An empty list means the fit passed."""
    out = []
    if record["rms_log10_clean"] > s.max_rms_log10:
        out.append(f"fit residual rms_log10 {record['rms_log10_clean']:.3f} > {s.max_rms_log10:g}")
    r = record["equipartition_over_psd"]
    if r is not None and np.isfinite(r) and not (s.equipartition_min <= r <= s.equipartition_max):
        out.append(f"equipartition/PSD ratio {r:.3f} outside {s.equipartition_min:g}-{s.equipartition_max:g}")
    if record["n_sentinel_frames"] > s.max_sentinel_frames:
        out.append(f"{record['n_sentinel_frames']} sentinel frame(s) interpolated (> {s.max_sentinel_frames} allowed)")
    if record["gamma_at_lower_bound"]:
        out.append(f"gamma at its lower bound ({s.gamma_lower_bound:g})")
    if record.get("fit_model") == NOISE_FIT:
        sig, se = record.get("sigma_noise_nm"), record.get("sigma_noise_se_nm")
        if sig is None or not np.isfinite(sig) or sig <= s.sigma_bound_nm:
            out.append(f"noise sigma at its lower bound (0 nm, within {s.sigma_bound_nm:g} nm)")
        else:
            rel = se / sig if se is not None and np.isfinite(se) else float("inf")
            if rel > s.sigma_max_rel_se:
                out.append(f"noise sigma poorly constrained (se/sigma {rel:.2f} > {s.sigma_max_rel_se:g})")
        if record.get("noise_var_exceeds_position_var"):
            out.append("noise sigma^2 is not smaller than the position variance; equipartition not computed")
        if not record.get("weights_converged", True):
            out.append(f"weight iterations did not converge in {record.get('weight_rounds')} rounds")
    return out


def check_calibration_bead(bead: str, cal_rel: str) -> None:
    """Reject an obvious bead mismatch between a calibration file and the bead it is used for.

    Both a ``Bead_N`` folder in the path and a ``BeadN...`` / ``Bead_N...`` prefix on a file name with no bead folder
    (for example ``Bead1_Cal100mw.dat``) are checked, so a file-name-only calibration cannot be attached to another bead.
    """
    bead_key = re.sub(r"[^a-z0-9]", "", bead.lower())
    cal_path = Path(cal_rel)
    for part in cal_path.parts[:-1]:
        part_key = re.sub(r"[^a-z0-9]", "", part.lower())
        if re.fullmatch(r"bead[_\s-]*\d+", part, re.IGNORECASE) and part_key != bead_key:
            raise CalibrationError(
                f"Calibration file {cal_rel!r} belongs to bead-folder {part!r}, not requested bead {bead!r}."
            )
    m = re.match(r"(bead)[_\s-]*(\d+)(?!\d)", cal_path.name, re.IGNORECASE)
    if m and f"bead{int(m.group(2))}" != re.sub(r"bead0*(\d)", r"bead\1", bead_key):
        raise CalibrationError(
            f"Calibration file name {cal_path.name!r} names bead {m.group(0)!r}, not requested bead {bead!r}."
        )


_validate_calibration_bead = check_calibration_bead


def calibrate_bead(session: str, bead: str, raw_root: str | Path, cal_rel: str,
                   settings: CalibrationSettings | None = None) -> CalibrationResult:
    """Fit one bead's own calibration file (``cal_rel`` under ``raw_root``). Nothing is written."""
    s = settings or CalibrationSettings()
    _validate_calibration_bead(bead, cal_rel)
    f = Path(raw_root) / cal_rel
    vf = f.with_name(f.stem + "_Voltage.dat")
    if not f.is_file():
        raise CalibrationError(f"Calibration file {cal_rel!r} for {session} {bead} is missing.")
    if not vf.is_file():
        raise CalibrationError(f"Calibration voltage file {vf.name!r} for {session} {bead} is missing; k per mW needs it.")
    d = np.loadtxt(f)
    if d.ndim != 2 or d.shape[1] < 5:
        raise CalibrationError(f"{cal_rel!r} does not have the 7-column layout (time and four edge columns at least).")
    power = float(load_voltage_file(vf))
    bad = (np.abs(d[:, 1:5] - s.sentinel_value) < s.sentinel_tol).any(axis=1)
    x = (d[:, 1] + d[:, 3]) / 2
    xc = x.copy()
    if bad.any():
        if bad.all():
            raise CalibrationError(f"{cal_rel!r}: every frame is a sentinel frame.")
        xc[bad] = np.interp(np.flatnonzero(bad), np.flatnonzero(~bad), x[~bad])
    raw, clean = _fit(x, s), _fit(xc, s)
    var = float(np.var(detrend(xc)))
    kq = s.kbt_pn_nm / var
    ndata = len(xc) // s.blocks
    df = float(clean["fr"][1] - clean["fr"][0]) if len(clean["fr"]) > 1 else 0.0
    sample_rate_hz = float(ndata * df) if df > 0 else 0.0
    vol_rel = str(Path(cal_rel).with_name(vf.name).as_posix())
    rec: dict[str, Any] = {
        "session": session, "bead": bead, "file": Path(cal_rel).as_posix(), "voltage_file": vol_rel,
        "power_mw": power, "n_sentinel_frames": int(bad.sum()),
        "fc_raw_hz": raw["fc"], "k_pn_nm_raw": raw["k"], "k_per_mw_raw": raw["k"] / power, "rms_log10_raw": raw["rms"],
        "gamma_clean": clean["gamma"], "fc_clean_hz": clean["fc"], "k_pn_nm_clean": clean["k"],
        "k_per_mw_clean": clean["k"] / power, "rms_log10_clean": clean["rms"],
        "x_sd_clean_nm": float(np.sqrt(var)), "k_equipartition_pn_nm": float(kq), "k_per_mw_equipartition_clean": kq / power,
        "equipartition_over_psd": float(kq / clean["k"]), "n_samples": int(len(x)), "sample_rate_hz": sample_rate_hz,
        "gamma_at_lower_bound": bool(clean["gamma"] <= s.gamma_lower_bound * 1.0001),
        "sensitivity": SENSITIVITY_NOTE, "track": 1, "method": "toolbox aliased-Lorentzian PSD fit, track 1, sentinel-interpolated",
        "source": "raw_fit", "file_sha256": sha256_file(f), "voltage_sha256": sha256_file(vf),
        **s.as_record(),
    }
    rec["fit_model"] = s.fit_model
    if s.fit_model == NOISE_FIT:
        sig = clean["sigma"]
        ok = var > sig ** 2
        kq = s.kbt_pn_nm / (var - sig ** 2) if ok else float("nan")
        rec.update({
            "method": "aliased-Lorentzian PSD fit plus a white noise floor 2*sigma^2*dt (sigma fitted, nm), weighted least "
                      "squares with model-based weights S/sqrt(blocks), track 1, sentinel-interpolated",
            "fit_objective": NOISE_OBJECTIVE, "sigma_noise_nm": sig, "sigma_noise_se_nm": clean["se_sigma"],
            "gamma_se": clean["se_gamma"], "fc_se_hz": clean["se_fc"],
            "noise_floor_psd_nm2_per_hz": 2.0 * sig ** 2 / clean["fs"], "model_sample_rate_hz": clean["fs"],
            "k_equipartition_uncorrected_pn_nm": float(s.kbt_pn_nm / var),
            "k_equipartition_pn_nm": float(kq), "k_per_mw_equipartition_clean": float(kq / power),
            "equipartition_over_psd": float(kq / clean["k"]), "noise_var_exceeds_position_var": bool(not ok),
            "weight_rounds": clean["rounds"], "weights_converged": clean["converged"], "chi2_reduced": clean["chi2_reduced"],
            "sigma_noise_nm_raw": raw["sigma"],
        })
    flags = evaluate_flags(rec, s)
    rec["cal_flag"] = "; ".join(flags)
    rec["figure_caption"] = caption_for(rec)
    psd = pd.DataFrame({"freq_hz": clean["fr"], "psd_clean": clean["ps"], "fit_clean": clean["fit"],
                        "psd_raw": raw["ps"], "fit_raw": raw["fit"], "in_fit_window": window_mask(clean["fr"], s)})
    if s.fit_model == NOISE_FIT:
        psd["fit_lorentzian_clean"] = clean["lorentzian"]
        psd["noise_floor_clean"] = clean["floor"]
    return CalibrationResult(rec, psd, flags)


def caption_for(rec: dict[str, Any]) -> str:
    flag = rec.get("cal_flag") or "none"
    if rec.get("fit_model") == NOISE_FIT:
        return (f"{rec['session']} {rec['bead']} track 1 ({rec['file']}). Averaged PSD with the fitted aliased Lorentzian "
                f"plus a white noise floor 2σ²Δt (weighted least squares, model-based weights; the noise is taken as white and "
                f"added after the camera exposure, so the floor is flat): fc = {rec['fc_clean_hz']:.2f} Hz, "
                f"k = {rec['k_pn_nm_clean']:.6f} pN/nm, k/mW = {rec['k_per_mw_clean']:.4e} pN/nm/mW at {rec['power_mw']:g} mW, "
                f"σ = {rec['sigma_noise_nm']:.3f} ± {rec['sigma_noise_se_nm']:.3f} nm "
                f"(floor {rec['noise_floor_psd_nm2_per_hz']:.3e} nm²/Hz), "
                f"equipartition/PSD = {rec['equipartition_over_psd']:.3f} with kBT/(var − σ²) "
                f"({rec['k_equipartition_uncorrected_pn_nm'] / rec['k_pn_nm_clean']:.3f} uncorrected), "
                f"residual rms_log10 = {rec['rms_log10_clean']:.3f}, sentinel frames = {rec['n_sentinel_frames']}. "
                f"Flags: {flag}.")
    return (f"{rec['session']} {rec['bead']} track 1 ({rec['file']}). Averaged PSD with the fitted aliased Lorentzian: "
            f"fc = {rec['fc_clean_hz']:.2f} Hz, k = {rec['k_pn_nm_clean']:.6f} pN/nm, "
            f"k/mW = {rec['k_per_mw_clean']:.4e} pN/nm/mW at {rec['power_mw']:g} mW, "
            f"equipartition/PSD = {rec['equipartition_over_psd']:.3f}, residual rms_log10 = {rec['rms_log10_clean']:.3f}, "
            f"sentinel frames = {rec['n_sentinel_frames']}. Flags: {flag}.")


def write_psd_figure(rec: dict[str, Any], psd: pd.DataFrame, path: str | Path) -> Path:
    """Write the PSD-fit PNG: PSD and fit (log-log), fc marked, excluded regions shaded, residuals, numbers and flags."""
    import matplotlib

    matplotlib.use("Agg", force=False)
    import matplotlib.pyplot as plt

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fr = psd["freq_hz"].to_numpy()
    sel = fr > 0
    win = psd["in_fit_window"].to_numpy()
    fig, (ax, axr) = plt.subplots(2, 1, figsize=(7.5, 6.2), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    if rec["n_sentinel_frames"]:
        ax.loglog(fr[sel], psd["psd_raw"].to_numpy()[sel], ".", ms=2, color="#e3a46b", alpha=0.6,
                  label="raw PSD (before sentinel interpolation)")
    ax.loglog(fr[sel], psd["psd_clean"].to_numpy()[sel], ".", ms=2.5, color="0.35", label="averaged PSD (track 1)")
    noise = rec.get("fit_model") == NOISE_FIT and "noise_floor_clean" in psd.columns
    ax.loglog(fr[sel], psd["fit_clean"].to_numpy()[sel], "-", color="#c0392b", lw=1.6,
              label="aliased Lorentzian + white noise floor fit" if noise else "aliased Lorentzian fit")
    if noise:
        ax.loglog(fr[sel], psd["fit_lorentzian_clean"].to_numpy()[sel], ":", color="#c0392b", lw=1.2,
                  label="aliased Lorentzian part")
        ax.loglog(fr[sel], psd["noise_floor_clean"].to_numpy()[sel], "--", color="#7d3c98", lw=1.2,
                  label=f"noise floor 2σ²Δt (σ = {rec['sigma_noise_nm']:.2f} nm)")
    fc = rec["fc_clean_hz"]
    for a in (ax, axr):
        a.axvspan(fr[sel].min(), rec["setting_low_freq_cutoff_hz"], color="0.88", zorder=0)
        a.axvspan(rec["setting_notch_low_hz"], rec["setting_notch_high_hz"], color="0.88", zorder=0)
        a.axvline(fc, color="#2471a3", ls="--", lw=1.2)
    ax.plot([], [], "s", color="0.88", label="excluded from fit (below cutoff, notch)")
    ax.plot([], [], "--", color="#2471a3", label=f"fc = {fc:.2f} Hz")
    ax.set_ylabel("PSD (nm$^2$/Hz)")
    flag = rec.get("cal_flag") or ""
    ax.set_title(f"{rec['session']} {rec['bead']} track 1  ({rec['file']})" + ("  FLAGGED" if flag else ""),
                 fontsize=10, color="#b03a2e" if flag else "black")
    text = (f"fc = {fc:.2f} Hz\nk = {rec['k_pn_nm_clean']:.6f} pN/nm\nk/mW = {rec['k_per_mw_clean']:.4e} pN/nm/mW\n"
            f"power = {rec['power_mw']:g} mW\nequipartition/PSD = {rec['equipartition_over_psd']:.3f}\n"
            f"rms_log10 = {rec['rms_log10_clean']:.3f}\nsentinel frames = {rec['n_sentinel_frames']}")
    if noise:
        text += f"\nσ = {rec['sigma_noise_nm']:.3f} ± {rec['sigma_noise_se_nm']:.3f} nm"
    ax.text(0.02, 0.03, text, transform=ax.transAxes, fontsize=8, va="bottom", ha="left", family="monospace",
            bbox={"boxstyle": "round", "fc": "white", "ec": "0.6", "alpha": 0.9})
    ax.legend(fontsize=7, loc="upper right")
    res = np.log10(psd["psd_clean"].to_numpy() / psd["fit_clean"].to_numpy())
    axr.semilogx(fr[sel & ~win], res[sel & ~win], ".", ms=2, color="0.7")
    axr.semilogx(fr[sel & win], res[sel & win], ".", ms=2.5, color="0.25")
    axr.axhline(0, color="#c0392b", lw=1)
    axr.set_ylabel("log10(data/fit)")
    axr.set_xlabel("Frequency (Hz)")
    lim = max(0.5, float(np.nanmax(np.abs(res[sel & win]))) * 1.1) if (sel & win).any() else 1.0
    axr.set_ylim(-lim, lim)
    fig.text(0.01, 0.005, "Flags: " + (flag or "none"), fontsize=8, color="#b03a2e" if flag else "0.3", ha="left", va="bottom")
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path


def per_sample_power(voltage_path: str | Path) -> pd.DataFrame:
    """Per-sample trap power (mW) and voltage from a run ``_Voltage.dat`` (comma-separated power, voltage pairs)."""
    text = Path(voltage_path).read_text(errors="replace").replace("\r", "").replace("\n", ",")
    vals = np.array([float(v) for v in text.split(",") if v.strip()], dtype=float)
    if vals.size == 0:
        raise CalibrationError(f"{voltage_path}: empty voltage file.")
    if vals.size == 1:
        return pd.DataFrame({"power_mw": vals, "voltage_v": [np.nan]})
    if vals.size % 2:
        raise CalibrationError(f"{voltage_path}: expected power, voltage pairs but found an odd number of values.")
    return pd.DataFrame({"power_mw": vals[0::2], "voltage_v": vals[1::2]})


def apply_k_per_mw(k_per_mw: float, voltage_path: str | Path) -> pd.DataFrame:
    """Per-sample stiffness ``k_eff = k_per_mw * power_mw`` (pN/nm) from a run's own per-sample power."""
    df = per_sample_power(voltage_path)
    df["k_eff_pn_per_nm"] = float(k_per_mw) * df["power_mw"]
    return df


def record_to_json(rec: dict[str, Any]) -> str:
    return json.dumps(rec, indent=2, sort_keys=True, default=lambda o: o.item() if hasattr(o, "item") else str(o))
