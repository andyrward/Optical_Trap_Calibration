"""The experiment database: sessions that reference raw files, versioned processing output, and append-only edits.

Layout (see docs/gui/README.md)::

    <db_root>/
      database.json                  schema version, created time, tool version
      catalog.sqlite                 index, rebuildable from the folders below
      sessions/<session>/
        session.json                 label, date, notes, import time, raw_root (and any remap history)
        raw_manifest.csv             relative path, size, SHA-256, original absolute path (raw files are NOT copied)
        calibration/                 reserved for later releases
        processing/v001/ ...         immutable processing versions; processing/active.json names the active one
        edits/edits.parquet          append-only exclusions and overrides, each with a required reason
      analysis/                      reserved for later releases

One user is assumed. There is no locking and no support for concurrent writers.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from . import manifest as mf
from .config import default_config_path, resolve_db_root

SCHEMA_VERSION = 1
SCHEMA_META_KEY = b"otc_schema_version"
_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TABLE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*$")
_VERSION_RE = re.compile(r"^v(\d{3,})$")

INVENTORY_DTYPES = {
    "session": "object", "kind": "object", "bead": "object", "tether": "object", "run": "object",
    "run_type": "object", "commanded_rate": "float64", "dat_rel": "object", "voltage_rel": "object",
    "params_rel": "object", "run_subtype": "object", "mode_code": "Int64", "flags": "object", "import_id": "object", "committed": "object",
}

ALLOWED_EDIT_ACTIONS = (
    "exclude_run",
    "exclude_cycle",
    "exclude_event",
    "override_event_time",
    "mark_no_event",
    "mark_already_open",
    "flag_calibration",
    "undo",
)
EDIT_COLUMNS = [
    "edit_id", "session", "bead", "tether", "run", "cycle", "event_id", "action",
    "old_value", "new_value", "reason", "timestamp", "processing_version", "reverses_edit_id",
]
# keys each action needs, as the deepest key level required: bead < tether < run < cycle < event_id
_KEY_LEVELS = ["bead", "tether", "run", "cycle", "event_id"]
_ACTION_MIN_LEVEL = {
    "exclude_run": "run",
    "exclude_cycle": "cycle",
    "exclude_event": "event_id",
    "override_event_time": "event_id",
    "mark_no_event": "cycle",
    "mark_already_open": "cycle",
    "flag_calibration": "bead",
}

# migrations[n] upgrades a database from schema n to n + 1. There is only schema 1 so far.
MIGRATIONS: dict[int, Callable[[Path], None]] = {}


class CalibrationMissing(LookupError):
    """No accepted calibration for this (session, bead). There is no fallback to another bead."""


RUN_TYPE_ALIASES = {"step_voltage": ("tether_formation", None), "dynamic": ("puppet", "dynamic"),
                    "constant": ("puppet", "constant")}


def normalize_inventory_run_types(df: pd.DataFrame) -> pd.DataFrame:
    """Read PR #47 names as the toolbox names: step_voltage is tether_formation; dynamic or constant is puppet + subtype."""
    df = df.copy()
    if "run_subtype" not in df.columns:
        df["run_subtype"] = pd.Series([None] * len(df), dtype="object")
    if "run_type" not in df.columns or df.empty:
        return df
    types, subs = [], []
    for t, s in zip(df["run_type"], df["run_subtype"]):
        t = None if t is None or (not isinstance(t, str) and pd.isna(t)) else t
        s = None if s is None or (not isinstance(s, str) and pd.isna(s)) else s
        if t in RUN_TYPE_ALIASES:
            t, alias_sub = RUN_TYPE_ALIASES[t]
            s = s or alias_sub
        types.append(t)
        subs.append(s)
    df["run_type"] = pd.Series(types, index=df.index, dtype="object")
    df["run_subtype"] = pd.Series(subs, index=df.index, dtype="object")
    return df


class EditError(ValueError):
    """An edit was rejected, for example because it has no reason."""


class ProcessingVersionError(RuntimeError):
    """A processing version could not be written or found."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _check_label(label: str) -> str:
    if not isinstance(label, str) or not _LABEL_RE.match(label):
        raise ValueError(
            f"Invalid session label {label!r}. Use letters, digits, '.', '_' or '-', starting with a letter or digit."
        )
    return label


def _tool_version() -> dict[str, Any]:
    info: dict[str, Any] = {"optical_trap_gui": None, "git_commit": "unknown", "git_dirty": None}
    try:
        from optical_trap_gui import __version__

        info["optical_trap_gui"] = __version__
    except Exception:  # pragma: no cover
        pass
    try:  # reuse the existing provenance helper for the git hash
        from optical_trap_tethers import _get_git_version

        g = _get_git_version()
        info["git_commit"], info["git_dirty"] = g.get("commit", "unknown"), g.get("dirty")
    except Exception:  # pragma: no cover
        pass
    return info


def _write_json(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_parquet(df: pd.DataFrame, path: str | Path, *, extra_meta: Mapping[str, str] | None = None) -> None:
    """Write a table to Parquet with the schema version in the file metadata. The write is atomic."""
    table = pa.Table.from_pandas(df, preserve_index=False)
    meta = dict(table.schema.metadata or {})
    meta[SCHEMA_META_KEY] = str(SCHEMA_VERSION).encode()
    for k, v in (extra_meta or {}).items():
        meta[k.encode()] = str(v).encode()
    table = table.replace_schema_metadata(meta)
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    pq.write_table(table, tmp)
    os.replace(tmp, path)


def read_parquet(path: str | Path) -> pd.DataFrame:
    return pq.read_table(path).to_pandas()


def parquet_schema_version(path: str | Path) -> int | None:
    meta = pq.read_schema(path).metadata or {}
    v = meta.get(SCHEMA_META_KEY)
    return int(v) if v is not None else None


def _empty_edits() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "edit_id": pd.Series(dtype="int64"),
            "session": pd.Series(dtype="object"),
            "bead": pd.Series(dtype="object"),
            "tether": pd.Series(dtype="object"),
            "run": pd.Series(dtype="object"),
            "cycle": pd.Series(dtype="Int64"),
            "event_id": pd.Series(dtype="Int64"),
            "action": pd.Series(dtype="object"),
            "old_value": pd.Series(dtype="object"),
            "new_value": pd.Series(dtype="object"),
            "reason": pd.Series(dtype="object"),
            "timestamp": pd.Series(dtype="object"),
            "processing_version": pd.Series(dtype="object"),
            "reverses_edit_id": pd.Series(dtype="Int64"),
        }
    )[EDIT_COLUMNS]


def edit_records(df: pd.DataFrame) -> list[tuple]:
    """Edit rows as plain tuples with every missing value as None, for comparing tables across pandas versions."""
    return [tuple(None if pd.isna(v) else v for v in row) for row in df[EDIT_COLUMNS].itertuples(index=False, name=None)]


def _sha256_bytes_of_file(path: Path) -> str:
    return mf.sha256_file(path)


class Database:
    """A database folder. Use ``Database.create`` for a new one and ``Database.open`` for an existing one."""

    def __init__(self, root: Path, *, local_overrides_path: str | Path | None = None):
        self.root = Path(root)
        self.local_overrides_path = (
            Path(local_overrides_path) if local_overrides_path else default_config_path().with_name("raw_root_overrides.json")
        )

    # ------------------------------------------------------------------ create / open
    @classmethod
    def create(cls, root: str | Path | None = None, *, config_path: str | Path | None = None,
               local_overrides_path: str | Path | None = None) -> "Database":
        """Create an empty database. ``root`` is resolved from the argument, ``OTC_DB_ROOT`` or the config file."""
        path = resolve_db_root(root, config_path=config_path)
        if (path / "database.json").exists():
            raise FileExistsError(f"A database already exists at {str(path)!r}. Use Database.open.")
        path.mkdir(parents=True, exist_ok=True)
        (path / "sessions").mkdir(exist_ok=True)
        (path / "analysis").mkdir(exist_ok=True)
        _write_json(path / "database.json", {
            "kind": "optical_trap_experiment_database",
            "schema_version": SCHEMA_VERSION,
            "created": _now(),
            "tool_version": _tool_version(),
        })
        db = cls(path, local_overrides_path=local_overrides_path)
        db.rebuild_catalog()
        return db

    @classmethod
    def open(cls, root: str | Path | None = None, *, config_path: str | Path | None = None,
             local_overrides_path: str | Path | None = None) -> "Database":
        """Open an existing database. ``root`` is resolved from the argument, ``OTC_DB_ROOT`` or the config file."""
        path = resolve_db_root(root, config_path=config_path)
        meta_path = path / "database.json"
        if not meta_path.is_file():
            raise FileNotFoundError(f"No database found at {str(path)!r} (database.json is missing).")
        db = cls(path, local_overrides_path=local_overrides_path)
        db._migrate_if_needed()
        if not db.catalog_path.exists() or not db._catalog_is_current():
            db.rebuild_catalog()
        return db

    def _catalog_is_current(self) -> bool:
        """False if the catalog is unreadable or was built with an older table layout (it is then rebuilt)."""
        try:
            rows = self.catalog_query("SELECT value FROM meta WHERE key = 'catalog_layout'")
        except sqlite3.Error:
            return False
        return bool(rows) and rows[0]["value"] == self.CATALOG_LAYOUT

    # ------------------------------------------------------------------ basic properties
    @property
    def meta(self) -> dict:
        return _read_json(self.root / "database.json")

    @property
    def schema_version(self) -> int:
        return int(self.meta["schema_version"])

    @property
    def catalog_path(self) -> Path:
        return self.root / "catalog.sqlite"

    @property
    def sessions_dir(self) -> Path:
        return self.root / "sessions"

    def _migrate_if_needed(self) -> None:
        meta = self.meta
        v = int(meta["schema_version"])
        if v > SCHEMA_VERSION:
            raise RuntimeError(
                f"This database has schema version {v}, which is newer than this code supports ({SCHEMA_VERSION}). "
                "Update the software before opening it."
            )
        while v < SCHEMA_VERSION:
            if v not in MIGRATIONS:
                raise RuntimeError(f"No migration from schema {v} to {v + 1} is available.")
            MIGRATIONS[v](self.root)
            v += 1
            meta["schema_version"] = v
            _write_json(self.root / "database.json", meta)

    # ------------------------------------------------------------------ sessions
    def list_sessions(self) -> list[str]:
        if not self.sessions_dir.is_dir():
            return []
        return sorted(p.name for p in self.sessions_dir.iterdir() if (p / "session.json").is_file())

    def session(self, label: str) -> "Session":
        _check_label(label)
        if not (self.sessions_dir / label / "session.json").is_file():
            raise KeyError(f"No session {label!r} in this database.")
        return Session(self, label)

    def add_session(self, label: str, raw_root: str | Path, *, date: str = "", notes: str = "",
                    patterns: tuple[str, ...] = mf.DEFAULT_PATTERNS,
                    files: "Sequence[str] | None" = None) -> "Session":
        """Register a session that references raw files under ``raw_root``. The files are read, never copied or changed.

        By default every file matching ``patterns`` is put in the manifest. With ``files`` (relative paths under
        ``raw_root``), only those files are, which is how an approved subset is committed.
        """
        _check_label(label)
        sdir = self.sessions_dir / label
        if sdir.exists():
            raise FileExistsError(f"Session {label!r} already exists. Session folders are never overwritten.")
        raw_root = Path(raw_root)
        manifest = mf.scan_raw_root(raw_root, patterns) if files is None else mf.manifest_for_files(raw_root, files)
        sdir.mkdir(parents=True)
        for sub in ("calibration", "processing", "edits"):
            (sdir / sub).mkdir()
        mf.write_manifest(manifest, sdir / "raw_manifest.csv")
        write_parquet(_empty_edits(), sdir / "edits" / "edits.parquet")
        _write_json(sdir / "session.json", {
            "label": label,
            "date": date,
            "notes": notes,
            "imported": _now(),
            "tool_version": _tool_version(),
            "raw_root": str(raw_root.resolve()),
            "raw_root_history": [],
            "raw_patterns": list(patterns),
            "schema_version": SCHEMA_VERSION,
        })
        self.refresh_catalog(label)
        return Session(self, label)

    # ------------------------------------------------------------------ catalog
    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.catalog_path)
        con.row_factory = sqlite3.Row
        return con

    _DDL = """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE sessions (
        session TEXT PRIMARY KEY, date TEXT, notes TEXT, imported TEXT, raw_root TEXT,
        n_raw_files INTEGER, active_version TEXT);
    CREATE TABLE raw_files (
        session TEXT NOT NULL REFERENCES sessions(session), rel_path TEXT NOT NULL,
        size_bytes INTEGER, sha256 TEXT, original_abs_path TEXT, PRIMARY KEY (session, rel_path));
    CREATE TABLE processing_versions (
        session TEXT NOT NULL REFERENCES sessions(session), version TEXT NOT NULL,
        created TEXT, n_tables INTEGER, is_active INTEGER, PRIMARY KEY (session, version));
    CREATE TABLE edits (
        session TEXT NOT NULL REFERENCES sessions(session), edit_id INTEGER NOT NULL,
        bead TEXT, tether TEXT, run TEXT, cycle INTEGER, event_id INTEGER, action TEXT,
        reason TEXT, timestamp TEXT, processing_version TEXT, reverses_edit_id INTEGER,
        PRIMARY KEY (session, edit_id));
    CREATE TABLE inventory (
        session TEXT NOT NULL REFERENCES sessions(session), kind TEXT NOT NULL, bead TEXT NOT NULL,
        tether TEXT NOT NULL, run TEXT NOT NULL, run_type TEXT, run_subtype TEXT, commanded_rate REAL, dat_rel TEXT,
        flags TEXT, import_id TEXT, PRIMARY KEY (session, kind, bead, tether, run));
    CREATE TABLE calibrations (
        session TEXT NOT NULL REFERENCES sessions(session), bead TEXT NOT NULL, cal_version TEXT NOT NULL,
        cal_flag TEXT, k_per_mw REAL, fc_hz REAL, source TEXT, figure_rel TEXT, is_active INTEGER,
        PRIMARY KEY (session, bead, cal_version));
    """
    CATALOG_LAYOUT = "3"

    def rebuild_catalog(self) -> None:
        """Delete and rebuild ``catalog.sqlite`` from the session folders. Nothing else is touched."""
        if self.catalog_path.exists():
            self.catalog_path.unlink()
        con = self._connect()
        try:
            con.executescript(self._DDL)
            con.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(self.schema_version),))
            con.execute("INSERT INTO meta VALUES ('catalog_layout', ?)", (self.CATALOG_LAYOUT,))
            con.commit()
        finally:
            con.close()
        for label in self.list_sessions():
            self.refresh_catalog(label)

    def refresh_catalog(self, label: str) -> None:
        """Re-read one session's folder into the catalog. The same code path is used by ``rebuild_catalog``."""
        if not self.catalog_path.exists():
            self.rebuild_catalog()
            return
        s = Session(self, label)
        meta = s.meta
        manifest = s.manifest
        versions = s.processing_versions()
        active = s.active_version()
        edits = s.edits()
        con = self._connect()
        try:
            for t in ("calibrations", "inventory", "edits", "processing_versions", "raw_files", "sessions"):
                con.execute(f"DELETE FROM {t} WHERE session = ?", (label,))
            con.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
                (label, meta.get("date", ""), meta.get("notes", ""), meta.get("imported", ""),
                 meta.get("raw_root", ""), len(manifest), active),
            )
            con.executemany(
                "INSERT INTO raw_files VALUES (?,?,?,?,?)",
                [(label, r.rel_path, int(r.size_bytes), r.sha256, r.original_abs_path) for r in manifest.itertuples()],
            )
            for v in versions:
                pj = _read_json(s.processing_dir / v / "processing.json")
                con.execute(
                    "INSERT INTO processing_versions VALUES (?,?,?,?,?)",
                    (label, v, pj.get("created", ""), len(pj.get("tables", [])), int(v == active)),
                )
            def _n(x):
                return None if pd.isna(x) else int(x)
            con.executemany(
                "INSERT INTO edits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [(label, int(r.edit_id), r.bead, r.tether, r.run, _n(r.cycle), _n(r.event_id), r.action, r.reason,
                  r.timestamp, r.processing_version, _n(r.reverses_edit_id)) for r in edits.itertuples()],
            )
            inv = s.read_inventory()
            con.executemany(
                "INSERT INTO inventory VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(label, r.kind, r.bead, r.tether, r.run, r.run_type, r.run_subtype,
                  None if pd.isna(r.commanded_rate) else float(r.commanded_rate), r.dat_rel, r.flags, r.import_id)
                 for r in inv.itertuples()],
            )
            cal = s.read_calibration()
            active = {b: s.active_calibration_version(b) for b in cal["bead"].unique()}

            def _f(row, col):
                v = row.get(col)
                return None if v is None or pd.isna(v) else float(v)

            def _s(row, col):
                v = row.get(col)
                return "" if v is None or (not isinstance(v, str) and pd.isna(v)) else str(v)

            con.executemany(
                "INSERT INTO calibrations VALUES (?,?,?,?,?,?,?,?,?)",
                [(label, r["bead"], r["cal_version"], _s(r, "cal_flag"), _f(r, "k_per_mw_clean"), _f(r, "fc_clean_hz"),
                  _s(r, "source"), _s(r, "figure_rel"), int(active.get(r["bead"]) == r["cal_version"]))
                 for r in cal.to_dict("records")],
            )
            con.commit()
        finally:
            con.close()

    def catalog_digest(self) -> str:
        """A hash of every catalog row in a fixed order, used to check that a rebuild reproduces the same index."""
        con = self._connect()
        try:
            h = hashlib.sha256()
            for t in ("sessions", "raw_files", "processing_versions", "edits", "inventory", "calibrations"):
                ncols = len(con.execute(f"SELECT * FROM {t} LIMIT 0").description)
                order = ", ".join(str(i) for i in range(1, ncols + 1))
                rows = [tuple(r) for r in con.execute(f"SELECT * FROM {t} ORDER BY {order}")]
                h.update(json.dumps([t, rows], default=str).encode())
            return h.hexdigest()
        finally:
            con.close()

    def catalog_query(self, sql: str, params: tuple = ()) -> list[dict]:
        con = self._connect()
        try:
            return [dict(r) for r in con.execute(sql, params)]
        finally:
            con.close()


class Session:
    """One session folder. Raw files are referenced through ``raw_root`` and the manifest."""

    def __init__(self, db: Database, label: str):
        self.db = db
        self.label = label
        self.dir = db.sessions_dir / label
        self.processing_dir = self.dir / "processing"
        self.edits_path = self.dir / "edits" / "edits.parquet"

    # ------------------------------------------------------------------ metadata and raw files
    @property
    def meta(self) -> dict:
        return _read_json(self.dir / "session.json")

    @property
    def recorded_raw_root(self) -> Path:
        return Path(self.meta["raw_root"])

    def _local_overrides(self) -> dict[str, str]:
        p = self.db.local_overrides_path
        return _read_json(p) if p.is_file() else {}

    @property
    def raw_root(self) -> Path:
        """The raw root in use: a per-machine override if one is set for this session, else the recorded root."""
        o = self._local_overrides().get(f"{self.db.root.resolve()}::{self.label}")
        return Path(o) if o else self.recorded_raw_root

    @property
    def manifest(self) -> pd.DataFrame:
        return mf.read_manifest(self.dir / "raw_manifest.csv")

    def add_raw_files(self, rel_paths: Sequence[str]) -> int:
        """Add more referenced raw files to the manifest (append-only). Returns how many rows were added.

        A file already in the manifest with the same checksum is left alone. One that differs from its recorded
        checksum is refused, because the manifest never rewrites what it recorded.
        """
        current = self.manifest
        new = mf.manifest_for_files(self.raw_root, rel_paths)
        have = current.set_index("rel_path")["sha256"].to_dict()
        rows = []
        for r in new.itertuples():
            if r.rel_path in have:
                if have[r.rel_path] != r.sha256:
                    raise mf.RawFileMismatch(
                        f"{r.rel_path!r} is already in the manifest with a different checksum. "
                        "The manifest is not rewritten."
                    )
                continue
            rows.append(r._asdict())
        if rows:
            add = pd.DataFrame(rows).drop(columns=["Index"], errors="ignore")[mf.MANIFEST_COLUMNS]
            mf.write_manifest(pd.concat([current, add], ignore_index=True).sort_values("rel_path").reset_index(drop=True),
                              self.dir / "raw_manifest.csv")
            self.db.refresh_catalog(self.label)
        return len(rows)

    # ------------------------------------------------------------------ inventory and calibration records
    @property
    def inventory_path(self) -> Path:
        return self.dir / "inventory.parquet"

    @property
    def calibration_path(self) -> Path:
        return self.dir / "calibration" / "calibration.parquet"

    def read_inventory(self) -> pd.DataFrame:
        """Committed runs and calibration files, one row per (session, kind, bead, tether, run)."""
        if not self.inventory_path.is_file():
            return pd.DataFrame({c: pd.Series(dtype=d) for c, d in INVENTORY_DTYPES.items()})
        return normalize_inventory_run_types(read_parquet(self.inventory_path))

    def read_calibration(self) -> pd.DataFrame:
        """Read all immutable calibration records, including per-bead versioned rows (`cal_version`)."""
        if not self.calibration_path.is_file():
            return pd.DataFrame({"session": pd.Series(dtype="object"), "bead": pd.Series(dtype="object"),
                                 "cal_version": pd.Series(dtype="object"), "cal_flag": pd.Series(dtype="object")})
        df = read_parquet(self.calibration_path)
        if "cal_version" not in df.columns:  # rows written by PR #47 are the first version of their bead
            df.insert(2, "cal_version", "v001")
        df["cal_version"] = df["cal_version"].fillna("v001").astype(str)
        return df

    def calibration_versions(self, bead: str) -> list[str]:
        cal = self.read_calibration()
        return sorted(cal.loc[cal["bead"] == bead, "cal_version"].tolist())

    def active_calibration_version(self, bead: str) -> str | None:
        """The newest committed version of this bead's calibration (versions are only ever added)."""
        v = self.calibration_versions(bead)
        return v[-1] if v else None

    def active_calibration(self, bead: str) -> dict[str, Any]:
        """This bead's own active calibration record. There is no fallback to another bead or session."""
        v = self.active_calibration_version(bead)
        if v is None:
            have = sorted(self.read_calibration()["bead"].unique())
            raise CalibrationMissing(
                f"No accepted calibration for {self.label} {bead}. Calibrations are never borrowed from another bead "
                f"(this session has: {', '.join(have) or 'none'}). Calibrate and approve {bead}'s own file first.")
        cal = self.read_calibration()
        row = cal[(cal["bead"] == bead) & (cal["cal_version"] == v)].iloc[0].to_dict()
        return {k: (None if (not isinstance(x, str) and pd.isna(x)) else x) for k, x in row.items()}

    def add_calibration_version(self, record: Mapping[str, Any], *, figure: str | Path | None = None,
                                psd: pd.DataFrame | None = None) -> str:
        """Append a new calibration version for ``record['bead']`` with its PSD-fit PNG and PSD arrays.

        Earlier versions, figures and arrays are never changed. Returns the new version label.
        """
        bead = record.get("bead")
        if not bead:
            raise ValueError("A calibration record needs a bead.")
        if record.get("session", self.label) != self.label:
            raise ValueError(f"Calibration rows for a session other than {self.label!r} are refused.")
        existing = self.calibration_versions(bead)
        n = (int(_VERSION_RE.match(existing[-1]).group(1)) + 1) if existing else 1
        version = f"v{n:03d}"
        row = dict(record)
        row["session"] = self.label
        row["cal_version"] = version
        cdir = self.dir / "calibration"
        if figure is not None:
            dest = cdir / "figures" / f"{bead}_{version}.png"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                raise FileExistsError(f"{dest} already exists; calibration figures are never overwritten.")
            shutil.copyfile(figure, dest)
            os.chmod(dest, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            row["figure_rel"] = dest.relative_to(self.dir).as_posix()
            row["figure_sha256"] = _sha256_bytes_of_file(dest)
        if psd is not None:
            dest = cdir / "psd" / f"{bead}_{version}.parquet"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                raise FileExistsError(f"{dest} already exists; calibration arrays are never overwritten.")
            write_parquet(psd, dest)
            os.chmod(dest, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            row["psd_rel"] = dest.relative_to(self.dir).as_posix()
        row["committed"] = _now()
        cur = self.read_calibration() if self.calibration_path.is_file() else None
        new = pd.DataFrame([row])
        df = new if cur is None else pd.concat([cur, new], ignore_index=True)
        if df.duplicated(["bead", "cal_version"]).any():
            raise ValueError(f"Calibration {bead} {version} already exists.")
        cdir.mkdir(parents=True, exist_ok=True)
        write_parquet(df, self.calibration_path)
        self.db.refresh_catalog(self.label)
        return version

    def calibration_figure(self, bead: str, version: str | None = None) -> Path | None:
        """Absolute path of a calibration version's PSD-fit PNG (the active version by default), or None."""
        version = version or self.active_calibration_version(bead)
        cal = self.read_calibration()
        rows = cal[(cal["bead"] == bead) & (cal["cal_version"] == version)]
        if rows.empty or "figure_rel" not in rows.columns:
            return None
        rel = rows.iloc[0]["figure_rel"]
        return None if not isinstance(rel, str) or not rel else self.dir / rel

    def calibration_psd(self, bead: str, version: str | None = None) -> pd.DataFrame | None:
        """The PSD arrays (frequency, averaged PSD, fit, fit window) behind a calibration version's figure, or None."""
        version = version or self.active_calibration_version(bead)
        cal = self.read_calibration()
        rows = cal[(cal["bead"] == bead) & (cal["cal_version"] == version)]
        if rows.empty or "psd_rel" not in rows.columns:
            return None
        rel = rows.iloc[0]["psd_rel"]
        return None if not isinstance(rel, str) or not rel else read_parquet(self.dir / rel)

    def _append_keyed(self, path: Path, df: pd.DataFrame, keys: list[str], what: str) -> int:
        df = df.copy()
        if "session" in df.columns and not (df["session"] == self.label).all():
            raise ValueError(f"{what} rows for a session other than {self.label!r} are refused.")
        if "session" not in df.columns:
            df.insert(0, "session", self.label)
        if df.duplicated(keys).any():
            raise ValueError(f"Duplicate {what} keys {keys} in the rows to add.")
        if path.is_file():
            cur = read_parquet(path)
            clash = cur.merge(df[keys], on=keys, how="inner")
            if len(clash):
                raise ValueError(f"{what} already recorded for {clash[keys].iloc[0].to_dict()}; records are not overwritten.")
            df = pd.concat([cur, df], ignore_index=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_parquet(df, path)
        self.db.refresh_catalog(self.label)
        return len(df)

    def append_inventory(self, rows: pd.DataFrame) -> None:
        rows = rows.copy()
        for c, d in INVENTORY_DTYPES.items():
            if c not in rows.columns and c != "session":
                rows[c] = pd.Series([None] * len(rows), dtype=d)
        for c in ("bead", "tether", "run", "kind"):
            rows[c] = rows[c].fillna("").astype(str)
        rows = rows[[c for c in INVENTORY_DTYPES if c in rows.columns]]
        self._append_keyed(self.inventory_path, rows, ["kind", "bead", "tether", "run"], "inventory")

    def append_calibration(self, rows: pd.DataFrame) -> list[str]:
        """Append calibration rows as new versions (one per bead). Nothing already recorded is changed."""
        if "bead" not in rows.columns:
            raise ValueError("Calibration records need a 'bead' column.")
        if rows["bead"].duplicated().any():
            raise ValueError("Duplicate bead in the calibration rows to add; add one version per bead at a time.")
        out = []
        for rec in rows.to_dict("records"):
            rec.setdefault("cal_flag", "")
            rec = {k: ("" if k == "cal_flag" and (v is None or (not isinstance(v, str) and pd.isna(v))) else v)
                   for k, v in rec.items()}
            out.append(self.add_calibration_version(rec))
        return out

    def verify_raw(self, *, verify_hash: bool = True) -> pd.DataFrame:
        """Return the manifest with a ``status`` column: ok, missing, size_mismatch or hash_mismatch."""
        return mf.verify_manifest(self.raw_root, self.manifest, verify_hash=verify_hash)

    def resolve_raw(self, rel_path: str, *, verify_hash: bool = True) -> Path:
        """Return the path of a referenced raw file, or raise if it is missing or has changed. Nothing is copied."""
        return mf.resolve_raw_file(self.raw_root, self.manifest, rel_path, verify_hash=verify_hash)

    def remap_raw_root(self, new_root: str | Path, *, scope: str = "local", verify_hash: bool = True) -> Path:
        """Point the session at a moved copy of its raw files. Relative paths are unchanged and are checked first.

        ``scope="local"`` stores the new root only on this machine (the database folder may sync between machines
        whose raw folders sit at different paths). ``scope="session"`` rewrites the recorded root in ``session.json``
        and keeps the old value in ``raw_root_history``. In both cases every manifest file must be found and match
        its checksum under the new root, or the remap is refused and nothing changes.
        """
        if scope not in ("local", "session"):
            raise ValueError("scope must be 'local' or 'session'")
        new_root = Path(new_root)
        report = mf.verify_manifest(new_root, self.manifest, verify_hash=verify_hash)
        bad = report[report["status"] != "ok"]
        if not bad.empty:
            first = bad.iloc[0]
            raise mf.RawFileError(
                f"Cannot remap to {str(new_root)!r}: {len(bad)} manifest file(s) are not found unchanged "
                f"(first: {first['rel_path']!r}, {first['status']})."
            )
        if scope == "local":
            p = self.db.local_overrides_path
            p.parent.mkdir(parents=True, exist_ok=True)
            data = _read_json(p) if p.is_file() else {}
            data[f"{self.db.root.resolve()}::{self.label}"] = str(new_root.resolve())
            _write_json(p, data)
        else:
            meta = self.meta
            meta["raw_root_history"].append({"from": meta["raw_root"], "to": str(new_root.resolve()), "at": _now()})
            meta["raw_root"] = str(new_root.resolve())
            _write_json(self.dir / "session.json", meta)
            self.db.refresh_catalog(self.label)
        return self.raw_root

    # ------------------------------------------------------------------ processing versions
    def processing_versions(self) -> list[str]:
        if not self.processing_dir.is_dir():
            return []
        names = [p.name for p in self.processing_dir.iterdir() if p.is_dir() and _VERSION_RE.match(p.name)]
        return sorted(names, key=lambda n: int(_VERSION_RE.match(n).group(1)))

    def active_version(self) -> str | None:
        p = self.processing_dir / "active.json"
        return _read_json(p).get("version") if p.is_file() else None

    def set_active_version(self, version: str) -> None:
        if version not in self.processing_versions():
            raise ProcessingVersionError(f"Session {self.label!r} has no processing version {version!r}.")
        _write_json(self.processing_dir / "active.json", {"version": version, "set": _now()})
        self.db.refresh_catalog(self.label)

    def new_processing_version(self, parameters: Mapping[str, Any], tables: Mapping[str, pd.DataFrame], *,
                               activate: bool = True, notes: str = "") -> str:
        """Write a new immutable processing version (``v001``, ``v002``, ...). Earlier versions are never touched.

        ``tables`` maps a name (for example ``cycles`` or ``fe/Bead_2_tether1_ppt_100``) to a DataFrame. Every table gets
        a ``session`` column, and a table that already has one must carry only this session's label.
        """
        for name in tables:
            if not _TABLE_RE.match(name) or ".." in name:
                raise ProcessingVersionError(f"Invalid table name {name!r}.")
        prepared: dict[str, pd.DataFrame] = {}
        for name, df in tables.items():
            df = df.copy()
            if "session" in df.columns:
                if not (df["session"] == self.label).all():
                    raise ProcessingVersionError(
                        f"Table {name!r} has rows for a session other than {self.label!r}. Sessions are never mixed in one version."
                    )
            else:
                df.insert(0, "session", self.label)
            prepared[name] = df
        existing = self.processing_versions()
        n = (int(_VERSION_RE.match(existing[-1]).group(1)) + 1) if existing else 1
        version = f"v{n:03d}"
        vdir = self.processing_dir / version
        active_path = self.processing_dir / "active.json"
        active_before = active_path.read_bytes() if active_path.exists() else None
        vdir.mkdir(parents=True, exist_ok=False)  # never overwrites an existing version
        try:
            written = []
            for name, df in prepared.items():
                path = vdir / f"{name}.parquet"
                path.parent.mkdir(parents=True, exist_ok=True)
                write_parquet(df, path)
                os.chmod(path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
                written.append({"name": name, "rows": int(len(df)), "sha256": _sha256_bytes_of_file(path)})
            _write_json(vdir / "processing.json", {
                "version": version,
                "session": self.label,
                "created": _now(),
                "parameters": dict(parameters),
                "notes": notes,
                "code": _tool_version(),
                "schema_version": SCHEMA_VERSION,
                "raw_manifest_sha256": _sha256_bytes_of_file(self.dir / "raw_manifest.csv"),
                "tables": written,
            })
            os.chmod(vdir / "processing.json", stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            if activate:
                _write_json(self.processing_dir / "active.json", {"version": version, "set": _now()})
            self.db.refresh_catalog(self.label)
        except Exception:
            shutil.rmtree(vdir, ignore_errors=True)
            if activate:
                if active_before is None:
                    active_path.unlink(missing_ok=True)
                else:
                    active_path.write_bytes(active_before)
            active_tmp = active_path.with_suffix(active_path.suffix + ".tmp")
            active_tmp.unlink(missing_ok=True)
            try:
                self.db.refresh_catalog(self.label)
            except Exception:
                pass
            raise
        return version

    def processing_info(self, version: str | None = None) -> dict:
        version = version or self.active_version()
        if version is None or version not in self.processing_versions():
            raise ProcessingVersionError(f"Session {self.label!r} has no processing version {version!r}.")
        return _read_json(self.processing_dir / version / "processing.json")

    def read_table(self, name: str, version: str | None = None) -> pd.DataFrame:
        """Read one table from a processing version (the active one by default)."""
        info = self.processing_info(version)
        return read_parquet(self.processing_dir / info["version"] / f"{name}.parquet")

    def verify_processing_version(self, version: str) -> bool:
        """True if every table of a version still matches the checksum recorded when it was written."""
        info = self.processing_info(version)
        return all(
            _sha256_bytes_of_file(self.processing_dir / version / f"{t['name']}.parquet") == t["sha256"]
            for t in info["tables"]
        )

    # ------------------------------------------------------------------ edits
    def edits(self, *, effective_only: bool = False) -> pd.DataFrame:
        """All edits in the order they were made. With ``effective_only``, undone edits and the undo records are dropped."""
        df = read_parquet(self.edits_path)
        if effective_only and not df.empty:
            undone = set(df.loc[df["action"] == "undo", "reverses_edit_id"].dropna().astype(int))
            df = df[(df["action"] != "undo") & (~df["edit_id"].isin(undone))]
        return df.reset_index(drop=True)

    def add_edit(self, action: str, reason: str, *, bead: str | None = None, tether: str | None = None,
                 run: str | None = None, cycle: int | None = None, event_id: int | None = None,
                 old_value: Any = None, new_value: Any = None, processing_version: str | None = None,
                 reverses_edit_id: int | None = None) -> int:
        """Append one edit and return its id. A reason is required. Earlier rows are never changed or removed."""
        if action not in ALLOWED_EDIT_ACTIONS:
            raise EditError(f"Unknown edit action {action!r}. Allowed: {', '.join(ALLOWED_EDIT_ACTIONS)}.")
        if not isinstance(reason, str) or not reason.strip():
            raise EditError("An edit needs a non-empty reason.")
        keys = {"bead": bead, "tether": tether, "run": run, "cycle": cycle, "event_id": event_id}
        deepest = -1
        for i, k in enumerate(_KEY_LEVELS):
            if keys[k] is not None:
                deepest = i
        for i in range(deepest + 1):
            if keys[_KEY_LEVELS[i]] is None:
                raise EditError(f"The key {_KEY_LEVELS[deepest]!r} needs {_KEY_LEVELS[i]!r} as well.")
        if action in _ACTION_MIN_LEVEL and deepest < _KEY_LEVELS.index(_ACTION_MIN_LEVEL[action]):
            raise EditError(f"Action {action!r} needs the key down to {_ACTION_MIN_LEVEL[action]!r}.")
        if action == "undo" and reverses_edit_id is None:
            raise EditError("An undo record must say which edit it reverses.")
        if processing_version is not None and processing_version not in self.processing_versions():
            raise EditError(f"Session {self.label!r} has no processing version {processing_version!r}.")
        refit_record = None
        if action == "override_event_time":
            # The moved event is refitted by the processing library before anything is written; an invalid time
            # refuses the edit. The stored automatic tables are never changed.
            if processing_version is None:
                processing_version = self.active_version()
            new_t = new_value.get("event_time_s") if isinstance(new_value, Mapping) else new_value
            try:
                refit_record = self.compute_event_time_refit(bead, tether, run, cycle, new_t, processing_version)
            except ValueError as exc:
                raise EditError(str(exc)) from exc
        current = read_parquet(self.edits_path)
        next_id = int(current["edit_id"].max()) + 1 if len(current) else 1
        row = {
            "edit_id": next_id, "session": self.label, "bead": bead, "tether": tether, "run": run,
            "cycle": cycle, "event_id": event_id, "action": action,
            "old_value": None if old_value is None else json.dumps(old_value, sort_keys=True),
            "new_value": None if new_value is None else json.dumps(new_value, sort_keys=True),
            "reason": reason.strip(), "timestamp": _now(), "processing_version": processing_version,
            "reverses_edit_id": reverses_edit_id,
        }
        new_row = pd.DataFrame([row])[EDIT_COLUMNS].astype(current.dtypes.to_dict())
        updated = pd.concat([current, new_row], ignore_index=True)
        # append-only guard: every earlier row must be unchanged
        if edit_records(updated.iloc[: len(current)]) != edit_records(current):
            raise EditError("Internal error: appending would have changed earlier edits, so nothing was written.")
        write_parquet(updated, self.edits_path)
        if refit_record is not None:
            self._write_refit(next_id, refit_record)
        self.db.refresh_catalog(self.label)
        return next_id

    # ------------------------------------------------------------------ refits of moved event times
    @property
    def refits_dir(self) -> Path:
        return self.dir / "refits"

    def compute_event_time_refit(self, bead: str | None, tether: str | None, run: str | None, cycle: int | None,
                                 event_time_s: Any, processing_version: str | None) -> dict[str, Any]:
        """The refit record for moving one cycle's event to ``event_time_s`` in ``processing_version``.

        ``status`` is ``"ok"`` with the inputs, outputs and the automatic values it replaces, or ``"unavailable"`` with
        the reason (no processing version, a version imported rather than processed from raw, no FE table). A time
        outside the cycle's search window raises :class:`~optical_trap_gui.core.refit.RefitError`. Nothing is written.
        """
        from . import processing as proc
        from . import refit as rf

        base = {"session": self.label, "processing_version": processing_version, "bead": bead, "tether": tether,
                "run": run, "cycle": None if cycle is None else int(cycle), "requested_event_time_s": event_time_s,
                "method": rf.METHOD, "code": _tool_version(), "created": _now()}
        if processing_version is None or processing_version not in self.processing_versions():
            return {**base, "status": "unavailable", "reason": "the session has no processing version to refit"}
        info = self.processing_info(processing_version)
        settings = (info.get("parameters") or {}).get("settings")
        if not settings:
            return {**base, "status": "unavailable",
                    "reason": f"{processing_version} was imported, not processed from raw, so it has no recorded settings"}
        names = {t["name"]: t for t in info["tables"]}
        fe_name = proc.fe_table_name(bead, run) if bead and run else None
        if fe_name not in names or "cycles" not in names:
            return {**base, "status": "unavailable", "reason": f"{processing_version} has no FE table {fe_name!r} or no cycles table"}
        if cycle is None:
            raise rf.RefitError("A moved event time needs the cycle.")
        row = rf.find_cycle_row(self.read_table("cycles", processing_version), bead, tether, run, cycle)
        res = rf.refit_cycle(self.read_table(fe_name, processing_version), row, settings, event_time_s)
        calib = ((info.get("parameters") or {}).get("calibration") or {}).get(bead)
        return {**base, "status": "ok", "experiment_type": row.get("experiment_type"),
                "inputs": {**res["inputs"], "settings": settings, "fe_table": fe_name,
                           "fe_table_sha256": names[fe_name]["sha256"], "cycles_table_sha256": names["cycles"]["sha256"],
                           "calibration": calib},
                "windows": res["windows"], "outputs": res["outputs"], "automatic": rf.automatic_values(row)}

    def _write_refit(self, edit_id: int, record: Mapping[str, Any]) -> Path:
        path = self.refits_dir / f"edit_{int(edit_id)}.json"
        if path.exists():
            raise EditError(f"A refit record for edit {edit_id} already exists; refits are written once.")
        self.refits_dir.mkdir(parents=True, exist_ok=True)
        _write_json(path, {"edit_id": int(edit_id), **record})
        os.chmod(path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        return path

    def refit(self, edit_id: int) -> dict[str, Any] | None:
        """The refit record kept for an ``override_event_time`` edit, or None."""
        path = self.refits_dir / f"edit_{int(edit_id)}.json"
        return _read_json(path) if path.is_file() else None

    def effective_refits(self, processing_version: str | None = None) -> dict[int, dict[str, Any]]:
        """Refits of effective (not undone) ``override_event_time`` edits, by edit id; optionally only those made on
        ``processing_version`` with status ``ok``."""
        out = {}
        eff = self.edits(effective_only=True)
        for e in eff[eff["action"] == "override_event_time"].to_dict("records"):
            r = self.refit(int(e["edit_id"]))
            if r is None:
                continue
            if processing_version is not None and (r.get("status") != "ok" or r.get("processing_version") != processing_version):
                continue
            out[int(e["edit_id"])] = r
        return out

    def undo_edit(self, edit_id: int, reason: str) -> int:
        """Add a record that reverses an earlier edit. The earlier edit stays in the history."""
        current = self.edits()
        hit = current[(current["edit_id"] == edit_id) & (current["action"] != "undo")]
        if hit.empty:
            raise EditError(f"There is no undoable edit with id {edit_id}.")
        if (current["reverses_edit_id"] == edit_id).any():
            raise EditError(f"Edit {edit_id} has already been undone.")
        r = hit.iloc[0]
        def _opt(x):
            return None if pd.isna(x) else x
        return self.add_edit(
            "undo", reason, bead=_opt(r["bead"]), tether=_opt(r["tether"]), run=_opt(r["run"]),
            cycle=None if pd.isna(r["cycle"]) else int(r["cycle"]),
            event_id=None if pd.isna(r["event_id"]) else int(r["event_id"]),
            processing_version=_opt(r["processing_version"]), reverses_edit_id=int(edit_id),
        )
