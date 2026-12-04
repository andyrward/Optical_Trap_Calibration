"""Analysis library: dynamic force spectroscopy (DFS), the lifetime transform and constant-force lifetimes, run on an
explicit selection that the user has made.

Every analysis takes a :class:`Selection`. It names the sessions and the processing version of each, the replicates
and runs, dynamic and/or constant rows, the rate groups (one per commanded rate, or custom groups and splits), whether
calibration-flagged and other QC-flagged rows are included, the minimum extension jump, and the method parameters. The
library never fills those in behind the caller's back. :func:`default_selection` only *offers* defaults: the values that
reproduce the stored 9NT analyses (``dfs_analysis.py`` as called by ``make_rupture_viewer.py``). The full selection, the
processing versions and the SHA-256 of every table read are stored with each result, so a result can be reproduced and
traced back to the cycles and, from there, to the raw traces.

The estimators are a port of the 9NT ``dfs_analysis.py`` (the Python reference; the 9NT viewer has a JavaScript copy):

* Dynamic events with a detected event, a positive measured loading rate and a rupture force are grouped by rate
  group; nominal loading rate = median of the measured loading rates.
* F* = peak of a Gaussian KDE built to match MATLAB ``ksdensity`` defaults: bandwidth = sig*(4/(3n))^(1/5) with
  sig = MAD/0.6745 (range if 0, then 1); density on 100 points from min-3h to max+3h, peak refined on 4001 points.
  The error on F* is the bandwidth.
* Bell-Evans (Evans-Ritchie) fit F* = f_beta ln(r/(koff f_beta)), f_beta = kBT/x_beta, weighted least squares with
  sigma = bandwidth, parameters (f_beta, ln koff).
* Lifetime transform: bins [k dF, (k+1) dF); tau(F_i) = (dF/r) * sum_{j>=i} n_j / n_i; Bell tau(F) = exp(-F/f_beta)/koff.
* Constant force: ruptured in-hold lifetimes only (PR 5 policy). Survived holds, already-open holds and events before
  hold start have no lifetime and are left out. No censored-lifetime statistics.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import io
import json
import math
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

if TYPE_CHECKING:  # pragma: no cover
    from .store import Database

KBT_PN_NM = 4.11  # pN nm at about 298 K
METHOD = "dfs_analysis.py (9NT) port, analysis library v1"
SELECTION_SCHEMA = 1
REPLICATE_LABELS = ("session_bead_tether", "bead_tether")
EXPERIMENT_TYPES = ("dynamic", "constant")


class AnalysisError(ValueError):
    """A selection or an analysis request that cannot be run as asked."""


# ============================================================================ selection
@dataclass(frozen=True)
class RateGroup:
    """One rate group: the rows whose commanded rate is in ``rates`` (and, optionally, only these sessions, beads or
    tethers). ``label`` is the group's name in every output (an int for the plain one-group-per-rate default)."""

    label: int | str
    rates: tuple[int, ...]
    sessions: tuple[str, ...] | None = None
    beads: tuple[str, ...] | None = None
    tethers: tuple[str, ...] | None = None

    def matches(self, row: Mapping[str, Any]) -> bool:
        if int(row["rate"]) not in self.rates:
            return False
        if self.sessions is not None and str(row.get("session") or "") not in self.sessions:
            return False
        if self.beads is not None and row["bead"] not in self.beads:
            return False
        if self.tethers is not None and row["tether"] not in self.tethers:
            return False
        return True

    def to_dict(self) -> dict:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(self).items()}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "RateGroup":
        tup = lambda v: None if v is None else tuple(v)  # noqa: E731
        return cls(label=d["label"], rates=tuple(int(r) for r in d["rates"]), sessions=tup(d.get("sessions")),
                   beads=tup(d.get("beads")), tethers=tup(d.get("tethers")))


@dataclass(frozen=True)
class Selection:
    """What to analyse and how. The first five fields have no default: the caller decides them.

    ``sessions`` maps each session label to the processing version to read. ``replicates`` / ``runs`` restrict the rows
    to those (session, bead, tether) or (session, bead, tether, run) keys (None = every one in the selected sessions).
    ``rate_groups`` decides which commanded rates are analysed and how they are grouped; a row in no group is left out,
    and a row may not match two groups. ``replicate_label`` names replicates ``"<session> <bead> <tether>"`` (default)
    or ``"<bead> <tether>"`` (as in files written from a table without a session column; that pools the same bead name
    across sessions, so use it with one session or deliberately). ``replicate_pools`` puts named replicates together on
    purpose. ``input_sig_digits`` rounds the row values to that many significant digits before the analysis, as the 9NT
    viewer did (``clean()``); None uses full precision.
    """

    sessions: Mapping[str, str]
    experiment_types: tuple[str, ...]
    rate_groups: tuple[RateGroup, ...]
    include_cal_flagged: bool
    include_qc_flagged: bool
    replicates: tuple[tuple[str, str, str], ...] | None = None
    runs: tuple[tuple[str, str, str, str], ...] | None = None
    min_dz_nm: float | None = 20.0
    min_pre_event_extension_nm: float | None = None
    bin_width_pn: float = 1.0
    min_n_fit: int = 3
    weighted_fit: bool = True
    kbt_pn_nm: float = KBT_PN_NM
    replicate_min_n_kde: int = 4
    replicate_label: str = "session_bead_tether"
    replicate_pools: Mapping[str, tuple[tuple[str, str, str], ...]] | None = None
    input_sig_digits: int | None = 6
    apply_edits: bool = True
    hold_force_bin_pn: float | None = None
    name: str = ""

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not self.sessions:
            raise AnalysisError("A selection needs at least one session, each with the processing version to read.")
        for s, v in self.sessions.items():
            if not isinstance(v, str) or not v:
                raise AnalysisError(f"Session {s!r} needs an explicit processing version (for example 'v001').")
        if not self.experiment_types or any(t not in EXPERIMENT_TYPES for t in self.experiment_types):
            raise AnalysisError(f"experiment_types must be a non-empty subset of {EXPERIMENT_TYPES}.")
        if "dynamic" in self.experiment_types and not self.rate_groups:
            raise AnalysisError("A selection with dynamic rows needs its rate groups (see default_rate_groups).")
        labels = [g.label for g in self.rate_groups]
        if len(set(map(str, labels))) != len(labels):
            raise AnalysisError("Rate group labels must be unique.")
        if not self.bin_width_pn > 0:
            raise AnalysisError("bin_width_pn must be positive.")
        if self.hold_force_bin_pn is not None and not self.hold_force_bin_pn > 0:
            raise AnalysisError("hold_force_bin_pn must be positive or None.")
        if self.replicate_label not in REPLICATE_LABELS:
            raise AnalysisError(f"replicate_label must be one of {REPLICATE_LABELS}.")
        if self.input_sig_digits is not None and not (isinstance(self.input_sig_digits, int) and self.input_sig_digits > 0):
            raise AnalysisError("input_sig_digits must be a positive integer or None.")
        if self.min_n_fit < 1 or self.replicate_min_n_kde < 1:
            raise AnalysisError("min_n_fit and replicate_min_n_kde must be at least 1.")
        if self.replicate_pools:
            seen: set = set()
            for members in self.replicate_pools.values():
                for m in members:
                    if tuple(m) in seen:
                        raise AnalysisError(f"Replicate {tuple(m)} is in more than one pool.")
                    seen.add(tuple(m))

    # -- (de)serialisation: this is what is stored with every result
    def to_dict(self) -> dict:
        lst = lambda v: None if v is None else [list(x) for x in v]  # noqa: E731
        return {
            "schema": SELECTION_SCHEMA, "name": self.name, "sessions": dict(self.sessions),
            "experiment_types": list(self.experiment_types), "rate_groups": [g.to_dict() for g in self.rate_groups],
            "include_cal_flagged": self.include_cal_flagged, "include_qc_flagged": self.include_qc_flagged,
            "replicates": lst(self.replicates), "runs": lst(self.runs), "min_dz_nm": self.min_dz_nm,
            "min_pre_event_extension_nm": self.min_pre_event_extension_nm, "bin_width_pn": self.bin_width_pn,
            "min_n_fit": self.min_n_fit, "weighted_fit": self.weighted_fit, "kbt_pn_nm": self.kbt_pn_nm,
            "replicate_min_n_kde": self.replicate_min_n_kde, "replicate_label": self.replicate_label,
            "replicate_pools": None if self.replicate_pools is None else {k: [list(m) for m in v] for k, v in self.replicate_pools.items()},
            "input_sig_digits": self.input_sig_digits, "apply_edits": self.apply_edits,
            "hold_force_bin_pn": self.hold_force_bin_pn,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Selection":
        if d.get("schema", SELECTION_SCHEMA) != SELECTION_SCHEMA:
            raise AnalysisError(f"Unknown selection schema {d.get('schema')!r}.")
        required = ("sessions", "experiment_types", "rate_groups", "include_cal_flagged", "include_qc_flagged")
        missing = [k for k in required if k not in d]
        if missing:
            raise AnalysisError(f"The selection must state {', '.join(missing)} explicitly.")
        tups = lambda v: None if v is None else tuple(tuple(x) for x in v)  # noqa: E731
        kw = {k: d[k] for k in ("min_dz_nm", "min_pre_event_extension_nm", "bin_width_pn", "min_n_fit", "weighted_fit",
                                "kbt_pn_nm", "replicate_min_n_kde", "replicate_label", "input_sig_digits",
                                "apply_edits", "hold_force_bin_pn", "name") if k in d}
        return cls(sessions=dict(d["sessions"]), experiment_types=tuple(d["experiment_types"]),
                   rate_groups=tuple(RateGroup.from_dict(g) for g in d["rate_groups"]),
                   include_cal_flagged=bool(d["include_cal_flagged"]), include_qc_flagged=bool(d["include_qc_flagged"]),
                   replicates=tups(d.get("replicates")), runs=tups(d.get("runs")),
                   replicate_pools=None if d.get("replicate_pools") is None else {k: tups(v) for k, v in d["replicate_pools"].items()},
                   **kw)

    def replace(self, **changes: Any) -> "Selection":
        """A new selection with some fields changed (the original is unchanged)."""
        d = self.to_dict()
        for k, v in changes.items():
            if k not in d or k == "schema":
                raise AnalysisError(f"A selection has no field {k!r}.")
            if k == "rate_groups":
                v = [g.to_dict() if isinstance(g, RateGroup) else dict(g) for g in v]
            elif k in ("replicates", "runs", "experiment_types") and v is not None:
                v = [list(x) if not isinstance(x, str) else x for x in v]
            elif k == "replicate_pools" and v is not None:
                v = {name: [list(m) for m in members] for name, members in v.items()}
            d[k] = v
        return Selection.from_dict(d)


def default_rate_groups(db: "Database", sessions: Mapping[str, str]) -> tuple[RateGroup, ...]:
    """One group per commanded rate of the dynamic rows in these sessions, in increasing rate (the 9NT grouping)."""
    rates: set[int] = set()
    for s, v in sessions.items():
        t = db.session(s).read_table("rupture_table", v)
        d = t[t["experiment_type"] == "dynamic"]
        rates |= {int(r) for r in d["commanded_rate_param"].dropna()}
    return tuple(RateGroup(label=r, rates=(r,)) for r in sorted(rates))


def split_rate_group(groups: Sequence[RateGroup], rate: int, by: str = "bead",
                     values: Iterable[str] = ()) -> tuple[RateGroup, ...]:
    """Replace the group of ``rate`` with one group per value of ``by`` ('session', 'bead' or 'tether')."""
    if by not in ("session", "bead", "tether"):
        raise AnalysisError("A rate group can be split by session, bead or tether.")
    out: list[RateGroup] = []
    values = list(values)
    if not values:
        raise AnalysisError("Name the values to split by (for example the beads).")
    for g in groups:
        if g.rates == (rate,) and g.sessions is None and g.beads is None and g.tethers is None:
            for v in values:
                out.append(RateGroup(label=f"{rate} {v}", rates=(rate,), **{f"{by}s": (v,)}))
        else:
            out.append(g)
    return tuple(out)


def default_selection(db: "Database", sessions: Sequence[str], *, versions: Mapping[str, str] | None = None,
                      name: str = "") -> Selection:
    """The offered defaults, which reproduce the stored 9NT "default filters" analyses: every dynamic and constant row
    of these sessions (their active processing versions unless ``versions`` says otherwise), calibration-flagged and
    other QC-flagged rows included, one group per commanded rate (rate 10000 not split), minimum extension jump 20 nm,
    no minimum pre-event extension, bin width 1 pN, at least 3 events per group in the fit, weighted fit, kBT 4.11."""
    vs: dict[str, str] = {}
    for s in sessions:
        v = (versions or {}).get(s) or db.session(s).active_version()
        if v is None:
            raise AnalysisError(f"Session {s!r} has no processing version to analyse.")
        vs[s] = v
    return Selection(sessions=vs, experiment_types=("dynamic", "constant"), rate_groups=default_rate_groups(db, vs),
                     include_cal_flagged=True, include_qc_flagged=True, name=name)


# ============================================================================ estimators (dfs_analysis.py)
def quantile(x, q):
    return float(np.quantile(np.asarray(x, float), q))  # linear interpolation, same as the JS code


def ks_bandwidth(x):
    x = np.asarray(x, float)
    n = len(x)
    sig = float(np.median(np.abs(x - np.median(x))) / 0.6745)
    if sig <= 0:
        sig = float(x.max() - x.min())
    return sig * (4.0 / (3.0 * n)) ** 0.2 if sig > 0 else 1.0


def kde_at(x, bw, g):
    x = np.asarray(x, float)
    g = np.asarray(g, float)
    z = (g[:, None] - x[None, :]) / bw
    return np.exp(-0.5 * z * z).sum(axis=1) / (len(x) * bw * math.sqrt(2 * math.pi))


def ksdensity(x):
    """Return dict(bw, grid, dens, fstar, fstar_coarse): the 100-point curve and the peak refined on 4001 points."""
    x = np.asarray(x, float)
    bw = ks_bandwidth(x)
    lo, hi = float(x.min()) - 3 * bw, float(x.max()) + 3 * bw
    g = np.linspace(lo, hi, 100)
    d = kde_at(x, bw, g)
    gf = np.linspace(lo, hi, 4001)
    df = kde_at(x, bw, gf)
    return dict(bw=bw, grid=g, dens=d, fstar=float(gf[int(np.argmax(df))]), fstar_coarse=float(g[int(np.argmax(d))]))


def group_events(rows, groups: Sequence[RateGroup], min_dz=20.0):
    """Dynamic events with a detected event, extension jump >= min_dz (when known), positive measured loading rate and a
    rupture force, keyed by rate-group label in the order of ``groups``."""
    out: dict = {}
    for r in rows:
        if r.get("mode") != "dynamic" or not r.get("event"):
            continue
        dz = r.get("det_rise_nm")
        if min_dz is not None and dz is not None and dz < min_dz:
            continue
        lr, f = r.get("loading_rate_pn_s"), r.get("rupture_force_pn")
        if lr is None or f is None or not (lr > 0):
            continue
        hit = [g for g in groups if g.matches(r)]
        if not hit:
            continue
        if len(hit) > 1:
            raise AnalysisError(f"Row {r.get('session')} {r.get('bead')} {r.get('run')} cycle {r.get('cycle')} matches rate groups "
                                f"{[g.label for g in hit]}; a row may belong to one group only.")
        # F, lr and rep are what the estimators read; the keys and flags are carried so every event can be traced back
        # to its cycle (dfs_events table, links to the trace viewer). They never enter a statistic.
        out.setdefault(hit[0].label, []).append(dict(
            F=float(f), lr=float(lr), rep=r["_rep"], session=r.get("session"), processing_version=r.get("_version"),
            bead=r.get("bead"), tether=r.get("tether"), run=r.get("run"),
            cycle=None if r.get("cycle") is None else int(r["cycle"]), rate=None if r.get("rate") is None else int(r["rate"]),
            det_rise_nm=None if dz is None else float(dz), cal_flag=r.get("calflag") or "", qc_flags=";".join(r.get("flags") or []),
            refit_edit_id=r.get("_refit_edit_id")))
    order = [g.label for g in groups]
    return {k: out[k] for k in order if k in out}


def group_stats(ev, min_n=3):
    stats = []
    for rate in ev:
        a = ev[rate]
        F = np.array([e["F"] for e in a])
        lr = np.array([e["lr"] for e in a])
        reps = sorted({e["rep"] for e in a})
        s = dict(rate=rate, n=len(a), n_replicates=len(reps), replicates="; ".join(reps), median_lr=float(np.median(lr)),
                 lr_q1=quantile(lr, .25), lr_q3=quantile(lr, .75), median_F=float(np.median(F)), used=len(a) >= min_n)
        k = ksdensity(F)
        s.update(fstar=k["fstar"], fstar_coarse100=k["fstar_coarse"], bandwidth=k["bw"])
        s["_F"] = F
        s["_kde"] = (k["grid"], k["dens"])
        stats.append(s)
    return stats


def replicate_stats(ev, min_n_kde=4):
    out = []
    for rate in ev:
        for rep in sorted({e["rep"] for e in ev[rate]}):
            a = [e for e in ev[rate] if e["rep"] == rep]
            F = np.array([e["F"] for e in a])
            lr = np.array([e["lr"] for e in a])
            s = dict(rate=rate, replicate=rep, n=len(a), median_lr=float(np.median(lr)), median_F=float(np.median(F)), fstar=None, bandwidth=None)
            if len(a) >= min_n_kde:
                k = ksdensity(F)
                s["fstar"], s["bandwidth"] = k["fstar"], k["bw"]
            out.append(s)
    return out


def bell_fit(stats, weighted=True, kbt=KBT_PN_NM):
    from scipy.optimize import curve_fit
    g = [s for s in stats if s["used"]]
    if len(g) < 2:
        return None
    lnr = np.log([s["median_lr"] for s in g])
    fs = np.array([s["fstar"] for s in g])
    sg = np.array([s["bandwidth"] for s in g]) if weighted else np.ones(len(g))
    slope, icpt = np.polyfit(lnr, fs, 1, w=1 / sg)
    if not slope > 0:
        return dict(bad="The fitted slope is not positive, so the Bell-Evans model has no solution.", slope=float(slope), intercept=float(icpt), n_groups=len(g))
    p0 = [max(slope, 1e-3), (-icpt / slope - math.log(max(slope, 1e-3))) if slope > 0 else -2.0]
    model = lambda x, fb, lk: fb * (x - lk - np.log(fb))  # noqa: E731
    p, cov = curve_fit(model, lnr, fs, p0=p0, sigma=sg, absolute_sigma=weighted)
    fb, lk = float(p[0]), float(p[1])
    se_fb, se_lk = float(math.sqrt(cov[0, 0])), float(math.sqrt(cov[1, 1]))
    koff = math.exp(lk)
    res = (fs - model(lnr, *p)) / sg
    chi2 = float(np.sum(res ** 2))
    dof = len(g) - 2
    return dict(weighted=weighted, n_groups=len(g), f_beta_pn=fb, f_beta_se_pn=se_fb, ln_koff=lk, ln_koff_se=se_lk,
                koff_per_s=koff, koff_se_per_s=koff * se_lk, cov_fbeta_lnkoff=float(cov[0, 1]),
                x_beta_nm=kbt / fb, x_beta_se_nm=kbt / fb * se_fb / fb, kbt_pn_nm=kbt,
                chi2=(chi2 if weighted else None), dof=dof, chi2_reduced=(chi2 / dof if (weighted and dof > 0) else None),
                weights_sigma=("bandwidth" if weighted else "unweighted (SEs rescaled by the residual scatter)"))


def bell_F(r, fit):
    return fit["f_beta_pn"] * (math.log(r) - fit["ln_koff"] - math.log(fit["f_beta_pn"]))


def bell_tau(F, fit):
    return math.exp(-F / fit["f_beta_pn"]) / fit["koff_per_s"]


def bell_F_se(r, fit):
    """Standard error of the Bell-Evans F*(r) by the delta method on (f_beta, ln koff) (the 9NT viewer's ``bandF``)."""
    fb = fit["f_beta_pn"]
    d1 = math.log(r) - fit["ln_koff"] - math.log(fb) - 1.0
    d2 = -fb
    v = d1 * d1 * fit["f_beta_se_pn"] ** 2 + 2 * d1 * d2 * fit["cov_fbeta_lnkoff"] + d2 * d2 * fit["ln_koff_se"] ** 2
    return math.sqrt(max(0.0, v))


def bell_ln_tau_se(F, fit):
    """Standard error of ln tau(F) for the Bell prediction, by the delta method (the 9NT viewer's ``bandLnTau``)."""
    d1 = F / fit["f_beta_pn"] ** 2
    d2 = -1.0
    v = d1 * d1 * fit["f_beta_se_pn"] ** 2 + 2 * d1 * d2 * fit["cov_fbeta_lnkoff"] + d2 * d2 * fit["ln_koff_se"] ** 2
    return math.sqrt(max(0.0, v))


def _bins(F, dF):
    k = np.floor(np.asarray(F, float) / dF + 1e-9).astype(int)
    cnt: dict[int, int] = {}
    for v in k:
        cnt[int(v)] = cnt.get(int(v), 0) + 1
    return cnt


def lifetime_transform(stats, dF, fit=None):
    out = []
    for s in stats:
        if not s["used"]:
            continue
        cnt = _bins(s["_F"], dF)
        keys = sorted(cnt)
        for i in keys:
            tail = sum(cnt[j] for j in keys if j >= i)
            fc = (i + 0.5) * dF
            tau = dF / s["median_lr"] * tail / cnt[i]
            out.append(dict(rate=s["rate"], nominal_lr_pn_s=s["median_lr"], bin_width_pn=dF, bin_centre_pn=fc, n_i=cnt[i], n_tail=tail,
                            tau_s=tau, tau_bell_fit_s=(bell_tau(fc, fit) if fit else None)))
    return out


def histograms(stats, dF):
    """Rupture-force histogram of every group (Figure 8): bin centre, count, tail count and probability density."""
    out = []
    for s in stats:
        cnt = _bins(s["_F"], dF)
        keys = sorted(cnt)
        for i in keys:
            out.append(dict(rate=s["rate"], bin_width_pn=dF, bin_centre_pn=(i + 0.5) * dF, n_i=cnt[i],
                            n_tail=sum(cnt[j] for j in keys if j >= i), density_per_pn=cnt[i] / (s["n"] * dF)))
    return out


def run_dfs(rows, groups: Sequence[RateGroup], *, dF=1.0, min_dz=20.0, min_n=3, weighted=True, kbt=KBT_PN_NM,
            min_n_kde=4) -> dict:
    """``dfs_analysis.run_all`` on rows that are already selected (calibration and QC filters applied by the caller)."""
    ev = group_events(rows, groups, min_dz)
    st = group_stats(ev, min_n)
    fit = bell_fit(st, weighted, kbt)
    lt = lifetime_transform(st, dF, fit if (fit and not fit.get("bad")) else None)
    rep = replicate_stats(ev, min_n_kde)
    for s in st:
        m = [r["median_F"] for r in rep if r["rate"] == s["rate"] and r["n"] >= 3]
        s["replicate_median_F_spread_pn"] = (max(m) - min(m)) if len(m) >= 2 else None
        notes = []
        if not s["used"]:
            notes.append("not used in the fit")
        if s["n_replicates"] == 1:
            notes.append("single replicate")
        if s["replicate_median_F_spread_pn"] is not None and s["replicate_median_F_spread_pn"] > 2 * s["bandwidth"]:
            notes.append("replicate medians differ by more than 2 bandwidths")
        s["note"] = "; ".join(notes)
    events = [dict(group=label, **{k: v for k, v in e.items()}) for label, a in ev.items() for e in a]
    return dict(groups=st, replicates=rep, fit=fit, transform=lt, histograms=histograms(st, dF), events=events)


# ============================================================================ rows from the store
_EDIT_DROP = ("exclude_run", "exclude_cycle", "exclude_event", "override_event_time")  # override: dropped only without a refit


def _apply_refit(row: dict, refit: Mapping[str, Any], digits) -> None:
    """Put a moved-event refit's values into a selected row: the rounded row values and the full-precision ``_raw``."""
    out = refit["outputs"]
    raw = dict(row["_raw"])
    for k, v in out.items():
        raw[k] = np.nan if v is None and k not in ("censored",) else v
        if k == "censored":
            row["censored"] = v if isinstance(v, bool) else None
        else:
            row[k] = _sig(v, digits)
    row["_raw"] = raw


def _sig(v, digits):
    """The 9NT viewer's ``clean()``: NaN -> None, numpy -> python, floats to ``digits`` significant digits."""
    if v is None:
        return None
    if isinstance(v, (np.bool_, bool)):
        return bool(v)
    if isinstance(v, (np.integer, int)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        if not math.isfinite(v):
            return None
        return float(f"{v:.{digits}g}") if digits else float(v)
    if isinstance(v, str):
        return None if v == "" or v.lower() == "nan" else v
    if v is pd.NA:
        return None
    return str(v)


def _to_bool(v):
    if isinstance(v, str):
        return {"true": True, "false": False}.get(v.strip().lower())
    if v is None or v is pd.NA or (isinstance(v, float) and math.isnan(v)):
        return None
    return bool(v)


def _missing(v) -> bool:
    return v is None or (not isinstance(v, (str, bytes, list, dict)) and bool(pd.isna(v)))


def _edit_matches(e: Mapping[str, Any], r: Mapping[str, Any]) -> bool:
    for k in ("bead", "tether", "run"):
        if not _missing(e.get(k)) and e[k] != r[k]:
            return False
    c = e.get("cycle")
    if not _missing(c) and int(c) != int(r["cycle"]):
        return False
    return True


def load_rows(db: "Database", sel: Selection) -> tuple[list[dict], dict, list[dict]]:
    """The selected rows (dicts, as the 9NT viewer built them), the source record of every table read, and the edits
    that were applied or set aside. Filters: sessions and versions, replicates, runs, experiment types, calibration
    flag, QC flags, minimum pre-event extension, and effective edits. Rate groups and the extension-jump minimum are
    applied by the estimators."""
    rows: list[dict] = []
    sources: dict[str, Any] = {}
    edits_log: list[dict] = []
    pools = {tuple(m): name for name, members in (sel.replicate_pools or {}).items() for m in members}
    reps = None if sel.replicates is None else {tuple(x) for x in sel.replicates}
    runs = None if sel.runs is None else {tuple(x) for x in sel.runs}
    for session, version in sel.sessions.items():
        sess = db.session(session)
        if version not in sess.processing_versions():
            raise AnalysisError(f"Session {session!r} has no processing version {version!r}.")
        info = sess.processing_info(version)
        names = {t["name"]: t for t in info["tables"]}
        if "rupture_table" not in names:
            raise AnalysisError(f"{session} {version} has no rupture_table; it cannot be analysed.")
        sources[session] = {"processing_version": version, "tables": {"rupture_table": names["rupture_table"]["sha256"]},
                            "processing_source": info.get("parameters", {}).get("source")}
        tab = sess.read_table("rupture_table", version)
        if "session" not in tab.columns:
            tab.insert(0, "session", session)
        tab["session"] = tab["session"].astype(str)
        for c in ("event", "already_open", "no_event"):
            if c in tab.columns:
                tab[c] = tab[c].map(_to_bool).fillna(False)
        if "censored" in tab.columns:
            tab["censored"] = tab["censored"].map(_to_bool)
        edits = sess.edits(effective_only=True) if sel.apply_edits else sess.edits().iloc[0:0]
        refits = sess.effective_refits(version) if sel.apply_edits else {}
        edits = edits[edits["action"] != "undo"]
        live = []
        for e in edits.to_dict("records"):
            pv = e.get("processing_version")
            rec = {k: (None if _missing(v) else v) for k, v in e.items()}
            rec["session"] = session
            if not _missing(pv) and pv != version:
                rec["effect"] = f"not applied: made on {pv}, analysis reads {version} (needs review)"
            else:
                live.append(e)
                rec["effect"] = None
            edits_log.append(rec)
        for r in tab.to_dict("records"):
            key3 = (session, r["bead"], r["tether"])
            if reps is not None and key3 not in reps:
                continue
            if runs is not None and (*key3, r["run"]) not in runs:
                continue
            row = {k: _sig(v, sel.input_sig_digits) for k, v in r.items() if k != "censored"}
            row["censored"] = r.get("censored") if isinstance(r.get("censored"), (bool, np.bool_)) else None
            row["session"] = session
            row["calflag"] = row.get("cal_flag") or ""
            row["mode"] = r["experiment_type"]
            row["rate"] = int(r["commanded_rate_param"])
            row["flags"] = [f for f in str(r.get("qc_flags") or "").split(";") if f and f != "nan"]
            row["_raw"] = r
            row["_version"] = version
            row["_refit_edit_id"] = None
            dropped = False
            for e in live:
                if not _edit_matches(e, row):
                    continue
                act = e["action"]
                refit = refits.get(int(e["edit_id"])) if act == "override_event_time" else None
                if refit is not None:
                    _apply_refit(row, refit, sel.input_sig_digits)
                    row["_refit_edit_id"] = int(e["edit_id"])
                elif act in _EDIT_DROP:
                    dropped = True
                elif act == "mark_no_event":
                    row["event"] = False
                elif act == "mark_already_open":
                    row["event"] = False; row["already_open"] = True
                elif act == "flag_calibration":
                    row["calflag"] = row["calflag"] or f"flag_calibration edit {e['edit_id']}: {e['reason']}"
                for rec in edits_log:
                    if rec["edit_id"] == e["edit_id"] and rec["session"] == session:
                        rec["effect"] = ("cycle excluded" if act in ("exclude_cycle", "exclude_event") else
                                         "run excluded" if act == "exclude_run" else
                                         "refit applied: event moved, rupture force and loading rate (or lifetime) "
                                         "recomputed by the processing library" if refit is not None else
                                         "cycle excluded (no refit available for this event-time override)" if act == "override_event_time" else
                                         act)
                        if refit is not None:
                            rec["refit"] = {k: refit.get(k) for k in ("status", "processing_version", "method", "code",
                                                                      "created", "inputs", "outputs", "automatic")}
                        rec.setdefault("n_rows", 0)
                        rec["n_rows"] += 1
            if dropped:
                continue
            if row["mode"] not in sel.experiment_types:
                continue
            if not sel.include_cal_flagged and row["calflag"]:
                continue
            if not sel.include_qc_flagged and row["flags"]:
                continue
            x = row.get("event_extension_nm")
            if sel.min_pre_event_extension_nm is not None and row.get("event") and x is not None and x < sel.min_pre_event_extension_nm:
                continue
            if sel.replicate_label == "session_bead_tether":
                rep = f"{session} {row['bead']} {row['tether']}"
            else:
                rep = f"{row['bead']} {row['tether']}"
            row["_rep"] = pools.get(key3, rep)
            rows.append(row)
    for rec in edits_log:
        if rec["effect"] is None:
            rec["effect"] = "no selected row matched"
    return rows, sources, edits_log


CONSTANT_OUTPUT_COLUMNS = ["session", "bead", "tether", "replicate", "run", "cycle", "hold_mean_force_pn", "lifetime_s",
                           "rupture_force_pn", "cal_flag", "qc_flags", "processing_version"]


def constant_lifetimes(rows: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    """Ruptured in-hold lifetimes of the selected constant-force rows, at full precision: the rows the PR 5
    ``constant_lifetimes`` table holds (event, lifetime present), after the selection and edits. Survived holds,
    already-open holds and events before hold start have no lifetime and are left out; so is a hold whose event an
    edit removed. No extension-jump minimum is applied (PR 5 applies none)."""
    out = []
    for r in rows:
        if r.get("mode") != "constant" or not r.get("event"):
            continue
        raw = r["_raw"]
        lt = raw.get("lifetime_s")
        if lt is None or (isinstance(lt, float) and math.isnan(lt)) or r.get("censored") is True:
            continue
        num = lambda k: None if raw.get(k) is None or pd.isna(raw.get(k)) else float(raw[k])  # noqa: E731
        out.append(dict(session=r["session"], bead=r["bead"], tether=r["tether"], replicate=r["_rep"], run=r["run"],
                        cycle=int(r["cycle"]), hold_mean_force_pn=num("hold_mean_force_pn"), lifetime_s=float(lt),
                        rupture_force_pn=num("rupture_force_pn"), cal_flag=r.get("calflag") or "", qc_flags=";".join(r["flags"]),
                        processing_version=r.get("_version")))
    return pd.DataFrame(out, columns=CONSTANT_OUTPUT_COLUMNS).astype({"hold_mean_force_pn": float, "lifetime_s": float,
                                                                      "rupture_force_pn": float})


def constant_lifetime_bins(lt: pd.DataFrame, width: float) -> pd.DataFrame:
    """Ruptured lifetimes grouped by hold mean force, bins [k w, (k+1) w). Rows without a hold mean force are counted
    in a separate row with an empty bin centre."""
    cols = ["bin_width_pn", "bin_centre_pn", "n", "median_hold_force_pn", "median_lifetime_s", "mean_lifetime_s"]
    if lt.empty:
        return pd.DataFrame(columns=cols)
    have = lt[lt["hold_mean_force_pn"].notna()]
    k = np.floor(have["hold_mean_force_pn"].astype(float) / width + 1e-9).astype(int)
    out = []
    for i in sorted(set(k)):
        g = have[k == i]
        out.append(dict(bin_width_pn=width, bin_centre_pn=(i + 0.5) * width, n=len(g),
                        median_hold_force_pn=float(g.hold_mean_force_pn.median()),
                        median_lifetime_s=float(g.lifetime_s.median()), mean_lifetime_s=float(g.lifetime_s.mean())))
    miss = lt[lt["hold_mean_force_pn"].isna()]
    if len(miss):
        out.append(dict(bin_width_pn=width, bin_centre_pn=np.nan, n=len(miss), median_hold_force_pn=np.nan,
                        median_lifetime_s=float(miss.lifetime_s.median()), mean_lifetime_s=float(miss.lifetime_s.mean())))
    return pd.DataFrame(out, columns=cols)


# ============================================================================ the analysis
@dataclass
class AnalysisResult:
    selection: Selection
    sources: dict
    edits: list[dict]
    dfs: dict
    constant: pd.DataFrame
    constant_bins: pd.DataFrame | None
    n_rows: int
    created: str = ""
    code_version: dict = field(default_factory=dict)

    # -- tables
    def groups_table(self) -> pd.DataFrame:
        recs = [{k: v for k, v in g.items() if not k.startswith("_")} for g in self.dfs["groups"]]
        return pd.DataFrame(recs, columns=["rate", "n", "n_replicates", "replicates", "median_lr", "lr_q1", "lr_q3", "median_F",
                                           "used", "fstar", "fstar_coarse100", "bandwidth", "replicate_median_F_spread_pn", "note"])

    def replicates_table(self) -> pd.DataFrame:
        return pd.DataFrame(self.dfs["replicates"], columns=["rate", "replicate", "n", "median_lr", "median_F", "fstar", "bandwidth"])

    def transform_table(self) -> pd.DataFrame:
        return pd.DataFrame(self.dfs["transform"], columns=["rate", "nominal_lr_pn_s", "bin_width_pn", "bin_centre_pn", "n_i",
                                                            "n_tail", "tau_s", "tau_bell_fit_s"])

    def histogram_table(self) -> pd.DataFrame:
        return pd.DataFrame(self.dfs["histograms"], columns=["rate", "bin_width_pn", "bin_centre_pn", "n_i", "n_tail", "density_per_pn"])

    def events_table(self) -> pd.DataFrame:
        """One row per dynamic event used in the DFS, with its keys (session, processing version, bead, tether, run,
        cycle), rate group, rupture force, loading rate, extension jump, replicate, flags and any refit edit applied."""
        cols = ["session", "processing_version", "bead", "tether", "run", "cycle", "group", "rate", "rupture_force_pn",
                "loading_rate_pn_s", "det_rise_nm", "replicate", "cal_flag", "qc_flags", "refit_edit_id"]
        recs = [dict(session=e["session"], processing_version=e["processing_version"], bead=e["bead"], tether=e["tether"],
                     run=e["run"], cycle=e["cycle"], group=str(e["group"]), rate=e["rate"], rupture_force_pn=e["F"],
                     loading_rate_pn_s=e["lr"], det_rise_nm=e["det_rise_nm"], replicate=e["rep"], cal_flag=e["cal_flag"],
                     qc_flags=e["qc_flags"], refit_edit_id=e["refit_edit_id"]) for e in self.dfs.get("events", [])]
        return pd.DataFrame(recs, columns=cols).astype({"rupture_force_pn": float, "loading_rate_pn_s": float,
                                                         "det_rise_nm": float, "refit_edit_id": "Int64"})

    def kde_table(self) -> pd.DataFrame:
        out = []
        for g in self.dfs["groups"]:
            grid, dens = g["_kde"]
            out += [dict(rate=g["rate"], force_pn=float(x), density_per_pn=float(y)) for x, y in zip(grid, dens)]
        return pd.DataFrame(out, columns=["rate", "force_pn", "density_per_pn"])

    def tables(self) -> dict[str, pd.DataFrame]:
        t = {"dfs_groups": self.groups_table(), "dfs_replicates": self.replicates_table(),
             "lifetime_transform": self.transform_table(), "histograms": self.histogram_table(),
             "kde_curves": self.kde_table(), "constant_lifetimes": self.constant, "dfs_events": self.events_table()}
        if self.constant_bins is not None:
            t["constant_lifetime_bins"] = self.constant_bins
        for df in t.values():  # mixed int/str labels are stored as text
            if "rate" in df.columns and df["rate"].map(type).nunique() > 1:
                df["rate"] = df["rate"].astype(str)
        return t

    def record(self) -> dict:
        return {"method": METHOD, "created": self.created, "code_version": self.code_version,
                "selection": self.selection.to_dict(), "sources": self.sources, "edits": self.edits,
                "n_rows_selected": self.n_rows, "fit": _jsonable(self.dfs["fit"]),
                "tables": sorted(self.tables())}


def _jsonable(v):
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (np.floating, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.bool_):
        return bool(v)
    return v


def _code_version() -> dict:
    from .. import __version__
    out = {"package": __version__, "git": None}
    try:
        here = Path(__file__).resolve().parent
        r = subprocess.run(["git", "-C", str(here), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            out["git"] = r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def analyse(db: "Database", selection: Selection) -> AnalysisResult:
    """Run DFS, the lifetime transform and the constant-force lifetimes on exactly this selection."""
    if not isinstance(selection, Selection):
        raise AnalysisError("analyse() needs a Selection; build one, or start from default_selection().")
    rows, sources, edits = load_rows(db, selection)
    sel = selection
    dfs = run_dfs(rows, sel.rate_groups if "dynamic" in sel.experiment_types else (), dF=sel.bin_width_pn,
                  min_dz=sel.min_dz_nm, min_n=sel.min_n_fit, weighted=sel.weighted_fit, kbt=sel.kbt_pn_nm,
                  min_n_kde=sel.replicate_min_n_kde)
    lt = constant_lifetimes(rows if "constant" in sel.experiment_types else [])
    bins = constant_lifetime_bins(lt, sel.hold_force_bin_pn) if sel.hold_force_bin_pn is not None else None
    return AnalysisResult(selection=sel, sources=sources, edits=edits, dfs=dfs, constant=lt, constant_bins=bins,
                          n_rows=len(rows), created=_dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                          code_version=_code_version())


analyze = analyse


def nine_nt_selections(base: Selection) -> tuple[Selection, Selection, Selection]:
    """The three selections ``make_rupture_viewer.py`` ran: ``base``, ``base`` without calibration-flagged rows, and
    ``base`` unweighted (for :func:`nine_nt_dfs_files`)."""
    return base, base.replace(include_cal_flagged=False), base.replace(weighted_fit=False)


# ============================================================================ stored results
def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s).strip("_") or "analysis"


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def save_result(db: "Database", result: AnalysisResult, name: str | None = None,
                figure_options: Mapping[str, Any] | None = None) -> Path:
    """Write an immutable result folder ``<db>/analysis/results/<UTC time>_<name>/`` with ``analysis.json`` (selection,
    processing versions, table checksums, edits, fit, code version) and one Parquet file per table."""
    from .store import write_parquet
    base = Path(db.root) / "analysis" / "results"
    base.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"{stamp}_{_slug(name or result.selection.name or 'analysis')}"
    d = base / stem
    i = 1
    while d.exists():
        i += 1
        d = base / f"{stem}_{i}"
    tmp = base / f".{d.name}.tmp"
    tmp.mkdir()
    tabs = {}
    for t, df in result.tables().items():
        write_parquet(df, tmp / f"{t}.parquet")
        tabs[t] = _sha(tmp / f"{t}.parquet")
    rec = result.record()
    rec["table_sha256"] = tabs
    if figure_options is not None:  # display settings only; they never change a number
        rec["figure_options"] = dict(figure_options)
    (tmp / "analysis.json").write_text(json.dumps(_jsonable(rec), indent=1, allow_nan=False, default=str))
    tmp.rename(d)
    return d


def load_result(path: str | Path) -> tuple[dict, dict[str, pd.DataFrame]]:
    from .store import read_parquet
    p = Path(path)
    rec = json.loads((p / "analysis.json").read_text())
    for t, sha in rec.get("table_sha256", {}).items():
        if _sha(p / f"{t}.parquet") != sha:
            raise AnalysisError(f"{p.name}/{t}.parquet no longer matches its recorded checksum.")
    return rec, {t: read_parquet(p / f"{t}.parquet") for t in rec["tables"]}


def rerun(db: "Database", path: str | Path) -> AnalysisResult:
    """Run a stored result's selection again on the same processing versions; refuses if a source table changed."""
    rec, _ = load_result(path)
    for s, src in rec["sources"].items():  # a table rewritten in place keeps its recorded checksum; check the files too
        if not db.session(s).verify_processing_version(src["processing_version"]):
            raise AnalysisError(f"The tables of {s} {src['processing_version']} changed since this result was made "
                                "(they no longer match their recorded checksums).")
    sel = Selection.from_dict(rec["selection"])
    res = analyse(db, sel)
    for s, src in rec["sources"].items():
        if res.sources.get(s, {}).get("tables") != src["tables"]:
            raise AnalysisError(f"The tables of {s} {src['processing_version']} changed since this result was made.")
    return res


def save_preset(db: "Database", selection: Selection, name: str, figure_options: Mapping[str, Any] | None = None) -> Path:
    """Store a selection as a named preset. Figure options (axis limits and labels, colours, sizes) go under a separate
    ``figure_options`` key, which :meth:`Selection.from_dict` ignores."""
    base = Path(db.root) / "analysis" / "presets"
    base.mkdir(parents=True, exist_ok=True)
    p = base / f"{_slug(name)}.json"
    d = selection.to_dict()
    if figure_options is not None:
        d["figure_options"] = dict(figure_options)
    p.write_text(json.dumps(d, indent=1))
    return p


def load_preset(db: "Database", name: str) -> Selection:
    return Selection.from_dict(json.loads((Path(db.root) / "analysis" / "presets" / f"{_slug(name)}.json").read_text()))


def load_preset_figure_options(db: "Database", name: str) -> dict:
    """The figure options stored with a preset ({} when none were saved)."""
    d = json.loads((Path(db.root) / "analysis" / "presets" / f"{_slug(name)}.json").read_text())
    return dict(d.get("figure_options") or {})


def list_presets(db: "Database") -> list[str]:
    base = Path(db.root) / "analysis" / "presets"
    return sorted(p.stem for p in base.glob("*.json")) if base.is_dir() else []


def list_results(db: "Database") -> list[str]:
    """Names of the saved result folders, oldest first (folders being written are skipped)."""
    base = Path(db.root) / "analysis" / "results"
    return sorted(p.name for p in base.iterdir() if p.is_dir() and not p.name.startswith(".") and (p / "analysis.json").is_file()) \
        if base.is_dir() else []


def selection_inventory(db: "Database", sessions: Mapping[str, str]) -> list[dict]:
    """What the selection panel lists, read only: per (session, bead, tether, run) of each session's chosen processing
    version, its experiment type and commanded rate, counts of cycles, events, dynamic events with a positive loading
    rate and ruptured constant-force lifetimes, rows with a calibration flag or QC flags, and the effective edits on the
    run (with the refits among them)."""
    out: list[dict] = []
    for session, version in sessions.items():
        sess = db.session(session)
        if version not in sess.processing_versions():
            raise AnalysisError(f"Session {session!r} has no processing version {version!r}.")
        tab = sess.read_table("rupture_table", version)
        if tab.empty:
            continue
        for c in ("event", "censored"):
            if c in tab.columns:
                tab[c] = tab[c].map(_to_bool)
        eds = sess.edits(effective_only=True)
        eds = eds[eds["action"] != "undo"]
        refits = sess.effective_refits(version)
        for (bead, tether, run), g in tab.groupby(["bead", "tether", "run"], sort=True):
            ev = g["event"] == True  # noqa: E712
            lr = pd.to_numeric(g["loading_rate_pn_s"], errors="coerce")
            lt = pd.to_numeric(g["lifetime_s"], errors="coerce")
            types = sorted(str(t) for t in g["experiment_type"].dropna().unique())
            rates = sorted(int(r) for r in pd.to_numeric(g["commanded_rate_param"], errors="coerce").dropna().unique())
            e = eds[(eds["bead"] == bead) & (eds["run"].isna() | (eds["run"] == run))]
            out.append(dict(session=session, processing_version=version, bead=bead, tether=tether, run=run,
                            experiment_type=types[0] if len(types) == 1 else ",".join(types), rates=rates,
                            n_cycles=int(len(g)), n_events=int(ev.sum()),
                            n_dynamic_events=int((ev & (g["experiment_type"] == "dynamic") & (lr > 0)).sum()),
                            n_lifetimes=int((ev & (g["experiment_type"] == "constant") & lt.notna()).sum()),
                            n_cal_flagged=int(g["cal_flag"].fillna("").astype(str).str.len().gt(0).sum()),
                            n_qc_flagged=int(g["qc_flags"].fillna("").astype(str).replace("nan", "").str.len().gt(0).sum()),
                            n_edits=int(len(e)), n_refits=int(sum(1 for i in e["edit_id"] if int(i) in refits))))
    return out


# ============================================================================ the 9NT DFS files
NINE_NT_DOC = dict(
    description="Dynamic force spectroscopy of the 9NT dynamic rupture events: most probable force F* from a MATLAB-ksdensity-style Gaussian KDE, Bell-Evans fit, and lifetime transform. Same algorithm as the page (scripts/dfs_analysis.py).",
    events_used="dynamic cycles with a detected event, extension jump >= 20 nm, positive measured loading rate, grouped by the assigned pulling rate",
    kde="Gaussian, unbounded; bandwidth = MAD(x)/0.6745*(4/(3n))^(1/5) (range if MAD is 0); density on 100 points from min-3h to max+3h; peak refined on a 4001-point grid; error on F* = bandwidth",
    model="F* = f_beta*ln(r/(koff*f_beta)); f_beta = kBT/x_beta; kBT = 4.11 pN nm (about 298 K, assumed); weighted least squares, sigma = bandwidth, absolute_sigma=True; parameters fitted as (f_beta, ln koff)",
    lifetime_transform="tau(F_i) = (dF/r) * sum_{j>=i} n_j / n_i over nonempty bins [k dF,(k+1) dF), bin centre F_i, r = nominal (median) loading rate of the group; Bell prediction tau(F) = exp(-F/f_beta)/koff",
)


def _nine_nt_params(sel: Selection) -> dict:
    return dict(dF=sel.bin_width_pn, min_dz=sel.min_dz_nm, min_n=sel.min_n_fit, weighted=sel.weighted_fit,
                exclude_cal_flagged=not sel.include_cal_flagged)


def nine_nt_dfs_files(default: AnalysisResult, excluding_cal: AnalysisResult, unweighted: AnalysisResult) -> dict[str, Any]:
    """The three files ``make_rupture_viewer.py`` writes (``dfs_summary``, ``dfs_lifetime_transform`` as bytes, and the
    ``dfs_fit`` document as a dict), from three results: the default selection, the same with calibration-flagged rows
    excluded, and the same unweighted. The document has no ``constant_force_runs`` block: that was the old script's
    censored MLE, which this library does not compute (survived holds have no lifetime)."""

    def jc(v):
        if isinstance(v, (np.floating, float)):
            return float(v) if math.isfinite(v) else None
        if isinstance(v, np.integer):
            return int(v)
        if isinstance(v, np.bool_):
            return bool(v)
        return None if (isinstance(v, str) and v == "") else v

    def gclean(g):
        return {k: jc(v) if not isinstance(v, (list, np.ndarray, tuple)) else None for k, v in g.items() if not k.startswith("_")}

    def fclean(f):
        return {k: jc(v) if isinstance(v, (float, np.floating)) else v for k, v in f.items()} if f else None

    recs = []
    for scen, res in (("default filters", default), ("excluding rows with a calibration flag", excluding_cal)):
        for g in res.dfs["groups"]:
            recs.append(dict(scenario=scen, level="group", replicate="", **{k: v for k, v in g.items() if not k.startswith("_") and k not in ("used", "fstar_coarse100")},
                             used_in_fit=g["used"], fstar_100pt_grid_pn=g["fstar_coarse100"]))
        for r in res.dfs["replicates"]:
            recs.append(dict(scenario=scen, level="replicate", replicate=r["replicate"], rate=r["rate"], n=r["n"], median_lr=r["median_lr"],
                             median_F=r["median_F"], fstar=r["fstar"], bandwidth=r["bandwidth"]))
    sm = pd.DataFrame(recs).rename(columns={"median_lr": "median_loading_rate_pn_s", "lr_q1": "loading_rate_q1_pn_s", "lr_q3": "loading_rate_q3_pn_s",
                                            "median_F": "median_rupture_force_pn", "fstar": "fstar_pn", "bandwidth": "kernel_bandwidth_pn",
                                            "replicates": "replicate_names", "n_replicates": "n_replicates"})
    cols = ["scenario", "level", "rate", "replicate", "n", "n_replicates", "replicate_names", "median_loading_rate_pn_s", "loading_rate_q1_pn_s",
            "loading_rate_q3_pn_s", "median_rupture_force_pn", "fstar_pn", "kernel_bandwidth_pn", "fstar_100pt_grid_pn", "used_in_fit",
            "replicate_median_F_spread_pn", "note"]
    sm = sm.reindex(columns=cols)
    b1 = io.StringIO()
    sm.to_csv(b1, index=False, float_format="%.6g")
    lt = pd.DataFrame(default.dfs["transform"])
    lt.insert(0, "scenario", "default filters")
    lt2 = pd.DataFrame(excluding_cal.dfs["transform"])
    lt2.insert(0, "scenario", "excluding rows with a calibration flag")
    b2 = io.StringIO()
    pd.concat([lt, lt2], ignore_index=True).to_csv(b2, index=False, float_format="%.6g")
    doc = dict(**NINE_NT_DOC,
               default_filters=_nine_nt_params(default.selection), fit_default=fclean(default.dfs["fit"]),
               groups_default=[gclean(g) for g in default.dfs["groups"]],
               replicates_default=[{k: jc(v) for k, v in r.items()} for r in default.dfs["replicates"]],
               sensitivity_excluding_calibration_flagged=dict(params=_nine_nt_params(excluding_cal.selection), fit=fclean(excluding_cal.dfs["fit"]),
                                                              groups=[gclean(g) for g in excluding_cal.dfs["groups"]]),
               sensitivity_unweighted=dict(params=_nine_nt_params(unweighted.selection), fit=fclean(unweighted.dfs["fit"])))
    return {"summary": b1.getvalue().encode(), "transform": b2.getvalue().encode(), "fit": doc}
