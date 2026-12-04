"""Synthetic raw traces with known events for the processing tests. No experimental data is used.

Each file is the 7-column two-trap format (time, bead-1 outer/inner and bead-2 outer/inner edges, state, actuation)
with a ``_Voltage.dat`` of (power mW, voltage V) pairs and a ``_params.dat``. Forces are built in pN and turned into
trap-1 positions with the stiffness the test calibration gives (``K_PER_MW * POWER_MW``), so the processed force
equals the constructed one up to the added noise.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

DT = 0.00071
POWER_MW = 1000.0
K_PER_MW = 1e-4  # pN/nm/mW, so k = 0.1 pN/nm
K = K_PER_MW * POWER_MW
R1, R2 = 500.0, 400.0  # bead radii (nm) encoded in the edge columns
TRAP1_ZERO = 5000.0
COMPLIANCE = 5.0  # nm/pN on either branch
OPEN_EXTRA = 80.0  # nm longer on the open branch at the same force
X0 = 3000.0  # bead-corrected extension at 2 pN on the zipped branch

SCHEDULE_DYNAMIC = "3\t3\t3\t3\n9.17\t5\t8000\t1\n7.2\t0.1\t8000\t2\n6.0\t0.1\t{rate}\t3\n7.2\t0.1\t1000\t4\n9.17\t1\t8000\t5\n"
SCHEDULE_CONSTANT = "3\t3\t3\t3\n9.17\t5\t8000\t1\n7.2\t0.1\t8000\t2\n6.78\t2.0\t8000\t3\n7.2\t0.1\t4000\t4\n9.17\t1\t8000\t5\n"
PARAMS_TETHER = "1\t1\t1\t1\n9.8\t8.4\t6.5\t5.0\n"
PARAMS_OSC = "2\t2\t2\t2\n5.6\t0.1\t8.8\t1.0\n"


@dataclass
class Truth:
    """What was built into a synthetic run: per cycle, the event sample (or None), force at the event and loading rate."""

    n_frames: int
    events: list[dict] = field(default_factory=list)


def _write(folder: Path, stem: str, F: np.ndarray, X: np.ndarray, V: np.ndarray, params: str, *, seed: int,
           state: np.ndarray | None = None, f_noise: float = 0.15, x_noise: float = 2.0, dt: float = DT) -> None:
    """Write the .dat / _Voltage.dat / _params.dat for force F (pN), corrected extension X (nm) and voltage V."""
    rng = np.random.default_rng(seed)
    n = len(F)
    t = np.arange(n) * dt
    trap1 = TRAP1_ZERO + (F + rng.normal(0, f_noise, n)) / K
    trap2 = trap1 + X + rng.normal(0, x_noise, n) + R1 + R2
    state = np.full(n, 7.0) if state is None else state
    cols = np.column_stack([t, trap1 - R1, trap2 + R2, trap1 + R1, trap2 - R2, state, np.zeros(n)])
    folder.mkdir(parents=True, exist_ok=True)
    np.savetxt(folder / f"{stem}.dat", cols, fmt="%.5f", delimiter="\t", newline="\r\n")
    (folder / f"{stem}_Voltage.dat").write_text(",".join(f"{POWER_MW:.6f},{v:.6f}" for v in V))
    (folder / f"{stem}_params.dat").write_text(params.replace("\n", "\r\n"))


def puppet_dynamic(folder: Path, stem: str = "tether1_ppt_1000", *, rate: int = 1000, lr_pn_s: float = 12.0,
                   rupture_at_s: list[float | None] = (0.55, 0.60, 0.65, None), drop_pn: float = 4.0, seed: int = 1) -> Truth:
    """A puppet run with one pull per entry of ``rupture_at_s`` (seconds into the 7.2 -> 6.0 V ramp; None = no event).

    Force is 2 pN on the 7.2 V plateau and rises at ``lr_pn_s`` along the ramp; at the event it drops by ``drop_pn``
    and the extension jumps by ``OPEN_EXTRA - COMPLIANCE * drop_pn`` (60 nm by default), then keeps rising on the open
    branch. The commanded rate written in the params (``rate``) is unrelated to the force loading rate.
    """
    F, X, V, events = [], [], [], []
    n_top, n_down, n_plat, n_ramp, n_hold, n_up = 1500, 200, 300, 1400, 400, 300

    def add(f, x, v):
        F.extend(f); X.extend(x); V.extend(v)

    for c, rup in enumerate(rupture_at_s):
        add(np.zeros(n_top), np.full(n_top, X0 - 500), np.full(n_top, 9.17))
        add(np.linspace(0, 2, n_down), np.linspace(X0 - 500, X0, n_down), np.linspace(9.17, 7.2, n_down))
        add(np.full(n_plat, 2.0), np.full(n_plat, X0), np.full(n_plat, 7.2))
        start = len(F)
        tr = np.arange(n_ramp) * DT
        f = 2.0 + lr_pn_s * tr
        opened = np.zeros(n_ramp, bool)
        if rup is not None:
            k_ev = int(round(rup / DT))
            opened[k_ev:] = True
            f = f - drop_pn * opened
            events.append({"cycle": c, "sample": start + k_ev, "time_s": (start + k_ev) * DT,
                           "force_pn": 2.0 + lr_pn_s * k_ev * DT, "loading_rate_pn_s": lr_pn_s})
        else:
            events.append({"cycle": c, "sample": None})
        x = X0 + COMPLIANCE * (f - 2.0) + OPEN_EXTRA * opened
        add(f, x, np.linspace(7.2, 6.0, n_ramp))
        add(np.full(n_hold, f[-1]), np.full(n_hold, x[-1]), np.full(n_hold, 6.0))
        add(np.linspace(f[-1], 0, n_up), np.linspace(x[-1], X0 - 500, n_up), np.linspace(6.0, 9.17, n_up))
    add(np.zeros(n_top), np.full(n_top, X0 - 500), np.full(n_top, 9.17))  # trailing top hold
    _write(folder, stem, np.array(F), np.array(X), np.array(V), SCHEDULE_DYNAMIC.format(rate=rate), seed=seed)
    return Truth(len(F), events)


def puppet_constant(folder: Path, stem: str = "tether1_ppt_constant_8pN", *, hold_force_pn: float = 8.0,
                    rupture_after_s: list[float | str | None] = (0.8, None), drop_pn: float = 3.0, seed: int = 2,
                    dt: float = DT) -> Truth:
    """A constant-force puppet run: approach to 6.78 V, hold at ``hold_force_pn``, optional event during the hold.

    Each entry of ``rupture_after_s`` is one cycle: seconds into the hold for an event during the hold, ``None`` for a
    hold that survives, ``"ramp"`` for an event on the approach ramp (three quarters of the way along, so before hold
    start), or ``"open"`` for a tether that is already open for the whole cycle (open branch, force ``hold - drop``).
    Segment durations are fixed in seconds, so ``dt`` changes only the sample rate.
    """
    F, X, V, events = [], [], [], []
    sc = DT / dt
    n_top, n_down, n_plat, n_ramp, n_hold, n_up = (int(round(n * sc)) for n in (1500, 200, 300, 200, 2000, 300))

    def add(f, x, v):
        F.extend(f); X.extend(x); V.extend(v)

    for c, rup in enumerate(rupture_after_s):
        xo = OPEN_EXTRA if rup == "open" else 0.0  # an already-open tether is on the open branch from the start
        add(np.zeros(n_top), np.full(n_top, X0 - 500 + xo), np.full(n_top, 9.17))
        add(np.linspace(0, 2, n_down), np.linspace(X0 - 500 + xo, X0 + xo, n_down), np.linspace(9.17, 7.2, n_down))
        add(np.full(n_plat, 2.0), np.full(n_plat, X0 + xo), np.full(n_plat, 7.2))
        ramp_start = len(F)
        f = np.linspace(2.0, hold_force_pn, n_ramp)
        ramp_open = np.zeros(n_ramp, bool)
        if rup == "ramp":
            k_ev = int(0.75 * n_ramp)
            ramp_open[k_ev:] = True
            events.append({"cycle": c, "sample": ramp_start + k_ev, "time_s": (ramp_start + k_ev) * dt,
                           "force_pn": float(f[k_ev]), "before_hold": True})
        elif rup == "open":
            ramp_open[:] = True
            events.append({"cycle": c, "sample": None, "already_open": True})
        f = f - drop_pn * ramp_open
        add(f, X0 + COMPLIANCE * (f - 2.0) + OPEN_EXTRA * ramp_open, np.linspace(7.2, 6.78, n_ramp))
        start = len(F)
        fh = np.full(n_hold, hold_force_pn)
        opened = np.full(n_hold, bool(ramp_open[-1]))
        if isinstance(rup, float):
            k_ev = int(round(rup / dt))
            opened[k_ev:] = True
            events.append({"cycle": c, "sample": start + k_ev, "time_s": (start + k_ev) * dt, "force_pn": hold_force_pn,
                           "hold_start_s": start * dt, "lifetime_s": k_ev * dt})
        elif rup is None:
            events.append({"cycle": c, "sample": None, "hold_start_s": start * dt, "hold_duration_s": (n_hold - 1) * dt})
        fh = fh - drop_pn * opened
        xh = X0 + COMPLIANCE * (fh - 2.0) + OPEN_EXTRA * opened
        add(fh, xh, np.full(n_hold, 6.78))
        add(np.linspace(fh[-1], 0, n_up), np.linspace(xh[-1], X0 - 500 + xo, n_up), np.linspace(6.78, 9.17, n_up))
    add(np.zeros(n_top), np.full(n_top, X0 - 500), np.full(n_top, 9.17))
    _write(folder, stem, np.array(F), np.array(X), np.array(V), SCHEDULE_CONSTANT, seed=seed, dt=dt)
    return Truth(len(F), events)


def tether_formation(folder: Path, stem: str = "tether1_target", *, n_pulls: int = 3, seed: int = 3) -> Truth:
    """A mode-1 tether-formation run: state-27 reference holds, state-29 pulls (force ramps up), state-23 breaks."""
    F, X, V, S = [], [], [], []
    for _ in range(n_pulls):
        F += [0.0] * 300; X += [X0 - 500] * 300; V += [9.8] * 300; S += [27] * 300
        f = list(np.linspace(0, 10, 400)); F += f; X += list(X0 - 500 + 50 * np.asarray(f)); V += list(np.linspace(9.8, 6.5, 400)); S += [29] * 400
        F += [0.0] * 200; X += [X0 - 500] * 200; V += [9.8] * 200; S += [23] * 200
    F += [0.0] * 300; X += [X0 - 500] * 300; V += [9.8] * 300; S += [26] * 300
    _write(folder, stem, np.array(F), np.array(X), np.array(V), PARAMS_TETHER, seed=seed, state=np.array(S, float))
    return Truth(len(F))


def oscillator(folder: Path, stem: str = "tether1_osc1", *, n_cycles: int = 3, seed: int = 4) -> Truth:
    """A mode-2 oscillator run: [4, 3, 4, 3] states with pull-out / short hold / pull-in / long hold voltages."""
    F, X, V, S = [], [], [], []
    for _ in range(n_cycles):
        out = np.linspace(8.8, 5.6, 300); f_out = np.linspace(0.5, 9.0, 300)
        F += list(f_out); V += list(out); S += [4] * 300
        F += [9.0] * 100; V += [5.6] * 100; S += [3] * 100
        F += list(f_out[::-1]); V += list(out[::-1]); S += [4] * 300
        F += [0.5] * 300; V += [8.8] * 300; S += [3] * 300
    X = list(X0 + COMPLIANCE * np.asarray(F))
    _write(folder, stem, np.array(F), np.array(X), np.array(V), PARAMS_OSC, seed=seed, state=np.array(S, float))
    return Truth(len(F))


def calibration_record(session: str, bead: str, *, k_per_mw: float = K_PER_MW, cal_flag: str = "", file: str | None = None) -> dict:
    """A calibration record as ``Session.active_calibration`` returns it (only the fields processing reads)."""
    return {"session": session, "bead": bead, "file": file or f"{bead}/cal100mw.dat", "k_per_mw_clean": k_per_mw,
            "fc_clean_hz": 35.0, "cal_flag": cal_flag, "cal_version": "v001"}
