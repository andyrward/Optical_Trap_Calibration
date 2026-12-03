import pandas as pd
import pytest

from optical_trap_gui.core import Database, RawFileMismatch
from optical_trap_gui.core import manifest as mf


def inv_row(**kw):
    row = {"kind": "run", "bead": "Bead_2", "tether": "tether1", "run": "tether1_ppt_100", "run_type": "dynamic",
           "commanded_rate": 100.0, "dat_rel": "Bead_2/tether1_ppt_100.dat", "flags": "", "import_id": "i"}
    row.update(kw)
    return pd.DataFrame([row])


def test_add_session_with_a_subset_of_files(db, raw_tree):
    s = db.add_session("s1", raw_tree, files=["Bead_2/cal100mw.dat"])
    assert list(s.manifest["rel_path"]) == ["Bead_2/cal100mw.dat"]
    with pytest.raises(mf.RawFileMissing):
        db.add_session("s2", raw_tree, files=["Bead_2/nope.dat"])
    with pytest.raises(ValueError):
        db.add_session("s3", raw_tree, files=["../escape.dat"])
    assert "s2" not in db.list_sessions() and "s3" not in db.list_sessions()


def test_add_raw_files_is_append_only(db, raw_tree):
    s = db.add_session("s1", raw_tree, files=["Bead_2/cal100mw.dat"])
    first = s.manifest.copy()
    assert s.add_raw_files(["Bead_2/cal100mw.dat", "Bead_3/cal100mw.dat"]) == 1
    assert len(s.manifest) == 2 and s.manifest.iloc[0].to_dict() == first.iloc[0].to_dict()
    assert db.catalog_query("select n_raw_files n from sessions")[0]["n"] == 2
    # a file that changed on disk is not silently re-recorded
    (raw_tree / "Bead_2" / "cal100mw.dat").write_text("changed")
    with pytest.raises(RawFileMismatch):
        s.add_raw_files(["Bead_2/cal100mw.dat"])
    assert len(s.manifest) == 2


def test_inventory_and_calibration_records_are_not_overwritten(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    assert s.read_inventory().empty and s.read_calibration().empty
    s.append_inventory(inv_row())
    s.append_inventory(inv_row(run="tether1_ppt_1000"))
    assert len(s.read_inventory()) == 2
    with pytest.raises(ValueError, match="already recorded"):
        s.append_inventory(inv_row())
    with pytest.raises(ValueError, match="other than"):
        s.append_inventory(inv_row().assign(session="zzz"))
    with pytest.raises(ValueError, match="Duplicate"):
        s.append_inventory(pd.concat([inv_row(run="a"), inv_row(run="a")]))
    assert s.append_calibration(pd.DataFrame({"bead": ["Bead_2"], "cal_flag": ["x"], "k": [1.0]})) == ["v001"]
    # a second calibration for the same bead is a new version; the first is not changed
    assert s.append_calibration(pd.DataFrame({"bead": ["Bead_2"]})) == ["v002"]
    assert s.calibration_versions("Bead_2") == ["v001", "v002"]
    assert s.read_calibration().set_index("cal_version").loc["v001", "cal_flag"] == "x"
    with pytest.raises(ValueError, match="'bead'"):
        s.append_calibration(pd.DataFrame({"x": [1]}))
    with pytest.raises(ValueError, match="Duplicate bead"):
        s.append_calibration(pd.DataFrame({"bead": ["Bead_3", "Bead_3"]}))
    rows = db.catalog_query("select cal_version, cal_flag, is_active from calibrations order by cal_version")
    assert rows == [{"cal_version": "v001", "cal_flag": "x", "is_active": 0},
                    {"cal_version": "v002", "cal_flag": "", "is_active": 1}]


def test_catalog_with_inventory_rebuilds_identically(db, raw_tree):
    s = db.add_session("s1", raw_tree)
    s.append_inventory(inv_row())
    s.append_calibration(pd.DataFrame({"bead": ["Bead_2"], "cal_flag": [""]}))
    before = db.catalog_digest()
    db.rebuild_catalog()
    assert db.catalog_digest() == before and db.catalog_query("select count(*) n from inventory")[0]["n"] == 1


def test_old_catalog_layout_is_rebuilt_on_open(tmp_path):
    import sqlite3

    root = tmp_path / "db"
    db = Database.create(root, local_overrides_path=tmp_path / "o.json")
    con = sqlite3.connect(db.catalog_path)
    con.execute("DELETE FROM meta WHERE key = 'catalog_layout'")
    con.execute("DROP TABLE inventory")
    con.commit()
    con.close()
    db2 = Database.open(root, local_overrides_path=tmp_path / "o.json")
    assert db2.catalog_query("select count(*) n from inventory")[0]["n"] == 0
    db2.catalog_path.write_bytes(b"not sqlite")
    Database.open(root, local_overrides_path=tmp_path / "o.json").catalog_query("select * from inventory")
