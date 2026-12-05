"""Tests for the read-only folder-browser endpoint GET /api/fs/list (PR 10).

The endpoint lists subfolders in sorted order, marks a folder holding ``database.json``,
returns the parent, and can optionally list ``.csv`` files.  A missing path, a file path
and a relative path each return a clear error.  Calling the endpoint creates nothing.
The page exposes a Browse button for each of the six path inputs.
"""

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from optical_trap_gui.core import config as cfg  # noqa: E402
from optical_trap_gui.server import app as server  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv(cfg.DB_ROOT_ENV_VAR, raising=False)
    conf = tmp_path / "conf" / "config.toml"
    app = server.create_app(config_path=conf)
    return TestClient(app), tmp_path


# ---------------------------------------------------------------- /api/fs/list
def test_fs_list_subfolders_sorted_and_parent(client, tmp_path):
    c, base = client
    root = tmp_path / "fs_root"
    (root / "zebra").mkdir(parents=True)
    (root / "apple").mkdir()
    (root / "mango").mkdir()
    r = c.get("/api/fs/list", params={"path": str(root)})
    assert r.status_code == 200
    d = r.json()
    assert d["path"] == str(root)
    assert d["parent"] == str(root.parent)
    names = [f["name"] for f in d["subfolders"]]
    assert names == sorted(names, key=str.lower)
    assert names == ["apple", "mango", "zebra"]


def test_fs_list_marks_database_folder(client, tmp_path):
    c, base = client
    root = tmp_path / "fs_db"
    db_child = root / "my_database"
    plain = root / "plain_folder"
    db_child.mkdir(parents=True)
    plain.mkdir()
    (db_child / "database.json").write_text("{}")
    r = c.get("/api/fs/list", params={"path": str(root)})
    assert r.status_code == 200
    folders = {f["name"]: f for f in r.json()["subfolders"]}
    assert folders["my_database"]["is_database"] is True
    assert folders["plain_folder"]["is_database"] is False


def test_fs_list_returns_parent(client, tmp_path):
    c, base = client
    deep = tmp_path / "a" / "b" / "c"
    deep.mkdir(parents=True)
    r = c.get("/api/fs/list", params={"path": str(deep)})
    assert r.status_code == 200
    assert r.json()["parent"] == str(deep.parent)


def test_fs_list_no_path_starts_from_home(client):
    c, _ = client
    r = c.get("/api/fs/list")
    assert r.status_code == 200
    import pathlib
    assert r.json()["path"] == str(pathlib.Path.home())


def test_fs_list_csv_files(client, tmp_path):
    c, base = client
    root = tmp_path / "fs_csv"
    root.mkdir()
    (root / "data.csv").write_text("a,b\n1,2\n")
    (root / "notes.txt").write_text("ignored")
    (root / "results.CSV").write_text("x,y\n")  # case-insensitive
    (root / "sub").mkdir()
    r = c.get("/api/fs/list", params={"path": str(root), "files": "csv"})
    assert r.status_code == 200
    d = r.json()
    csv_names = [f["name"] for f in d["csv_files"]]
    assert set(csv_names) == {"data.csv", "results.CSV"}
    assert "notes.txt" not in csv_names
    # subfolders are still present
    assert any(f["name"] == "sub" for f in d["subfolders"])
    # each csv_file entry has a full path
    for entry in d["csv_files"]:
        assert entry["path"].endswith(entry["name"])


def test_fs_list_database_check_ignores_oserror(client, tmp_path, monkeypatch):
    c, _ = client
    root = tmp_path / "fs_db_error"
    db_child = root / "database_child"
    db_child.mkdir(parents=True)
    marker = db_child / "database.json"

    from pathlib import Path
    original_is_file = Path.is_file

    def guarded_is_file(self):
        if self == marker:
            raise OSError("unreadable marker")
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    r = c.get("/api/fs/list", params={"path": str(root)})
    assert r.status_code == 200
    folders = {f["name"]: f for f in r.json()["subfolders"]}
    assert folders["database_child"]["is_database"] is False


def test_fs_list_csv_check_ignores_oserror(client, tmp_path, monkeypatch):
    c, _ = client
    root = tmp_path / "fs_csv_error"
    root.mkdir()
    unreadable = root / "unreadable.csv"
    readable = root / "readable.csv"
    unreadable.write_text("x")
    readable.write_text("x")

    from pathlib import Path
    original_is_file = Path.is_file

    def guarded_is_file(self):
        if self == unreadable:
            raise OSError("unreadable entry")
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    r = c.get("/api/fs/list", params={"path": str(root), "files": "csv"})
    assert r.status_code == 200
    assert [f["name"] for f in r.json()["csv_files"]] == ["readable.csv"]


def test_fs_list_no_csv_key_without_files_param(client, tmp_path):
    c, base = client
    root = tmp_path / "fs_nocsv"
    root.mkdir()
    (root / "data.csv").write_text("a,b\n")
    r = c.get("/api/fs/list", params={"path": str(root)})
    assert r.status_code == 200
    assert "csv_files" not in r.json()


def test_fs_list_missing_path_is_404(client, tmp_path):
    c, base = client
    r = c.get("/api/fs/list", params={"path": str(tmp_path / "does_not_exist")})
    assert r.status_code == 404
    assert "error" in r.json()


def test_fs_list_file_path_is_400(client, tmp_path):
    c, base = client
    f = tmp_path / "file.txt"
    f.write_text("hello")
    r = c.get("/api/fs/list", params={"path": str(f)})
    assert r.status_code == 400
    assert "error" in r.json()


def test_fs_list_relative_path_is_400(client):
    c, _ = client
    r = c.get("/api/fs/list", params={"path": "relative/path"})
    assert r.status_code == 400
    assert "absolute" in r.json()["error"].lower()


def test_fs_list_expands_tilde_path(client, tmp_path, monkeypatch):
    c, _ = client
    home = tmp_path / "home"
    root = home / "browse_root"
    root.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    r = c.get("/api/fs/list", params={"path": "~/browse_root"})
    assert r.status_code == 200
    assert r.json()["path"] == str(root)


def test_fs_list_creates_nothing(client, tmp_path):
    """Browsing must not create any file or directory."""
    import os

    c, base = client
    root = tmp_path / "fs_safe"
    root.mkdir()
    (root / "sub").mkdir()
    (root / "sub" / "data.csv").write_text("a,b\n")

    def snapshot(path):
        result = set()
        for dirpath, dirnames, filenames in os.walk(path):
            result.add(dirpath)
            for name in filenames:
                result.add(os.path.join(dirpath, name))
        return result

    before = snapshot(root)
    c.get("/api/fs/list", params={"path": str(root)})
    c.get("/api/fs/list", params={"path": str(root / "sub"), "files": "csv"})
    c.get("/api/fs/list", params={"path": str(tmp_path / "nonexistent")})
    after = snapshot(root)
    assert before == after, f"browsing created: {after - before}"


# ---------------------------------------------------------------- page browse buttons
def test_page_has_browse_buttons_for_all_six_inputs(client):
    """The page must expose a Browse button next to each of the six path inputs."""
    c, _ = client
    page = c.get("/").text
    for btn_id in ("browse-dbroot", "browse-remap-root", "browse-scan-raw",
                   "browse-scan-legacy", "browse-scan-legacy-cal", "browse-an-export-dest"):
        assert f'id="{btn_id}"' in page, f"missing Browse button: {btn_id!r}"


def test_page_browse_close_button_has_accessible_label(client):
    c, _ = client
    page = c.get("/").text
    assert 'id="browse-cancel"' in page
    assert 'aria-label="Close folder browser"' in page
