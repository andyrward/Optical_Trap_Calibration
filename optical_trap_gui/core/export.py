"""Export a saved analysis result (PR 10): a snapshot bundle written only to a folder the user chooses.

The bundle is drawn entirely from the saved result (:func:`~optical_trap_gui.core.analysis.load_result`) through the
PR 9 helpers :func:`~optical_trap_gui.core.analysis_figures.figure_series` and
:func:`~optical_trap_gui.core.analysis_figures.captions`. Nothing here runs an analysis, recomputes a KDE, a fit, a
transform or a lifetime, reads or copies a raw file, or writes under the database. Contents::

    <dest>/
      analysis.json                 byte copy of the result's record (selection, sources, checksums, edits, fit, ...)
      README.md                     summary citing Figures 1-4, each figure with its caption below, and the provenance
      tables/<table>.parquet        byte copies of the result's tables (their SHA-256 is in analysis.json)
      tables/<table>.csv            the same tables as CSV, full precision
      tables/fit.json               the Bell-Evans fit
      tables/figure4_left_off.csv   ruptured holds left off Figure 4 (no hold mean force), with the reason
      figures/fig1.png ... fig4.svg Figures 1-4 drawn with matplotlib from the stored series and figure options
      figures/report.pdf            summary, then each figure with its caption below
      viewer.html                   self-contained offline viewer (vendored Plotly.js inlined, no traces, no network)
"""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
import textwrap
from pathlib import Path
from typing import Any, Mapping

from . import analysis as A
from . import analysis_figures as AF

FIGURE_TITLES = {
    "fig1": "Rupture force against loading rate",
    "fig2": "Rupture-force histograms with kernel density estimates",
    "fig3": "Most probable rupture force against loading rate",
    "fig4": "Lifetime against force",
}
PALETTE = ["#1f5fa8", "#d35400", "#27ae60", "#8e44ad", "#c0392b", "#16a085", "#7f8c8d", "#b7950b", "#2c3e50", "#e84393"]
PLOTLY_FILE = Path(__file__).resolve().parent.parent / "server" / "static" / "plotly-2.35.2.min.js"
VIEWER_JS = Path(__file__).resolve().parent.parent / "server" / "static" / "viewer.js"


class ExportError(ValueError):
    """An export that cannot be written as asked (no destination, a folder that already has files, ...)."""


# ============================================================================ destination
def _check_dest(dest: str | os.PathLike | None, db_root: Path | None) -> Path:
    if dest is None or not str(dest).strip():
        raise ExportError("Choose the folder to export to; there is no default.")
    d = Path(str(dest).strip()).expanduser()
    if not d.is_absolute():
        raise ExportError(f"Give the export folder as an absolute path, not {str(dest)!r}.")
    if d.exists() and not d.is_dir():
        raise ExportError(f"{d} exists and is not a folder.")
    if d.is_dir() and any(d.iterdir()):
        raise ExportError(f"{d} already has files in it; choose a new or empty folder (an export never overwrites).")
    if db_root is not None:
        r = db_root.resolve()
        dr = d.resolve()
        if dr == r or r in dr.parents:
            raise ExportError("Choose a folder outside the database; an export never writes under the database.")
    return d


def _db_root_of(result_path: Path) -> Path | None:
    p = result_path.resolve()
    # <db>/analysis/results/<name>
    if p.parent.name == "results" and p.parent.parent.name == "analysis":
        return p.parent.parent.parent
    return None


# ============================================================================ figure options
def _opts(record: Mapping[str, Any]) -> dict:
    o = dict(record.get("figure_options") or {})
    return {"axes": o.get("axes") or {}, "colour_by": o.get("colour_by") or "group",
            "marker_size": float(o.get("marker_size") or 7), "font_size": float(o.get("font_size") or 12),
            "replicate_overlay": bool(o.get("replicate_overlay")), "show_single_event_bins": bool(o.get("show_single_event_bins"))}


def _float(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _apply_axes(ax, opts: dict, fig: str, axes_x=True, axes_y=True) -> None:
    a = (opts["axes"] or {}).get(fig) or {}
    for which, use in (("x", axes_x), ("y", axes_y)):
        if not use:
            continue
        lo, hi, lab = _float(a.get(which + "min")), _float(a.get(which + "max")), a.get(which + "label")
        if lab:
            (ax.set_xlabel if which == "x" else ax.set_ylabel)(lab)
        log = (ax.get_xscale() if which == "x" else ax.get_yscale()) == "log"
        if lo is not None and hi is not None and lo < hi and (not log or lo > 0):  # a log axis needs positive limits
            (ax.set_xlim if which == "x" else ax.set_ylim)(lo, hi)


def _colours(values) -> dict:
    u = list(dict.fromkeys(str(v) for v in values))
    return {v: PALETTE[i % len(PALETTE)] for i, v in enumerate(u)}


def _pos(vals):
    return [v for v in vals if v is not None and isinstance(v, (int, float)) and math.isfinite(v) and v > 0]


def _log_limits(vals):
    v = _pos(vals)
    if not v:
        return None
    return 10 ** (math.log10(min(v)) - 0.25), 10 ** (math.log10(max(v)) + 0.25)


# ============================================================================ matplotlib figures
def _mpl():
    import matplotlib
    matplotlib.use("Agg", force=False)
    import matplotlib.pyplot as plt
    from matplotlib import ticker
    return plt, ticker


def _log_axis(ax, which, ticker):
    axis = ax.xaxis if which == "x" else ax.yaxis
    (ax.set_xscale if which == "x" else ax.set_yscale)("log")
    axis.set_major_locator(ticker.LogLocator(base=10, numticks=12))
    axis.set_major_formatter(ticker.LogFormatterMathtext(base=10))
    axis.set_minor_locator(ticker.LogLocator(base=10, subs=tuple(range(2, 10)), numticks=12))
    axis.set_minor_formatter(ticker.NullFormatter())


def draw_figure(name: str, series: Mapping[str, Any], record: Mapping[str, Any]):
    """A matplotlib Figure for one of Figures 1-4, drawn only from the stored series and figure options."""
    plt, ticker = _mpl()
    opts = _opts(record)
    fs, ms = opts["font_size"], opts["marker_size"]
    sel = record.get("selection") or {}
    pooling = ("replicates: bead + tether" if sel.get("replicate_label") == "bead_tether"
               else "replicates: session + bead + tether") + (", named pools" if sel.get("replicate_pools") else "")
    with plt.rc_context({"font.size": fs, "svg.hashsalt": "otc-export", "axes.titlesize": fs + 1}):
        s = series[name]
        if name == "fig2":
            P = s["panels"]
            n = max(1, len(P))
            cols = 2 if n > 1 else 1
            rows = math.ceil(n / cols)
            fig, axs = plt.subplots(rows, cols, figsize=(10, 3.4 * rows + 0.6), squeeze=False)
            for i, p in enumerate(P):
                ax = axs[i // cols][i % cols]
                b = p["bars"]
                ax.bar([x["bin_centre_pn"] for x in b], [x["density_per_pn"] for x in b],
                       width=[0.95 * x["bin_width_pn"] for x in b], color="#9bb8e0", edgecolor="none")
                ax.plot(p["kde"]["force_pn"], p["kde"]["density_per_pn"], color="#1f3f6e", lw=1.8)
                if p.get("fstar") is not None:
                    ax.axvline(p["fstar"], color="#c0392b", ls="--", lw=1.2)
                bw = p.get("bandwidth")
                ax.set_title(f"group {p['group']}: n = {p['n']}, F* = {_g(p.get('fstar'))} ± {_g(bw, 3)} pN"
                             + ("" if p["used"] else " (not fitted)"), fontsize=fs - 1)
                ax.set_xlabel("rupture force (pN)")
                ax.set_ylabel("density (1/pN)")
                _apply_axes(ax, opts, "fig2")
            for j in range(len(P), rows * cols):
                axs[j // cols][j % cols].set_visible(False)
            fig.suptitle(FIGURE_TITLES["fig2"])
            fig.tight_layout()
            return fig, sum(len(p["bars"]) for p in P)
        fig, ax = plt.subplots(figsize=(8, 5.2))
        npts = 0
        if name == "fig1":
            key = opts["colour_by"] if opts["colour_by"] in ("session", "bead", "tether", "group") else "group"
            pts = s["points"]
            cm = _colours(p.get(key) for p in pts)
            for v, c in cm.items():
                sub = [p for p in pts if str(p.get(key)) == v]
                labelled = False
                for kind, mk, face in (("ok", "o", c), ("qc", "o", "none"), ("cal", "x", c)):
                    pick = [p for p in sub if (kind == "cal" and p["cal_flag"]) or (kind == "qc" and not p["cal_flag"] and p["qc_flags"])
                            or (kind == "ok" and not p["cal_flag"] and not p["qc_flags"])]
                    if not pick:
                        continue
                    kw = dict(color=c) if mk == "x" else dict(facecolors=face, edgecolors=c)
                    ax.scatter([p["loading_rate_pn_s"] for p in pick], [p["rupture_force_pn"] for p in pick], s=ms ** 2,
                               marker=mk, label=None if labelled else f"{key} {v}", **kw)
                    labelled = True
            md = s["medians"]
            ax.scatter([m["median_lr"] for m in md], [m["median_F"] for m in md], s=(ms + 5) ** 2, marker="D",
                       facecolors="none", edgecolors="black", linewidths=1.6, label="group median")
            ax.set_xlabel("measured loading rate (pN/s)")
            ax.set_ylabel("rupture force (pN)")
            ax.set_title(f"{FIGURE_TITLES['fig1']} ({pooling})")
            npts = len(pts)
            _apply_axes(ax, opts, "fig1")
        elif name == "fig3":
            G = s["groups"]
            cm = _colours(g["group"] for g in G)
            for g in G:
                c = cm[str(g["group"])]
                ax.errorbar([g["median_lr"]], [g["fstar"]], yerr=[[g["bandwidth"]], [g["bandwidth"]]],
                            xerr=[[g["median_lr"] - g["lr_q1"]], [g["lr_q3"] - g["median_lr"]]], fmt="o",
                            ms=ms + 1, color=c, mfc=c if g["used"] else "none", capsize=3,
                            label=f"group {g['group']} (n = {g['n']})" + ("" if g["used"] else ", not fitted"))
            if s.get("curve"):
                cu = s["curve"]
                ax.plot(cu["loading_rate_pn_s"], cu["force_pn"], color="black", lw=1.8, label="Bell–Evans fit")
                ax.plot(cu["loading_rate_pn_s"], cu["upper_pn"], color="black", lw=0.9, ls=":", label="±1 SE")
                ax.plot(cu["loading_rate_pn_s"], cu["lower_pn"], color="black", lw=0.9, ls=":")
            xs = [v for g in G for v in (g["lr_q1"], g["lr_q3"], g["median_lr"])]
            if opts["replicate_overlay"] and s["replicates"]:
                R = s["replicates"]
                ax.scatter([r["median_lr"] for r in R], [r["fstar"] for r in R], marker="^", s=ms ** 2, facecolors="none",
                           edgecolors=[cm.get(str(r["group"]), "#555555") for r in R], label="replicate F*")
                xs += [r["median_lr"] for r in R]
            _log_axis(ax, "x", ticker)
            lim = _log_limits(xs)
            if lim:
                ax.set_xlim(*lim)
            ax.set_xlabel("loading rate of the group (median of measured, pN/s)")
            ax.set_ylabel("F* (pN)")
            ax.set_title(FIGURE_TITLES["fig3"])
            npts = len(G)
            _apply_axes(ax, opts, "fig3")
        elif name == "fig4":
            T = [t for t in s["transform"] if opts["show_single_event_bins"] or not t["single_event_bin"]]
            cm = _colours(t["group"] for t in s["transform"])
            if s.get("curve"):
                cu = s["curve"]
                ax.plot(cu["force_pn"], cu["tau_s"], color="black", lw=1.8, label="Bell prediction")
                ax.plot(cu["force_pn"], cu["upper_s"], color="black", lw=0.9, ls=":", label="±1 SE")
                ax.plot(cu["force_pn"], cu["lower_s"], color="black", lw=0.9, ls=":")
            for g in dict.fromkeys(str(t["group"]) for t in T):
                sub = [t for t in T if str(t["group"]) == g]
                ax.scatter([t["bin_centre_pn"] for t in sub], [t["tau_s"] for t in sub], s=ms ** 2, edgecolors=cm[g],
                           facecolors=[("none" if t["single_event_bin"] else cm[g]) for t in sub],
                           label=f"transform, group {g}")
            L = s["lifetimes"]
            if L:
                ax.scatter([x["hold_mean_force_pn"] for x in L], [x["lifetime_s"] for x in L], marker="s", s=(ms + 2) ** 2,
                           color="#222222", label="constant-force lifetimes (holds that broke)")
            _log_axis(ax, "y", ticker)
            lim = _log_limits([t["tau_s"] for t in T] + [x["lifetime_s"] for x in L])
            if lim:
                ax.set_ylim(*lim)
            f = [t["bin_centre_pn"] for t in T] + [x["hold_mean_force_pn"] for x in L]
            if f:
                ax.set_xlim(0, max(f) * 1.08 + 0.5)
            ax.set_xlabel("force (pN)")
            ax.set_ylabel("lifetime (s)")
            ax.set_title(FIGURE_TITLES["fig4"])
            npts = len(T) + len(L)
            _apply_axes(ax, opts, "fig4")
        else:
            raise ExportError(f"Unknown figure {name!r}.")
        ax.legend(fontsize=fs - 3, loc="best", frameon=False)
        fig.tight_layout()
        return fig, npts


def _g(v, d=4):
    if v is None:
        return ""
    try:
        return f"{float(v):.{d}g}"
    except (TypeError, ValueError):
        return str(v)


def _save_static(fig, base: Path) -> list[Path]:
    import matplotlib

    with matplotlib.rc_context({"svg.hashsalt": "otc-export"}):  # stable SVG element ids: the same result gives the same files
        fig.savefig(base.with_suffix(".png"), dpi=200, metadata={"Software": None})
        fig.savefig(base.with_suffix(".svg"), metadata={"Date": None, "Creator": None})
    return [base.with_suffix(".png"), base.with_suffix(".svg")]


def _wrap(text: str, width: int) -> str:
    return "\n".join(textwrap.fill(p, width) for p in text.split("\n"))


def _write_pdf(path: Path, series, caps, record, provenance: list[str]) -> None:
    plt, _ = _mpl()
    from matplotlib.backends.backend_pdf import PdfPages

    with PdfPages(path, metadata={"Creator": None, "Producer": None, "CreationDate": None, "Title": "Analysis export"}) as pdf:
        page = plt.figure(figsize=(8.5, 11))
        page.text(0.08, 0.95, "Analysis export", fontsize=16, weight="bold", va="top")
        page.text(0.08, 0.91, _wrap(caps["summary"], 92), fontsize=10, va="top")
        page.text(0.08, 0.66, "Provenance", fontsize=12, weight="bold", va="top")
        page.text(0.08, 0.63, _wrap("\n".join(provenance), 100), fontsize=8, va="top", family="DejaVu Sans")
        pdf.savefig(page)
        plt.close(page)
        for f in AF.FIGURES:
            fig, _ = draw_figure(f, series, record)
            w, h = fig.get_size_inches()
            cap = _wrap(caps[f], 110)
            lines = cap.count("\n") + 1
            extra = 0.16 * lines + 0.4
            fig.set_size_inches(w, h + extra)
            fig.subplots_adjust(bottom=(extra) / (h + extra) + 0.08 * h / (h + extra))
            fig.text(0.05, (extra - 0.15) / (h + extra), cap, fontsize=8, va="top", ha="left")  # caption below the figure
            pdf.savefig(fig)
            plt.close(fig)


# ============================================================================ README and provenance
def provenance_lines(record: Mapping[str, Any], result_name: str) -> list[str]:
    sel = record.get("selection") or {}
    src = record.get("sources") or {}
    out = [f"This export is a snapshot of the saved analysis result {result_name}, created {record.get('created')} (UTC)."]
    for s, v in src.items():
        out.append(f"Session {s} was read at processing version {v.get('processing_version')} "
                   f"(rupture_table SHA-256 {(v.get('tables') or {}).get('rupture_table')}, source {v.get('processing_source')}).")
    out.append(f"Experiment types: {', '.join(sel.get('experiment_types') or [])}. "
               f"Calibration-flagged rows were {'included' if sel.get('include_cal_flagged') else 'excluded'}, and "
               f"QC-flagged rows were {'included' if sel.get('include_qc_flagged') else 'excluded'}.")
    out.append(f"Pooling: {AF._pooling(sel)}.")
    out.append(f"{record.get('n_rows_selected')} rows were selected. Each bead used only its own calibration; flags are "
               f"carried with the rows and are not replaced.")
    eds = record.get("edits") or []
    if eds:
        out.append(f"{len(eds)} edit(s) were in effect: " + "; ".join(
            f"edit {e.get('edit_id')} ({e.get('session')} {e.get('action')}): {e.get('effect')}" for e in eds) + ".")
    else:
        out.append("No edits were in effect.")
    cv = record.get("code_version") or {}
    out.append(f"Code version: package {cv.get('package')}, git {cv.get('git')}.")
    out.append("Raw instrument files and force-extension traces are not included; they stay referenced by path and "
               "SHA-256 in the database's raw manifest and processing versions.")
    return out


def _readme(record, caps, series, result_name, prov, tables: list[str]) -> str:
    L = [f"# Analysis export: {result_name}", "", caps["summary"], ""]
    for i, f in enumerate(AF.FIGURES, 1):
        L += [f"## Figure {i}", "", f"![Figure {i}](figures/{f}.png)", "", caps[f], ""]
    L += ["## Provenance", ""] + [p for p in prov] + [""]
    f4 = series["fig4"]
    if f4["n_left_off"]:
        L += [f"Figure 4 leaves off {f4['n_left_off']} of the {f4['n_lifetimes']} ruptured holds because they have no hold "
              "mean force; they are listed in `tables/constant_lifetimes.csv` and in `tables/figure4_left_off.csv`.", ""]
    L += ["## Files", "",
          "- `analysis.json`: the saved result's record (selection, sources, table checksums, edits, fit, figure options). "
          "Any figure here can be written again from it and the tables.",
          "- `tables/`: " + ", ".join(f"`{t}`" for t in tables) + " as CSV and Parquet (the Parquet files are byte copies of "
          "the result's tables, whose SHA-256 is recorded in `analysis.json`), and `fit.json`.",
          "- `figures/`: Figures 1–4 as PNG and SVG, and `report.pdf` (summary, then each figure with its caption below).",
          "- `viewer.html`: an offline viewer of the same figures, tables, captions and provenance.", ""]
    return "\n".join(L)


# ============================================================================ viewer
def _safe_json(obj) -> str:
    s = json.dumps(A._jsonable(obj), allow_nan=False, default=str, ensure_ascii=False)
    return s.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def viewer_html(record, series, caps, tables_json: dict, prov: list[str], result_name: str) -> str:
    plotly = PLOTLY_FILE.read_text(encoding="utf-8")
    js = VIEWER_JS.read_text(encoding="utf-8")
    left = {(x["session"], x["bead"], x["run"], x["cycle"]) for x in series["fig4"]["left_off"]}
    const = [dict(r, on_figure_4=("no: no hold mean force" if (r.get("session"), r.get("bead"), r.get("run"), r.get("cycle")) in left
                                  else "yes")) for r in tables_json.get("constant_lifetimes", [])]
    data = {"name": result_name, "record": {k: record.get(k) for k in ("created", "selection", "sources", "edits", "fit",
                                                                         "figure_options", "code_version", "n_rows_selected",
                                                                         "table_sha256")},
            "series": series, "captions": caps, "provenance": prov,
            "tables": {**{k: v for k, v in tables_json.items() if k != "constant_lifetimes"}, "constant_lifetimes": const}}
    esc = lambda t: (t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))  # noqa: E731
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Analysis export: {esc(result_name)}</title>
<style>
body {{ font-family: -apple-system, "Segoe UI", Helvetica, Arial, sans-serif; margin: 0 auto; max-width: 1200px; padding: 16px 20px; color: #1b1f24; }}
h1 {{ font-size: 22px; }} h2 {{ font-size: 17px; margin-top: 28px; }} h3 {{ font-size: 15px; margin: 6px 0; }}
.note {{ background: #fff8e1; border: 1px solid #f0e0a0; padding: 8px 10px; font-size: 13px; }}
.summary {{ background: #f1f6fd; border: 1px solid #d5e3f7; padding: 10px 12px; font-size: 14px; }}
.figure {{ border: 1px solid #e3e6ea; border-radius: 6px; padding: 8px 10px; margin: 14px 0; }}
.plot {{ height: 460px; }} .plot.multi {{ height: 620px; }}
.caption {{ font-size: 13px; margin: 6px 2px 2px; }}
.axisrow {{ font-size: 12px; margin-top: 4px; }} .axisrow input {{ width: 6em; }} .axisrow input.lbl {{ width: 12em; }}
.status {{ font-size: 12px; color: #555; }} .err {{ color: #b00020; font-weight: 600; }}
.prov p {{ margin: 3px 0; font-size: 13px; }}
.tablewrap {{ overflow-x: auto; }}
table {{ border-collapse: collapse; font-size: 12px; }} th, td {{ border-bottom: 1px solid #eee; padding: 2px 6px; text-align: left; white-space: nowrap; }}
td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
details summary {{ cursor: pointer; font-weight: 600; margin: 6px 0; }}
</style>
<script>{plotly}</script>
</head><body>
<div id="view-analysis">
<h1>Analysis export: {esc(result_name)}</h1>
<p class="note">This file is a snapshot of a saved analysis result. It draws the stored figures and tables and does not
recompute anything. It contains no raw files and no force-extension traces; the database keeps those, referenced by path and SHA-256.</p>
<p id="an-summary" class="summary"></p>
<div id="an-figs"></div>
<h2>Provenance</h2><div id="prov" class="prov"></div>
<h2>Tables</h2><div id="tables"></div>
</div>
<script id="otc-export-data" type="application/json">{_safe_json(data)}</script>
<script>{js}</script>
</body></html>
"""


# ============================================================================ the export
def export_result(result_path: str | os.PathLike, dest: str | os.PathLike | None) -> dict:
    """Write the export bundle of a saved result to ``dest`` (a new or empty folder outside the database).

    Returns ``{"dest": ..., "files": [relative paths]}``. Refuses a missing destination, a folder that already has files,
    a folder under the database, and a result whose stored tables no longer match their checksums (``load_result``)."""
    rp = Path(result_path)
    if not (rp / "analysis.json").is_file():
        raise ExportError(f"{rp} is not a saved analysis result.")
    d = _check_dest(dest, _db_root_of(rp))
    rec, tabs = A.load_result(rp)  # refuses a table whose checksum changed
    series = AF.figure_series(rec, tabs)
    caps = AF.captions(rec, series)
    prov = provenance_lines(rec, rp.name)
    d.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{d.name}.", dir=d.parent))
    try:
        shutil.copyfile(rp / "analysis.json", tmp / "analysis.json")
        (tmp / "tables").mkdir()
        tables_json = {}
        for t, df in tabs.items():
            shutil.copyfile(rp / f"{t}.parquet", tmp / "tables" / f"{t}.parquet")
            df.to_csv(tmp / "tables" / f"{t}.csv", index=False, encoding="utf-8", lineterminator="\n")
            tables_json[t] = AF._records(df)
        (tmp / "tables" / "fit.json").write_text(json.dumps(A._jsonable(rec.get("fit")), indent=1, allow_nan=False) + "\n",
                                                 encoding="utf-8")
        import csv
        with open(tmp / "tables" / "figure4_left_off.csv", "w", newline="", encoding="utf-8") as fh:
            cols = ["session", "processing_version", "bead", "tether", "run", "cycle", "lifetime_s", "rupture_force_pn", "reason"]
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            for r in series["fig4"]["left_off"]:
                w.writerow({k: r.get(k) for k in cols})
        (tmp / "figures").mkdir()
        plt, _ = _mpl()
        for f in AF.FIGURES:
            fig, _n = draw_figure(f, series, rec)
            _save_static(fig, tmp / "figures" / f)
            plt.close(fig)
        _write_pdf(tmp / "figures" / "report.pdf", series, caps, rec, prov)
        (tmp / "README.md").write_text(_readme(rec, caps, series, rp.name, prov, list(tabs)), encoding="utf-8")
        (tmp / "viewer.html").write_text(viewer_html(rec, series, caps, tables_json, prov, rp.name), encoding="utf-8")
        if d.exists():
            d.rmdir()  # empty (checked above)
        tmp.rename(d)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
    return {"dest": str(d), "result": rp.name, "files": files}
