"""files.show: a quick look at one file in a scope (its kind, size and level, and a preview),
in main. The preview is the call's value, never kept in run history; the result is as
strict as the file's place."""

from __future__ import annotations

import decimal
import gzip
import io
import json
import sys
import tarfile
import zipfile

import pyarrow as pa
import pytest
from plugins.files.tests.files_helpers import (
    BROKEN_TARS,
    CLOSE_IT,
    READ_IT,
    cannot_open,
    error,
    fetch,
    folder,
    never_shown,
    ok,
    put,
    put_parquet,
    three_tar,
)

from debox.core.errors import ErrorCategory

CSV = "id,code,amount\n1,007,1.50\n2,010,20.25\n"


def show(s, name: str, *, scope: str = "raw"):
    """files.show of `name` (DIR/NAME is split, as the CLI does)."""
    folder_, _, file = name.rpartition("/")
    return s.dispatch("files.show", scope=scope, dir=folder_, name=file)


def lines(count: int, word: str = "row") -> str:
    return "".join(f"{word} {i}\n" for i in range(count))


def test_show_preview_csv_json_parquet(s):
    path = put(s, "2026/a.csv", CSV)
    res = ok(show(s, "2026/a.csv"))
    report = res.report
    assert (report["scope"], report["path"], report["kind"]) == ("raw", "2026/a.csv", "csv")
    assert report["bytes"] == path.stat().st_size and report["level"] == "internal"
    assert [c["name"] for c in report["columns"]] == ["id", "code", "amount"]
    assert report["preview_rows"] == 2 and res.classification == "internal"
    assert res.value.equals(ok(fetch(s, "2026/a.csv")).value)  # as a read gives the rows
    assert res.value.column("code").to_pylist() == ["007", "010"]
    assert res.value.column("amount").to_pylist() == [
        decimal.Decimal("1.50"),
        decimal.Decimal("20.25"),
    ]

    put(s, "long.csv", "n\n" + "".join(f"{i}\n" for i in range(25)))
    res = ok(show(s, "long.csv"))
    assert res.report["preview_rows"] == 20 and res.value.column("n").to_pylist() == list(range(20))

    put(s, "a.json", json.dumps([{"id": 1, "name": "x"}, {"id": 2, "name": "y"}]))
    res = ok(show(s, "a.json"))
    assert res.report["kind"] == "json" and res.value.column("name").to_pylist() == ["x", "y"]
    assert res.report["columns"] == [
        {"name": "id", "type": "int64"},
        {"name": "name", "type": "string"},
    ]
    put(s, "a.jsonl", "".join(json.dumps({"id": i}) + "\n" for i in range(30)))
    res = ok(show(s, "a.jsonl"))
    assert res.report["kind"] == "jsonl" and res.value.num_rows == 20

    put_parquet(s, "t/a.parquet", pa.table({"id": list(range(30)), "name": ["x"] * 30}))
    res = ok(show(s, "t/a.parquet"))
    report = res.report
    assert report["kind"] == "parquet" and report["rows"] == 30 and report["preview_rows"] == 20
    assert report["columns"] == [
        {"name": "id", "type": "int64"},
        {"name": "name", "type": "string"},
    ]
    assert res.value.column("id").to_pylist() == list(range(20))


def test_show_takes_the_level_of_the_files_place(s):
    ok(s.dispatch("storage.create", scope="hr", classification="restricted"))
    put(s, "pay.csv", CSV, scope="hr")
    res = ok(show(s, "pay.csv", scope="hr"))
    assert res.report["level"] == "restricted" and res.classification == "restricted"
    ok(s.dispatch("storage.create", scope="raw/secret", classification="confidential"))
    put(s, "secret/a.csv", CSV)  # a child scope's file has the child's level
    res = ok(show(s, "secret/a.csv"))
    assert res.report["level"] == "confidential" and res.classification == "confidential"


def test_show_text_binary_and_the_kinds_it_does_not_open(s):
    put(s, "notes.txt", lines(25, "line"))
    res = ok(show(s, "notes.txt"))
    assert res.report["kind"] == "text" and res.report["preview_rows"] == 20
    assert res.value.column("line").to_pylist() == [f"line {i}" for i in range(20)]
    put(s, "README", "﻿hello\r\nworld")  # no extension, a BOM, CRLF and no last line end
    res = ok(show(s, "README"))
    assert res.report["kind"] == "text"
    assert res.value.column("line").to_pylist() == ["hello", "world"]

    put(s, "blob.bin", b"\x00\x01\x02binary")
    res = ok(show(s, "blob.bin"))
    assert res.report["kind"] == "binary" and res.report["bytes"] == 9
    assert res.value is None and "preview_rows" not in res.report and not res.warnings
    put(s, "latin.txt", "caf\xe9".encode("latin-1"))  # not UTF-8: no lines to show
    assert ok(show(s, "latin.txt")).report["kind"] == "binary"

    for name, kind in (("book.xlsx", "xlsx"), ("data.xml", "xml")):
        path = put(s, f"in/{name}", b"PK\x03\x04 not opened")
        res = ok(show(s, f"in/{name}"))
        assert res.report == {
            "scope": "raw",
            "path": f"in/{name}",
            "kind": kind,
            "bytes": path.stat().st_size,
            "level": "internal",
        }
        assert res.value is None
        (w,) = res.warnings
        assert w.code == "NO_PREVIEW"
        assert w.hint == f"Read it with debox files fetch-many raw in/{name}"


def test_show_lists_archive_members(s):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("a.csv", "id\n1\n")
        z.writestr("2026/b.csv", "id\n1\n2\n")
        z.writestr("2026/", "")  # a folder entry is not a member to list
    put(s, "in/pack.zip", buffer.getvalue())
    res = ok(show(s, "in/pack.zip"))
    assert res.report["kind"] == "zip" and res.report["members_total"] == 2
    assert res.report["members"] == [
        {"name": "a.csv", "bytes": 5},
        {"name": "2026/b.csv", "bytes": 7},
    ]
    assert res.value is None

    for name, mode in (
        ("t.tar", "w"),
        ("t.tar.gz", "w:gz"),
        ("t.tgz", "w:gz"),
        ("t.tar.xz", "w:xz"),
        ("t.tar.bz2", "w:bz2"),
    ):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode=mode) as t:
            for member in ("x.csv", "d/y.csv"):
                info = tarfile.TarInfo(member)
                info.size = 3
                t.addfile(info, io.BytesIO(b"abc"))
        put(s, f"in/{name}", buffer.getvalue())
        got = ok(show(s, f"in/{name}")).report
        assert got["kind"] == "tar", name
        assert got["members"] == [{"name": "x.csv", "bytes": 3}, {"name": "d/y.csv", "bytes": 3}]

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for i in range(1005):
            z.writestr(f"m{i:04}.txt", "")
    put(s, "big.zip", buffer.getvalue())
    got = ok(show(s, "big.zip")).report
    assert got["members_total"] == 1005 and len(got["members"]) == 1000
    assert got["members"][-1]["name"] == "m0999.txt"


def test_show_does_not_store_preview_in_history(s):
    put(s, "cards.csv", "id,card\n1,4111111111111111\n2,hunter2\n")
    res = ok(show(s, "cards.csv"))
    assert res.value.column("card").to_pylist() == ["4111111111111111", "hunter2"]
    never_shown(s, res, "4111111111111111", "hunter2")  # in the value only
    kept = ok(s.dispatch("runs.show", run_id=res.run_id)).report
    assert kept["result"]["summary"] == {
        "scope": "raw",
        "path": "cards.csv",
        "kind": "csv",
        "bytes": res.report["bytes"],
        "level": "internal",
    }


def test_a_file_it_cannot_parse_is_shown_without_a_preview(s):
    """The preview is read with the default options: a file they cannot read still shows
    its kind and size, with the reader's warning and where to pass the options."""
    put(s, "bad.csv", "id,name\n1,hunter2,extra\n")
    res = ok(show(s, "bad.csv"))
    assert res.report["kind"] == "csv" and "columns" not in res.report and res.value is None
    (w,) = res.warnings
    assert w.code == "CSV_BAD_ROW" and "bad.csv, row 2" in w.message
    assert "delimiter" in w.hint and "debox files fetch-many raw bad.csv" in w.hint
    never_shown(s, res, "hunter2")
    put(s, "broken.parquet", b"PAR1 hunter2 not a footer")
    res = ok(show(s, "broken.parquet"))
    (w,) = res.warnings
    assert w.code == "PARQUET_UNREADABLE" and res.report["kind"] == "parquet"
    never_shown(s, res, "hunter2")


def zip_of(content: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("a.csv", content)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"PK\x03\x04 hunter2", id="not-a-zip"),
        pytest.param(zip_of(b"id,name\n1,hunter2\n")[:-30], id="cut-short"),
    ],
)
def test_a_broken_zip_is_shown_as_unpack_says_it(s, data):
    """A zip show can't read is ARCHIVE_CORRUPT, as unpack says it: a warning, with the
    file's kind and size and no count of its members."""
    path = put(s, "in/broken.zip", data)
    res = ok(show(s, "in/broken.zip"))
    assert res.report["kind"] == "zip" and res.report["bytes"] == path.stat().st_size
    assert "members" not in res.report and "members_total" not in res.report
    (w,) = res.warnings
    assert w.code == "ARCHIVE_CORRUPT" and "complete" in w.hint
    assert w.message.startswith("in/broken.zip could not be read")
    never_shown(s, res, "hunter2")


@pytest.mark.parametrize("gz", [False, True], ids=["tar", "tar.gz"])
@pytest.mark.parametrize("shape", BROKEN_TARS)
def test_a_broken_tar_is_shown_as_unpack_says_it(s, shape, gz):
    """tarfile lists a broken tar's first members without a word (cut on a block boundary,
    a bad later header): show checks its end as unpack does, and says ARCHIVE_CORRUPT as a
    warning, with no count of its members."""
    data = shape(three_tar(b"id,name\n1,hunter2\n"))
    name = "in/bad.tar.gz" if gz else "in/bad.tar"
    put(s, name, gzip.compress(data) if gz else data)
    res = ok(show(s, name))
    assert res.report["kind"] == "tar"
    assert "members" not in res.report and "members_total" not in res.report
    (w,) = res.warnings
    assert w.code == "ARCHIVE_CORRUPT" and w.message.startswith(f"{name} could not be read")
    never_shown(s, res, "hunter2")


def test_a_file_whose_bytes_cannot_be_read_is_shown_without_a_preview(s, monkeypatch):
    """A file with no kind by its name whose bytes can't be read (an I/O error, not a lock
    or a permission): its size, kind binary, and FILE_UNREADABLE as a warning."""
    import errno
    import pathlib

    path = put(s, "notes", "hello\n")
    real_open = pathlib.Path.open

    def open_(self, *args, **kw):
        if self.name == "notes":
            raise OSError(errno.EIO, "Input/output error")
        return real_open(self, *args, **kw)

    monkeypatch.setattr(pathlib.Path, "open", open_)
    res = ok(show(s, "notes"))
    assert res.report["kind"] == "binary" and res.report["bytes"] == path.stat().st_size
    assert res.value is None
    (w,) = res.warnings
    assert w.code == "FILE_UNREADABLE" and w.message == "notes could not be read (OSError)"


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("a.csv", "CSV_UNREADABLE"),
        ("a.json", "JSON_UNREADABLE"),
        ("a.parquet", "PARQUET_UNREADABLE"),
        ("a.txt", "FILE_UNREADABLE"),
        ("notes", "FILE_UNREADABLE"),  # no kind by its name: sniffed
        ("a.zip", "ARCHIVE_UNREADABLE"),
        ("a.tar.gz", "ARCHIVE_UNREADABLE"),
    ],
)
@pytest.mark.parametrize(
    ("winerror", "hint", "category"),
    [(32, CLOSE_IT, ErrorCategory.RESOURCE), (None, READ_IT, ErrorCategory.PERMISSION)],
    ids=["held-open", "not-readable"],
)
def test_a_file_that_cannot_be_opened_says_why(
    s, monkeypatch, name, code, winerror, hint, category
):
    put(s, f"in/{name}", "id\n1\n")
    cannot_open(monkeypatch, name, winerror)
    e = error(show(s, f"in/{name}"))
    assert (e.code, e.category, e.hint) == (code, category, hint)
    assert e.message == f"in/{name} could not be read (PermissionError)"


def test_show_refuses_a_lake_a_pattern_and_what_is_not_a_file(s):
    ok(s.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    put(s, "orders/part-0.parquet", b"PAR1", scope="lakes/sales")
    e = error(show(s, "orders/part-0.parquet", scope="lakes/sales"))
    assert e.code == "LAKE_FILES_REFUSED" and "dataset fetch-all" in e.hint

    put(s, "2026/orders.csv", CSV)
    e = error(show(s, "2026/order.csv"))
    assert e.code == "FILE_NOT_FOUND" and "`orders.csv`" in e.hint
    assert error(show(s, "2026")).code == "NOT_A_FILE"
    e = error(show(s, "2026/*.csv"))
    assert e.code == "INVALID_PARAMS" and "debox storage search" in e.hint
    e = error(s.dispatch("files.show", scope="raw", name="2026/orders.csv"))
    assert e.code == "INVALID_PARAMS" and "dir=" in e.hint
    assert error(show(s, "a.csv", scope="nowhere")).code == "SCOPE_NOT_FOUND"


def test_show_a_file_whose_name_holds_a_bracket(s):
    """The file that has exactly the name given wins over a pattern reading; a name no file
    has is a pattern, which show refuses, saying so."""
    put(s, "in/report [final].csv", CSV)
    res = ok(show(s, "in/report [final].csv"))
    assert (res.report["path"], res.report["kind"]) == ("in/report [final].csv", "csv")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("a.csv", "id\n1\n")
    put(s, "in/inner[1].zip", buffer.getvalue())
    assert ok(show(s, "in/inner[1].zip")).report["members_total"] == 1
    e = error(show(s, "in/report [ab].csv"))
    assert e.code == "INVALID_PARAMS" and "is a pattern" in e.message
    assert e.hint.startswith("No file is named exactly 'report [ab].csv', and `[` starts a ")
    assert "debox storage search --scope raw --name 'report [ab].csv'" in e.hint


def test_a_name_with_a_drive_is_outside_the_scope(s):
    """A name holding `[` is looked up as an exact name first; one with a drive
    (`Q:x[1].csv`, relative to that drive's own folder on Windows) is outside the scope, as
    storage says of `Q:x.csv`, on every system."""
    put(s, "in/real.csv", CSV)
    ok(s.dispatch("storage.create", scope="work"))
    unpacked = s.dispatch("files.unpack", scope="raw", name="Q:b[1].zip", to_scope="work")
    for res in (show(s, "Q:x[1].csv"), fetch(s, "Q:x[1].csv"), unpacked):
        e = error(res)
        assert (e.code, e.category) == ("PATH_OUTSIDE_SCOPE", ErrorCategory.PERMISSION)
        assert "drive" in e.hint


@pytest.mark.skipif(sys.platform != "win32", reason="a drive's own current folder is Windows'")
def test_a_drive_name_never_reads_that_drive_s_folder(s, tmp_path):
    """`=Q:` (the per-drive current folder cmd keeps) points Q: outside the scope: a name
    `Q:x[1].csv` must not read the file there."""
    import ctypes

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x[1].csv").write_bytes(b"id,name\n1,OUTSIDE_SECRET\n")
    kernel32 = ctypes.windll.kernel32
    buffer = ctypes.create_unicode_buffer(32768)
    old = buffer.value if kernel32.GetEnvironmentVariableW("=Q:", buffer, len(buffer)) else None
    assert kernel32.SetEnvironmentVariableW("=Q:", str(outside))
    try:
        put(s, "in/real.csv", CSV)
        for res in (show(s, "Q:x[1].csv"), fetch(s, "Q:x[1].csv")):
            assert error(res).code == "PATH_OUTSIDE_SCOPE"
            never_shown(s, res, "OUTSIDE_SECRET")
    finally:
        kernel32.SetEnvironmentVariableW("=Q:", old)


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows'")
def test_a_junction_named_exactly_is_a_link_never_followed(s, tmp_path):
    """A junction named exactly like a name holding `[` is a link, as a symlink is: never
    followed, and said so."""
    import _winapi

    put(s, "in/real.csv", CSV)
    outside = tmp_path / "outside"
    outside.mkdir()
    _winapi.CreateJunction(str(outside), str(folder(s) / "in" / "j[1].csv"))
    e = error(show(s, "in/j[1].csv"))
    assert e.code == "INVALID_PARAMS" and "'j[1].csv' is a link, never followed" in e.hint


def test_show_splits_path(s, cli):
    put(s, "2026/a.csv", CSV)
    code, out, err = cli("files", "show", "raw", "2026/a.csv")
    assert code == 0, err
    assert "kind: csv" in out and "path: 2026/a.csv" in out
    report, preview = out.split("\n\n", 1)
    assert "007" not in report and "007" in preview and "20.25" in preview
    code, out, err = cli("files", "show", "raw", "2026/a.csv", "--json")
    data = json.loads(out)
    assert code == 0 and data["report"]["kind"] == "csv"
    assert data["value"][1] == {"id": 2, "code": "010", "amount": "20.25"}  # JSON-safe
    assert data["classification"] == "internal"
    code, out, err = cli("files", "show", "raw", "2026/")
    assert code == 2 and "INVALID_ARGS" in err
    put(s, "pack.zip", b"PK\x05\x06" + b"\x00" * 18)  # an empty zip: no preview to print
    code, out, err = cli("files", "show", "raw", "pack.zip")
    assert code == 0 and "members: none" in out and "members_total: 0" in out


def test_show_in_a_notebook_keeps_the_preview_on_the_result(s):
    """A notebook shows the report, then the preview; `to_arrow()` gives the preview, and
    `.result` is the call's result as for any operation."""
    put(s, "2026/a.csv", CSV)
    got = s.files.show(scope="raw", dir="2026", name="a.csv")
    assert got.kind == "csv" and got.level == "internal" and got["path"] == "2026/a.csv"
    assert got.result.value.column("code").to_pylist() == ["007", "010"]
    assert got.to_arrow().equals(got.result.value)
    text = repr(got)
    report, preview = text.split("\n\n", 1)
    assert "kind: csv" in report and "007" not in report
    assert preview.splitlines()[0].split() == ["id", "code", "amount"] and "20.25" in preview
    html = got._repr_html_()
    assert html.index("kind") < html.index("007") and html.count("<table>") == 2
    assert "show(" in repr(s.files)

    put(s, "pack.zip", b"PK\x05\x06" + b"\x00" * 18)  # no preview: the report alone
    got = s.files.show(scope="raw", name="pack.zip")
    assert "\n\n" not in repr(got) and got._repr_html_().count("<table>") == 1
    assert got.to_arrow() is None
    assert type(s.storage.show(scope="raw")).__name__ == "Item"  # other operations as before
