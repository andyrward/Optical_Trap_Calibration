# Optical-trap experiment GUI: install, database location and store

This folder documents the experiment GUI work. The GUI itself (import, calibration, trace inspection, processing and analysis screens) arrives in later pull requests. This first landing adds packaging, a CI test workflow, and the experiment-database store in `optical_trap_gui.core`.

## Install

```
pip install -e .            # the package and the existing flat modules
pip install -e ".[web]"     # also FastAPI, uvicorn and Jinja2 (needed by web_app.py)
pip install -e ".[test]"    # also pytest
python -m pytest
```

The existing modules (`optical_trap_calibration`, `optical_trap_tidy`, `optical_trap_tethers` and the rest) stay at the top level with their current import names.

## Where the database lives

The database location is a setting. It is never hard-coded, because the Dropbox folder sits at a different local path on each machine. It is resolved in this order:

1. an explicit argument, for example `Database.open("/some/folder")`;
2. the environment variable `OTC_DB_ROOT`;
3. the key `db_root` in a TOML config file. The file is `$OTC_GUI_CONFIG` if that is set, otherwise `config.toml` in `~/.config/optical_trap_gui/` (or `%APPDATA%\optical_trap_gui\` on Windows).

If none of these is set, opening a database raises an error that names all three.

**Intended location.** Andrew intends to keep the master database in the Dropbox shared folder "Reports", whose Dropbox path is `/Andrew Ward/Wyss_Lab_Notebook_Andy/Project_Datasets/DNA_Calipers/Reports`. On each machine, set `OTC_DB_ROOT` to the local path of that folder (or of a subfolder of it, such as `OTC_Database`). For example, in a shell profile:

```
export OTC_DB_ROOT="<local path to the Dropbox Reports folder>/OTC_Database"
```

or in `config.toml`:

```
db_root = "<local path to the Dropbox Reports folder>/OTC_Database"
```

The code only reads and writes the local folder. It never calls Dropbox. One user is assumed, so there is no locking and no support for concurrent writers.

## Database layout

```
<db_root>/
  database.json                 schema version, created time, tool version
  catalog.sqlite                index, rebuildable from the session folders
  sessions/<session>/
    session.json                label, date, notes, import time, raw_root (and any remap history)
    raw_manifest.csv            relative path, size, SHA-256 and original absolute path of every raw file
    calibration/                reserved for a later release
    processing/v001/, v002/ ... immutable processing versions (Parquet tables plus processing.json)
    processing/active.json      names the active version
    edits/edits.parquet         append-only exclusions and overrides, each with a required reason
  analysis/                     reserved for a later release
```

## Raw files are referenced, not copied

Raw instrument files stay where they are. A session records its `raw_root` and a manifest of every `.dat` file under it. Resolving a file checks that it exists and that its SHA-256 still matches. A missing file raises `RawFileMissing`, and a changed file raises `RawFileMismatch`. Neither falls back to another file.

If the raw folder moves, call `session.remap_raw_root(new_root)`. Every manifest file must be found unchanged under the new root, or the remap is refused. The default `scope="local"` keeps the new root on this machine only, which is the right choice when the database folder is shared between computers with different local paths. `scope="session"` rewrites `session.json` and keeps the old root in its history.

## Keys

Every table carries `session`. A run is `(session, bead, tether, run)`, a cycle adds `cycle`, and a DFS replicate is `(session, bead, tether)`, so the same bead name in two sessions is never merged by accident.

## Versions and edits

`session.new_processing_version(parameters, tables)` writes `v001`, then `v002` and so on. It never modifies an earlier version. `session.add_edit(action, reason, ...)` appends to the edits table and refuses an empty reason. `session.undo_edit(edit_id, reason)` adds a reversing record and keeps the history.

## Minimal example

```python
from optical_trap_gui.core import Database

db = Database.open()                                   # uses OTC_DB_ROOT or the config file
s = db.add_session("2026-12-02", "/path/to/raw/folder")  # reads files, copies nothing
v = s.new_processing_version({"det_drop_pn": 1.5}, {"cycles": cycles_dataframe})
s.add_edit("exclude_cycle", "bead stuck to surface", bead="Bead_2", tether="tether1", run="tether1_ppt_100", cycle=3)
```

## CI workflow (needs one manual step)

The test workflow is included as `docs/gui/tests.yml.proposed`, not under `.github/workflows/`. The token used to push this branch cannot create or change workflow files (GitHub requires the `workflow` scope for that). To turn it on, move the file to `.github/workflows/tests.yml` (for example `git mv docs/gui/tests.yml.proposed .github/workflows/tests.yml`) with an account that can push workflow files. It runs `pip install -e ".[test,web]"` and `python -m pytest -q` on every pull request and on pushes to `main`, and leaves the existing build-executables workflow alone.
