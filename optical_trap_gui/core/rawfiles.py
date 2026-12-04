"""Read-only helpers for the raw files of one optical-trap run: ``_params.dat``, ``.dat`` summaries and run-type detection.

Nothing here writes to the raw folder. The detection rules are stated in ``docs/gui/README.md`` and are deliberately
conservative: when the evidence is missing or contradictory the result is ``uncertain`` and a person must label the run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


RUN_TYPES = ("calibration", "tether_formation", "oscillator", "puppet")  # the optical_trap_toolbox names, modes 0-3
PUPPET_SUBTYPES = ("dynamic", "constant")
RUN_TYPE_HELP = {
    "calibration": "params mode 0: power-spectrum calibration file (a single 0, or the name is cal<N>mw)",
    "tether_formation": "params mode 1: stepped voltages (the _target and _NT runs)",
    "oscillator": "params mode 2: oscillator (low and high force holds)",
    "puppet": "params mode 3: programmed schedule; subtype dynamic (short hold, rupture force) or constant (long hold, lifetime)",
}
# Names written by PR #47, still accepted on input and when reading stored inventories.
RUN_TYPE_ALIASES = {"step_voltage": ("tether_formation", None), "dynamic": ("puppet", "dynamic"),
                    "constant": ("puppet", "constant")}


def normalize_run_type(run_type: str | None, subtype: str | None = None) -> tuple[str | None, str | None]:
    """Map a type (or an alias) and optional subtype to the toolbox name plus subtype. Raises ValueError if unknown."""
    if run_type is None:
        return None, subtype
    if run_type in RUN_TYPE_ALIASES:
        run_type, alias_sub = RUN_TYPE_ALIASES[run_type]
        if subtype and alias_sub and subtype != alias_sub:
            raise ValueError(f"Subtype {subtype!r} contradicts the alias, which means {alias_sub!r}.")
        subtype = subtype or alias_sub
    if run_type not in RUN_TYPES:
        raise ValueError(f"Unknown run type {run_type!r}. Use one of {RUN_TYPES} (aliases: {tuple(RUN_TYPE_ALIASES)}).")
    if run_type == "puppet":
        if subtype is not None and subtype not in PUPPET_SUBTYPES:
            raise ValueError(f"Unknown puppet subtype {subtype!r}. Use one of {PUPPET_SUBTYPES}.")
    elif subtype is not None:
        raise ValueError(f"Only puppet runs have a subtype; got {subtype!r} for {run_type!r}.")
    return run_type, subtype

_BEAD_RE = re.compile(r"^bead_?(\d+)$", re.IGNORECASE)
_BEAD_PREFIX_RE = re.compile(r"^bead_?(\d+)_", re.IGNORECASE)
_TETHER_RE = re.compile(r"^(tether\d+)", re.IGNORECASE)
_CAL_NAME_RE = re.compile(r"(^|_)cal\d*mw", re.IGNORECASE)
_CONSTANT_NAME_RE = re.compile(r"cont(?:a|s)?nt|constant", re.IGNORECASE)
_RATE_NAME_RE = re.compile(r"ppt_\d+(?:_|$)", re.IGNORECASE)
# A schedule row is [target voltage, hold seconds, rate parameter, step number]; row 3 is the measurement step.
SHORT_HOLD_S = 0.5
LONG_HOLD_S = 1.0


def bead_from_folder(name: str) -> str | None:
    m = _BEAD_RE.match(name)
    return f"Bead_{int(m.group(1))}" if m else None


def bead_from_filename(name: str) -> str | None:
    m = _BEAD_PREFIX_RE.match(name)
    return f"Bead_{int(m.group(1))}" if m else None


def tether_from_stem(stem: str) -> str | None:
    m = _TETHER_RE.match(stem)
    return m.group(1).lower() if m else None


def looks_like_calibration_name(stem: str) -> bool:
    return bool(_CAL_NAME_RE.search(stem))


@dataclass
class Params:
    path: str
    readable: bool = True
    error: str = ""
    mode_codes: list[float] = field(default_factory=list)
    rows: list[list[float]] = field(default_factory=list)

    @property
    def mode_code(self) -> int | None:
        """The mode when all codes on the first line agree (0 calibration, 1 tether formation, 2 oscillator, 3 puppet), else None."""
        if not self.mode_codes or len(set(self.mode_codes)) != 1:
            return None
        v = self.mode_codes[0]
        return int(v) if float(v).is_integer() else None

    def as_dict(self) -> dict[str, Any]:
        return {"mode_codes": self.mode_codes, "mode_code": self.mode_code, "schedule": self.rows,
                "readable": self.readable, "error": self.error}


def read_params(path: str | Path) -> Params:
    """Parse ``*_params.dat``: a first line of mode codes, then one schedule row per line. Tabs, commas and spaces split."""
    p = Params(path=str(path))
    try:
        text = Path(path).read_text(errors="replace")
    except OSError as exc:
        p.readable, p.error = False, f"could not read: {exc}"
        return p
    lines = [ln.strip() for ln in text.replace("\r", "\n").split("\n") if ln.strip()]
    if not lines:
        p.readable, p.error = False, "empty file"
        return p
    try:
        rows = [[float(x) for x in re.split(r"[\t, ]+", ln)] for ln in lines]
    except ValueError:
        p.readable, p.error = False, "non-numeric content"
        return p
    p.mode_codes, p.rows = rows[0], rows[1:]
    return p


def dat_summary(path: str | Path) -> dict[str, Any]:
    """Summary of a ``.dat`` trace: rows, columns, first and last time and the implied sample rate. Scans the full file to count rows and reads the first and tail rows."""
    path = Path(path)
    n, last = 0, b"\n"
    with open(path, "rb") as fh:
        first = fh.readline()
        fh.seek(0)
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            n += chunk.count(b"\n")
            last = chunk[-1:]
        if last != b"\n":
            n += 1
        size = path.stat().st_size
        fh.seek(max(0, size - 4096))
        tail = [ln for ln in fh.read().replace(b"\r", b"\n").split(b"\n") if ln.strip()]
    if not first.strip():
        return {"n_rows": 0, "n_columns": 0, "t_start": None, "t_end": None, "sample_rate_hz": None}

    def _cols(line: bytes) -> list[float]:
        return [float(x) for x in re.split(rb"[\t, ]+", line.strip())]

    try:
        a, b = _cols(first), _cols(tail[-1])
    except (ValueError, IndexError):
        return {"n_rows": n, "n_columns": None, "t_start": None, "t_end": None, "sample_rate_hz": None}
    rate = (n - 1) / (b[0] - a[0]) if n > 1 and b[0] > a[0] else None
    return {"n_rows": n, "n_columns": len(a), "t_start": a[0], "t_end": b[0], "sample_rate_hz": rate}


def voltage_summary(path: str | Path) -> dict[str, Any]:
    """The per-sample power file is one long comma-separated line. Only its size and field count are read."""
    path = Path(path)
    n = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            n += chunk.count(b",") + chunk.count(b"\n")
    return {"size_bytes": path.stat().st_size, "n_fields": n + 1 if n else 0}


def _envelope_index(y: np.ndarray, max_points: int) -> np.ndarray:
    """Indices that keep the minimum and maximum of each bucket, so a decimated trace keeps its spikes and drops."""
    n = len(y)
    if n <= max_points:
        return np.arange(n)
    b = int(np.ceil(n / max(1, max_points // 2)))
    idx = []
    for start in range(0, n, b):
        seg = y[start:start + b]
        if np.all(np.isnan(seg)):
            idx.append(start)
            continue
        i0, i1 = int(np.nanargmin(seg)), int(np.nanargmax(seg))
        idx.extend(sorted({start + i0, start + i1}))
    return np.asarray(idx, dtype=int)


def _first_row_columns(path: Path) -> int:
    """Number of columns in the first non-empty line, split the way :func:`raw_trace` reads the file."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.strip():
                return len([x for x in re.split(r"[\t ,]+", line.strip()) if x])
    return 0


def raw_trace(dat_path: str | Path, voltage_path: str | Path | None = None, *, max_points: int = 4000) -> dict[str, Any]:
    """A raw ``.dat`` file as plottable series: time, track-1 position (mean of columns 1 and 3, nm), and, when the
    run's ``_Voltage.dat`` is given, its per-sample trap power (mW). Long traces are decimated to about ``max_points``
    points by keeping each bucket's minimum and maximum track-1 position. Nothing is written."""
    dat_path = Path(dat_path)
    n_cols = _first_row_columns(dat_path)
    if n_cols < 4:
        raise ValueError(f"{dat_path.name}: expected at least 4 columns (time and edge-tracker positions), found {n_cols}.")
    d = pd.read_csv(dat_path, sep=r"[\t ,]+", header=None, engine="python", dtype=float,
                    usecols=[0, 1, 3]).to_numpy(float)
    if d.ndim != 2 or d.shape[1] < 3 or len(d) == 0:
        raise ValueError(f"{dat_path.name}: expected a time column and edge-tracker columns.")
    t = d[:, 0]
    x = (d[:, 1] + d[:, 2]) / 2
    idx = _envelope_index(x, max_points)
    out: dict[str, Any] = {"file": dat_path.name, "n_samples": int(len(t)), "n_points": int(len(idx)),
                           "decimated": bool(len(idx) < len(t)), "time_s": t[idx].tolist(), "track1_nm": x[idx].tolist(),
                           "power_mw": None, "power_note": None}
    if voltage_path is not None and Path(voltage_path).is_file():
        from .calibration import per_sample_power
        pw = per_sample_power(voltage_path)["power_mw"].to_numpy(float)
        if len(pw) == len(t):
            out["power_mw"] = pw[idx].tolist()
        elif len(pw) == 1:
            out["power_mw"] = [float(pw[0])] * len(idx)
            out["power_note"] = "constant power (one value in the voltage file)"
        else:
            out["power_note"] = f"voltage file has {len(pw)} samples for {len(t)} frames; power not shown"
    return out


@dataclass
class Detection:
    suggested_type: str | None
    uncertain: bool
    reasons: list[str]
    commanded_rate: float | None
    hold: dict[str, float] | None
    suggested_subtype: str | None = None


def detect_run_type(stem: str, params: Params | None) -> Detection:
    """Suggest a run type from the params file, cross-checked with the file name. ``uncertain`` means label it by hand."""
    reasons: list[str] = []
    name_cal = looks_like_calibration_name(stem)
    name_constant = bool(_CONSTANT_NAME_RE.search(stem))
    name_rate = bool(_RATE_NAME_RE.search(stem))
    if params is None:
        reasons.append("no _params.dat file next to this run")
        if name_cal:
            return Detection("calibration", True, reasons + ["the name looks like a calibration but there is no params to confirm it"], None, None)
        return Detection(None, True, reasons, None, None)
    if not params.readable:
        reasons.append(f"params file unreadable ({params.error})")
        return Detection(None, True, reasons, None, None)
    code = params.mode_code
    if code is None:
        reasons.append(f"mode codes on the first params line disagree or are not whole numbers: {params.mode_codes}")
        return Detection(None, True, reasons, None, None)
    if code == 0 or (len(params.mode_codes) == 1 and not params.rows and params.mode_codes[0] == 0):
        if not name_cal:
            reasons.append("params look like a calibration (single 0) but the file name does not")
            return Detection("calibration", True, reasons, None, None)
        return Detection("calibration", False, [], None, None)
    if name_cal:
        reasons.append("the name looks like a calibration but the params are not a calibration")
        return Detection(None, True, reasons, None, None)
    if code == 1:
        return Detection("tether_formation", False, [], None, None)
    if code == 2:
        return Detection("oscillator", False, [], None, None)
    if code == 3:
        if len(params.rows) < 3 or any(len(r) < 3 for r in params.rows[:3]):
            reasons.append("mode 3 params have fewer than 3 schedule rows")
            return Detection(None, True, reasons, None, None)
        v, hold_s, rate = params.rows[2][0], params.rows[2][1], params.rows[2][2]
        hold = {"target_v": v, "hold_s": hold_s, "rate_param": rate}
        if hold_s <= SHORT_HOLD_S:
            if name_constant:
                reasons.append("params look like a dynamic run but the file name says constant")
                return Detection("puppet", True, reasons, rate, hold, "dynamic")
            return Detection("puppet", False, [], rate, hold, "dynamic")
        if hold_s >= LONG_HOLD_S:
            if name_rate and not name_constant:
                reasons.append("params look like a constant-force run but the file name looks like a ramp-rate run")
                return Detection("puppet", True, reasons, None, hold, "constant")
            return Detection("puppet", False, [], None, hold, "constant")
        reasons.append(f"measurement-step hold of {hold_s} s is between the dynamic and constant ranges")
        return Detection("puppet", True, reasons, rate, hold, None)
    reasons.append(f"unrecognised params mode {code}")
    return Detection(None, True, reasons, None, None)
