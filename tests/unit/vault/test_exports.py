"""`vault export` and `vault import` through the Dispatcher: the encrypted file, the child's bytes,
import planning, conflicts, the dry run, and main's old export."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.unit.vault.vault_helpers import (
    SECRET,
    RefusingSecrets,
    ask,
    failed,
    ok,
    run_rows,
    session,
)

from debox.contracts import Status
from debox.testing import MemorySecrets, add_profile
from debox.vault import portable

PASSPHRASE = "pass-PHRASE-marker-3a7"
pytestmark = pytest.mark.usefixtures("fast_kdf")


def _no_leak(res, s) -> None:
    text = res.to_json() + repr(res) + run_rows(s)
    assert SECRET not in text and PASSPHRASE not in text


def _three(s) -> None:
    """erp (a secret), plain (none) and old (archived)."""
    add_profile(
        s,
        "erp",
        "echo",
        secret=SECRET,
        settings={"host": "db1", "port": 1521},
        connector={"retries": 2},
        tag="dev",
    )
    add_profile(s, "plain", "echo")
    add_profile(s, "old", "echo", secret="old-secret")
    ok(s.dispatch("vault.archive", name="old"))


# -- export ------------------------------------------------------------------------------------


def test_export_writes_a_new_encrypted_file_of_the_active_profiles(tmp_path):
    out = tmp_path / "vault.dbxvault"
    with session() as s:
        _three(s)
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(out))
        report = ok(res)
        assert report == {"path": str(out.resolve()), "profiles": 2, "needs_secret": []}
        _no_leak(res, s)
        (run,) = [r for r in s.runs.list() if r["operation"] == "vault.export"]
        shown = s.runs.show(run_id=run["run_id"])
        assert shown["params"]["passphrase"] == "<redacted>"
    blob = out.read_bytes()
    assert blob.startswith(b"DBXVAULT") and SECRET.encode() not in blob
    assert sorted(p.name for p in tmp_path.iterdir()) == ["debox_home", "vault.dbxvault"]
    got = portable.read(blob, PASSPHRASE)
    erp, plain = got.entries  # by name; the archived profile stays out
    assert (erp.name, erp.secret, erp.tag, erp.settings) == (
        "erp",
        SECRET,
        "dev",
        {"host": "db1", "port": 1521},
    )
    assert (erp.connector, erp.classification) == ({"retries": 2}, "internal")
    assert (plain.name, plain.secret, plain.needs_secret) == ("plain", None, False)


def test_export_refuses_an_existing_file_and_writes_nothing(tmp_path):
    out = tmp_path / "taken.dbxvault"
    out.write_bytes(b"keep me")
    with session() as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(out))
        e = failed(res, "FILE_EXISTS")
        assert "taken.dbxvault" in e.message and "--path" in e.hint
        _no_leak(res, s)
    assert out.read_bytes() == b"keep me"


@pytest.mark.parametrize("git", ["dir", "file"], ids=["repository", "linked worktree"])
def test_export_refuses_a_path_inside_a_git_worktree(tmp_path, git):
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    if git == "dir":
        (repo / ".git").mkdir()
    else:  # a linked worktree's .git is a file naming the real one
        (repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/repo\n", encoding="utf-8")
    with session() as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(repo / "sub" / "v.bin"))
        e = failed(res, "PATH_IN_SOURCE_TREE")
        assert str(repo) in e.message and "outside" in e.hint
    assert not (repo / "sub" / "v.bin").exists()


def test_export_refuses_a_missing_folder(tmp_path):
    with session() as s:
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(tmp_path / "no" / "v"))
        failed(res, "FOLDER_NOT_FOUND")
    assert not (tmp_path / "no").exists()


def test_export_at_the_top_level_needs_a_path():
    with session() as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        res = s.dispatch("vault.export", passphrase=PASSPHRASE)
        e = failed(res, "EXPORT_PATH_REQUIRED")
        assert "debox vault export --path FILE" in e.hint
        _no_leak(res, s)


def test_an_empty_passphrase_is_refused(tmp_path):
    with session() as s:
        e = failed(
            s.dispatch("vault.export", passphrase="", path=str(tmp_path / "v")), "INVALID_PARAMS"
        )
        assert "--passphrase -" in e.hint
    assert not (tmp_path / "v").exists()


def test_a_child_export_returns_the_bytes_and_no_run_keeps_them():
    """Backup (Task 35) is export's child: it gets the encrypted bytes as the call's value,
    which the dispatcher never records."""
    with session() as s:
        _three(s)
        res = ask(s, "vault.export", passphrase=PASSPHRASE)
        assert ok(res) == {"path": None, "profiles": 2, "needs_secret": []}
        blob = res.value
        assert isinstance(blob, bytes) and blob.startswith(b"DBXVAULT")
        assert [e.name for e in portable.read(blob, PASSPHRASE).entries] == ["erp", "plain"]
        rows = run_rows(s)
        assert '"vault.export"' in rows
        assert blob.hex()[:32] not in rows and repr(blob)[:40] not in rows
        _no_leak(res, s)


def test_a_profile_whose_secret_is_gone_is_exported_as_needs_secret(tmp_path):
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        added = add_profile(s, "erp", "echo", secret=SECRET)
        del secrets.entries[("debox/t", added["id"])]
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(tmp_path / "v"))
        assert ok(res)["needs_secret"] == ["erp"]
        (w,) = res.warnings
        assert w.code == "NEEDS_SECRET" and "debox vault edit erp --secret -" in w.hint
    (erp,) = portable.read((tmp_path / "v").read_bytes(), PASSPHRASE).entries
    assert (erp.secret, erp.needs_secret) == (None, True)


def test_a_store_that_cannot_read_fails_the_export_and_writes_nothing(tmp_path):
    secrets = RefusingSecrets()
    with session(secrets=secrets) as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        secrets.refuse.add("get")
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(tmp_path / "v"))
        failed(res, "KEYRING_UNAVAILABLE")
        _no_leak(res, s)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["debox_home"]


def test_the_facade_exports_too(tmp_path):
    with session() as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        item = s.vault.export(passphrase=PASSPHRASE, path=str(tmp_path / "v"))
        assert item["profiles"] == 1 and item.result.status is Status.SUCCESS
    assert Path(tmp_path / "v").read_bytes().startswith(b"DBXVAULT")
