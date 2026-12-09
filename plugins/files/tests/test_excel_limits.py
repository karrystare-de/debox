"""Workbooks that would cost far more memory than their size: a part that expands far more
than a spreadsheet does, more bytes unpacked or more shared strings than the config allows,
and a row wider than Excel's last column. Each is refused before openpyxl reads what it
would hold, never naming a cell's value."""

from __future__ import annotations

import contextlib
import zipfile
from pathlib import Path

import openpyxl
import pytest
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from plugins.files.tests.files_helpers import error, fetch, never_shown, ok
from plugins.files.tests.test_excel import book, rewrite

import debox_files
from debox.core.errors import ErrorCategory
from debox.testing import inline_session
from debox_files.configs import FilesConfig

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SHARED = "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"


def test_the_limits_default_to_10_gib_unpacked_and_512_mib_of_shared_strings():
    config = FilesConfig()
    assert (config.max_unpack_bytes, config.max_shared_strings_bytes) == (10 * 2**30, 512 * 2**20)


@contextlib.contextmanager
def capped(**limits: int):
    """A session whose files module has these limits."""
    with inline_session(modules=(debox_files.MODULE,), files=FilesConfig(**limits)) as s:
        ok(s.dispatch("storage.create", scope="raw"))
        yield s


def shared(path: Path, strings: str, part: str = "xl/sharedStrings.xml") -> Path:
    """The workbook at `path` with B2 shared string 0 and `strings` (the <si> items) as its
    shared strings, at `part` as its [Content_Types].xml names it."""
    override = f'<Override PartName="/{part}" ContentType="{SHARED}"/>'
    rewrite(path, "[Content_Types].xml", lambda t: t.replace("</Types>", override + "</Types>"))
    rewrite(
        path,
        "xl/worksheets/sheet1.xml",
        lambda t: t.replace(
            '<c r="B2" t="inlineStr"><is><t>placeholder</t></is></c>',
            '<c r="B2" t="s"><v>0</v></c>',
        ),
    )
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as z:
        z.writestr(part, f'<sst xmlns="{MAIN}">{strings}</sst>')
    return path


def refused_before_loading(monkeypatch) -> None:
    """openpyxl never opens the workbook: the refusal comes first."""

    def load(*args, **kwargs):
        raise AssertionError("the workbook was loaded")

    monkeypatch.setattr(openpyxl, "load_workbook", load)


def test_shared_strings_are_read_at_any_part_the_workbook_names(s):
    """The workbooks the tests below refuse are real ones: with the default limits they read."""
    for name, part in (("a.xlsx", "xl/sharedStrings.xml"), ("b.xlsx", "xl/strings/other.xml")):
        shared(book(s, name, [["id", "name"], [1, "placeholder"]]), "<si><t>abc</t></si>", part)
        assert ok(fetch(s, name)).value.to_pylist() == [{"id": 1, "name": "abc"}], part


def test_a_part_that_expands_far_more_than_a_spreadsheet_is_refused(s, monkeypatch):
    path = book(s, "bomb.xlsx", [["id", "name"], [1, "placeholder"]])
    shared(path, "<si><t>hunter2</t></si>" * 200_000)  # 4.6 MiB of text, a few KiB zipped
    refused_before_loading(monkeypatch)
    res = fetch(s, "bomb.xlsx")
    e = error(res)
    assert (e.code, e.category) == ("WORKBOOK_UNSAFE", ErrorCategory.INVALID_INPUT)
    assert "bomb.xlsx" in e.message and "xl/sharedStrings.xml" in e.message
    assert e.hint == (
        "The workbook expands far more than a spreadsheet does. Open and save it again in "
        "Excel, or export the sheet as CSV."
    )
    never_shown(s, res, "hunter2")


def test_content_types_past_16_mib_are_refused_before_they_are_read(s, monkeypatch):
    """[Content_Types].xml is parsed whole to find the shared strings, so a declared size
    past what any workbook needs is WORKBOOK_UNSAFE before a byte of it is read (the cap
    patched: a real one would need a 16 MiB part)."""
    from debox_files.types.excel import package

    assert package.MAX_CONTENT_TYPES == 16 * 2**20
    path = book(s, "types.xlsx", [["id"], [1]])
    with zipfile.ZipFile(path) as z:
        size = z.getinfo("[Content_Types].xml").file_size
    monkeypatch.setattr(package, "MAX_CONTENT_TYPES", size - 1)
    refused_before_loading(monkeypatch)
    read = []
    real_read = zipfile.ZipFile.read
    monkeypatch.setattr(
        zipfile.ZipFile, "read", lambda z, name, *a: read.append(name) or real_read(z, name, *a)
    )
    e = error(fetch(s, "types.xlsx"))
    assert (e.code, e.category) == ("WORKBOOK_UNSAFE", ErrorCategory.INVALID_INPUT)
    assert e.message == (
        f"types.xlsx: its part [Content_Types].xml unpacks to {size} B, more than the "
        f"{size - 1} B a workbook's content types need"
    )
    assert "[Content_Types].xml" not in read
    monkeypatch.setattr(package, "MAX_CONTENT_TYPES", size)
    assert error(fetch(s, "types.xlsx")).code != "WORKBOOK_UNSAFE"  # load_workbook is patched


def test_a_workbook_that_unpacks_past_the_limit_is_too_large(monkeypatch):
    with capped(max_unpack_bytes=2_000) as s:
        book(s, "big.xlsx", [["id", "secret"], [1, "hunter2"]])
        refused_before_loading(monkeypatch)
        res = fetch(s, "big.xlsx")
        e = error(res)
        assert (e.code, e.category) == ("WORKBOOK_TOO_LARGE", ErrorCategory.INVALID_INPUT)
        assert "big.xlsx" in e.message and "max_unpack_bytes" in e.message
        assert "max_unpack_bytes" in e.hint and "CSV" in e.hint
        never_shown(s, res, "hunter2")


@pytest.mark.parametrize("part", ["xl/sharedStrings.xml", "xl/strings/other.xml"])
def test_shared_strings_past_the_limit_are_too_large(monkeypatch, part):
    """Wherever the workbook keeps them: openpyxl holds them in memory whole."""
    with capped(max_shared_strings_bytes=1_000) as s:
        path = book(s, "ss.xlsx", [["id", "name"], [1, "placeholder"]])
        shared(path, "".join(f"<si><t>hunter2 {i}</t></si>" for i in range(100)), part)
        refused_before_loading(monkeypatch)
        res = fetch(s, "ss.xlsx")
        e = error(res)
        assert (e.code, e.category) == ("WORKBOOK_TOO_LARGE", ErrorCategory.INVALID_INPUT)
        assert part in e.message and "max_shared_strings_bytes" in e.message
        assert "max_shared_strings_bytes" in e.hint and "CSV" in e.hint
        never_shown(s, res, "hunter2")


def test_a_row_wider_than_excel_s_last_column_is_refused(s, monkeypatch):
    """Counted as the sheet's XML streams, before openpyxl makes the row a tuple; it holds
    for a part stored without compression, which no ratio catches."""
    path = book(s, "wide.xlsx", [["id", "name"], [1, "a"]])
    cells = "<c/>" * 16_384 + '<c t="inlineStr"><is><t>hunter2</t></is></c>'
    rewrite(
        path,
        "xl/worksheets/sheet1.xml",
        lambda t: t.replace("</sheetData>", f'<row r="3">{cells}</row></sheetData>'),
    )

    def rows(*args, **kwargs):
        raise AssertionError("the sheet's rows were read")

    monkeypatch.setattr(ReadOnlyWorksheet, "iter_rows", rows)
    res = fetch(s, "wide.xlsx")
    e = error(res)
    assert (e.code, e.category) == ("EXCEL_ROW_TOO_WIDE", ErrorCategory.INVALID_INPUT)
    assert "wide.xlsx" in e.message and "sheet Data" in e.message and "row 3" in e.message
    never_shown(s, res, "hunter2")


def test_a_row_as_wide_as_excel_allows_is_read(s):
    path = book(s, "xfd.xlsx", [["id", "name"], [1, "a"]])
    rewrite(
        path,
        "xl/worksheets/sheet1.xml",
        lambda t: t.replace("</sheetData>", '<row r="3">' + "<c/>" * 16_384 + "</row></sheetData>"),
    )
    assert ok(fetch(s, "xfd.xlsx")).value.to_pylist() == [{"id": 1, "name": "a"}]
