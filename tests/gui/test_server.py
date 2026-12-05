"""Local app (PR 7) through FastAPI's TestClient on synthetic raw folders: settings, the import staging routes and the
calibration routes. The routes must apply the library's own rules (view before approve, required reasons, changed raw
files refused, uncertain types labelled, own calibration only). No experimental data is used."""

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from optical_trap_gui.core import Database, config as cfg  # noqa: E402
from optical_trap_gui.server import app as server  # noqa: E402

from . import synthetic_processing as sp  # noqa: E402
from .synthetic_import import write_cal, write_run  # noqa: E402

S1 = "2026-01-05"
CAL2, CAL3 = "Bead_2/cal100mw", "Bead_3/cal100mw"
DYN2, DYN3, MYST = "Bead_2/tether1_ppt_1000", "Bead_3/tether1_ppt_1000", "Bead_2/tether1_mystery"


@pytest.fixture
def raw(tmp_path):
    root = tmp_path / "raw_s1"
    write_cal(root / "Bead_2", k=0.01013, fc=60.0, n=8192, seed=10, white_noise_nm=4.0)  # fits inside the default thresholds
    write_cal(root / "Bead_3", k=0.01013, fc=60.0, n=8192, seed=10, sentinels=2, white_noise_nm=4.0)  # flagged: two sentinel frames
    sp.puppet_dynamic(root / "Bead_2")
    sp.puppet_dynamic(root / "Bead_3", seed=9)
    write_run(root / "Bead_2", "tether1_mystery", None, voltage=False, seed=7)  # no params: uncertain type
    return root


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv(cfg.DB_ROOT_ENV_VAR, raising=False)
    conf = tmp_path / "conf" / "config.toml"
    app = server.create_app(config_path=conf, local_overrides_path=tmp_path / "local_overrides.json")
    return TestClient(app), conf, tmp_path / "otc_db"


@pytest.fixture
def client(env):
    c, conf, root = env
    assert c.post("/api/settings", json={"db_root": str(root)}).status_code == 200
    assert c.post("/api/database/create").status_code == 200
    return c


def items(c, iid):
    return {i["id"]: i for i in c.get(f"/api/imports/{iid}").json()["items"]}


def do(c, iid, action, item, **kw):
    return c.post(f"/api/imports/{iid}/items/{action}", json={"item": item, **kw})


def scan(c, raw, iid="w1"):
    r = c.post("/api/imports", json={"raw_dir": str(raw), "session": S1, "import_id": iid})
    assert r.status_code == 200, r.text
    return iid


def commit_cal(c, iid, item):
    assert do(c, iid, "preview", item).status_code == 200
    r = do(c, iid, "process", item)
    assert r.status_code == 200 and r.json()["has_figure"], r.text
    assert do(c, iid, "approve", item).json()["status"] == "approved"
    assert c.post(f"/api/imports/{iid}/commit", json={"items": [item]}).status_code == 200


# ---------------------------------------------------------------- shell and settings
def test_page_and_vendored_plotly_are_served_locally(env):
    c, _, _ = env
    page = c.get("/")
    assert page.status_code == 200 and "/static/plotly-2.35.2.min.js" in page.text and "cdn" not in page.text.lower()
    js = c.get("/static/plotly-2.35.2.min.js")
    assert js.status_code == 200 and "plotly.js v2.35.2" in js.text[:200]
    assert c.get("/static/app.js").status_code == 200


def test_unconfigured_database_is_reported_not_guessed(env):
    c, conf, root = env
    st = c.get("/api/status").json()
    assert st["configured"] is False and "No database root is configured" in st["error"]
    assert st["suggested_db_root"].endswith("DNA_Calipers/Reports/OTC_Database")
    r = c.post("/api/database/create")
    assert r.status_code == 409 and r.json()["type"] == "DatabaseRootNotConfigured"
    assert c.get("/api/sessions").status_code == 409


def test_settings_write_the_config_and_create_is_explicit(env):
    c, conf, root = env
    assert c.post("/api/settings", json={"db_root": ""}).status_code == 400
    r = c.post("/api/settings", json={"db_root": str(root)}).json()
    assert r["config_written"] == str(conf) and r["exists"] is False
    assert cfg.resolve_db_root(config_path=conf) == root  # the library's own resolution order sees it
    assert not root.exists()  # setting the root creates nothing
    st = c.get("/api/status").json()
    assert st["configured"] and not st["exists"]
    assert c.post("/api/database/create").json()["schema_version"] == 1
    assert (root / "database.json").is_file()
    assert c.post("/api/database/create").status_code == 409  # never overwrites an existing database
    assert c.get("/api/status").json()["exists"] is True


# ---------------------------------------------------------------- import staging
def test_scan_writes_only_staging(client, raw, env):
    _, _, root = env
    iid = scan(client, raw)
    its = items(client, iid)
    assert {CAL2, CAL3, DYN2, DYN3, MYST} <= set(its) and all(i["status"] == "pending" for i in its.values())
    assert list((root / "sessions").iterdir()) == []
    assert client.get("/api/imports").json()[0]["import_id"] == iid


def test_view_before_approve_and_required_reasons(client, raw):
    iid = scan(client, raw)
    r = do(client, iid, "approve", CAL2)
    assert r.status_code == 409 and "has not been viewed" in r.json()["error"]
    r = do(client, iid, "reject", DYN3, reason="  ")
    assert r.status_code == 409 and "reason is required" in r.json()["error"]
    r = do(client, iid, "skip", DYN3)
    assert r.status_code == 409
    assert do(client, iid, "skip", DYN3, reason="not this bead today").json()["status"] == "skipped"
    assert do(client, iid, "preview", CAL2).json()["status"] == "viewed"
    assert do(client, iid, "approve", CAL2).json()["status"] == "approved"
    assert client.get(f"/api/imports/{iid}/history", params={"item": DYN3}).json()[-1]["detail"] == "not this bead today"


def test_raw_trace_is_the_items_own_file_and_does_not_change_status(client, raw):
    iid = scan(client, raw)
    t = client.get(f"/api/imports/{iid}/trace", params={"item": CAL2, "max_points": 500}).json()
    assert t["file"] == "cal100mw.dat" and t["n_samples"] == 8192 and t["decimated"] and t["n_points"] <= 500
    assert len(t["time_s"]) == len(t["track1_nm"]) == len(t["power_mw"]) == t["n_points"]
    assert set(t["power_mw"]) == {101.3}
    t2 = client.get(f"/api/imports/{iid}/trace", params={"item": DYN2}).json()
    assert t2["file"] == "tether1_ppt_1000.dat" and t2["time_s"] != t["time_s"]
    assert items(client, iid)[CAL2]["status"] == "pending"  # only preview marks it viewed


def test_uncertain_type_needs_a_label(client, raw):
    iid = scan(client, raw)
    assert items(client, iid)[MYST]["type_uncertain"]
    do(client, iid, "preview", MYST)
    r = do(client, iid, "approve", MYST)
    assert r.status_code == 409 and "label" in r.json()["error"].lower()
    assert do(client, iid, "label-type", MYST, run_type="tether_formation").json()["run_type"] == "tether_formation"
    assert do(client, iid, "approve", MYST).json()["status"] == "approved"


def test_changed_raw_file_is_refused(client, raw):
    iid = scan(client, raw)
    do(client, iid, "preview", DYN2)
    (raw / "Bead_2" / "tether1_ppt_1000.dat").write_text("0\t1\t2\t3\t4\t5\t6\n")
    for r in (do(client, iid, "process", DYN2), do(client, iid, "approve", DYN2),
              client.get(f"/api/imports/{iid}/trace", params={"item": DYN2})):
        assert r.status_code == 409 and r.json()["type"] == "StagedFileChanged", r.text


def test_own_calibration_first_then_runs_and_commit_only_approved(client, raw, env):
    _, _, root = env
    iid = scan(client, raw)
    do(client, iid, "preview", DYN2)
    r = do(client, iid, "process", DYN2)
    assert r.status_code == 409 and r.json()["type"] == "CalibrationMissing"
    commit_cal(client, iid, CAL2)
    psd = client.get(f"/api/imports/{iid}/psd", params={"item": CAL2}).json()
    assert len(psd["freq_hz"]) == len(psd["psd_clean"]) == len(psd["fit_clean"]) > 10
    assert client.get(f"/api/imports/{iid}/figure", params={"item": CAL2}).headers["content-type"] == "image/png"
    # Bead_2 now has its own calibration: its run processes; Bead_3 still has none and is never given Bead_2's
    p = do(client, iid, "process", DYN2).json()
    assert p["status"] == "processed" and p["payload"]["calibration"]["bead"] == "Bead_2"
    do(client, iid, "preview", DYN3)
    r = do(client, iid, "process", DYN3)
    assert r.status_code == 409 and r.json()["type"] == "CalibrationMissing"
    do(client, iid, "approve", DYN2)
    res = client.post(f"/api/imports/{iid}/commit", json={}).json()
    assert res["committed"] == [DYN2] and res["version"] == "v001"
    its = items(client, iid)
    assert its[DYN2]["committed"] and not its[DYN3]["committed"] and its[DYN3]["status"] != "approved"
    ses = client.get("/api/sessions").json()
    assert [x["session"] for x in ses] == [S1] and ses[0]["beads"] == ["Bead_2"] and ses[0]["active_version"] == "v001"


# ---------------------------------------------------------------- calibration screen
def test_calibration_routes_show_own_records_and_flags(client, raw):
    iid = scan(client, raw)
    commit_cal(client, iid, CAL2)
    rows = {r["bead"]: r for r in client.get(f"/api/sessions/{S1}/calibration").json()}
    assert rows["Bead_2"]["active"] == "v001" and rows["Bead_2"]["cal_flag"] == "" and rows["Bead_2"]["k_per_mw_clean"] > 0
    assert "Bead_3" not in rows  # nothing of Bead_3 is committed yet, so the session has no Bead_3 row
    r = client.get(f"/api/sessions/{S1}/calibration/Bead_3")
    assert r.status_code == 409 and r.json()["type"] == "CalibrationMissing"
    assert client.get(f"/api/sessions/{S1}/calibration/Bead_3/figure").status_code == 409
    d = client.get(f"/api/sessions/{S1}/calibration/Bead_2").json()
    assert d["active"]["bead"] == "Bead_2" and d["has_figure"] and d["has_psd"]
    assert [h["cal_version"] for h in d["history"]] == ["v001"]
    assert client.get(f"/api/sessions/{S1}/calibration/Bead_2/figure").headers["content-type"] == "image/png"
    assert len(client.get(f"/api/sessions/{S1}/calibration/Bead_2/psd").json()["freq_hz"]) > 10
    # the flagged Bead_3 calibration is approved (the sign-off) and stays flagged; Bead_3 shows its own record
    commit_cal(client, iid, CAL3)
    rows = {r["bead"]: r for r in client.get(f"/api/sessions/{S1}/calibration").json()}
    assert "sentinel" in rows["Bead_3"]["cal_flag"] and rows["Bead_2"]["cal_flag"] == ""
    d3 = client.get(f"/api/sessions/{S1}/calibration/Bead_3").json()
    assert d3["active"]["bead"] == "Bead_3" and d3["active"]["file"] == CAL3 + ".dat"
    assert client.get(f"/api/sessions/{S1}/calibration/Bead_2/figure", params={"version": "v001"}).status_code == 200
    assert client.get(f"/api/sessions/{S1}/calibration/Bead_2/figure", params={"version": "v009"}).status_code in (404, 409)


def test_remap_raw_root_through_the_store(client, raw, tmp_path):
    import shutil

    iid = scan(client, raw)
    commit_cal(client, iid, CAL2)
    moved = tmp_path / "moved"
    shutil.copytree(raw, moved)
    r = client.post(f"/api/sessions/{S1}/remap", json={"raw_root": str(moved)})
    assert r.status_code == 200 and r.json()["raw_root"] == str(moved)
    (moved / "Bead_2" / "cal100mw.dat").write_text("changed")
    bad = client.post(f"/api/sessions/{S1}/remap", json={"raw_root": str(moved)})
    assert bad.status_code == 409 and "not found unchanged" in bad.json()["error"]


def test_unknown_import_and_action_are_errors(client):
    assert client.get("/api/imports/nope").status_code in (404, 409)
    assert client.post("/api/imports/nope/items/explode", json={"item": "x"}).status_code == 404


# ---------------------------------------------------------------- launcher
def test_launcher_binds_localhost_8000_and_opens_chrome(monkeypatch):
    import sys
    import types

    calls = {}
    fake = types.SimpleNamespace(run=lambda app, host, port, log_level: calls.update(host=host, port=port))
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    opened = []

    class T:
        def __init__(self, delay, fn, args):
            self.fn, self.args = fn, args

        def start(self):
            opened.append(self.args[0])

    monkeypatch.setattr(server.threading, "Timer", T)
    assert server.main([]) == 0
    assert calls == {"host": "127.0.0.1", "port": 8000} and opened == ["http://127.0.0.1:8000"]
    calls.clear(); opened.clear()
    server.main(["--port", "8123", "--no-browser"])
    assert calls == {"host": "127.0.0.1", "port": 8123} and opened == []
