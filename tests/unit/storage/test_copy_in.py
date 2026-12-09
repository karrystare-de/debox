"""storage.copy_in: from another scope or an outside path, through the write gate (Task 10)."""

from __future__ import annotations

import errno
import io
import sys
from pathlib import Path

import pytest
from tests.unit.storage.storage_helpers import d_fixture, err, files, lake_table, make_d_fixture, ok  # noqa: F401 (pytest fixtures)

from debox.core.tenant import debox_home
from debox.storage.configs import StorageConfig
from debox.tenants import service

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
POSIX_MODES = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")


def test_outside_file_into_project(d, tmp_path):
    src = tmp_path / "data.csv"
    src.write_bytes(b"a,b\n1,2\n")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), path="inputs/data.csv"))
    assert rep["files"] == 1 and rep["bytes"] == 8 and rep["classification"] == "internal"
    assert (files() / "proj/inputs/data.csv").read_bytes() == b"a,b\n1,2\n"
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))  # default: its name
    assert (files() / "proj/data.csv").exists()
    err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "FILE_EXISTS")


def test_scope_folder_recursively_with_its_level(d):
    ok(d.dispatch("storage.create", scope="raw", classification="confidential"))
    ok(d.dispatch("storage.write_file", b"1", scope="raw", path="2026/a.csv"))
    ok(d.dispatch("storage.write_file", b"22", scope="raw", path="2026/sub/b.csv"))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    args = {"scope": "proj", "source": "raw:2026", "path": "inputs/2026"}
    err(d.dispatch("storage.copy_in", **args), "CLASSIFICATION_BLOCKED")
    assert not (files() / "proj/inputs/2026").exists()
    rep = ok(d.dispatch("storage.copy_in", **args, allow_classification="confidential"))
    assert rep["files"] == 2 and rep["bytes"] == 3
    assert rep["classification_override"]["value"] == "confidential"
    assert (files() / "proj/inputs/2026/sub/b.csv").read_bytes() == b"22"


def test_child_scope_level_counts(d):
    ok(d.dispatch("storage.create", scope="raw"))
    ok(d.dispatch("storage.create", scope="raw/hr", classification="restricted"))
    ok(d.dispatch("storage.write_file", b"1", scope="raw/hr", path="pay.csv"))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err(d.dispatch("storage.copy_in", scope="proj", source="raw:"), "CLASSIFICATION_BLOCKED")


def test_missing_source(d):
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err(d.dispatch("storage.copy_in", scope="proj", source="proj:nope.csv"), "FILE_NOT_FOUND")
    err(d.dispatch("storage.copy_in", scope="proj", source="/no/such/file"), "FILE_NOT_FOUND")


def test_other_tenant_source_refused(d):
    service.create(debox_home(), "other")
    theirs = debox_home() / "tenants/other/files/secret.txt"
    theirs.write_bytes(b"theirs")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err(d.dispatch("storage.copy_in", scope="proj", source=str(theirs)), "OTHER_TENANT_PATH")
    err(d.dispatch("storage.copy_in", scope="proj", source=str(theirs.parent)), "OTHER_TENANT_PATH")
    assert not (files() / "proj/secret.txt").exists()


def test_into_lake_or_module_scope_refused(d, tmp_path):
    src = tmp_path / "a.csv"
    src.write_bytes(b"x")
    lake_table(d)
    err(d.dispatch("storage.copy_in", scope="sales", source=str(src)), "LAKE_READ_ONLY")


def test_reads_from_a_lake(d):
    lake_table(d)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source="sales:orders"))
    assert rep["files"] == 1 and (files() / "proj/orders/part-0.parquet").exists()


def test_size_guard(make_d, tmp_path):
    d = make_d(storage=StorageConfig(max_copy_bytes=10))
    src = tmp_path / "big"
    src.mkdir()
    (src / "a").write_bytes(b"x" * 6)
    (src / "b").write_bytes(b"x" * 6)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    e = err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "COPY_TOO_LARGE")
    assert e.message == f"{src} holds 12 B, over the 10 B copy limit"
    assert e.hint.startswith("Copy a smaller folder, or raise StorageConfig.max_copy_bytes")
    assert not (files() / "proj/big").exists()
    # a file has no smaller part to copy: the hint names the limit to raise
    one = tmp_path / "one.csv"
    one.write_bytes(b"x" * 2048)
    e = err(d.dispatch("storage.copy_in", scope="proj", source=str(one)), "COPY_TOO_LARGE")
    assert e.message == f"{one} holds 2.0 KiB, over the 10 B copy limit"
    assert e.hint == (
        "Raise StorageConfig.max_copy_bytes (10 B now) above the file's size: "
        "debox.session(storage=StorageConfig(max_copy_bytes=N))."
    )


def test_a_size_just_over_the_limit_is_given_in_bytes(make_d, tmp_path):
    """2049 B and 2048 B both read 2.0 KiB: rounded, the message would say a file of the
    limit's size is over it, so both are given in bytes."""
    d = make_d(storage=StorageConfig(max_copy_bytes=2048))
    one = tmp_path / "one.csv"
    one.write_bytes(b"x" * 2049)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    e = err(d.dispatch("storage.copy_in", scope="proj", source=str(one)), "COPY_TOO_LARGE")
    assert e.message == f"{one} holds 2,049 B, over the 2,048 B copy limit"
    assert e.hint.startswith("Raise StorageConfig.max_copy_bytes (2,048 B now) above")


@POSIX
def test_links_out_of_the_source_not_followed(d, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_bytes(b"a")
    (src / "inner.txt").symlink_to(src / "a.txt")
    (src / "leak.txt").symlink_to(outside)
    (src / "dir").symlink_to(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), path="in"))
    assert sorted(p.name for p in (files() / "proj/in").iterdir()) == ["a.txt", "inner.txt"]
    assert rep["skipped_links"] == 2


def test_tier_and_completion():
    from debox.core.params import describe
    from debox.session import operations

    ops = {o.name: o for o in operations()}
    assert ops["storage.copy_in"].safety_tier == "S1"
    assert ops["storage.search"].safety_tier == "S0"
    fields = {f.name: f for f in describe(ops["storage.copy_in"].params_cls)}
    assert fields["scope"].complete == "scope"


# -- review fixes ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "where",
    ["home", "tenants", "other_files", "own_catalogs", "own_trash", "own_tenant"],
)
def test_debox_state_is_not_a_source(d, where):
    service.create(debox_home(), "other")
    (debox_home() / "tenants/other/files/secret.txt").write_bytes(b"theirs")
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="a.txt"))["trash_id"]
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    acme = debox_home() / "tenants/acme"
    source = {
        "home": debox_home(),
        "tenants": debox_home() / "tenants",
        "other_files": debox_home() / "tenants/other/files",
        "own_catalogs": acme / "catalogs",
        "own_trash": acme / "temp/trash" / tid,
        "own_tenant": acme,
    }[where]
    res = d.dispatch("storage.copy_in", scope="proj", source=str(source), path="x")
    code = "OTHER_TENANT_PATH" if where == "other_files" else "DEBOX_STATE_PATH"
    e = err(res, code)
    assert not (files() / "proj/x").exists()
    if code == "DEBOX_STATE_PATH":
        assert "SCOPE:PATH" in e.hint


def test_absolute_path_into_own_files_keeps_scope_level(d):
    ok(d.dispatch("storage.create", scope="raw", classification="restricted"))
    ok(d.dispatch("storage.write_file", b"1", scope="raw", path="a.csv"))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    src = str(files() / "raw/a.csv")
    err(d.dispatch("storage.copy_in", scope="proj", source=src), "CLASSIFICATION_BLOCKED")


@POSIX
def test_single_source_must_be_a_regular_file(d, tmp_path):
    import os

    os.mkfifo(tmp_path / "pipe")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err(d.dispatch("storage.copy_in", scope="proj", source=str(tmp_path / "pipe")), "NOT_A_FILE")


def test_size_cap_while_copying(make_d, tmp_path, monkeypatch):
    from debox.storage import copying

    d = make_d(storage=StorageConfig(max_copy_bytes=10))
    src = tmp_path / "grow"
    src.mkdir()
    (src / "a").write_bytes(b"x" * 6)
    (src / "b").write_bytes(b"x" * 6)
    monkeypatch.setattr(copying, "_total", lambda pairs: 0)  # files grew after the check
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    e = err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "COPY_TOO_LARGE")
    assert e.message == f"{src} grew past the 10 B copy limit while it was copied"
    assert not (files() / "proj/grow").exists()
    assert not [p for p in (files() / "proj").rglob("*") if p.name.endswith(".tmp")]


def test_if_exists(d, tmp_path):
    src = tmp_path / "data.csv"
    src.write_bytes(b"v1")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    src.write_bytes(b"v2")
    e = err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "FILE_EXISTS")
    assert "--if-exists overwrite" in e.hint and "--if-exists skip" in e.hint
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), if_exists="skip"))
    assert (rep["files"], rep["bytes"], rep["skipped"]) == (0, 0, ["data.csv"])
    assert (files() / "proj/data.csv").read_bytes() == b"v1"
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), if_exists="overwrite"))
    assert (files() / "proj/data.csv").read_bytes() == b"v2"
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "a").write_bytes(b"1")
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(folder)))
    (folder / "a").write_bytes(b"2")
    (folder / "b").write_bytes(b"3")
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(folder), if_exists="skip"))
    assert (rep["files"], rep["bytes"], rep["skipped"]) == (1, 1, ["f/a"])
    assert (files() / "proj/f/a").read_bytes() == b"1" and (files() / "proj/f/b").exists()
    (folder / "a").write_bytes(b"4")
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(folder), if_exists="overwrite"))
    assert rep["files"] == 2 and "skipped" not in rep
    assert (files() / "proj/f/a").read_bytes() == b"4" and (files() / "proj/f/b").exists()


# -- review round 2 -------------------------------------------------------------------


def _swapped_above(path):
    """`path` with a folder above DEBOX_HOME spelled in the other case."""
    home = debox_home()
    rel = path.relative_to(home.parent)
    return home.parent.parent / home.parent.name.swapcase() / rel


@pytest.mark.parametrize("where", ["tenants", "other_files", "own_catalogs", "own_trash"])
def test_case_variant_above_home_refused(d, where):
    from debox.core.tenant import case_insensitive

    if not case_insensitive(debox_home().parent):
        pytest.skip("case-sensitive filesystem")
    service.create(debox_home(), "other")
    (debox_home() / "tenants/other/files/secret.txt").write_bytes(b"theirs")
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="a.txt"))["trash_id"]
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    acme = debox_home() / "tenants/acme"
    source = {
        "tenants": debox_home() / "tenants",
        "other_files": debox_home() / "tenants/other/files",
        "own_catalogs": acme / "catalogs",
        "own_trash": acme / "temp/trash" / tid,
    }[where]
    res = d.dispatch("storage.copy_in", scope="proj", source=str(_swapped_above(source)), path="x")
    err(res, "OTHER_TENANT_PATH" if where == "other_files" else "DEBOX_STATE_PATH")
    assert not (files() / "proj/x").exists()


def test_case_variant_of_files_keeps_scope_level(d):
    from debox.core.tenant import case_insensitive

    if not case_insensitive(debox_home().parent):
        pytest.skip("case-sensitive filesystem")
    ok(d.dispatch("storage.create", scope="raw", classification="restricted"))
    ok(d.dispatch("storage.write_file", b"1", scope="raw", path="a.csv"))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    acme = _swapped_above(debox_home() / "tenants/acme")
    for src in (acme / "FILES/RAW/a.csv", acme / "FILES/raw"):
        err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "CLASSIFICATION_BLOCKED")


def test_overwrite_into_folder_rolls_back_on_failure(d, tmp_path, monkeypatch):
    import os

    src = tmp_path / "f"
    src.mkdir()
    (src / "a").write_bytes(b"old")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    (src / "a").write_bytes(b"new")
    (src / "b").write_bytes(b"new")
    (src / "sub").mkdir()
    (src / "sub/c").write_bytes(b"new")
    real = os.replace

    def replace(a, b, *args, **kw):
        if str(b).endswith(os.sep + "c"):
            raise OSError("disk full")
        return real(a, b, *args, **kw)

    monkeypatch.setattr(os, "replace", replace)
    res = d.dispatch("storage.copy_in", scope="proj", source=str(src), if_exists="overwrite")
    assert not res.ok
    monkeypatch.setattr(os, "replace", real)  # not undo(): that also drops DEBOX_HOME
    dest = files() / "proj/f"
    assert sorted(p.name for p in dest.iterdir()) == ["a"]
    assert (dest / "a").read_bytes() == b"old"
    assert sorted(p.name for p in (files() / "proj").iterdir() if p.name.startswith(".f")) == []


# -- review round 3 -------------------------------------------------------------------


def test_failed_put_back_keeps_the_backup(d, tmp_path, monkeypatch):
    import os

    src = tmp_path / "f"
    src.mkdir()
    (src / "a").write_bytes(b"old")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    (src / "a").write_bytes(b"new")
    (src / "c").write_bytes(b"new")
    real = os.replace
    backups = []

    def replace(a, b, *args, **kw):
        if str(b).endswith(os.sep + "c"):
            raise OSError("disk full")  # the merge fails...
        if str(b).endswith(os.sep + "a") and str(a) in backups:
            raise OSError("still full")  # ...and so does putting `a` back
        if os.sep + "proj" + os.sep in str(a) and str(a).endswith(os.sep + "a"):
            backups.append(str(b))
        return real(a, b, *args, **kw)

    monkeypatch.setattr(os, "replace", replace)
    e = err(
        d.dispatch("storage.copy_in", scope="proj", source=str(src), if_exists="overwrite"),
        "COPY_ROLLBACK_INCOMPLETE",
    )
    monkeypatch.setattr(os, "replace", real)
    assert backups and Path(backups[0]).read_bytes() == b"old"  # kept, not deleted
    assert str(Path(backups[0]).parent) in e.message or str(Path(backups[0]).parent) in e.hint


def test_staging_lives_in_temp_not_the_scope(d, tmp_path, monkeypatch):
    from debox.storage import copying

    src = tmp_path / "f"
    src.mkdir()
    (src / "a").write_bytes(b"1")
    seen = []
    real = copying._merge_or_rename

    def spy(*a, **k):
        dots = (p for p in (files() / "proj").rglob("*") if p.name.startswith("."))
        seen.extend(p for p in dots if p not in scaffold)
        seen.append(a[1])  # the staging folder
        return real(*a, **k)

    monkeypatch.setattr(copying, "_merge_or_rename", spy)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    scaffold = set((files() / "proj").rglob("*"))  # .git, .gitignore: written by create
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    staged = seen[-1]
    assert seen[:-1] == []
    assert str(staged).startswith(str(debox_home() / "tenants/acme/temp"))
    assert len(staged.name) <= 12


# -- review round 4: gc and a running copy -------------------------------------------


def _five(tmp_path) -> Path:
    src = tmp_path / "f"
    (src / "sub").mkdir(parents=True)
    for n in ("x0", "x1", "x2", "x3", "sub/x4"):
        (src / n).write_bytes(b"1")
    return src


def _at_third_source(monkeypatch, src: Path, act) -> None:
    """Run `act` just before copy_in opens its third source file (two are staged)."""
    import builtins

    from debox.storage import copying

    n = [0]

    def op(p, *a, **k):
        if str(p).startswith(str(src)):
            n[0] += 1
            if n[0] == 3:
                act()
        return builtins.open(p, *a, **k)

    monkeypatch.setattr(copying, "open", op, raising=False)


def _gc_copy_work() -> dict:
    """gc's pass over copy staging, two hours from now (every folder counts as old)."""
    from datetime import UTC, datetime, timedelta

    from debox.core.tenant import resolve_tenant
    from debox.storage import trash

    tenant = resolve_tenant(debox_home(), "acme")
    return trash._copy_work(tenant, datetime.now(UTC) + timedelta(hours=2), remove=True)


def test_gc_leaves_a_running_copy(d, tmp_path, monkeypatch):
    src = _five(tmp_path)
    seen = []
    _at_third_source(monkeypatch, src, lambda: seen.append(_gc_copy_work()))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    assert seen == [{"copy_leftovers": 0, "copy_running": 1}]
    dest = files() / "proj/f"
    assert rep["files"] == 5
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()) == [
        "sub/x4",
        "x0",
        "x1",
        "x2",
        "x3",
    ]
    assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []


@pytest.mark.parametrize("lost", ["folder", "file"])
def test_vanished_staging_fails_cleanly(d, tmp_path, monkeypatch, lost):
    import shutil

    src = _five(tmp_path)
    copy = debox_home() / "tenants/acme/temp/copy"

    def vanish():
        (staged,) = copy.glob("*/s")
        shutil.rmtree(staged) if lost == "folder" else (staged / "x0").unlink()

    _at_third_source(monkeypatch, src, vanish)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    scaffold = sorted((files() / "proj").rglob("*"))
    err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "COPY_STAGING_LOST")
    assert sorted((files() / "proj").rglob("*")) == scaffold  # nothing moved into the scope


def test_gc_during_a_merge_keeps_the_originals(d, tmp_path, monkeypatch):
    import os

    src = tmp_path / "f"
    src.mkdir()
    (src / "a").write_bytes(b"old")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    (src / "a").write_bytes(b"new")
    (src / "c").write_bytes(b"new")
    real = os.replace
    seen = []

    def replace(a, b, *args, **kw):
        if str(b).endswith(os.sep + "c"):
            raise OSError("disk full")  # the merge fails after gc ran: roll back
        out = real(a, b, *args, **kw)
        if os.sep + "b" + os.sep in str(b) and not seen:  # the original just went to b/
            seen.append(_gc_copy_work())
        return out

    monkeypatch.setattr(os, "replace", replace)
    res = d.dispatch("storage.copy_in", scope="proj", source=str(src), if_exists="overwrite")
    monkeypatch.setattr(os, "replace", real)
    assert not res.ok and seen == [{"copy_leftovers": 0, "copy_running": 1}]
    dest = files() / "proj/f"
    assert sorted(p.name for p in dest.iterdir()) == ["a"]
    assert (dest / "a").read_bytes() == b"old"


def test_rollback_hint_names_the_destination_root(d, tmp_path, monkeypatch):
    import os

    src = tmp_path / "f"
    (src / "sub").mkdir(parents=True)
    (src / "sub/a").write_bytes(b"old")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    (src / "sub/a").write_bytes(b"new")
    (src / "sub/c").write_bytes(b"new")
    real = os.replace
    dest = files() / "proj/f"

    def replace(a, b, *args, **kw):
        back = str(b) == str(dest / "sub/a") and os.sep + "b" + os.sep in str(a)
        if str(b).endswith(os.sep + "c") or back:
            raise OSError("disk full")  # the merge, then the put-back of sub/a
        return real(a, b, *args, **kw)

    monkeypatch.setattr(os, "replace", replace)
    e = err(
        d.dispatch("storage.copy_in", scope="proj", source=str(src), if_exists="overwrite"),
        "COPY_ROLLBACK_INCOMPLETE",
    )
    monkeypatch.setattr(os, "replace", real)
    assert f"{dest} " in e.hint and str(dest / "sub") not in e.hint


# -- move (Task 22) ---------------------------------------------------------------------------


def _drop(tmp_path, name: str = "a.csv", data: bytes = b"a,b\n1,2\n") -> Path:
    """A file in an outside drop folder."""
    src = tmp_path / "drop" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    return src


def _across_disks(monkeypatch) -> list:
    """Make the move's rename fail as it does across disks (EXDEV); returns its calls."""
    from debox.storage import copying

    calls = []

    def refuse(a, b):
        calls.append((a, b))
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(copying, "_rename", refuse)
    return calls


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _no_temp_files(scope: str = "proj") -> bool:
    return not [p for p in (files() / scope).rglob("*") if p.name.endswith(".tmp")]


def test_move_same_disk_is_rename(d, tmp_path):
    src = _drop(tmp_path)
    ino = src.stat().st_ino
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move"))
    dest = files() / "proj/a.csv"
    assert not src.exists() and dest.read_bytes() == b"a,b\n1,2\n"
    assert dest.stat().st_ino == ino  # the same file, renamed, not a copy
    assert (rep["mode"], rep["files"], rep["bytes"], rep["path"]) == ("move", 1, 8, "a.csv")
    folder = tmp_path / "drop" / "f"
    (folder / "sub").mkdir(parents=True)
    (folder / "x").write_bytes(b"1")
    (folder / "sub/y").write_bytes(b"22")
    ino = (folder / "sub/y").stat().st_ino
    args = {"scope": "proj", "source": str(folder), "path": "in/f", "mode": "move"}
    rep = ok(d.dispatch("storage.copy_in", **args))
    assert not folder.exists() and _tree(files() / "proj/in/f") == {"x": b"1", "sub/y": b"22"}
    assert (files() / "proj/in/f/sub/y").stat().st_ino == ino
    assert (rep["files"], rep["bytes"]) == (2, 3)


def test_move_across_disks_verifies_then_deletes(d, tmp_path, monkeypatch):
    import hashlib

    from debox.storage import copying

    calls = _across_disks(monkeypatch)
    hashed = []
    real = copying.sha256_of
    monkeypatch.setattr(copying, "sha256_of", lambda p: hashed.append(Path(p)) or real(p))
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move"))
    assert calls and not src.exists()
    assert (files() / "proj/a.csv").read_bytes() == b"a,b\n1,2\n"
    assert rep["sha256"] == hashlib.sha256(b"a,b\n1,2\n").hexdigest()
    assert hashed and all(p.parent == files() / "proj" for p in hashed)  # the copy is checked
    assert _no_temp_files()
    folder = tmp_path / "drop" / "f"
    (folder / "sub").mkdir(parents=True)
    (folder / "x").write_bytes(b"1")
    (folder / "sub/y").write_bytes(b"22")
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(folder), mode="move"))
    assert not folder.exists() and _tree(files() / "proj/f") == {"x": b"1", "sub/y": b"22"}
    assert (rep["files"], rep["bytes"]) == (2, 3) and len(hashed) == 3
    assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []


def _with_empty_folders(folder: Path) -> Path:
    """A folder holding a file, an empty folder and an empty folder inside a folder."""
    (folder / "empty").mkdir(parents=True)
    (folder / "deep/er").mkdir(parents=True)
    (folder / "x").write_bytes(b"1")
    return folder


def _layout(root: Path) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix() + ("/" if p.is_dir() else "") for p in root.rglob("*")
    )


def test_move_keeps_empty_folders(d, tmp_path, monkeypatch):
    """A folder arrives whole, empty folders and all, renamed or copied across disks."""
    whole = ["deep/", "deep/er/", "empty/", "x"]
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    near = _with_empty_folders(tmp_path / "drop" / "near")
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(near), mode="move"))
    assert _layout(files() / "proj/near") == whole and not near.exists()
    _across_disks(monkeypatch)
    far = _with_empty_folders(tmp_path / "drop" / "far")
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(far), mode="move"))
    assert _layout(files() / "proj/far") == whole and not far.exists()
    assert (rep["files"], rep["bytes"]) == (1, 1)
    assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []


def test_move_original_delete_fails_partial(d, tmp_path, monkeypatch):
    import os

    from debox.contracts import Status
    from debox.storage import copying

    monkeypatch.setenv("HOME", str(tmp_path))  # the hint shortens the home folder to ~
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _across_disks(monkeypatch)
    refused = []

    def in_use(path):
        refused.append(Path(path).name)
        raise PermissionError(errno.EACCES, "in use")

    monkeypatch.setattr(copying, "_delete_original", in_use)
    src = _drop(tmp_path)
    mode = src.stat().st_mode
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    res = d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move")
    assert res.status is Status.PARTIAL and res.ok and refused == ["a.csv"]
    (e,) = res.errors
    assert (e.code, e.category.value) == ("ORIGINAL_KEPT", "CONFLICT")
    assert os.path.join("~", "drop", "a.csv") in e.hint and str(tmp_path) not in e.hint
    assert "proj:a.csv is complete and verified" in e.hint
    assert src.read_bytes() == b"a,b\n1,2\n" and src.stat().st_mode == mode  # untouched
    assert (files() / "proj/a.csv").read_bytes() == b"a,b\n1,2\n"
    assert res.report["original_kept"] == os.path.join("~", "drop", "a.csv")
    # a folder: what can go goes, what can't stays, and the issue says how much
    folder = tmp_path / "drop" / "f"
    folder.mkdir()
    (folder / "x").write_bytes(b"1")
    (folder / "y").write_bytes(b"2")
    real = os.unlink
    monkeypatch.setattr(
        copying, "_delete_original", lambda p: in_use(p) if Path(p).name == "y" else real(p)
    )
    res = d.dispatch("storage.copy_in", scope="proj", source=str(folder), mode="move")
    assert res.status is Status.PARTIAL and res.errors[0].code == "ORIGINAL_KEPT"
    assert "1 of its 2 files" in res.errors[0].message
    assert _tree(folder) == {"y": b"2"} and _tree(files() / "proj/f") == {"x": b"1", "y": b"2"}


def _write_to(path: Path, data: bytes) -> None:
    """Append to `path` and move its change time on, as a program writing to it would."""
    import os

    with open(path, "ab") as fh:
        fh.write(data)
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))


def test_move_keeps_a_file_changed_after_its_check(d, tmp_path, monkeypatch):
    """A file written to after its copy was checked, before its delete, is kept (PARTIAL)."""
    from debox.contracts import Status
    from debox.storage import copying

    _across_disks(monkeypatch)
    src = _drop(tmp_path)
    real_write = copying.write_atomic

    def then_written(root, dest, if_exists, write):
        action = real_write(root, dest, if_exists, write)
        _write_to(src, b"3,4\n")
        return action

    monkeypatch.setattr(copying, "write_atomic", then_written)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    res = d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move")
    assert res.status is Status.PARTIAL and res.errors[0].code == "ORIGINAL_KEPT"
    assert "changed after it was copied" in res.errors[0].message
    assert src.read_bytes() == b"a,b\n1,2\n3,4\n"  # its new bytes stay
    assert (files() / "proj/a.csv").read_bytes() == b"a,b\n1,2\n"
    folder = tmp_path / "drop" / "f"
    folder.mkdir()
    (folder / "x").write_bytes(b"1")
    (folder / "y").write_bytes(b"2")
    real_folder = copying._copy_folder

    def then_y_written(*args):
        late = real_folder(*args)
        _write_to(folder / "y", b"more")
        return late

    monkeypatch.setattr(copying, "_copy_folder", then_y_written)
    res = d.dispatch("storage.copy_in", scope="proj", source=str(folder), mode="move")
    assert res.status is Status.PARTIAL and res.errors[0].code == "ORIGINAL_KEPT"
    assert "y changed after it was copied" in res.errors[0].message
    assert _tree(folder) == {"y": b"2more"}  # x went, y stays with its change
    assert _tree(files() / "proj/f") == {"x": b"1", "y": b"2"}


def test_original_kept_without_a_home_folder(d, tmp_path, monkeypatch):
    from debox.contracts import Status
    from debox.storage import copying

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    def in_use(path):
        raise PermissionError(errno.EACCES, "in use")

    _across_disks(monkeypatch)
    monkeypatch.setattr(copying, "_delete_original", in_use)
    monkeypatch.setattr(Path, "home", staticmethod(no_home))
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    res = d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move")
    assert res.status is Status.PARTIAL and str(src) in res.errors[0].hint


def test_result_is_regular_file_not_link(d, tmp_path, monkeypatch):
    import os

    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    src = _drop(tmp_path)
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), path="copied.csv"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), path="moved.csv", mode="move"))
    src = _drop(tmp_path)
    _across_disks(monkeypatch)
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), path="far.csv", mode="move"))
    for name in ("copied.csv", "moved.csv", "far.csv"):
        dest = files() / "proj" / name
        st = os.lstat(dest)
        assert not dest.is_symlink() and dest.is_file() and st.st_nlink == 1, name
        assert dest.read_bytes() == b"a,b\n1,2\n"


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:  # Windows without the privilege (Developer Mode or admin)
        pytest.skip("this OS refuses to make a symlink")


def test_move_refuses_links(d, tmp_path):
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    scaffold = sorted((files() / "proj").rglob("*"))
    target = _drop(tmp_path, "real.csv")
    link = tmp_path / "drop" / "link.csv"
    _symlink(link, target)
    e = err(
        d.dispatch("storage.copy_in", scope="proj", source=str(link), mode="move"),
        "MOVE_SOURCE_HAS_LINKS",
    )
    assert "debox storage copy-in" in e.hint
    folder = tmp_path / "drop" / "f"
    (folder / "sub").mkdir(parents=True)
    (folder / "x").write_bytes(b"1")
    _symlink(folder / "sub" / "out.csv", target)
    err(
        d.dispatch("storage.copy_in", scope="proj", source=str(folder), mode="move"),
        "MOVE_SOURCE_HAS_LINKS",
    )
    assert link.is_symlink() and target.read_bytes() == b"a,b\n1,2\n"
    assert (folder / "x").exists() and (folder / "sub/out.csv").is_symlink()
    assert sorted((files() / "proj").rglob("*")) == scaffold  # nothing moved in


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows'")
def test_move_refuses_junctions(d, tmp_path):
    """A junction is a link too (and needs no privilege to make, unlike a symlink)."""
    import _winapi

    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    scaffold = sorted((files() / "proj").rglob("*"))
    target = tmp_path / "drop" / "f"
    target.mkdir(parents=True)
    (target / "x").write_bytes(b"1")
    holder = tmp_path / "drop" / "g"
    holder.mkdir()
    _winapi.CreateJunction(str(target), str(holder / "j"))
    for source in (holder, holder / "j"):  # a folder holding a junction, and a junction
        err(
            d.dispatch("storage.copy_in", scope="proj", source=str(source), mode="move"),
            "MOVE_SOURCE_HAS_LINKS",
        )
    assert (holder / "j").is_junction() and _tree(target) == {"x": b"1"}
    assert sorted((files() / "proj").rglob("*")) == scaffold  # nothing moved in


def test_move_hard_linked_file_copies(d, tmp_path, monkeypatch):
    import os

    from debox.storage import copying

    src = _drop(tmp_path)
    other = tmp_path / "other.csv"
    os.link(src, other)  # a second name for the same bytes (works on NTFS too)
    renamed = []
    real = copying._rename
    monkeypatch.setattr(copying, "_rename", lambda a, b: renamed.append(a) or real(a, b))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move"))
    dest = files() / "proj/a.csv"
    assert renamed == [] and not src.exists()
    assert dest.stat().st_ino != other.stat().st_ino and os.lstat(dest).st_nlink == 1
    other.write_bytes(b"edited")  # the other name's edits never reach the scope
    assert dest.read_bytes() == b"a,b\n1,2\n"


def test_move_needs_outside_source(d, tmp_path):
    ok(d.dispatch("storage.create", scope="raw"))
    ok(d.dispatch("storage.write_file", b"1", scope="raw", path="a.csv"))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    for source in ("raw:a.csv", str(files() / "raw/a.csv"), "raw:"):
        e = err(
            d.dispatch("storage.copy_in", scope="proj", source=source, mode="move"),
            "MOVE_NEEDS_OUTSIDE_SOURCE",
        )
        assert "debox storage trash" in e.hint
    assert (files() / "raw/a.csv").read_bytes() == b"1" and not (files() / "proj/a.csv").exists()


def test_move_folder_needs_a_free_destination(d, tmp_path):
    folder = tmp_path / "drop" / "f"
    folder.mkdir(parents=True)
    (folder / "x").write_bytes(b"1")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    for if_exists in ("overwrite", "skip"):
        args = {"source": str(folder), "mode": "move", "if_exists": if_exists}
        e = err(d.dispatch("storage.copy_in", scope="proj", **args), "INVALID_PARAMS")
        assert "--path" in e.hint
    assert (folder / "x").exists() and not (files() / "proj/f").exists()


def test_move_into_temp_refused(d, tmp_path):
    from tests.unit.storage.storage_helpers import as_, fake_module

    d.register(fake_module("runtimes"))
    made = ok(as_(d, "runtimes", "storage.temp_create", purpose="x", session=d.session_id))
    src = _drop(tmp_path)
    args = {"scope": made["scope"], "source": str(src), "mode": "move"}
    e = err(as_(d, "runtimes", "storage.copy_in", **args), "MOVE_INTO_TEMP")
    assert "project or user scope" in e.hint
    e = err(d.dispatch("storage.copy_in", **args), "MOVE_INTO_TEMP")
    assert src.read_bytes() == b"a,b\n1,2\n" and list(Path(made["path"]).iterdir()) == []


def test_move_hash_mismatch_keeps_original(d, tmp_path, monkeypatch):
    from debox.storage import copying

    _across_disks(monkeypatch)
    real = copying.sha256_of

    def corrupt(path):  # the staged copy goes bad before it is checked
        Path(path).write_bytes(b"garbage")
        return real(path)

    monkeypatch.setattr(copying, "sha256_of", corrupt)
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    e = err(
        d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move"),
        "MOVE_VERIFY_FAILED",
    )
    assert e.category.value == "INTERNAL" and "untouched" in e.hint
    assert src.read_bytes() == b"a,b\n1,2\n"
    assert not (files() / "proj/a.csv").exists() and _no_temp_files()
    folder = tmp_path / "drop" / "f"
    folder.mkdir()
    (folder / "x").write_bytes(b"1")
    err(
        d.dispatch("storage.copy_in", scope="proj", source=str(folder), mode="move"),
        "MOVE_VERIFY_FAILED",
    )
    assert _tree(folder) == {"x": b"1"} and not (files() / "proj/f").exists()
    assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []


def test_move_source_changed_keeps_original(d, tmp_path, monkeypatch):
    import os

    from debox.storage import copying

    _across_disks(monkeypatch)
    src = _drop(tmp_path)
    real = copying.sha256_of

    def written_meanwhile(path):  # something writes to the original during the copy
        with open(src, "ab") as fh:
            fh.write(b"3,4\n")
        st = src.stat()
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        return real(path)

    monkeypatch.setattr(copying, "sha256_of", written_meanwhile)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    e = err(
        d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move"),
        "SOURCE_CHANGED",
    )
    assert e.category.value == "CONFLICT" and "move it again" in e.hint
    assert src.read_bytes() == b"a,b\n1,2\n3,4\n"
    assert not (files() / "proj/a.csv").exists() and _no_temp_files()


def test_move_folder_changed_meanwhile_keeps_original(d, tmp_path, monkeypatch):
    """A file or a folder that arrives in the folder while it is copied stops the move: the
    copy is removed and the original stays whole."""
    from debox.storage import copying

    _across_disks(monkeypatch)
    folder = tmp_path / "drop" / "f"
    folder.mkdir(parents=True)
    (folder / "x").write_bytes(b"1")
    (folder / "y").write_bytes(b"2")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    real = copying.sha256_of
    for arrives, kind in ((folder / "z", "file"), (folder / "new", "folder")):

        def meanwhile(path, arrives=arrives, kind=kind):  # while the copy is checked
            if not arrives.exists():
                arrives.mkdir() if kind == "folder" else arrives.write_bytes(b"new")
            return real(path)

        monkeypatch.setattr(copying, "sha256_of", meanwhile)
        e = err(
            d.dispatch("storage.copy_in", scope="proj", source=str(folder), mode="move"),
            "SOURCE_CHANGED",
        )
        assert e.hint == (
            "Something added or changed a file in the folder while it was copied; move it "
            "again when it is finished."
        )
        assert (folder / "x").read_bytes() == b"1" and (folder / "y").read_bytes() == b"2"
        assert arrives.exists() and not (files() / "proj/f").exists()
        assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []


@pytest.mark.parametrize("winerror", [32, 33])  # a sharing, or a lock, violation
def test_move_busy_source_is_resource_busy(d, tmp_path, monkeypatch, winerror):
    from debox.storage import copying

    def busy(a, b):
        exc = PermissionError(errno.EACCES, "The process cannot access the file")
        exc.winerror = winerror  # what Windows says of a file another program holds open
        raise exc

    monkeypatch.setattr(copying, "_rename", busy)
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    e = err(
        d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move"),
        "RESOURCE_BUSY",
    )
    assert "copy instead" in e.hint
    assert src.read_bytes() == b"a,b\n1,2\n" and not (files() / "proj/a.csv").exists()


def unreadable_source(monkeypatch, name: str, winerror: int | None) -> None:
    """Make opening the source file `name` fail: with `winerror` 32 or 33 as Windows says
    of a file another program holds open (Excel holds a CSV it shows), or a plain permission
    error (errno 13, no winerror) as POSIX says of a file the user may not read."""
    import builtins

    from debox.storage import copying

    def op(p, mode="r", *a, **k):
        if Path(p).name == name and "r" in mode:
            exc = PermissionError(errno.EACCES, "Permission denied")
            if winerror is not None:
                exc.winerror = winerror
            raise exc
        return builtins.open(p, mode, *a, **k)

    monkeypatch.setattr(copying, "open", op, raising=False)


@pytest.mark.parametrize(
    ("winerror", "code", "category"),
    [
        (32, "RESOURCE_BUSY", "RESOURCE"),  # a sharing violation
        (33, "RESOURCE_BUSY", "RESOURCE"),  # a lock violation
        (None, "SOURCE_NOT_READABLE", "PERMISSION"),
    ],
)
def test_a_source_that_cannot_be_read_says_why(d, tmp_path, monkeypatch, winerror, code, category):
    """A source file another program holds open is RESOURCE_BUSY, and one the user may not
    read SOURCE_NOT_READABLE, each naming it, alone or in a folder: never a bug in debox."""
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    src = _drop(tmp_path)
    folder = _xyz(tmp_path)
    for name in ("a.csv", "y"):
        unreadable_source(monkeypatch, name, winerror)
        source = src if name == "a.csv" else folder
        e = err(d.dispatch("storage.copy_in", scope="proj", source=str(source)), code)
        assert e.category.value == category
        named = str(src) if name == "a.csv" else f"y (in {folder})"
        assert named in e.message
        if code == "RESOURCE_BUSY":
            assert "is open in another program" in e.message and "Excel" in e.hint
        else:
            assert e.hint == "Make the file readable to you, then run it again."
        assert not (files() / "proj/a.csv").exists() and not (files() / "proj/f").exists()
        assert _no_temp_files()
        work = debox_home() / "tenants/acme/temp/copy"
        assert not work.exists() or list(work.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' sharing modes")
def test_a_source_another_program_holds_is_resource_busy_for_real(d, tmp_path):
    """Held with no sharing, as Excel holds a CSV it shows: Python's open() says errno 13
    alone, and the copy still tells it from a permission (RESOURCE_BUSY)."""
    import _winapi

    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    handle = _winapi.CreateFile(str(src), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        e = err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "RESOURCE_BUSY")
    finally:
        _winapi.CloseHandle(handle)
    assert f"{src} is open in another program" == e.message and "Excel" in e.hint
    assert not (files() / "proj/a.csv").exists() and _no_temp_files()


@pytest.mark.parametrize("winerror", [None, 5])  # POSIX, and Windows' access denied
def test_move_without_permission_keeps_original(d, tmp_path, monkeypatch, winerror):
    from debox.storage import copying

    def refused(a, b):  # the drop folder is read-only, or another user's
        exc = PermissionError(errno.EACCES, "Permission denied")
        if winerror is not None:
            exc.winerror = winerror
        raise exc

    monkeypatch.setattr(copying, "_rename", refused)
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    e = err(
        d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move"),
        "MOVE_NOT_PERMITTED",
    )
    assert e.category.value == "PERMISSION" and "copy-in" in e.hint
    assert "On Windows, also close any program" in e.hint  # a folder holding an open file
    assert src.read_bytes() == b"a,b\n1,2\n" and not (files() / "proj/a.csv").exists()


def test_move_unreadable_folder_not_permitted(d, tmp_path, monkeypatch):
    """A folder that can't be read, listed first or again before the original goes, stops
    the move with nothing moved and names the folder."""
    from debox.storage import copying

    real, calls = copying._alone, []

    def unreadable(after: int):
        def alone(p):  # lstat of a file in a folder the user can't search
            if Path(p).name == "secret":
                calls.append(p)
                if len(calls) > after:
                    raise PermissionError(errno.EACCES, "Permission denied")
            return real(p)

        return alone

    folder = tmp_path / "drop" / "f"
    (folder / "sub").mkdir(parents=True)
    (folder / "x").write_bytes(b"1")
    (folder / "sub/secret").write_bytes(b"2")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    args = {"scope": "proj", "source": str(folder), "mode": "move"}
    monkeypatch.setattr(copying, "_alone", unreadable(0))
    e = err(d.dispatch("storage.copy_in", **args), "MOVE_NOT_PERMITTED")
    assert e.category.value == "PERMISSION" and "sub" in e.message and "sub" in e.hint
    assert "Nothing was moved" in e.hint
    _across_disks(monkeypatch)  # copied, so the folder is listed again before it goes
    calls.clear()
    monkeypatch.setattr(copying, "_alone", unreadable(1))
    err(d.dispatch("storage.copy_in", **args), "MOVE_NOT_PERMITTED")
    assert len(calls) == 2 and _tree(folder) == {"x": b"1", "sub/secret": b"2"}
    assert not (files() / "proj/f").exists()
    assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []


@POSIX_MODES
def test_move_unreadable_folder_for_real(d, tmp_path):
    import os

    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    folder = tmp_path / "drop" / "f"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub/y").write_bytes(b"2")
    os.chmod(folder / "sub", 0)
    try:  # given back, so pytest can remove the folder
        e = err(
            d.dispatch("storage.copy_in", scope="proj", source=str(folder), mode="move"),
            "MOVE_NOT_PERMITTED",
        )
    finally:
        os.chmod(folder / "sub", 0o700)
    assert "sub" in e.hint and _tree(folder) == {"sub/y": b"2"}
    assert not (files() / "proj/f").exists()


def test_move_mode_not_changed_is_a_warning(d, tmp_path, monkeypatch):
    """Once renamed, the original name is gone: a mode that can't be cleared only warns."""
    from debox.storage import copying

    def refused(path):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(copying, "_no_group_write", refused)
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    res = d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move")
    rep = ok(res)
    (w,) = res.warnings
    assert w.code == "MODE_NOT_CHANGED" and "chmod go-w" in w.hint and "moved" in w.hint
    assert not src.exists() and (files() / "proj/a.csv").read_bytes() == b"a,b\n1,2\n"
    assert rep["files"] == 1


@POSIX_MODES
def test_move_clears_group_write_bits(d, tmp_path):
    import os

    src = _drop(tmp_path)
    os.chmod(src, 0o666)
    folder = tmp_path / "drop" / "f"
    folder.mkdir(mode=0o777)
    os.chmod(folder, 0o777)
    (folder / "x").write_bytes(b"1")
    os.chmod(folder / "x", 0o664)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), mode="move"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(folder), mode="move"))
    for p in (files() / "proj/a.csv", files() / "proj/f", files() / "proj/f/x"):
        assert os.stat(p).st_mode & 0o022 == 0, p
    assert os.stat(files() / "proj/a.csv").st_mode & 0o777 == 0o644


# -- the size prompt, dry run and progress (Task 22) -------------------------------------------


def _terminal(monkeypatch, answer: str | None) -> list[str]:
    """A terminal whose person answers `answer`; None: being asked fails the test."""
    from debox.storage import projects

    asked: list[str] = []

    def ask(question: str) -> str:
        assert answer is not None, f"asked: {question}"
        asked.append(question)
        return answer

    monkeypatch.setattr(projects, "interactive", lambda: True)
    monkeypatch.setattr(projects, "ask", ask)
    return asked


def test_large_copy_prompts_in_tty(make_d, tmp_path, monkeypatch):
    d = make_d(storage=StorageConfig(copy_warn_bytes=4))  # never a real 1 GiB file
    src = _drop(tmp_path)  # 8 bytes
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    asked = _terminal(monkeypatch, "n")
    e = err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "COPY_NOT_CONFIRMED")
    assert e.category.value == "PERMISSION" and "--confirm" in e.hint and "--dry-run" in e.hint
    assert asked == [f"Copy 8 B from {src} into proj:a.csv? [y/N] "]
    assert not (files() / "proj/a.csv").exists() and _no_temp_files()
    asked = _terminal(monkeypatch, "y")
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    assert len(asked) == 1 and rep["bytes"] == 8
    assert (files() / "proj/a.csv").read_bytes() == b"a,b\n1,2\n"
    _terminal(monkeypatch, None)  # a call that is refused fails before it asks
    err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "FILE_EXISTS")
    # a move asks only when it copies: never for a rename, and across disks it does
    asked = _terminal(monkeypatch, "y")
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), path="b.csv", mode="move"))
    assert asked == [] and not src.exists()
    src = _drop(tmp_path)
    _across_disks(monkeypatch)
    asked = _terminal(monkeypatch, "n")
    err(
        d.dispatch("storage.copy_in", scope="proj", source=str(src), path="c.csv", mode="move"),
        "COPY_NOT_CONFIRMED",
    )
    assert asked == [f"Move 8 B from {src} into proj:c.csv? [y/N] "] and src.exists()
    # small copies are not asked about
    small = _drop(tmp_path, "s.csv", b"1234")
    _terminal(monkeypatch, None)
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(small)))


def test_not_confirmed_in_a_child_call(make_d, tmp_path, monkeypatch):
    """A child call (staging a file for a run) has no --confirm to pass: its hint says to
    copy the file in first instead."""
    from tests.unit.storage.storage_helpers import as_, fake_module

    d = make_d(storage=StorageConfig(copy_warn_bytes=4))
    d.register(fake_module("runtimes"))
    made = ok(as_(d, "runtimes", "storage.temp_create", purpose="x", session=d.session_id))
    src = _drop(tmp_path)
    asked = _terminal(monkeypatch, "n")
    e = err(
        as_(d, "runtimes", "storage.copy_in", scope=made["scope"], source=str(src)),
        "COPY_NOT_CONFIRMED",
    )
    # a staged read's question says why, and names no temp scope id
    assert asked == [f"Copy {src} (8 B) into this call's temp folder, to read it? [y/N] "]
    assert e.hint.startswith(  # the child's hint, then which child run it was
        "Nothing was copied. Copy it in first with debox storage copy-in SCOPE PATH "
        "--confirm, then read it from the scope."
    )
    assert list(Path(made["path"]).iterdir()) == []


def test_large_copy_not_asked_without_tty(make_d, tmp_path, monkeypatch):
    from debox.storage import projects

    d = make_d(storage=StorageConfig(copy_warn_bytes=4))
    _terminal(monkeypatch, None)
    monkeypatch.setattr(projects, "interactive", lambda: False)  # a script, CI, a notebook
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    assert (files() / "proj/a.csv").exists()


def test_confirm_skips_the_prompt(make_d, tmp_path, monkeypatch):
    d = make_d(storage=StorageConfig(copy_warn_bytes=4))
    _terminal(monkeypatch, None)
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), confirm=True))
    assert (files() / "proj/a.csv").exists()


def test_dry_run_shows_size(make_d, tmp_path, monkeypatch):
    d = make_d(storage=StorageConfig(copy_warn_bytes=2**20))
    src = _drop(tmp_path, "big.csv", b"x" * (3 * 2**20 // 2))  # 1.5 MiB
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    scaffold = sorted((files() / "proj").rglob("*"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), dry_run=True))
    assert rep["dry_run"] is True and rep["mode"] == "copy" and rep["path"] == "big.csv"
    assert (rep["files"], rep["bytes"], rep["size"]) == (1, 3 * 2**20 // 2, "1.5 MiB")
    assert rep["would_prompt"] is False  # not a terminal
    _terminal(monkeypatch, None)
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), dry_run=True))
    assert rep["would_prompt"] is True
    args = {"source": str(src), "dry_run": True, "confirm": True}
    assert ok(d.dispatch("storage.copy_in", scope="proj", **args))["would_prompt"] is False
    # a move on one disk copies nothing, so it would not ask; across disks it would
    args = {"source": str(src), "dry_run": True, "mode": "move"}
    rep = ok(d.dispatch("storage.copy_in", scope="proj", **args))
    assert (rep["mode"], rep["bytes"], rep["would_prompt"]) == ("move", 3 * 2**20 // 2, False)
    monkeypatch.setattr("debox.storage.copying._same_disk", lambda src, dest: False)
    assert ok(d.dispatch("storage.copy_in", scope="proj", **args))["would_prompt"] is True
    assert sorted((files() / "proj").rglob("*")) == scaffold and src.exists()  # nothing done
    # it checks what the real run checks
    folder = tmp_path / "drop" / "f"
    folder.mkdir()
    (folder / "x").write_bytes(b"1")
    (folder / "y").write_bytes(b"22")
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(folder), dry_run=True))
    assert (rep["files"], rep["bytes"], rep["size"]) == (2, 3, "3 B")
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(folder)))
    args = {"source": str(folder), "dry_run": True}
    err(d.dispatch("storage.copy_in", scope="proj", **args), "FILE_EXISTS")
    (folder / "z").write_bytes(b"333")
    rep = ok(d.dispatch("storage.copy_in", scope="proj", **args, if_exists="skip"))
    assert (rep["files"], rep["bytes"], rep["skipped"]) == (1, 3, ["f/x", "f/y"])
    assert not (files() / "proj/f/z").exists()
    small = make_d(storage=StorageConfig(max_copy_bytes=10))
    err(
        small.dispatch("storage.copy_in", scope="proj", source=str(src), dry_run=True),
        "COPY_TOO_LARGE",
    )


def test_skip_when_the_file_appears_while_asked(make_d, tmp_path, monkeypatch):
    """`skip` keeps a file that appears in the scope while the prompt waits: nothing is
    copied, the report says so, and a move leaves its original as it was."""
    from debox.storage import projects

    d = make_d(storage=StorageConfig(copy_warn_bytes=4))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))

    def appears(name):
        def ask(question: str) -> str:
            (files() / "proj" / name).write_bytes(b"someone else's")
            return "y"

        monkeypatch.setattr(projects, "interactive", lambda: True)
        monkeypatch.setattr(projects, "ask", ask)

    src = _drop(tmp_path)
    appears("a.csv")
    args = {"scope": "proj", "source": str(src), "if_exists": "skip"}
    rep = ok(d.dispatch("storage.copy_in", **args))
    assert (rep["files"], rep["bytes"], rep["skipped"]) == (0, 0, ["a.csv"])
    assert (files() / "proj/a.csv").read_bytes() == b"someone else's" and _no_temp_files()
    _across_disks(monkeypatch)
    moved = _drop(tmp_path, "m.csv")
    mode = moved.stat().st_mode
    appears("m.csv")
    rep = ok(d.dispatch("storage.copy_in", **{**args, "source": str(moved), "mode": "move"}))
    assert (rep["files"], rep["bytes"], rep["skipped"]) == (0, 0, ["m.csv"])
    assert "sha256" not in rep and "original_kept" not in rep
    assert moved.read_bytes() == b"a,b\n1,2\n" and moved.stat().st_mode == mode  # untouched
    assert (files() / "proj/m.csv").read_bytes() == b"someone else's" and _no_temp_files()


def _xyz(tmp_path) -> Path:
    """An outside folder `f` holding x (1 byte), y (2) and z (3)."""
    folder = tmp_path / "drop" / "f"
    folder.mkdir(parents=True)
    for name, data in (("x", b"1"), ("y", b"22"), ("z", b"333")):
        (folder / name).write_bytes(data)
    return folder


def test_skip_keeps_a_folder_s_files_that_appear_while_asked(make_d, tmp_path, monkeypatch):
    """A folder copied with `skip` keeps every file that is there when the merge comes,
    not only those there before the prompt: someone else's file is never replaced, and the
    report counts what was copied."""
    from debox.storage import projects

    d = make_d(storage=StorageConfig(copy_warn_bytes=1))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    folder = _xyz(tmp_path)
    there = files() / "proj/f"
    there.mkdir()
    (there / "x").write_bytes(b"old x")

    def appears(where: Path) -> None:
        def ask(question: str) -> str:
            where.mkdir(exist_ok=True)
            (where / "y").write_bytes(b"someone else's")
            return "y"

        monkeypatch.setattr(projects, "interactive", lambda: True)
        monkeypatch.setattr(projects, "ask", ask)

    appears(there)
    args = {"scope": "proj", "source": str(folder), "if_exists": "skip"}
    rep = ok(d.dispatch("storage.copy_in", **args))
    assert (rep["files"], rep["bytes"], rep["skipped"]) == (1, 3, ["f/x", "f/y"])
    assert _tree(there) == {"x": b"old x", "y": b"someone else's", "z": b"333"}
    assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []
    # a folder that is not there when asked, but is by the merge, is merged the same way
    appears(files() / "proj/g")
    rep = ok(d.dispatch("storage.copy_in", **args, path="g"))
    assert (rep["files"], rep["bytes"], rep["skipped"]) == (2, 4, ["g/y"])
    assert _tree(files() / "proj/g") == {"x": b"1", "y": b"someone else's", "z": b"333"}


def test_a_folder_that_appears_while_asked_is_refused_as_one_there_before(
    make_d, tmp_path, monkeypatch
):
    """Under `fail`, a folder that appears at the destination while the prompt waits, or
    between the last look and the rename (Windows refuses that rename as access denied,
    error 5), is FILE_EXISTS as a folder there before the call is, never RESOURCE_BUSY."""
    import os

    from debox.storage import projects

    d = make_d(storage=StorageConfig(copy_warn_bytes=1))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    folder = _xyz(tmp_path)
    there = files() / "proj/f"

    def appears(question: str) -> str:
        there.mkdir()
        (there / "theirs").write_bytes(b"someone else's")
        return "y"

    monkeypatch.setattr(projects, "interactive", lambda: True)
    monkeypatch.setattr(projects, "ask", appears)
    args = {"scope": "proj", "source": str(folder)}
    late = err(d.dispatch("storage.copy_in", **args), "FILE_EXISTS")
    _terminal(monkeypatch, None)  # refused before it asks, as the folder is there now
    before = err(d.dispatch("storage.copy_in", **args), "FILE_EXISTS")
    assert (late.message, late.hint) == (before.message, before.hint)
    assert _tree(there) == {"theirs": b"someone else's"}
    assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []
    real = os.replace

    def comes_first(a, b, *rest, **kw):  # the folder comes just before the rename
        if Path(b) == files() / "proj/g" and Path(a).is_dir():
            Path(b).mkdir()
            exc = PermissionError(errno.EACCES, "Access is denied")
            exc.winerror = 5  # what Windows says of a folder renamed onto a folder
            raise exc
        return real(a, b, *rest, **kw)

    _terminal(monkeypatch, "y")
    monkeypatch.setattr(os, "replace", comes_first)
    raced = err(d.dispatch("storage.copy_in", **args, path="g"), "FILE_EXISTS")
    monkeypatch.setattr(os, "replace", real)  # not undo(): that also drops DEBOX_HOME
    before = err(d.dispatch("storage.copy_in", **args, path="g"), "FILE_EXISTS")
    assert (raced.message, raced.hint) == (before.message, before.hint)
    assert list((files() / "proj/g").iterdir()) == []
    assert list((debox_home() / "tenants/acme/temp/copy").iterdir()) == []


def test_merge_refusal_comes_before_the_prompt(make_d, tmp_path, monkeypatch):
    """A merge that would be refused (a folder where the source has a file, or a file where
    it has a folder) is refused before anyone is asked and before anything is staged."""
    from debox.storage import copying

    d = make_d(storage=StorageConfig(copy_warn_bytes=1))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    folder = tmp_path / "drop" / "f"
    (folder / "sub").mkdir(parents=True)
    (folder / "x").write_bytes(b"1")
    (folder / "sub/y").write_bytes(b"2")
    staged = []
    monkeypatch.setattr(copying, "_copy_folder", lambda *a, **k: staged.append(a))
    _terminal(monkeypatch, None)  # being asked fails the test
    args = {"scope": "proj", "source": str(folder), "if_exists": "overwrite"}
    there = files() / "proj/f"
    (there / "x").mkdir(parents=True)  # a folder where the source has a file
    e = err(d.dispatch("storage.copy_in", **args), "FILE_EXISTS")
    assert "x" in e.message and "--path" in e.hint
    err(d.dispatch("storage.copy_in", **args, dry_run=True), "FILE_EXISTS")
    (there / "x").rmdir()
    (there / "sub").write_bytes(b"a file")  # a file where the source has a folder
    e = err(d.dispatch("storage.copy_in", **args), "FILE_EXISTS")
    assert "sub" in e.message
    err(d.dispatch("storage.copy_in", **args, dry_run=True), "FILE_EXISTS")
    assert staged == [] and _tree(there) == {"sub": b"a file"}


def test_dry_run_never_prompts(make_d, tmp_path, monkeypatch):
    d = make_d(storage=StorageConfig(copy_warn_bytes=4))
    _terminal(monkeypatch, None)
    src = _drop(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), dry_run=True))
    assert rep["would_prompt"] is True and not (files() / "proj/a.csv").exists()


class _TTY:
    """stderr as a terminal, keeping what is written."""

    def __init__(self) -> None:
        self.text = ""

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.text += text
        return len(text)

    def flush(self) -> None:
        pass


def test_progress_on_stderr_for_big_copies(make_d, tmp_path, monkeypatch):
    from debox.core import sizes

    ticks = iter(range(10**6))  # each look at the clock is a second later
    monkeypatch.setattr(sizes, "monotonic", lambda: next(ticks))
    d = make_d(storage=StorageConfig(copy_warn_bytes=8 * 2**20, max_copy_bytes=2**30))
    big = _drop(tmp_path, "big.bin", b"x" * (3 * 2**20))  # over copy_warn_bytes / 8
    small = _drop(tmp_path, "small.bin", b"x" * 2**20)  # not over it
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err_ = _TTY()
    monkeypatch.setattr(sys, "stderr", err_)
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(big)))
    lines = err_.text.splitlines()
    assert lines[0] == "copying 1.0 MiB of 3.0 MiB (33%)" and lines[-1] == "copied 3.0 MiB"
    assert all(line.startswith(("copying ", "copied ")) for line in lines)
    assert "copying" not in str(rep)  # never in the report
    err_.text = ""
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(small)))
    assert err_.text == ""  # small copies stay quiet
    monkeypatch.setattr(sys, "stderr", io.StringIO())  # not a terminal: quiet too
    ok(d.dispatch("storage.copy_in", scope="proj", source=str(big), path="again.bin"))
    assert sys.stderr.getvalue() == ""


BAD_NAMES = ["a?b.csv", "x.csv.", "q.csv ", "nul", "con.csv", "b.csv:stream", "d./x.csv", "a\x00b"]


def raw_name(path: Path) -> Path:
    """`path` as Windows takes it whole (a trailing dot or space kept), to make a file the
    plain path API would rename."""
    return Path("\\\\?\\" + str(path)) if sys.platform == "win32" else path


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "real"])
@pytest.mark.parametrize("name", BAD_NAMES)
def test_a_target_name_windows_refuses_or_changes_is_invalid(d, tmp_path, name, dry_run):
    """copy_in checks its target's names as write_file does (`scopes.check_names`), before
    anything is written, dry run included: on Windows these failed with no code, landed
    renamed or as a device, or left a stray file."""
    src = tmp_path / "src.csv"
    src.write_bytes(b"a,b\n")
    ok(d.dispatch("storage.create", scope="work"))
    got = d.dispatch("storage.copy_in", scope="work", source=str(src), path=name, dry_run=dry_run)
    assert "Rename" in err(got, "INVALID_NAME").hint
    assert list((files() / "work").iterdir()) == []


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "real"])
def test_a_folder_holding_a_name_windows_refuses_is_invalid(d, tmp_path, mode, dry_run):
    """Every file (and, for a move, folder) name a copied folder holds is checked before
    anything is written, and the refusal names it by its path under the target."""
    src = tmp_path / "batch"
    (src / "sub").mkdir(parents=True)
    (src / "ok.csv").write_bytes(b"1")
    raw_name(src / "sub" / "b.csv ").write_bytes(b"2")
    ok(d.dispatch("storage.create", scope="work"))
    args = {"scope": "work", "source": str(src), "path": "in", "mode": mode}
    e = err(d.dispatch("storage.copy_in", **args, dry_run=dry_run), "INVALID_NAME")
    assert e.message.startswith("in/sub/b.csv : ")
    assert list((files() / "work").iterdir()) == []
    assert (src / "ok.csv").exists()


@pytest.mark.parametrize("skipped", ["node_modules", ".git", ".debox-work"])
def test_a_copy_checks_no_name_in_a_folder_it_leaves_out(d, tmp_path, skipped):
    """A copy leaves SKIP_DIRS and copy_in's own staging folders out, so their names are
    not checked: a Linux project with node_modules/aux.js still copies (a move takes
    everything, so it checks them all)."""
    src = tmp_path / "proj"
    (src / skipped).mkdir(parents=True)
    (src / "ok.csv").write_bytes(b"1")
    (src / skipped / "aux.js").write_bytes(b"2")
    ok(d.dispatch("storage.create", scope="work"))
    args = {"scope": "work", "source": str(src), "path": "in"}
    ok(d.dispatch("storage.copy_in", **args, dry_run=True))
    ok(d.dispatch("storage.copy_in", **args))
    assert sorted(p.name for p in (files() / "work/in").iterdir()) == ["ok.csv"]
    moved = {**args, "path": "moved", "mode": "move"}
    e = err(d.dispatch("storage.copy_in", **moved), "INVALID_NAME")
    assert e.message.startswith(f"moved/{skipped}/aux.js: ")


def test_staging_into_a_temp_scope_keeps_the_file_s_own_name(d, tmp_path):
    """A temp scope holds a call's copy of an outside file under the name the file system
    gave it, for the call to read: no write lands in a scope from there, so the name rule
    is not applied (a Linux file `a?b.csv` can still be fetched)."""
    from tests.unit.storage.storage_helpers import as_, fake_module

    d.register(fake_module("runtimes"))
    made = ok(
        as_(
            d,
            "runtimes",
            "storage.temp_create",
            purpose="files.fetch_all run R1",
            session=d.session_id,
        )
    )
    src = tmp_path / "x.csv"
    src.write_bytes(b"1")
    got = ok(as_(d, "runtimes", "storage.copy_in", scope=made["scope"], source=str(src)))
    assert Path(got["to"]).name == "x.csv"
