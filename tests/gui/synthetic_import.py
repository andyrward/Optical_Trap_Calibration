"""Synthetic raw and legacy-output folders for the importer tests. No experimental data is used."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

SCHEDULE_DYNAMIC = "3\t3\t3\t3\n9.17\t5\t8000\t1\n7.2\t0.1\t8000\t2\n6.0\t0.1\t{rate}\t3\n7.2\t0.1\t1000\t4\n9.17\t1\t8000\t5\n"
SCHEDULE_CONSTANT = "3\t3\t3\t3\n9.17\t5\t8000\t1\n7.2\t0.1\t8000\t2\n6.78\t5.0\t8000\t3\n7.2\t0.1\t4000\t4\n9.17\t1\t8000\t5\n"
STEPS = "1\t1\t1\t1\n9.5\t8.4\t6.0\t5.0\n"
CAL = "0.000\n"


def write_run(folder: Path, stem: str, params: str | None, *, voltage: bool = True, n: int = 30, seed: int = 0) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    t = np.arange(n) / 1400.0
    rows = [f"{t[i]:.5f}\t" + "\t".join(f"{v:.5f}" for v in rng.normal(size=6)) for i in range(n)]
    (folder / f"{stem}.dat").write_text("\r\n".join(rows) + "\r\n")
    if voltage:
        (folder / f"{stem}_Voltage.dat").write_text(",".join(f"{v:.3f}" for v in rng.uniform(5, 10, size=2 * n)))
    if params is not None:
        (folder / f"{stem}_params.dat").write_text(params.replace("\n", "\r\n"))


def make_raw(root: Path) -> Path:
    b1, b2 = root / "Bead_1", root / "Bead_2"
    write_run(b1, "cal100mw", CAL, seed=1)
    write_run(b2, "cal100mw", CAL, seed=2)
    write_run(b2, "tether1_ppt_100", SCHEDULE_DYNAMIC.format(rate=100), seed=3)
    write_run(b2, "tether1_ppt_1000", SCHEDULE_DYNAMIC.format(rate=1000), seed=4)
    write_run(b2, "tether1_target", STEPS, seed=5)
    write_run(b2, "tether2_ppt_constant", SCHEDULE_CONSTANT, seed=6)
    write_run(b2, "tether1_mystery", None, voltage=False, seed=7)
    (root / "Bead_2_Notes.txt").write_text("synthetic notes")
    return root


def make_legacy(root: Path, session_value: str = "2026-11-19") -> Path:
    """Old-style outputs for Bead_2 ppt_100 and ppt_1000, plus one row set from another session that must be ignored."""
    (root / "fe_data").mkdir(parents=True)
    (root / "results").mkdir()
    (root / "calibration").mkdir()
    for stem, rate in (("tether1_ppt_100", 100.0), ("tether1_ppt_1000", 1000.0)):
        fe = pd.DataFrame({"session": session_value, "bead": "Bead_2", "tether": "tether1", "run": stem,
                           "time_s": np.arange(5) / 1400.0, "force_pN": np.linspace(1, 9, 5), "cal_flag": "B2_cal_refit"})
        fe.to_csv(root / "fe_data" / f"Bead_2_{stem}_fe.csv.gz", index=False)
        meta = {"session": session_value, "bead": "Bead_2", "tether": "tether1", "run": stem, "params_mode_code": 3,
                "schedule": [[9.17, 5.0, 8000.0, 1.0]], "cal_flag": "B2_cal_refit", "k_per_mw_track1": 6.0e-5,
                "params": {"det_drop_pn": 1.5}}
        (root / "fe_data" / f"Bead_2_{stem}_meta.json").write_text(json.dumps(meta))
    cycles = []
    for sess, stem in ((session_value, "tether1_ppt_100"), (session_value, "tether1_ppt_100"),
                       (session_value, "tether1_ppt_1000"), ("2099-01-01", "tether1_ppt_100")):
        cycles.append({"session": sess, "bead": "Bead_2", "tether": "tether1", "run": stem, "cycle": len(cycles),
                       "experiment_type": "dynamic", "commanded_rate_param": 100.0, "cal_flag": "B2_cal_refit",
                       "event": True, "rupture_force_pn": 8.0 + len(cycles)})
    pd.DataFrame(cycles).to_csv(root / "results" / "_all_cycles_raw.csv", index=False)
    pd.DataFrame({"bead": ["Bead_1", "Bead_2"], "file": ["Bead_1/cal100mw.dat", "Bead_2/cal100mw.dat"],
                  "k_per_mw_clean": [5.0e-5, 6.0e-5], "power_mw": [101.3, 101.3]}
                 ).to_csv(root / "calibration" / "calibration_track1_per_bead.csv", index=False)
    return root
