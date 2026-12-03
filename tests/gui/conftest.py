import numpy as np
import pandas as pd
import pytest


@pytest.fixture
def raw_tree(tmp_path):
    """A small synthetic raw folder with two beads. No experimental data is used."""
    root = tmp_path / "raw_original"
    rng = np.random.default_rng(0)
    for bead in ("Bead_2", "Bead_3"):
        d = root / bead
        d.mkdir(parents=True)
        for name in ("tether1_ppt_100.dat", "tether1_ppt_100_Voltage.dat", "tether1_ppt_100_params.dat", "cal100mw.dat"):
            (d / name).write_text("\n".join("\t".join(f"{v:.5f}" for v in rng.normal(size=4)) for _ in range(20)))
    (root / "notes.txt").write_text("not a .dat file")
    return root


@pytest.fixture
def db(tmp_path):
    from optical_trap_gui.core import Database

    return Database.create(tmp_path / "otc_db", local_overrides_path=tmp_path / "local_overrides.json")


def cycles_frame(bead="Bead_2", tether="tether1", run="tether1_ppt_100", n=3):
    return pd.DataFrame({"bead": bead, "tether": tether, "run": run, "cycle": range(n),
                         "rupture_force_pn": [7.0 + i for i in range(n)]})
