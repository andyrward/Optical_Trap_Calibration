import json
import os
import shutil

import pandas as pd
import pytest

from optical_trap_gui.core import (ALLOWED_EDIT_ACTIONS, CycleKey, Database, EditError, ProcessingVersionError,
                                   RawFileError, RawFileMismatch, RawFileMissing, RunKey)

from optical_trap_gui.core.store import edit_records

from .conftest import cycles_frame


def _all_files(root):
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


# ----------------------------------------------------------------------------- keys and sessions
def test_run_and_cycle_keys_include_session():
    a, b = RunKey("2026-11-19", "Bead_2", "tether1", "r"), RunKey("2026-12-02", "Bead_2", "tether1", "r")
    assert a != b and a.replicate != b.replicate
    assert a.run_uid == "2026-11-19/Bead_2/tether1/r"
    assert CycleKey("s", "b", "t", "r", 3).as_dict()["session"] == "s"


def test_database_files_and_layout(db):
    meta = json.loads((db.root / "database.json").read_text())
    assert meta["schema_version"] == 1 and "created" in meta and "tool_version" in meta
    assert db.catalog_path.is_file() and (db.root / "sessions").is_dir() and (db.root / "analysis").is_dir()


def test_session_layout_and_manifest(db, raw_tree):
    s = db.add_session("2026-11-19", raw_tree, date="2026-11-19", notes="synthetic")
    for sub in ("calibration", "processing", "edits"):
        assert (s.dir / sub).is_dir()
    assert (s.dir / "raw_manifest.csv").is_file() and s.edits_path.is_file()
    m = s.manifest
    assert list(m.columns) == ["rel_path", "size_bytes", "sha256", "original_abs_path"]
    assert len(m) == 8 and "Bead_2/tether1_ppt_100.dat" in set(m["rel_path"])
    assert not any(p.endswith("notes.txt") for p in m["rel_path"])
    assert (m["sha256"].str.len() == 64).all() and (m["size_bytes"] > 0).all()


def test_store_never_copies_raw_files(db, raw_tree):
    db.add_session("s1", raw_tree)
    assert not [p for p in _all_files(db.root) if p.endswith(".dat")]
    assert not (db.sessions_dir / "s1" / "raw").exists()


def test_session_labels_are_validated_and_not_overwritten(db, raw_tree):
    for bad in ("", "../x", "a/b", ".hidden", "a b"):
        with pytest.raises(ValueError):
            db.add_session(bad, raw_tree)
    db.add_session("s1", raw_tree)
    with pytest.raises(FileExistsError):
        db.add_session("s1", raw_tree)
    with pytest.raises(KeyError):
        db.session("nope")


def test_same_bead_name_in_two_sessions_stays_distinct(db, raw_tree, tmp_path):
    other = tmp_path / "raw_other"
    shutil.copytree(raw_tree, other)
    (other / "Bead_2" / "tether1_ppt_100.dat").write_text("different bytes")
    a, b = db.add_session("2026-11-19", raw_tree), db.add_session("2026-12-02", other)
    va = a.new_processing_version({"p": 1}, {"cycles": cycles_frame("Bead_2")})
    vb = b.new_processing_version({"p": 1}, {"cycles": cycles_frame("Bead_2")})
    ta, tb = a.read_table("cycles", va), b.read_table("cycles", vb)
    assert set(ta["session"]) == {"2026-11-19"} and set(tb["session"]) == {"2026-12-02"}
    combined = pd.concat([ta, tb])
    assert combined.groupby(["session", "bead", "tether"]).ngroups == 2  # not merged by bead alone
    m_a = a.manifest.set_index("rel_path")["sha256"]
    m_b = b.manifest.set_index("rel_path")["sha256"]
    assert m_a["Bead_2/tether1_ppt_100.dat"] != m_b["Bead_2/tether1_ppt_100.dat"]


# ----------------------------------------------------------------------------- raw files
def test_resolve_ok_and_manifest_is_verified(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    assert s.resolve_raw("Bead_3/cal100mw.dat") == raw_tree.resolve() / "Bead_3" / "cal100mw.dat"
    assert (s.verify_raw()["status"] == "ok").all()


def test_changed_file_is_detected(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    f = raw_tree / "Bead_2" / "cal100mw.dat"
    original = f.read_bytes()
    f.write_bytes(original[:-1] + (b"9" if original[-1:] != b"9" else b"8"))  # same size, different content
    with pytest.raises(RawFileMismatch, match="changed"):
        s.resolve_raw("Bead_2/cal100mw.dat")
    st = s.verify_raw().set_index("rel_path")["status"]
    assert st["Bead_2/cal100mw.dat"] == "hash_mismatch"
    f.write_bytes(original + b"x")  # different size
    assert s.verify_raw().set_index("rel_path")["status"]["Bead_2/cal100mw.dat"] == "size_mismatch"


def test_missing_file_is_detected(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    (raw_tree / "Bead_2" / "cal100mw.dat").unlink()
    with pytest.raises(RawFileMissing, match="remap"):
        s.resolve_raw("Bead_2/cal100mw.dat")
    assert s.verify_raw().set_index("rel_path")["status"]["Bead_2/cal100mw.dat"] == "missing"


def test_unknown_and_unsafe_paths_are_rejected(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    with pytest.raises(RawFileError):
        s.resolve_raw("Bead_9/nope.dat")
    for bad in ("../outside.dat", "/etc/passwd", "C:/outside.dat", "C:\\outside.dat", "\\\\server\\share\\outside.dat"):
        with pytest.raises(ValueError):
            s.resolve_raw(bad)


@pytest.mark.parametrize("scope", ["local", "session"])
def test_remap_raw_root_resolves_same_relative_paths(db, raw_tree, tmp_path, scope):
    s = db.add_session("s1", raw_tree)
    moved = tmp_path / "moved" / "raw_original"
    moved.parent.mkdir()
    shutil.move(str(raw_tree), str(moved))
    with pytest.raises(RawFileMissing):
        s.resolve_raw("Bead_2/cal100mw.dat")
    s.remap_raw_root(moved, scope=scope)
    s = db.session("s1")
    assert s.raw_root == moved.resolve()
    assert s.resolve_raw("Bead_2/cal100mw.dat") == moved.resolve() / "Bead_2" / "cal100mw.dat"
    assert (s.verify_raw()["status"] == "ok").all()
    assert "Bead_2/cal100mw.dat" in set(s.manifest["rel_path"])  # relative paths unchanged
    assert s.manifest["original_abs_path"].str.contains("raw_original").all()  # original path kept for display
    if scope == "session":
        assert s.meta["raw_root_history"][0]["from"] == str(raw_tree.resolve())
    else:
        assert s.recorded_raw_root == raw_tree.resolve()  # shared session.json is untouched


def test_remap_to_a_wrong_or_changed_folder_is_refused_and_changes_nothing(db, raw_tree, tmp_path):
    s = db.add_session("s1", raw_tree)
    wrong = tmp_path / "wrong"
    shutil.copytree(raw_tree, wrong)
    (wrong / "Bead_3" / "cal100mw.dat").write_text("changed")
    with pytest.raises(RawFileError, match="not found unchanged"):
        s.remap_raw_root(wrong, scope="session")
    assert s.raw_root == raw_tree.resolve() and s.meta["raw_root_history"] == []
    with pytest.raises(RawFileMissing):
        db.add_session("s2", tmp_path / "does_not_exist")


# ----------------------------------------------------------------------------- processing versions
def test_new_version_leaves_earlier_version_byte_identical(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    v1 = s.new_processing_version({"det_drop_pn": 1.5}, {"cycles": cycles_frame(), "fe/Bead_2_t1_run": cycles_frame(n=5)})
    before = {p: p.read_bytes() for p in (s.processing_dir / v1).rglob("*") if p.is_file()}
    v2 = s.new_processing_version({"det_drop_pn": 2.0}, {"cycles": cycles_frame(n=4)})
    assert (v1, v2) == ("v001", "v002")
    after = {p: p.read_bytes() for p in (s.processing_dir / v1).rglob("*") if p.is_file()}
    assert before == after
    assert s.verify_processing_version(v1) and s.verify_processing_version(v2)
    assert len(s.read_table("cycles", "v001")) == 3 and len(s.read_table("cycles", "v002")) == 4


def test_processing_json_records_parameters_inputs_and_code(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    v = s.new_processing_version({"det_drop_pn": 1.5}, {"cycles": cycles_frame()}, notes="first pass")
    info = s.processing_info(v)
    assert info["parameters"] == {"det_drop_pn": 1.5} and info["notes"] == "first pass"
    assert len(info["raw_manifest_sha256"]) == 64 and info["tables"][0]["rows"] == 3
    assert "git_commit" in info["code"]


def test_active_version_can_be_switched_back(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    s.new_processing_version({}, {"cycles": cycles_frame(n=1)})
    s.new_processing_version({}, {"cycles": cycles_frame(n=2)})
    assert s.active_version() == "v002" and len(s.read_table("cycles")) == 2
    s.set_active_version("v001")
    assert db.session("s1").active_version() == "v001" and len(s.read_table("cycles")) == 1
    assert db.catalog_query("SELECT active_version FROM sessions")[0]["active_version"] == "v001"
    with pytest.raises(ProcessingVersionError):
        s.set_active_version("v009")


def test_tables_cannot_mix_sessions_or_use_bad_names(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    bad = cycles_frame().assign(session="other")
    with pytest.raises(ProcessingVersionError):
        s.new_processing_version({}, {"cycles": bad})
    for name in ("../x", "/abs", "a b"):
        with pytest.raises(ProcessingVersionError):
            s.new_processing_version({}, {name: cycles_frame()})
    assert s.processing_versions() == []  # failed writes leave no half-made version


def test_failed_processing_write_removes_partial_version(db, raw_tree, monkeypatch):
    s = db.add_session("s1", raw_tree)

    def fail_write(_df, _path, **_kwargs):
        raise OSError("simulated write failure")

    monkeypatch.setattr("optical_trap_gui.core.store.write_parquet", fail_write)
    with pytest.raises(OSError, match="simulated write failure"):
        s.new_processing_version({}, {"cycles": cycles_frame()})

    assert s.processing_versions() == []
    assert not (s.processing_dir / "v001").exists()


def test_parquet_files_carry_the_schema_version(db, raw_tree):
    from optical_trap_gui.core.store import parquet_schema_version

    s = db.add_session("s1", raw_tree)
    s.new_processing_version({}, {"cycles": cycles_frame()})
    assert parquet_schema_version(s.processing_dir / "v001" / "cycles.parquet") == 1
    assert parquet_schema_version(s.edits_path) == 1


# ----------------------------------------------------------------------------- edits
def test_edit_without_reason_is_rejected(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    for reason in ("", "   ", None):
        with pytest.raises(EditError, match="reason"):
            s.add_edit("exclude_cycle", reason, bead="Bead_2", tether="tether1", run="r", cycle=0)
    assert len(s.edits()) == 0


def test_edits_are_appended_and_earlier_rows_are_unchanged(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    v = s.new_processing_version({}, {"cycles": cycles_frame()})
    e1 = s.add_edit("exclude_cycle", "bead stuck to surface", bead="Bead_2", tether="tether1", run="r", cycle=2,
                    processing_version=v)
    first = s.edits().copy()
    e2 = s.add_edit("override_event_time", "event picked too early", bead="Bead_2", tether="tether1", run="r",
                    cycle=1, event_id=1, old_value=14.41, new_value=14.52)
    assert (e1, e2) == (1, 2)
    after = s.edits()
    assert edit_records(after.iloc[:1]) == edit_records(first)
    assert json.loads(after.loc[1, "new_value"]) == 14.52 and after.loc[1, "session"] == "s1"
    assert db.catalog_query("SELECT COUNT(*) AS n FROM edits")[0]["n"] == 2


def test_undo_adds_a_record_and_keeps_history(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    e = s.add_edit("exclude_run", "bad trace", bead="Bead_2", tether="tether1", run="r")
    u = s.undo_edit(e, "excluded by mistake")
    assert len(s.edits()) == 2 and s.edits().loc[1, "action"] == "undo" and s.edits().loc[1, "reverses_edit_id"] == e
    assert s.edits(effective_only=True).empty
    with pytest.raises(EditError, match="already been undone"):
        s.undo_edit(e, "again")
    with pytest.raises(EditError):
        s.undo_edit(u, "cannot undo an undo")
    with pytest.raises(EditError):
        s.undo_edit(99, "no such edit")


def test_edit_validation_of_action_and_keys(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    with pytest.raises(EditError, match="Unknown"):
        s.add_edit("delete_everything", "why not", bead="b")
    with pytest.raises(EditError, match="needs the key down to"):
        s.add_edit("exclude_cycle", "r", bead="b", tether="t", run="r")  # no cycle
    with pytest.raises(EditError, match="needs"):
        s.add_edit("exclude_run", "r", bead="b", run="r")  # tether missing between bead and run
    with pytest.raises(EditError, match="no processing version"):
        s.add_edit("flag_calibration", "r", bead="b", processing_version="v001")
    s.add_edit("flag_calibration", "fit residual high", bead="Bead_2")
    assert "undo" in ALLOWED_EDIT_ACTIONS


# ----------------------------------------------------------------------------- catalog and schema
def _populate(db, raw_tree, tmp_path):
    other = tmp_path / "raw_other"
    shutil.copytree(raw_tree, other)
    a, b = db.add_session("2026-11-19", raw_tree), db.add_session("2026-12-02", other)
    a.new_processing_version({"x": 1}, {"cycles": cycles_frame()})
    a.new_processing_version({"x": 2}, {"cycles": cycles_frame(n=2)})
    a.set_active_version("v001")
    b.new_processing_version({"x": 1}, {"cycles": cycles_frame()})
    a.add_edit("exclude_cycle", "bad", bead="Bead_2", tether="tether1", run="r", cycle=1)
    return a, b


def test_catalog_rebuild_reproduces_the_same_index(db, raw_tree, tmp_path):
    _populate(db, raw_tree, tmp_path)
    before = db.catalog_digest()
    n_raw = db.catalog_query("SELECT COUNT(*) AS n FROM raw_files")[0]["n"]
    assert n_raw == 16
    db.catalog_path.write_bytes(b"this is not a sqlite file")  # a corrupt catalog is not data loss
    db.rebuild_catalog()
    assert db.catalog_digest() == before
    db.catalog_path.unlink()
    reopened = Database.open(db.root, local_overrides_path=db.local_overrides_path)
    assert reopened.catalog_digest() == before


def test_catalog_has_keys_and_rows(db, raw_tree, tmp_path):
    _populate(db, raw_tree, tmp_path)
    rows = db.catalog_query("SELECT session, version, is_active FROM processing_versions ORDER BY session, version")
    assert rows == [
        {"session": "2026-11-19", "version": "v001", "is_active": 1},
        {"session": "2026-11-19", "version": "v002", "is_active": 0},
        {"session": "2026-12-02", "version": "v001", "is_active": 1},
    ]
    assert len(db.catalog_query("SELECT * FROM sessions")) == 2


def test_schema_version_and_migration_hook(db, raw_tree):
    from optical_trap_gui.core import store

    assert db.schema_version == 1
    meta = json.loads((db.root / "database.json").read_text())
    meta["schema_version"] = 99
    (db.root / "database.json").write_text(json.dumps(meta))
    with pytest.raises(RuntimeError, match="newer"):
        Database.open(db.root)
    meta["schema_version"] = 0
    (db.root / "database.json").write_text(json.dumps(meta))
    with pytest.raises(RuntimeError, match="No migration"):
        Database.open(db.root)
    calls = []
    store.MIGRATIONS[0] = lambda root: calls.append(root)
    try:
        assert Database.open(db.root).schema_version == 1 and calls
    finally:
        del store.MIGRATIONS[0]


def test_create_refuses_an_existing_database_and_open_refuses_a_missing_one(db, tmp_path):
    with pytest.raises(FileExistsError):
        Database.create(db.root)
    with pytest.raises(FileNotFoundError):
        Database.open(tmp_path / "nothing_here")


def test_no_locking_code_is_present():
    import inspect

    from optical_trap_gui.core import store

    src = inspect.getsource(store)
    assert "fcntl" not in src and "lockfile" not in src and "threading" not in src
