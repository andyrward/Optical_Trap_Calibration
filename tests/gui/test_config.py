import pytest

from optical_trap_gui.core import (CONFIG_ENV_VAR, DB_ROOT_ENV_VAR, Database, DatabaseRootNotConfigured,
                                   resolve_db_root)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    monkeypatch.delenv(DB_ROOT_ENV_VAR, raising=False)
    monkeypatch.setenv(CONFIG_ENV_VAR, str(tmp_path / "no_such_config.toml"))


def test_explicit_argument_wins(monkeypatch, tmp_path):
    monkeypatch.setenv(DB_ROOT_ENV_VAR, str(tmp_path / "from_env"))
    assert resolve_db_root(tmp_path / "explicit") == tmp_path / "explicit"


def test_env_var_beats_config_file(monkeypatch, tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'db_root = "{(tmp_path / "from_config").as_posix()}"\n')
    monkeypatch.setenv(DB_ROOT_ENV_VAR, str(tmp_path / "from_env"))
    assert resolve_db_root(config_path=cfg) == tmp_path / "from_env"


def test_config_file_is_used_when_nothing_else_is_set(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'db_root = "{(tmp_path / "from_config").as_posix()}"\n')
    assert resolve_db_root(config_path=cfg) == tmp_path / "from_config"


def test_missing_setting_gives_a_clear_error_that_names_the_options(tmp_path):
    with pytest.raises(DatabaseRootNotConfigured) as e:
        resolve_db_root(config_path=tmp_path / "nope.toml")
    msg = str(e.value)
    assert DB_ROOT_ENV_VAR in msg and "db_root" in msg and "Dropbox" in msg


def test_create_and_open_use_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv(DB_ROOT_ENV_VAR, str(tmp_path / "env_db"))
    Database.create(local_overrides_path=tmp_path / "o.json")
    db = Database.open(local_overrides_path=tmp_path / "o.json")
    assert db.root == tmp_path / "env_db"


def test_open_without_any_setting_raises(tmp_path):
    with pytest.raises(DatabaseRootNotConfigured):
        Database.open(config_path=tmp_path / "nope.toml")
