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
        f"The intended location is the Dropbox folder {INTENDED_DROPBOX_PATH!r}; use its local path on this machine."
    )
