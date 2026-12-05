"""Staged import: scan a raw folder, review each item by hand, and commit only what was approved.

``scan`` never writes to the master store. It writes a staging import under ``<db_root>/staging/<import_id>/`` holding a
pending list. Each item then moves through the statuses below, and only ``approved`` items reach the store, by reference
with a SHA-256 manifest. Every status change is logged with a time, and ``reject`` and ``skip`` need a reason. Rejected
and skipped items stay in the list and can be reviewed again, and a later commit adds a new processing version without
touching earlier ones. An item must have been previewed before it can be approved.

``process`` on a run item of a raw (non-legacy) import computes the full force-extension trace, the detected events
and the loading rates with that bead's own active calibration (:mod:`optical_trap_gui.core.processing`) and keeps them in
the staging folder. ``commit`` then writes them as a new processing version.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import secrets
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from . import rawfiles as rf
from . import calibration as cal
from . import processing as proc
from .legacy import LegacySource
from .manifest import safe_rel_path, sha256_file
from .store import CalibrationMissing, Database, Session, _now, _check_label, read_parquet, write_parquet

STATUSES = ("pending", "viewed", "processed", "approved", "rejected", "skipped")
STAGING_SCHEMA = 1
_IMPORT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class StagingError(ValueError):
    """A staging action that is not allowed (for example approving an item whose run type is uncertain)."""


class StagedFileChanged(StagingError):
    """A raw file changed or disappeared between the scan and now."""


# --------------------------------------------------------------------------- helpers
def _slug(item_id: str) -> str:
    return item_id.replace("/", "__")


def _atomic_write_json(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(tmp, path)


def _concat_rows(frames: Sequence[pd.DataFrame]) -> pd.DataFrame | None:
    """Stack row tables without pandas' empty/all-NA concat warning, keeping the first-seen column order."""
    frames = [f for f in frames if f is not None and len(f.columns)]
    if not frames:
        return None
    cols: list[str] = []
    for f in frames:
        cols.extend(c for c in f.columns if c not in cols)
    kept = [f.dropna(axis=1, how="all") for f in frames if len(f)]
    if not kept:
        return pd.DataFrame(columns=cols)
    return pd.concat(kept, ignore_index=True).reindex(columns=cols)


def _run_order(it: dict[str, Any]) -> tuple[str, str]:
    """The 9NT scripts' run order (bead folder, then ``<stem>_params.dat``); constant runs depend on it."""
    return proc.run_sort_key(Path(it["files"]["dat"]).parent.name, it["run"])


def staging_root(db: Database) -> Path:
    return db.root / "staging"


def list_imports(db: Database) -> list[str]:
    root = staging_root(db)
    return sorted(p.name for p in root.iterdir() if (p / "staging.json").is_file()) if root.is_dir() else []


def _discover(raw_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Find run and calibration candidates and note files. Companion files are found by name next to each ``.dat``."""
    items: list[dict[str, Any]] = []
    notes: list[str] = []
    used_ids: set[str] = set()
    for path in sorted(raw_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(raw_dir).as_posix()
        name = path.name
        low = name.lower()
        if low.endswith(".txt"):
            notes.append(rel)
            continue
        if not low.endswith(".dat") or low.endswith("_voltage.dat") or low.endswith("_params.dat"):
            continue
        stem = name[: -len(".dat")]
        parent_rel = path.parent.relative_to(raw_dir).as_posix()
        bead = None
        for part in Path(parent_rel).parts:
            bead = rf.bead_from_folder(part) or bead
        bead = bead or rf.bead_from_filename(name)
        companions = {}
        for key, suffix in (("voltage", "_Voltage.dat"), ("params", "_params.dat")):
            cand = path.with_name(stem + suffix)
            companions[key] = (cand.relative_to(raw_dir).as_posix() if cand.is_file() else None)
        params = rf.read_params(raw_dir / companions["params"]) if companions["params"] else None
        det = rf.detect_run_type(stem, params)
        flags = list(det.reasons)
        if companions["voltage"] is None:
            flags.append("no _Voltage.dat (per-sample power) next to this run")
        suggested = det.suggested_type
        tether = None if suggested == "calibration" else rf.tether_from_stem(stem)
        if bead is None:
            flags.append("bead could not be read from the folder or file name")
        if suggested != "calibration" and tether is None:
            flags.append("tether could not be read from the file name (expected tether<N>_...)")
        item_id = f"{bead or 'Bead_?'}/{stem}"
        if item_id in used_ids:
            item_id = f"{bead or 'Bead_?'}/{stem}@{parent_rel}"
        used_ids.add(item_id)
        files = {"dat": rel, **{k: v for k, v in companions.items() if v}}
        items.append({
            "id": item_id,
            "kind": "calibration" if suggested == "calibration" else "run",
            "bead": bead,
            "tether": tether or "",
            "run": stem,
            "files": files,
            "file_info": {},
            "status": "pending",
            "suggested_type": suggested,
            "suggested_subtype": det.suggested_subtype,
            "type_uncertain": bool(det.uncertain or suggested is None),
            "run_type": None,
            "run_subtype": None,
            "type_source": None,
            "commanded_rate": det.commanded_rate,
            "hold": det.hold,
            "params": params.as_dict() if params else None,
            "flags": flags,
            "summary": None,
            "payload": None,
            "committed": None,
            "reason": "",
        })
    return items, notes


class StagingImport:
    """One staging import on disk. All methods save after every change, so an interrupted session loses nothing."""

    def __init__(self, db: Database, import_id: str):
        self.db = db
        self.import_id = import_id
        self.dir = staging_root(db) / import_id
        path = self.dir / "staging.json"
        if not path.is_file():
            raise KeyError(f"No staging import {import_id!r} in this database.")
        self.data: dict[str, Any] = json.loads(path.read_text())
        self._legacy: LegacySource | None = None
        for it in self.data["items"]:  # staging files written by PR #47 used step_voltage / dynamic / constant
            it.setdefault("suggested_subtype", None)
            it.setdefault("run_subtype", None)
            if it.get("suggested_type") in rf.RUN_TYPE_ALIASES:
                it["suggested_type"], sub = rf.RUN_TYPE_ALIASES[it["suggested_type"]]
                it["suggested_subtype"] = it["suggested_subtype"] or sub
            if it.get("run_type") in rf.RUN_TYPE_ALIASES:
                it["run_type"], sub = rf.RUN_TYPE_ALIASES[it["run_type"]]
                it["run_subtype"] = it["run_subtype"] or sub

    # ------------------------------------------------------------------ create
    @classmethod
    def scan(cls, db: Database, raw_dir: str | Path, session: str, *, import_id: str | None = None, notes: str = "",
             legacy_root: str | Path | None = None, legacy_cal_csv: str | Path | None = None,
             legacy_session_value: str | None = None,
             cal_settings: cal.CalibrationSettings | Mapping[str, Any] | None = None,
             processing_settings: "proc.ProcessingSettings | Mapping[str, Any] | None" = None) -> "StagingImport":
        """List what is in ``raw_dir`` as pending items. The master store is not changed."""
        _check_label(session)
        raw_dir = Path(raw_dir)
        if not raw_dir.is_dir():
            raise FileNotFoundError(f"Raw folder {str(raw_dir)!r} does not exist.")
        import_id = import_id or f"imp-{_now()[:19].replace(':', '').replace('-', '').replace('T', '-')}-{secrets.token_hex(2)}"
        if not _IMPORT_ID_RE.match(import_id):
            raise StagingError(f"Invalid import id {import_id!r}.")
        sdir = staging_root(db) / import_id
        if sdir.exists():
            raise FileExistsError(f"Staging import {import_id!r} already exists.")
        items, notes_files = _discover(raw_dir)
        for it in items:
            for key, rel in it["files"].items():
                full = raw_dir / rel
                it["file_info"][rel] = {"size_bytes": full.stat().st_size, "sha256": sha256_file(full)}
        legacy = None
        if legacy_root is not None:
            legacy = {"root": str(Path(legacy_root).resolve()),
                      "cal_csv": str(Path(legacy_cal_csv).resolve()) if legacy_cal_csv else None,
                      "session_value": legacy_session_value or session}
            src = LegacySource(Path(legacy["root"]), legacy["session_value"], Path(legacy["cal_csv"]) if legacy["cal_csv"] else None)
            legacy["resolved"] = src.describe()
        if isinstance(cal_settings, Mapping):
            try:
                cal_settings = cal.settings_from_mapping(dict(cal_settings))
            except cal.CalibrationError as exc:
                raise StagingError(f"Calibration settings refused: {exc}") from exc
        cal_settings = cal_settings or cal.CalibrationSettings()
        sdir.mkdir(parents=True)
        if not isinstance(processing_settings, proc.ProcessingSettings):
            processing_settings = proc.ProcessingSettings.from_record(processing_settings)
        data = {"staging_schema": STAGING_SCHEMA, "cal_settings": dataclasses.asdict(cal_settings),
                "processing_settings": processing_settings.as_record(), "import_id": import_id, "created": _now(), "session": session,
                "raw_dir": str(raw_dir.resolve()), "notes": notes, "notes_files": notes_files, "legacy": legacy,
                "items": items, "history": [{"time": _now(), "item": None, "event": "scan",
                                             "detail": f"{len(items)} items found, {len(notes_files)} note files"}]}
        _atomic_write_json(sdir / "staging.json", data)
        return cls(db, import_id)

    # ------------------------------------------------------------------ access
    @property
    def session_label(self) -> str:
        return self.data["session"]

    @property
    def raw_dir(self) -> Path:
        return Path(self.data["raw_dir"])

    def _save(self) -> None:
        _atomic_write_json(self.dir / "staging.json", self.data)

    def _log(self, item_id: str | None, event: str, detail: str = "", **extra: Any) -> None:
        self.data["history"].append({"time": _now(), "item": item_id, "event": event, "detail": detail, **extra})

    def items(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is not None and status not in STATUSES:
            raise StagingError(f"Unknown status {status!r}. Use one of {STATUSES}.")
        return [dict(i) for i in self.data["items"] if status is None or i["status"] == status]

    def item(self, item_id: str) -> dict[str, Any]:
        return self._item(item_id)

    def _item(self, item_id: str) -> dict[str, Any]:
        for it in self.data["items"]:
            if it["id"] == item_id:
                return it
        raise KeyError(f"No item {item_id!r} in staging import {self.import_id!r}.")

    def history(self, item_id: str | None = None) -> list[dict[str, Any]]:
        return [dict(h) for h in self.data["history"] if item_id is None or h["item"] == item_id]

    def counts(self) -> dict[str, int]:
        c = {s: 0 for s in STATUSES}
        for it in self.data["items"]:
            c[it["status"]] += 1
        return c

    def _legacy_source(self) -> LegacySource | None:
        if self.data.get("legacy") is None:
            return None
        if self._legacy is None:
            lg = self.data["legacy"]
            self._legacy = LegacySource(Path(lg["root"]), lg["session_value"], Path(lg["cal_csv"]) if lg["cal_csv"] else None)
        return self._legacy

    def _effective(self, it: dict[str, Any]) -> tuple[str | None, str | None]:
        """(run type, puppet subtype) from a hand label, or from a confident suggestion."""
        if it["run_type"]:
            return it["run_type"], it.get("run_subtype")
        if it["type_uncertain"]:
            return None, None
        return it["suggested_type"], it.get("suggested_subtype")

    def _effective_type(self, it: dict[str, Any]) -> str | None:
        return self._effective(it)[0]

    @property
    def cal_settings(self) -> cal.CalibrationSettings:
        d = dict(self.data.get("cal_settings", {}))
        # An import staged before the noise-floor fit (issue #64) has no fit_model; it was scanned with the toolbox fit.
        d.setdefault("fit_model", cal.LEGACY_FIT)
        return cal.CalibrationSettings(**d)

    @property
    def processing_settings(self) -> proc.ProcessingSettings:
        """Detection and loading-rate settings for run processing (defaults: the 9NT pipeline values)."""
        return proc.ProcessingSettings.from_record(self.data.get("processing_settings"))

    def set_processing_settings(self, settings: proc.ProcessingSettings | Mapping[str, Any]) -> proc.ProcessingSettings:
        """Change the processing settings. Proposals already built from raw are dropped and approvals withdrawn."""
        if not isinstance(settings, proc.ProcessingSettings):
            settings = proc.ProcessingSettings.from_record(settings)
        self.data["processing_settings"] = settings.as_record()
        self._log(None, "settings", json.dumps(settings.as_record(), sort_keys=True))
        for it in self.data["items"]:
            if it["committed"] or (it.get("payload") or {}).get("kind") != "raw_run":
                continue
            it["payload"] = None
            if it["status"] == "approved":
                self._set_status(it, "viewed", "settings", "processing settings changed; approval withdrawn")
            elif it["status"] == "processed":
                self._set_status(it, "viewed", "settings", "processing settings changed; process again")
        self._save()
        return settings

    def _was_previewed(self, it: dict[str, Any]) -> bool:
        return any(h["item"] == it["id"] and h["event"] == "preview" for h in self.data["history"])

    def _set_status(self, it: dict[str, Any], status: str, event: str, detail: str = "") -> None:
        old = it["status"]
        it["status"] = status
        self._log(it["id"], event, detail, **{"from": old, "to": status})

    def _guard_not_committed(self, it: dict[str, Any]) -> None:
        if it["committed"]:
            raise StagingError(f"{it['id']!r} was already committed in {it['committed']['version'] or 'the store'}. "
                               "Use edits or a new processing version to change committed data.")

    # ------------------------------------------------------------------ verify
    def changed_files(self, item_id: str) -> list[str]:
        """Raw files of this item whose size or SHA-256 no longer matches the scan (or that are missing)."""
        it = self._item(item_id)
        bad = []
        for rel, info in it["file_info"].items():
            full = self.raw_dir / rel
            if not full.is_file() or full.stat().st_size != info["size_bytes"] or sha256_file(full) != info["sha256"]:
                bad.append(rel)
        return bad

    # ------------------------------------------------------------------ actions
    def preview(self, item_id: str) -> dict[str, Any]:
        """Show what is known about an item. A pending item becomes ``viewed``. Raw files are only read."""
        it = self._item(item_id)
        it["summary"] = {"dat": rf.dat_summary(self.raw_dir / it["files"]["dat"])}
        if "voltage" in it["files"]:
            it["summary"]["voltage"] = rf.voltage_summary(self.raw_dir / it["files"]["voltage"])
        changed = self.changed_files(item_id)
        it["flags"] = [f for f in it["flags"] if not f.startswith("raw file changed since scan")]
        if changed:
            it["flags"].append(f"raw file changed since scan: {', '.join(changed)}")
        lg = self._legacy_source()
        if lg is not None and it["bead"]:
            it["summary"]["legacy_outputs_found"] = (
                lg.run_available(it["bead"], it["run"]) if it["kind"] == "run"
                else bool(lg.cal_csv and lg.cal_payload(it["bead"], self.session_label) is not None))
        if it["status"] == "pending":
            self._set_status(it, "viewed", "preview")
        else:
            self._log(it["id"], "preview")
        self._save()
        out = json.loads(json.dumps(it, default=str))
        fig = self.figure_path(item_id)
        out["figure_path"] = str(fig) if fig is not None and fig.is_file() else None
        return out

    def process(self, item_id: str) -> dict[str, Any]:
        """Prepare the proposed data for an item and mark it ``processed``. Nothing is written to the master store.

        A calibration item gets a raw PSD fit. For a legacy import, a run item gets the tables of the earlier analysis.
        Otherwise a run item (``tether_formation``, ``oscillator``, or ``puppet`` dynamic/constant) is processed from raw
        with that bead's own active calibration in the store: the full FE trace, and for puppet runs the cycle rows with
        events and loading rates. A bead with no accepted calibration raises ``CalibrationMissing``; no other bead's or
        session's calibration is used. A constant-force run also processes the same tether's earlier dynamic runs in
        this import (the 9NT order), because its already-open fallback uses their branch templates; those runs are
        listed in the payload as ``template_runs``.
        """
        it = self._item(item_id)
        self._guard_not_committed(it)
        changed = self.changed_files(item_id)
        if changed:
            raise StagedFileChanged(f"Raw file(s) changed since the scan: {', '.join(changed)}. Scan again.")
        if it["summary"] is None:
            it["summary"] = {"dat": rf.dat_summary(self.raw_dir / it["files"]["dat"])}
        it["payload"] = payload = self._build_payload(it)
        if it["status"] == "approved":  # re-processing refreshes the proposal and keeps the approval
            self._log(it["id"], "process", payload.get("detail", ""))
        else:
            self._set_status(it, "processed", "process", payload.get("detail", ""))
        self._save()
        return json.loads(json.dumps(it, default=str))

    def _build_payload(self, it: dict[str, Any]) -> dict[str, Any]:
        """The proposal for one item: a raw PSD fit (with its figure) for a calibration, legacy tables if staged."""
        lg = self._legacy_source()
        if self._effective_type(it) == "calibration" and it["bead"]:
            return self._build_calibration_payload(it, lg)
        if lg is not None and it["bead"]:
            return self._build_legacy_payload(it, lg)
        if it["kind"] == "run":
            return self._build_raw_run_payload(it)
        return {"kind": "none"}

    def _session_calibration(self, bead: str) -> tuple[Session, dict[str, Any]]:
        """This import's session in the store and ``bead``'s own active calibration (``CalibrationMissing`` if none)."""
        label = self.session_label
        if label not in self.db.list_sessions():
            raise CalibrationMissing(
                f"Session {label!r} is not in the store yet, so {bead} has no accepted calibration. Approve and commit "
                f"{bead}'s own calibration first; calibrations are never borrowed from another bead or session.")
        sess = self.db.session(label)
        if Path(sess.raw_root).resolve() != self.raw_dir.resolve():
            raise StagingError(f"Session {label!r} references raw root {str(sess.raw_root)!r}, not {str(self.raw_dir)!r}.")
        return sess, sess.active_calibration(bead)

    def _build_raw_run_payload(self, it: dict[str, Any]) -> dict[str, Any]:
        etype, esub = self._effective(it)
        if etype is None:
            return {"kind": "none", "detail": "run type not decided yet"}
        if etype not in proc.RUN_TYPES_PROCESSED:
            return {"kind": "none", "detail": f"run type {etype!r} is not processed into an FE trace"}
        if etype == "puppet" and esub is None:
            return {"kind": "none", "detail": "puppet run with no subtype yet"}
        if not it["bead"]:
            return {"kind": "none", "detail": "no bead yet"}
        sess, calrec = self._session_calibration(it["bead"])
        settings = self.processing_settings
        processor = proc.RunProcessor(self.session_label, self.raw_dir, settings)
        templates: list[str] = []
        sources = proc.source_hashes(self.raw_dir, it["files"]["dat"])
        if etype == "puppet" and esub == "constant":
            for other in sorted(self.data["items"], key=_run_order):
                if other is it or other["kind"] != "run" or other["bead"] != it["bead"] or other["tether"] != it["tether"]:
                    continue
                if _run_order(other) >= _run_order(it) or self._effective(other) != ("puppet", "dynamic"):
                    continue
                changed = self.changed_files(other["id"])
                if changed:
                    raise StagedFileChanged(f"{other['id']!r} (template run for {it['id']!r}) changed since the scan: {', '.join(changed)}.")
                processor.process(other["bead"], other["files"]["dat"], calrec, "puppet", "dynamic")
                templates.append(other["id"])
                sources.update(proc.source_hashes(self.raw_dir, other["files"]["dat"]))
        res = processor.process(it["bead"], it["files"]["dat"], calrec, etype, esub)
        pdir = self.dir / "payloads" / _slug(it["id"])
        if pdir.exists():
            shutil.rmtree(pdir)
        pdir.mkdir(parents=True)
        write_parquet(res.fe, pdir / "fe.parquet")
        cyc = res.cycles_frame()
        if len(cyc):
            write_parquet(cyc, pdir / "cycles.parquet")
        meta_row = proc.flatten_meta(res.meta)
        meta_row.update(cal_version=calrec.get("cal_version"), run_type=etype, run_subtype=esub,
                        template_runs=json.dumps(templates), import_id=self.import_id)
        write_parquet(pd.DataFrame([meta_row]), pdir / "meta.parquet")
        (pdir / "meta.json").write_text(res.meta_json())
        n_ev = int(sum(1 for r in res.cycles if r["event"]))
        flag = res.meta["cal_flag"]
        calib = {"bead": it["bead"], "cal_version": calrec.get("cal_version"), "k_per_mw_clean": res.meta["k_per_mw_track1"],
                 "cal_flag": flag, "file": res.meta["cal_file"]}
        label = etype + (f"/{esub}" if esub else "")
        return {"kind": "raw_run", "dir": str(pdir.relative_to(self.dir)), "run_type": etype, "run_subtype": esub,
                "rows": {"fe": int(len(res.fe)), "cycles": int(len(cyc))}, "n_events": n_ev, "calibration": calib,
                "cal_flag": flag, "settings": settings.as_record(), "template_runs": templates, "sources": sources,
                "detail": f"{label}: {len(res.fe)} FE rows, {len(cyc)} cycles, {n_ev} events; calibration {it['bead']} "
                          f"{calrec.get('cal_version')} (k/mW = {res.meta['k_per_mw_track1']:.4e})"
                          + (f"; cal_flag: {flag}" if flag else "")}

    def _fit_into(self, it: dict[str, Any], folder: Path) -> dict[str, Any]:
        """Run the raw PSD fit for a calibration item and write record, arrays and the PSD-fit PNG into ``folder``."""
        res = cal.calibrate_bead(self.session_label, it["bead"], self.raw_dir, it["files"]["dat"], self.cal_settings)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "fit_record.json").write_text(cal.record_to_json(res.record))
        write_parquet(res.psd, folder / "psd.parquet")
        fig = cal.write_psd_figure(res.record, res.psd, folder / "psd_fit.png")
        keys = ("fc_clean_hz", "k_pn_nm_clean", "k_per_mw_clean", "power_mw", "equipartition_over_psd",
                "rms_log10_clean", "n_sentinel_frames", "cal_flag", "fit_model", "sigma_noise_nm", "sigma_noise_se_nm")
        return {"figure": str(fig.relative_to(self.dir)), "record": {k: res.record[k] for k in keys if k in res.record},
                "caption": res.caption}

    def _build_calibration_payload(self, it: dict[str, Any], lg: LegacySource | None) -> dict[str, Any]:
        pdir = self.dir / "payloads" / _slug(it["id"])
        if pdir.exists():
            shutil.rmtree(pdir)
        try:
            fit = self._fit_into(it, pdir)
        except (cal.CalibrationError, RuntimeError, ValueError) as exc:
            return {"kind": "none", "error": str(exc), "detail": f"PSD fit failed: {exc}"}
        base = {"dir": str(pdir.relative_to(self.dir)), "figure": fit["figure"], "fit": fit["record"],
                "caption": fit["caption"]}
        if lg is not None:
            lg.sources_used.clear()
            old = lg.cal_payload(it["bead"], self.session_label)
            if old is not None:
                write_parquet(old, pdir / "calibration.parquet")
                flag = str(old["cal_flag"].iloc[0])
                return {**base, "kind": "legacy_calibration", "cal_flag": flag, "sources": dict(lg.sources_used),
                        "detail": f"old calibration row found (cal_flag={flag!r}); raw refit fc = "
                                  f"{fit['record']['fc_clean_hz']:.2f} Hz, k/mW = {fit['record']['k_per_mw_clean']:.4e}"}
        flag = fit["record"]["cal_flag"]
        sig = fit["record"].get("sigma_noise_nm")
        noise = f", noise σ = {sig:.2f} nm" if sig is not None else ""
        return {**base, "kind": "raw_calibration", "cal_flag": flag,
                "detail": f"fc = {fit['record']['fc_clean_hz']:.2f} Hz, k = {fit['record']['k_pn_nm_clean']:.6f} pN/nm, "
                          f"k/mW = {fit['record']['k_per_mw_clean']:.4e}{noise}; flags: {flag or 'none'}"}

    def figure_path(self, item_id: str) -> Path | None:
        """Absolute path of the PSD-fit PNG from the last process step, or None."""
        it = self._item(item_id)
        rel = (it.get("payload") or {}).get("figure")
        return self.dir / rel if rel else None

    def raw_trace(self, item_id: str, *, max_points: int = 4000) -> dict[str, Any]:
        """This item's own raw ``.dat`` (and ``_Voltage.dat``) as decimated plottable series. A file that changed since
        the scan is refused. The item's status is not changed (``preview`` is what marks it viewed)."""
        it = self._item(item_id)
        changed = self.changed_files(item_id)
        if changed:
            raise StagedFileChanged(f"Raw file(s) changed since the scan: {', '.join(changed)}. Scan again.")
        vol = it["files"].get("voltage")
        out = rf.raw_trace(self.raw_dir / it["files"]["dat"], self.raw_dir / vol if vol else None, max_points=max_points)
        out["item"] = item_id
        return out

    def payload_psd(self, item_id: str) -> pd.DataFrame | None:
        """The PSD arrays written by the last ``process`` of a calibration item (the data behind its figure), or None."""
        it = self._item(item_id)
        rel = (it.get("payload") or {}).get("dir")
        if not rel or not (self.dir / rel / "psd.parquet").is_file():
            return None
        return read_parquet(self.dir / rel / "psd.parquet")

    def _raw_run_payload_dir(self, item_id: str) -> Path:
        it = self._item(item_id)
        p = it.get("payload") or {}
        if p.get("kind") != "raw_run":
            raise StagingError(f"{item_id!r} has no processed run proposal yet. Process it first.")
        changed = self.changed_files(item_id)
        if changed:
            raise StagedFileChanged(f"Raw file(s) changed since the scan: {', '.join(changed)}. Scan again.")
        return self.dir / p["dir"]

    def payload_fe(self, item_id: str) -> pd.DataFrame:
        """The full FE table of a run's last ``process`` (the staged proposal). Refused if a raw file changed."""
        return read_parquet(self._raw_run_payload_dir(item_id) / "fe.parquet")

    def payload_cycles(self, item_id: str) -> pd.DataFrame:
        """The cycle rows of a run's last ``process`` (empty for runs without cycles). Refused if a raw file changed."""
        path = self._raw_run_payload_dir(item_id) / "cycles.parquet"
        return read_parquet(path) if path.is_file() else pd.DataFrame()

    def plot(self, item_id: str, out: str | Path | None = None) -> Path:
        """Write the PSD-fit PNG for a calibration item and return its path. The item's status is not changed."""
        it = self._item(item_id)
        if self._effective_type(it) != "calibration" and it["kind"] != "calibration":
            raise StagingError(f"{item_id!r} is not a calibration item; PSD-fit figures are made for calibrations.")
        path = self.figure_path(item_id)
        if path is None or not path.is_file():
            if not it["bead"]:
                raise StagingError(f"{item_id!r} has no bead. Set it with label_keys first.")
            try:
                fit = self._fit_into(it, self.dir / "previews" / _slug(it["id"]))
            except (cal.CalibrationError, RuntimeError, ValueError) as exc:
                raise StagingError(f"PSD fit failed for {item_id!r}: {exc}") from exc
            path = self.dir / fit["figure"]
        self._log(it["id"], "plot", str(path))
        self._save()
        if out is not None:
            out = Path(out)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, out)
            return out
        return path

    def _build_legacy_payload(self, it: dict[str, Any], lg: LegacySource) -> dict[str, Any]:
        pdir = self.dir / "payloads" / _slug(it["id"])
        if pdir.exists():
            shutil.rmtree(pdir)
        lg.sources_used.clear()
        etype = self._effective_type(it)
        if etype is None:
            return {"kind": "none", "detail": "run type not decided yet"}
        res = lg.run_payload(it["bead"], it["tether"], it["run"], self.session_label)
        if res is None:
            return {"kind": "none", "detail": "the old analysis has no outputs for this run; it will be imported as a raw reference only"}
        pdir.mkdir(parents=True)
        counts = {}
        for key, df in res.items():
            if df is not None:
                write_parquet(df, pdir / f"{key}.parquet")
                counts[key] = int(len(df))
        return {"kind": "legacy_run", "dir": str(pdir.relative_to(self.dir)), "rows": counts,
                "sources": dict(lg.sources_used), "detail": f"rows found: {counts}"}

    def label_run_type(self, item_id: str, run_type: str, *, subtype: str | None = None,
                       commanded_rate: float | None = None) -> dict[str, Any]:
        """Set the run type by hand (toolbox names; step_voltage, dynamic and constant are accepted as aliases).

        This is required before approving an item whose type is uncertain. A puppet run needs a subtype.
        """
        try:
            run_type, subtype = rf.normalize_run_type(run_type, subtype)
        except ValueError as exc:
            raise StagingError(str(exc)) from exc
        it = self._item(item_id)
        self._guard_not_committed(it)
        if run_type == "puppet" and subtype is None:
            raise StagingError(f"A puppet run needs a subtype: one of {rf.PUPPET_SUBTYPES}.")
        if subtype == "dynamic" and commanded_rate is None and it["commanded_rate"] is None:
            raise StagingError("A dynamic run needs a commanded rate (params did not give one); pass commanded_rate.")
        it["run_type"], it["run_subtype"], it["type_source"] = run_type, subtype, "manual"
        it["kind"] = "calibration" if run_type == "calibration" else "run"
        if subtype == "dynamic":
            if commanded_rate is not None:
                it["commanded_rate"] = float(commanded_rate)
        else:
            it["commanded_rate"] = None
        label = run_type + (f"/{subtype}" if subtype else "")
        if it["status"] == "approved":  # a changed label has to be approved again
            self._set_status(it, "viewed", "label", f"run_type={label}; approval withdrawn")
        else:
            self._log(it["id"], "label", f"run_type={label}")
        if it["payload"]:
            it["payload"] = None
        self._save()
        return dict(it)

    def label_keys(self, item_id: str, *, bead: str | None = None, tether: str | None = None) -> dict[str, Any]:
        """Set the bead and tether by hand when they could not be read from the names."""
        it = self._item(item_id)
        self._guard_not_committed(it)
        if bead is not None:
            if not rf.bead_from_folder(bead):
                raise StagingError("bead must look like Bead_<N>.")
            it["bead"] = rf.bead_from_folder(bead)
        if tether is not None:
            if not re.match(r"^tether\d+$", tether):
                raise StagingError("tether must look like tether<N>.")
            it["tether"] = tether
        it["flags"] = [f for f in it["flags"] if not (it["bead"] and f.startswith("bead could not")) and
                       not (it["tether"] and f.startswith("tether could not"))]
        if it["status"] == "approved":
            self._set_status(it, "viewed", "label", "keys changed; approval withdrawn")
        else:
            self._log(it["id"], "label", f"bead={it['bead']} tether={it['tether']}")
        self._save()
        return dict(it)

    def approve(self, item_id: str) -> dict[str, Any]:
        """Mark an item as approved for the next commit. The item must have been viewed, and uncertain types need a label."""
        it = self._item(item_id)
        self._guard_not_committed(it)
        if it["status"] == "pending" or not self._was_previewed(it):
            raise StagingError(f"{item_id!r} has not been viewed yet. Preview it before approving.")
        etype, esub = self._effective(it)
        if etype is None:
            raise StagingError(
                f"{item_id!r} has an uncertain run type ({'; '.join(it['flags']) or 'no evidence'}). "
                f"Label it by hand first, with one of {rf.RUN_TYPES}.")
        if not it["bead"]:
            raise StagingError(f"{item_id!r} has no bead. Set it with label_keys first.")
        if it["kind"] == "run" and not it["tether"]:
            raise StagingError(f"{item_id!r} has no tether. Set it with label_keys first.")
        if etype == "puppet" and esub is None:
            raise StagingError(f"{item_id!r} is a puppet run with no subtype. Label it dynamic or constant first.")
        if esub == "dynamic" and it["commanded_rate"] is None:
            raise StagingError(f"{item_id!r} is dynamic but has no commanded rate.")
        changed = self.changed_files(item_id)
        if changed:
            raise StagedFileChanged(f"Raw file(s) changed since the scan: {', '.join(changed)}. Scan again before approving.")
        it["run_type"] = it["run_type"] or etype
        it["run_subtype"] = it.get("run_subtype") or esub
        it["type_source"] = it["type_source"] or "params"
        it["reason"] = ""
        detail = f"run_type={it['run_type']}" + (f"/{it['run_subtype']}" if it["run_subtype"] else "") + f" ({it['type_source']})"
        flag = (it.get("payload") or {}).get("cal_flag")
        if flag:  # approving a flagged calibration is the explicit sign-off; the flag stays on the record
            detail += f"; approved with calibration flag: {flag}"
        self._set_status(it, "approved", "approve", detail)
        self._save()
        return dict(it)

    def _decline(self, item_id: str, status: str, event: str, reason: str) -> dict[str, Any]:
        if not (reason or "").strip():
            raise StagingError(f"A reason is required to {event} an item.")
        it = self._item(item_id)
        self._guard_not_committed(it)
        it["reason"] = reason.strip()
        self._set_status(it, status, event, reason.strip())
        self._save()
        return dict(it)

    def reject(self, item_id: str, reason: str) -> dict[str, Any]:
        """Reject an item (bad data). It stays in the list and can be reviewed and approved later."""
        return self._decline(item_id, "rejected", "reject", reason)

    def skip(self, item_id: str, reason: str) -> dict[str, Any]:
        """Skip an item for now. It stays in the list and can be reviewed and approved later."""
        return self._decline(item_id, "skipped", "skip", reason)

    # ------------------------------------------------------------------ commit
    def commit(self, item_ids: Sequence[str] | None = None, *, notes: str = "") -> dict[str, Any]:
        """Write approved items to the store. Raw files are referenced by path with SHA-256, never copied.

        ``item_ids`` selects a subset of the approved items, and by default every approved, uncommitted item goes in.
        Everything is checked before the first write. Earlier sessions' data and earlier versions are not changed.
        """
        chosen = [it for it in self.data["items"]
                  if (it["id"] in item_ids if item_ids is not None else (it["status"] == "approved" and not it["committed"]))]
        if item_ids is not None:
            missing = set(item_ids) - {i["id"] for i in chosen}
            if missing:
                raise KeyError(f"No such item(s): {sorted(missing)}")
        for it in chosen:
            if it["status"] != "approved":
                raise StagingError(f"{it['id']!r} is {it['status']}, not approved. Only approved items are committed.")
            self._guard_not_committed(it)
        if not chosen:
            raise StagingError("Nothing to commit: there are no approved, uncommitted items.")
        for it in chosen:
            changed = self.changed_files(it["id"])
            if changed:
                raise StagedFileChanged(f"{it['id']!r}: raw file(s) changed since the scan: {', '.join(changed)}.")
        label = self.session_label
        for it in chosen:
            if it["payload"] is None:  # build the proposal now if the item was approved without a process step
                if it["kind"] == "run" and self._legacy_source() is None:
                    it["payload"] = {"kind": "none", "detail": "not processed; committed as a raw-file reference only"}
                else:
                    it["payload"] = self._build_payload(it)
            if it["kind"] == "calibration" and it["payload"]["kind"] not in ("raw_calibration", "legacy_calibration"):
                raise StagingError(f"{it['id']!r}: no calibration to commit ({it['payload'].get('detail', 'no fit')}). "
                                   "Reject or skip it, or fix the file and scan again.")
        exists = label in self.db.list_sessions()
        sess: Session | None = self.db.session(label) if exists else None
        if sess is not None and Path(sess.raw_root).resolve() != self.raw_dir.resolve():
            raise StagingError(
                f"Session {label!r} already references raw root {str(sess.raw_root)!r}, but this import scanned "
                f"{str(self.raw_dir)!r}. Remap the session's raw root first, or scan the same folder.")
        inv_old = sess.read_inventory() if sess is not None else None
        rows, cal_items = [], []
        for it in chosen:
            tether = "" if it["kind"] == "calibration" else it["tether"]
            run = it["run"]
            key = (it["kind"], it["bead"], tether, run)
            in_inventory = inv_old is not None and ((inv_old["kind"] == key[0]) & (inv_old["bead"] == key[1]) &
                                                    (inv_old["tether"] == key[2]) & (inv_old["run"] == key[3])).any()
            if it["kind"] == "calibration":
                cal_items.append(it)  # a calibration may be fitted again: it becomes a new version of that bead
                if in_inventory:
                    continue
            elif in_inventory and it["payload"]["kind"] == "raw_run":
                continue  # processed again from raw: the new version replaces this run's tables, the inventory row stays
            elif in_inventory:
                raise StagingError(f"{it['id']!r} is already in session {label!r}.")
            flags = list(it["flags"])
            rows.append({
                "kind": it["kind"], "bead": it["bead"], "tether": tether, "run": run, "run_type": it["run_type"],
                "run_subtype": it.get("run_subtype"),
                "commanded_rate": it["commanded_rate"] if it["commanded_rate"] is not None else float("nan"),
                "dat_rel": it["files"]["dat"], "voltage_rel": it["files"].get("voltage"),
                "params_rel": it["files"].get("params"),
                "mode_code": (it["params"] or {}).get("mode_code") if it["params"] else None,
                "flags": "; ".join(flags), "import_id": self.import_id, "committed": _now()})
        run_items = [it for it in chosen if it["payload"]["kind"] in ("legacy_run", "raw_run")]
        cal_beads = {it["bead"] for it in cal_items}
        for it in run_items:
            if it["payload"]["kind"] != "raw_run":
                continue
            if it["bead"] in cal_beads:
                raise StagingError(f"{it['id']!r} cannot be committed together with a new {it['bead']} calibration. "
                                   "Commit the calibration first, then process the run with it.")
            want = it["payload"]["calibration"]["cal_version"]
            have = sess.active_calibration_version(it["bead"]) if sess is not None else None
            if have != want:
                raise StagingError(f"{it['id']!r} was processed with {it['bead']} calibration {want}, but the active one is "
                                   f"{have}. Process it again before committing.")
        rel_files = sorted({rel for it in chosen for rel in it["files"].values()})
        # ---- writes
        if sess is None:
            sess = self.db.add_session(label, self.raw_dir, notes=self.data.get("notes", ""), files=rel_files)
        else:
            sess.add_raw_files(rel_files)
        version = None
        if run_items:
            version = self._write_version(sess, run_items, notes)
        cal_versions = {}
        for it in cal_items:
            cal_versions[it["id"]] = self._commit_calibration(sess, it)
        if rows:
            inv = pd.DataFrame(rows)
            inv["mode_code"] = pd.array(inv["mode_code"], dtype="Int64")
            sess.append_inventory(inv)
        for it in chosen:
            v = cal_versions.get(it["id"]) or (version if it in run_items else None)
            it["committed"] = {"time": _now(), "version": v, "session": label}
            self._log(it["id"], "commit", f"session={label} version={v}")
        self._save()
        return {"session": label, "committed": [i["id"] for i in chosen], "version": version,
                "n_calibrations": len(cal_items), "calibration_versions": cal_versions, "n_raw_files": len(rel_files)}

    def _commit_calibration(self, sess: Session, it: dict[str, Any]) -> str:
        """Write one approved calibration as a new version of its bead, with the PSD-fit PNG and arrays."""
        pdir = self.dir / it["payload"]["dir"]
        fit = json.loads((pdir / "fit_record.json").read_text())
        if it["payload"]["kind"] == "legacy_calibration":
            rec = read_parquet(pdir / "calibration.parquet").iloc[0].to_dict()
            rec.update({"figure_source": "raw refit of the same file (preview of the imported values)",
                        "refit_fc_clean_hz": fit["fc_clean_hz"], "refit_k_per_mw_clean": fit["k_per_mw_clean"],
                        "refit_cal_flag": fit["cal_flag"]})
        else:
            rec = fit
        rec.update({"import_id": self.import_id, "approved_item": it["id"],
                    "figure_caption": fit["figure_caption"] if it["payload"]["kind"] == "raw_calibration"
                    else "Imported values; figure is a raw refit of the same file. " + fit["figure_caption"]})
        return sess.add_calibration_version(rec, figure=pdir / "psd_fit.png", psd=read_parquet(pdir / "psd.parquet"))

    def _write_version(self, sess: Session, run_items: list[dict[str, Any]], notes: str) -> str:
        cycles, metas, tables = [], [], {}
        raw_items = sorted((it for it in run_items if it["payload"]["kind"] == "raw_run"), key=_run_order)
        legacy_items = [it for it in run_items if it["payload"]["kind"] == "legacy_run"]
        replaced = {(it["bead"], it["run"]) for it in raw_items}
        prev = sess.active_version()
        runs_replaced: set[str] = set()
        if prev is not None:  # a new version carries forward everything already in the active one
            info = sess.processing_info(prev)
            for t in info["tables"]:
                df = sess.read_table(t["name"], prev)
                if t["name"] in ("cycles", "runs_meta"):
                    if replaced and {"bead", "run"} <= set(df.columns):
                        keep = ~pd.Series(list(zip(df["bead"], df["run"])), index=df.index).isin(replaced)
                        runs_replaced |= {f"{b}/{r}" for b, r in zip(df.loc[~keep, "bead"], df.loc[~keep, "run"])}
                        df = df[keep]
                    (cycles if t["name"] == "cycles" else metas).append(df)
                elif t["name"] in ("rupture_table", "run_summary", "constant_lifetimes"):
                    continue  # rebuilt below from the full cycle table
                else:
                    tables[t["name"]] = df
        sources: dict[str, str] = {}
        calib: dict[str, Any] = {}
        templates: dict[str, list[str]] = {}
        for it in legacy_items + raw_items:
            pdir = self.dir / it["payload"]["dir"]
            sources.update(it["payload"].get("sources", {}))
            if it["payload"]["kind"] == "raw_run":
                c = it["payload"]["calibration"]
                calib[it["bead"]] = {"cal_version": c["cal_version"], "k_per_mw_clean": c["k_per_mw_clean"],
                                     "cal_flag": c["cal_flag"], "file": c["file"]}
                if it["payload"].get("template_runs"):
                    templates[it["id"]] = it["payload"]["template_runs"]
            if (pdir / "fe.parquet").is_file():
                tables[proc.fe_table_name(it["bead"], it["run"]) if it["payload"]["kind"] == "raw_run"
                       else f"fe/{it['bead']}_{it['run']}"] = read_parquet(pdir / "fe.parquet")
            if (pdir / "cycles.parquet").is_file():
                cycles.append(read_parquet(pdir / "cycles.parquet"))
            if (pdir / "meta.parquet").is_file():
                metas.append(read_parquet(pdir / "meta.parquet"))
        all_cycles = _concat_rows(cycles)
        if all_cycles is not None:
            tables["cycles"] = all_cycles
        all_meta = _concat_rows(metas)
        if all_meta is not None:
            tables["runs_meta"] = all_meta
        params: dict[str, Any] = {
            "import_id": self.import_id, "carried_forward_from": prev,
            "runs_added": [i["id"] for i in legacy_items + raw_items], "source_sha256": sources,
        }
        if raw_items:
            if all_cycles is not None and len(all_cycles):
                table, summary = proc.build_rupture_tables(all_cycles, self.session_label)
                tables["rupture_table"] = table
                tables["run_summary"] = summary
                tables["constant_lifetimes"] = proc.build_constant_lifetimes(table)
            settings = {json.dumps(i["payload"]["settings"], sort_keys=True) for i in raw_items}
            if len(settings) != 1:
                raise StagingError("The runs in this commit were processed with different settings. Process them again.")
            params.update({
                "source": "raw_processing" if not legacy_items else "legacy_import+raw_processing",
                "recomputed": True, "method": proc.METHOD, "settings": json.loads(settings.pop()),
                "calibration": calib, "runs_replaced": sorted(runs_replaced), "template_runs": templates,
                "lifetime_policy": proc.LIFETIME_POLICY,
                "note": "FE traces, events and loading rates were computed from raw with each bead's own active calibration.",
            })
            if legacy_items:
                params["legacy_root"] = self.data["legacy"]["root"]
        else:
            params.update({
                "source": "legacy_import", "recomputed": False, "legacy_root": self.data["legacy"]["root"],
                "note": "Tables were read from the earlier script-based analysis and not recomputed.",
            })
        return sess.new_processing_version(params, tables, notes=notes or f"import {self.import_id}")
