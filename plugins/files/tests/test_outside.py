"""Reading a file outside debox (outside=): copied into the call's temp scope by main, read
there by the runtime, classified internal; and the paths outside= may not name."""

from __future__ import annotations

import gc
import sys
from pathlib import Path

import pyarrow as pa
import pytest
from plugins.files.tests.files_helpers import error, explain, ok, put, put_parquet

from debox.core.errors import ErrorCategory
from debox.core.tenant import debox_home


def temp_files(name: str) -> list[Path]:
    """Every file called `name` in the tenant's temp folders (staged copies)."""
    return list((debox_home() / "tenants" / "t" / "temp").rglob(name))


def test_outside_staged_into_temp_and_classified_internal(s, tmp_path):
    source = tmp_path / "drop" / "orders.csv"
    source.parent.mkdir()
    source.write_bytes(b"id,amount\n001,1.50\n002,2\n")
    res = ok(s.dispatch("files.fetch_all", outside=str(source)))
    assert res.value.column("id").to_pylist() == ["001", "002"]
    assert res.classification == "internal"
    assert res.report["inputs"] == [{"outside": "orders.csv", "bytes": source.stat().st_size}]
    (warning,) = res.warnings
    assert warning.code == "READ_FROM_OUTSIDE"
    assert "classified internal" in warning.message
    assert "debox storage copy-in" in warning.hint
    assert source.read_bytes() == b"id,amount\n001,1.50\n002,2\n"  # the original is untouched
    # main copied it in with storage.copy_in, a child of the call, and the runtime read the
    # copy, which the call's temp scope keeps while the table lives
    (copy,) = s.dispatch("runs.list", operation="storage.copy_in", all=True).report["runs"]
    assert (copy["parent"], copy["status"]) == (res.run_id, "success")
    (staged,) = temp_files("orders.csv")
    assert staged.read_bytes() == source.read_bytes() and staged != source
    del res  # the table's file keeps the call's temp scope; then the copy goes with it
    gc.collect()
    assert temp_files("orders.csv") == []


def test_outside_not_copied_on_explain(s, tmp_path):
    source = tmp_path / "orders.csv"
    source.write_text("id\n1\n", encoding="utf-8")
    planned = ok(explain(s, outside=str(source)))
    assert planned.report["operation"] == "files.fetch_all"
    assert temp_files("orders.csv") == []
    copies = s.dispatch("runs.list", operation="storage.copy_in", all=True).report["runs"]
    assert copies == []


def test_other_tenant_path_refused(s):
    other = debox_home() / "tenants" / "other" / "files" / "raw" / "a.csv"
    other.parent.mkdir(parents=True)
    other.write_text("id\n1\n", encoding="utf-8")
    assert error(s.dispatch("files.fetch_all", outside=str(other))).code == "OTHER_TENANT_PATH"
    assert error(explain(s, outside=str(other))).code == "OTHER_TENANT_PATH"


def test_outside_may_not_name_this_tenant_s_scopes_or_state(s):
    own = debox_home() / "tenants" / "t"
    inside = own / "files" / "raw" / "a.csv"
    inside.write_text("id\n1\n", encoding="utf-8")
    e = error(s.dispatch("files.fetch_all", outside=str(inside)))
    assert e.code == "INVALID_PARAMS" and "scope" in e.hint
    state = str(next((own / "catalogs").glob("*.sqlite")))
    for res in (
        s.dispatch("files.fetch_all", outside=state, format="csv"),
        explain(s, outside=state, format="csv"),
    ):
        assert error(res).code == "DEBOX_STATE_PATH"


def test_outside_folder_is_refused(s, tmp_path):
    (tmp_path / "drop").mkdir()
    for res in (
        s.dispatch("files.fetch_all", outside=str(tmp_path / "drop"), format="csv"),
        explain(s, outside=str(tmp_path / "drop"), format="csv"),
    ):
        e = error(res)
        assert e.code == "OUTSIDE_NOT_A_FILE" and "copy-in" in e.hint


def test_outside_format_is_checked_before_copying(s, tmp_path):
    """What the format needs is checked before anything is copied: an XML file's records, a
    file's format, an Excel 97-2003 workbook."""
    source = tmp_path / "feed.xml"
    source.write_bytes(b"<a/>")
    e = error(s.dispatch("files.fetch_all", outside=str(source)))
    assert e.code == "INVALID_PARAMS" and "records" in e.message
    source = tmp_path / "old.xls"
    source.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    assert error(s.dispatch("files.fetch_all", outside=str(source))).code == "XLS_NOT_SUPPORTED"
    source = tmp_path / "notes.txt"
    source.write_text("x", encoding="utf-8")
    assert error(s.dispatch("files.fetch_all", outside=str(source))).code == "FORMAT_REQUIRED"
    copies = s.dispatch("runs.list", operation="storage.copy_in", all=True).report["runs"]
    assert copies == []


def test_outside_to_is_checked_before_copying(s, tmp_path):
    """The call's own `to=` write is planned before the file is copied, so a refused write
    asks nothing (copy_in asks before a large copy) and copies nothing: a missing lake, or a
    lake looser than the rows."""
    source = tmp_path / "orders.csv"
    source.write_text("id\n1\n", encoding="utf-8")
    e = error(s.dispatch("files.fetch_all", outside=str(source), to="nolake.orders"))
    assert e.code == "LAKE_NOT_FOUND"
    ok(s.dispatch("storage.create", scope="pub", kind="lake", classification="public"))
    e = error(s.dispatch("files.fetch_all", outside=str(source), to="pub.orders"))
    assert e.code == "CLASSIFICATION_BLOCKED"
    copies = s.dispatch("runs.list", operation="storage.copy_in", all=True).report["runs"]
    assert copies == [] and temp_files("orders.csv") == []


def test_missing_outside_file_is_not_found(s, tmp_path):
    e = error(s.dispatch("files.fetch_all", outside=str(tmp_path / "gone.csv")))
    assert e.code == "FILE_NOT_FOUND"


def test_outside_is_no_side_door_into_a_scope(s, tmp_path, monkeypatch):
    """copy_in's SCOPE:PATH form never reaches outside=: a lake's raw Parquet (its tables'
    versions) and a scope's file are read through their scopes, at their levels."""
    monkeypatch.chdir(tmp_path)  # nothing there is called lakes/ or raw:...
    ok(s.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    table = pa.table({"amount": [987654321]})
    put_parquet(s, "orders/part-0.parquet", table, scope="lakes/sales")
    put(s, "top_1.csv", "id\n1\n")
    for outside in ("lakes/sales:orders/part-0.parquet", "raw:top_1.csv"):
        res = s.dispatch("files.fetch_all", outside=outside)
        e = error(res)
        assert (e.code, e.category) == ("FILE_NOT_FOUND", ErrorCategory.NOT_FOUND), outside
        assert "use scope= and name= (debox files fetch-all SCOPE PATH)" in e.hint
        assert res.value is None
    copies = s.dispatch("runs.list", operation="storage.copy_in", all=True).report["runs"]
    assert copies == []


@pytest.mark.skipif(sys.platform == "win32", reason="a colon in a file name is POSIX's")
def test_an_outside_file_named_like_scope_colon_path_is_read(s, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "raw:x.csv").write_bytes(b"id\n7\n")
    put(s, "x.csv", "id\n1\n")  # the scope's file of that name is not the one read
    res = ok(s.dispatch("files.fetch_all", outside="raw:x.csv"))
    assert res.value.column("id").to_pylist() == [7]
    assert res.report["inputs"][0]["outside"] == "raw:x.csv"


@pytest.mark.parametrize(
    ("winerror", "code"),
    [(32, "RESOURCE_BUSY"), (None, "SOURCE_NOT_READABLE")],  # held open; not the user's to read
)
def test_an_outside_file_that_cannot_be_read_says_why(s, tmp_path, monkeypatch, winerror, code):
    """On Windows a CSV open in Excel is held with no sharing, the commonest outside read
    that fails: main's copy says so (RESOURCE_BUSY, naming Excel), as it says a file the user
    may not read is SOURCE_NOT_READABLE, never a bug in debox."""
    import builtins
    import errno

    source = tmp_path / "held.csv"
    source.write_bytes(b"id\n1\n")

    def op(p, mode="r", *a, **k):  # how storage.copy_in's open of the source fails
        if Path(p) == source and "r" in mode:
            exc = PermissionError(errno.EACCES, "Permission denied")
            if winerror is not None:
                exc.winerror = winerror
            raise exc
        return builtins.open(p, mode, *a, **k)

    monkeypatch.setattr("debox.storage.copying.open", op, raising=False)
    e = error(s.dispatch("files.fetch_all", outside=str(source)))
    assert e.code == code and str(source) in e.message
    assert "Excel" in e.hint if code == "RESOURCE_BUSY" else "readable to you" in e.hint
    assert temp_files("held.csv") == []


def test_outside_place_is_checked_before_its_format(s, tmp_path):
    (tmp_path / "drop").mkdir()
    for res in (
        s.dispatch("files.fetch_all", outside=str(tmp_path / "drop")),
        explain(s, outside=str(tmp_path / "drop")),
    ):
        assert error(res).code == "OUTSIDE_NOT_A_FILE"
    (tmp_path / "export").write_bytes(b"id\n1\n")
    e = error(s.dispatch("files.fetch_all", outside=str(tmp_path / "export")))
    assert e.code == "FORMAT_REQUIRED" and "format='csv'" in e.hint
    res = ok(s.dispatch("files.fetch_all", outside=str(tmp_path / "export"), format="csv"))
    assert res.value.num_rows == 1
