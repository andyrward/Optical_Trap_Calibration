"""Compare two calibration versions per bead: the previous PSD fit and the noise-floor fit (issue #64). Not run in CI.

Usage:
    python tools/compare_calibration_versions.py --db <database> --out <new folder outside the database>
        [--session LABEL ...] [--before v001] [--after v002]

For every bead of the chosen sessions (all sessions by default) the script reads two stored calibration versions and
their PSD arrays; it never refits and never writes to the database. Without --before/--after it takes the newest raw-fit
version made with the previous fit ("aliased_lorentzian", also every record without a fit_model) and the newest version
made with the noise-floor fit. Beads without both are listed and skipped. It writes:

    comparison.csv, comparison.md     the before/after table (values as stored)
    fig1_psd_fits.png                 measured PSDs with both fits and the fitted noise floor
    fig2_residuals.png                log10(measured / fit) for both fits
    fig3_k_fc_sigma.png               k and fc per bead for both fits, and sigma with its standard error
    report.md                         the table and the figures with numbered captions below them
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from optical_trap_gui.core import Database  # noqa: E402
from optical_trap_gui.core.calibration import LEGACY_FIT, NOISE_FIT  # noqa: E402


def _model(rec: dict[str, Any]) -> str:
    m = rec.get("fit_model")
    return m if isinstance(m, str) and m else LEGACY_FIT


def _clean(v: Any) -> Any:
    return None if (not isinstance(v, str) and v is not None and pd.isna(v)) else v


def pairs(db: Database, sessions: Sequence[str] | None, before: str | None, after: str | None):
    """(session, bead, before record, after record, before psd, after psd) for every bead with both, plus skipped beads."""
    out, skipped = [], []
    for label in sessions or db.list_sessions():
        s = db.session(label)
        cal = s.read_calibration()
        if cal.empty:
            continue
        for bead in sorted(cal["bead"].dropna().unique()):
            rows = [{k: _clean(v) for k, v in r.items()} for r in cal[cal["bead"] == bead].sort_values("cal_version").to_dict("records")]
            if before:
                b = next((r for r in rows if r["cal_version"] == before), None)
            else:
                b = next((r for r in reversed(rows) if _model(r) == LEGACY_FIT and r.get("source") == "raw_fit"), None)
            if after:
                a = next((r for r in rows if r["cal_version"] == after), None)
            else:
                a = next((r for r in reversed(rows) if _model(r) == NOISE_FIT), None)
            if b is None or a is None or b["cal_version"] == a["cal_version"]:
                skipped.append((label, bead, [r["cal_version"] for r in rows]))
                continue
            out.append((label, bead, b, a, s.calibration_psd(bead, b["cal_version"]), s.calibration_psd(bead, a["cal_version"])))
    return out, skipped


def table(ps) -> pd.DataFrame:
    rows = []
    for label, bead, b, a, *_ in ps:
        sig, se = a.get("sigma_noise_nm"), a.get("sigma_noise_se_nm")
        rows.append({
            "session": label, "bead": bead, "before_version": b["cal_version"], "before_fit": _model(b),
            "after_version": a["cal_version"], "after_fit": _model(a),
            "fc_before_hz": b["fc_clean_hz"], "fc_after_hz": a["fc_clean_hz"],
            "k_before_pn_nm": b["k_pn_nm_clean"], "k_after_pn_nm": a["k_pn_nm_clean"],
            "k_change_pct": 100 * (a["k_pn_nm_clean"] / b["k_pn_nm_clean"] - 1),
            "k_per_mw_before": b["k_per_mw_clean"], "k_per_mw_after": a["k_per_mw_clean"],
            "eq_over_psd_before": b.get("equipartition_over_psd"), "eq_over_psd_after": a.get("equipartition_over_psd"),
            "eq_over_psd_after_uncorrected": (a["k_equipartition_uncorrected_pn_nm"] / a["k_pn_nm_clean"]
                                              if a.get("k_equipartition_uncorrected_pn_nm") is not None else None),
            "rms_log10_before": b.get("rms_log10_clean"), "rms_log10_after": a.get("rms_log10_clean"),
            "sigma_nm": sig, "sigma_se_nm": se, "sigma_rel_se": (se / sig if sig and se is not None else None),
            "flag_before": b.get("cal_flag") or "", "flag_after": a.get("cal_flag") or "",
        })
    return pd.DataFrame(rows)


def _markdown(df: pd.DataFrame) -> str:
    cols = [("session", "Session", "{}"), ("bead", "Bead", "{}"), ("before_version", "Before", "{}"),
            ("after_version", "After", "{}"), ("fc_before_hz", "fc before (Hz)", "{:.2f}"),
            ("fc_after_hz", "fc after (Hz)", "{:.2f}"), ("k_before_pn_nm", "k before (pN/nm)", "{:.6f}"),
            ("k_after_pn_nm", "k after (pN/nm)", "{:.6f}"), ("k_change_pct", "k change (%)", "{:+.1f}"),
            ("eq_over_psd_before", "eq/PSD before", "{:.3f}"), ("eq_over_psd_after", "eq/PSD after", "{:.3f}"),
            ("rms_log10_before", "rms before", "{:.3f}"), ("rms_log10_after", "rms after", "{:.3f}"),
            ("sigma_nm", "σ (nm)", "{:.3f}"), ("sigma_se_nm", "σ se (nm)", "{:.3f}"),
            ("flag_after", "Flags after", "{}")]
    lines = ["| " + " | ".join(c[1] for c in cols) + " |", "|" + "---|" * len(cols)]
    for _, r in df.iterrows():
        cells = []
        for key, _, fmt in cols:
            v = r[key]
            cells.append("—" if v is None or (not isinstance(v, str) and pd.isna(v)) else (fmt.format(v) if v != "" else "none"))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def _grid(n: int):
    import matplotlib.pyplot as plt

    ncol = min(4, max(1, n))
    nrow = int(np.ceil(n / ncol))
    fig, axes = plt.subplots(nrow, ncol, figsize=(3.6 * ncol, 3.0 * nrow), squeeze=False)
    for ax in axes.flat[n:]:
        ax.set_visible(False)
    return fig, axes.flat


def figures(ps, out: Path) -> list[Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import NullFormatter

    paths = []
    fig, axes = _grid(len(ps))
    for ax, (label, bead, b, a, pb, pa) in zip(axes, ps):
        f = pa["freq_hz"].to_numpy()
        sel = f > 0
        win = pa["in_fit_window"].to_numpy(bool)
        ax.loglog(f[sel], pa["psd_clean"].to_numpy()[sel], ".", color="0.6", ms=3, label="measured PSD")
        ax.loglog(f[win], pa["psd_clean"].to_numpy()[win], ".", color="0.25", ms=3, label="in fit window")
        fb = pb["freq_hz"].to_numpy()
        ax.loglog(fb[fb > 0], pb["fit_clean"].to_numpy()[fb > 0], "-", color="#2471a3", lw=1.3, label=f"{b['cal_version']} previous fit")
        ax.loglog(f[sel], pa["fit_clean"].to_numpy()[sel], "-", color="#c0392b", lw=1.3, label=f"{a['cal_version']} noise-floor fit")
        if "noise_floor_clean" in pa.columns:
            ax.loglog(f[sel], pa["noise_floor_clean"].to_numpy()[sel], "--", color="#7d3c98", lw=1.0, label="fitted floor 2σ²Δt")
        ax.set_title(f"{label} {bead}", fontsize=9)
        ax.set_xlabel("frequency (Hz)", fontsize=8)
        ax.set_ylabel("PSD (nm²/Hz)", fontsize=8)
        ax.tick_params(labelsize=7)
    axes[0].legend(fontsize=6, loc="lower left")
    fig.tight_layout()
    paths.append(out / "fig1_psd_fits.png")
    fig.savefig(paths[-1], dpi=130)
    plt.close(fig)

    fig, axes = _grid(len(ps))
    for ax, (label, bead, b, a, pb, pa) in zip(axes, ps):
        for p, rec, color in ((pb, b, "#2471a3"), (pa, a, "#c0392b")):
            f = p["freq_hz"].to_numpy()
            win = p["in_fit_window"].to_numpy(bool)
            r = np.log10(p["psd_clean"].to_numpy()[win] / p["fit_clean"].to_numpy()[win])
            ax.semilogx(f[win], r, ".", color=color, ms=3,
                        label=f"{rec['cal_version']} (rms {rec['rms_log10_clean']:.3f})")
        ax.axhline(0, color="0.3", lw=0.6)
        ax.xaxis.set_minor_formatter(NullFormatter())
        ax.set_xticks([20, 50, 100, 200, 500], ["20", "50", "100", "200", "500"])
        ax.set_title(f"{label} {bead}", fontsize=9)
        ax.set_xlabel("frequency (Hz)", fontsize=8)
        ax.set_ylabel("log10(measured / fit)", fontsize=8)
        ax.tick_params(labelsize=7)
        ax.legend(fontsize=6)
    fig.tight_layout()
    paths.append(out / "fig2_residuals.png")
    fig.savefig(paths[-1], dpi=130)
    plt.close(fig)

    df = table(ps)
    names = [f"{s[5:] if len(s) == 10 else s}\n{b}" for s, b in zip(df["session"], df["bead"])]
    x = np.arange(len(df))
    fig, (a1, a2, a3) = plt.subplots(1, 3, figsize=(13.0, 4.4))
    w = 0.38
    a1.bar(x - w / 2, df["k_before_pn_nm"], w, color="#2471a3", label="previous fit")
    a1.bar(x + w / 2, df["k_after_pn_nm"], w, color="#c0392b", label="noise-floor fit")
    a1.set_ylabel("k (pN/nm)")
    a2.bar(x - w / 2, df["fc_before_hz"], w, color="#2471a3", label="previous fit")
    a2.bar(x + w / 2, df["fc_after_hz"], w, color="#c0392b", label="noise-floor fit")
    a2.set_ylabel("fc (Hz)")
    flagged = df["flag_after"].str.contains("sigma", na=False).to_numpy()
    a3.errorbar(x[~flagged], df["sigma_nm"][~flagged], yerr=df["sigma_se_nm"][~flagged], fmt="o", color="#7d3c98", capsize=3,
                label="σ ± se")
    if flagged.any():
        a3.errorbar(x[flagged], df["sigma_nm"][flagged], yerr=df["sigma_se_nm"][flagged], fmt="x", color="#e67e22",
                    capsize=3, label="σ flagged")
    a3.set_ylabel("noise σ (nm)")
    a3.set_ylim(bottom=0)
    for ax in (a1, a2, a3):
        ax.set_xticks(x, names, fontsize=8, rotation=45, ha="right")
        ax.legend(fontsize=8)
    fig.tight_layout()
    paths.append(out / "fig3_k_fc_sigma.png")
    fig.savefig(paths[-1], dpi=130)
    plt.close(fig)
    return paths


def report(df: pd.DataFrame, skipped, paths: list[Path]) -> str:
    n = len(df)
    lines = ["# Calibration fits before and after the noise floor", "",
             f"This report compares {n} bead calibration(s) stored in the database: the previous aliased-Lorentzian PSD "
             "fit and the fit with a white detector-noise floor (issue #64). All numbers are read from the stored records; "
             "nothing was refitted for this report.", "",
             f"Table 1 lists the values. Figure 1 shows each measured PSD with both fits and the fitted noise floor, "
             f"Figure 2 shows the fit residuals, and Figure 3 compares k, fc and the fitted σ across beads.", "",
             "## Table 1", "", _markdown(df),
             "Table 1. Previous fit (Before) and noise-floor fit (After) per bead. k change is After/Before − 1. "
             "eq/PSD after uses kBT/(var − σ²). σ se is the standard error from the weighted fit.", ""]
    caps = [
        "Figure 1. Averaged PSD of each bead's own calibration trace (grey; dark points are inside the fit window) with "
        "the previous aliased-Lorentzian fit (blue), the aliased-Lorentzian plus noise-floor fit (red) and the fitted "
        "floor 2σ²Δt (purple, dashed).",
        "Figure 2. Residuals log10(measured / fit) inside the fit window for the previous fit (blue) and the noise-floor "
        "fit (red); the legend gives each fit's rms.",
        "Figure 3. Stiffness k (left) and corner frequency fc (middle) per bead for both fits, and the fitted noise σ "
        "with its standard error (right; an orange cross marks a σ flag).",
    ]
    for p, c in zip(paths, caps):
        lines += [f"![{c.split('.')[0]}]({p.name})", "", c, ""]
    if skipped:
        lines += ["## Skipped beads", ""] + [f"- {s} {b}: versions {', '.join(v) or 'none'} (no before/after pair)"
                                              for s, b, v in skipped] + [""]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--session", action="append")
    ap.add_argument("--before")
    ap.add_argument("--after")
    a = ap.parse_args(argv)
    db = Database.open(a.db)
    out = Path(a.out).resolve()
    if out == db.root.resolve() or db.root.resolve() in out.parents:
        print(f"Refused: the output folder {out} is inside the database {db.root}.", file=sys.stderr)
        return 2
    ps, skipped = pairs(db, a.session, a.before, a.after)
    if not ps:
        print("No bead has both a previous-fit and a noise-floor-fit calibration version.", file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)
    df = table(ps)
    df.to_csv(out / "comparison.csv", index=False)
    (out / "comparison.md").write_text(_markdown(df))
    paths = figures(ps, out)
    (out / "report.md").write_text(report(df, skipped, paths))
    print(f"Wrote {len(df)} bead(s) to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
