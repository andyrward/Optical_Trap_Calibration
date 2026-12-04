import json

import pytest

from optical_trap_gui.core import CalibrationMissing, StagedFileChanged, StagingError, StagingImport, list_imports

from .synthetic_import import make_raw


@pytest.fixture
def raw(tmp_path):
    return make_raw(tmp_path / "raw_session")


@pytest.fixture
def imp(db, raw):
    return StagingImport.scan(db, raw, "2026-11-19", import_id="imp1")


def ids(imp, status=None):
    return sorted(i["id"] for i in imp.items(status))


def test_scan_lists_pending_items_and_does_not_touch_the_store(db, raw):
    before = (db.list_sessions(), db.catalog_digest(), sorted(p.name for p in db.root.iterdir()))
    imp = StagingImport.scan(db, raw, "2026-11-19", import_id="imp1")
    assert ids(imp) == ["Bead_1/cal100mw", "Bead_2/cal100mw", "Bead_2/tether1_mystery", "Bead_2/tether1_ppt_100",
                        "Bead_2/tether1_ppt_1000", "Bead_2/tether1_target", "Bead_2/tether2_ppt_constant"]
    assert imp.counts()["pending"] == 7
    assert (db.list_sessions(), db.catalog_digest()) == before[:2]
    assert sorted(p.name for p in db.root.iterdir()) == sorted(before[2] + ["staging"])
    assert list_imports(db) == ["imp1"]
    assert imp.data["notes_files"] == ["Bead_2_Notes.txt"]


def test_discovery_keys_and_types(imp):
    by = {i["id"]: i for i in imp.items()}
    d = by["Bead_2/tether1_ppt_1000"]
    assert (d["bead"], d["tether"], d["run"], d["suggested_type"], d["suggested_subtype"], d["commanded_rate"]) == (
        "Bead_2", "tether1", "tether1_ppt_1000", "puppet", "dynamic", 1000.0)
    c = by["Bead_2/tether2_ppt_constant"]
    assert (c["suggested_type"], c["suggested_subtype"]) == ("puppet", "constant")
    assert by["Bead_2/tether1_target"]["suggested_type"] == "tether_formation"
    cal = by["Bead_1/cal100mw"]
    assert cal["kind"] == "calibration" and cal["tether"] == "" and not cal["type_uncertain"]
    mystery = by["Bead_2/tether1_mystery"]
    assert mystery["type_uncertain"] and mystery["suggested_type"] is None
    assert any("no _params.dat" in f for f in mystery["flags"]) and any("_Voltage.dat" in f for f in mystery["flags"])
    assert set(d["files"]) == {"dat", "voltage", "params"}
    assert all(len(v["sha256"]) == 64 for v in d["file_info"].values())


def test_unreadable_bead_and_tether_are_flagged(db, tmp_path):
    from .synthetic_import import SCHEDULE_DYNAMIC, write_run

    write_run(tmp_path / "raw", "weird_name", SCHEDULE_DYNAMIC.format(rate=100))
    imp = StagingImport.scan(db, tmp_path / "raw", "s1")
    (it,) = imp.items()
    assert it["bead"] is None and it["tether"] == "" and len(it["flags"]) == 2
    imp.preview(it["id"])
    with pytest.raises(StagingError, match="no bead"):
        imp.approve(it["id"])
    imp.label_keys(it["id"], bead="Bead_4")
    with pytest.raises(StagingError, match="no tether"):
        imp.approve(it["id"])
    imp.label_keys(it["id"], tether="tether1")
    assert imp.approve(it["id"])["status"] == "approved"
    with pytest.raises(StagingError):
        imp.label_keys(it["id"], bead="Bead 4")


def test_status_flow_and_history(imp):
    k = "Bead_2/tether1_ppt_100"
    assert imp.item(k)["status"] == "pending"
    with pytest.raises(StagingError, match="not been viewed"):
        imp.approve(k)
    res = imp.preview(k)
    assert res["status"] == "viewed" and res["summary"]["dat"]["n_rows"] == 30
    # processing a raw run needs this bead's own calibration in the store; nothing changes when it is missing
    with pytest.raises(CalibrationMissing, match="never borrowed"):
        imp.process(k)
    assert imp.item(k)["status"] == "viewed" and imp.item(k)["payload"] is None
    assert imp.approve(k)["status"] == "approved"
    assert (imp.item(k)["run_type"], imp.item(k)["run_subtype"], imp.item(k)["type_source"]) == ("puppet", "dynamic", "params")
    events = [h["event"] for h in imp.history(k)]
    assert events == ["preview", "approve"]
    assert imp.history(k)[0]["from"] == "pending" and imp.history(k)[0]["to"] == "viewed"
    # reloading from disk gives the same state
    again = StagingImport(imp.db, "imp1")
    assert again.item(k)["status"] == "approved" and again.history(k) == imp.history(k)


def test_uncertain_type_must_be_labelled_before_approval(imp):
    k = "Bead_2/tether1_mystery"
    imp.preview(k)
    with pytest.raises(StagingError, match="uncertain run type"):
        imp.approve(k)
    with pytest.raises(StagingError, match="Unknown run type"):
        imp.label_run_type(k, "mystery")
    with pytest.raises(StagingError, match="commanded rate"):
        imp.label_run_type(k, "dynamic")
    with pytest.raises(StagingError, match="subtype"):
        imp.label_run_type(k, "puppet")
    imp.label_run_type(k, "puppet", subtype="constant")
    res = imp.approve(k)
    assert (res["run_type"], res["run_subtype"], res["type_source"]) == ("puppet", "constant", "manual")
    # changing the label withdraws the approval; the PR #47 name is accepted as an alias
    imp.label_run_type(k, "dynamic", commanded_rate=250)
    it = imp.item(k)
    assert (it["status"], it["run_type"], it["run_subtype"], it["commanded_rate"]) == ("viewed", "puppet", "dynamic", 250.0)
    imp.label_run_type(k, "step_voltage")
    assert (imp.item(k)["run_type"], imp.item(k)["run_subtype"]) == ("tether_formation", None)


def test_reject_and_skip_need_a_reason_and_can_be_revisited(imp):
    a, b = "Bead_2/tether1_ppt_100", "Bead_2/tether1_ppt_1000"
    imp.preview(a)
    imp.preview(b)
    with pytest.raises(StagingError, match="reason"):
        imp.reject(a, "  ")
    with pytest.raises(StagingError, match="reason"):
        imp.skip(b, "")
    assert imp.reject(a, "bead stuck to the surface")["reason"] == "bead stuck to the surface"
    assert imp.skip(b, "come back later")["status"] == "skipped"
    assert [h["detail"] for h in imp.history(a) if h["event"] == "reject"] == ["bead stuck to the surface"]
    assert ids(imp, "rejected") == [a] and ids(imp, "skipped") == [b]
    assert imp.approve(a)["status"] == "approved"  # revisited and approved
    assert imp.item(a)["reason"] == ""


def test_commit_writes_only_approved_items_by_reference(db, raw, imp):
    keep = ["Bead_2/cal100mw", "Bead_2/tether1_ppt_100"]
    for k in ids(imp):
        imp.preview(k)
    for k in keep:
        imp.approve(k)
    imp.skip("Bead_2/tether1_ppt_1000", "later")
    imp.reject("Bead_2/tether1_target", "bad")
    res = imp.commit(notes="first pass")
    assert sorted(res["committed"]) == sorted(keep) and res["version"] is None
    s = db.session("2026-11-19")
    assert sorted(s.manifest["rel_path"]) == sorted(
        f"Bead_2/{n}" for n in ("cal100mw.dat", "cal100mw_Voltage.dat", "cal100mw_params.dat", "tether1_ppt_100.dat",
                                 "tether1_ppt_100_Voltage.dat", "tether1_ppt_100_params.dat"))
    assert s.raw_root == raw.resolve() and not (s.dir / "raw").exists()  # referenced, not copied
    inv = s.read_inventory()
    assert sorted(inv["run"]) == ["cal100mw", "tether1_ppt_100"]
    row = inv[inv["run"] == "tether1_ppt_100"].iloc[0]
    assert (row["kind"], row["bead"], row["tether"], row["run_type"], row["run_subtype"], row["commanded_rate"],
            row["mode_code"]) == ("run", "Bead_2", "tether1", "puppet", "dynamic", 100.0, 3)
    assert db.catalog_query("select count(*) n from inventory")[0]["n"] == 2
    assert [i["status"] for i in imp.items() if i["committed"]] == ["approved", "approved"]
    assert ids(imp, "skipped") == ["Bead_2/tether1_ppt_1000"]
    assert s.verify_raw().shape[0] == 6


def test_later_commit_adds_files_and_leaves_earlier_records_alone(db, raw, imp):
    for k in ("Bead_2/cal100mw", "Bead_2/tether1_ppt_100", "Bead_2/tether1_ppt_1000"):
        imp.preview(k)
    imp.approve("Bead_2/cal100mw")
    imp.skip("Bead_2/tether1_ppt_1000", "later")
    imp.commit()
    s = db.session("2026-11-19")
    manifest_before, inv_before = s.manifest.copy(), s.read_inventory().copy()
    imp.approve("Bead_2/tether1_ppt_1000")
    imp.commit()
    after = s.manifest
    assert len(after) == len(manifest_before) + 3
    assert after[after["rel_path"].isin(manifest_before["rel_path"])].reset_index(drop=True).equals(
        manifest_before.sort_values("rel_path").reset_index(drop=True))
    assert len(s.read_inventory()) == len(inv_before) + 1
    with pytest.raises(StagingError, match="Nothing to commit"):
        imp.commit()


def test_only_approved_items_can_be_committed(imp):
    imp.preview("Bead_2/cal100mw")
    with pytest.raises(StagingError, match="not approved"):
        imp.commit(["Bead_2/cal100mw"])
    with pytest.raises(StagingError, match="Nothing to commit"):
        imp.commit()
    with pytest.raises(KeyError):
        imp.commit(["Bead_9/nothing"])


def test_committed_item_cannot_be_changed(imp):
    k = "Bead_2/cal100mw"
    imp.preview(k)
    imp.approve(k)
    imp.commit()
    for call in (lambda: imp.reject(k, "x"), lambda: imp.approve(k), lambda: imp.label_run_type(k, "constant"),
                 lambda: imp.process(k)):
        with pytest.raises(StagingError, match="already committed"):
            call()


def test_raw_file_changed_after_scan_is_caught(db, raw, imp):
    k = "Bead_2/tether1_ppt_100"
    imp.preview(k)
    imp.approve(k)
    (raw / "Bead_2" / "tether1_ppt_100.dat").write_text("0.0\t1\n")
    assert imp.changed_files(k) == ["Bead_2/tether1_ppt_100.dat"]
    with pytest.raises(StagedFileChanged):
        imp.commit()
    assert db.list_sessions() == []
    with pytest.raises(StagedFileChanged):
        imp.process(k)
    res = imp.preview(k)
    assert any("changed since scan" in f for f in res["flags"])
    (raw / "Bead_2" / "tether1_ppt_100_params.dat").unlink()
    assert len(imp.changed_files(k)) == 2


def test_commit_refuses_a_different_raw_root_for_an_existing_session(db, raw, imp, tmp_path):
    imp.preview("Bead_2/cal100mw")
    imp.approve("Bead_2/cal100mw")
    imp.commit()
    other = make_raw(tmp_path / "elsewhere")
    imp2 = StagingImport.scan(db, other, "2026-11-19", import_id="imp2")
    imp2.preview("Bead_2/tether1_target")
    imp2.approve("Bead_2/tether1_target")
    with pytest.raises(StagingError, match="raw root"):
        imp2.commit()


def test_duplicate_run_in_session_is_refused(db, raw, imp):
    for k in ("Bead_2/tether1_target",):
        imp.preview(k)
        imp.approve(k)
    imp.commit()
    again = StagingImport.scan(db, raw, "2026-11-19", import_id="imp-again")
    again.preview("Bead_2/tether1_target")
    again.approve("Bead_2/tether1_target")
    with pytest.raises(StagingError, match="already in session"):
        again.commit()


def test_scan_errors(db, raw, tmp_path):
    with pytest.raises(FileNotFoundError):
        StagingImport.scan(db, tmp_path / "nope", "s")
    with pytest.raises(StagingError):
        StagingImport.scan(db, raw, "s", import_id="../x")
    StagingImport.scan(db, raw, "s", import_id="same")
    with pytest.raises(FileExistsError):
        StagingImport.scan(db, raw, "s", import_id="same")
    with pytest.raises(KeyError):
        StagingImport(db, "missing")
    with pytest.raises(StagingError):
        StagingImport(db, "same").items("done")


def test_staging_file_is_plain_json(db, imp):
    data = json.loads((db.root / "staging" / "imp1" / "staging.json").read_text())
    assert data["session"] == "2026-11-19" and len(data["items"]) == 7 and data["history"][0]["event"] == "scan"
