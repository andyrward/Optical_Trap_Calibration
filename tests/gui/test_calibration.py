import numpy as np
import pytest

from optical_trap_gui.core import calibration as cal
from optical_trap_gui.core.calibration import CalibrationError, CalibrationSettings, calibrate_bead

from .synthetic_import import write_cal

# These tests pin the toolbox fit (the fit before issue #64), selected explicitly now that the noise-floor fit is the
# default; tests/gui/test_noise_floor.py covers the default.
LEGACY = CalibrationSettings(fit_model=cal.LEGACY_FIT)


@pytest.fixture(scope="module")
def fits(tmp_path_factory):
    """Fits of a few synthetic traces, computed once (each fit takes about a second)."""
    d = tmp_path_factory.mktemp("cal")
    out = {}
    for name, kw in {"a": dict(seed=1, fc=32.0, k=0.0075), "b": dict(seed=6, fc=35.0, k=0.006),
                     "b_sent": dict(seed=6, fc=35.0, k=0.006, sentinels=2),
                     "noisy": dict(seed=4, white_noise_nm=15.0), "drift": dict(seed=6, drift_nm=40.0)}.items():
        write_cal(d / name, **kw)
        out[name] = (kw, calibrate_bead("s1", "Bead_2", d / name, "cal100mw.dat", LEGACY))
    return d, out


@pytest.mark.parametrize("name", ["a", "b"])
def test_fit_recovers_the_simulated_trap(fits, name):
    kw, res = fits[1][name]
    r = res.record
    assert r["fc_clean_hz"] == pytest.approx(kw["fc"], rel=0.15)
    assert r["k_pn_nm_clean"] == pytest.approx(kw["k"], rel=0.10)
    assert r["power_mw"] == 101.3 and r["k_per_mw_clean"] == pytest.approx(r["k_pn_nm_clean"] / 101.3)
    assert 0.9 <= r["equipartition_over_psd"] <= 1.1 and r["rms_log10_clean"] < 0.15
    assert r["cal_flag"] == "" and res.flags == []
    assert r["n_sentinel_frames"] == 0 and r["fc_raw_hz"] == r["fc_clean_hz"]
    assert r["sensitivity"].startswith("not used") and r["track"] == 1
    assert r["setting_kbt_pn_nm"] == 4.114 and r["setting_max_rms_log10"] == 0.25
    assert len(r["file_sha256"]) == 64 and len(r["voltage_sha256"]) == 64
    assert list(res.psd.columns) == ["freq_hz", "psd_clean", "fit_clean", "psd_raw", "fit_raw", "in_fit_window"]


def test_sentinel_frames_are_interpolated_and_flagged(fits):
    _, clean = fits[1]["b"]
    _, sent = fits[1]["b_sent"]
    r = sent.record
    assert r["n_sentinel_frames"] == 2
    assert r["fc_clean_hz"] == pytest.approx(clean.record["fc_clean_hz"], rel=0.03)
    assert abs(r["fc_raw_hz"] - r["fc_clean_hz"]) > 1.0  # the uninterpolated fit is visibly off
    assert r["cal_flag"] == "2 sentinel frame(s) interpolated (> 0 allowed)"


def test_bad_fits_are_flagged_not_dropped(fits):
    _, noisy = fits[1]["noisy"]
    assert "fit residual rms_log10" in noisy.record["cal_flag"] and noisy.record["k_pn_nm_clean"] > 0
    _, drift = fits[1]["drift"]
    assert "equipartition/PSD ratio" in drift.record["cal_flag"] and "residual" not in drift.record["cal_flag"]


def test_gamma_at_lower_bound_is_flagged():
    rec = {"rms_log10_clean": 0.1, "equipartition_over_psd": 1.0, "n_sentinel_frames": 0, "gamma_at_lower_bound": True}
    assert cal.evaluate_flags(rec, CalibrationSettings()) == ["gamma at its lower bound (1e-06)"]


def test_thresholds_are_settings(fits):
    d, out = fits
    tight = calibrate_bead("s1", "Bead_2", d / "b", "cal100mw.dat", CalibrationSettings(max_rms_log10=0.01, fit_model=cal.LEGACY_FIT))
    assert "fit residual" in tight.record["cal_flag"] and tight.record["setting_max_rms_log10"] == 0.01
    lenient = calibrate_bead("s1", "Bead_2", d / "b_sent", "cal100mw.dat",
                             CalibrationSettings(max_sentinel_frames=2, fit_model=cal.LEGACY_FIT))
    assert lenient.record["cal_flag"] == ""


def test_the_toolbox_fit_is_the_code_path(fits, monkeypatch):
    import optical_trap_calibration as otc

    calls = []

    def spy(*a, **k):
        calls.append(k)
        return otc.fit_aliased_psd(*a, **k)

    monkeypatch.setattr(cal, "fit_aliased_psd", spy)
    d, _ = fits
    calibrate_bead("s1", "Bead_2", d / "a", "cal100mw.dat", LEGACY)
    assert len(calls) == 2 and calls[0] == {"low_freq_cutoff": 20.0, "notch_low": 90.0, "notch_high": 120.0}


def test_psd_figure_and_caption(fits, tmp_path):
    _, res = fits[1]["b_sent"]
    path = cal.write_psd_figure(res.record, res.psd, tmp_path / "fig" / "psd.png")
    assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" and path.stat().st_size > 20_000
    cap = res.caption
    for needle in ("fc = ", "k = ", "k/mW = ", "equipartition/PSD = ", "Flags: 2 sentinel frame(s)"):
        assert needle in cap


def test_mismatched_bead_folder_is_rejected(tmp_path):
    write_cal(tmp_path / "Bead_2", seed=1, n=4096)
    with pytest.raises(CalibrationError, match="belongs to bead-folder .*Bead_2.*Bead_3"):
        calibrate_bead("s", "Bead_3", tmp_path, "Bead_2/cal100mw.dat")


def test_sample_rate_comes_from_psd_frequency_grid(fits):
    _, res = fits[1]["b"]
    fr = res.psd["freq_hz"].to_numpy()
    ndata = res.record["n_samples"] // res.record["setting_blocks"]
    df = fr[1] - fr[0]
    assert res.record["sample_rate_hz"] == pytest.approx(ndata * df)


def test_missing_files_raise(tmp_path):
    write_cal(tmp_path, seed=1, n=4096)
    with pytest.raises(CalibrationError, match="missing"):
        calibrate_bead("s", "Bead_2", tmp_path, "nope.dat")
    (tmp_path / "cal100mw_Voltage.dat").unlink()
    with pytest.raises(CalibrationError, match="voltage"):
        calibrate_bead("s", "Bead_2", tmp_path, "cal100mw.dat")


def test_k_per_mw_is_applied_with_per_sample_power(tmp_path):
    p = tmp_path / "run_Voltage.dat"
    powers = np.array([1000.0, 1003.0, 990.5, 1010.0])
    p.write_text(",".join(f"{w:.6f},{v:.6f}" for w, v in zip(powers, [9.1, 9.2, 9.0, 9.3])))
    df = cal.apply_k_per_mw(6.0e-5, p)
    assert np.allclose(df["power_mw"], powers) and np.allclose(df["k_eff_pn_per_nm"], 6.0e-5 * powers)
    assert np.allclose(df["voltage_v"], [9.1, 9.2, 9.0, 9.3])
    (tmp_path / "one.dat").write_text("101.3")
    assert cal.per_sample_power(tmp_path / "one.dat")["power_mw"].tolist() == [101.3]
    (tmp_path / "odd.dat").write_text("1,2,3")
    with pytest.raises(CalibrationError, match="odd"):
        cal.per_sample_power(tmp_path / "odd.dat")
