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

## CI workflow

The test workflow is `.github/workflows/tests.yml`. It runs `pip install -e ".[test,web]"` and `python -m pytest -q` on every pull request and on pushes to `main`, and leaves the existing build-executables workflow alone.

## Staged import (PR 2)

Importing is manual and selective. Scanning a folder never writes to the master store. It writes a staging import under
`<db_root>/staging/<import_id>/staging.json` that lists every run and calibration file as `pending`. You then look at
each item, process it, and approve, reject or skip it. Only approved items are committed, and they are committed by
reference: the store keeps relative paths plus a SHA-256 manifest and never copies the raw files.

| Status | Meaning |
| --- | --- |
| `pending` | Found by the scan and not looked at yet. |
| `viewed` | Previewed. An item has to be viewed before it can be approved. |
| `processed` | The proposed data was prepared (for a legacy conversion, the old tables were read into staging). |
| `approved` | Will go into the next commit. Uncertain run types must be labelled by hand first. |
| `rejected` / `skipped` | Left out, with a required reason. They stay in the list and can be reviewed and approved later. |

Every status change is logged with a time. A commit after the first one adds files to the session manifest (append-only)
and writes a new processing version that carries forward the tables of the previous active version. Earlier versions are
not touched. A raw file that changed after the scan is refused at approve and at commit.

### Command line

```
python -m optical_trap_gui.cli --db <db_root> scan --raw-dir <folder> --session 2026-12-02 [--create-db]
python -m optical_trap_gui.cli list <import_id> [--status pending]
python -m optical_trap_gui.cli preview <import_id> <item> [<item> ...]
python -m optical_trap_gui.cli process <import_id> <item> ...
python -m optical_trap_gui.cli label-type <import_id> <item> dynamic --commanded-rate 100
python -m optical_trap_gui.cli approve <import_id> <item> ...
python -m optical_trap_gui.cli reject|skip <import_id> <item> ... --reason "why"
python -m optical_trap_gui.cli commit <import_id> [<item> ...]
```

Items are named `<bead>/<file stem>`, for example `Bead_2/tether1_ppt_100`. `--db` can be left out when `OTC_DB_ROOT`
or the config file is set. The same functions are available in Python as `optical_trap_gui.core.StagingImport`, which
the later screens (PR 7 and PR 8) will call.

### What a scan finds

- A run or calibration is a `<name>.dat` file. Its `_Voltage.dat` (per-sample power) and `_params.dat` are found by name
  in the same folder. `.txt` files are listed as notes.
- The bead comes from a `Bead_<N>` folder name, or from a `Bead<N>_...` file name. The tether comes from a `tether<N>`
  file-name prefix. The run name is the file stem, as in the existing analysis tables.
- The run type comes from the params file and is cross-checked with the file name:

| Params | Suggested type |
| --- | --- |
| a single `0` | `calibration` |
| first line all `1` | `step_voltage` (the `_target` and `_NT` runs) |
| first line all `3`, measurement step (row 3) holds 0.5 s or less | `dynamic`, with the commanded rate from row 3, column 3 |
| first line all `3`, measurement step holds 1 s or more | `constant` |

  Anything else, a missing or unreadable params file, a hold between 0.5 s and 1 s, or a file name that contradicts the
  params is marked uncertain and has to be labelled with `label-type` before it can be approved.

### Legacy conversion

`scan --legacy-root <folder>` stages the outputs of the earlier script-based analysis (`fe_data/*_fe.csv.gz`,
`*_meta.json`, `results/_all_cycles_raw.csv` or `rupture_table_9NT.csv`, and `calibration/calibration_track1_per_bead*.csv`)
next to the raw runs. The tables are read, not recomputed. They go through the same approval and are written as a
processing version whose `processing.json` records `recomputed: false` and the SHA-256 of every source file. The
calibration `cal_flag` is kept as the old analysis wrote it (for 11/19 that is Bead 2 only). Use `--legacy-session-value`
when the old tables' `session` column differs from the session label. A run the old analysis has no output for is
imported as a raw reference only.

To check the real 9NT folders locally, set `OTC_LEGACY_9NT_ROOT` to the folder holding the two session folders and run
`pytest tests/gui/test_real_folder.py`. The test is skipped otherwise and no real data is in the repository.

### New store pieces

`Session.add_raw_files`, `Session.read_inventory` / `append_inventory` (committed runs and calibration files) and
`Session.read_calibration` / `append_calibration` (calibration records keyed by session and bead). Existing records are
never overwritten. The catalog gained `inventory` and `calibrations` tables. A catalog built by PR 1 is rebuilt
automatically the first time the database is opened.
