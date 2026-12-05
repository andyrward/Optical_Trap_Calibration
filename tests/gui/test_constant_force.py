"""Constant-force lifetime policy (PR 5) on synthetic holds: hold start, ruptured-hold lifetimes, survived holds,
events before hold start, events inside the settle, already-open holds, hold mean force and the lifetime table."""

import numpy as np
import pandas as pd
import pytest

from optical_trap_gui.core import processing as proc

from . import synthetic_processing as sp

SESSION = "2026-01-05"
EVENT_SAMPLES = 3  # detected event within 3 frames of the constructed jump
MIXED = "tether1_ppt_constant_mixed"
# cycles: 0 rupture 0.8 s into the hold, 1 event on the approach ramp, 2 already open, 3 survived,
# 4 rupture 5 ms into the hold (inside the 10 ms settle), 5 rupture 0.5 s into the hold
MIXED_CYCLES = (0.8, "ramp", "open", None, 0.005, 0.5)
DT_2K5 = 0.0004  # 2.5 kHz instead of the instrument's 0.71 ms


@pytest.fixture(scope="module")
def raw(tmp_path_factory):
    root = tmp_path_factory.mktemp("const_raw")
    truth = {
        "mixed": sp.puppet_constant(root / "Bead_2", stem=MIXED, rupture_after_s=MIXED_CYCLES, seed=8),
        "fast": sp.puppet_constant(root / "Bead_2", stem="tether1_ppt_constant_2k5", rupture_after_s=(0.8, None),
                                   seed=9, dt=DT_2K5),
    }
    return root, truth


def process(raw, stem):
    root, _ = raw
    return proc.RunProcessor(SESSION, root).process("Bead_2", f"Bead_2/{stem}.dat", sp.calibration_record(SESSION, "Bead_2"),
                                                    "puppet", "constant")


@pytest.fixture(scope="module")
def mixed(raw):
    return process(raw, MIXED)


def _expected_hold_start(res, cycle):
    """First frame of the cycle at its lowest measured voltage, within 0.005 V (from the stored FE trace)."""
    fe = res.fe[res.fe["cycle"] == cycle]
    v = fe["voltage_v"].to_numpy()
    return float(fe["time_s"].to_numpy()[np.argmax(v <= v.min() + 0.005)])


def test_hold_start_is_the_first_frame_at_the_lowest_measured_voltage(raw, mixed):
    c = mixed.cycles_frame()
    for cyc in range(len(MIXED_CYCLES)):
        assert c.loc[cyc, "hold_start_s"] == _expected_hold_start(mixed, cyc), cyc
    assert (c["step3_V_measured"] == 6.78).all() and (c["commanded_step3_V_params"] == 6.78).all()


def test_lifetime_only_for_holds_that_ruptured(raw, mixed):
    truth = raw[1]["mixed"].events
    c = mixed.cycles_frame()
    assert list(c["event"]) == [True, True, False, False, True, True]
    for cyc in (0, 4, 5):
        r = c.loc[cyc]
        assert abs(r.event_time_s - truth[cyc]["time_s"]) <= EVENT_SAMPLES * sp.DT + 1e-9
        assert r.lifetime_s == r.event_time_s - r.hold_start_s and r.lifetime_s > 0
        assert r.censored == False  # noqa: E712
    # survived hold: no lifetime, censored stays as the "survived" label, still classified zipped
    sv = c.loc[3]
    assert pd.isna(sv.lifetime_s) and sv.censored == True and not sv.already_open  # noqa: E712
    assert sv.hold_duration_s == pytest.approx(truth[3]["hold_duration_s"], abs=5 * sp.DT)
    # already open for the whole cycle: no event and no lifetime
    op = c.loc[2]
    assert op.already_open and pd.isna(op.lifetime_s) and pd.isna(op.censored)


def test_event_before_hold_start_is_labelled_without_lifetime(raw, mixed):
    truth = raw[1]["mixed"].events[1]
    r = mixed.cycles_frame().loc[1]
    assert r.event and r.event_before_hold_start == True and pd.isna(r.lifetime_s)  # noqa: E712
    assert abs(r.event_time_s - truth["time_s"]) <= EVENT_SAMPLES * sp.DT + 1e-9
    assert r.event_minus_hold_start_s == r.event_time_s - r.hold_start_s < 0
    assert pd.isna(r.hold_mean_force_pn) and r.hold_force_after_event_pn == pytest.approx(5.0, abs=0.2)


def test_event_inside_settle_keeps_lifetime_and_has_no_hold_mean(mixed):
    r = mixed.cycles_frame().loc[4]
    assert 0 < r.lifetime_s < proc.ProcessingSettings().hold_settle_s
    assert pd.isna(r.hold_mean_force_pn)


def test_hold_mean_force(mixed):
    c = mixed.cycles_frame()
    for cyc in (0, 3, 5):
        assert c.loc[cyc, "hold_mean_force_pn"] == pytest.approx(8.0, abs=0.05)
    assert c.loc[2, "hold_mean_force_pn"] == pytest.approx(5.0, abs=0.05)  # already open: open-branch force


def test_lifetime_table_and_summary(mixed):
    cycles = mixed.cycles_frame().copy()
    cycles["censored"] = cycles["censored"].astype("boolean")
    tab, summary = proc.build_rupture_tables(cycles, SESSION)
    lt = proc.build_constant_lifetimes(tab)
    assert list(lt.columns) == proc.CONSTANT_LIFETIME_COLUMNS
    assert list(lt["cycle"]) == [0, 4, 5]
    assert lt["lifetime_s"].tolist() == tab.loc[tab.cycle.isin([0, 4, 5]), "lifetime_s"].tolist()
    assert "event_before_hold_start" in tab.loc[tab.cycle == 1, "qc_flags"].iloc[0]
    s = summary.iloc[0]
    c = mixed.cycles_frame()
    # survived holds are not listed; the event before hold start stays as "nan"; already open is left out
    assert s.lifetimes_s == ", ".join(["%.3f" % c.loc[0, "lifetime_s"], "nan", "%.3f" % c.loc[4, "lifetime_s"],
                                       "%.3f" % c.loc[5, "lifetime_s"]])
    assert "+" not in s.lifetimes_s
    assert (s.n_censored, s.n_event_before_hold_start, s.n_already_open, s.n_events) == (1, 1, 1, 4)
    assert proc.build_constant_lifetimes(pd.DataFrame()).columns.tolist() == proc.CONSTANT_LIFETIME_COLUMNS


def test_lifetime_table_and_summary_with_numpy_bool_censored(mixed):
    """The same table and summary when ``censored`` holds numpy.bool_ values in an object column (as rows built one by
    one can): survived holds stay out of lifetimes_s and constant_lifetimes for that type too."""
    ref = mixed.cycles_frame().copy()
    ref["censored"] = ref["censored"].astype("boolean")
    ref_tab, ref_summary = proc.build_rupture_tables(ref, SESSION)
    cycles = mixed.cycles_frame().copy()
    cycles["censored"] = pd.Series([np.bool_(v) if not pd.isna(v) else None for v in cycles["censored"]], dtype=object,
                                   index=cycles.index)
    assert any(isinstance(v, np.bool_) for v in cycles["censored"])
    tab, summary = proc.build_rupture_tables(cycles, SESSION)
    lt = proc.build_constant_lifetimes(tab)
    assert list(lt["cycle"]) == [0, 4, 5]
    assert lt["lifetime_s"].tolist() == proc.build_constant_lifetimes(ref_tab)["lifetime_s"].tolist()
    assert summary.iloc[0].lifetimes_s == ref_summary.iloc[0].lifetimes_s and "+" not in summary.iloc[0].lifetimes_s
    assert summary.iloc[0].n_censored == 1


def test_different_sample_rate_uses_the_measured_sample_interval(raw):
    """At 2.5 kHz the hold-mean window ends 2 measured samples (0.8 ms) before the event, not 2 x 0.71 ms."""
    res = process(raw, "tether1_ppt_constant_2k5")
    truth = raw[1]["fast"].events
    c = res.cycles_frame()
    assert list(c["event"]) == [True, False]
    r = c.loc[0]
    assert abs(r.event_time_s - truth[0]["time_s"]) <= EVENT_SAMPLES * DT_2K5 + 1e-9
    assert r.lifetime_s == r.event_time_s - r.hold_start_s == pytest.approx(0.8, abs=5 * DT_2K5)
    assert pd.isna(c.loc[1, "lifetime_s"]) and c.loc[1, "censored"] == True  # noqa: E712
    fe = res.fe[(res.fe["cycle"] == 0) & res.fe["valid"]]
    t, f = fe["time_s"].to_numpy(), fe["force_pN"].to_numpy()
    dt = float(np.median(np.diff(res.fe["time_s"].to_numpy())))
    assert dt == pytest.approx(DT_2K5, rel=1e-6)
    settle = r.hold_start_s + proc.ProcessingSettings().hold_settle_s

    def window_mean(sample_dt):
        return float(np.mean(f[(t >= settle) & (t < r.event_time_s - 2 * sample_dt)]))

    assert r.hold_mean_force_pn == window_mean(dt)
    assert r.hold_mean_force_pn != window_mean(0.00071)  # the old hard-coded interval would give another mean
