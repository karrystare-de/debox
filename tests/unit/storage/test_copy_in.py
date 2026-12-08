"""storage.copy_in: from another scope or an outside path, through the write gate (Task 10)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from tests.unit.storage.storage_helpers import d_fixture, err, files, lake_table, make_d_fixture, ok  # noqa: F401 (pytest fixtures)

from debox.core.tenant import debox_home
from debox.storage.configs import StorageConfig
from debox.tenants import service

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="symlinks")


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
    assert "max_copy_bytes" in e.hint
    assert not (files() / "proj/big").exists()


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
    from debox.storage import reading

    d = make_d(storage=StorageConfig(max_copy_bytes=10))
    src = tmp_path / "grow"
    src.mkdir()
    (src / "a").write_bytes(b"x" * 6)
    (src / "b").write_bytes(b"x" * 6)
    monkeypatch.setattr(reading, "_total", lambda pairs: 0)  # files grew after the check
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "COPY_TOO_LARGE")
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
    from debox.storage import reading

    src = tmp_path / "f"
    src.mkdir()
    (src / "a").write_bytes(b"1")
    seen = []
    real = reading._merge_or_rename

    def spy(*a, **k):
        dots = (p for p in (files() / "proj").rglob("*") if p.name.startswith("."))
        seen.extend(p for p in dots if p not in scaffold)
        seen.append(a[1])  # the staging folder
        return real(*a, **k)

    monkeypatch.setattr(reading, "_merge_or_rename", spy)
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

    from debox.storage import reading

    n = [0]

    def op(p, *a, **k):
        if str(p).startswith(str(src)):
            n[0] += 1
            if n[0] == 3:
                act()
        return builtins.open(p, *a, **k)

    monkeypatch.setattr(reading, "open", op, raising=False)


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
