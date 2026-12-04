"""Processing core on synthetic traces: FE for every run type, rupture detection, loading rate, calibration rules."""

import json

import numpy as np
import pandas as pd
import pytest

from optical_trap_gui.core import CalibrationError, CalibrationMissing, ProcessingError, ProcessingSettings
from optical_trap_gui.core import processing as proc

from . import synthetic_processing as sp

SESSION = "2026-01-05"
FE_COLUMNS = ["session", "bead", "tether", "run", "time_s", "cycle", "segment", "phase", "voltage_v", "power_mw",
              "k_eff_pn_per_nm", "trap1_nm", "force_ref_nm", "force_pN", "extension_nm_raw", "extension_nm", "valid",
              "k_per_mw_track1", "cal_flag"]
# stated tolerances for the synthetic checks
EVENT_SAMPLES = 3  # detected event within 3 frames (2.1 ms) of the constructed jump
FORCE_TOL_PN = 0.3  # rupture force (mean over [ev-16, ev-2)) within 0.3 pN of the constructed force at the jump
LR_REL_TOL = 0.08  # loading rate within 8 % of the constructed 12 pN/s ramp


@pytest.fixture(scope="module")
def raw(tmp_path_factory):
    root = tmp_path_factory.mktemp("proc_raw")
    truth = {
        "dyn": sp.puppet_dynamic(root / "Bead_2"),
        "const": sp.puppet_constant(root / "Bead_2"),
        "tf": sp.tether_formation(root / "Bead_2"),
        "osc": sp.oscillator(root / "Bead_2"),
    }
    sp.puppet_dynamic(root / "Bead_3", stem="tether1_ppt_2500", rate=2500, seed=7)
    return root, truth


def cal(bead="Bead_2", **kw):
    return sp.calibration_record(SESSION, bead, **kw)


def run(raw, stem, rtype, sub=None, bead="Bead_2", settings=None, calrec=None):
    root, _ = raw
    return proc.RunProcessor(SESSION, root, settings).process(bead, f"{bead}/{stem}.dat", calrec or cal(bead), rtype, sub)


def test_dynamic_rupture_found_with_measured_loading_rate(raw):
    res = run(raw, "tether1_ppt_1000", "puppet", "dynamic")
    truth = raw[1]["dyn"]
    c = res.cycles_frame()
    assert list(c["cycle"]) == [0, 1, 2, 3] and list(c["event"]) == [True, True, True, False]
    for e, (_, row) in zip(truth.events[:3], c.iterrows()):
        assert abs(row.event_time_s - e["time_s"]) <= EVENT_SAMPLES * sp.DT + 1e-9
        assert abs(row.rupture_force_pn - e["force_pn"]) <= FORCE_TOL_PN
        assert abs(row.loading_rate_pn_s / e["loading_rate_pn_s"] - 1) <= LR_REL_TOL
        assert row.lr_r2 > 0.8 and row.lr_window_dF_target_pn == 2.0 and row.lr_n >= 15
    # the commanded rate is only the grouping label, never the loading rate
    assert (c["commanded_rate_param"] == 1000).all()
    assert (c.loc[c.event, "loading_rate_pn_s"] < 20).all()
    # the pull without an event stayed zipped: no event, not already open, censored at the cycle's maximum force
    last = c.iloc[3]
    assert not last.event and not last.already_open and last.censored is True and last.no_event
    assert last.qc_plot == "qc_events/Bead_2_tether1_ppt_1000/cycle03_no_event.png"
    assert (c["session"] == SESSION).all() and (c["experiment_type"] == "dynamic").all()


def test_full_fe_trace_for_every_run_type(raw):
    root, truth = raw
    for stem, rtype, sub, key in (("tether1_ppt_1000", "puppet", "dynamic", "dyn"),
                                  ("tether1_ppt_constant_8pN", "puppet", "constant", "const"),
                                  ("tether1_target", "tether_formation", None, "tf"),
                                  ("tether1_osc1", "oscillator", None, "osc")):
        res = run(raw, stem, rtype, sub)
        assert list(res.fe.columns) == FE_COLUMNS, stem
        assert len(res.fe) == truth[key].n_frames, stem  # one row per raw frame, not only cycles that rupture
        assert (res.fe["session"] == SESSION).all() and (res.fe["bead"] == "Bead_2").all() and (res.fe["tether"] == "tether1").all()
        assert res.fe["cycle"].notna().any() and res.fe["force_pN"].notna().any()
        assert res.meta["k_per_mw_track1"] == sp.K_PER_MW
        assert np.allclose(res.fe["k_eff_pn_per_nm"], sp.K)  # k per mW times the run's own per-sample power
    tf = run(raw, "tether1_target", "tether_formation")
    assert tf.cycles == [] and set(tf.fe["phase"].dropna()) >= {"reference", "pull_out"}
    osc = run(raw, "tether1_osc1", "oscillator")
    assert osc.cycles == [] and set(osc.fe["phase"].dropna()) >= {"pull_out", "hold", "pull_in"}
    assert sorted(osc.fe["cycle"].dropna().unique()) == [1, 2, 3]
    # measured force tracks the constructed force: 9 pN on the 5.6 V hold, zeroed on the 8.8 V hold tail (0.5 pN)
    m = osc.fe["voltage_v"].sub(5.6).abs().lt(1e-3) & osc.fe["valid"] & osc.fe["force_pN"].notna()
    assert m.sum() > 100 and abs(osc.fe.loc[m, "force_pN"].median() - 8.5) < 0.2


def test_constant_run_detects_event_and_keeps_no_event_hold(raw):
    res = run(raw, "tether1_ppt_constant_8pN", "puppet", "constant")
    truth = raw[1]["const"]
    c = res.cycles_frame()
    assert list(c["event"]) == [True, False] and (c["experiment_type"] == "constant").all()
    assert abs(c.iloc[0].event_time_s - truth.events[0]["time_s"]) <= EVENT_SAMPLES * sp.DT + 1e-9
    assert abs(c.iloc[0].rupture_force_pn - 8.0) <= FORCE_TOL_PN
    assert "loading_rate_pn_s" not in c.columns  # no loading rate is fitted on constant-force holds


def test_calibration_is_never_borrowed(raw):
    root, _ = raw
    p = proc.RunProcessor(SESSION, root)
    with pytest.raises(CalibrationError, match="never borrowed"):
        p.process("Bead_2", "Bead_2/tether1_ppt_1000.dat", cal("Bead_3"), "puppet", "dynamic")
    other_session = sp.calibration_record("2026-02-02", "Bead_2")
    with pytest.raises(CalibrationError, match="never borrowed"):
        p.process("Bead_2", "Bead_2/tether1_ppt_1000.dat", other_session, "puppet", "dynamic")
    with pytest.raises(CalibrationError, match="names bead"):  # file-name-only mismatch
        p.process("Bead_2", "Bead_2/tether1_ppt_1000.dat", cal(file="Bead1_Cal100mw.dat"), "puppet", "dynamic")
    with pytest.raises(CalibrationMissing, match="never borrowed"):
        proc.process_session(SESSION, root, {"Bead_2": cal()}, runs=[("Bead_3", "tether1_ppt_2500", "Bead_3/tether1_ppt_2500.dat")])
    # with skipping allowed, a bead without its own calibration is left out rather than given another bead's
    res = proc.process_session(SESSION, root, {"Bead_2": cal()}, skip_missing_calibration=True,
                               runs=[("Bead_3", "tether1_ppt_2500", "Bead_3/tether1_ppt_2500.dat"),
                                     ("Bead_2", "tether1_target", "Bead_2/tether1_target.dat")])
    assert [(r.bead, r.run) for r in res.runs] == [("Bead_2", "tether1_target")]


def test_flagged_calibration_follows_fe_and_cycle_rows(raw):
    res = run(raw, "tether1_ppt_1000", "puppet", "dynamic", calrec=cal(cal_flag="2 sentinel frames interpolated"))
    assert (res.fe["cal_flag"] == "2 sentinel frames interpolated").all()
    assert all(r["cal_flag"] == "2 sentinel frames interpolated" for r in res.cycles)
    assert json.loads(res.meta_json())["cal_flag"] == "2 sentinel frames interpolated"
    plain = run(raw, "tether1_ppt_1000", "puppet", "dynamic")
    assert (plain.fe["cal_flag"] == "").all()


def test_wrong_inputs_are_refused(raw):
    with pytest.raises(ProcessingError, match="no detection window for commanded rate 2500"):
        run(raw, "tether1_ppt_2500", "puppet", "dynamic", bead="Bead_3")
    with pytest.raises(ProcessingError, match="does not match run type"):
        run(raw, "tether1_target", "puppet", "dynamic")
    with pytest.raises(ProcessingError, match="not processed into FE"):
        run(raw, "tether1_target", "calibration")
    with pytest.raises(ProcessingError, match="needs subtype"):
        run(raw, "tether1_ppt_1000", "puppet")
    with pytest.raises(CalibrationError, match="k_per_mw_clean"):
        run(raw, "tether1_ppt_1000", "puppet", "dynamic", calrec=cal(k_per_mw=float("nan")))
    # a rate with no default window can be processed once a window is set for it
    wins = {**ProcessingSettings().det_windows, 2500: (40, 2, 15)}
    res = run(raw, "tether1_ppt_2500", "puppet", "dynamic", bead="Bead_3", settings=ProcessingSettings(det_windows=wins))
    assert res.cycles_frame()["event"].sum() == 3


def test_extension_floor_is_a_setting_and_off_by_default(raw):
    s = ProcessingSettings()
    assert s.det_min_extension_nm is None and dict(s.det_min_extension_by_key) == {}
    assert s.params()["det_windows"] == {100: (100, 3, 30), 1000: (60, 3, 20), 4000: (30, 2, 12), 10000: (20, 2, 8),
                                         "constant": (60, 3, 20)}
    base = run(raw, "tether1_ppt_1000", "puppet", "dynamic").cycles_frame()
    assert base["det_min_extension_nm"].isna().all() and base["event"].sum() == 3
    # events sit at about 3030-3040 nm; a floor above that removes them, a floor for another tether does not
    high = run(raw, "tether1_ppt_1000", "puppet", "dynamic", settings=ProcessingSettings(det_min_extension_nm=3500)).cycles_frame()
    assert high["event"].sum() == 0 and (high["det_min_extension_nm"] == 3500).all()
    by_key = ProcessingSettings(det_min_extension_by_key={("Bead_2", "tether2"): 3500.0})
    assert run(raw, "tether1_ppt_1000", "puppet", "dynamic", settings=by_key).cycles_frame()["event"].sum() == 3
    by_key = ProcessingSettings(det_min_extension_by_key={("Bead_2", "tether1"): 3500.0}, det_min_extension_nm=100.0)
    assert run(raw, "tether1_ppt_1000", "puppet", "dynamic", settings=by_key).cycles_frame()["event"].sum() == 0
    # lookup order (bead, tether), (bead, None), (None, tether), then the global value
    P = {"det_min_extension_nm": 1.0, "det_min_extension_by_key": {("B", "t"): 4.0, ("B", None): 3.0, (None, "t"): 2.0}}
    assert [proc.resolve_min_extension(P, b, t) for b, t in (("B", "t"), ("B", "x"), ("C", "t"), ("C", "x"))] == [4.0, 3.0, 2.0, 1.0]
    assert proc.parse_min_extension_spec("Bead_3:tether2=3250") == (("Bead_3", "tether2"), 3250.0)
    assert proc.parse_min_extension_spec("Bead_3=3000") == (("Bead_3", None), 3000.0)
    with pytest.raises(ValueError):
        proc.parse_min_extension_spec("Bead_3")
    # settings survive the JSON record kept with a processing version
    rec = json.loads(json.dumps(by_key.as_record()))
    assert proc.ProcessingSettings.from_record(rec) == by_key
    with pytest.raises(ProcessingError, match="Unknown processing setting"):
        proc.ProcessingSettings.from_record({"det_drop": 2})


def test_rupture_table_and_summary(raw):
    root, _ = raw
    res = proc.process_session(SESSION, root, {"Bead_2": cal()}, skip_missing_calibration=True)
    assert [r.run for r in res.runs] == ["tether1_osc1", "tether1_ppt_1000", "tether1_ppt_constant_8pN", "tether1_target"]
    tab, summary = res.tables()
    assert list(tab.columns) == proc.RUPTURE_TABLE_COLUMNS
    assert len(tab) == 6 and set(tab["experiment_type"]) == {"dynamic", "constant"}
    dyn = tab[tab.experiment_type == "dynamic"]
    assert dyn["lifetime_s"].isna().all() and (tab["commanded_rate_param"].dtype.kind == "i")
    assert list(summary["run"]) == ["tether1_ppt_1000", "tether1_ppt_constant_8pN"]
    row = summary.iloc[0]
    assert row["n_cycles"] == 4 and row["n_events"] == 3 and row["n_no_event_not_open"] == 1
    assert abs(row["median_loading_rate_pn_s"] / 12.0 - 1) <= LR_REL_TOL


def test_cycles_csv_roundtrip_parses_boolean_tokens():
    cycles = pd.DataFrame({
        "event": [True, False],
        "censored": [True, np.nan],
        "already_open": [False, True],
        "no_event": [False, True],
        "big_drop_flag": [True, False],
    })
    d = proc.cycles_csv_roundtrip(cycles)
    assert d["event"].tolist() == [True, False]
    assert d["already_open"].tolist() == [False, True]
    assert d["no_event"].tolist() == [False, True]
    assert d["big_drop_flag"].tolist() == [True, False]
    assert d["censored"].tolist()[0] is True and pd.isna(d["censored"].tolist()[1])


def test_qc_figures_are_drawn_on_demand(raw, tmp_path):
    res = run(raw, "tether1_ppt_1000", "puppet", "dynamic")
    c = res.cycles_frame()
    paths = proc.export_qc_plots({("Bead_2", "tether1_ppt_1000"): res.fe}, c, tmp_path)
    assert [p.relative_to(tmp_path).as_posix() for p in paths] == list(c["qc_plot"])
    assert all(p.stat().st_size > 1000 for p in paths)


def test_settings_record_keeps_window_order_through_sorted_json():
    s = ProcessingSettings()
    back = proc.ProcessingSettings.from_record(json.loads(json.dumps(s.as_record(), sort_keys=True)))
    assert list(back.det_windows) == [100, 1000, 4000, 10000, "constant"] and back == s
    assert json.dumps(back.params(), default=str) == json.dumps(s.params(), default=str)
