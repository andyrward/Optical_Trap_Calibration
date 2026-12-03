"""Command line for the staged import: scan, list, preview, process, label, approve, reject, skip, commit.

Run it as ``python -m optical_trap_gui.cli --help``. Every command that changes anything works on a staging import,
and only ``commit`` writes to the master store.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .core import Database, StagingImport, list_imports
from .core import rawfiles as rf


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


def _row(it: dict) -> dict:
    return {"id": it["id"], "kind": it["kind"], "status": it["status"],
            "type": it["run_type"] or (it["suggested_type"] or "?") + ("?" if it["type_uncertain"] and not it["run_type"] else ""),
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
    for name in ("reject", "skip"):
        s = sub.add_parser(name)
        s.add_argument("import_id")
        s.add_argument("items", nargs="+")
        s.add_argument("--reason", required=True)
    s = sub.add_parser("label-type", help="Set the run type by hand.")
    s.add_argument("import_id")
    s.add_argument("item")
    s.add_argument("run_type", choices=rf.RUN_TYPES)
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
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out = (lambda obj: print(json.dumps(obj, indent=2, default=str))) if args.json else None
    try:
        if args.cmd == "scan":
            db = _db(args, create=args.create_db)
            imp = StagingImport.scan(db, args.raw_dir, args.session, import_id=args.import_id, notes=args.notes,
                                     legacy_root=args.legacy_root, legacy_cal_csv=args.legacy_cal_csv,
                                     legacy_session_value=args.legacy_session_value)
            if out:
                out({"import_id": imp.import_id, "counts": imp.counts(), "items": imp.items()})
            else:
                print(f"Staging import {imp.import_id} for session {imp.session_label}: {len(imp.items())} items, all pending.")
                print("Nothing was written to the master store.")
                print(_table([_row(i) for i in imp.items()], ["id", "kind", "status", "type", "rate", "flags"]))
            return 0
        db = _db(args)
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
                else:
                    print(f"{res['id']}: {res['status']}")
        elif args.cmd == "label-type":
            res = imp.label_run_type(args.item, args.run_type, commanded_rate=args.commanded_rate)
            print(json.dumps(res, default=str) if out else f"{res['id']}: run_type={res['run_type']}")
        elif args.cmd == "label-keys":
            res = imp.label_keys(args.item, bead=args.bead, tether=args.tether)
            print(json.dumps(res, default=str) if out else f"{res['id']}: bead={res['bead']} tether={res['tether']}")
        elif args.cmd == "commit":
            res = imp.commit(args.items or None, notes=args.notes)
            print(json.dumps(res, indent=2) if out else
                  f"Committed {len(res['committed'])} item(s) to session {res['session']}"
                  f"{', processing version ' + res['version'] if res['version'] else ''}.")
        return 0
    except (ValueError, KeyError, FileNotFoundError, FileExistsError) as exc:
        print(f"error: {exc.args[0] if isinstance(exc, KeyError) else exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
