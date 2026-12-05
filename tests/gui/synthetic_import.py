"""Synthetic raw and legacy-output folders for the importer tests. No experimental data is used."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

SCHEDULE_DYNAMIC = "3\t3\t3\t3\n9.17\t5\t8000\t1\n7.2\t0.1\t8000\t2\n6.0\t0.1\t{rate}\t3\n7.2\t0.1\t1000\t4\n9.17\t1\t8000\t5\n"
SCHEDULE_CONSTANT = "3\t3\t3\t3\n9.17\t5\t8000\t1\n7.2\t0.1\t8000\t2\n6.78\t5.0\t8000\t3\n7.2\t0.1\t4000\t4\n9.17\t1\t8000\t5\n"
STEPS = "1\t1\t1\t1\n9.5\t8.4\t6.0\t5.0\n"
CAL = "0.000\n"


def write_run(folder: Path, stem: str, params: str | None, *, voltage: bool = True, n: int = 30, seed: int = 0) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    t = np.arange(n) / 1400.0
    rows = [f"{t[i]:.5f}\t" + "\t".join(f"{v:.5f}" for v in rng.normal(size=6)) for i in range(n)]
    (folder / f"{stem}.dat").write_text("\r\n".join(rows) + "\r\n")
    if voltage:
        (folder / f"{stem}_Voltage.dat").write_text(",".join(f"{v:.3f}" for v in rng.uniform(5, 10, size=2 * n)))
    if params is not None:
        (folder / f"{stem}_params.dat").write_text(params.replace("\n", "\r\n"))


KBT = 4.114
DT = 0.00071


def ou_trace(n: int, fc: float, k: float, seed: int, *, sub_us: float = 5.0, exposure_ms: float = 0.65) -> np.ndarray:
    """Positions (nm) of a bead in a trap (Ornstein-Uhlenbeck, corner frequency fc, stiffness k), as an edge tracker
    records them: frames 0.71 / 0.72 ms apart, each the average over a 0.65 ms exposure. This is the process the
    toolbox's aliased-Lorentzian model (filtpsdaliased) describes, so a correct fit recovers fc and k."""
    from scipy.signal import lfilter

    rng = np.random.default_rng(seed)
    h = sub_us * 1e-6
    steps = np.where(np.arange(n) % 2 == 0, 144, 142)  # 0.72 ms and 0.71 ms in 5 us steps
    starts = np.concatenate([[0], np.cumsum(steps)[:-1]])
    total = int(starts[-1] + steps[-1])
    a = np.exp(-2 * np.pi * fc * h)
    sd = np.sqrt(KBT / k)
    noise = rng.normal(0, sd * np.sqrt(1 - a * a), size=total)
    x, _ = lfilter([1.0], [1.0, -a], noise, zi=[a * rng.normal(0, sd)])
    m = int(round(exposure_ms * 1e-3 / h))
    c = np.concatenate([[0.0], np.cumsum(x)])
    return (c[starts + m] - c[starts]) / m


def write_cal(folder: Path, stem: str = "cal100mw", *, fc: float = 35.0, k: float = 0.006, n: int = 16384,
              power: float = 101.3, sentinels: int = 0, params: str | None = CAL, seed: int = 0,
              white_noise_nm: float = 0.0, drift_nm: float = 0.0) -> Path:
    """A synthetic 7-column calibration file plus its _Voltage.dat (constant power) and _params.dat."""
    folder.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed + 1000)
    x = ou_trace(n, fc, k, seed) + (rng.normal(0, white_noise_nm, size=n) if white_noise_nm else 0.0)
    t = np.arange(n) * DT
    if drift_nm:  # slow wander below the fit window: inflates the variance (equipartition) but not the fitted PSD
        x = x + drift_nm * np.sin(2 * np.pi * 1.5 * t)
    c1, c3 = 4000 + x + 0.5, 6000 + x - 0.5  # track 1 = (col1 + col3) / 2 - 5000
    cols = np.column_stack([t, c1, 8000 + 0 * t, c3, 9000 + 0 * t, np.full(n, 7.0), np.zeros(n)])
    if sentinels:
        idx = rng.choice(np.arange(10, n - 10), size=sentinels, replace=False)
        cols[idx, 2] = -30.27
        cols[idx, 1] = -30.27  # the lost edge also corrupts track 1, as in the real Bead 2 file
    path = folder / f"{stem}.dat"
    np.savetxt(path, cols, fmt="%.5f", delimiter="\t", newline="\r\n")
    (folder / f"{stem}_Voltage.dat").write_text(",".join(f"{power:.6f},5.000000" for _ in range(n)))
    if params is not None:
        (folder / f"{stem}_params.dat").write_text(params.replace("\n", "\r\n"))
    return path


def make_raw(root: Path) -> Path:
    b1, b2 = root / "Bead_1", root / "Bead_2"
    # Seeds chosen so these short traces fit inside the default thresholds. The 4 nm white noise is about what the
    # real tracker shows (issue #64); without it the default noise-floor fit flags sigma as poorly constrained.
    write_cal(b1, n=8192, seed=5, white_noise_nm=4.0)
    write_cal(b2, n=8192, seed=10, white_noise_nm=4.0)
    write_run(b2, "tether1_ppt_100", SCHEDULE_DYNAMIC.format(rate=100), seed=3)
    write_run(b2, "tether1_ppt_1000", SCHEDULE_DYNAMIC.format(rate=1000), seed=4)
    write_run(b2, "tether1_target", STEPS, seed=5)
    write_run(b2, "tether2_ppt_constant", SCHEDULE_CONSTANT, seed=6)
    write_run(b2, "tether1_mystery", None, voltage=False, seed=7)
    (root / "Bead_2_Notes.txt").write_text("synthetic notes")
    return root


def make_legacy(root: Path, session_value: str = "2026-11-19") -> Path:
    """Old-style outputs for Bead_2 ppt_100 and ppt_1000, plus one row set from another session that must be ignored."""
    (root / "fe_data").mkdir(parents=True)
    (root / "results").mkdir()
    (root / "calibration").mkdir()
    for stem, rate in (("tether1_ppt_100", 100.0), ("tether1_ppt_1000", 1000.0)):
        fe = pd.DataFrame({"session": session_value, "bead": "Bead_2", "tether": "tether1", "run": stem,
                           "time_s": np.arange(5) / 1400.0, "force_pN": np.linspace(1, 9, 5), "cal_flag": "B2_cal_refit"})
        fe.to_csv(root / "fe_data" / f"Bead_2_{stem}_fe.csv.gz", index=False)
        meta = {"session": session_value, "bead": "Bead_2", "tether": "tether1", "run": stem, "params_mode_code": 3,
                "schedule": [[9.17, 5.0, 8000.0, 1.0]], "cal_flag": "B2_cal_refit", "k_per_mw_track1": 6.0e-5,
                "params": {"det_drop_pn": 1.5}}
        (root / "fe_data" / f"Bead_2_{stem}_meta.json").write_text(json.dumps(meta))
    cycles = []
    for sess, stem in ((session_value, "tether1_ppt_100"), (session_value, "tether1_ppt_100"),
                       (session_value, "tether1_ppt_1000"), ("2099-01-01", "tether1_ppt_100")):
        cycles.append({"session": sess, "bead": "Bead_2", "tether": "tether1", "run": stem, "cycle": len(cycles),
                       "experiment_type": "dynamic", "commanded_rate_param": 100.0, "cal_flag": "B2_cal_refit",
                       "event": True, "rupture_force_pn": 8.0 + len(cycles)})
    pd.DataFrame(cycles).to_csv(root / "results" / "_all_cycles_raw.csv", index=False)
    pd.DataFrame({"bead": ["Bead_1", "Bead_2"], "file": ["Bead_1/cal100mw.dat", "Bead_2/cal100mw.dat"],
                  "k_per_mw_clean": [5.0e-5, 6.0e-5], "power_mw": [101.3, 101.3]}
                 ).to_csv(root / "calibration" / "calibration_track1_per_bead.csv", index=False)
    return root
