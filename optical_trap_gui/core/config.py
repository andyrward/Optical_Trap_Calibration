"""Where the master database lives.

The location is a setting and is never hard-coded. It is resolved in this order:

1. an explicit argument,
2. the ``OTC_DB_ROOT`` environment variable,
3. a config file with the key ``db_root`` (TOML).

The config file is ``$OTC_GUI_CONFIG`` if that variable is set, otherwise ``config.toml`` in the user config directory
(``$XDG_CONFIG_HOME/optical_trap_gui`` or ``~/.config/optical_trap_gui`` on Linux and macOS, ``%APPDATA%\\optical_trap_gui``
on Windows).

The intended location is the Dropbox shared folder "Reports" (Dropbox path
``/Andrew Ward/Wyss_Lab_Notebook_Andy/Project_Datasets/DNA_Calipers/Reports``). Its local path differs between machines,
so each machine sets ``OTC_DB_ROOT`` (or ``db_root``) to its own local path for that folder. This module never reads or
writes Dropbox itself. It only returns a local path.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

DB_ROOT_ENV_VAR = "OTC_DB_ROOT"
CONFIG_ENV_VAR = "OTC_GUI_CONFIG"
CONFIG_DB_ROOT_KEY = "db_root"
INTENDED_DROPBOX_PATH = "/Andrew Ward/Wyss_Lab_Notebook_Andy/Project_Datasets/DNA_Calipers/Reports"
# Confirmed by Andrew on 2026-12-04: the database is the OTC_Database subfolder of that Reports folder. This is only a
# suggestion shown to the user; the local path still has to be set per machine, and nothing here creates it.
INTENDED_DB_SUBFOLDER = "OTC_Database"
INTENDED_DB_PATH = f"{INTENDED_DROPBOX_PATH}/{INTENDED_DB_SUBFOLDER}"


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    raise ValueError(f"Only plain strings, numbers and booleans can be written to the config file, not {type(v).__name__}.")


def write_db_root(db_root: str | Path, config_path: str | Path | None = None) -> Path:
    """Set ``db_root`` in the config file that :func:`resolve_db_root` reads, keeping any other plain keys.

    Only the config file is written. The database folder itself is not created or touched.
    """
    p = Path(config_path).expanduser() if config_path else default_config_path()
    cfg = read_config(p)
    cfg[CONFIG_DB_ROOT_KEY] = str(Path(db_root).expanduser())
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    lines = []
    for k, v in cfg.items():
        try:
            lines.append(f"{k} = {_toml_value(v)}\n")
        except ValueError as exc:
            raise ValueError(f"Cannot serialize config key {k!r}: {exc}") from exc
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(p)
    return p


class DatabaseRootNotConfigured(RuntimeError):
    """Raised when no database root is given by an argument, the environment, or the config file."""


def default_config_path() -> Path:
    override = os.environ.get(CONFIG_ENV_VAR)
    if override:
        return Path(override).expanduser()
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "optical_trap_gui" / "config.toml"


def read_config(path: str | Path | None = None) -> dict:
    p = Path(path).expanduser() if path else default_config_path()
    if not p.is_file():
        return {}
    with open(p, "rb") as f:
        return tomllib.load(f)


def resolve_db_root(explicit: str | Path | None = None, *, config_path: str | Path | None = None) -> Path:
    """Return the database root folder from an argument, ``OTC_DB_ROOT``, or the config file, in that order."""
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get(DB_ROOT_ENV_VAR)
    if env:
        return Path(env).expanduser()
    cfg = read_config(config_path)
    value = cfg.get(CONFIG_DB_ROOT_KEY)
    if value:
        return Path(str(value)).expanduser()
    raise DatabaseRootNotConfigured(
        "No database root is configured. Pass a path explicitly, set the "
        f"{DB_ROOT_ENV_VAR} environment variable, or set {CONFIG_DB_ROOT_KEY!r} in the config file "
        f"({Path(config_path).expanduser() if config_path else default_config_path()}). "
        f"The intended location is the {INTENDED_DB_SUBFOLDER!r} subfolder of the Dropbox folder {INTENDED_DROPBOX_PATH!r}; "
        "use its local path on this machine."
    )
