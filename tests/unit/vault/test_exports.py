"""`vault export` through the Dispatcher: the encrypted file, its refusals and the child's bytes
(import is test_imports.py)."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest
from tests.unit.vault.vault_helpers import (
    PASSPHRASE,
    SECRET,
    RefusingSecrets,
    ask,
    failed,
    no_leak,
    ok,
    run_rows,
    session,
    three_profiles,
)

from debox.contracts import Status
from debox.testing import MemorySecrets, add_profile
from debox.vault import exports, portable

pytestmark = pytest.mark.usefixtures("fast_kdf")


# -- export ------------------------------------------------------------------------------------


def test_export_writes_a_new_encrypted_file_of_the_active_profiles(tmp_path):
    out = tmp_path / "vault.dbxvault"
    with session() as s:
        three_profiles(s)
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(out))
        report = ok(res)
        assert report == {"path": str(out.resolve()), "profiles": 2, "needs_secret": []}
        ids = {n: ok(s.dispatch("vault.show", name=n))["id"] for n in ("erp", "plain")}
        no_leak(res, s)
        (run,) = [r for r in s.runs.list() if r["operation"] == "vault.export"]
        shown = s.runs.show(run_id=run["run_id"])
        assert shown["params"]["passphrase"] == "<redacted>"
    blob = out.read_bytes()
    assert blob.startswith(b"DBXVAULT") and SECRET.encode() not in blob
    assert sorted(p.name for p in tmp_path.iterdir()) == ["debox_home", "vault.dbxvault"]
    got = portable.read(blob, PASSPHRASE)
    erp, plain = got.entries  # by name; the archived profile stays out
    assert (erp.id, plain.id) == (ids["erp"], ids["plain"])  # a restore keys secrets by id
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
        no_leak(res, s)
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
        no_leak(res, s)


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
        three_profiles(s)
        res = ask(s, "vault.export", passphrase=PASSPHRASE)
        assert ok(res) == {"path": None, "profiles": 2, "needs_secret": []}
        blob = res.value
        assert isinstance(blob, bytes) and blob.startswith(b"DBXVAULT")
        assert [e.name for e in portable.read(blob, PASSPHRASE).entries] == ["erp", "plain"]
        rows = run_rows(s)
        assert '"vault.export"' in rows
        assert blob.hex()[:32] not in rows and repr(blob)[:40] not in rows
        assert base64.b64encode(blob).decode()[:32] not in rows  # nor as JSON would carry it
        no_leak(res, s)


@pytest.mark.parametrize("step", ["stage", "move"])
def test_a_write_that_fails_leaves_neither_the_file_nor_its_stage(tmp_path, monkeypatch, step):
    """The export stages beside the target, then moves it. A folder that refuses either (a
    protected or synced folder, a file another program holds) is EXPORT_NOT_WRITTEN, naming
    the file and the error's type, and leaves nothing behind."""
    folder = tmp_path / "out"
    folder.mkdir()
    target = folder / "v.dbxvault"
    real_replace = os.replace

    def refuse_move(src, dst):
        if Path(dst) == target:
            raise PermissionError(13, f"denied {SECRET}")
        return real_replace(src, dst)

    def refuse_stage(path, flags):
        raise PermissionError(13, f"denied {SECRET}")

    if step == "move":
        monkeypatch.setattr(exports.os, "replace", refuse_move)
    else:
        monkeypatch.setattr(exports, "_owner_only", refuse_stage)
    with session() as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(target))
        e = failed(res, "EXPORT_NOT_WRITTEN")
        assert "v.dbxvault" in e.message and str(folder) in e.message
        assert "PermissionError" in e.message and "a folder you can write to" in e.hint
        no_leak(res, s)
    assert list(folder.iterdir()) == []  # no target, no .v.dbxvault.<id>.tmp


def test_a_stage_that_cannot_be_removed_is_named_in_the_hint(tmp_path, monkeypatch):
    """The move fails and the stage can't be removed either (the same file held open): the
    error stays EXPORT_NOT_WRITTEN, and its hint says where the encrypted stage is left."""
    folder = tmp_path / "out"
    folder.mkdir()
    target = folder / "v.dbxvault"
    real_replace, real_unlink = os.replace, Path.unlink

    def refuse_move(src, dst):
        if Path(dst) == target:
            raise PermissionError(13, "denied")
        return real_replace(src, dst)

    def refuse_unlink(self, missing_ok=False):
        if self.parent == folder:
            raise PermissionError(13, "held")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(exports.os, "replace", refuse_move)
    monkeypatch.setattr(Path, "unlink", refuse_unlink)
    with session() as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        res = s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(target))
        e = failed(res, "EXPORT_NOT_WRITTEN")
        assert ".v.dbxvault." in e.hint and str(folder) in e.hint and "encrypted" in e.hint
        no_leak(res, s)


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
        no_leak(res, s)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["debox_home"]


def test_the_facade_exports_too(tmp_path):
    with session() as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        item = s.vault.export(passphrase=PASSPHRASE, path=str(tmp_path / "v"))
        assert item["profiles"] == 1 and item.result.status is Status.SUCCESS
    assert Path(tmp_path / "v").read_bytes().startswith(b"DBXVAULT")
