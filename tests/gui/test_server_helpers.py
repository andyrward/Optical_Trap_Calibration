"""Library helpers added for the local app (PR 7): writing the configured database root, and decimating a raw trace
for plotting. Synthetic files only."""

import numpy as np

from optical_trap_gui.core import config as cfg
from optical_trap_gui.core.rawfiles import raw_trace

from .synthetic_import import write_cal


def test_write_db_root_keeps_other_keys_and_creates_no_database(tmp_path, monkeypatch):
    monkeypatch.delenv(cfg.DB_ROOT_ENV_VAR, raising=False)
    conf = tmp_path / "c" / "config.toml"
    conf.parent.mkdir()
    conf.write_text('db_root = "/old"\nother = "kept"\nn = 3\n')
    target = tmp_path / "Reports" / cfg.INTENDED_DB_SUBFOLDER
    assert cfg.write_db_root(target, conf) == conf
    got = cfg.read_config(conf)
    assert got == {"db_root": str(target), "other": "kept", "n": 3}
    assert cfg.resolve_db_root(config_path=conf) == target
    assert not target.exists() and not (conf.parent / "config.toml.tmp").exists()
    assert cfg.INTENDED_DB_PATH.endswith("DNA_Calipers/Reports/OTC_Database")


def test_write_db_root_identifies_key_that_cannot_be_serialized(tmp_path):
    conf = tmp_path / "config.toml"
    conf.write_text('db_root = "/old"\nunsupported = ["array"]\n')
    try:
        cfg.write_db_root(tmp_path / "new", conf)
    except ValueError as exc:
        assert "unsupported" in str(exc)
    else:
        raise AssertionError("expected unsupported TOML value to raise")


def test_raw_trace_keeps_spikes_when_decimating_and_reads_power(tmp_path):
    write_cal(tmp_path / "Bead_2", k=0.01013, fc=60.0, n=8192, seed=10)
    dat = tmp_path / "Bead_2" / "cal100mw.dat"
    d = np.loadtxt(dat)
    d[5000, 1] = d[5000, 3] = 9999.0  # a single-sample spike must survive decimation
    np.savetxt(dat, d, delimiter="\t")
    full = raw_trace(dat, max_points=100000)
    assert not full["decimated"] and full["n_points"] == 8192
    assert full.get("power_mw") is None  # no _Voltage.dat given: no power series is invented
    small = raw_trace(dat, tmp_path / "Bead_2" / "cal100mw_Voltage.dat", max_points=400)
    assert small["decimated"] and small["n_points"] <= 400 and max(small["track1_nm"]) == 9999.0
    assert np.all(np.diff(small["time_s"]) > 0)
    assert set(small["power_mw"]) == {101.3}
