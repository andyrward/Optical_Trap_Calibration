import pytest

from optical_trap_gui.core import rawfiles as rf

from .synthetic_import import CAL, SCHEDULE_CONSTANT, SCHEDULE_DYNAMIC, STEPS, write_run


def _params(tmp_path, text):
    p = tmp_path / "x_params.dat"
    p.write_text(text.replace("\n", "\r\n"))
    return rf.read_params(p)


def test_read_params_modes(tmp_path):
    p = _params(tmp_path, SCHEDULE_DYNAMIC.format(rate=100))
    assert p.mode_code == 3 and len(p.rows) == 5 and p.rows[2] == [6.0, 0.1, 100.0, 3.0]
    assert _params(tmp_path, STEPS).mode_code == 1
    assert _params(tmp_path, CAL).mode_code == 0


def test_read_params_problems(tmp_path):
    assert not _params(tmp_path, "").readable
    assert not _params(tmp_path, "a\tb\n").readable
    assert not rf.read_params(tmp_path / "missing.dat").readable
    assert _params(tmp_path, "3\t1\t3\t3\n1\t2\t3\t4\n").mode_code is None


@pytest.mark.parametrize("stem,text,expected,subtype", [
    ("tether1_ppt_100", SCHEDULE_DYNAMIC.format(rate=100), "puppet", "dynamic"),
    ("tether2_ppt_constant_5pN", SCHEDULE_CONSTANT, "puppet", "constant"),
    ("tether1_target", STEPS, "tether_formation", None),
    ("tether1_osc", "2\t2\t2\t2\n6.0\t2.0\t8.0\t2.0\n", "oscillator", None),
    ("cal100mw", CAL, "calibration", None),
    ("Bead1_Cal100mw", CAL, "calibration", None),
])
def test_detect_confident(tmp_path, stem, text, expected, subtype):
    d = rf.detect_run_type(stem, _params(tmp_path, text))
    assert (d.suggested_type, d.suggested_subtype, d.uncertain) == (expected, subtype, False) and d.reasons == []


def test_run_type_names_match_the_toolbox():
    import optical_trap_toolbox as tb

    src = open(tb.__file__).read()
    for code, name in enumerate(rf.RUN_TYPES):
        assert f'{code}: "{name}"' in src


@pytest.mark.parametrize("given,expected", [
    (("step_voltage", None), ("tether_formation", None)),
    (("dynamic", None), ("puppet", "dynamic")),
    (("constant", None), ("puppet", "constant")),
    (("puppet", "constant"), ("puppet", "constant")),
    (("puppet", None), ("puppet", None)),
    (("oscillator", None), ("oscillator", None)),
])
def test_normalize_run_type_aliases(given, expected):
    assert rf.normalize_run_type(*given) == expected


@pytest.mark.parametrize("given", [("mystery", None), ("puppet", "fast"), ("tether_formation", "dynamic"),
                                   ("dynamic", "constant")])
def test_normalize_run_type_rejects(given):
    with pytest.raises(ValueError):
        rf.normalize_run_type(*given)


def test_dynamic_rate_comes_from_params_not_the_name(tmp_path):
    d = rf.detect_run_type("tether1_ppt", _params(tmp_path, SCHEDULE_DYNAMIC.format(rate=1000)))
    assert (d.suggested_type, d.suggested_subtype, d.commanded_rate) == ("puppet", "dynamic", 1000.0)


@pytest.mark.parametrize("stem,text", [
    ("tether1_ppt_100", SCHEDULE_CONSTANT),                       # name says ramp rate, params say long hold
    ("tether2_ppt_constant", SCHEDULE_DYNAMIC.format(rate=100)),  # name says constant, params say short hold
    ("tether1_ppt_100", "3\t3\t3\t3\n9\t5\t8000\t1\n7\t0.1\t8000\t2\n6\t0.7\t100\t3\n"),  # hold between the ranges
    ("tether1_ppt_100", "3\t3\t3\t3\n9\t5\t8000\t1\n"),           # too few schedule rows
    ("tether1_x", "7\t7\t7\t7\n1\t2\t3\t4\n"),                    # unknown mode
    ("tether1_x", "3\t1\t3\t3\n1\t2\t3\t4\n"),                    # disagreeing mode codes
    ("cal100mw", STEPS),                                          # cal name, run params
    ("tether1_ppt_100", CAL),                                     # run name, cal params
])
def test_detect_uncertain(tmp_path, stem, text):
    d = rf.detect_run_type(stem, _params(tmp_path, text))
    assert d.uncertain and d.reasons


def test_detect_without_params_is_uncertain():
    d = rf.detect_run_type("tether1_mystery", None)
    assert d.suggested_type is None and d.uncertain and "no _params.dat" in d.reasons[0]


def test_dat_and_voltage_summaries(tmp_path):
    write_run(tmp_path, "r", None, n=50)
    s = rf.dat_summary(tmp_path / "r.dat")
    assert s["n_rows"] == 50 and s["n_columns"] == 7 and s["t_start"] == 0.0
    assert s["sample_rate_hz"] == pytest.approx(1400.0, rel=1e-3)
    assert rf.voltage_summary(tmp_path / "r_Voltage.dat")["n_fields"] == 100
    (tmp_path / "nonl.dat").write_text("0.0\t1\n0.5\t2")  # no final newline
    assert rf.dat_summary(tmp_path / "nonl.dat")["n_rows"] == 2
    (tmp_path / "empty.dat").write_text("")
    assert rf.dat_summary(tmp_path / "empty.dat")["n_rows"] == 0
