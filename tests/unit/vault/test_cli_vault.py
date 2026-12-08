"""The vault on the command line: the secret prompt, KEY=VALUE settings, completion, @last."""

from __future__ import annotations

import builtins
import getpass
import importlib
import json
import sys

import pytest
from tests.unit.vault.vault_helpers import SECRET

import debox_echo
from debox import modules
from debox.cli import main
from debox.session import NAMES
from debox.testing import MemorySecrets, inline_session


def run(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def secrets(capsys, monkeypatch) -> MemorySecrets:
    """The CLI on tenant acme with echo, through inline sessions that share one memory store."""
    assert run(capsys, "tenant", "create", "acme")[0] == 0
    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, debox_echo.MODULE))
    store = MemorySecrets()

    def session(tenant=None, environment=None):
        return inline_session(tenant or "acme", environment=environment, secrets=store)

    monkeypatch.setattr(importlib.import_module("debox.cli.main"), "session", session)
    return store


def tty(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def test_secret_prompt_in_tty(secrets, monkeypatch, capsys):
    tty(monkeypatch)
    hidden = []
    monkeypatch.setattr(getpass, "getpass", lambda p="": hidden.append(p) or SECRET)
    monkeypatch.setattr(builtins, "input", lambda p="": pytest.fail(f"asked in the clear: {p}"))
    code, out, err = run(capsys, "vault", "add", "erp", "--platform", "echo")
    assert code == 0, err
    (label,) = hidden
    assert label.startswith("secret (") and label.endswith("[Enter for none]: ")
    assert label.count("Enter") == 1  # the marker says it; the help doesn't repeat it
    assert "has_secret: yes" in out and "note" not in out
    assert SECRET not in out + err
    assert list(secrets.entries.values()) == [SECRET]

    # edit: `--secret -` asks again, hidden
    hidden.clear()
    monkeypatch.setattr(getpass, "getpass", lambda p="": hidden.append(p) or SECRET + "2")
    code, out, err = run(capsys, "vault", "edit", "erp", "--secret", "-", "--json")
    assert code == 0, err
    assert hidden == ["secret: "] and json.loads(out)["report"]["changed"] == ["secret"]
    assert list(secrets.entries.values()) == [SECRET + "2"] and SECRET not in out + err


def test_enter_at_the_prompt_and_no_terminal_add_a_profile_without_a_secret(
    secrets, monkeypatch, capsys
):
    tty(monkeypatch)
    monkeypatch.setattr(getpass, "getpass", lambda p="": "")
    code, out, err = run(capsys, "vault", "add", "erp", "--platform", "echo")
    assert code == 0, err
    assert "has_secret: no" in out and "debox vault edit erp --secret -" in out

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(getpass, "getpass", lambda p="": pytest.fail("asked without a terminal"))
    code, out, err = run(capsys, "vault", "add", "wh", "--platform", "echo", "--json")
    assert code == 0, err
    report = json.loads(out)["report"]
    assert report["has_secret"] is False and "--secret -" in report["note"]
    assert secrets.entries == {}


def test_settings_and_connector_take_key_value_flags(secrets, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    code, out, err = run(
        capsys, "vault", "add", "erp", "--platform", "echo",
        "--settings", "host=db1", "--settings", "port=1521", "--settings", "ssl=true",
        "--connector", "retries=3", "--tag", "dev", "--json",
    )  # fmt: skip
    assert code == 0, err
    report = json.loads(out)["report"]
    assert report["settings"] == {"host": "db1", "port": 1521, "ssl": True}
    assert report["connector"] == {"retries": 3} and report["environment"] == "dev"
    code, out, err = run(capsys, "vault", "edit", "erp", "--settings", "port=null", "--json")
    assert code == 0, err
    assert json.loads(out)["report"]["settings"] == {"host": "db1", "ssl": True}

    code, out, err = run(capsys, "vault", "add", "x", "--platform", "echo", "--settings", "pwd=s3")
    assert code != 0 and "SECRET_IN_SETTINGS" in out + err and "s3" not in out + err


def test_platform_and_profile_names_complete_with_last(secrets, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert run(capsys, "vault", "add", "erp", "--platform", "echo")[0] == 0
    assert run(capsys, "vault", "add", "warehouse", "--platform", "echo")[0] == 0
    assert NAMES["platform"]({}, "") == ["echo"]
    assert NAMES["profile"]({"--tenant": "acme"}, "") == ["erp", "warehouse"]

    def complete(*words):
        code, out, _ = run(capsys, "_complete", *words)
        assert code == 0
        return out.split()

    assert complete("vault", "add", "x", "--platform", "") == ["echo"]  # no @last: not one
    for op in ("show", "test"):
        assert complete("--tenant", "acme", "vault", op, "") == ["erp", "warehouse", "@last"]
    ops = complete("vault", "")
    every = ["add", "archive", "doctor", "edit", "export", "import", "list", "show", "test"]
    assert ops == every  # the planner's and storage's answers are hidden
    code, out, err = run(capsys, "vault", "show", "@last", "--json")
    assert code == 0, err
    assert json.loads(out)["report"]["name"] == "warehouse"


def test_vault_test_on_the_command_line(secrets, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert run(capsys, "vault", "add", "erp", "--platform", "echo")[0] == 0
    code, out, err = run(capsys, "vault", "test", "erp", "--json")
    assert code == 0, err
    report = json.loads(out)["report"]
    assert (report["name"], report["platform"], report["ok"]) == ("erp", "echo", True)
    code, out, err = run(capsys, "vault", "test", "erp")
    assert code == 0 and "ok: yes" in out, out + err


def test_export_asks_for_its_passphrase_hidden(secrets, monkeypatch, capsys, tmp_path, fast_kdf):
    tty(monkeypatch)
    monkeypatch.setattr(getpass, "getpass", lambda p="": SECRET)
    assert run(capsys, "vault", "add", "erp", "--platform", "echo")[0] == 0
    hidden = []
    monkeypatch.setattr(getpass, "getpass", lambda p="": hidden.append(p) or "pass-word-9")
    monkeypatch.setattr(builtins, "input", lambda p="": pytest.fail(f"asked in the clear: {p}"))
    out_file = tmp_path / "v.dbxvault"
    code, out, err = run(capsys, "vault", "export", "--path", str(out_file))
    assert code == 0, out + err
    label, again = hidden  # typed twice: a typo would seal it with a passphrase nobody knows
    assert label.startswith("passphrase (") and "[Enter for none]" not in label  # required
    assert again == "passphrase (again): "
    assert "profiles: 1" in out and "pass-word-9" not in out + err and SECRET not in out + err
    assert out_file.read_bytes().startswith(b"DBXVAULT")
    code, out, err = run(capsys, "vault", "export", "--path", str(out_file))  # asked again
    assert code == 1 and "FILE_EXISTS" in out + err and "--path NEW_FILE" in out + err
    code, out, err = run(capsys, "vault", "export", "--path", str(tmp_path / "x"), "--json")
    error = json.loads(out)["errors"][0]  # --json asks nothing: a required value is missing
    assert code == 2 and error["code"] == "INVALID_PARAMS" and "passphrase" in error["message"]


def test_import_asks_for_a_passphrase_an_old_export_does_without(
    secrets, monkeypatch, capsys, tmp_path, fast_kdf
):
    tty(monkeypatch)
    monkeypatch.setattr(getpass, "getpass", lambda p="": SECRET)
    assert run(capsys, "vault", "add", "erp", "--platform", "echo")[0] == 0
    monkeypatch.setattr(getpass, "getpass", lambda p="": "pass-word-9")
    out_file = tmp_path / "v.dbxvault"
    assert run(capsys, "vault", "export", "--path", str(out_file))[0] == 0
    assert run(capsys, "vault", "archive", "erp")[0] == 0
    hidden = []
    monkeypatch.setattr(getpass, "getpass", lambda p="": hidden.append(p) or "pass-word-9")
    monkeypatch.setattr(builtins, "input", lambda p="": pytest.fail(f"asked in the clear: {p}"))
    code, out, err = run(capsys, "vault", "import", "--path", str(out_file))
    assert code == 0, out + err
    (label,) = hidden
    assert label.startswith("passphrase (") and label.endswith("[Enter for none]: ")
    assert "erp" in out and "pass-word-9" not in out + err and SECRET not in out + err
    code, out, err = run(capsys, "vault", "import", "--path", str(out_file), "--dry-run")
    assert code == 5 and "PROFILE_EXISTS" in out + err and "--on-conflict" in out + err
    code, out, err = run(capsys, "vault", "import", "--path", str(out_file), "--json")
    error = json.loads(out)["errors"][0]  # --json asks nothing
    assert code == 2 and error["code"] == "PASSPHRASE_REQUIRED"
    old = tmp_path / "old.json"
    old.write_text(
        json.dumps(
            {
                "format": "debox.vault.profiles",
                "schema_version": 1,
                "profiles": [
                    {
                        "name": "dev",
                        "platform": "echo",
                        "params": {"host": "db1"},
                        "rebind_required": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(getpass, "getpass", lambda p="": "")  # Enter: none
    code, out, err = run(capsys, "vault", "import", "--path", str(old))
    assert code == 0 and "NEEDS_SECRET" in out + err, out + err
    assert "debox vault edit dev --secret -" in out + err
