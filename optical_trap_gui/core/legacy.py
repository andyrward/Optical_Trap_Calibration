"""Read the outputs of the earlier script-based 9NT analysis so they can be staged and imported as processing version output.

The tables are read as they are and are not recomputed. The importer records the SHA-256 of every source file it used.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from .manifest import sha256_file


class LegacySourceError(ValueError):
    pass


def _flatten_meta(meta: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in meta.items():
        out[k] = json.dumps(v, sort_keys=True) if isinstance(v, (dict, list)) else v
    return out


@dataclass
class LegacySource:
    """A folder holding ``fe_data/`` and ``results/`` (and usually ``calibration/``) from the earlier analysis.

    ``session_value`` is the text in the old tables' ``session`` column (it defaults to the new session label). A table
    without a ``session`` column is taken to belong to this session as a whole.
    """

    root: Path
    session_value: str
    cal_csv: Path | None = None
    sources_used: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        if not self.root.is_dir():
            raise LegacySourceError(f"Legacy folder {str(self.root)!r} does not exist.")
        if self.cal_csv is None:
            for base in (self.root / "calibration", self.root.parent / "calibration"):
                hits = sorted(base.glob("calibration_track1_per_bead*.csv")) if base.is_dir() else []
                if hits:
                    self.cal_csv = hits[0]
                    break
        elif not Path(self.cal_csv).is_file():
            raise LegacySourceError(f"Calibration CSV {str(self.cal_csv)!r} does not exist.")
        else:
            self.cal_csv = Path(self.cal_csv)

    # ---------------------------------------------------------------- paths
    def fe_path(self, bead: str, stem: str) -> Path:
        return self.root / "fe_data" / f"{bead}_{stem}_fe.csv.gz"

    def meta_path(self, bead: str, stem: str) -> Path:
        return self.root / "fe_data" / f"{bead}_{stem}_meta.json"

    def cycles_path(self) -> Path | None:
        for name in ("_all_cycles_raw.csv", "rupture_table_9NT.csv"):
            p = self.root / "results" / name
            if p.is_file():
                return p
        return None

    def describe(self) -> dict[str, Any]:
        return {"root": str(self.root), "session_value": self.session_value,
                "cal_csv": str(self.cal_csv) if self.cal_csv else None,
                "cycles_table": str(self.cycles_path()) if self.cycles_path() else None,
                "n_fe_files": len(list((self.root / "fe_data").glob("*_fe.csv.gz"))) if (self.root / "fe_data").is_dir() else 0}

    def _note(self, path: Path) -> None:
        self.sources_used[str(path)] = sha256_file(path)

    def _session_filter(self, df: pd.DataFrame) -> pd.DataFrame:
        if "session" in df.columns:
            df = df[df["session"].astype(str) == str(self.session_value)]
        return df

    # ---------------------------------------------------------------- payloads
    def run_available(self, bead: str, stem: str) -> bool:
        return self.fe_path(bead, stem).is_file() or self.meta_path(bead, stem).is_file()

    def run_payload(self, bead: str, tether: str, stem: str, session: str) -> dict[str, Any] | None:
        """The old FE table, meta and cycle rows of one run, or None if the old analysis has nothing for it."""
        fe_p, meta_p = self.fe_path(bead, stem), self.meta_path(bead, stem)
        fe = meta = cycles = None
        if fe_p.is_file():
            fe = self._session_filter(pd.read_csv(fe_p, low_memory=False))
            fe = fe[(fe["bead"] == bead) & (fe["run"] == stem)].copy() if {"bead", "run"} <= set(fe.columns) else fe
            fe["session"] = session
            self._note(fe_p)
        if meta_p.is_file():
            raw = json.loads(meta_p.read_text())
            if str(raw.get("session", self.session_value)) != str(self.session_value):
                raise LegacySourceError(f"{meta_p.name} belongs to session {raw.get('session')!r}, not {self.session_value!r}.")
            row = _flatten_meta(raw)
            row.update({"session": session, "bead": bead, "tether": tether, "run": stem, "source": "legacy_import"})
            meta = pd.DataFrame([row])
            self._note(meta_p)
        cp = self.cycles_path()
        if cp is not None:
            allc = pd.read_csv(cp, low_memory=False)
            allc = self._session_filter(allc)
            cycles = allc[(allc["bead"] == bead) & (allc["run"] == stem)].copy()
            cycles["session"] = session
            if len(cycles):
                self._note(cp)
            else:
                cycles = None
        if fe is None and meta is None and cycles is None:
            return None
        return {"fe": fe, "meta": meta, "cycles": cycles}

    def cal_flags_for_bead(self, bead: str) -> list[str]:
        """Distinct non-empty ``cal_flag`` values the old analysis wrote for this bead (meta files, then cycle rows)."""
        flags: set[str] = set()
        fe_dir = self.root / "fe_data"
        for mp in sorted(fe_dir.glob(f"{bead}_*_meta.json")) if fe_dir.is_dir() else []:
            m = json.loads(mp.read_text())
            if m.get("bead") == bead and str(m.get("cal_flag") or "").strip():
                flags.add(str(m["cal_flag"]).strip())
                self._note(mp)
        cp = self.cycles_path()
        if cp is not None:
            self._note(cp)
            c = self._session_filter(pd.read_csv(cp, usecols=lambda x: x in ("session", "bead", "cal_flag"), low_memory=False))
            if "cal_flag" in c.columns:
                for v in c.loc[c["bead"] == bead, "cal_flag"].dropna().astype(str):
                    if v.strip():
                        flags.add(v.strip())
        return sorted(flags)

    def cal_payload(self, bead: str, session: str) -> pd.DataFrame | None:
        """The old per-bead calibration row, keyed by session and bead. The 11/19 ``CAL_FLAG`` stays on Bead 2 only."""
        if self.cal_csv is None:
            return None
        df = self._session_filter(pd.read_csv(self.cal_csv))
        row = df[df["bead"] == bead].copy()
        if row.empty:
            return None
        self._note(Path(self.cal_csv))
        row["session"] = session
        flags = self.cal_flags_for_bead(bead)
        if "cal_flag" not in row.columns or row["cal_flag"].isna().all():
            row["cal_flag"] = "; ".join(flags)
        else:
            row["cal_flag"] = row["cal_flag"].fillna("").astype(str)
        row["source"] = "legacy_import"
        cols = ["session", "bead"] + [c for c in row.columns if c not in ("session", "bead")]
        return row[cols].reset_index(drop=True)
