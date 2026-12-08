"""`debox doctor`: every module's checks in one summary (moved from test_cli.py, Task 11)."""

from __future__ import annotations

import gc
import json

import keyring
import keyring.backends.fail
import pytest

import debox_echo
from debox.cli import main
from debox.testing import add_profile, inline_session


def run(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def acme(capsys, os_keyring):
    """Tenant acme, and a usable keyring (in memory): the root conftest's fail backend is a
    finding of vault.doctor, which `test_doctor_finds_a_keyring_that_keeps_no_secret` shows."""
    assert run(capsys, "tenant", "create", "acme")[0] == 0


REMOVE_TREE = "debox.storage.temp.remove_tree"  # how temp scopes are deleted


def busy(path, **kw):
    exc = PermissionError(13, "The process cannot access the file")
    exc.winerror = 32  # what Windows says when a file in the folder is still open
    raise exc


def test_doctor_help_names_its_exit_code(capsys):
    for argv in (["--help"], ["doctor", "--help"]):
        with pytest.raises(SystemExit):
            main(argv)
        out = " ".join(capsys.readouterr().out.split())  # argparse wraps long help
        assert "exit code 5 when a check finds something" in out


def test_doctor_summarizes_checks(dummy, acme, capsys):
    code, out, _ = run(capsys, "doctor")
    assert code == 5  # something was found: a script can tell
    assert "echo.doctor" in out and "ECHO_STALE: echo cache is stale" in out
    assert "hint: Run: echo fix" in out
    assert "7 checks, 1 with findings" in out


def test_doctor_without_checks(capsys, monkeypatch):
    from debox import modules

    monkeypatch.setattr(modules, "MODULES", (modules.TENANTS,))
    code, out, _ = run(capsys, "doctor")
    assert code == 0 and "no checks yet" in out


def test_doctor_without_tenant_says_how_to_make_one(capsys):
    code, out, _ = run(capsys, "doctor")  # a fresh install: checks that need a tenant skip
    assert code == 0 and "runs.doctor: skipped" in out and "debox tenant create" in out
    assert "artifacts.doctor: skipped" in out and "storage.doctor: skipped" in out
    assert "runtimes.doctor: skipped" in out and "vault.doctor: skipped" in out
    assert "dataset.doctor: skipped" in out
    assert "6 checks, 0 with findings, 6 skipped" in out
    code, out, _ = run(capsys, "--json", "doctor")
    docs = json.loads(out)["doctors"]
    assert code == 0 and len(docs) == 6
    for res in docs:
        assert res["status"] == "success"
        assert res["warnings"][0]["code"] == "SKIPPED_NO_TENANT"


def test_debox_doctor_aggregates(acme, capsys, monkeypatch):
    code, out, _ = run(capsys, "doctor")
    assert code == 0, out
    for check in ("artifacts", "dataset", "runs", "runtimes", "storage", "vault"):
        assert f"{check}.doctor: ok" in out
    assert "6 checks, 0 with findings" in out
    # a temp scope whose folder could not be removed: a file in it is still open
    with monkeypatch.context() as m:  # until the block ends, the file is still open
        with inline_session("acme", modules=(debox_echo.MODULE,)) as s:
            table = s.echo.fetch_all(n=3)
            m.setattr(REMOVE_TREE, busy)
            del table
            gc.collect()
        code, out, _ = run(capsys, "doctor")  # its own sweep finds it busy too
        assert code == 5, out
        assert "storage.doctor: found" in out and "TEMP_DISCARD_FAILED" in out
        assert "doctor: success" not in out
        assert "hint: Close the session that holds it; the next debox command sweeps it." in out
        assert "artifacts.doctor: ok" in out and "6 checks, 1 with findings" in out
        code, out, _ = run(capsys, "--json", "doctor")
        by_name = {d["operation"]: d for d in json.loads(out)["doctors"]}
        (failed,) = by_name["storage.doctor"]["report"]["temp_discard_failed"]
        assert code == 5 and failed["scope"] and failed["made_for"] == "runtimes"
    # the file was closed: the next command sweeps it, and all is clean
    code, out, _ = run(capsys, "doctor")
    assert code == 0 and "storage.doctor: ok" in out, out


def test_debox_doctor_includes_the_runtimes_findings(acme, capsys):
    from debox.core.tenant import debox_home, resolve_tenant
    from debox.runtimes.catalog import RuntimeCatalog, RuntimeRow

    with RuntimeCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        cat.add(  # a remove that stopped part-way (nothing else needs storage to see it)
            RuntimeRow(
                name="dev",
                scope="runtimes/dev",
                status="broken",
                made_by="manual",
                debox_version="0.1.0",
                created_at="2026-12-01T00:00:00+00:00",
                last_error_code="REMOVING",
            )
        )
    code, out, _ = run(capsys, "doctor")
    assert code == 5, out  # exits like the other checks when it finds something
    assert "runtimes.doctor: found" in out and "RUNTIME_HALF_REMOVED" in out
    assert "otherwise finish it: debox runtimes remove dev" in out
    assert "6 checks, 1 with findings" in out


def test_a_keyring_that_keeps_no_secret_is_found_once_a_profile_has_one(
    capsys, monkeypatch, os_keyring
):
    """keyring's fail backend, as on a machine without a keyring. With no profile holding a
    secret it is a note in the vault's report, and `debox doctor` exits 0; once one holds a
    secret, it is the vault's finding, with the fix."""
    from debox import modules
    from debox.session import session

    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, debox_echo.MODULE))
    assert run(capsys, "tenant", "create", "acme")[0] == 0
    with session("acme") as s:  # the real KeyringStore, on the in-memory backend
        add_profile(s, "plain", "echo")
    keyring.set_keyring(keyring.backends.fail.Keyring())  # os_keyring puts its own back
    code, out, _ = run(capsys, "doctor")
    assert code == 0 and "vault.doctor: ok" in out, out
    code, out, _ = run(capsys, "--json", "doctor")
    (vault,) = [d for d in json.loads(out)["doctors"] if d["operation"] == "vault.doctor"]
    assert vault["report"]["secret_store"]["usable"] is False and vault["warnings"] == []
    keyring.set_keyring(os_keyring)
    with session("acme") as s:
        add_profile(s, "erp", "echo", secret="a-secret")
    keyring.set_keyring(keyring.backends.fail.Keyring())
    code, out, _ = run(capsys, "doctor")
    assert code == 5 and "vault.doctor: found" in out and "SECRET_STORE_UNUSABLE" in out
    assert "keyring.backends.fail.Keyring" in out and "PYTHON_KEYRING_BACKEND" in out
