"""Archives: `files.unpack` writes a zip's or tar's members into a scope, in main, through
storage; `files.pack` (below) makes a zip of a scope's files. Archives come from outside
debox, so every hostile case (a path out of its folder, a link, a bomb, a lying header, a
name Windows refuses, two names that differ only in case) is refused before anything is
written, the call's temp scope goes on every path, and no message shows a member's content.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from plugins.files.tests.files_helpers import (
    CLOSE_IT,
    READ_IT,
    cannot_open,
    error,
    folder,
    never_shown,
    ok,
    put,
)

import debox_files
from debox.contracts import Status
from debox.core.errors import ErrorCategory
from debox.testing import inline_session
from debox_files import archives
from debox_files.configs import FilesConfig

SECRET = b"id,name\n1,hunter2\n"  # a member's content: never in a message or run history
HIDDEN = "hunter2"


@pytest.fixture
def work(s):
    ok(s.dispatch("storage.create", scope="work"))
    return folder(s, "work")


def zipped(members: dict[str, bytes | str], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buffer.getvalue()


def tarred(members: dict[str, bytes | None], mode: str = "w:gz") -> bytes:
    """A tar of `members`; None makes a folder."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                t.addfile(info)
            else:
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def unpack(s, name: str, *, scope: str = "raw", **params):
    """files.unpack of `name` (DIR/NAME is split, as the CLI does) into `work`."""
    folder_, _, file = name.rpartition("/")
    params.setdefault("to_scope", "work")
    return s.dispatch("files.unpack", scope=scope, dir=folder_, name=file, **params)


def temp_scopes(s) -> list[str]:
    return [r["name"] for r in ok(s.dispatch("storage.list", kind="temp")).report["scopes"]]


def tree(path: Path) -> dict[str, bytes]:
    """Every file under `path`, by its path from there."""
    return {
        p.relative_to(path).as_posix(): p.read_bytes()
        for p in sorted(path.rglob("*"))
        if p.is_file()
    }


def refused(s, res, code: str, target: Path, before: dict[str, bytes] | None = None):
    """The call failed with `code`, wrote nothing into `target`, left no temp scope and
    showed no member's content; its error."""
    e = error(res)
    assert e.code == code, (e.code, e.message)
    assert tree(target) == (before or {})
    assert temp_scopes(s) == []
    never_shown(s, res, HIDDEN)
    return e


def home() -> Path:
    return Path(os.environ["DEBOX_HOME"])


@contextlib.contextmanager
def capped(**limits: int):
    """A session whose files module has these limits."""
    with inline_session(modules=(debox_files.MODULE,), files=FilesConfig(**limits)) as s:
        ok(s.dispatch("storage.create", scope="raw"))
        yield s


def test_one_ratio_rule_for_archives_and_workbooks():
    """A member over 1 MiB that unpacks to more than 100 times its packed size is a bomb,
    in an archive and in a workbook alike; a smaller one never is."""
    from debox_files.types.excel import package

    assert (archives.RATIO, archives.SMALL) == (100, 2**20)
    assert not archives.expands_too_much(archives.SMALL, 0)  # small: never a bomb
    assert archives.expands_too_much(archives.SMALL + 1, 0)
    assert not archives.expands_too_much(100 * 2**20, 2**20)  # exactly 100 times
    assert archives.expands_too_much(100 * 2**20 + 1, 2**20)
    assert package.expands_too_much is archives.expands_too_much


# -- unpack ---------------------------------------------------------------------------------


def test_unpack_writes_each_member_through_storage(s, work):
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "2026/b.csv": b"id\n2\n", "empty/": b""}))
    res = ok(unpack(s, "in/batch.zip", to_dir="drop"))
    assert tree(work) == {"drop/2026/b.csv": b"id\n2\n", "drop/a.csv": SECRET}
    report = res.report
    assert (report["scope"], report["path"], report["to_scope"]) == ("raw", "in/batch.zip", "work")
    assert report["written"] == ["drop/a.csv", "drop/2026/b.csv"] and report["skipped"] == []
    assert report["members"] == 2 and report["bytes"] == len(SECRET) + 5
    assert report["classification"] == "internal" == res.classification
    assert "classification_override" not in report and "dry_run" not in report
    # storage checked every member, then moved each into place: child runs of this one
    runs = ok(s.dispatch("runs.list", operation="storage.write_file", all=True)).report["runs"]
    assert len(runs) == 4 and {r["parent"] for r in runs} == {res.run_id}
    assert temp_scopes(s) == []
    never_shown(s, res, HIDDEN)


@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("../evil.csv", "leads out of its folder"),
        ("/abs.csv", "is an absolute path"),
        ("C:/x.csv", "names a drive"),
        ("a\\..\\b.csv", "holds a backslash"),
    ],
)
def test_unpack_zip_slip_refused(s, work, name, why):
    put(s, "in/slip.tar", tarred({"ok.csv": SECRET, name: SECRET}, "w"))
    e = refused(s, unpack(s, "in/slip.tar"), "ARCHIVE_UNSAFE_PATH", work)
    assert f"in/slip.tar: member {name!r} {why}" in e.message
    assert e.category == ErrorCategory.INVALID_INPUT and "relative" in e.hint
    # zipfile reads a backslash as / on Windows: there the path leads out of its folder
    put(s, "in/slip.zip", zipped({"ok.csv": SECRET, name: SECRET}))
    e = refused(s, unpack(s, "in/slip.zip"), "ARCHIVE_UNSAFE_PATH", work)
    assert "in/slip.zip: member" in e.message
    assert why in e.message or (sys.platform == "win32" and "out of its folder" in e.message)
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
    assert not list(home().rglob(leaf)) and not list(home().rglob("ok.csv"))


@pytest.mark.parametrize("name", ["a//b.csv", "", "d/./", "."])
def test_unpack_empty_segments_refused(s, work, name):
    """A member with an empty folder name, or none at all, names no file in a folder."""
    put(s, "in/odd.tar", tarred({"ok.csv": SECRET, name: SECRET}, "w"))
    refused(s, unpack(s, "in/odd.tar"), "ARCHIVE_UNSAFE_PATH", work)


def test_unpack_a_leading_dot_folder_is_the_archive_s_top(s, work):
    """`tar -czf x.tgz .` lists ./a.csv: the `.` folder is where the archive starts."""
    put(s, "in/dot.tgz", tarred({"./": None, "./a.csv": SECRET, "./d/./b.csv": b"b"}))
    assert ok(unpack(s, "in/dot.tgz")).report["written"] == ["a.csv", "d/b.csv"]
    assert tree(work) == {"a.csv": SECRET, "d/b.csv": b"b"}


def test_unpack_links_refused(s, work):
    for kind, mode in ((tarfile.SYMTYPE, "w"), (tarfile.LNKTYPE, "w:gz")):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode=mode) as t:
            t.addfile(tarfile.TarInfo("a.csv"), io.BytesIO(b""))
            link = tarfile.TarInfo("etc")
            link.type, link.linkname = kind, "/etc/passwd"
            t.addfile(link)
        put(s, "in/link.tgz", buffer.getvalue())
        e = refused(s, unpack(s, "in/link.tgz"), "ARCHIVE_UNSAFE_MEMBER", work)
        assert "'etc'" in e.message and "link" in e.message
    for kind in (tarfile.FIFOTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as t:
            special = tarfile.TarInfo("dev")
            special.type = kind
            t.addfile(special)
        put(s, "in/dev.tar", buffer.getvalue())
        e = refused(s, unpack(s, "in/dev.tar"), "ARCHIVE_UNSAFE_MEMBER", work)
        assert "'dev'" in e.message and "special file" in e.message
    info = zipfile.ZipInfo("ln")
    info.external_attr = 0o120777 << 16  # a symlink, as Unix zip stores one
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("a.csv", SECRET)
        z.writestr(info, "/etc/passwd")
    put(s, "in/link.zip", buffer.getvalue())
    e = refused(s, unpack(s, "in/link.zip"), "ARCHIVE_UNSAFE_MEMBER", work)
    assert "'ln'" in e.message and "copy the file" in e.hint.lower()


def test_unpack_bomb_and_size_limit():
    """A member that expands far more than data does is a bomb, also under a limit it
    passes too (raising the limit would not help); members past the limit are too large."""
    with capped(max_unpack_bytes=10) as small:
        ok(small.dispatch("storage.create", scope="work"))
        work = folder(small, "work")
        put(small, "in/bomb.zip", zipped({"zeros.bin": b"\0" * (5 * 2**20), "a.csv": SECRET}))
        e = refused(small, unpack(small, "in/bomb.zip"), "ARCHIVE_BOMB", work)
        assert "'zeros.bin'" in e.message and "5.0 MiB" in e.message
        assert "100 times" in e.message and "max_unpack_bytes" not in e.hint
        put(small, "in/big.zip", zipped({"a.txt": "more than ten bytes " + HIDDEN}))
        e = refused(small, unpack(small, "in/big.zip"), "ARCHIVE_TOO_LARGE", work)
        assert "10 B" in e.message and "FilesConfig(max_unpack_bytes=" in e.hint


def test_unpack_size_limit(monkeypatch):
    """The members' declared sizes count together, and a tar's listing stops as soon as
    they pass the limit: nothing past it is read. Exactly the limit unpacks."""
    with capped(max_unpack_bytes=12) as small:
        ok(small.dispatch("storage.create", scope="work"))
        work = folder(small, "work")
        put(small, "in/two.zip", zipped({"a.txt": b"123456", "b.txt": b"1234567"}))
        refused(small, unpack(small, "in/two.zip"), "ARCHIVE_TOO_LARGE", work)
        members = {f"{n}.txt": b"123456" for n in "abcde"}
        put(small, "in/many.tar", tarred(members, "w"))
        listed: list[str] = []
        real = tarfile.TarFile.next

        def next_(self):
            info = real(self)
            if info is not None:
                listed.append(info.name)
            return info

        monkeypatch.setattr(tarfile.TarFile, "next", next_)
        refused(small, unpack(small, "in/many.tar"), "ARCHIVE_TOO_LARGE", work)
        assert set(listed) == {"a.txt", "b.txt", "c.txt"}  # 18 bytes past 12: no further
        put(small, "in/fits.tar", tarred({"a.txt": b"123456", "b.txt": b"123456"}, "w"))
        assert ok(unpack(small, "in/fits.tar")).report["bytes"] == 12


def test_unpack_a_compressed_tar_bomb(s, work):
    """A tar's members have no packed size of their own: the declared total is held to the
    rule against the archive's own size."""
    put(s, "in/bomb.tar.gz", tarred({"a.csv": SECRET, "zeros.bin": b"\0" * (5 * 2**20)}))
    e = refused(s, unpack(s, "in/bomb.tar.gz"), "ARCHIVE_BOMB", work)
    assert "in/bomb.tar.gz unpacks to" in e.message and "100 times" in e.message
    put(s, "in/fine.tar.gz", tarred({"a.csv": SECRET, "b.bin": os.urandom(3 * 2**20)}))
    assert ok(unpack(s, "in/fine.tar.gz")).report["members"] == 2


def test_unpack_lying_header_stops(s, work, monkeypatch):
    """A member that holds more than its header declares stops at the declared size: the
    bytes are counted as they are copied, whatever the library returns."""
    put(s, "in/liar.zip", zipped({"a.csv": SECRET, "b.txt": b"x" * 1000}))
    real = zipfile.ZipFile.open

    def open_(self, name, mode="r", *args, **kwargs):
        got = real(self, name, mode, *args, **kwargs)
        if mode == "r" and getattr(name, "filename", name) == "b.txt":
            got.close()
            return io.BytesIO(b"x" * 1000 + HIDDEN.encode() * 1000)  # more than declared
        return got

    monkeypatch.setattr(zipfile.ZipFile, "open", open_)
    e = refused(s, unpack(s, "in/liar.zip"), "ARCHIVE_SIZE_MISMATCH", work)
    assert "'b.txt' holds more than the 1000 B its header declares" in e.message


def test_a_member_shorter_than_its_header_is_refused(s, work, monkeypatch):
    put(s, "in/short.zip", zipped({"a.csv": SECRET, "b.txt": b"x" * 1000}))
    real = zipfile.ZipFile.open

    def open_(self, name, mode="r", *args, **kwargs):
        got = real(self, name, mode, *args, **kwargs)
        if mode == "r" and getattr(name, "filename", name) == "b.txt":
            got.close()
            return io.BytesIO(b"x" * 10)
        return got

    monkeypatch.setattr(zipfile.ZipFile, "open", open_)
    e = refused(s, unpack(s, "in/short.zip"), "ARCHIVE_SIZE_MISMATCH", work)
    assert "'b.txt' holds less than the 1000 B" in e.message


def test_unpack_encrypted_unsupported(s, work):
    data = bytearray(zipped({"a.csv": SECRET}))
    for sig, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):  # the flag in both headers
        data[data.find(sig) + at] |= 1
    put(s, "in/enc.zip", bytes(data))
    e = refused(s, unpack(s, "in/enc.zip"), "ARCHIVE_ENCRYPTED", work)
    assert e.category == ErrorCategory.UNSUPPORTED and "'a.csv'" in e.message
    assert "password" in e.hint


def test_unpack_a_compression_zipfile_does_not_read_is_unsupported(s, work):
    data = bytearray(zipped({"a.csv": SECRET}, zipfile.ZIP_STORED))
    for sig, at in ((b"PK\x03\x04", 8), (b"PK\x01\x02", 10)):  # the method: 9 is deflate64
        data[data.find(sig) + at] = 9
    put(s, "in/d64.zip", bytes(data))
    e = refused(s, unpack(s, "in/d64.zip"), "ARCHIVE_FORMAT_UNSUPPORTED", work)
    assert e.category == ErrorCategory.UNSUPPORTED and "'a.csv'" in e.message


@pytest.mark.parametrize("name", ["con.csv", "aux/a.csv", "a?.csv", "b.csv.", "x/lpt1"])
def test_unpack_windows_reserved_name_refused(s, work, name):
    """Names are refused, never rewritten: a reserved name, a character or an ending
    Windows does not allow, in the file's name or a folder's."""
    put(s, "in/names.zip", zipped({"ok.csv": SECRET, name: SECRET}))
    e = refused(s, unpack(s, "in/names.zip"), "ARCHIVE_UNSAFE_NAME", work)
    assert repr(name) in e.message and "Rename" in e.hint


def test_unpack_case_duplicates_refused(s, work):
    """Two members that are one file where case does not matter (Windows, macOS) are
    refused on every system, as are a name twice and a name that is a file and a folder."""
    cases = (
        {"A.csv": SECRET, "a.csv": SECRET},
        {"Dir/a.csv": SECRET, "dir/A.csv": SECRET},
        {"x": SECRET, "x/y.csv": SECRET},
        {"x/y.csv": SECRET, "X": SECRET},
    )
    for members in cases:
        put(s, "in/dup.zip", zipped(members))
        e = refused(s, unpack(s, "in/dup.zip"), "ARCHIVE_UNSAFE_MEMBER", work)
        assert all(repr(n) in e.message for n in members), (members, e.message)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z, pytest.warns(UserWarning, match="Duplicate name"):
        z.writestr("a.csv", SECRET)
        z.writestr("a.csv", SECRET)
    put(s, "in/twice.zip", buffer.getvalue())
    e = refused(s, unpack(s, "in/twice.zip"), "ARCHIVE_UNSAFE_MEMBER", work)
    assert "'a.csv' twice" in e.message


@pytest.mark.parametrize(
    ("name", "mode"),
    [
        ("b.tar", "w"),
        ("b.tgz", "w:gz"),
        ("b.tar.gz", "w:gz"),
        ("b.tar.bz2", "w:bz2"),
        ("b.TAR.XZ", "w:xz"),
    ],
)
def test_unpack_tar_round_trip(s, work, name, mode):
    """Every tar the formats name; empty folders are skipped and a nested archive is written
    as the file it is, never unpacked."""
    inner = zipped({"deep.csv": b"x\n1\n"})
    members = {"data": None, "data/a.csv": SECRET, "data/sub/b.csv": b"b", "empty": None}
    put(s, f"in/{name}", tarred({**members, "inner.zip": inner}, mode))
    res = ok(unpack(s, f"in/{name}"))
    assert tree(work) == {"data/a.csv": SECRET, "data/sub/b.csv": b"b", "inner.zip": inner}
    assert res.report["members"] == 3 and not (work / "empty").exists()


def test_unpack_dry_run_writes_nothing(s, work):
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "d/b.csv": b"b", "c.csv": b"c"}))
    (work / "c.csv").write_bytes(b"old")
    res = ok(unpack(s, "in/batch.zip", if_exists="skip", dry_run=True))
    report = res.report
    assert report["written"] == ["a.csv", "d/b.csv"] and report["skipped"] == ["c.csv"]
    assert report["members"] == 3 and report["bytes"] == len(SECRET) + 1
    assert report["dry_run"] is True
    assert tree(work) == {"c.csv": b"old"} and temp_scopes(s) == []
    e = refused(s, unpack(s, "in/batch.zip", dry_run=True), "FILE_EXISTS", work, tree(work))
    assert "c.csv" in e.message and "--if-exists" in e.hint
    dry = s.dispatch("runs.list", operation="files.unpack", all=True, where="dry_run=true")
    assert [r["run_id"] for r in ok(dry).report["runs"]] == [res.run_id]


def test_an_existing_target_fails_before_any_member_is_written(s, work):
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "b.csv": SECRET, "c.csv": SECRET}))
    (work / "b.csv").write_bytes(b"mine")
    e = refused(s, unpack(s, "in/batch.zip"), "FILE_EXISTS", work, {"b.csv": b"mine"})
    assert "b.csv already exists" in e.message
    res = ok(unpack(s, "in/batch.zip", if_exists="skip"))
    assert res.report["written"] == ["a.csv", "c.csv"] and res.report["skipped"] == ["b.csv"]
    assert tree(work) == {"a.csv": SECRET, "b.csv": b"mine", "c.csv": SECRET}
    res = ok(unpack(s, "in/batch.zip", if_exists="overwrite"))
    assert res.report["written"] == ["a.csv", "b.csv", "c.csv"]
    assert (work / "b.csv").read_bytes() == SECRET


def test_a_member_through_a_file_fails_before_any_member_is_written(s, work):
    (work / "d").write_bytes(b"a file")
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "d/b.csv": SECRET}))
    refused(s, unpack(s, "in/batch.zip"), "NOT_A_FOLDER", work, {"d": b"a file"})


def test_a_write_failure_mid_way_is_partial(s, work, monkeypatch):
    """Storage cannot move the second member into place (Windows refuses a file another
    program holds open): the first stays written, listed, and the hint says how to trash
    it; nothing is deleted on its own."""
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "b.csv": SECRET, "c.csv": SECRET}))
    real = os.replace

    def replace(a, b, *args, **kw):
        if Path(b) == work / "d" / "b.csv":
            exc = PermissionError(13, "The process cannot access the file")
            exc.winerror = 32
            raise exc
        return real(a, b, *args, **kw)

    monkeypatch.setattr(os, "replace", replace)
    res = unpack(s, "in/batch.zip", to_dir="d")
    assert res.status is Status.PARTIAL
    assert res.report["written"] == ["d/a.csv"] and res.report["bytes"] == len(SECRET)
    (e,) = res.errors
    assert (e.code, e.category) == ("RESOURCE_BUSY", ErrorCategory.RESOURCE)
    assert "b.csv" in e.message and "Trash them with debox storage trash work PATH" in e.hint
    assert tree(work) == {"d/a.csv": SECRET} and temp_scopes(s) == []
    never_shown(s, res, HIDDEN)
    # the first member's write fails: nothing was written, so the call failed
    put(s, "in/b.zip", zipped({"b.csv": SECRET, "c.csv": SECRET}))
    e = refused(s, unpack(s, "in/b.zip", to_dir="d"), "RESOURCE_BUSY", work, tree(work))
    assert "Trash them" not in e.hint


def test_a_full_disk_while_copying_out_is_disk_full(s, work, monkeypatch):
    """The temp scope's disk fills up while a member is copied out: DISK_FULL naming the
    member, nothing written, and the temp scope goes."""
    put(s, "in/a.zip", zipped({"a.csv": SECRET}))
    real = Path.open

    def open_(self, mode="r", *args, **kwargs):
        if mode == "wb" and self.name.isdigit():  # a member's copy in the temp scope
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_)
    e = refused(s, unpack(s, "in/a.zip"), "DISK_FULL", work)
    assert e.category == ErrorCategory.RESOURCE and "a.csv" in e.message


def test_too_many_members(s, work, monkeypatch):
    """At most MAX_MEMBERS (10,000) members, folders counted: listing stops past it (the
    cap patched: a real one needs 10,001 members)."""
    assert archives.MAX_MEMBERS == 10_000
    monkeypatch.setattr(archives, "MAX_MEMBERS", 2)
    put(s, "in/two.zip", zipped({"d/": b"", "a.csv": SECRET}))
    assert ok(unpack(s, "in/two.zip", dry_run=True)).report["members"] == 1
    put(s, "in/three.zip", zipped({"a.csv": SECRET, "b.csv": SECRET, "c.csv": SECRET}))
    e = refused(s, unpack(s, "in/three.zip"), "ARCHIVE_TOO_MANY_MEMBERS", work)
    assert "more than 2 members" in e.message
    put(s, "in/three.tar", tarred({"a.csv": SECRET, "b.csv": SECRET, "c.csv": SECRET}, "w"))
    refused(s, unpack(s, "in/three.tar"), "ARCHIVE_TOO_MANY_MEMBERS", work)


def test_unpack_into_lake_refused(s, work, monkeypatch):
    """A lake is refused as the target and as the source, before the archive is read."""
    ok(s.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    ok(s.dispatch("storage.create", scope="work/lake", kind="lake"))
    put(s, "in/batch.zip", zipped({"a.csv": SECRET}))
    put(s, "orders/batch.zip", zipped({"a.csv": SECRET}), scope="lakes/sales")
    lake = folder(s, "lakes/sales")
    before, in_lake = tree(work), sorted(lake.rglob("*"))
    cannot_open(monkeypatch, "batch.zip", None)  # a read would fail with another code
    res = unpack(s, "in/batch.zip", to_scope="lakes/sales")
    e = refused(s, res, "LAKE_FILES_REFUSED", work, before)
    assert "lakes/sales is a lake" in e.message and "debox files fetch-all" in e.hint
    assert sorted(lake.rglob("*")) == in_lake
    res = unpack(s, "in/batch.zip", to_dir="lake/x")
    e = refused(s, res, "LAKE_FILES_REFUSED", work, before)
    assert "work/lake is a lake" in e.message
    res = unpack(s, "orders/batch.zip", scope="lakes/sales")
    e = refused(s, res, "LAKE_FILES_REFUSED", work, before)
    assert "dataset fetch-all" in e.hint


def test_a_member_into_a_lake_inside_the_target_is_refused_before_any_write(s, work):
    """The target folder is no lake, but a member's path leads into one: storage's check
    of every target refuses it before the first member is written."""
    ok(s.dispatch("storage.create", scope="work/lake", kind="lake"))
    before = tree(work)
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "lake/b.csv": SECRET}))
    refused(s, unpack(s, "in/batch.zip"), "LAKE_READ_ONLY", work, before)


def test_unpack_takes_the_archive_s_level(s, work):
    """Each member is written at the archive's level: a laxer scope takes it only with
    allow_classification, recorded as the override."""
    ok(s.dispatch("storage.create", scope="raw/hr", classification="restricted"))
    ok(s.dispatch("storage.mark", scope="work", classification="public"))
    put(s, "hr/pay.zip", zipped({"a.csv": SECRET, "b.csv": SECRET}))
    e = refused(s, unpack(s, "hr/pay.zip"), "CLASSIFICATION_BLOCKED", work)
    assert "restricted" in e.message and "allow_classification" in e.hint
    res = ok(unpack(s, "hr/pay.zip", allow_classification="restricted"))
    assert res.report["classification"] == "restricted" == res.classification
    assert res.report["classification_override"] == {
        "value": "restricted",
        "scope": "public",
        "allowed": "restricted",
    }
    assert tree(work) == {"a.csv": SECRET, "b.csv": SECRET}


def test_unpack_refuses_what_is_not_an_archive(s, work):
    put(s, "in/a.csv", SECRET)
    e = refused(s, unpack(s, "in/a.csv"), "NOT_AN_ARCHIVE", work)
    assert ".tar.bz2" in e.hint and ".zip" in e.hint
    for name in ("in/broken.zip", "in/broken.tar.gz"):
        put(s, name, b"PK\x03\x04 " + HIDDEN.encode())
        e = refused(s, unpack(s, name), "ARCHIVE_CORRUPT", work)
        assert e.message.startswith(f"{name} could not be read (")
    put(s, "in/cut.tgz", tarred({"a.csv": SECRET * 1000})[:-200])
    refused(s, unpack(s, "in/cut.tgz"), "ARCHIVE_CORRUPT", work)
    put(s, "in/batch.zip", zipped({"a.csv": SECRET}))
    e = refused(s, unpack(s, "in/batchh.zip"), "FILE_NOT_FOUND", work)
    assert "`batch.zip`" in e.hint
    refused(s, unpack(s, "in/*.zip"), "INVALID_PARAMS", work)
    put(s, "in/d.zip/x.csv", SECRET)
    refused(s, unpack(s, "in/d.zip"), "NOT_A_FILE", work)
    e = refused(s, unpack(s, "in/batch.zip", to_dir="../up"), "INVALID_PARAMS", work)
    assert "to_dir" in e.message
    refused(s, unpack(s, "in/batch.zip", to_scope="nowhere"), "SCOPE_NOT_FOUND", work)


@pytest.mark.parametrize(
    ("winerror", "hint", "category"),
    [(32, CLOSE_IT, ErrorCategory.RESOURCE), (None, READ_IT, ErrorCategory.PERMISSION)],
    ids=["held-open", "not-readable"],
)
def test_an_archive_that_cannot_be_opened_says_why(s, work, monkeypatch, winerror, hint, category):
    put(s, "in/a.zip", zipped({"a.csv": SECRET}))
    cannot_open(monkeypatch, "a.zip", winerror)
    e = refused(s, unpack(s, "in/a.zip"), "ARCHIVE_UNREADABLE", work)
    assert (e.category, e.hint) == (category, hint)
    assert e.message == "in/a.zip could not be read (PermissionError)"


def test_unpack_from_the_cli(s, work, cli, capsys):
    put(s, "in/batch.zip", zipped({"a.csv": SECRET}))
    code, out, err = cli("files", "unpack", "raw", "in/batch.zip", "--to-scope", "work")
    assert code == 0, err
    assert "a.csv" in out and HIDDEN not in out
    argv = ("files", "unpack", "raw", "in/batch.zip", "--to-scope", "work", "--to-dir", "d")
    code, out, err = cli(*argv, "--dry-run")
    assert code == 0, err
    assert "d/a.csv" in out and tree(work) == {"a.csv": SECRET}
    with pytest.raises(SystemExit):
        cli("files", "unpack", "--help")
    words = " ".join(capsys.readouterr().out.split())  # argparse wraps the help
    assert "refuses links, unsafe paths, bombs and lakes" in words


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' file names")
def test_unpack_a_name_windows_ignores_the_case_of(s, work):
    """On Windows the target scope already holding A.csv is a.csv's file too."""
    (work / "A.csv").write_bytes(b"mine")
    put(s, "in/a.zip", zipped({"a.csv": SECRET}))
    refused(s, unpack(s, "in/a.zip"), "FILE_EXISTS", work, {"A.csv": b"mine"})
