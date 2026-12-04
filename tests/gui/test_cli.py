import json

import pytest

from optical_trap_gui import cli
from optical_trap_gui.core import Database

from .synthetic_import import make_legacy, make_raw


@pytest.fixture
def env(tmp_path):
    raw = make_raw(tmp_path / "raw_session")
    legacy = make_legacy(tmp_path / "legacy_out")
    base = ["--db", str(tmp_path / "db")]
    assert cli.main(base + ["scan", "--create-db", "--raw-dir", str(raw), "--session", "2026-11-19",
                            "--import-id", "i1", "--legacy-root", str(legacy)]) == 0
    return base, tmp_path


def run(base, *args):
    return cli.main(base + list(args))


def test_full_cli_flow(capsys, env):
    base, tmp_path = env
    out = capsys.readouterr().out
    assert "Nothing was written to the master store" in out and "tether1_mystery" in out
    db = Database.open(tmp_path / "db")
    assert db.list_sessions() == []
    assert run(base, "approve", "i1", "Bead_2/tether1_ppt_100") == 2           # not viewed yet
    assert "not been viewed" in capsys.readouterr().err
    assert run(base, "preview", "i1", "Bead_2/tether1_ppt_100", "Bead_2/tether1_mystery") == 0
    out = capsys.readouterr().out
    assert "UNCERTAIN" in out and "n_rows" in out
    assert run(base, "process", "i1", "Bead_2/tether1_ppt_100") == 0
    assert run(base, "approve", "i1", "Bead_2/tether1_ppt_100") == 0
    assert run(base, "approve", "i1", "Bead_2/tether1_mystery") == 2
    assert "uncertain run type" in capsys.readouterr().err
    assert run(base, "label-type", "i1", "Bead_2/tether1_mystery", "step_voltage") == 0  # PR #47 alias
    assert run(base, "approve", "i1", "Bead_2/tether1_mystery") == 0
    assert run(base, "reject", "i1", "Bead_2/tether1_mystery", "--reason", "noisy") == 0
    assert run(base, "skip", "i1", "Bead_2/tether1_target", "--reason", "later") == 0
    assert run(base, "label-keys", "i1", "Bead_2/tether1_target", "--tether", "tether9") == 0
    capsys.readouterr()
    assert run(base, "list", "i1", "--status", "skipped") == 0
    assert "tether1_target" in capsys.readouterr().out
    assert run(base, "commit", "i1") == 0
    assert "processing version v001" in capsys.readouterr().out
    assert run(base, "commit", "i1") == 2
    assert "Nothing to commit" in capsys.readouterr().err
    assert run(base, "imports") == 0 and "i1" in capsys.readouterr().out
    assert run(base, "show", "i1") == 0 and "reject" in capsys.readouterr().out
    s = Database.open(tmp_path / "db").session("2026-11-19")
    assert sorted(s.read_inventory()["run"]) == ["tether1_ppt_100"]


def test_cli_json_output_and_errors(env, capsys):
    base, _ = env
    capsys.readouterr()
    assert run(base, "--json", "list", "i1") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["pending"] == 7
    assert run(base, "list", "nope") == 2
    assert "No staging import" in capsys.readouterr().err
    assert run(base, "preview", "i1", "Bead_9/x") == 2
    assert run(base, "reject", "i1", "Bead_2/cal100mw", "--reason", " ") == 2
    with pytest.raises(SystemExit):
        run(base, "reject", "i1", "Bead_2/cal100mw")  # --reason is required
