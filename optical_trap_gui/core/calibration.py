"""Session-aware track-1 calibration of one bead from that bead's own calibration file.

The method is the one in the 9NT ``cal_session.py`` script, moved into the package without its hard-coded ``sys.path``:
track-1 position ``x = (col1 + col3) / 2`` in nm, lost-edge sentinel frames (an edge column within 0.01 of -30.27)
linearly interpolated, the toolbox ``compute_averaged_psd`` and ``fit_aliased_psd`` with their defaults, ``k = 2 pi gamma
fc``, k per mW from the calibration file's ``_Voltage.dat`` (toolbox ``load_voltage_file``), and an equipartition check
``kBT / var(detrended x)``. Positions are already in nm, so no detector sensitivity is applied.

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


def _fit(signal: np.ndarray, s: CalibrationSettings) -> dict[str, Any]:
    fr, ps, _ = compute_averaged_psd(signal, blocks=s.blocks)
    p, fit, k = fit_aliased_psd(fr, ps, low_freq_cutoff=s.low_freq_cutoff_hz, notch_low=s.notch_low_hz, notch_high=s.notch_high_hz)
    m = window_mask(fr, s)
    rms = float(np.sqrt(np.mean(np.log10(ps[m] / fit[m]) ** 2)))
    return {"gamma": float(p[0]), "fc": float(p[1]), "k": float(k), "rms": rms, "fr": fr, "ps": ps, "fit": fit}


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
    if not (s.equipartition_min <= r <= s.equipartition_max):
        out.append(f"equipartition/PSD ratio {r:.3f} outside {s.equipartition_min:g}-{s.equipartition_max:g}")
    if record["n_sentinel_frames"] > s.max_sentinel_frames:
        out.append(f"{record['n_sentinel_frames']} sentinel frame(s) interpolated (> {s.max_sentinel_frames} allowed)")
    if record["gamma_at_lower_bound"]:
        out.append(f"gamma at its lower bound ({s.gamma_lower_bound:g})")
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
    flags = evaluate_flags(rec, s)
    rec["cal_flag"] = "; ".join(flags)
    rec["figure_caption"] = caption_for(rec)
    psd = pd.DataFrame({"freq_hz": clean["fr"], "psd_clean": clean["ps"], "fit_clean": clean["fit"],
                        "psd_raw": raw["ps"], "fit_raw": raw["fit"], "in_fit_window": window_mask(clean["fr"], s)})
    return CalibrationResult(rec, psd, flags)


def caption_for(rec: dict[str, Any]) -> str:
    flag = rec.get("cal_flag") or "none"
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
    ax.loglog(fr[sel], psd["fit_clean"].to_numpy()[sel], "-", color="#c0392b", lw=1.6, label="aliased Lorentzian fit")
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
