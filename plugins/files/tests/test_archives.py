"""Archives: `files.unpack` writes a zip's or tar's members into a scope, in main, through
storage; `files.pack` (below) makes a zip of a scope's files. Archives come from outside
debox, so every hostile case (a path out of its folder, a link, a bomb, a lying header, a
name Windows refuses, two names that differ only in case) is refused before anything is
written, the call's temp scope goes on every path, and no message shows a member's content.
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import hashlib
import inspect
import io
import os
import stat
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from plugins.files.tests.files_helpers import (
    BROKEN_TARS,
    CLOSE_IT,
    READ_IT,
    cannot_open,
    error,
    folder,
    never_shown,
    ok,
    put,
    three_tar,
)
from tests.unit.storage.storage_helpers import folder_of_length, long_paths_off

import debox_files
from debox.contracts import Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.names import RESERVED_TEXT
from debox.core.paths import LONG_PATHS_HINT
from debox.testing import inline_session
from debox_files import archives, packing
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


def test_show_and_unpack_know_one_list_of_archives():
    """One TARS, one BROKEN: show looks inside every archive unpack unpacks."""
    from debox_files import showing

    assert not hasattr(showing, "TARS") and not hasattr(showing, "ARCHIVE_ERRORS")
    for ext in archives.TARS:
        assert showing.kind_by_name(f"a{ext}") == "tar" == archives.kind_of(f"a{ext.upper()}")
    assert {".tbz2", ".txz"} <= set(archives.TARS)


def test_the_tar_filter_s_folder_is_found_when_needed(tmp_path, monkeypatch):
    """Not at import: importing the plugin asks the system for nothing."""
    import tempfile

    assert not hasattr(archives, "FILTER_ROOT")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    assert archives.filter_root() == str(tmp_path / "debox-unpack")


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
    assert report["member_count"] == 2 and report["bytes"] == len(SECRET) + 5
    assert "members" not in report  # pack's `members` is a list; a count is `member_count`
    assert report["classification"] == "internal" == res.classification
    assert "classification_override" not in report and "dry_run" not in report
    # storage checked every target, then moved the members into place: two child runs
    runs = ok(s.dispatch("runs.list", operation="storage.write_file", all=True)).report["runs"]
    assert [r["operation"] for r in runs] == ["storage.write_files"] * 2  # a name prefix
    assert {r["parent"] for r in runs} == {res.run_id}
    # their params keep how many names, never the names (`unrecorded`, as secrets are kept out)
    shown = [ok(s.dispatch("runs.show", run_id=r["run_id"])).report for r in runs]
    assert [r["params"]["names"] for r in shown] == ["<2 not recorded>"] * 2
    assert "a.csv" not in str(shown)
    assert temp_scopes(s) == []
    never_shown(s, res, HIDDEN)


def children(s, run_id: str) -> list[str]:
    """The operations of a run's child runs, by name."""
    runs = ok(s.dispatch("runs.list", all=True, limit=1000)).report["runs"]
    return sorted(r["operation"] for r in runs if r["parent"] == run_id)


def test_a_big_unpack_makes_as_many_child_runs_as_a_small_one(s, work):
    """Storage checks and writes every member in two calls, so a 10,000-member archive
    makes as many child runs as a 2-member one (300 here)."""
    put(s, "in/two.zip", zipped({"a.csv": SECRET, "d/b.csv": b"b"}))
    put(s, "in/many.zip", zipped({f"d{i % 7}/m{i}.csv": b"x" for i in range(300)}))
    small, big = ok(unpack(s, "in/two.zip")), ok(unpack(s, "in/many.zip"))
    assert big.report["member_count"] == 300 and len(tree(work)) == 302
    assert children(s, big.run_id) == children(s, small.run_id)
    assert children(s, big.run_id).count("storage.write_files") == 2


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
    assert ok(unpack(s, "in/fine.tar.gz")).report["member_count"] == 2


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


def no_lzma(monkeypatch) -> None:
    """A Python built without lzma (its `_lzma` module): importing it fails."""
    monkeypatch.setitem(sys.modules, "lzma", None)
    monkeypatch.setitem(sys.modules, "_lzma", None)


def test_the_plugin_loads_without_lzma(monkeypatch):
    """lzma is imported only where an xz archive is opened: each module on the archives'
    path loads on a Python without it (as its own copy, the real one left alone)."""
    import importlib.util

    no_lzma(monkeypatch)
    with pytest.raises(ImportError):
        import lzma  # noqa: F401 - the seam works
    folder_ = Path(debox_files.__file__).parent
    for name in ("archives", "showing", "packing", "handlers"):
        spec = importlib.util.spec_from_file_location(f"nolzma_{name}", folder_ / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)  # dataclasses look it up
        spec.loader.exec_module(module)  # raises if the module imports lzma


@pytest.mark.parametrize("name", ["in/a.tar.xz", "in/a.txz", "in/a.tar"])  # xz inside .tar too
def test_an_xz_tar_without_lzma_is_unsupported(s, work, monkeypatch, name):
    """Without lzma an xz tar can't be read: ARCHIVE_FORMAT_UNSUPPORTED, saying why and
    what to do, from unpack and show alike; nothing is written."""
    put(s, name, tarred({"a.csv": SECRET}, "w:xz"))
    put(s, "in/b.tgz", tarred({"b.csv": SECRET}))
    no_lzma(monkeypatch)
    for res in (
        unpack(s, name),
        unpack(s, name, dry_run=True),
        s.dispatch("files.show", scope="raw", dir="in", name=name.rpartition("/")[2]),
    ):
        e = refused(s, res, "ARCHIVE_FORMAT_UNSUPPORTED", work)
        assert e.category == ErrorCategory.UNSUPPORTED
        assert e.message == f"{name} is compressed with xz, and this Python was built without lzma"
        assert "with lzma" in e.hint and "7-Zip" in e.hint
    assert ok(unpack(s, "in/b.tgz")).report["written"] == ["b.csv"]  # gzip needs no lzma


def test_a_zip_member_compressed_with_lzma_without_lzma_is_unsupported(s, work, monkeypatch):
    put(s, "in/x.zip", zipped({"a.csv": SECRET}, zipfile.ZIP_LZMA))
    no_lzma(monkeypatch)
    e = refused(s, unpack(s, "in/x.zip"), "ARCHIVE_FORMAT_UNSUPPORTED", work)
    assert e.category == ErrorCategory.UNSUPPORTED and "'a.csv'" in e.message
    assert "(method 14)" in e.message


@pytest.mark.parametrize(
    "name",
    ["con.csv", "aux/a.csv", "a?.csv", "b.csv.", "x/lpt1"]
    + ["com0.csv", "LPT0/a.csv", "com¹.csv", "lpt³", "CONIN$", "d/conout$.csv", "clock$.txt"],
)
def test_unpack_windows_reserved_name_refused(s, work, name):
    """Names are refused, never rewritten: a reserved name, a character or an ending
    Windows does not allow, in the file's name or a folder's."""
    put(s, "in/names.zip", zipped({"ok.csv": SECRET, name: SECRET}))
    e = refused(s, unpack(s, "in/names.zip"), "ARCHIVE_UNSAFE_NAME", work)
    assert repr(name) in e.message and "Rename" in e.hint


def test_one_wording_of_the_windows_name_rule(s, work):
    """Storage's write, a folder param (`check_folder`), a file's `to_name` and an archive's
    member say Windows' name rule in one wording, the shared `WINDOWS_NAME_RULE`."""
    from debox.dispatch.files import MAX_NAME, WINDOWS_NAME_RULE

    assert (
        'no \\ < > : " | ? * or control characters, no dot or space at the end, none of '
        f"{RESERVED_TEXT} (in any case, with any extension), and at most {MAX_NAME} bytes"
    ) == WINDOWS_NAME_RULE
    put(s, "in/a.zip", zipped({"a?.csv": SECRET}))
    put(s, "in/b.csv", SECRET)
    said = {
        "storage": s.dispatch("storage.write_file", b"x", scope="work", path="a?.csv"),
        "folder": unpack(s, "in/a.zip", to_dir="out/a?"),
        "to_name": pack(s, "in", "b.csv", to_name="b?.zip"),
        "member": unpack(s, "in/a.zip"),
    }
    for where, res in said.items():
        e = refused(s, res, "INVALID_NAME" if where != "member" else "ARCHIVE_UNSAFE_NAME", work)
        assert WINDOWS_NAME_RULE in e.hint, (where, e.hint)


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
    "members",
    [
        ["café.csv", "café.csv"],  # é as one character (NFC) and as e and a mark (NFD)
        ["CAFÉ.csv", "café.csv"],  # and in another case
        ["résumé/a.csv", "x.csv", "résumé/a.csv"],  # in a folder's name
    ],
    ids=["nfc-nfd", "nfc-nfd-case", "folder"],
)
def test_unpack_names_alike_in_another_normal_form_are_refused(s, work, members):
    """macOS (APFS) holds `é` written as one character and as `e` and a combining mark as
    one name: two members that differ only so are one file there, and refused on every
    system, as names that differ only in case are."""
    put(s, "in/nf.zip", zipped(dict.fromkeys(members, SECRET)))
    for res in (unpack(s, "in/nf.zip"), unpack(s, "in/nf.zip", dry_run=True)):
        e = refused(s, res, "ARCHIVE_UNSAFE_MEMBER", work)
        assert e.message == (
            f"in/nf.zip has {members[0]!r} and {members[-1]!r}, one file where an accent "
            "written two ways is one name (macOS)"
        )


@pytest.mark.parametrize(
    ("name", "mode"),
    [
        ("b.tar", "w"),
        ("b.tgz", "w:gz"),
        ("b.tar.gz", "w:gz"),
        ("b.tar.bz2", "w:bz2"),
        ("b.tbz2", "w:bz2"),
        ("b.tbz", "w:bz2"),
        ("b.TAR.XZ", "w:xz"),
        ("b.txz", "w:xz"),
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
    assert res.report["member_count"] == 3 and not (work / "empty").exists()


def test_a_zip_s_total_is_held_to_the_ratio(s, work):
    """Members of exactly 1 MiB of zeros each pass the per-member rule (a member over 1 MiB
    is judged), but together they unpack to far more than 100 times the zip: a bomb."""
    ones = {f"z{i}.bin": b"\0" * archives.SMALL for i in range(3)}
    put(s, "in/many.zip", zipped(ones))
    e = refused(s, unpack(s, "in/many.zip"), "ARCHIVE_BOMB", work)
    assert e.message.startswith("in/many.zip unpacks to 2.0 MiB from ")  # stops at the 2nd
    assert "more than 100 times" in e.message


@pytest.mark.parametrize("gz", [False, True], ids=["tar", "tar.gz"])
@pytest.mark.parametrize("shape", BROKEN_TARS)
def test_a_tar_that_does_not_end_as_a_tar_is_corrupt(s, work, shape, gz):
    """tarfile stops without a word at a header it can't read: whatever follows the last
    member must be the end's zero blocks (one is enough), or the tar is broken and nothing
    is written."""
    data = shape(three_tar(SECRET))
    name = "in/bad.tar.gz" if gz else "in/bad.tar"
    put(s, name, gzip.compress(data) if gz else data)
    e = refused(s, unpack(s, name), "ARCHIVE_CORRUPT", work)
    assert e.message.startswith(f"{name} could not be read") and "part way" in e.hint


@pytest.mark.parametrize(
    ("suffix", "mode"), [(".tar", "w"), (".tgz", "w:gz"), (".tbz2", "w:bz2"), (".txz", "w:xz")]
)
@pytest.mark.parametrize("size", ["-100000000", "-1", "-512"])
def test_a_negative_tar_size_is_corrupt(s, work, size, suffix, mode):
    """A pax header that says a member's size is negative is ARCHIVE_CORRUPT, to unpack and
    to show, whatever tarfile does with it: Python 3.12.10 follows it back (re-listing a
    member, or reading the next one from the wrong place), later ones list nothing."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode, format=tarfile.PAX_FORMAT) as t:
        neg = tarfile.TarInfo("neg.csv")
        neg.pax_headers = {"size": size}
        t.addfile(neg, io.BytesIO(b""))
        big = tarfile.TarInfo("big.csv")
        big.size = len(SECRET)
        t.addfile(big, io.BytesIO(SECRET))
    put(s, f"in/neg{suffix}", buffer.getvalue())
    refused(s, unpack(s, f"in/neg{suffix}"), "ARCHIVE_CORRUPT", work)
    shown_ = ok(s.dispatch("files.show", scope="raw", dir="in", name=f"neg{suffix}"))
    assert [w.code for w in shown_.warnings] == ["ARCHIVE_CORRUPT"]
    assert "members_total" not in shown_.report


def test_one_zero_block_ends_a_tar(s, work):
    """GNU tar accepts a tar that ends in a single zero block, and so does unpack."""
    put(s, "in/short-end.tar", three_tar(SECRET)[:3072] + b"\0" * 512)
    res = ok(unpack(s, "in/short-end.tar"))
    assert res.report["written"] == ["a.csv", "b.csv", "c.csv"]


def never_extracted(monkeypatch) -> None:
    """Fail the test if a member is copied out of the archive."""

    def extract(*args, **kwargs):
        raise AssertionError("a member was extracted")

    monkeypatch.setattr(archives.Archive, "extract", extract)


def test_unpack_dry_run_writes_nothing(s, work, monkeypatch):
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "d/b.csv": b"b", "c.csv": b"c"}))
    (work / "c.csv").write_bytes(b"old")
    never_extracted(monkeypatch)
    res = ok(unpack(s, "in/batch.zip", if_exists="skip", dry_run=True))
    report = res.report
    assert report["written"] == ["a.csv", "d/b.csv"] and report["skipped"] == ["c.csv"]
    assert report["member_count"] == 3 and report["bytes"] == len(SECRET) + 1
    assert report["dry_run"] is True
    assert tree(work) == {"c.csv": b"old"} and temp_scopes(s) == []
    e = refused(s, unpack(s, "in/batch.zip", dry_run=True), "FILE_EXISTS", work, tree(work))
    assert "c.csv" in e.message and "--if-exists" in e.hint
    dry = s.dispatch("runs.list", operation="files.unpack", all=True, where="dry_run=true")
    assert [r["run_id"] for r in ok(dry).report["runs"]] == [res.run_id]


def test_an_existing_target_fails_before_any_member_is_written(s, work, monkeypatch):
    """One target of many exists: storage's check of every target refuses it before a
    member is extracted, let alone written."""
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "b.csv": SECRET, "c.csv": SECRET}))
    (work / "b.csv").write_bytes(b"mine")
    with monkeypatch.context() as m:
        never_extracted(m)
        e = refused(s, unpack(s, "in/batch.zip"), "FILE_EXISTS", work, {"b.csv": b"mine"})
    assert "b.csv already exists" in e.message
    res = ok(unpack(s, "in/batch.zip", if_exists="skip"))
    assert res.report["written"] == ["a.csv", "c.csv"] and res.report["skipped"] == ["b.csv"]
    assert tree(work) == {"a.csv": SECRET, "b.csv": b"mine", "c.csv": SECRET}
    res = ok(unpack(s, "in/batch.zip", if_exists="overwrite"))
    assert res.report["written"] == ["a.csv", "b.csv", "c.csv"]
    assert (work / "b.csv").read_bytes() == SECRET


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry"])
def test_an_existing_target_says_how_to_unpack_anyway(s, work, dry_run):
    """A member keeps its path, so it can't take a free name: FILE_EXISTS says
    `--if-exists` or an empty folder, in unpack's own words. A folder in a member's place
    takes no `--if-exists`: move it, or unpack elsewhere."""
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "b.csv": SECRET}))
    (work / "b.csv").write_bytes(b"mine")
    e = refused(s, unpack(s, "in/batch.zip", dry_run=dry_run), "FILE_EXISTS", work, tree(work))
    assert e.message == "b.csv already exists"
    assert e.hint.startswith(
        "Pass --if-exists overwrite or skip, or unpack into an empty folder with --to-dir. "
        "(child run "
    )
    assert "free name" not in e.hint
    (work / "b.csv").unlink()
    (work / "b.csv").mkdir()
    for if_exists in ("fail", "overwrite", "skip"):
        res = unpack(s, "in/batch.zip", dry_run=dry_run, if_exists=if_exists)
        e = refused(s, res, "FILE_EXISTS", work, tree(work))
        assert e.message == "b.csv already exists as a folder"
        assert e.hint.startswith(
            "A member can't replace a folder: move the folder out of the way, or unpack into "
            "an empty folder with --to-dir. (child run "
        )


@pytest.mark.parametrize("to_dir", ["out/", "out//"])
def test_a_to_dir_ending_in_a_slash_is_the_same_folder(s, work, monkeypatch, to_dir):
    """`out/` and `out//` are `out`: a member storage skips is not counted, extracted or
    written again, and is listed once."""
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, "d/b.csv": b"b"}))
    (work / "out").mkdir()
    (work / "out" / "a.csv").write_bytes(b"mine")
    dry = ok(unpack(s, "in/batch.zip", to_dir=to_dir, if_exists="skip", dry_run=True)).report
    assert (dry["written"], dry["skipped"], dry["bytes"]) == (["out/d/b.csv"], ["out/a.csv"], 1)
    extracted: list[str] = []
    real = archives.Archive.extract

    def extract(self, members, folder_):
        extracted.extend(m.path for m in members)
        return real(self, members, folder_)

    monkeypatch.setattr(archives.Archive, "extract", extract)
    got = ok(unpack(s, "in/batch.zip", to_dir=to_dir, if_exists="skip")).report
    assert extracted == ["d/b.csv"]
    assert (got["written"], got["skipped"], got["bytes"]) == (["out/d/b.csv"], ["out/a.csv"], 1)
    assert tree(work / "out") == {"a.csv": b"mine", "d/b.csv": b"b"}
    extracted.clear()  # every member there now: nothing extracted, each listed once
    got = ok(unpack(s, "in/batch.zip", to_dir=to_dir, if_exists="skip")).report
    assert extracted == [] and got["written"] == []
    assert got["skipped"] == ["out/a.csv", "out/d/b.csv"]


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
        if mode == "wb" and self.name == "a.csv":  # the member's copy in the temp scope
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_)
    e = refused(s, unpack(s, "in/a.zip"), "DISK_FULL", work)
    assert e.category == ErrorCategory.RESOURCE and "a.csv" in e.message


DEEP = "/".join(["folder_" + "x" * 40] * 5) + "/a.csv"  # 239 characters, wherever it lands


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry"])
@pytest.mark.parametrize("past", ["member", "to_dir"])
def test_unpack_past_the_path_limit(s, work, monkeypatch, past, dry_run):
    """With Windows' long paths off (its default), a path past MAX_PATH can't be made:
    PATH_TOO_LONG with how to turn them on, whether unpack copies the member out into its
    temp scope (`member`: a deep member) or storage moves it into place (`to_dir`: a deep
    target folder). The temp scope goes and nothing is written, no folder either. A dry run
    can't tell whether long paths are on: it says what it would write, and writes nothing."""
    if past == "member":
        put(s, "in/deep.zip", zipped({DEEP: SECRET}))
        params = {}
    else:
        put(s, "in/deep.zip", zipped({"a.csv": SECRET}))
        params = {"to_dir": folder_of_length(work, 300)}
    long_paths_off(monkeypatch)
    res = unpack(s, "in/deep.zip", dry_run=dry_run, **params)
    if dry_run:
        assert ok(res).report["dry_run"] is True and len(res.report["written"]) == 1
        assert temp_scopes(s) == []
    else:
        e = refused(s, res, "PATH_TOO_LONG", work)
        assert e.category == ErrorCategory.RESOURCE and e.hint.startswith(LONG_PATHS_HINT)
        assert "longer than the system allows" in e.message
    assert list(work.rglob("*")) == []
    never_shown(s, res, HIDDEN)


def test_too_many_members(s, work, monkeypatch):
    """At most MAX_MEMBERS (10,000) members, folders counted: listing stops past it (the
    cap patched: a real one needs 10,001 members)."""
    assert archives.MAX_MEMBERS == 10_000
    monkeypatch.setattr(archives, "MAX_MEMBERS", 2)
    put(s, "in/two.zip", zipped({"d/": b"", "a.csv": SECRET}))
    assert ok(unpack(s, "in/two.zip", dry_run=True)).report["member_count"] == 1
    put(s, "in/three.zip", zipped({"a.csv": SECRET, "b.csv": SECRET, "c.csv": SECRET}))
    e = refused(s, unpack(s, "in/three.zip"), "ARCHIVE_TOO_MANY_MEMBERS", work)
    assert "more than 2 members" in e.message
    put(s, "in/three.tar", tarred({"a.csv": SECRET, "b.csv": SECRET, "c.csv": SECRET}, "w"))
    refused(s, unpack(s, "in/three.tar"), "ARCHIVE_TOO_MANY_MEMBERS", work)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(zipped({}), id="an-empty-zip"),
        pytest.param(zipped({"empty/": b"", "d/e/": b""}), id="folders-only"),
        pytest.param(tarred({"empty": None}, "w"), id="a-tar-of-a-folder"),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_an_archive_with_no_files_is_a_warning(s, work, data, dry_run):
    """Nothing to write is no error, but it is said: ARCHIVE_EMPTY, and no storage call."""
    put(s, "in/empty.zip" if data[:2] == b"PK" else "in/empty.tar", data)
    name = "in/empty.zip" if data[:2] == b"PK" else "in/empty.tar"
    res = ok(unpack(s, name, dry_run=dry_run))
    assert [(w.code, w.message) for w in res.warnings] == [
        ("ARCHIVE_EMPTY", "the archive holds no files; nothing was written")
    ]
    assert res.warnings[0].hint
    assert res.report["member_count"] == 0 and res.report["written"] == []
    assert tree(work) == {} and temp_scopes(s) == []
    assert "storage.write_files" not in children(s, res.run_id)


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


@pytest.mark.parametrize(
    ("scope", "params", "code"),
    [
        ("work/lk", {"kind": "lake"}, "LAKE_READ_ONLY"),
        ("work/pub", {"classification": "public"}, "CLASSIFICATION_BLOCKED"),
    ],
)
def test_a_member_named_as_a_scope_whose_folder_is_gone_is_refused(s, work, scope, params, code):
    """A lake or a laxer scope whose folder was deleted by hand: a member named as it is
    refused as write_file refuses it, not written in its place."""
    import shutil

    ok(s.dispatch("storage.create", scope=scope, **params))
    leaf = scope.rpartition("/")[2]
    shutil.rmtree(work / leaf)
    put(s, "in/batch.zip", zipped({"a.csv": SECRET, leaf: SECRET}))
    for dry_run in (True, False):
        refused(s, unpack(s, "in/batch.zip", dry_run=dry_run), code, work)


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


# -- pack -----------------------------------------------------------------------------------


def pack(s, folder_: str, *names: str, scope: str = "raw", **params):
    """files.pack of `names` in `folder_` of `scope` into `work`."""
    params.setdefault("to_scope", "work")
    return s.dispatch("files.pack", scope=scope, dir=folder_, names=list(names), **params)


def link_folder(target: Path, link: Path) -> None:
    """A link to the folder `target` at `link`: a symlink, or on Windows without the right to
    make one a junction (which is a link too, for pack)."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


def listed(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        return z.namelist()


def test_pack_unpack_round_trip(s, work):
    """Files and folders (with everything in them) of `dir` go into one zip, each member at
    its path under `dir`; unpacking it gives the same files back."""
    put(s, "in/a.csv", SECRET)
    put(s, "in/2026/b.csv", b"id\n2\n")
    put(s, "in/2026/12/c.csv", b"id\n3\n")
    put(s, "in/other.csv", b"id\n4\n")
    res = ok(pack(s, "in", "a.csv", "2026"))
    report = res.report
    members = ["a.csv", "2026/12/c.csv", "2026/b.csv"]  # each folder's entries in name order
    assert (report["scope"], report["to_scope"], report["path"]) == ("raw", "work", "in.zip")
    assert report["members"] == members and report["member_count"] == 3
    assert report["member_bytes"] == len(SECRET) + 10
    archive = work / "in.zip"
    assert listed(archive) == members
    assert report["bytes"] == archive.stat().st_size
    assert report["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert report["action"] == "written"
    assert report["classification"] == "internal" == res.classification
    assert "classification_override" not in report and "dry_run" not in report
    assert temp_scopes(s) == []
    never_shown(s, res, HIDDEN)
    ok(s.dispatch("storage.create", scope="back"))
    ok(unpack(s, "in.zip", scope="work", to_scope="back"))
    assert tree(folder(s, "back")) == {
        "a.csv": SECRET,
        "2026/b.csv": b"id\n2\n",
        "2026/12/c.csv": b"id\n3\n",
    }


def test_pack_dry_run_lists_members(s, work):
    put(s, "in/a.csv", SECRET)
    put(s, "in/d/b.csv", b"id\n2\n")
    res = ok(pack(s, "in", "a.csv", "d", dry_run=True, to_name="out.zip"))
    report = res.report
    assert report["members"] == ["a.csv", "d/b.csv"] and report["member_bytes"] == len(SECRET) + 5
    assert report["action"] == "would_write" and report["dry_run"] is True
    assert report["path"] == "out.zip" and "bytes" not in report and "sha256" not in report
    assert tree(work) == {} and temp_scopes(s) == []
    runs = ok(s.dispatch("runs.list", operation="files.pack", where="dry_run=true")).report
    assert len(runs["runs"]) == 1
    never_shown(s, res, HIDDEN)


def test_pack_completes_every_name_under_its_folder(s, capsys):
    """On the CLI `SCOPE DIR NAME...`: DIR from the scope's top, then each NAME (not only
    the first) as an entry of DIR: a folder without the `/` pack would refuse, never a path
    into it, and never a name already typed."""
    from debox.cli import main

    for name in ("in/a.csv", "in/b.csv", "in/sub/c.csv", "top.csv"):
        put(s, name, SECRET)

    def complete(*words: str) -> list[str]:
        assert main(["_complete", "--tenant", "t", "files", "pack", "raw", *words]) == 0
        return capsys.readouterr().out.split()

    assert complete("") == ["in/", "top.csv"]
    assert complete("in", "") == ["a.csv", "b.csv", "sub"]
    assert complete("in/", "a.csv", "") == ["b.csv", "sub"]
    assert complete("in", "a.csv", "sub", "") == ["b.csv"]
    assert complete("in", "a.csv", "--to-scope", "raw", "s") == ["sub"]
    assert complete("in", "sub/") == []
    assert complete(".", "") == ["in", "top.csv"]


def test_pack_patterns_and_names(s, work):
    """A pattern takes the files and folders of `dir` it matches, in name order, leaving out
    dotfiles and downloads not finished (`*.part`); a member named twice is packed once."""
    put(s, "in/b.csv", SECRET)
    put(s, "in/a.csv", SECRET)
    put(s, "in/.hidden.csv", SECRET)
    put(s, "in/c.csv.part", SECRET)
    put(s, "in/x.txt", SECRET)
    put(s, "in/d.csv/e.txt", SECRET)  # a folder whose name matches
    res = ok(pack(s, "in", "*.csv", "a.csv", ".hidden.csv"))
    assert res.report["members"] == ["a.csv", "b.csv", "d.csv/e.txt", ".hidden.csv"]
    assert listed(work / "in.zip") == res.report["members"]


def test_a_name_holding_a_bracket_is_unpacked_and_packed(s, work):
    """The file (or folder, for pack) that has exactly the name given wins over a pattern
    reading: what unpack writes, it unpacks again; a pattern still matches; one that matches
    nothing says `[` starts a pattern."""
    inner = zipped({"report [final].csv": SECRET})
    put(s, "in/batch[1].zip", zipped({"inner[1].zip": inner, "report [final].csv": SECRET}))
    ok(unpack(s, "in/batch[1].zip"))
    assert tree(work) == {"inner[1].zip": inner, "report [final].csv": SECRET}
    ok(unpack(s, "inner[1].zip", scope="work", to_dir="out"))
    assert tree(work)["out/report [final].csv"] == SECRET
    put(s, "report a.csv", b"a", scope="work")
    put(s, "report b.csv", b"b", scope="work")
    got = ok(pack(s, ".", "report [final].csv", "inner[1].zip", scope="work", to_scope="raw"))
    assert got.report["members"] == ["report [final].csv", "inner[1].zip"]
    names = ["report [ab].csv"]  # no file has that name: a pattern
    got = ok(pack(s, ".", *names, scope="work", to_scope="raw", to_name="ab.zip"))
    assert got.report["members"] == ["report a.csv", "report b.csv"]
    e = error(pack(s, ".", "report [final].cvs", scope="work", to_scope="raw"))
    assert e.code == "FILE_NOT_FOUND" and "`report [final].csv`" in e.hint
    assert "`[` starts a pattern" in e.hint and "`[[]` matches a literal `[`" in e.hint
    assert temp_scopes(s) == []


def test_pack_a_name_that_matches_nothing_is_not_found(s, work):
    put(s, "in/orders.csv", SECRET)
    e = refused(s, pack(s, "in", "orders.csv", "ordres.csv"), "FILE_NOT_FOUND", work)
    assert "in/ordres.csv" in e.message and "`orders.csv`" in e.hint
    e = refused(s, pack(s, "in", "*.parquet"), "FILE_NOT_FOUND", work)
    assert "in/*.parquet" in e.message
    e = refused(s, pack(s, "nowhere", "a.csv"), "FILE_NOT_FOUND", work)
    assert "no folder nowhere in raw" in e.message
    (folder(s) / "in" / "empty").mkdir()
    e = refused(s, pack(s, "in", "empty"), "FILE_NOT_FOUND", work)
    assert "nothing to pack" in e.message
    e = refused(s, pack(s, "in/orders.csv", "a.csv"), "NOT_A_FOLDER", work)
    assert "debox files pack raw in orders.csv --to-scope X" in e.hint
    put(s, "top.csv", SECRET)  # `debox files pack raw top.csv a.csv`: the folder left out
    e = refused(s, pack(s, "top.csv", "a.csv"), "NOT_A_FOLDER", work)
    assert "debox files pack raw . top.csv --to-scope X" in e.hint


@pytest.mark.parametrize("names", [[], [""], ["d/a.csv"], ["d\\a.csv"], [".."], ["."]])
def test_pack_names_are_entries_of_dir(s, work, names):
    put(s, "in/d/a.csv", SECRET)
    e = refused(s, pack(s, "in", *names), "INVALID_PARAMS", work)
    assert "names" in e.message


def test_pack_never_packs_the_archive_into_itself(s, work):
    """Replacing an archive inside the folder being packed leaves the old one out: the
    archive never holds itself."""
    put(s, "a.csv", SECRET)
    put(s, "d/b.csv", SECRET)
    first = ok(pack(s, "", "*", to_scope="raw", to_name="all.zip"))
    assert first.report["members"] == ["a.csv", "d/b.csv"]
    again = ok(pack(s, ".", "*", to_scope="raw", to_name="all.zip", if_exists="overwrite"))
    assert again.report["members"] == ["a.csv", "d/b.csv"]
    assert again.report["action"] == "overwritten"
    assert listed(folder(s) / "all.zip") == ["a.csv", "d/b.csv"]
    inside = ok(pack(s, "", "d", to_scope="raw", to_dir="d", to_name="d.zip"))
    assert inside.report["members"] == ["d/b.csv"]
    again = ok(pack(s, "", "d", to_scope="raw", to_dir="d", to_name="d.zip", if_exists="overwrite"))
    assert again.report["members"] == ["d/b.csv"]
    e = refused(
        s,
        pack(s, "d", "d.zip", to_scope="raw", to_dir="d", if_exists="overwrite"),
        "FILE_NOT_FOUND",
        work,
    )
    assert "nothing to pack" in e.message


def test_pack_skips_links_with_a_warning(s, work):
    """A link (or a Windows junction) is never followed: it is left out, and LINK_SKIPPED
    names it. A file outside what was named never gets into the archive through one."""
    ok(s.dispatch("storage.create", scope="secret"))
    put(s, "x.csv", SECRET, scope="secret")
    put(s, "in/d/a.csv", b"id\n1\n")
    link_folder(folder(s, "secret"), folder(s) / "in" / "d" / "j")
    link_folder(folder(s, "secret"), folder(s) / "in" / "k")
    links = ["in/d/j", "in/k"]
    if sys.platform == "win32":  # a junction says it is a folder: it must still be left out
        import _winapi

        _winapi.CreateJunction(str(folder(s, "secret")), str(folder(s) / "in" / "d" / "jn"))
        links.insert(1, "in/d/jn")
    res = ok(pack(s, "in", "d", "k"))
    assert res.report["members"] == ["d/a.csv"]
    (w,) = res.warnings
    assert w.code == "LINK_SKIPPED"
    assert w.message == f"skipped {len(links)} links (or special files): {', '.join(links)}"
    assert listed(work / "in.zip") == ["d/a.csv"]
    with zipfile.ZipFile(work / "in.zip") as z:
        assert z.read("d/a.csv") == b"id\n1\n"
    e = refused(s, pack(s, "in", "k", to_name="k.zip"), "FILE_NOT_FOUND", work, tree(work))
    assert "nothing to pack" in e.message


def test_pack_skips_a_file_swapped_after_the_walk(s, work, monkeypatch):
    """A file replaced between the walk and its read (a link swapped in, here another file
    moved over it) is not the file the walk saw: its (st_dev, st_ino) differ once it is
    open, so it is left out, and LINK_SKIPPED names it."""
    put(s, "in/a.csv", SECRET)
    put(s, "in/b.csv", b"id\n2\n")
    other = put(s, "elsewhere.csv", b"not walked")
    real = packing._open

    def open_(path):
        if path.name == "b.csv" and other.exists():
            os.replace(other, path)  # the swap, between the walk and the read
        return real(path)

    monkeypatch.setattr(packing, "_open", open_)
    res = ok(pack(s, "in", "a.csv", "b.csv"))
    assert res.report["members"] == ["a.csv"] and res.report["member_count"] == 1
    assert res.report["member_bytes"] == len(SECRET)
    (w,) = res.warnings
    assert (w.code, w.message) == ("LINK_SKIPPED", "skipped 1 link (or special files): in/b.csv")
    assert listed(work / "in.zip") == ["a.csv"]


@pytest.mark.parametrize("swap", ["fifo", "link"])
def test_pack_skips_a_fifo_or_link_swapped_in_without_opening_through_it(
    s, work, monkeypatch, tmp_path, swap
):
    """A FIFO or a link swapped in for a file after the walk: a FIFO opens without blocking
    (O_NONBLOCK), a link not at all (O_NOFOLLOW; Windows has none, and there the open
    file's identity gives it away), and either is left out with the warning."""
    put(s, "in/a.csv", SECRET)
    put(s, "in/b.csv", b"id\n2\n")
    (tmp_path / "x.csv").write_bytes(b"theirs")
    if swap == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("a FIFO is POSIX's")
    if swap == "link":
        try:
            (tmp_path / "probe").symlink_to(tmp_path / "x.csv")
        except OSError:
            pytest.skip("this account can't make links")
    real = packing._open

    def open_(path):
        if path.name == "b.csv" and path.is_file() and not path.is_symlink():
            path.unlink()
            if swap == "fifo":
                os.mkfifo(path)  # nobody ever writes to it: a blocking open would hang
            else:
                path.symlink_to(tmp_path / "x.csv")
        return real(path)

    monkeypatch.setattr(packing, "_open", open_)
    res = ok(pack(s, "in", "a.csv", "b.csv"))
    assert res.report["members"] == ["a.csv"] and res.warnings[0].code == "LINK_SKIPPED"


def test_pack_skips_a_fifo_that_took_the_file_s_inode(s, work, monkeypatch):
    """On ext4 a FIFO made where a file was just deleted reuses its inode, so its
    (st_dev, st_ino) match the walk's: what is open is not a regular file, so it is left
    out as swapped (not read, which would fail the pack). Faked through the open file's
    fstat, so it runs everywhere."""
    put(s, "in/a.csv", SECRET)
    put(s, "in/b.csv", b"id,n\n2\n")
    real_open, real_fstat, fifo = packing._open, os.fstat, []

    def open_(path):
        source = real_open(path)
        if path.name == "b.csv":
            fifo.append(source.fileno())
        return source

    def fstat(fd):
        st = real_fstat(fd)
        if fd in fifo:  # once: the number is free again when the file closes
            fifo.remove(fd)
            return os.stat_result((stat.S_IFIFO | 0o644, *tuple(st)[1:]))
        return st

    monkeypatch.setattr(packing, "_open", open_)
    monkeypatch.setattr(os, "fstat", fstat)
    res = ok(pack(s, "in", "a.csv", "b.csv"))
    assert res.report["members"] == ["a.csv"] and res.warnings[0].code == "LINK_SKIPPED"
    assert listed(work / "in.zip") == ["a.csv"]


@pytest.mark.parametrize("change", ["grows", "shrinks"])
def test_pack_refuses_a_file_that_changes_while_it_is_packed(s, work, monkeypatch, change):
    """Pack copies exactly the bytes it measured (and held to unpack's rules): a file that
    grows or shrinks meanwhile is FILE_CHANGED, and no zip is written."""
    path = put(s, "in/a.csv", SECRET)
    put(s, "in/b.csv", SECRET)
    real = packing._method

    def method(source, size, label):
        got = real(source, size, label)
        if label.endswith("a.csv"):  # another writer, between the measure and the copy
            with path.open("r+b") as other:
                other.truncate(len(SECRET) * 3 if change == "grows" else 3)
        return got

    monkeypatch.setattr(packing, "_method", method)
    e = refused(s, pack(s, "in", "a.csv", "b.csv"), "FILE_CHANGED", work)
    assert e.category is ErrorCategory.CONFLICT and "in/a.csv" in e.message
    assert e.hint == "It changed while it was packed; pack again once nothing is writing to it."


def test_pack_walks_a_deep_tree_without_recursion(tmp_path):
    """A folder deeper than Python's recursion limit allows: the walk keeps its own stack."""
    deep = tmp_path / "d"
    path = deep
    for _ in range(40):
        path = path / "x"
    path.mkdir(parents=True)
    (path / "a.csv").write_bytes(SECRET)
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(len(inspect.stack()) + 25)
    try:
        got = packing.gather(tmp_path, ["d"], scope="raw", folder="", lakes={})
    finally:
        sys.setrecursionlimit(limit)
    assert [f.name for f in got.files] == ["d/" + "x/" * 40 + "a.csv"]


def test_pack_takes_the_strictest_level(s, work):
    """The archive's level is the strictest of what it holds: a folder holding a restricted
    scope makes it restricted; a laxer target takes it only with allow_classification,
    recorded as the override."""
    put(s, "in/a.csv", SECRET)
    ok(s.dispatch("storage.create", scope="raw/in/hr", classification="restricted"))
    put(s, "in/hr/pay.csv", SECRET)
    only_a = ok(pack(s, "in", "a.csv", to_name="a.zip"))
    assert only_a.report["classification"] == "internal"
    e = refused(s, pack(s, "in", "*", to_name="b.zip"), "CLASSIFICATION_BLOCKED", work, tree(work))
    assert "restricted" in e.message and "allow_classification" in e.hint
    res = ok(pack(s, "in", "*", to_name="b.zip", allow_classification="restricted"))
    assert res.report["classification"] == "restricted" == res.classification
    assert res.report["classification_override"] == {
        "value": "restricted",
        "scope": "internal",
        "allowed": "restricted",
    }
    assert res.report["members"] == ["a.csv", "hr/pay.csv"]
    # files in a restricted scope's own folder
    res = ok(pack(s, "in/hr", "pay.csv", to_name="c.zip", allow_classification="restricted"))
    assert res.report["classification"] == "restricted"


def test_pack_makes_zip_archives_only(s, work):
    put(s, "in/a.csv", SECRET)
    for name in ("in.tar.gz", "in.csv", "in"):
        e = refused(s, pack(s, "in", "a.csv", to_name=name), "ARCHIVE_FORMAT_UNSUPPORTED", work)
        assert e.category == ErrorCategory.UNSUPPORTED and ".zip" in e.hint
    e = refused(s, pack(s, "in", "a.csv", to_name="d/in.zip"), "INVALID_PARAMS", work)
    assert "to_dir='out/2026', to_name='orders.zip'" in e.hint
    refused(s, pack(s, "in", "a.csv", to_name="in?.zip"), "INVALID_NAME", work)
    refused(s, pack(s, "in", "a.csv", to_dir="../up"), "INVALID_PARAMS", work)
    refused(s, pack(s, "../in", "a.csv"), "INVALID_PARAMS", work)
    res = ok(pack(s, "in", "a.csv", to_name="in_{run_id}.ZIP"))
    assert res.report["path"] == f"in_{res.run_id}.ZIP"


def test_pack_default_name(s, work):
    """`<dir's last folder>.zip`, or the scope's last segment's for its top folder."""
    put(s, "in/2026/a.csv", SECRET)
    assert ok(pack(s, "in/2026", "a.csv")).report["path"] == "2026.zip"
    ok(s.dispatch("storage.create", scope="raw/sales"))
    put(s, "sales/b.csv", SECRET)
    assert ok(pack(s, "", "b.csv", scope="raw/sales")).report["path"] == "sales.zip"
    assert ok(pack(s, ".", "in", to_dir="d")).report["path"] == "d/raw.zip"


def test_pack_default_name_is_taken_as_it_is(s, work):
    """A default name is the folder's own, never a template: `orders_{old}` and `{date}`
    zip to `orders_{old}.zip` and `{date}.zip`; a `to_name` given is still filled."""
    put(s, "in/orders_{old}/a.csv", SECRET)
    assert ok(pack(s, "in/orders_{old}", "a.csv")).report["path"] == "orders_{old}.zip"
    put(s, "in/{date}/a.csv", SECRET)
    assert ok(pack(s, "in/{date}", "a.csv")).report["path"] == "{date}.zip"
    res = ok(pack(s, "in/{date}", "a.csv", to_name="x_{run_id}.zip"))
    assert res.report["path"] == f"x_{res.run_id}.zip"
    assert sorted(tree(work)) == ["orders_{old}.zip", f"x_{res.run_id}.zip", "{date}.zip"]


def test_pack_refuses_lakes(s, work):
    """A lake's files are its tables' versions: refused as the folder packed, and inside a
    folder named; as the target, storage refuses to write into one."""
    ok(s.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    put(s, "t/part-0.parquet", SECRET, scope="lakes/sales")
    e = refused(s, pack(s, "t", "*", scope="lakes/sales"), "LAKE_FILES_REFUSED", work)
    assert "lakes/sales is a lake" in e.message
    put(s, "in/a.csv", SECRET)
    ok(s.dispatch("storage.create", scope="raw/in/lake", kind="lake"))
    put(s, "in/lake/t/part-0.parquet", SECRET)
    e = refused(s, pack(s, "in", "*"), "LAKE_FILES_REFUSED", work)
    assert "in/lake" in e.message and "raw/in/lake" in e.message
    ok(pack(s, "in", "a.csv"))
    lake = folder(s, "lakes/sales")
    before = tree(lake)
    res = pack(s, "in", "a.csv", to_scope="lakes/sales")
    refused(s, res, "LAKE_READ_ONLY", lake, before)


def test_pack_target_that_exists(s, work):
    put(s, "in/a.csv", SECRET)
    (work / "in.zip").write_bytes(b"mine")
    e = refused(s, pack(s, "in", "a.csv"), "FILE_EXISTS", work, {"in.zip": b"mine"})
    assert "in.zip already exists" in e.message
    res = ok(pack(s, "in", "a.csv", if_exists="skip"))
    assert res.report["action"] == "skipped" and res.report["members"] == []
    assert res.report["bytes"] == 4 and tree(work) == {"in.zip": b"mine"}
    assert temp_scopes(s) == []
    dry = ok(pack(s, "in", "a.csv", if_exists="skip", dry_run=True))
    assert dry.report["action"] == "would_skip" and dry.report["members"] == []
    res = ok(pack(s, "in", "a.csv", if_exists="overwrite"))
    assert res.report["action"] == "overwritten" and listed(work / "in.zip") == ["a.csv"]


@pytest.mark.parametrize(
    ("winerror", "hint", "category"),
    [(32, CLOSE_IT, ErrorCategory.RESOURCE), (None, READ_IT, ErrorCategory.PERMISSION)],
    ids=["held-open", "not-readable"],
)
def test_a_file_pack_cannot_read_says_why(s, work, monkeypatch, winerror, hint, category):
    put(s, "in/a.csv", SECRET)
    put(s, "in/b.csv", SECRET)
    cannot_open(monkeypatch, "b.csv", winerror)
    e = refused(s, pack(s, "in", "*"), "FILE_UNREADABLE", work)
    assert (e.category, e.hint) == (category, hint)
    assert e.message == "in/b.csv could not be read (PermissionError)"


def test_a_full_disk_while_packing_is_disk_full(s, work, monkeypatch):
    put(s, "in/a.csv", SECRET)
    real = zipfile.ZipFile.open

    def open_(self, name, mode="r", *args, **kwargs):
        if mode == "w":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", open_)
    e = refused(s, pack(s, "in", "a.csv"), "DISK_FULL", work)
    assert e.category == ErrorCategory.RESOURCE and "in.zip" in e.message


def test_pack_from_the_cli(s, work, cli, capsys):
    put(s, "in/a.csv", SECRET)
    put(s, "in/d/b.csv", SECRET)
    code, out, err = cli("files", "pack", "raw", "in", "a.csv", "d", "--to-scope", "work")
    assert code == 0, err
    assert "d/b.csv" in out and HIDDEN not in out
    assert listed(work / "in.zip") == ["a.csv", "d/b.csv"]
    argv = ("files", "pack", "raw", ".", "in", "--to-scope", "work", "--to-name", "all.zip")
    code, out, err = cli(*argv, "--dry-run")
    assert code == 0, err
    assert "in/d/b.csv" in out and not (work / "all.zip").exists()
    with pytest.raises(SystemExit):
        cli("files", "pack", "--help")
    words = " ".join(capsys.readouterr().out.split())  # argparse wraps the help
    assert "skips links, refuses lakes" in words
    # DIR is a positional before the names: its help says so, and how to name the top folder
    assert (
        "The folder inside the scope that holds them; it comes before the names, and . is "
        "the scope's top folder (debox files pack raw . a.csv)."
    ) in words


# -- what pack writes, unpack accepts (fix round 1) -----------------------------------------

PACK_HINT = "Rename it, or leave it out of `names`; debox could not unpack an archive holding it."


def never_read(monkeypatch) -> None:
    """Fail the test if pack opens a file to read it."""

    def add(*args, **kwargs):
        raise AssertionError("a file was read")

    monkeypatch.setattr(packing, "_add", add)


def test_pack_refuses_a_name_unpack_would_refuse(s, work, monkeypatch):
    """An 86-character CJK name with `.csv` is 262 UTF-8 bytes, past the 255 a name may
    have elsewhere: unpack would refuse the zip, so pack refuses it before any file is
    read."""
    name = "数" * 86 + ".csv"
    try:
        put(s, f"in/{name}", SECRET)
    except OSError:
        pytest.skip("this file system refuses the name itself (255 bytes at most)")
    put(s, "in/a.csv", SECRET)
    never_read(monkeypatch)
    for dry_run in (True, False):
        e = refused(s, pack(s, "in", "*.csv", dry_run=dry_run), "ARCHIVE_UNSAFE_NAME", work)
        assert e.message.startswith("in.zip: member '数数") and e.hint == PACK_HINT


def raw_name(path: Path) -> Path:
    """`path` as Windows takes it whole: a trailing dot or space and a device name kept."""
    return Path("\\\\?\\" + str(path)) if sys.platform == "win32" else path


@pytest.mark.parametrize("name", ["a.csv.", "b.csv ", "con.csv"])
def test_pack_refuses_a_name_windows_keeps_only_whole(s, work, monkeypatch, name):
    """A file Windows lists but can't open by its plain path (made through the long-path
    prefix): the name unpack would refuse is refused first, not the read that would fail."""
    put(s, "in/a.csv", SECRET)
    raw_name(folder(s) / "in" / name).write_bytes(SECRET)
    never_read(monkeypatch)
    e = refused(s, pack(s, "in", "*"), "ARCHIVE_UNSAFE_NAME", work)
    assert e.hint == PACK_HINT


def test_pack_refuses_a_case_pair(s, work, monkeypatch):
    """Two files one name where case does not matter: only a case-sensitive file system holds
    both, and the zip could not be unpacked on Windows or macOS."""
    put(s, "in/A.csv", SECRET)
    if (folder(s) / "in" / "a.csv").exists():
        pytest.skip("this file system ignores case: it can't hold the pair")
    put(s, "in/a.csv", SECRET)
    never_read(monkeypatch)
    e = refused(s, pack(s, "in", "A.csv", "a.csv"), "ARCHIVE_UNSAFE_MEMBER", work)
    assert "'A.csv' and 'a.csv'" in e.message and e.hint == PACK_HINT


def test_pack_holds_its_members_to_unpack_s_listing():
    """The listing's rules on pack's side, everywhere: the same codes, pack's hints."""
    cap = FilesConfig().max_unpack_bytes
    with pytest.raises(DeboxError) as caught:
        archives.packable([("A.csv", 1), ("d/x.csv", 1), ("a.csv", 1)], "x.zip", cap)
    assert caught.value.code == "ARCHIVE_UNSAFE_MEMBER" and caught.value.hint == PACK_HINT
    for bad, code in [("con.csv", "ARCHIVE_UNSAFE_NAME"), ("a\\b.csv", "ARCHIVE_UNSAFE_PATH")]:
        with pytest.raises(DeboxError) as caught:
            archives.packable([(bad, 1)], "x.zip", cap)
        assert caught.value.code == code and caught.value.hint == PACK_HINT
    archives.packable([("A.csv", 1), ("d/a.csv", 1)], "x.zip", cap)  # no error


def test_pack_refuses_more_members_than_unpack_takes(s, work, monkeypatch):
    """More than MAX_MEMBERS (patched to 2): refused before a file is read, with a hint
    about splitting."""
    put(s, "in/a.csv", SECRET)
    put(s, "in/b.csv", SECRET)
    put(s, "in/c.csv", SECRET)
    never_read(monkeypatch)
    monkeypatch.setattr(archives, "MAX_MEMBERS", 2)
    e = refused(s, pack(s, "in", "*.csv"), "ARCHIVE_TOO_MANY_MEMBERS", work)
    assert "several zips" in e.hint


def test_pack_refuses_more_bytes_than_unpack_takes(monkeypatch):
    """More than max_unpack_bytes in all: refused before a file is read."""
    never_read(monkeypatch)
    with capped(max_unpack_bytes=2 * len(SECRET)) as small:
        ok(small.dispatch("storage.create", scope="work"))
        target = folder(small, "work")
        for n in "abc":
            put(small, f"in/{n}.csv", SECRET)
        e = refused(small, pack(small, "in", "*.csv"), "ARCHIVE_TOO_LARGE", target)
        assert "several zips" in e.hint and "max_unpack_bytes" in e.hint


def methods(path: Path) -> dict[str, int]:
    with zipfile.ZipFile(path) as z:
        return {i.filename: i.compress_type for i in z.infolist()}


def test_pack_stores_what_deflate_shrinks_more_than_unpack_allows(s, work):
    """A repeated-line CSV deflates over 500:1, which unpack calls a bomb: pack stores it
    (and any file that deflates past 100:1, whatever its size, so the total passes too),
    then unpack takes the zip."""
    lines = b"id,name,amount\n" + b"1,same row every time,10.00\n" * (4 * 2**20 // 28)
    put(s, "in/big.csv", lines)
    put(s, "in/a.csv", SECRET)
    for i in range(3):
        put(s, f"in/zeros/{i}.bin", b"\0" * 2**20)  # each at the limit: the total is a bomb
    res = ok(pack(s, "in", "big.csv", "a.csv", "zeros"))
    assert methods(work / "in.zip") == {
        "big.csv": zipfile.ZIP_STORED,
        "a.csv": zipfile.ZIP_DEFLATED,
        "zeros/0.bin": zipfile.ZIP_STORED,
        "zeros/1.bin": zipfile.ZIP_STORED,
        "zeros/2.bin": zipfile.ZIP_STORED,
    }
    assert res.report["member_count"] == 5
    ok(s.dispatch("storage.create", scope="back"))
    ok(unpack(s, "in.zip", scope="work", to_scope="back"))
    back = folder(s, "back")
    assert (back / "big.csv").read_bytes() == lines and (back / "a.csv").read_bytes() == SECRET


def test_unpack_a_member_with_a_long_name(s, work):
    """A member named up to the 255-byte limit unpacks (its temp file used to pass it)."""
    name = "a" * 236 + ".csv"
    put(s, "in/long.zip", zipped({name: "id\n1\n"}))
    res = unpack(s, "in/long.zip")
    if res.errors and res.errors[0].code == "PATH_TOO_LONG":
        pytest.skip("Windows long paths are off here: the whole path is too long")
    ok(res)
    assert tree(work) == {name: b"id\n1\n"}
