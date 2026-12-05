# Optical-trap experiment GUI: install, database location and store

This folder documents the experiment GUI work. The GUI itself (import, calibration, trace inspection, processing and analysis screens) arrives in later pull requests. This first landing adds packaging, a CI test workflow, and the experiment-database store in `optical_trap_gui.core`.

## Install

```
pip install -e .            # the package and the existing flat modules
pip install -e ".[web]"     # also FastAPI, uvicorn and Jinja2 (needed by web_app.py and by the local app, otc-gui)
pip install -e ".[test]"    # also pytest and httpx
python -m pytest
```

The existing modules (`optical_trap_calibration`, `optical_trap_tidy`, `optical_trap_tethers` and the rest) stay at the top level with their current import names.

## Where the database lives

The database location is a setting. It is never hard-coded, because the Dropbox folder sits at a different local path on each machine. It is resolved in this order:

1. an explicit argument, for example `Database.open("/some/folder")`;
2. the environment variable `OTC_DB_ROOT`;
3. the key `db_root` in a TOML config file. The file is `$OTC_GUI_CONFIG` if that is set, otherwise `config.toml` in `~/.config/optical_trap_gui/` (or `%APPDATA%\optical_trap_gui\` on Windows).

If none of these is set, opening a database raises an error that names all three.

**Intended location.** The master database goes in the `OTC_Database` subfolder of the Dropbox shared folder "Reports", whose Dropbox path is `/Andrew Ward/Wyss_Lab_Notebook_Andy/Project_Datasets/DNA_Calipers/Reports` (decided by Andrew on 2026-12-04). On each machine, set the database root to the local path of that subfolder, either in the local app's Settings screen (see "Local app (PR 7)" below) or by hand. For example, in a shell profile:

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
    calibration/calibration.parquet  versioned per-bead calibration records (v001, v002 ...; newest is active)
    calibration/figures/<bead>_<v>.png  PSD-fit figure for each version (read-only)
    calibration/psd/<bead>_<v>.parquet  averaged PSD, fit and fit-window mask behind the figure (read-only)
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
python -m optical_trap_gui.cli preview <import_id> <item> [<item> ...] [--plot [--plot-dir DIR] [--open]]
python -m optical_trap_gui.cli process <import_id> <item> ...
python -m optical_trap_gui.cli label-type <import_id> <item> puppet --subtype dynamic --commanded-rate 100
python -m optical_trap_gui.cli approve <import_id> <item> ...
python -m optical_trap_gui.cli reject|skip <import_id> <item> ... --reason "why"
python -m optical_trap_gui.cli commit <import_id> [<item> ...]
python -m optical_trap_gui.cli calibration --session 2026-12-02 --bead Bead_2 [--plot-out fit.png]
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
| first line all `1` | `tether_formation` (the `_target` and `_NT` runs) |
| first line all `2` | `oscillator` |
| first line all `3`, measurement step (row 3) holds 0.5 s or less | `puppet`, subtype `dynamic`, with the commanded rate from row 3, column 3 |
| first line all `3`, measurement step holds 1 s or more | `puppet`, subtype `constant` |

  The names follow the toolbox modes (0 calibration, 1 tether formation, 2 oscillator, 3 puppet). The PR 2 names are
  read as aliases: `step_voltage` is `tether_formation`, and `dynamic` / `constant` are `puppet` with that subtype.
  Old `staging.json` files and inventory tables are normalized when read; nothing on disk is rewritten.

  Anything else, a missing or unreadable params file, a hold between 0.5 s and 1 s, or a file name that contradicts the
  params is marked uncertain (a puppet hold between 0.5 s and 1 s gets no subtype) and has to be labelled with `label-type` before it can be approved.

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

## Calibration from raw (PR 3)

Processing a staged calibration file with the previous fit (`fit_model=aliased_lorentzian`; the default is now the noise-floor fit below) fits it the same way as `cal_session.py`: track 1, x = (col1 + col3)/2 in nm,
sentinel frames (-30.27) interpolated, the toolbox `compute_averaged_psd` and `fit_aliased_psd` (64 blocks, 20 Hz
cutoff, 90-120 Hz notch), k = 2 pi gamma fc, k/mW from the calibration `_Voltage.dat`, and the equipartition check
kBT / var(x) with kBT = 4.114 pN nm. A bead only ever uses its own calibration: `Session.active_calibration(bead)` raises
`CalibrationMissing` instead of borrowing another bead's.

Flags are settings, recorded with every result (`setting_*` columns) and changeable per scan with
`scan --cal-setting KEY=VALUE`:

| Setting | Default | Flag when |
| --- | --- | --- |
| `max_rms_log10` | 0.25 | residual rms of log10(data/fit) is above it |
| `equipartition_min` / `equipartition_max` | 0.90 / 1.10 | equipartition/PSD ratio is outside the range |
| `max_sentinel_frames` | 0 | more sentinel frames were interpolated |
| `gamma_lower_bound` | 1e-6 | the fitted gamma sits on its lower bound |

A flagged calibration can still be approved; approving it is the sign-off, the log records it, and the flag stays on the
record. Re-calibrating a bead adds a new version (`v002` ...) and never changes the old one. A legacy CSV row is
committed as `v001` with its values unchanged, plus a raw refit figure for viewing (its caption says so).

### PSD-fit figure

Every processed calibration item writes `psd_fit.png` next to its payload in staging, and the committed version keeps
a read-only copy under `calibration/figures/`. The figure shows the averaged PSD (and the raw PSD when sentinels were
interpolated) with the fitted aliased Lorentzian, fc as a dashed line, the excluded regions (below the cutoff and the
notch) shaded, a residual panel, and k, k/mW, fc, power, the equipartition ratio, the residual rms and the flag reasons.
`preview --plot` writes it without changing the item's status; `calibration --plot-out` copies a stored one.
`StagingImport.figure_path(item)` and `Session.calibration_figure(bead, version)` give the paths the PR 7 screen will show.

The real-folder test (`OTC_LEGACY_9NT_ROOT`) also refits 12/02 Bead_2 and 11/19 Beads 1-6 from raw and checks them
against the stored CSVs (k within 1e-6, k/mW within 1e-9, fc within 0.01 Hz, power 101.3 mW, flag on 11/19 Bead_2 only).

## Processing from raw (PR 4)

`optical_trap_gui.core.processing` holds the 9NT `rupture_pipeline.py` / `build_results.py` logic, moved into the
package with no behaviour change. It computes, for one run and that bead's own active calibration:

- the **full** force-extension trace, one row per raw frame (`time_s`, `cycle`, `segment`, `phase`, `voltage_v`,
  `power_mw`, `k_eff_pn_per_nm`, `trap1_nm`, `force_ref_nm`, `force_pN`, `extension_nm_raw`, `extension_nm`, `valid`,
  `k_per_mw_track1`, `cal_flag`, plus `session`, `bead`, `tether`, `run`), for every run type the toolbox supports:
  `tether_formation` (mode 1, labelled with the tidy tether-detection helpers, force zero `measure_ref`), `oscillator`
  (mode 2, tidy oscillator labelling, force zero `high_hold_tail`), and `puppet` `dynamic` / `constant` (mode 3, read
  with `read_puppet`, force zero = mean trap-1 position over the last 2.0 s of the high-voltage hold that starts each
  cycle). Calibration files (mode 0) stay on the PR 3 calibration path. Per-sample stiffness is the bead's k per mW
  times the run's own per-sample power, and is checked against `apply_k_per_mw`;
- for puppet runs, one cycle row per pull with the detected event, the rupture force (mean force over samples
  [ev-16, ev-2)), and the **measured** loading rate: a linear fit of force against time over the last `lr_dF_pn`
  (2.0 pN) of rise before the event, ending two samples before it. The commanded rate is only the grouping label
  (`commanded_rate_param`) and is never used as a loading rate. Pulls without an event are classified `already_open`
  or zipped (`no_event`, censored at the cycle maximum) from the run's zipped/open branch templates;
- per session, the rupture table (the published 9NT columns plus QC flags) and the per-run summary.

A bead only uses its own calibration: processing looks it up with `Session.active_calibration(bead)`, which raises
`CalibrationMissing`, and refuses a record whose bead or session differs or whose file names another bead (for example
`Bead1_Cal100mw.dat` for `Bead_2`). The calibration's `cal_flag` is copied to every FE and cycle row, so a flagged but
approved calibration can be processed and its rows stay marked.

### Settings

`ProcessingSettings` holds every detection and loading-rate parameter, with the values the stored 9NT tables were made
with, and is recorded in `processing.json` of each version:

| Setting | Default | Meaning |
| --- | --- | --- |
| `det_drop_pn` / `det_rise_nm` | 1.5 pN / 20 nm | force drop and extension rise against the pre-window fit, in both post windows |
| `det_windows` | `{100: (100,3,30), 1000: (60,3,20), 4000: (30,2,12), 10000: (20,2,8), "constant": (60,3,20)}` | (pre, gap, post) samples per commanded rate; a rate without a window is refused |
| `det_min_force_pn` / `det_min_force_frac` | 1.5 pN / 0.5 | pre-window force level |
| `taut_margin_nm` | 200 nm | taut gate: pre-event extension at least the 7.2 V plateau minus this |
| `det_min_extension_nm`, `det_min_extension_by_key` | off | optional absolute floor, globally or per `(bead, tether)` (for example 3250 nm for Bead_3 tether2); off so the stored tables reproduce |
| `lr_dF_pn` / `lr_smooth` / `lr_min_samples` | 2.0 pN / 15 / 15 | loading-rate window |
| `det2_min_force_pn` | 3.0 pN | constant runs, second fast-window pass |

`scan --det-setting KEY=VALUE` and `scan --det-min-extension Bead_3:tether2=3250` set them for an import;
`StagingImport.set_processing_settings` changes them later and withdraws proposals built with the old values.

### Staging, versions and order

`process` on a run item of a raw import builds the FE trace, cycle rows and run meta in the staging folder
(`payloads/<item>/fe.parquet`, `cycles.parquet`, `meta.parquet`, `meta.json`) and does not touch the master store. The
session and that bead's calibration must already be committed (commit the calibration items first). An item still has
to be previewed before it can be approved, even after `process`. A run approved without a process step is committed as
a raw-file reference only, as in PR 2.

`commit` writes the approved runs as a new immutable processing version (`source: raw_processing`, `recomputed: true`,
the settings, each bead's calibration version and k per mW, and the SHA-256 of every raw file read). Earlier versions
are never changed. The tables of the active version are carried forward; a run processed again (for example after a new
calibration version, from a new scan of the same folder) replaces its own FE, cycle and meta rows, and the version lists
it under `runs_replaced`. The rupture table and run summary are rebuilt from the full cycle table. A run processed with a
calibration that is no longer the active one is refused at commit. Tables: `fe/<bead>_<run>`, `cycles` (the scripts'
`_all_cycles_raw`, full precision, with the constant-force lifetime policy below), `runs_meta`, `rupture_table`,
`run_summary`, `constant_lifetimes`. The version's `processing.json` records the policy under `lifetime_policy`.

Constant-force runs fall back on the zipped/open branch templates of the same tether's dynamic runs that come before
them in the scripts' order (bead folder, then `<stem>_params.dat`). `process` therefore also processes those dynamic
runs from the same import and records them as `template_runs` in the payload and the version.

### Command line

```
python -m optical_trap_gui.cli process IMPORT_ID Bead_2/tether1_ppt_1000          # proposal in staging
python -m optical_trap_gui.cli cycles --session 2026-12-02 [--table cycles|rupture_table|run_summary|constant_lifetimes] [--out t.csv --rounded]
python -m optical_trap_gui.cli qc-plot --session 2026-12-02 --bead Bead_2 --run tether1_ppt_1000 --cycle 3 --out-dir qc/
```

QC figures are drawn on demand from the stored FE trace and cycle row (force and extension against time, force against
extension, search window, event, rupture-force window, hold start); none are written to the store. `--out-dir` receives
them at each cycle's `qc_plot` path, the same relative path the scripts used.

### Constant-force lifetimes (PR 5)

- **Hold start and end** are the first and last frames of the cycle at its lowest *measured* voltage (within 0.005 V),
  not the commanded step-3 voltage. `hold_duration_s` is end minus start.
- **Lifetime** (`lifetime_s = event_time_s - hold_start_s`, `censored = False`) is reported only for a hold that
  ruptured at or after hold start. An event inside the 10 ms settle (`hold_settle_s`) keeps its lifetime; its
  `hold_mean_force_pn` is empty because no frame lies between the settle and the event.
- **A hold that survived** has no lifetime: `lifetime_s` is empty and `censored = True` stays as its label. This is the
  one intended difference from the 9NT script, which stored the hold duration as a censored lifetime (11/19 Bead_3
  `tether2_ppt_constant_5pN` cycle 0, `5.0039` s). The run summary's `lifetimes_s` no longer lists such holds (the script
  wrote `5.004+`); `n_censored` still counts them.
- **An event before hold start** (on the approach ramp) is labelled `event_before_hold_start`, keeps the signed
  `event_minus_hold_start_s`, gets the `event_before_hold_start` QC flag, and has no lifetime.
- **Already-open holds** (hold force nearer the run's open level than its zipped level; the zipped level uses events
  with a lifetime of at least 0.2 s) have no lifetime.
- **`hold_mean_force_pn`** is the mean force from hold start + 10 ms to two samples before the event, using the trace's
  measured median sample interval; for a survived hold it runs to hold end.
- **`constant_lifetimes`** holds only ruptured in-hold events (session, bead, tether, run, cycle, commanded and measured
  step-3 voltage, hold start and duration, event time, lifetime, hold mean force, force after the event, rupture force,
  post-event force, `cal_flag`, `k_per_mw`, QC flags, QC plot path). Survived, already-open and before-hold-start rows
  stay in `cycles` and `rupture_table` for inspection.

Grouping of lifetimes by hold force is in the analysis library (PR 6, below). Censored-lifetime statistics
(Kaplan–Meier, an MLE using survived holds) are out of scope for the first release. Figure 10 is PR 9. The trace-inspection and processing screens are PR 8 and call this API.

### Regression

With `OTC_LEGACY_9NT_ROOT` set, `tests/gui/test_real_folder.py` processes the 2026-11-19 and 2026-12-02 raw folders
through scan, process, approve and commit, and compares `cycles` with `_all_cycles_raw.csv`, `rupture_table` and
`run_summary` (written with `%.4g`) with `rupture_table_9NT.csv` and `rupture_summary_by_run_9NT.csv`, every FE trace
(`%.5g`) with `fe_data/*_fe.csv.gz`, and every run meta with `fe_data/*_meta.json`, byte for byte. The only cells
allowed to differ are the intended lifetime change on 11/19 `tether2_ppt_constant_5pN` cycle 0 (`lifetime_s` empty in
`cycles` and `rupture_table`, and `lifetimes_s` `4.233` instead of `5.004+, 4.233` in `run_summary`); the tests compare
cell by cell and assert exactly that difference and nothing else. `constant_lifetimes` must hold the 19 stored ruptured
in-hold rows with identical lifetimes, hold starts and hold mean forces; 12/02 has no constant-force rows. The calibration
records are the stored per-bead CSVs (11/19 Bead_2's flag text from the combined per-session CSV).

The full-precision `loading_rate_pn_s` and `lr_r2` come from `numpy.polyfit`, whose last bits depend on the BLAS bundled
with numpy. The stored tables were made with a numpy whose BLAS gives the same bits as numpy 2.5 / Python 3.13 here;
under Python 3.10 (numpy 2.2.6, the newest numpy for 3.10) the original script itself gives values that differ in the
last bits (at most about 3e-12 relative). So the exact full-precision comparison with the stored `_all_cycles_raw.csv`
runs on Python 3.11 and later and is skipped on 3.10 with that reason stated; no tolerance is used anywhere. On every
Python, a separate test runs the original `rupture_pipeline.py` from the session's `scripts/` folder on the same machine and
requires the port's cycle table, FE traces and run meta to be byte-identical to its output. Every other exact check
(rounded tables, FE traces, meta files) also runs on 3.10.

## Analysis library (PR 6)

`optical_trap_gui.core.analysis` runs dynamic force spectroscopy (DFS), the lifetime transform and constant-force
lifetimes on a selection that the user has made. It is the port, once, of the 9NT `dfs_analysis.py` (the Python reference
that `make_rupture_viewer.py` calls). The analysis workspace, Figures 8–10 and the axis controls are PR 9 and call this
API; file exports and the HTML viewer are PR 10.

### The selection rule

Every analysis takes a `Selection`. `analyse(db, selection)` refuses anything else. A selection states:

- `sessions`: each session label with the processing version to read (for example `{"2026-11-19": "v001"}`);
- `experiment_types`: `dynamic`, `constant`, or both;
- `rate_groups`: the commanded rates and how they are grouped (`RateGroup(label, rates, sessions=, beads=, tethers=)`).
  One group per rate is the usual choice; a group can pool rates, and `split_rate_group` splits one rate by session,
  bead or tether (for example rate 10000 by bead). A row in no group is left out, and a row that matches two groups is
  refused;
- `include_cal_flagged` and `include_qc_flagged`;
- optional `replicates` (session, bead, tether) and `runs` (session, bead, tether, run) to restrict the rows;
- `min_dz_nm` (minimum extension jump), `min_pre_event_extension_nm` (off by default), `bin_width_pn`, `min_n_fit`,
  `weighted_fit`, `kbt_pn_nm`, `replicate_min_n_kde`, and `hold_force_bin_pn` (group constant-force lifetimes by hold
  mean force; off by default);
- `replicate_label`: `session_bead_tether` (the default; the same bead name on two days is two replicates) or
  `bead_tether` (only to reproduce files written from a table without a session column). `replicate_pools` pools named
  replicates deliberately;
- `input_sig_digits`: the 9NT viewer rounded every row value to 6 significant digits (`clean()`) before `run_dfs`, and the
  stored DFS files depend on that rounding. The default is therefore 6; `None` uses full precision;
- `apply_edits`: the session's effective edits are applied as a view (see below).

`default_selection(db, sessions)` only *offers* the defaults that reproduce the stored 9NT "default filters" files:
every dynamic and constant row of those sessions at their active processing versions, calibration-flagged and other
QC-flagged rows included, one group per commanded rate (rate 10000 not split), `min_dz_nm = 20`, no minimum pre-event
extension, ΔF = 1 pN, at least 3 events per group in the fit, weighted fit, kBT = 4.11 pN·nm. These defaults were
confirmed by Andrew on 2026-12-04. `nine_nt_selections(base)` gives the two other cuts the script ran: the same without
calibration-flagged rows (the stored "excluding rows with a calibration flag" scenario) and the same unweighted.

### What is computed

- **DFS**: events are dynamic rows with a detected event, extension jump ≥ `min_dz_nm` (when known), a positive measured
  loading rate and a rupture force. Per group: n, replicates, median, Q1 and Q3 of the measured loading rate (the
  nominal rate is the median), median force, F* (peak of the MATLAB-`ksdensity`-style KDE, refined on 4001 points), the
  100-point peak, the bandwidth (the error on F*), whether the group enters the fit, the spread of replicate medians and
  the script's notes. Per replicate: n, medians, and F* when it has at least `replicate_min_n_kde` events.
- **Bell–Evans fit** as `bell_fit` (f_β, ln k_off, their SEs and covariance, k_off, x_β, χ²).
- **Lifetime transform** on the groups in the fit; every nonempty bin, including `n_i = 1`.
- **Histograms** (bin centre, `n_i`, `n_tail`, density) and the **100-point KDE curves** of every group, for Figure 8.
- **Constant-force lifetimes**: the ruptured in-hold lifetimes (the rows of the PR 5 `constant_lifetimes` table) after
  the selection and edits, at full precision; with `hold_force_bin_pn`, also bins by hold mean force. Survived holds,
  already-open holds and events before hold start have no lifetime and are not used. The old script's
  `constant_force_runs` (an exponential MLE that counted survived holds as censored lifetimes) is not computed.

### Edits

Each selected session's effective edits are applied to the rows read, without touching the processing version:
`exclude_run`, `exclude_cycle` and `exclude_event` drop the rows; `mark_no_event` and `mark_already_open` clear the event;
`flag_calibration` marks the bead's rows as calibration-flagged. An `override_event_time` edit uses its refit (PR 8):
the row takes the refitted event time, rupture force and loading rate (or, for a constant-force cycle, lifetime and
hold mean force), and the refit's inputs, outputs, code version and processing version are stored with the edit in
`analysis.json`. An `override_event_time` edit without a refit (for example on a version imported from the legacy
outputs, which has no recorded settings) still drops the cycle. An edit made on a different processing version than
the one selected is not applied and is listed as needing review. Every edit and its effect is stored with the result.

### Results and presets

`save_result(db, result)` writes `<db>/analysis/results/<UTC time>_<name>/` with `analysis.json` (the full selection, the
processing version and table SHA-256 of each session, the edits and their effect, the fit, the package version and git
hash) and one Parquet file per table (`dfs_groups`, `dfs_replicates`, `lifetime_transform`, `histograms`, `kde_curves`,
`constant_lifetimes`, and `constant_lifetime_bins` when asked for). A result folder is never overwritten.
`rerun(db, path)` runs the stored selection again and refuses if a source table changed. `save_preset` /
`load_preset` keep a selection in `analysis/presets/`.

`nine_nt_dfs_files(default, excluding_cal, unweighted)` writes the three 9NT files (`dfs_summary`, `dfs_lifetime_transform`,
`dfs_fit`) in the script's format, without the `constant_force_runs` block.

### Command line

```
python -m optical_trap_gui.cli analysis-selection --session 2026-11-19 --session 2026-12-02 --out sel.json   # offered defaults
python -m optical_trap_gui.cli analyze --selection sel.json [--save --name NAME] [--out-dir tables/] [--nine-nt-files DIR --tag 9NT]
```

Edit the JSON to change the selection. `analyze` prints the groups and the fit, `--out-dir` writes every table as CSV,
`--save` writes a result under `analysis/results/`, and `--nine-nt-files` writes the three 9NT files for the selection.

### Regression

With `OTC_LEGACY_9NT_ROOT` set, `tests/gui/test_real_folder.py` analyses the two sessions processed from raw. The
default selection of 11/19 with `replicate_label="bead_tether"` reproduces `dfs_summary_9NT.csv` and
`dfs_lifetime_transform_9NT.csv` byte for byte (both scenarios; 89 events in groups of 20, 31, 21 and 17, and 66 without
the calibration-flagged Bead_2 rows) and every key of `dfs_fit_9NT.json` exactly, except `constant_force_runs`. The two
sessions together with session-qualified replicates reproduce the `9Zipper_9NT_combined` files the same way. The
exclude-calibration-flagged scenario is checked as its own selection. On every Python, `make_rupture_viewer.run_dfs`
(the unchanged script) run on the same rows must write the same three files.

The Bell–Evans fit starts from `numpy.polyfit` and uses `scipy.optimize.curve_fit`; under the numpy and scipy builds for
Python 3.10 the original script gives fit values that differ from the stored ones in the last bits. So the exact
comparison of the fits with the stored files runs on Python 3.11 and later and is skipped on 3.10 with that reason; the
summary, transform, groups and replicates are compared exactly on every Python, and the script comparison covers the
fits on 3.10. No tolerance is used.


## Local app (PR 7)

PR 7 adds a local web app on top of the library: a Settings screen, the import staging screen and the calibration screen. The app only calls the library, so every rule above (view before approve, required reasons, refused changed files, each bead's own calibration, nothing in the master store before commit) applies in the app as well. PR 8 adds the processing screen and the trace viewer; the analysis screen comes in a later pull request.

### Launch on a Mac

From the repository folder, once:

```
pip install -e '.[web]'
```

Then, each time:

```
otc-gui
```

This starts the app on `http://127.0.0.1:8000` and opens that address in Google Chrome (or the default browser when Chrome is not installed). Stop it with Ctrl+C in the terminal. Options: `--port 8123` to use another port, `--db <folder>` to use a database folder for this run only, `--config <file>` for another config file, and `--no-browser` to start without opening a browser. `python -m optical_trap_gui.server` and `python -m optical_trap_gui.cli serve` do the same.

The app listens on 127.0.0.1 only, so other machines on the network cannot reach it. One user is assumed.

### Settings and the database folder

The Settings screen shows the configured database root and suggests the `OTC_Database` subfolder of the Dropbox "Reports" folder. Enter that folder's local path on this machine (on a Mac it is usually under `~/Library/CloudStorage/Dropbox…/` or `~/Dropbox/`; the app does not guess it). **Use and save to config** writes `db_root` to the config file named above and creates nothing. **Create database here** creates an empty database in that folder only when you press it, and it refuses a folder that already holds a database. The app never creates the folder on Dropbox by itself.

The same screen lists committed sessions and lets you remap a session's raw folder on this machine. A remap is refused when the files in the new folder do not match the session's manifest.

### Import screen

Enter a raw session folder (for example the local copy of `2026_12_02_9Zipper_unzipping/raw`) and the session date, then **Scan folder**. A scan writes only to `staging/`. Opening an item shows its summary, the raw trace (track-1 position, with trap power from the `_Voltage.dat` file on a second axis; long traces are drawn as the minimum and maximum of each bucket), and, after **Process**, the proposal. For a calibration item the proposal shows the fit values, an interactive log-log PSD with the fit, and the stored PSD-fit figure. Opening an item counts as viewing it. **Approve**, **Reject** and **Skip** (the last two need a reason) and the run-type and key labels call the library directly. **Commit approved items** writes only approved items to the master store.

A run is processed only after its own bead's calibration has been committed in the same session. The order for a new session is therefore: process and approve each bead's calibration, commit, then process and approve the runs, and commit again.

### Calibration screen

The calibration screen lists each bead of a session with its active calibration version, fc, k, k per mW and flags. Selecting a bead shows its record, the interactive PSD with the fit, the stored figure and the version history. A bead without its own calibration shows that it is missing; it is never given another bead's or another session's calibration. Flags (for example 11/19 Bead_2) are shown and never hidden.

### Trying it on 11/19 and 12/02

Use a scratch database folder (not the Dropbox one) for a first try: `otc-gui --db /tmp/otc_try`, then **Create database here** in Settings. Scan the 12/02 raw folder as session `2026-12-02`, open `Bead_2/cal100mw`, process, approve and commit it, then open `Bead_2/tether1_ppt_1000` and process it. Scanning the 11/19 raw folder as `2026-11-19` and processing the calibration items shows the calibration flag on Bead_2 only.

### Tests

`tests/gui/test_server.py` and `tests/gui/test_server_helpers.py` drive the routes with FastAPI's TestClient on synthetic folders and run in CI. `tests/gui/test_real_folder.py -k pr7` runs the same routes on the 11/19 and 12/02 folders when `OTC_LEGACY_9NT_ROOT` is set; it uses a temporary database and does not touch Dropbox.

## Trace viewer, processing screen and overrides (PR 8)

PR 8 adds two screens to the local app and the refit of a moved event time to the library. As before, every number comes from the library; the browser draws it.

### Processing screen

Choose a session and a staging import (or press **Process again** to start a new staging import of the session's raw folder, starting from the active version's settings). The settings form shows the values saved for the import, with the library's defaults as a hint on each field; every value is your choice. Saving changed settings withdraws approvals of runs processed with the old settings, so those runs must be processed again; a commit that mixes settings is refused by the library. Tick the runs to process, then **View and process selected**, **Approve selected** and **Commit approved runs**. A run is processed only with its own bead's committed calibration. Each commit writes a new immutable processing version: runs processed again replace their rows, the other runs are carried forward unchanged, and earlier versions are never changed. The versions panel shows each version's source, runs added or replaced, the version it carried forward from and whether its checksums verify, and lets you choose the active version.

### Trace viewer

Open a run from the processing screen (stored runs, `#/trace?session=…&version=…&bead=…&run=…`) or the import screen (staged runs, before approval, `#/trace?import=…&item=…`). The top plot shows the whole run's force, extension and trap power against time, with cycle bounds shaded; long runs are drawn as the minimum and maximum of each bucket, and zooming reloads the window at full detail. For the chosen cycle, three plots show force against time, extension against time and force against extension, with the search window, the automatic event, the rupture-force window, the loading-rate window and fitted line, and, for constant-force cycles, the hold start. The windows are computed by the same library code as processing (the refit code at the automatic event time), and the screen says whether they reproduce the stored rupture force and loading rate exactly. A constant-force hold that survived is shown as "survived, no lifetime". The header shows the bead's calibration version and flag; the provenance block shows the raw files with their SHA-256, the processing version, the FE table and its checksum, the code version and the settings. **show raw trace** draws the run's raw track-1 position and trap power from the raw file, which is checked against its recorded SHA-256 first.

### Overrides and the refit of a moved event time

Accepting the automatic call writes nothing. For a stored run, an override is recorded with its action (move the event time, exclude the cycle or event, mark no event, mark already open, exclude the run, flag the calibration), a required reason and the processing version it was made on. The cycle number is used as the event key, since each cycle has at most one event. Clicking the force plot fills in a new event time. An undo is a new record with its own reason; the history keeps both.

When the event time is moved, the library refits the cycle before the edit is written: it rebuilds the cycle's search-window indices from the times stored in the cycle row, and calls `processing.loading_fit` on the version's stored full FE trace with the version's recorded settings and the bead's own calibration, exactly as `RunProcessor` does. The result is the new rupture force (mean measured force over the rupture window before the event) and the loading rate fitted to the measured force before the event. For a constant-force cycle the lifetime is recomputed from the hold start (when the moved event is at or after it) together with the hold mean force; constant-force cycles have no loading rate, as in processing. A time outside the cycle's search window is refused and nothing is written. The refit is kept as a write-once record, `sessions/<session>/refits/edit_<id>.json`, linked to the edit id and the processing version, with its inputs (settings, FE table and cycles table checksums, calibration), windows, outputs, the automatic values it replaces, and the code version. The stored cycles and rupture tables are never changed. The viewer shows the refit next to the automatic call. The QC flags of a refitted row stay those of the automatic call. An override made on another processing version is shown as needing review and is not applied.

### Tests

`tests/gui/test_trace_processing.py` covers the FE trace windows and decimation, staged runs viewed and processed before approval, the calibration rule, settings and approvals, processing again (a new version, the old one unchanged), overrides, the refit (at the automatic time it reproduces the stored values exactly; a moved time gives the expected window; an out-of-window time is refused; tables stay byte-identical; undo removes the effect), analysis with a refit, and the routes, on synthetic folders in CI. `tests/gui/test_real_folder.py -k pr8` processes 12/02 Bead_2 `tether1_ppt_1000` through the routes, compares it with the stored results, refits every event at its automatic time (reproducing the stored rupture force, loading rate, r² and window exactly), and processes it again with a changed setting while v001 stays unchanged; on 11/19 it checks the Bead_2 calibration flag and the survived Bead_3 hold.

## Analysis workspace and figures (PR 9)

PR 9 adds the **Analysis** screen (`#/analysis`). Every number on it comes from the PR 6 analysis library through `/api/analysis/*`; the browser only draws what the library returns, and running an analysis writes nothing.

### Building a selection

Nothing is chosen for you. Tick the sessions and choose each one's processing version (the active one is marked), tick the experiment types, and press **List runs** to see every run of those versions with its type, commanded rate, counts of cycles, events, lifetimes, calibration- and QC-flagged rows and edits. Untick runs to leave them out. **Offer defaults** fills the form with the library's offered defaults for the ticked sessions and versions (the stored 9NT choices: one group per commanded rate, extension jump at least 20 nm, bin width 1 pN, at least 3 events per fitted group, weighted fit, kBT 4.11, flagged rows included, replicates are session + bead + tether). You can change any of them. The two flag choices and the pooling start at "choose…" and must be set before a run, unless you offered the defaults. Rate groups can be edited in the table or split by session, bead or tether; overlapping groups are refused by the library. Named replicate pools are optional JSON, for example `{"Bead_2 both days": [["2026-11-19","Bead_2","tether1"],["2026-12-02","Bead_2","tether1"]]}`. Blank optional fields are not sent, so the library's own field value applies and is shown in the result record; type `none` in a number field for no value (for example no minimum extension jump, or full input precision).

### Running and reading the result

**Run** analyses exactly the selection in the form and shows the record (rows selected, the processing version and `rupture_table` checksum of each session, pooling, flag choices), the edits applied with the effect of each (refits with their provenance), a summary paragraph that cites each figure by number, and four figures with their captions below them:

- **Figure 1.** Rupture force against measured loading rate for every event used, coloured by session, bead, tether or group, with each group's median. Calibration-flagged points are drawn as crosses and QC-flagged points as open circles.
- **Figure 2.** The rupture-force histogram of each rate group with its kernel density estimate and F\*.
- **Figure 3.** Pooled F\* of each rate group against its loading rate on a logarithmic axis, with the Bell–Evans fit and its ±1 standard-error band (delta method on f_beta and ln k_off, as the 9NT viewer). The per-replicate overlay is off by default.
- **Figure 4.** Lifetime against force on a logarithmic axis: the Bell prediction with its ±1 standard-error band, the lifetime transform of each group (markers only; bins with a single event are hidden unless shown) and the single lifetimes of constant-force holds that broke, at their hold mean force. Holds that survived have no lifetime and never appear. A ruptured hold with no hold mean force (it broke before any settled hold sample) is left off the figure, listed in the constant-force table, and counted in the caption.

The figures were numbers 1, 8, 9 and 10 in the old 9NT viewer. Each figure has axis min, max and label boxes with **Apply** and **Reset** (log axes take values in data units, and have decade ticks labelled 10ⁿ with minor ticks), and marker and font size, colour and overlay controls. These figure options change only the drawing; they persist while you change the selection and are saved with presets and results.

### Saving, reopening and re-running

**Save result** runs the selection again and writes a new immutable folder under `analysis/results/` with the selection, the processing versions and table checksums, the edits, the fit, the figure options and one Parquet file per table, including `dfs_events` (one row per event used, with its session, processing version, bead, tether, run, cycle, group, values, flags and refit edit id). **Open** draws a saved result from its stored tables, refusing a table whose checksum changed. **Re-run** runs its selection again on the same processing versions and reports whether every table matches; it refuses if a source table changed. **Save preset** stores the selection and figure options by name, and **Load** fills the form from a preset without running it. `#/analysis?preset=NAME&run=1` and `#/analysis?result=NAME` open those directly.

### From a point to its trace

Clicking a point in Figure 1 or a constant-force lifetime in Figure 4, or **open cycle** in the events or constant-force table, opens the trace viewer at that session, processing version, bead, run and cycle (the version the result read, not necessarily the active one). From there **show raw trace** opens the raw file.

### Trying it on 11/19 and 12/02

In a scratch database with both sessions processed (each bead with its own calibration), open **Analysis**, tick `2026-11-19` and `2026-12-02` at `v001`, press **Offer defaults** and then **Run**. The four rate groups have 28, 47, 21 and 17 events, as in the stored `dfs_fit_9NT_combined.json`. The constant-force table lists the 19 ruptured 11/19 holds; Figure 4 plots 16 of them and its caption says 3 were left off. With only 11/19 and pooling set to bead + tether the groups are 20, 31, 21 and 17, and 19, 18, 21 and 8 with calibration-flagged rows excluded.

### Screenshot check

`tools/check_figures.mjs` loads an analysis page in a running headless Chrome at two window sizes and two pixel ratios, checks that each figure has data traces, a non-zero point count and a numbered caption, and that no error line is shown, and saves full-page screenshots and `report.json`. It is not run in CI. Usage is in the script's header, for example `node tools/check_figures.mjs "http://127.0.0.1:8765/#/analysis?preset=NAME&run=1" /tmp/figcheck --cdp-port 9222`.

### Tests

`tests/gui/test_analysis_workspace.py` drives the routes with TestClient on synthetic rupture tables and synthetic processed runs in CI: explicit selections, offered defaults that write nothing, route output equal to the library, event keys, rate-group splits, pooling, flag exclusion, Figure 4's left-off holds, refit values and edit ids, links to stored runs, figure series and captions, the standard-error bands, presets and saved results. `tests/gui/test_real_folder.py -k pr9` runs the routes on a copy of the processed 11/19 and 12/02 database when `OTC_LEGACY_9NT_ROOT` is set, and does not touch Dropbox.

## Exports and the offline viewer (PR 10)

PR 10 exports a **saved** result as a snapshot that can be read, shared or archived without the app. An export is written only to a folder you choose; there is no default folder, nothing is written under the database (there is no `analysis/exports/` folder), and a run that was not saved cannot be exported. The export draws everything from the saved record and tables, so it runs no analysis, recomputes nothing, and leaves the saved result unchanged. Exporting the same result twice gives byte-identical files.

### Exporting

On the **Analysis** screen, open a saved result. An **Export** row appears above it (it is hidden for an unsaved run). Type the absolute path of a new or empty folder and press **Export**; the status line lists what was written. A folder that already has files, a relative path and a folder inside the database are refused with a message, and nothing is written. From the command line:

```
python -m optical_trap_gui.cli --db <database> export --result <saved result name> --out <new or empty folder>
```

The route is `POST /api/analysis/results/{name}/export` with `{"dest": "<absolute folder>"}`; an unknown name gives 404 and a bad folder gives 400.

### What is in the folder

- `analysis.json`: a byte copy of the result's record (selection, processing version and `rupture_table` checksum of each session, edits, fit, table checksums, figure options).
- `README.md`: the summary paragraph citing Figures 1–4, each figure with its caption below it, the provenance in sentences, and a list of the files.
- `tables/`: every result table as Parquet (byte copies, so each SHA-256 equals the one in `analysis.json`) and as full-precision CSV, the fit as `fit.json`, and `figure4_left_off.csv` with the ruptured holds Figure 4 leaves off and the reason.
- `figures/`: Figures 1–4 as PNG (200 dpi) and SVG, drawn with matplotlib from the same figure series and saved figure options as the screen, and `report.pdf` with the summary and provenance first and then each figure with its caption below it. Figure 4 keeps the PR 9 rule: holds that survived never appear, and ruptured holds without a hold mean force are left off and counted in the caption.
- `viewer.html`: one offline file with the vendored Plotly.js inlined. It shows the summary, Figures 1–4 with their captions below them, axis min, max and label boxes with **Apply** and **Reset**, the provenance and the tables. It loads nothing from the network, has no links to traces and no controls that write anything.

Raw instrument files and force-extension traces are never copied; they stay referenced by path and SHA-256 in the database.

### Trying it on 11/19 and 12/02

In the scratch database from PR 9 (both sessions processed at `v001`), save the combined selection, open it and export it to a new folder outside the database. `tables/dfs_groups.csv` has 28, 47, 21 and 17 events; `tables/constant_lifetimes.csv` lists the 19 ruptured 11/19 holds; Figure 4 plots 16 of them, its caption says 3 were left off, and `tables/figure4_left_off.csv` lists those 3. The survived Bead_3 hold appears nowhere.

### Screenshot check

`tools/check_export.mjs` opens an exported `viewer.html` from disk in a running headless Chrome at two window sizes and two pixel ratios, checks that each figure has data traces, a non-zero point count and a numbered caption, that the summary cites Figures 1–4, that no error line is shown and that the page made no network request, and saves full-page screenshots and `report.json`. It is not run in CI. For example `node tools/check_export.mjs /tmp/my_export/viewer.html /tmp/exportcheck --cdp-port 9222`.

### Tests

`tests/gui/test_export.py` runs in CI on synthetic rupture tables: the file list, byte copies and checksums, nothing written under the database, Figure 4's left-off holds, captions below figures and the summary citing each figure, non-blank figures that use the saved options, deterministic output, a self-contained viewer carrying the stored series, escaping of embedded text, refused destinations and changed tables, the route, the screen control and the CLI. `tests/gui/test_real_folder.py -k pr10` exports the saved combined result from a copy of the processed 11/19 and 12/02 database when `OTC_LEGACY_9NT_ROOT` is set, and does not touch Dropbox.

## PSD fit with a detector noise floor (issue #64)

New calibrations use the fit model `aliased_lorentzian_noise_floor` by default. It is the same aliased, exposure-filtered Lorentzian as before (model kBT 4.1, 0.650 ms exposure, ±40 aliases) plus a flat white noise floor 2σ²Δt, with Δt = 1/fs and σ in nm fitted with γ and fc. The floor is not multiplied by the exposure filter and does not fold, because detector noise is added after the camera averages the position. The fit is weighted least squares on the averaged PSD with model-based weights S_fit(f)/√blocks: the first round weights by the measured PSD, and later rounds weight by the previous fit until the parameters stop changing (at most `weight_max_rounds` rounds). The record stores `fit_objective = weighted_model_psd_over_sqrt_blocks`, σ and its standard error, the standard errors of γ and fc, the floor level, the number of rounds, whether they converged, and the reduced χ². Equipartition uses kBT / (var(x) − σ²); the uncorrected kBT / var(x) is kept as `k_equipartition_uncorrected_pn_nm`.

The previous fit stays available as `aliased_lorentzian`. Select it per scan with `scan --cal-setting fit_model=aliased_lorentzian`, the "Calibration fit" menu on the import screen, or `"cal_settings": {"fit_model": "aliased_lorentzian"}` in `POST /api/imports`. An import staged before this change has no `fit_model` in its `staging.json` and keeps the previous fit. Refitting a bead with the other model adds a new version (for example `v002`); `v001`, its figure and arrays, and every processing version and saved result made with it are never changed. The calibration screen lists both versions with their fit model and σ.

| Setting | Default | Flag when (noise-floor fit only) |
| --- | --- | --- |
| `sigma_bound_nm` | 0.001 | σ is at its lower bound (within this many nm of 0) |
| `sigma_max_rel_se` | 0.25 | σ is poorly constrained: standard error / σ is above it |
| — | — | σ² is not smaller than var(x), so equipartition is not computed |
| `weight_max_rounds` | 20 | the weight iterations did not converge |

A flagged fit is kept and can be approved with its flag, as for the other flags; another fit, bead or version is never substituted.

`tools/compare_calibration_versions.py --db <database> --out <folder outside it>` reads two stored versions per bead (by default the newest previous-fit raw version and the newest noise-floor version, or `--before`/`--after`) and writes the before/after table, Figures 1–3 (PSDs with both fits and the floor, residuals, and k, fc and σ per bead) and `report.md` with numbered captions below the figures. It never refits and never writes to the database. It is not run in CI.

### Tests

`tests/gui/test_noise_floor.py` runs in CI on synthetic traces: the model against `filtpsdaliased` at σ = 0, the floor level, σ and k recovered from eight traces with 4 nm of white noise, a trace without noise flagged and kept, equipartition, the previous fit selected explicitly giving the toolbox numbers, the default and refused settings, an old `staging.json`, versions `v001` → `v002` with `v001` unchanged, a run processed under `v001` refused after the refit, the CLI, the route, the form, the calibration history and the compare tool. The synthetic calibration files of the shared fixtures now carry 4 nm of white noise, which is about what the real tracker shows. With `OTC_LEGACY_9NT_ROOT` set, `tests/gui/test_real_folder.py -k noisefloor` fits each of the seven beads' own files with the default, and the tests that compare against the stored CSVs and the original script select the previous fit explicitly.
