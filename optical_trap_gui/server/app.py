"""FastAPI app: JSON routes over the store and staging library, plus one HTML page with Plotly.js (vendored).

Single user, localhost only. The routes are thin: each one calls the library function the CLI calls and returns its
result. Library errors (a missing reason, approve before preview, a changed raw file, a missing calibration) become a
JSON error with the library's own message.
"""

from __future__ import annotations

import argparse
import inspect
import math
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd
from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import __version__
from ..core import CalibrationMissing, Database, StagingError, StagingImport, list_imports
from ..core import config as cfg
from ..core.calibration import LEGACY_FIT, CalibrationSettings, settings_from_mapping
from ..core.manifest import RawFileError
from ..core.store import SCHEMA_VERSION, ProcessingVersionError

HOST = "127.0.0.1"
DEFAULT_PORT = 8000
HERE = Path(__file__).resolve().parent
PLOTLY_JS = "plotly-2.35.2.min.js"
ITEM_ACTIONS = ("preview", "process", "approve", "reject", "skip", "label-type", "label-keys")


class AppState:
    """Which database the app has open. Resolved like the CLI: explicit path, ``OTC_DB_ROOT``, then the config file."""

    def __init__(self, db_root: str | Path | None = None, config_path: str | Path | None = None,
                 local_overrides_path: str | Path | None = None):
        self.explicit = Path(db_root).expanduser() if db_root else None
        self.config_path = Path(config_path).expanduser() if config_path else None
        self.local_overrides_path = local_overrides_path

    def db_root(self) -> Path:
        return cfg.resolve_db_root(self.explicit, config_path=self.config_path)

    def db(self) -> Database:
        return Database.open(self.db_root(), local_overrides_path=self.local_overrides_path)


def _clean(v: Any) -> Any:
    """JSON-safe values (numpy scalars, NaN -> None, paths -> str)."""
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if isinstance(v, (np.bool_, bool)):
        return bool(v)
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, (np.floating, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, Path):
        return str(v)
    if v is pd.NA or v is pd.NaT:
        return None
    return v


def _frame(df: pd.DataFrame | None) -> list[dict] | None:
    return None if df is None else _clean(df.to_dict("records"))


def _psd(df: pd.DataFrame | None) -> dict | None:
    if df is None:
        return None
    return _clean({c: df[c].tolist() for c in df.columns})


def _err(exc: Exception, status: int) -> JSONResponse:
    msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
    return JSONResponse({"error": msg, "type": type(exc).__name__}, status_code=status)


def _body(body: dict | None, key: str, default: Any = None) -> Any:
    v = (body or {}).get(key, default)
    return default if v == "" and default is None else v


def _cal_settings(v: Any) -> CalibrationSettings | None:
    """Optional calibration settings for a scan, validated before anything is written (400 on a bad key or value)."""
    if v is None or v == {}:
        return None
    return settings_from_mapping(v)  # CalibrationError is a ValueError: answered with 400 by the ValueError handler


def _beads(s) -> list[str]:
    """Beads of a committed session: the first folder of each manifest path, plus beads with calibration rows."""
    beads = {str(p).split("/")[0] for p in s.manifest.get("rel_path", []) if "/" in str(p)}
    cal = s.read_calibration()
    if "bead" in cal.columns:
        beads |= {b for b in cal["bead"].dropna() if b}
    return sorted(beads)


def create_app(db_root: str | Path | None = None, *, config_path: str | Path | None = None,
               local_overrides_path: str | Path | None = None) -> FastAPI:
    state = AppState(db_root, config_path, local_overrides_path)
    kw: dict[str, Any] = {}
    if "telemetry" in inspect.signature(FastAPI).parameters:
        # A local single-user app sends no telemetry. Turning FastAPI's native OpenTelemetry hooks off also avoids an
        # incompatibility between some FastAPI and opentelemetry-api releases (seen in CI with opentelemetry-api 1.46).
        kw["telemetry"] = {"tracing": False, "metrics": False, "logs": False}
    app = FastAPI(title="Optical trap experiment database", version=__version__, **kw)
    app.state.otc = state
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))

    @app.exception_handler(cfg.DatabaseRootNotConfigured)
    async def _not_configured(_: Request, exc: Exception):
        return _err(exc, 409)

    @app.exception_handler(CalibrationMissing)
    async def _cal_missing(_: Request, exc: Exception):
        return _err(exc, 409)

    @app.exception_handler(StagingError)  # includes StagedFileChanged
    async def _staging(_: Request, exc: Exception):
        return _err(exc, 409)

    @app.exception_handler(RawFileError)  # e.g. a remap target whose files do not match the manifest
    async def _raw_file(_: Request, exc: Exception):
        return _err(exc, 409)

    @app.exception_handler(ProcessingVersionError)
    async def _version(_: Request, exc: Exception):
        return _err(exc, 409)

    @app.exception_handler(FileNotFoundError)
    async def _missing(_: Request, exc: Exception):
        return _err(exc, 404)

    @app.exception_handler(FileExistsError)
    async def _exists(_: Request, exc: Exception):
        return _err(exc, 409)

    @app.exception_handler(LookupError)  # KeyError for unknown sessions/items
    async def _lookup(_: Request, exc: Exception):
        return _err(exc, 404)

    @app.exception_handler(ValueError)
    async def _value(_: Request, exc: Exception):
        return _err(exc, 400)

    # ------------------------------------------------------------------ page
    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return templates.TemplateResponse(request, "index.html", {"version": __version__, "plotly_js": PLOTLY_JS})

    # ------------------------------------------------------------------ read-only filesystem browser
    @app.get("/api/fs/list")
    def fs_list(path: str | None = None, files: str | None = None):
        """List subfolders (and optionally CSV files) of an absolute path. Read-only: creates nothing."""
        if path is None:
            base = Path.home()
        else:
            p = Path(path).expanduser()
            if not p.is_absolute():
                raise ValueError(f"Path must be absolute: {path!r}")
            base = p.resolve()

        if not base.exists():
            raise FileNotFoundError(f"No such directory: {base}")
        if not base.is_dir():
            raise ValueError(f"Not a directory: {base}")

        try:
            entries = sorted(base.iterdir(), key=lambda e: e.name.lower())
        except PermissionError as exc:
            raise ValueError(f"Cannot read directory {base}: {exc}") from exc

        subfolders: list[dict[str, Any]] = []
        for e in entries:
            try:
                is_dir = e.is_dir()
            except OSError:
                continue
            if is_dir:
                try:
                    is_database = (e / "database.json").is_file()
                except OSError:
                    is_database = False
                subfolders.append({"name": e.name, "path": str(e),
                                   "is_database": is_database})

        parent = base.parent
        result: dict[str, Any] = {"path": str(base),
                                   "parent": str(parent) if parent != base else None,
                                   "subfolders": subfolders}

        if sys.platform == "win32":
            import string
            result["drives"] = [f"{d}:\\" for d in string.ascii_uppercase
                                 if Path(f"{d}:\\").exists()]

        if files == "csv":
            csv_files = []
            for e in entries:
                if e.suffix.lower() != ".csv":
                    continue
                try:
                    is_file = e.is_file()
                except OSError:
                    continue
                if is_file:
                    csv_files.append({"name": e.name, "path": str(e)})
            result["csv_files"] = csv_files

        return result

    # ------------------------------------------------------------------ settings and database
    @app.get("/api/status")
    def status():
        out: dict[str, Any] = {"code_version": __version__, "schema_version_supported": SCHEMA_VERSION,
                               "host": HOST, "config_path": str(state.config_path or cfg.default_config_path()),
                               "suggested_db_root": cfg.INTENDED_DB_PATH,
                               "suggested_note": "The database goes in the OTC_Database subfolder of the Dropbox "
                                                 "DNA_Calipers/Reports folder. Use that folder's local path on this "
                                                 "machine. The app never creates it without an explicit Create.",
                               "db_root": None, "configured": False, "exists": False, "schema_version": None, "error": None}
        try:
            root = state.db_root()
        except cfg.DatabaseRootNotConfigured as exc:
            out["error"] = str(exc)
            return out
        out.update(db_root=str(root), configured=True, exists=(root / "database.json").is_file())
        if out["exists"]:
            db = state.db()
            out["schema_version"] = db.schema_version
            out["sessions"] = db.list_sessions()
        return out

    @app.post("/api/settings")
    def settings(body: dict = Body(...)):
        """Set the database root for this app and, with ``save``, in the config file. Nothing is created."""
        root = _body(body, "db_root")
        if not root:
            raise ValueError("db_root is required.")
        state.explicit = Path(str(root)).expanduser()
        saved = cfg.write_db_root(state.explicit, state.config_path) if body.get("save", True) else None
        return {"db_root": str(state.explicit), "config_written": str(saved) if saved else None,
                "exists": (state.explicit / "database.json").is_file()}

    @app.post("/api/database/create")
    def create_database():
        """Create the database at the configured root. Only on an explicit request; never automatic."""
        db = Database.create(state.db_root(), local_overrides_path=state.local_overrides_path)
        return {"db_root": str(db.root), "schema_version": db.schema_version}

    @app.get("/api/sessions")
    def sessions():
        db = state.db()
        out = []
        for label in db.list_sessions():
            s = db.session(label)
            man = s.manifest
            out.append({"session": label, "raw_root": str(s.raw_root), "recorded_raw_root": str(s.recorded_raw_root),
                        "beads": _beads(s),
                        "n_files": int(len(man)), "active_version": s.active_version()})
        return out

    @app.post("/api/sessions/{session}/remap")
    def remap(session: str, body: dict = Body(...)):
        s = state.db().session(session)
        new = s.remap_raw_root(_body(body, "raw_root"), scope=body.get("scope", "local"))
        return {"session": session, "raw_root": str(new)}

    # ------------------------------------------------------------------ staging (the CLI's scan/list/.../commit)
    @app.get("/api/imports")
    def imports():
        db = state.db()
        out = []
        for iid in list_imports(db):
            imp = StagingImport(db, iid)
            out.append({"import_id": iid, "session": imp.session_label, "raw_dir": str(imp.raw_dir), "counts": imp.counts()})
        return out

    @app.post("/api/imports")
    def scan(body: dict = Body(...)):
        imp = StagingImport.scan(state.db(), _body(body, "raw_dir"), _body(body, "session"),
                                 import_id=_body(body, "import_id"), notes=body.get("notes", "") or "",
                                 legacy_root=_body(body, "legacy_root"), legacy_cal_csv=_body(body, "legacy_cal_csv"),
                                 cal_settings=_cal_settings(body.get("cal_settings")))
        return {"import_id": imp.import_id, "session": imp.session_label, "counts": imp.counts(), "items": _clean(imp.items())}

    @app.get("/api/imports/{import_id}")
    def import_detail(import_id: str):
        imp = StagingImport(state.db(), import_id)
        return {"import_id": import_id, "session": imp.session_label, "raw_dir": str(imp.raw_dir),
                "counts": imp.counts(), "items": _clean(imp.items())}

    @app.get("/api/imports/{import_id}/history")
    def history(import_id: str, item: str | None = None):
        return _clean(StagingImport(state.db(), import_id).history(item))

    @app.get("/api/imports/{import_id}/item")
    def item(import_id: str, item: str):
        imp = StagingImport(state.db(), import_id)
        out = _clean(imp.item(item))
        fig = imp.figure_path(item)
        out["has_figure"] = bool(fig and fig.is_file())
        out["changed_files"] = imp.changed_files(item)
        return out

    @app.post("/api/imports/{import_id}/items/{action}")
    def item_action(import_id: str, action: str, body: dict = Body(...)):
        if action not in ITEM_ACTIONS:
            raise LookupError(f"Unknown action {action!r}. Use one of {ITEM_ACTIONS}.")
        imp = StagingImport(state.db(), import_id)
        item_id = _body(body, "item")
        if not item_id:
            raise ValueError("item is required.")
        if action in ("reject", "skip"):
            res = getattr(imp, action)(item_id, body.get("reason", "") or "")
        elif action == "label-type":
            rate = body.get("commanded_rate")
            res = imp.label_run_type(item_id, _body(body, "run_type"), subtype=_body(body, "subtype"),
                                     commanded_rate=None if rate in (None, "") else float(rate))
        elif action == "label-keys":
            res = imp.label_keys(item_id, bead=_body(body, "bead"), tether=_body(body, "tether"))
        else:
            res = getattr(imp, action)(item_id)
        out = _clean(res)
        fig = imp.figure_path(item_id)
        out["has_figure"] = bool(fig and fig.is_file())
        return out

    @app.get("/api/imports/{import_id}/trace")
    def trace(import_id: str, item: str, max_points: int = 4000):
        return _clean(StagingImport(state.db(), import_id).raw_trace(item, max_points=max(100, min(max_points, 50000))))

    @app.get("/api/imports/{import_id}/figure")
    def staged_figure(import_id: str, item: str):
        imp = StagingImport(state.db(), import_id)
        fig = imp.figure_path(item)
        if fig is None or not fig.is_file():
            raise FileNotFoundError(f"{item!r} has no PSD-fit figure yet. Process it first.")
        return FileResponse(fig, media_type="image/png")

    @app.get("/api/imports/{import_id}/psd")
    def staged_psd(import_id: str, item: str):
        df = StagingImport(state.db(), import_id).payload_psd(item)
        if df is None:
            raise FileNotFoundError(f"{item!r} has no PSD arrays yet. Process it first.")
        return _psd(df)

    @app.post("/api/imports/{import_id}/commit")
    def commit(import_id: str, body: dict = Body(default_factory=dict)):
        imp = StagingImport(state.db(), import_id)
        return _clean(imp.commit((body or {}).get("items") or None, notes=(body or {}).get("notes", "") or ""))

    # ------------------------------------------------------------------ calibration (own calibration only)
    @app.get("/api/sessions/{session}/calibration")
    def calibration_list(session: str):
        s = state.db().session(session)
        beads = _beads(s)
        out = []
        for b in beads:
            row: dict[str, Any] = {"bead": b, "versions": s.calibration_versions(b)}
            try:
                rec = s.active_calibration(b)
            except CalibrationMissing as exc:
                row.update(active=None, missing=str(exc))
            else:
                row.update(active=rec.get("cal_version"), missing=None,
                           **{k: rec.get(k) for k in ("fc_clean_hz", "k_pn_nm_clean", "k_per_mw_clean", "cal_flag", "source")},
                           fit_model=rec.get("fit_model") or LEGACY_FIT, sigma_noise_nm=rec.get("sigma_noise_nm"))
            out.append(row)
        return _clean(out)

    @app.get("/api/sessions/{session}/calibration/{bead}")
    def calibration_detail(session: str, bead: str):
        s = state.db().session(session)
        rec = s.active_calibration(bead)  # CalibrationMissing -> 409; never another bead's record
        cal = s.read_calibration()
        hist = cal[cal["bead"] == bead]
        hist = hist.copy()
        hist["fit_model"] = hist["fit_model"].fillna(LEGACY_FIT) if "fit_model" in hist.columns else LEGACY_FIT
        if "sigma_noise_nm" not in hist.columns:
            hist["sigma_noise_nm"] = float("nan")
        keep = [c for c in ("cal_version", "committed", "source", "fit_model", "fc_clean_hz", "k_pn_nm_clean", "k_per_mw_clean",
                            "sigma_noise_nm", "power_mw", "equipartition_over_psd", "rms_log10_clean", "n_sentinel_frames",
                            "cal_flag", "file") if c in hist.columns]
        fig = s.calibration_figure(bead)
        return {"session": session, "bead": bead, "active": _clean(rec), "history": _frame(hist[keep]),
                "has_figure": bool(fig and fig.is_file()), "has_psd": s.calibration_psd(bead) is not None}

    @app.get("/api/sessions/{session}/calibration/{bead}/figure")
    def calibration_figure(session: str, bead: str, version: str | None = None):
        s = state.db().session(session)
        if version is None:
            s.active_calibration(bead)
        fig = s.calibration_figure(bead, version)
        if fig is None or not fig.is_file():
            raise FileNotFoundError(f"No PSD-fit figure for {session} {bead} {version or 'active'}.")
        return FileResponse(fig, media_type="image/png")

    @app.get("/api/sessions/{session}/calibration/{bead}/psd")
    def calibration_psd(session: str, bead: str, version: str | None = None):
        s = state.db().session(session)
        if version is None:
            s.active_calibration(bead)
        df = s.calibration_psd(bead, version)
        if df is None:
            raise FileNotFoundError(f"No PSD arrays for {session} {bead} {version or 'active'}.")
        return _psd(df)

    from .runs import register as register_runs  # trace viewer, processing screen, versions, overrides (PR 8)
    register_runs(app, state)
    from .analysis import register as register_analysis  # analysis workspace (PR 9)
    register_analysis(app, state)
    return app


# ---------------------------------------------------------------------- launcher
def open_chrome(url: str) -> None:
    """Open ``url`` in Chrome if it can be found, otherwise in the default browser."""
    try:
        if sys.platform == "darwin":
            r = subprocess.run(["open", "-a", "Google Chrome", url], capture_output=True, timeout=10)
            if r.returncode == 0:
                return
        else:
            for name in ("google-chrome", "chrome", "chromium", "chromium-browser"):
                try:
                    if webbrowser.get(name).open(url):
                        return
                except webbrowser.Error:
                    continue
    except (OSError, subprocess.SubprocessError):
        pass
    webbrowser.open(url)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="otc-gui", description="Start the experiment-database app on 127.0.0.1 and open it in Chrome.")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port on 127.0.0.1 (default {DEFAULT_PORT}).")
    p.add_argument("--db", help="Database root for this run (default: OTC_DB_ROOT or the config file).")
    p.add_argument("--config", help="Config file with db_root (default: the user config file).")
    p.add_argument("--no-browser", action="store_true", help="Do not open a browser.")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    import uvicorn

    url = f"http://{HOST}:{args.port}"
    app = create_app(args.db, config_path=args.config)
    print(f"Optical trap experiment database: {url}  (localhost only; Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(1.0, open_chrome, args=(url,)).start()
    uvicorn.run(app, host=HOST, port=args.port, log_level="info")
    return 0
