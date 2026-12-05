"""The PSD fit with a white detector-noise floor (issue #64): model, sigma recovery, flags, defaults and versioning."""
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from optical_trap_gui.core import calibration as cal
from optical_trap_gui.core.calibration import LEGACY_FIT, NOISE_FIT, CalibrationError, CalibrationSettings, calibrate_bead

from .synthetic_import import KBT, write_cal

LEGACY = CalibrationSettings(fit_model=LEGACY_FIT)


def test_model_without_noise_is_the_toolbox_model():
    from filtpsdaliased import filtpsdaliased

    f = np.linspace(1.0, 700.0, 400)
    fs = 2 * f[-1]
    for gamma, fc in [(2e-5, 30.0), (4e-5, 60.0)]:
        ref = filtpsdaliased([gamma, fc], f)
        assert np.allclose(cal.aliased_psd_model(f, gamma, fc, fs, 0.0), ref, rtol=1e-12, atol=0)


def test_noise_floor_is_flat_and_integrates_to_sigma_squared():
    f = np.linspace(0.5, 704.2, 2048)
    fs = 2 * 704.2
    diff = cal.aliased_psd_model(f, 2e-5, 30.0, fs, 4.0) - cal.aliased_psd_model(f, 2e-5, 30.0, fs, 0.0)
    assert np.allclose(diff, 2 * 16.0 / fs, rtol=1e-12)
    assert diff.mean() * fs / 2 == pytest.approx(16.0, rel=1e-12)  # one-sided PSD over 0..Nyquist gives the variance


@pytest.fixture(scope="module")
def recovery(tmp_path_factory):
    """Eight synthetic traces with 4 nm white noise (fc 32 Hz, k 0.0075 pN/nm, 32768 frames), fitted with the default."""
    d = tmp_path_factory.mktemp("rec")
    out = []
    for seed in range(8):
        write_cal(d / f"s{seed}", seed=seed, fc=32.0, k=0.0075, n=32768, white_noise_nm=4.0)
        out.append(calibrate_bead("s", "Bead_1", d / f"s{seed}", "cal100mw.dat"))
    return out


def test_weighted_fit_recovers_sigma_and_k(recovery):
    sig = np.array([r.record["sigma_noise_nm"] for r in recovery])
    k = np.array([r.record["k_pn_nm_clean"] for r in recovery])
    assert all(r.record["fit_model"] == NOISE_FIT and r.record["fit_objective"] == cal.NOISE_OBJECTIVE for r in recovery)
    assert abs(sig.mean() / 4.0 - 1) < 0.05, sig
    assert abs(k.mean() / 0.0075 - 1) < 0.03, k
    assert all(r.record["weights_converged"] for r in recovery)
    assert not any("sigma" in r.record["cal_flag"] for r in recovery), [r.record["cal_flag"] for r in recovery]


def test_equipartition_subtracts_sigma_squared(recovery):
    r = recovery[0].record
    var_ = KBT / r["k_equipartition_uncorrected_pn_nm"]
    assert r["k_equipartition_pn_nm"] == pytest.approx(KBT / (var_ - r["sigma_noise_nm"] ** 2), rel=1e-12)
    assert r["k_equipartition_pn_nm"] > r["k_equipartition_uncorrected_pn_nm"]
    assert r["equipartition_over_psd"] == pytest.approx(r["k_equipartition_pn_nm"] / r["k_pn_nm_clean"])
    # With the noise removed, what is left is the camera's motion blur: the 0.65 ms exposure average of the trap motion
    # has variance kBT/k * 2 (tau/T)^2 (T/tau - 1 + exp(-T/tau)), tau = 1/(2 pi fc), so kBT/var sits a few percent above
    # k. The PSD model includes the exposure filter, so the PSD k does not; it is about 0.3 % low from the model's kBT 4.1.
    x = 0.65e-3 * 2 * np.pi * 32.0
    blur = 2 / x ** 2 * (x - 1 + np.exp(-x))
    expected = 1 / blur * KBT / cal.MODEL_KBT
    assert np.mean([q.record["equipartition_over_psd"] for q in recovery]) == pytest.approx(expected, abs=0.03)


def test_noise_record_psd_frame_caption(recovery):
    res = recovery[0]
    r = res.record
    assert r["noise_floor_psd_nm2_per_hz"] == pytest.approx(2 * r["sigma_noise_nm"] ** 2 / r["model_sample_rate_hz"])
    assert r["sigma_noise_se_nm"] > 0 and r["weight_rounds"] >= 2 and np.isfinite(r["chi2_reduced"])
    assert list(res.psd.columns) == ["freq_hz", "psd_clean", "fit_clean", "psd_raw", "fit_raw", "in_fit_window",
                                     "fit_lorentzian_clean", "noise_floor_clean"]
    assert np.allclose(res.psd["fit_clean"], res.psd["fit_lorentzian_clean"] + res.psd["noise_floor_clean"])
    assert "noise floor 2σ²Δt" in r["figure_caption"] and f"σ = {r['sigma_noise_nm']:.3f}" in r["figure_caption"]
    assert r["setting_fit_model"] == NOISE_FIT and r["setting_sigma_max_rel_se"] == 0.25


def test_figure_shows_the_floor(recovery, tmp_path):
    out = cal.write_psd_figure(recovery[0].record, recovery[0].psd, tmp_path / "f.png")
    assert out.read_bytes()[:4] == b"\x89PNG"


@pytest.fixture(scope="module")
def no_noise(tmp_path_factory):
    d = tmp_path_factory.mktemp("nn")
    write_cal(d, seed=3, fc=32.0, k=0.0075, n=16384)
    return calibrate_bead("s", "Bead_1", d, "cal100mw.dat")


def test_no_noise_trace_is_flagged_and_kept(no_noise):
    r = no_noise.record
    assert ("noise sigma poorly constrained" in r["cal_flag"]) or ("noise sigma at its lower bound" in r["cal_flag"])
    assert r["k_pn_nm_clean"] > 0 and r["fit_model"] == NOISE_FIT  # kept, not replaced by another fit
    assert r["k_pn_nm_clean"] == pytest.approx(0.0075, rel=0.10)


def test_sigma_flags():
    base = {"rms_log10_clean": 0.1, "equipartition_over_psd": 1.0, "n_sentinel_frames": 0, "gamma_at_lower_bound": False,
            "fit_model": NOISE_FIT, "noise_var_exceeds_position_var": False, "weights_converged": True, "weight_rounds": 4}
    s = CalibrationSettings()
    assert cal.evaluate_flags({**base, "sigma_noise_nm": 4.0, "sigma_noise_se_nm": 0.1}, s) == []
    assert cal.evaluate_flags({**base, "sigma_noise_nm": 0.0, "sigma_noise_se_nm": 1.0}, s) == [
        "noise sigma at its lower bound (0 nm, within 0.001 nm)"]
    assert cal.evaluate_flags({**base, "sigma_noise_nm": 1.0, "sigma_noise_se_nm": 0.5}, s) == [
        "noise sigma poorly constrained (se/sigma 0.50 > 0.25)"]
    got = cal.evaluate_flags({**base, "sigma_noise_nm": 4.0, "sigma_noise_se_nm": 0.1, "weights_converged": False,
                              "noise_var_exceeds_position_var": True, "equipartition_over_psd": float("nan")}, s)
    assert got == ["noise sigma^2 is not smaller than the position variance; equipartition not computed",
                   "weight iterations did not converge in 4 rounds"]
    # The legacy fit never gets the sigma flags.
    assert cal.evaluate_flags({**base, "fit_model": LEGACY_FIT, "sigma_noise_nm": 0.0}, s) == []


def test_zero_psd_values_are_refused_not_weighted():
    f = np.linspace(1.0, 700.0, 64)
    y = cal.aliased_psd_model(f, 2e-5, 30.0, 1400.0, 4.0)
    y[10] = 0.0
    with pytest.raises(CalibrationError, match="zero or non-finite"):
        cal.fit_aliased_psd_noise_floor(f, y, 1400.0, f > 20, blocks=64, sigma_upper_nm=20.0)
    y[10] = np.nan
    with pytest.raises(CalibrationError, match="zero or non-finite"):
        cal.fit_aliased_psd_noise_floor(f, y, 1400.0, f > 20, blocks=64, sigma_upper_nm=20.0)


def test_default_is_noise_and_unknown_model_is_refused():
    assert CalibrationSettings().fit_model == NOISE_FIT and cal.FIT_MODELS == (NOISE_FIT, LEGACY_FIT)
    with pytest.raises(CalibrationError, match="fit_model must be one of"):
        CalibrationSettings(fit_model="lorentzian")
    with pytest.raises(CalibrationError, match="Unknown calibration setting"):
        cal.settings_from_mapping({"fit_modle": NOISE_FIT})
    with pytest.raises(CalibrationError, match="must be text"):
        cal.settings_from_mapping({"fit_model": 3})
    with pytest.raises(CalibrationError, match="finite number"):
        cal.settings_from_mapping({"max_rms_log10": "x"})
    assert cal.settings_from_mapping({"fit_model": LEGACY_FIT, "blocks": 32.0}).blocks == 32


def test_legacy_fit_selected_explicitly_is_the_toolbox_fit_unchanged(tmp_path):
    """The legacy choice runs exactly the code on main: the toolbox's compute_averaged_psd and fit_aliased_psd."""
    from optical_trap_calibration import compute_averaged_psd, fit_aliased_psd
    from scipy.signal import detrend

    write_cal(tmp_path, seed=1, fc=32.0, k=0.0075, n=8192, white_noise_nm=4.0)
    res = calibrate_bead("s", "Bead_1", tmp_path, "cal100mw.dat", LEGACY)
    r = res.record
    assert r["fit_model"] == LEGACY_FIT and "sigma_noise_nm" not in r
    assert list(res.psd.columns) == ["freq_hz", "psd_clean", "fit_clean", "psd_raw", "fit_raw", "in_fit_window"]
    x = np.loadtxt(tmp_path / "cal100mw.dat")
    xc = (x[:, 1] + x[:, 3]) / 2 - 5000
    fr, ps, _ = compute_averaged_psd(xc, blocks=64)
    s = LEGACY
    p, fit, k = fit_aliased_psd(fr, ps, low_freq_cutoff=s.low_freq_cutoff_hz, notch_low=s.notch_low_hz,
                                notch_high=s.notch_high_hz)
    assert r["fc_clean_hz"] == float(p[1]) and r["k_pn_nm_clean"] == float(k)
    assert np.array_equal(res.psd["fit_clean"].to_numpy(), fit) and np.allclose(res.psd["psd_clean"].to_numpy(), ps, rtol=1e-12, atol=0)
    assert r["k_equipartition_pn_nm"] == pytest.approx(s.kbt_pn_nm / np.var(detrend(xc)), rel=1e-12)
    assert "noise floor" not in r["figure_caption"]


# ---------------------------------------------------------------- versions, staging, CLI, app, compare tool
K2 = "Bead_2/cal100mw"


def _cal_raw(root):
    from . import synthetic_processing as sp

    write_cal(root / "Bead_2", k=0.01013, fc=60.0, n=8192, seed=10, white_noise_nm=4.0)
    sp.puppet_dynamic(root / "Bead_2")
    return root


def _approve_commit(imp, keys=(K2,)):
    for k in keys:
        imp.preview(k)
        imp.process(k)
        imp.approve(k)
    return imp.commit()


@pytest.fixture
def versions(db, tmp_path):
    """Bead_2 calibrated with the previous fit (v001), then refitted with the default noise-floor fit (v002)."""
    from optical_trap_gui.core import StagingImport

    raw = _cal_raw(tmp_path / "raw")
    v1 = StagingImport.scan(db, raw, "s1", import_id="old", cal_settings={"fit_model": LEGACY_FIT})
    assert _approve_commit(v1)["calibration_versions"] == {K2: "v001"}
    s = db.session("s1")
    snap = {p: p.read_bytes() for p in (s.dir / "calibration").rglob("*") if p.is_file() and "v001" in p.name}
    rec1 = s.active_calibration("Bead_2")
    v2 = StagingImport.scan(db, raw, "s1", import_id="new")
    assert _approve_commit(v2)["calibration_versions"] == {K2: "v002"}
    return db, raw, s, snap, rec1


def test_refit_is_v002_and_v001_is_untouched(versions):
    db, raw, s, snap, rec1 = versions
    assert s.calibration_versions("Bead_2") == ["v001", "v002"]
    a = s.active_calibration("Bead_2")
    assert a["cal_version"] == "v002" and a["fit_model"] == NOISE_FIT and a["sigma_noise_nm"] > 0
    assert a["session"] == "s1" and a["bead"] == "Bead_2" and a["file_sha256"] == rec1["file_sha256"]  # own bead, own file
    assert snap and all(p.read_bytes() == b for p, b in snap.items())
    old = s.read_calibration().set_index("cal_version").loc["v001"]
    assert old["fit_model"] == LEGACY_FIT and old["k_pn_nm_clean"] == rec1["k_pn_nm_clean"]
    assert pd.isna(old.get("sigma_noise_nm"))
    assert "noise_floor_clean" in s.calibration_psd("Bead_2", "v002").columns
    assert "noise_floor_clean" not in s.calibration_psd("Bead_2", "v001").columns


def test_run_processed_under_v001_is_refused_after_the_refit(db, tmp_path):
    from optical_trap_gui.core import StagingError, StagingImport

    raw = _cal_raw(tmp_path / "raw")
    v1 = StagingImport.scan(db, raw, "s1", import_id="old", cal_settings={"fit_model": LEGACY_FIT})
    _approve_commit(v1)
    run = StagingImport.scan(db, raw, "s1", import_id="run")
    dyn = "Bead_2/tether1_ppt_1000"
    run.preview(dyn)
    assert run.process(dyn)["payload"]["calibration"]["cal_version"] == "v001"
    run.approve(dyn)
    _approve_commit(StagingImport.scan(db, raw, "s1", import_id="new"))
    with pytest.raises(StagingError, match="Process it again"):
        run.commit()
    run.process(dyn)
    assert run.item(dyn)["payload"]["calibration"]["cal_version"] == "v002"


def test_staging_json_without_fit_model_loads_as_the_previous_fit(db, tmp_path):
    import json

    from optical_trap_gui.core import StagingError, StagingImport

    raw = _cal_raw(tmp_path / "raw")
    imp = StagingImport.scan(db, raw, "s1", import_id="c1")
    assert imp.cal_settings.fit_model == NOISE_FIT
    path = imp.dir / "staging.json"
    data = json.loads(path.read_text())
    data["cal_settings"].pop("fit_model")
    path.write_text(json.dumps(data))
    old = StagingImport(db, "c1")
    assert old.cal_settings.fit_model == LEGACY_FIT
    old.preview(K2)
    assert old.process(K2)["payload"]["fit"]["fit_model"] == LEGACY_FIT
    with pytest.raises(StagingError, match="fit_model must be one of"):
        StagingImport.scan(db, raw, "s1", import_id="bad", cal_settings={"fit_model": "nope"})
    assert not (imp.dir.parent / "bad").exists()


def test_cli_scan_takes_the_fit_model(tmp_path, capsys):
    import argparse

    from optical_trap_gui import cli
    from optical_trap_gui.core import Database, StagingImport

    raw = _cal_raw(tmp_path / "raw")
    base = ["--db", str(tmp_path / "db")]
    assert cli.main(base + ["scan", "--create-db", "--raw-dir", str(raw), "--session", "s1", "--import-id", "x",
                            "--cal-setting", f"fit_model={LEGACY_FIT}", "--cal-setting", "sigma_max_rel_se=0.3"]) == 0
    st = StagingImport(Database.open(tmp_path / "db"), "x").cal_settings
    assert st.fit_model == LEGACY_FIT and st.sigma_max_rel_se == 0.3
    with pytest.raises(argparse.ArgumentTypeError, match="fit_model must be one of"):
        cli._cal_setting("fit_model=lorentz")


def test_app_scan_cal_settings_form_and_history(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from optical_trap_gui.core import config as cfg
    from optical_trap_gui.server import app as server

    monkeypatch.delenv(cfg.DB_ROOT_ENV_VAR, raising=False)
    c = TestClient(server.create_app(config_path=tmp_path / "conf" / "config.toml",
                                     local_overrides_path=tmp_path / "local_overrides.json"))
    assert c.post("/api/settings", json={"db_root": str(tmp_path / "otc_db")}).status_code == 200
    assert c.post("/api/database/create").status_code == 200
    raw = _cal_raw(tmp_path / "raw")
    html = c.get("/").text
    assert 'id="scan-fit-model"' in html
    assert f'<option value="{NOISE_FIT}" selected>' in html and f'<option value="{LEGACY_FIT}">' in html
    js = c.get("/static/app.js").text
    assert ('cal_settings: { fit_model: $("scan-fit-model").value }' in js) is True
    body = {"raw_dir": str(raw), "session": "s1"}
    r = c.post("/api/imports", json={**body, "import_id": "bad", "cal_settings": {"fit_model": "nope"}})
    assert r.status_code == 400 and "fit_model must be one of" in r.json()["error"]
    r = c.post("/api/imports", json={**body, "import_id": "bad2", "cal_settings": {"no_such": 1}})
    assert r.status_code == 400 and "Unknown calibration setting" in r.json()["error"]
    assert [i["import_id"] for i in c.get("/api/imports").json()] == []
    for iid, cs in (("old", {"fit_model": LEGACY_FIT}), ("new", None)):
        assert c.post("/api/imports", json={**body, "import_id": iid, **({"cal_settings": cs} if cs else {})}).status_code == 200
        for a in ("preview", "process", "approve"):
            assert c.post(f"/api/imports/{iid}/items/{a}", json={"item": K2}).status_code == 200
        assert c.post(f"/api/imports/{iid}/commit", json={"items": [K2]}).status_code == 200
    row = c.get("/api/sessions/s1/calibration").json()[0]
    assert row["active"] == "v002" and row["fit_model"] == NOISE_FIT and row["sigma_noise_nm"] > 0
    hist = c.get("/api/sessions/s1/calibration/Bead_2").json()["history"]
    assert [(h["cal_version"], h["fit_model"]) for h in hist] == [("v001", LEGACY_FIT), ("v002", NOISE_FIT)]
    assert hist[0]["sigma_noise_nm"] is None and hist[1]["sigma_noise_nm"] > 0
    for v in ("v001", "v002"):
        assert c.get("/api/sessions/s1/calibration/Bead_2/figure", params={"version": v}).status_code == 200


def _compare_tool():
    import importlib.util
    from pathlib import Path

    p = Path(__file__).resolve().parents[2] / "tools" / "compare_calibration_versions.py"
    spec = importlib.util.spec_from_file_location("compare_calibration_versions", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_compare_tool_writes_table_figures_and_report(versions, tmp_path):
    db, raw, s, snap, rec1 = versions
    tool = _compare_tool()
    assert tool.main(["--db", str(db.root), "--out", str(db.root / "cmp")]) == 2  # never inside the database
    assert not (db.root / "cmp").exists()
    out = tmp_path / "cmp"
    assert tool.main(["--db", str(db.root), "--out", str(out)]) == 0
    df = pd.read_csv(out / "comparison.csv")
    assert len(df) == 1 and df.loc[0, "before_version"] == "v001" and df.loc[0, "after_version"] == "v002"
    a = s.active_calibration("Bead_2")
    assert df.loc[0, "k_before_pn_nm"] == pytest.approx(rec1["k_pn_nm_clean"], rel=1e-12)
    assert df.loc[0, "k_after_pn_nm"] == pytest.approx(a["k_pn_nm_clean"], rel=1e-12)
    assert df.loc[0, "sigma_nm"] == pytest.approx(a["sigma_noise_nm"], rel=1e-12)
    for f in ("fig1_psd_fits.png", "fig2_residuals.png", "fig3_k_fc_sigma.png"):
        assert (out / f).read_bytes()[:4] == b"\x89PNG"
    rep = (out / "report.md").read_text()
    for n in (1, 2, 3):  # each figure is cited in the text and its caption comes after (below) the image
        assert f"Figure {n} " in rep.split("## Table 1")[0]
        assert rep.index(f"](fig{n}_") < rep.index(f"\nFigure {n}. ")
    assert all(p.read_bytes() == b for p, b in snap.items())



def _write_constant_cal(folder, n=8192, value=10.0):
    """A calibration file long enough for 64 PSD blocks, but with a constant position (all frames equal)."""
    from .synthetic_import import CAL, DT

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    t = np.arange(n) * DT
    x = np.full(n, value)
    c1, c3 = 4000 + x + 0.5, 6000 + x - 0.5
    cols = np.column_stack([t, c1, 8000 + 0 * t, c3, 9000 + 0 * t, np.full(n, 7.0), np.zeros(n)])
    np.savetxt(folder / "cal100mw.dat", cols, fmt="%.5f", delimiter="\t", newline="\r\n")
    (folder / "cal100mw_Voltage.dat").write_text(",".join("101.300000,5.000000" for _ in range(n)))
    (folder / "cal100mw_params.dat").write_text(CAL.replace("\n", "\r\n"))
    return folder


def test_constant_trace_is_refused_by_calibrate_bead(tmp_path):
    raw = _write_constant_cal(tmp_path / "Bead_1")
    with pytest.raises(CalibrationError, match="zero or non-finite"):
        calibrate_bead("s", "Bead_1", raw, "cal100mw.dat")


def test_constant_calibration_trace_cannot_be_committed(db, tmp_path):
    """A constant (all-equal) calibration trace fails the noise-floor fit and cannot be committed to the store."""
    from optical_trap_gui.core import StagingError, StagingImport

    raw = tmp_path / "raw"
    _write_constant_cal(raw / "Bead_1")
    imp = StagingImport.scan(db, raw, "s-const", import_id="const1")
    k = "Bead_1/cal100mw"
    imp.preview(k)
    p = imp.process(k)["payload"]
    assert p["kind"] == "none" and "PSD fit failed" in p["detail"]
    assert "zero or non-finite" in p["detail"]
    imp.approve(k)
    with pytest.raises(StagingError, match="no calibration to commit"):
        imp.commit()
    assert db.list_sessions() == []
