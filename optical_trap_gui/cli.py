"""Command line for the staged import (scan, list, preview, process, label, approve, reject, skip, commit), calibrations,
processed results (cycle tables and on-demand QC figures), and analyses of an explicit selection (``analysis-selection``,
``analyze``).

Run it as ``python -m optical_trap_gui.cli --help``. Every command that changes anything works on a staging import,
and only ``commit`` writes to the master store. ``cycles`` and ``qc-plot`` only read the store; ``analyze`` reads it and, with ``--save``, writes a new result
under ``<db>/analysis/results/``.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import webbrowser
from typing import Sequence

from pathlib import Path

from .core import Database, StagingError, StagingImport, list_imports
from .core import rawfiles as rf
from .core.calibration import FIT_MODELS, CalibrationSettings
from .core import processing as proc
from .core import analysis as ana


def _db(args: argparse.Namespace, *, create: bool = False) -> Database:
    kw = {"root": args.db, "config_path": args.config}
    if create:
        try:
            return Database.open(**kw)
        except Exception:
            return Database.create(**kw)
    return Database.open(**kw)


def _table(rows: list[dict], cols: Sequence[str]) -> str:
    if not rows:
        return "(none)"
    w = {c: max(len(c), *(len(str(r.get(c, "") if r.get(c) is not None else "")) for r in rows)) for c in cols}
    line = lambda r: "  ".join(str(r.get(c, "") if r.get(c) is not None else "").ljust(w[c]) for c in cols)
    return "\n".join([line({c: c for c in cols}), line({c: "-" * w[c] for c in cols})] + [line(r) for r in rows])


def _type_label(it: dict) -> str:
    if it["run_type"]:
        return it["run_type"] + (f"/{it['run_subtype']}" if it.get("run_subtype") else "")
    s = (it["suggested_type"] or "?") + (f"/{it['suggested_subtype']}" if it.get("suggested_subtype") else "")
    return s + ("?" if it["type_uncertain"] else "")


def _cal_setting(text: str) -> tuple[str, object]:
    key, _, val = text.partition("=")
    fields = {f.name: f.type for f in dataclasses.fields(CalibrationSettings)}
    if key not in fields or not _:
        raise argparse.ArgumentTypeError(f"use key=value with key one of {sorted(fields)}")
    if fields[key] in (str, "str"):
        if key == "fit_model" and val not in FIT_MODELS:
            raise argparse.ArgumentTypeError(f"fit_model must be one of {', '.join(FIT_MODELS)}")
        return key, val
    return key, (int(val) if fields[key] in (int, "int") else float(val))


def _det_setting(text: str) -> tuple[str, object]:
    key, _, val = text.partition("=")
    simple = {f.name: f.type for f in dataclasses.fields(proc.ProcessingSettings)
              if f.name not in ("det_windows", "det_min_extension_by_key", "rup_win")}
    if key not in simple or not _:
        raise argparse.ArgumentTypeError(f"use key=value with key one of {sorted(simple)}")
    if val.lower() in ("none", "off", ""):
        return key, None
    return key, (int(val) if simple[key] in (int, "int") else float(val))


def _min_ext(text: str):
    try:
        return proc.parse_min_extension_spec(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _row(it: dict) -> dict:
    return {"id": it["id"], "kind": it["kind"], "status": it["status"],
            "type": _type_label(it),
            "rate": it["commanded_rate"], "flags": len(it["flags"]), "committed": "yes" if it["committed"] else ""}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m optical_trap_gui.cli", description=__doc__)
    p.add_argument("--db", help="Database root (default: OTC_DB_ROOT or the config file).")
    p.add_argument("--config", help="Path to a config file with db_root.")
    p.add_argument("--json", action="store_true", help="Print JSON instead of text.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="List a raw folder as pending items. Nothing enters the master store.")
    s.add_argument("--raw-dir", required=True)
    s.add_argument("--session", required=True, help="Session label, for example 2026-12-02.")
    s.add_argument("--import-id")
    s.add_argument("--notes", default="")
    s.add_argument("--create-db", action="store_true", help="Create the database if it does not exist yet.")
    s.add_argument("--legacy-root", help="Folder with fe_data/ and results/ from the earlier analysis (legacy conversion).")
    s.add_argument("--legacy-cal-csv")
    s.add_argument("--legacy-session-value", help="Text in the old tables' session column (default: the session label).")
    s.add_argument("--cal-setting", action="append", type=_cal_setting, default=[], metavar="KEY=VALUE",
                   help="Override a calibration setting or flag threshold, for example max_rms_log10=0.3.")
    s.add_argument("--det-setting", action="append", type=_det_setting, default=[], metavar="KEY=VALUE",
                   help="Override a detection or loading-rate setting, for example det_drop_pn=2 or "
                        "det_min_extension_nm=3250 (the absolute extension floor is off by default).")
    s.add_argument("--det-min-extension", action="append", type=_min_ext, default=[], metavar="BEAD[:TETHER]=NM",
                   help="Per-bead or per-tether pre-event extension floor, for example Bead_3:tether2=3250. Repeatable.")

    sub.add_parser("imports", help="List the staging imports in this database.")
    for name, helptext in (("list", "List the items of an import."), ("show", "Show one import's history.")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("import_id")
        if name == "list":
            s.add_argument("--status")
    for name in ("preview", "process", "approve"):
        s = sub.add_parser(name)
        s.add_argument("import_id")
        s.add_argument("items", nargs="+")
        if name == "preview":
            s.add_argument("--plot", action="store_true", help="Write the PSD-fit PNG for calibration items and print its path.")
            s.add_argument("--plot-dir", help="Copy the PNG(s) into this folder.")
            s.add_argument("--open", action="store_true", help="Open the PNG with the system viewer or browser.")
    for name in ("reject", "skip"):
        s = sub.add_parser(name)
        s.add_argument("import_id")
        s.add_argument("items", nargs="+")
        s.add_argument("--reason", required=True)
    s = sub.add_parser("label-type", help="Set the run type by hand.")
    s.add_argument("import_id")
    s.add_argument("item")
    s.add_argument("run_type", choices=rf.RUN_TYPES + tuple(rf.RUN_TYPE_ALIASES),
                   help="Toolbox name; step_voltage, dynamic and constant are accepted as aliases.")
    s.add_argument("--subtype", choices=rf.PUPPET_SUBTYPES, help="Puppet subtype.")
    s.add_argument("--commanded-rate", type=float)
    s = sub.add_parser("label-keys", help="Set the bead or tether by hand.")
    s.add_argument("import_id")
    s.add_argument("item")
    s.add_argument("--bead")
    s.add_argument("--tether")
    s = sub.add_parser("commit", help="Write approved items to the master store.")
    s.add_argument("import_id")
    s.add_argument("items", nargs="*", help="Only these approved items (default: all approved).")
    s.add_argument("--notes", default="")
    s = sub.add_parser("calibration", help="Show a bead's active calibration (its own; there is no fallback).")
    s.add_argument("--session", required=True)
    s.add_argument("--bead", required=True)
    s.add_argument("--plot-out", help="Copy the stored PSD-fit PNG to this path.")
    s = sub.add_parser("cycles", help="Show or write a processed table (rupture table, all cycle rows, per-run summary, or constant-force lifetimes).")
    s.add_argument("--session", required=True)
    s.add_argument("--version", help="Processing version (default: the active one).")
    s.add_argument("--table", default="rupture_table", choices=("rupture_table", "cycles", "run_summary", "constant_lifetimes"))
    s.add_argument("--bead")
    s.add_argument("--run")
    s.add_argument("--out", help="Write the table to this CSV path (full precision unless --rounded).")
    s.add_argument("--rounded", action="store_true", help="Write floats with 4 significant digits, as the 9NT scripts did.")
    s = sub.add_parser("qc-plot", help="Draw QC figures for processed cycles from the stored FE trace (nothing is stored).")
    s.add_argument("--session", required=True)
    s.add_argument("--bead", required=True)
    s.add_argument("--run", required=True)
    s.add_argument("--cycle", type=int, action="append", help="Cycle number (repeatable; default: every cycle of the run).")
    s.add_argument("--version", help="Processing version (default: the active one).")
    s.add_argument("--out-dir", required=True, help="Figures are written to <out-dir>/<qc_plot path of each cycle>.")
    s = sub.add_parser("serve", help="Start the local app on 127.0.0.1 (same as the otc-gui command) and open Chrome.")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--no-browser", action="store_true")
    s = sub.add_parser("analysis-selection", help="Write the offered default selection for these sessions to a JSON file, to edit before analyze.")
    s.add_argument("--session", required=True, action="append", help="Session label (repeatable).")
    s.add_argument("--version", action="append", default=[], metavar="SESSION=VERSION",
                   help="Processing version of a session (default: its active version).")
    s.add_argument("--name", default="")
    s.add_argument("--out", required=True, help="Path of the selection JSON to write.")
    s = sub.add_parser("analyze", help="Run DFS, the lifetime transform and constant-force lifetimes on a selection JSON.")
    s.add_argument("--selection", required=True, help="Selection JSON (see analysis-selection).")
    s.add_argument("--save", action="store_true", help="Write the result to <db>/analysis/results/<time>_<name>/.")
    s.add_argument("--name", help="Result name (default: the selection's name).")
    s.add_argument("--out-dir", help="Also write every result table as CSV (full precision) to this folder.")
    s.add_argument("--nine-nt-files", metavar="DIR", help="Also write the 9NT-style dfs_summary/dfs_lifetime_transform/"
                   "dfs_fit files for this selection, its calibration-flag exclusion and its unweighted fit, to DIR.")
    s.add_argument("--tag", default="9NT", help="File tag for --nine-nt-files (default 9NT).")
    s = sub.add_parser("export", help="Export a saved analysis result (figures, report PDF, tables, offline viewer.html) "
                                      "to a new or empty folder you choose, outside the database.")
    s.add_argument("--result", required=True, help="Name of the saved result (see <db>/analysis/results/).")
    s.add_argument("--out", required=True, help="Absolute path of a new or empty folder to write the export to.")
    return p


def _analyze(db: Database, args: argparse.Namespace, out) -> None:
    sel = ana.Selection.from_dict(json.loads(Path(args.selection).read_text()))
    res = ana.analyse(db, sel)
    saved = ana.save_result(db, res, args.name) if args.save else None
    if args.out_dir:
        od = Path(args.out_dir)
        od.mkdir(parents=True, exist_ok=True)
        for name, df in res.tables().items():
            df.to_csv(od / f"{name}.csv", index=False)
        (od / "analysis.json").write_text(json.dumps(ana._jsonable(res.record()), indent=1, default=str))
    if args.nine_nt_files:
        d, e, u = (ana.analyse(db, s) for s in ana.nine_nt_selections(sel))
        f = ana.nine_nt_dfs_files(d, e, u)
        od = Path(args.nine_nt_files)
        od.mkdir(parents=True, exist_ok=True)
        (od / f"dfs_summary_{args.tag}.csv").write_bytes(f["summary"])
        (od / f"dfs_lifetime_transform_{args.tag}.csv").write_bytes(f["transform"])
        (od / f"dfs_fit_{args.tag}.json").write_text(json.dumps(f["fit"], indent=1, allow_nan=False))
    if out:
        out({**ana._jsonable(res.record()), "saved": str(saved) if saved else None})
        return
    print(f"{res.n_rows} selected rows; sessions {', '.join(f'{k} {v}' for k, v in sel.sessions.items())}")
    g = res.groups_table()
    print(_table(g.to_dict("records"), ["rate", "n", "n_replicates", "median_lr", "median_F", "fstar", "bandwidth", "used", "note"]))
    fit = res.dfs["fit"]
    if fit and not fit.get("bad"):
        print(f"Bell-Evans: f_beta = {fit['f_beta_pn']:.4g} +/- {fit['f_beta_se_pn']:.2g} pN, koff = {fit['koff_per_s']:.4g} "
              f"+/- {fit['koff_se_per_s']:.2g} /s, x_beta = {fit['x_beta_nm']:.4g} nm ({fit['n_groups']} groups)")
    else:
        print(f"Bell-Evans: {fit['bad'] if fit else 'not fitted (fewer than two groups meet the minimum n)'}")
    print(f"constant-force ruptured lifetimes: {len(res.constant)}")
    for e in res.edits:
        print(f"edit {e['edit_id']} ({e['session']} {e['action']}): {e['effect']}")
    if saved:
        print(f"saved: {saved}")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out = (lambda obj: print(json.dumps(obj, indent=2, default=str))) if args.json else None
    if args.cmd == "serve":
        from .server import main as serve_main
        return serve_main([*(["--db", args.db] if args.db else []), *(["--config", args.config] if args.config else []),
                           "--port", str(args.port), *(["--no-browser"] if args.no_browser else [])])
    try:
        if args.cmd == "scan":
            db = _db(args, create=args.create_db)
            imp = StagingImport.scan(db, args.raw_dir, args.session, import_id=args.import_id, notes=args.notes,
                                     legacy_root=args.legacy_root, legacy_cal_csv=args.legacy_cal_csv,
                                     legacy_session_value=args.legacy_session_value,
                                     cal_settings=dict(args.cal_setting) or None,
                                     processing_settings={**dict(args.det_setting),
                                                          **({"det_min_extension_by_key": dict(args.det_min_extension)}
                                                             if args.det_min_extension else {})} or None)
            if out:
                out({"import_id": imp.import_id, "counts": imp.counts(), "items": imp.items()})
            else:
                print(f"Staging import {imp.import_id} for session {imp.session_label}: {len(imp.items())} items, all pending.")
                print("Nothing was written to the master store.")
                print(_table([_row(i) for i in imp.items()], ["id", "kind", "status", "type", "rate", "flags"]))
            return 0
        db = _db(args)
        if args.cmd == "analysis-selection":
            vs = {}
            for v in args.version:
                k, _, val = v.partition("=")
                vs[k] = val
            sel = ana.default_selection(db, args.session, versions=vs, name=args.name)
            Path(args.out).write_text(json.dumps(sel.to_dict(), indent=1))
            print(json.dumps(sel.to_dict(), indent=2) if out else f"wrote {args.out}")
            return 0
        if args.cmd == "analyze":
            _analyze(db, args, out)
            return 0
        if args.cmd == "export":
            from .core import export as ex
            if args.result not in ana.list_results(db):
                raise LookupError(f"No saved result named {args.result!r}.")
            r = ex.export_result(db.root / "analysis" / "results" / args.result, args.out)
            if out:
                out(r)
            else:
                print(f"Exported {r['result']} to {r['dest']} ({len(r['files'])} files; open viewer.html to view it offline).")
                print("Nothing was written to the database, and no raw files were copied.")
            return 0
        if args.cmd == "calibration":
            sess = db.session(args.session)
            rec = sess.active_calibration(args.bead)
            fig = sess.calibration_figure(args.bead)
            if args.plot_out and fig is not None:
                import shutil
                shutil.copyfile(fig, args.plot_out)
                fig = args.plot_out
            if out:
                out({**rec, "figure_path": str(fig) if fig else None})
            else:
                print(f"{args.session} {args.bead} {rec['cal_version']}: fc = {rec.get('fc_clean_hz')} Hz, "
                      f"k = {rec.get('k_pn_nm_clean')} pN/nm, k/mW = {rec.get('k_per_mw_clean')}, "
                      f"flag = {rec.get('cal_flag') or 'none'}")
                print(f"figure: {fig or '(none)'}")
            return 0
        if args.cmd in ("cycles", "qc-plot"):
            sess = db.session(args.session)
            name = args.table if args.cmd == "cycles" else "cycles"
            df = sess.read_table(name, args.version)
            for col in ("bead", "run"):
                if getattr(args, col) and col in df.columns:
                    df = df[df[col] == getattr(args, col)]
            if args.cmd == "cycles":
                if args.out:
                    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
                    df.to_csv(args.out, index=False, float_format="%.4g" if args.rounded else None)
                    print(f"wrote {len(df)} rows to {args.out}")
                elif out:
                    out(df.to_dict(orient="records"))
                else:
                    cols = [c for c in ("session", "bead", "run", "cycle", "experiment_type", "commanded_rate_param", "event",
                                        "rupture_force_pn", "loading_rate_pn_s", "lr_r2", "cal_flag", "qc_flags",
                                        "type", "n_cycles", "n_events", "median_rupture_force_pn") if c in df.columns]
                    print(df[cols].to_string(index=False) if len(df) else "(no rows)")
                return 0
            if df.empty:
                raise LookupError(f"No processed cycles for {args.session} {args.bead} {args.run}.")
            if args.cycle:
                df = df[df["cycle"].isin(args.cycle)]
            fe = sess.read_table(proc.fe_table_name(args.bead, args.run), args.version)
            paths = proc.export_qc_plots({(args.bead, args.run): fe}, df, args.out_dir)
            print(json.dumps([str(p) for p in paths]) if out else "\n".join(str(p) for p in paths) or "(none)")
            return 0
        if args.cmd == "imports":
            ids = list_imports(db)
            print(json.dumps(ids) if out else ("\n".join(ids) or "(none)"))
            return 0
        imp = StagingImport(db, args.import_id)
        if args.cmd == "list":
            items = imp.items(args.status)
            if out:
                out({"counts": imp.counts(), "items": items})
            else:
                print(f"{imp.import_id} (session {imp.session_label}) {imp.counts()}")
                print(_table([_row(i) for i in items], ["id", "kind", "status", "type", "rate", "flags", "committed"]))
        elif args.cmd == "show":
            hist = imp.history()
            print(json.dumps(hist, indent=2) if out else _table(hist, ["time", "item", "event", "detail"]))
        elif args.cmd in ("preview", "process", "approve", "reject", "skip"):
            for item_id in args.items:
                kw = {"reason": args.reason} if args.cmd in ("reject", "skip") else {}
                res = getattr(imp, args.cmd)(item_id, **kw)
                if out:
                    out(res)
                elif args.cmd == "preview":
                    print(f"{res['id']}  kind={res['kind']}  status={res['status']}  suggested={res['suggested_type']}"
                          f"{' (UNCERTAIN)' if res['type_uncertain'] else ''}  rate={res['commanded_rate']}")
                    for f in res["flags"]:
                        print(f"  flag: {f}")
                    for k, v in (res["summary"] or {}).items():
                        print(f"  {k}: {v}")
                    if res.get("payload") and res["payload"].get("caption"):
                        print(f"  fit: {res['payload']['caption']}")
                    fig = None
                    if args.plot:
                        try:
                            dest = (Path(args.plot_dir) / f"{item_id.replace('/', '__')}_psd_fit.png") if args.plot_dir else None
                            fig = imp.plot(item_id, dest)
                        except StagingError as exc:
                            print(f"  plot: {exc}")
                    elif res.get("figure_path"):
                        fig = res["figure_path"]
                    if fig:
                        print(f"  figure: {fig}")
                        if args.open:
                            webbrowser.open(Path(fig).resolve().as_uri())
                elif args.cmd == "process":
                    print(f"{res['id']}: {res['status']}  {(res.get('payload') or {}).get('detail', '')}")
                    if (res.get("payload") or {}).get("figure"):
                        print(f"  figure: {imp.figure_path(item_id)}")
                else:
                    print(f"{res['id']}: {res['status']}")
        elif args.cmd == "label-type":
            res = imp.label_run_type(args.item, args.run_type, subtype=args.subtype, commanded_rate=args.commanded_rate)
            print(json.dumps(res, default=str) if out else f"{res['id']}: run_type={_type_label(res)}")
        elif args.cmd == "label-keys":
            res = imp.label_keys(args.item, bead=args.bead, tether=args.tether)
            print(json.dumps(res, default=str) if out else f"{res['id']}: bead={res['bead']} tether={res['tether']}")
        elif args.cmd == "commit":
            res = imp.commit(args.items or None, notes=args.notes)
            print(json.dumps(res, indent=2) if out else
                  f"Committed {len(res['committed'])} item(s) to session {res['session']}"
                  f"{', processing version ' + res['version'] if res['version'] else ''}.")
        return 0
    except (ValueError, LookupError, FileNotFoundError, FileExistsError) as exc:
        print(f"error: {exc.args[0] if isinstance(exc, KeyError) else exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
