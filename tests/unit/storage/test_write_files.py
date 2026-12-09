"""storage.write_files: many staged files into a scope, every target checked first (Task 24b)."""

from __future__ import annotations

import dataclasses
import os
import shutil
import sys
from pathlib import Path

import pytest
from tests.unit.storage.storage_helpers import (  # noqa: F401 (pytest fixtures)
    as_,
    d_fixture,
    err,
    files,
    folder_of_length,
    long_paths_off,
    make_d_fixture,
    ok,
    runtimes_module,
)

from debox.contracts import Status
from debox.core.params import sanitize
from debox.core.paths import LONG_PATHS_HINT
from debox.core.tenant import case_insensitive
from debox.storage import scopes
from debox.storage.handlers import WriteFiles, WriteFilesParams


def call(d, op, **args):
    """`op` as a module calls it: `staged` and `classification` are for modules only."""
    if not any(m.name == "runtimes" for m in d.modules()):
        d.register(runtimes_module())
    return d.dispatch("runtimes.call", op=op, args=args)


def stage(d, entries: dict[str, bytes]) -> Path:
    """A fresh temp scope's folder holding `entries` at their names, as unpack leaves it."""
    made = ok(call(d, "storage.temp_create", purpose="files.unpack run R1", session=d.session_id))
    folder = Path(made["path"])
    for name, data in entries.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    return folder


def write(d, names, **args):
    return call(d, "storage.write_files", scope="work", names=list(names), **args)


def tree(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


@pytest.fixture(name="work")
def work_fixture(d) -> Path:
    ok(d.dispatch("storage.create", scope="work"))
    return files() / "work"


def test_moves_each_staged_file_into_place(d, work):
    staged = stage(d, {"a.csv": b"aa", "d/b.csv": b"bbb"})
    got = ok(write(d, ["a.csv", "d/b.csv"], dir="in", staged=str(staged)))
    assert tree(work) == {"in/a.csv": b"aa", "in/d/b.csv": b"bbb"}
    assert got["written"] == ["in/a.csv", "in/d/b.csv"] and got["skipped"] == []
    assert got["written_count"] == 2 and got["skipped_count"] == 0 and got["bytes"] == 5
    assert got["scope"] == "work" and "dry_run" not in got
    assert tree(staged) == {}  # moved, not copied
    assert not [p for p in work.rglob("*") if p.name.endswith(".tmp")]


@pytest.mark.parametrize(
    ("existing", "code", "said"),
    [
        ("in/d/b.csv", "FILE_EXISTS", "in/d/b.csv: b.csv already exists"),
        ("in/d", "NOT_A_FOLDER", "in/d/b.csv: d is a file"),
    ],
)
def test_every_target_is_checked_before_the_first_write(d, work, existing, code, said):
    """One target of many refused: nothing is written, and the error names that file."""
    (work / existing).parent.mkdir(parents=True, exist_ok=True)
    (work / existing).write_bytes(b"old")
    staged = stage(d, {"a.csv": b"aa", "d/b.csv": b"bbb"})
    e = err(write(d, ["a.csv", "d/b.csv"], dir="in", staged=str(staged)), code)
    assert e.message.startswith(said)
    assert tree(work) == {existing: b"old"}
    assert tree(staged) == {"a.csv": b"aa", "d/b.csv": b"bbb"}


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry"])
def test_an_existing_target_says_if_exists_or_an_empty_folder(d, work, dry_run):
    """Many files at their own paths can't take free names, as write_file's one file can:
    FILE_EXISTS names `if_exists` and writing into an empty folder; a folder in a file's
    place takes neither `if_exists`, so it says to move the folder or write elsewhere."""
    (work / "in").mkdir()
    (work / "in" / "a.csv").write_bytes(b"old")
    staged = stage(d, {"a.csv": b"aa", "b.csv": b"bb"})
    e = err(
        write(d, ["a.csv", "b.csv"], dir="in", staged=str(staged), dry_run=dry_run), "FILE_EXISTS"
    )
    assert e.message == "in/a.csv: a.csv already exists"
    assert e.hint == (
        "Pass if_exists='overwrite' to replace it or if_exists='skip' to keep it, or write "
        "into an empty folder."
    )
    (work / "in" / "b.csv").mkdir()
    for if_exists in ("fail", "overwrite", "skip"):
        res = write(
            d, ["b.csv"], dir="in", staged=str(staged), dry_run=dry_run, if_exists=if_exists
        )
        e = err(res, "FILE_EXISTS")
        assert e.message == "in/b.csv: b.csv already exists as a folder"
        assert e.hint == (
            "A file can't replace a folder: move the folder out of the way, or write into an "
            "empty folder."
        )
    assert tree(work) == {"in/a.csv": b"old"}
    assert tree(staged) == {"a.csv": b"aa", "b.csv": b"bb"}


def test_a_level_too_high_for_one_target_writes_nothing(d, work):
    ok(d.dispatch("storage.create", scope="work/pub", classification="public"))
    staged = stage(d, {"a.csv": b"aa", "pub/b.csv": b"bbb"})
    names = ["pub/b.csv", "a.csv"]
    e = err(
        write(d, names, staged=str(staged), classification="confidential"),
        "CLASSIFICATION_BLOCKED",
    )
    assert "work/pub" in e.message
    assert tree(work) == {}
    # allowed once: the override recorded is the laxest target's (work/pub, public)
    got = ok(
        write(
            d,
            names,
            staged=str(staged),
            classification="confidential",
            allow_classification="confidential",
        )
    )
    assert got["classification_override"] == {
        "value": "confidential",
        "scope": "public",
        "allowed": "confidential",
    }
    assert tree(work) == {"a.csv": b"aa", "pub/b.csv": b"bbb"}


def test_an_owned_scope_or_a_lake_is_refused(d, work):
    ok(d.dispatch("storage.create", scope="sales", kind="lake"))
    staged = stage(d, {"a.csv": b"aa"})
    got = call(d, "storage.write_files", scope="sales", names=["a.csv"], staged=str(staged))
    err(got, "LAKE_READ_ONLY")
    assert tree(staged) == {"a.csv": b"aa"}


def test_a_link_out_of_the_scope_writes_nothing(d, work, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (work / "out").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this account can't make links")
    staged = stage(d, {"a.csv": b"aa", "out/b.csv": b"bbb"})
    e = err(write(d, ["a.csv", "out/b.csv"], staged=str(staged)), "PATH_OUTSIDE_SCOPE")
    assert e.message.startswith("out/b.csv: ") and "'out' is a link" in e.hint
    assert not (work / "a.csv").exists() and list(outside.iterdir()) == []


def test_a_file_that_is_a_link_out_of_the_scope_writes_nothing(d, work, tmp_path):
    """The gate runs once per folder; a file that is itself a link is judged on its own."""
    (tmp_path / "x.csv").write_bytes(b"theirs")
    try:
        (work / "out.csv").symlink_to(tmp_path / "x.csv")
    except OSError:
        pytest.skip("this account can't make links")
    staged = stage(d, {"a.csv": b"aa", "out.csv": b"mine"})
    names = ["a.csv", "out.csv"]
    e = err(write(d, names, staged=str(staged), if_exists="overwrite"), "PATH_OUTSIDE_SCOPE")
    assert "'out.csv'" in e.message
    assert (tmp_path / "x.csv").read_bytes() == b"theirs" and not (work / "a.csv").exists()


@pytest.mark.parametrize(
    ("dir_", "name", "code"),
    [
        ("in", "/abs.csv", "NOT_STAGED"),  # in/abs.csv in the scope; staged nowhere
        ("in", "C:/x.csv", "INVALID_NAME"),  # a folder `C:` under in/
        ("in", "C:x.csv", "INVALID_NAME"),
        ("", "C:x.csv", "PATH_OUTSIDE_SCOPE"),  # a drive
        ("", "/abs.csv", "PATH_OUTSIDE_SCOPE"),
        ("in", "../x.csv", "NOT_STAGED"),  # x.csv in the scope; out of the staged folder
        ("in", "d/../../../x.csv", "PATH_OUTSIDE_SCOPE"),
        ("in", "d/..", "INVALID_PARAMS"),
        ("in", ".", "INVALID_PARAMS"),
    ],
)
def test_a_name_out_of_the_scope_writes_nothing(d, work, dir_, name, code):
    staged = stage(d, {"a.csv": b"aa"})
    err(write(d, ["a.csv", name], dir=dir_, staged=str(staged)), code)
    assert tree(work) == {} and tree(staged) == {"a.csv": b"aa"}


def test_a_lake_or_an_owned_scope_inside_the_target_is_refused(d, work):
    ok(d.dispatch("storage.create", scope="work/sales", kind="lake"))
    before = tree(work)  # the lake's lake.toml
    staged = stage(d, {"a.csv": b"aa", "sales/b.csv": b"b"})
    e = err(write(d, ["a.csv", "sales/b.csv"], staged=str(staged)), "LAKE_READ_ONLY")
    assert e.message.startswith("sales/b.csv: ")
    assert tree(work) == before


def _lake(d, work, tmp_path):
    ok(d.dispatch("storage.create", scope="work/lk", kind="lake"))


def _lake_gone(d, work, tmp_path):
    """A lake row whose folder was deleted by hand."""
    _lake(d, work, tmp_path)
    shutil.rmtree(work / "lk")


def _laxer_gone(d, work, tmp_path):
    """A public scope inside the (internal) target, its folder deleted by hand."""
    ok(d.dispatch("storage.create", scope="work/pub", classification="public"))
    shutil.rmtree(work / "pub")


def _owned(d, work, tmp_path):
    ok(as_(d, "pipeline", "storage.ensure_module_scope", module="pipeline"))


def _link_out(d, work, tmp_path):
    """`work/out`, a link to a folder outside the scope (a junction where links need a
    privilege)."""
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (work / "out").symlink_to(outside, target_is_directory=True)
        return
    except OSError:
        if sys.platform != "win32":
            pytest.skip("this account can't make links")
    import _winapi

    _winapi.CreateJunction(str(outside), str(work / "out"))


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "real"])
@pytest.mark.parametrize(
    ("scope", "name", "setup"),
    [
        ("work", "lk", _lake_gone),
        ("work", "lk/a.csv", _lake_gone),
        ("work", "lk", _lake),
        ("work", "lk/a.csv", _lake),
        ("work", "pub", _laxer_gone),
        ("work", "pub/a.csv", _laxer_gone),
        ("pipeline", "a.csv", _owned),
        ("work", "out", _link_out),
        ("work", "out/a.csv", _link_out),
    ],
)
def test_write_files_refuses_what_write_file_refuses(
    d, work, tmp_path, scope, name, setup, dry_run
):
    """However the folders lie, write_files refuses each name exactly as write_file would
    (the gate runs once per folder, never skipping a scope a name lands on), and writes
    nothing."""
    setup(d, work, tmp_path)
    before = tree(files())
    level = {"classification": "internal", "dry_run": dry_run}
    one = call(
        d,
        "storage.write_file",
        scope=scope,
        path=name,
        staged=None if dry_run else str(stage(d, {name: b"x"}) / name),
        **level,
    )
    many = call(
        d,
        "storage.write_files",
        scope=scope,
        names=[name],
        staged=None if dry_run else str(stage(d, {name: b"x"})),
        **level,
    )
    assert one.status is Status.FAILED and many.status is Status.FAILED
    assert [e.code for e in many.errors] == [e.code for e in one.errors]
    assert tree(files()) == before


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "real"])
@pytest.mark.parametrize(
    "name",
    [
        "b.csv:stream",
        "b?.csv",
        "a\x00b.csv",
        "nul",
        "con.csv",
        "COM0.txt",
        "b.csv.",
        "b.csv ",
        "d./x.csv",
        "lpt¹/x.csv",
        "a\\b.csv",
        "...",
    ],
)
def test_a_name_windows_refuses_or_changes_is_invalid(d, work, name, dry_run):
    """A name Windows refuses, or would write under another name (a stream, a trailing dot
    or space, a device), is INVALID_NAME before anything is written, by write_file and by
    write_files alike, on every platform."""
    staged = stage(d, {"a.csv": b"aa", "x": b"x"})
    source = {"dry_run": True} if dry_run else {"staged": str(staged / "x")}
    e = err(call(d, "storage.write_file", scope="work", path=name, **source), "INVALID_NAME")
    assert "Rename" in e.hint
    source = {"dry_run": True} if dry_run else {"staged": str(staged)}
    e = err(write(d, ["a.csv", name], **source), "INVALID_NAME")
    shown = name if name.isprintable() else repr(name)  # never a raw control character
    assert e.message.startswith(f"{shown}: ") and e.message.isprintable()
    assert tree(work) == {} and tree(staged) == {"a.csv": b"aa", "x": b"x"}


def test_dry_run_reports_each_action_and_needs_no_staged_files(d, work):
    (work / "keep.csv").write_bytes(b"old")
    (work / "new.csv").write_bytes(b"old")
    names = ["a.csv", "keep.csv"]
    got = ok(write(d, names, if_exists="skip", dry_run=True))
    assert got["actions"] == {"a.csv": "would_write", "keep.csv": "would_skip"}
    assert got["written"] == ["a.csv"] and got["skipped"] == ["keep.csv"]
    assert got["dry_run"] is True and got["written_count"] == 1 and "bytes" not in got
    got = ok(write(d, ["new.csv"], if_exists="overwrite", dry_run=True))
    assert got["actions"] == {"new.csv": "would_overwrite"} and got["written"] == ["new.csv"]
    err(write(d, names, dry_run=True), "FILE_EXISTS")  # if_exists="fail" refuses as the write
    assert tree(work) == {"keep.csv": b"old", "new.csv": b"old"}


def test_skip_keeps_the_file_and_needs_no_staged_copy(d, work):
    (work / "keep.csv").write_bytes(b"old")
    staged = stage(d, {"a.csv": b"aa"})
    got = ok(write(d, ["a.csv", "keep.csv"], staged=str(staged), if_exists="skip"))
    assert got["written"] == ["a.csv"] and got["skipped"] == ["keep.csv"]
    assert got["skipped_count"] == 1 and got["bytes"] == 2
    assert tree(work) == {"a.csv": b"aa", "keep.csv": b"old"}


def test_overwrite_replaces(d, work):
    (work / "a.csv").write_bytes(b"old")
    staged = stage(d, {"a.csv": b"new!"})
    got = ok(write(d, ["a.csv"], staged=str(staged), if_exists="overwrite"))
    assert got["written"] == ["a.csv"] and (work / "a.csv").read_bytes() == b"new!"


def test_staged_is_needed_to_write(d, work):
    e = err(write(d, ["a.csv"]), "INVALID_PARAMS")
    assert "staged" in e.message and "dry_run" in e.hint
    # and is for modules: a person can't pass it (nor names, as the CLI never shows it)
    e = err(
        d.dispatch("storage.write_files", scope="work", names=["a"], staged="x"),
        "INVALID_PARAMS",
    )
    assert "internal" in e.message


def test_staged_must_be_a_folder_in_this_session_s_temp_scope(d, work, tmp_path):
    (tmp_path / "a.csv").write_bytes(b"aa")
    e = err(write(d, ["a.csv"], staged=str(tmp_path)), "NOT_STAGED")
    assert "temp scope" in e.hint
    staged = stage(d, {"a.csv": b"aa"})
    e = err(write(d, ["a.csv"], staged=str(staged / "a.csv")), "NOT_STAGED")
    assert "not a folder" in e.message
    assert tree(work) == {} and (tmp_path / "a.csv").exists()


def test_a_staged_name_must_stay_in_the_staged_folder(d, work):
    staged = stage(d, {"a.csv": b"aa", "sub/x.csv": b"x"})
    e = err(write(d, ["x.csv", "../a.csv"], dir="d/e", staged=str(staged / "sub")), "NOT_STAGED")
    assert "'../a.csv'" in e.message
    e = err(write(d, ["a.csv", "missing.csv"], staged=str(staged)), "FILE_NOT_FOUND")
    assert "'missing.csv'" in e.message
    assert tree(work) == {} and tree(staged) == {"a.csv": b"aa", "sub/x.csv": b"x"}


def test_two_names_for_one_file_are_refused(d, work):
    staged = stage(d, {"a.csv": b"aa", "x/a.csv": b"xa"})
    e = err(write(d, ["a.csv", "x/../a.csv"], staged=str(staged)), "INVALID_PARAMS")
    assert "'a.csv' and 'x/../a.csv' are one file" in e.message
    if case_insensitive(work):
        e = err(write(d, ["a.csv", "A.CSV"], staged=str(staged)), "INVALID_PARAMS")
        assert "are one file" in e.message and "case" in e.hint
    e = err(write(d, ["x", "x/a.csv"], staged=str(staged)), "INVALID_PARAMS")
    assert "'x' is a file and a folder" in e.message
    e = err(write(d, ["a.csv", ""], staged=str(staged)), "INVALID_PARAMS")
    assert tree(work) == {}


def test_a_failure_after_the_first_write_is_partial(d, work, monkeypatch):
    """A8: what was written stays, named in `written`, for the person to keep or trash."""
    staged = stage(d, {"a.csv": b"aa", "b.csv": b"bbb", "c.csv": b"c"})
    real = scopes.write_atomic
    calls = []

    def flaky(files_root, path, *args, **kw):
        calls.append(path.name)
        if path.name == "b.csv":
            raise OSError(28, "No space left on device")
        return real(files_root, path, *args, **kw)

    monkeypatch.setattr(scopes, "write_atomic", flaky)
    res = write(d, ["a.csv", "b.csv", "c.csv"], staged=str(staged))
    assert res.status is Status.PARTIAL and calls == ["a.csv", "b.csv"]
    assert res.report["written"] == ["a.csv"] and res.report["bytes"] == 2
    issue = res.errors[0]
    assert issue.code == "WRITE_FAILED" and issue.message.startswith("b.csv could not be")
    assert "1 file before it was written" in issue.message
    assert "debox storage trash work PATH" in issue.hint and "--if-exists skip" in issue.hint
    assert tree(work) == {"a.csv": b"aa"}


def test_a_failure_on_the_first_write_fails(d, work, monkeypatch):
    staged = stage(d, {"a.csv": b"aa", "b.csv": b"bbb"})

    def busy(*args, **kw):
        raise scopes._err(scopes.ErrorCategory.RESOURCE, "FILE_BUSY", "a.csv is open", "Close.")

    monkeypatch.setattr(scopes, "write_atomic", busy)
    err(write(d, ["a.csv", "b.csv"], staged=str(staged)), "FILE_BUSY")
    assert tree(work) == {}


def test_run_history_keeps_how_many_names_never_the_names():
    """The params row: `names` is `unrecorded` (stored as a count, as secrets are redacted)."""
    p = WriteFilesParams(scope="work", names=("a.csv", "d/b.csv"), dry_run=True)
    row = sanitize(p)
    assert row["names"] == "<2 not recorded>" and "a.csv" not in str(row)
    assert WriteFiles.hidden is True
    assert set(WriteFiles.history_keys) == {"written_count", "skipped_count", "bytes", "dry_run"}
    staged = dataclasses.fields(WriteFilesParams)
    assert {f.name for f in staged if f.metadata.get("internal")} == {"staged", "classification"}


def test_names_are_paths_under_dir(d, work):
    """`dir` is joined in front of each name; the reports name paths in the scope."""
    staged = stage(d, {"a.csv": b"aa"})
    got = ok(write(d, ["a.csv"], dir="2026/q3", staged=str(staged)))
    assert got["written"] == ["2026/q3/a.csv"] and (work / "2026" / "q3" / "a.csv").exists()
    assert os.listdir(staged) == []


LONG_NAME = "a_file_name_long_enough_to_pass_the_limit.csv"


@pytest.mark.parametrize("past", ["folder", "file"])
def test_a_path_past_the_limit_is_path_too_long(d, work, monkeypatch, past):
    """With Windows' long paths off (its default), a target past MAX_PATH can't be made:
    PATH_TOO_LONG with how to turn them on, from write_file and write_files alike, and no
    folder made for it stays. `folder`: a folder of the path is past it, so making it fails;
    `file`: the folder fits and the file does not, so writing or moving it in fails."""
    staged = stage(d, {LONG_NAME: b"aa"})
    dir_ = folder_of_length(work, 300 if past == "folder" else 240)
    long_paths_off(monkeypatch)
    for res in (
        d.dispatch("storage.write_file", b"x", scope="work", path=f"{dir_}/{LONG_NAME}"),
        write(d, [LONG_NAME], dir=dir_, staged=str(staged)),
    ):
        e = err(res, "PATH_TOO_LONG")
        assert e.category == "RESOURCE" and e.hint == LONG_PATHS_HINT
        assert e.message.endswith(
            f"{LONG_NAME} can't be written: its path is longer than the system allows"
        )
        assert list(work.rglob("*")) == []
    assert tree(staged) == {LONG_NAME: b"aa"}  # the staged file stays where it was
