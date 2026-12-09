"""Excel workbooks (the old reader's tests, ported whole): types, epochs, uncached formulas,
merged cells, sheets and ranges; then the plan's feature, patterns, and errors that name the
file, the sheet, the row and the column, never a cell's value."""

from __future__ import annotations

import json
import warnings
import zipfile
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import openpyxl
import pyarrow as pa
import pytest
from openpyxl.utils.datetime import CALENDAR_MAC_1904
from plugins.files.tests.files_helpers import error, explain, fetch, folder, never_shown, ok, put

from debox.core.errors import ErrorCategory
from debox_files.types.excel import reader as excel_reader

LOL = (
    '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "hunter2">'
    '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
)


def book(s, name, rows, *, title="Data", epoch_1904=False, extra=None) -> Path:
    """A workbook at `name` in `raw`, its first sheet `title` holding `rows`."""
    wb = openpyxl.Workbook()
    if epoch_1904:
        wb.epoch = CALENDAR_MAC_1904
    ws = wb.active
    ws.title = title
    for row in rows:
        ws.append(row)
    if extra:
        extra(wb, ws)
    path = folder(s).joinpath(*name.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def rewrite(path: Path, member: str, change) -> None:
    """The workbook at `path` with one of its XML parts changed, as a tool might write it."""
    with zipfile.ZipFile(path) as z:
        parts = [(info, z.read(info)) for info in z.infolist()]
    with zipfile.ZipFile(path, "w") as z:
        for info, data in parts:
            z.writestr(info, change(data.decode()).encode() if info.filename == member else data)


# -- the old reader's tests ---------------------------------------------------------------


def test_types_and_leading_zeros(s):
    book(
        s,
        "a.xlsx",
        [
            ["code", "qty", "price", "day", "at", "ok", "mixed"],
            ["001", 1, 1.5, datetime(2026, 1, 2), datetime(2026, 1, 2, 9, 30), True, "x"],
            ["002", 2, 2, datetime(2026, 1, 3), datetime(2026, 1, 3, 10, 0), False, 5],
        ],
    )
    res = ok(fetch(s, "a.xlsx"))
    table = res.value
    types = {f.name: str(f.type) for f in table.schema}
    assert types == {
        "code": "string",
        "qty": "int64",
        "price": "double",
        "day": "date32[day]",
        "at": "timestamp[us]",
        "ok": "bool",
        "mixed": "string",
    }
    assert table.column("code").to_pylist() == ["001", "002"]
    assert table.column("day").to_pylist() == [date(2026, 1, 2), date(2026, 1, 3)]
    assert table.column("mixed").to_pylist() == ["x", "5"]
    (widened,) = res.warnings
    assert widened.code == "EXCEL_TYPE_WIDENED" and "`mixed`" in widened.message
    assert res.report["format"] == "xlsx"


def test_types_sets_a_column_s_type_as_for_csv(s, monkeypatch):
    """A mixed column is text by default; `types` reads it as the type named, each cell's
    value cast as CSV's text is (an amount typed as text in one cell, a number in the next);
    a cell that does not fit is EXCEL_CAST_FAILED naming its row, never its value. The hints
    of EXCEL_TYPE_WIDENED and SCHEMA_DRIFT name `types`."""
    rows = [["id", "amount"], [1, "12.50"], [2, 3], [3, 4.25], [4, None]]
    book(s, "m.xlsx", rows)
    res = ok(fetch(s, "m.xlsx"))
    assert res.value.column("amount").to_pylist() == ["12.50", "3", "4.25", None]
    (widened,) = res.warnings
    assert widened.code == "EXCEL_TYPE_WIDENED"
    assert widened.hint.startswith("Set its type with excel={'types': {'amount': '...'}}")
    typed = {"types": {"amount": "decimal128(38, 2)", "id": "string"}}
    res = ok(fetch(s, "m.xlsx", excel=typed))
    assert res.value.schema.field("amount").type == pa.decimal128(38, 2)
    assert res.value.column("amount").to_pylist() == [
        Decimal("12.50"),
        Decimal("3.00"),
        Decimal("4.25"),
        None,
    ]
    assert res.value.column("id").to_pylist() == ["1", "2", "3", "4"]
    assert res.warnings == ()  # a column `types` sets is never widened
    book(s, "c.xlsx", [["amount"], [1.5], ["hunter2"]])
    res = fetch(s, "c.xlsx", excel={"types": {"amount": "decimal128(38, 2)"}})
    e = error(res)
    assert e.code == "EXCEL_CAST_FAILED"
    assert e.message == (
        "c.xlsx, column `amount` as decimal128(38, 2): sheet Data, row 3 holds a value that is "
        "not one"
    )
    never_shown(s, res, "hunter2")
    e = error(fetch(s, "c.xlsx", excel={"types": {"amont": "int64"}}))
    assert (e.code, e.hint) == ("COLUMN_NOT_FOUND", "Did you mean `amount`? The file has 1 column.")
    monkeypatch.setattr(excel_reader, "SAMPLE", 1)
    e = error(fetch(s, "c.xlsx"))
    assert e.code == "SCHEMA_DRIFT" and "excel={'types': {'amount': 'string'}}" in e.hint


def test_1904_epoch(s):
    book(s, "mac.xlsx", [["day"], [datetime(2026, 12, 5)]], epoch_1904=True)
    table = ok(fetch(s, "mac.xlsx")).value
    assert table.column("day").to_pylist() == [date(2026, 12, 5)]


def test_uncached_formula_is_an_error_not_an_empty_cell(s):
    book(s, "f.xlsx", [["a", "b"], [1, "=A2*2"]])
    e = error(fetch(s, "f.xlsx"))
    assert (e.code, e.category) == ("FORMULA_NOT_CACHED", ErrorCategory.INVALID_INPUT)
    assert "B2" in e.message and "f.xlsx" in e.message


def test_a_text_formula_saved_as_empty_is_a_value(s):
    """Excel saves `=IF(A2>0,"","x")` as `t="str"` with an empty `<v>`: calculated, not
    missing (the old reader took it for an uncached formula)."""
    path = book(s, "e.xlsx", [["a", "b"], [1, "placeholder"]])
    cell = '<c r="B2" t="inlineStr"><is><t>placeholder</t></is></c>'
    saved = '<c r="B2" t="str"><f>IF(A2&gt;0,"","x")</f><v></v></c>'
    rewrite(path, "xl/worksheets/sheet1.xml", lambda text: text.replace(cell, saved))
    assert ok(fetch(s, "e.xlsx")).value.to_pylist() == [{"a": 1, "b": None}]  # an empty cell


def test_merged_cells_take_the_top_left_value(s):
    book(
        s,
        "m.xlsx",
        [["region", "n"], ["North", 1], [None, 2]],
        extra=lambda wb, ws: ws.merge_cells("A2:A3"),
    )
    res = ok(fetch(s, "m.xlsx"))
    assert res.value.column("region").to_pylist() == ["North", "North"]
    assert [w.code for w in res.warnings] == ["EXCEL_MERGED_CELLS"]


def test_sheets_ranges_and_skips(s):
    def second(wb, ws):
        other = wb.create_sheet("Report")
        other.append(["title row"])
        other.append([None, "id", "name"])
        other.append([None, 1, "a"])
        other.append([None, 2, "b"])
        other.append([None, 3, "c"])

    book(s, "s.xlsm", [["x"], [1]], extra=second)
    table = ok(fetch(s, "s.xlsm", excel={"sheet": "Report", "range": "B2:C5", "skip_rows": 1}))
    assert table.value.to_pylist() == [{"id": 2, "name": "b"}, {"id": 3, "name": "c"}]
    res = ok(fetch(s, "s.xlsm", excel={"sheet": 1, "header_row": 2}))
    assert res.value.column_names == ["column_1", "id", "name"]
    assert [w.code for w in res.warnings] == ["COLUMNS_RENAMED"]
    e = error(fetch(s, "s.xlsm", excel={"sheet": "Nope"}))
    assert e.code == "SHEET_NOT_FOUND" and "Data, Report" in e.hint


def test_xls_is_refused_with_a_hint(s):
    put(s, "old.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 not really")
    for res in (fetch(s, "old.xls"), explain(s, scope="raw", name="old.xls")):
        e = error(res)
        assert (e.code, e.category) == ("XLS_NOT_SUPPORTED", ErrorCategory.UNSUPPORTED)
        assert "save it as .xlsx" in e.hint
    # named .xlsx, or read with format=, the file's first bytes still tell
    put(s, "old2.xlsx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 not really")
    assert error(fetch(s, "old2.xlsx")).code == "XLS_NOT_SUPPORTED"


# -- the plan, sheets, patterns ----------------------------------------------------------


def test_xlsx_plans_excel_feature(s, tmp_path):
    book(s, "in/b.xlsx", [["id"], [1]])
    for params in (
        {"scope": "raw", "dir": "in", "name": "b.xlsx"},
        {"scope": "raw", "dir": "in", "name": "*.xlsx"},
        {"outside": str(tmp_path / "drop.xlsm")},  # explain never checks it exists
    ):
        report = ok(explain(s, **params)).report
        assert report["features"] == ["files", "files[excel]"], params
    put(s, "in/a.csv", "id\n1\n")
    assert ok(explain(s, scope="raw", dir="in", name="a.csv")).report["features"] == ["files"]


def test_excel_sheet_not_found_suggests_names(s):
    def second(wb, ws):
        wb.create_sheet("Report").append(["id"])

    book(s, "b.xlsx", [["hunter2"]], extra=second)
    res = fetch(s, "b.xlsx", excel={"sheet": "Reprt"})
    e = error(res)
    assert e.code == "SHEET_NOT_FOUND" and "b.xlsx" in e.message
    assert "Did you mean `Report`?" in e.hint and "Data, Report" in e.hint
    never_shown(s, res, "hunter2")
    e = error(fetch(s, "b.xlsx", excel={"sheet": 2}))
    assert e.code == "SHEET_NOT_FOUND" and "0 to 1" in e.message and "Data, Report" in e.hint


def test_times_and_durations_are_typed(s):
    """The old reader read a column of times as text, warning they were mixed."""
    book(s, "t.xlsx", [["at", "took"], [time(9, 30), timedelta(hours=26)]])
    table = ok(fetch(s, "t.xlsx")).value
    assert table.schema.field("at").type == pa.time64("us")
    assert table.schema.field("took").type == pa.duration("us")
    assert table.to_pylist() == [{"at": time(9, 30), "took": timedelta(hours=26)}]


def test_a_pattern_reads_every_workbook_in_the_first_one_s_columns(s):
    book(s, "in/a_1.xlsx", [["id", "name"], [1, "a"]])
    book(s, "in/a_2.xlsx", [["name", "id"], ["b", 2]])
    res = ok(fetch(s, "in/a_*.xlsx", add_file_column="_file"))
    assert res.value.to_pylist() == [
        {"id": 1, "name": "a", "_file": "in/a_1.xlsx"},
        {"id": 2, "name": "b", "_file": "in/a_2.xlsx"},
    ]
    book(s, "in/a_3.xlsx", [["id", "label"], [3, "hunter2"]])
    res = fetch(s, "in/a_*.xlsx")
    e = error(res)
    assert e.code == "SCHEMA_MISMATCH" and "in/a_3.xlsx" in e.message and "`label`" in e.message
    never_shown(s, res, "hunter2")


def test_an_empty_header_row_and_no_data(s):
    book(s, "h.xlsx", [["id", "name"]])
    table = ok(fetch(s, "h.xlsx")).value
    assert (table.num_rows, table.column_names) == (0, ["id", "name"])
    e = error(fetch(s, "h.xlsx", excel={"header_row": 5}))
    assert e.code == "EMPTY_SHEET" and "row 5" in e.message


def test_cells_right_of_the_header_are_left_out_with_a_warning(s):
    book(s, "w.xlsx", [["id", "name"], [1, "a", "hunter2"], [2, "b"]])
    res = ok(fetch(s, "w.xlsx"))
    assert res.value.column_names == ["id", "name"]
    (left,) = res.warnings
    assert left.code == "EXCEL_CELLS_IGNORED" and "row 2" in left.message
    assert "column C" in left.message and "range" in left.hint
    never_shown(s, res, "hunter2")


def test_an_outside_workbook_is_read(s, tmp_path):
    wb = openpyxl.Workbook()
    wb.active.append(["id"])
    wb.active.append([7])
    wb.save(tmp_path / "drop.xlsx")
    res = ok(s.dispatch("files.fetch_all", outside=str(tmp_path / "drop.xlsx")))
    assert res.value.to_pylist() == [{"id": 7}]


# -- errors that never show a cell --------------------------------------------------------


def test_a_value_unlike_the_sample_is_drift_naming_the_row(s, monkeypatch):
    monkeypatch.setattr(excel_reader, "SAMPLE", 2)
    book(s, "d.xlsx", [["n", "day"], [1, datetime(2026, 1, 1)], [2, None], ["hunter2", None]])
    res = fetch(s, "d.xlsx")
    e = error(res)
    assert e.code == "SCHEMA_DRIFT" and "row 4" in e.message and "`n`" in e.message
    assert "sheet Data" in e.message and "d.xlsx" in e.message
    never_shown(s, res, "hunter2")
    # a date read from the sample as a day never loses a later time of day
    days = [[datetime(2026, 1, 1)], [datetime(2026, 1, 2)], [datetime(2026, 1, 3, 9, 30)]]
    book(s, "t.xlsx", [["day"], *days])
    e = error(fetch(s, "t.xlsx"))
    assert e.code == "SCHEMA_DRIFT" and "row 4" in e.message and "`day`" in e.message


def test_an_unreadable_workbook_names_the_file_never_its_content(s):
    put(s, "broken.xlsx", "id,secret\n1,hunter2\n")
    res = fetch(s, "broken.xlsx")
    e = error(res)
    assert e.code == "EXCEL_UNREADABLE" and "broken.xlsx" in e.message
    never_shown(s, res, "hunter2")


@pytest.mark.parametrize("member", ["xl/worksheets/sheet1.xml", "xl/workbook.xml"])
def test_entity_expansion_in_a_workbook_is_refused(s, member):
    path = book(s, "lol.xlsx", [["id"], [1]])
    rewrite(path, member, lambda text: LOL + text.split("?>", 1)[-1])
    res = fetch(s, "lol.xlsx")
    e = error(res)
    assert (e.code, e.category) == ("XML_UNSAFE", ErrorCategory.INVALID_INPUT)
    assert "lol.xlsx" in e.message and "Excel or LibreOffice" in e.hint
    never_shown(s, res, "hunter2", "lolz")


def test_excel_options_pass_as_json(s, cli):
    """The README's form: --excel '{...}'."""
    book(s, "in/sales.xlsx", [["skip"], [], [None, "id", "n"], [None, 1, "a"]], title="Q1")
    options = {"sheet": "q1", "range": "B3:C500"}
    code, out, err = cli(
        "files", "fetch-all", "raw", "in/sales.xlsx", "--excel", json.dumps(options), "--json"
    )
    assert code == 0, err
    assert json.loads(out)["report"]["options"] == options


def test_a_broken_deflate_stream_is_unreadable(s, monkeypatch):
    """A sheet whose zipped bytes are damaged (zlib's error), or end before their stream does
    (EOFError), is EXCEL_UNREADABLE, as any other damage."""
    path = book(s, "z.xlsx", [["id", "secret"], *[[i, f"hunter2 {i}"] for i in range(50)]])
    data = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as z:
        at = z.getinfo("xl/worksheets/sheet1.xml").header_offset
    name, extra = (int.from_bytes(data[at + n : at + n + 2], "little") for n in (26, 28))
    data[at + 30 + name + extra] = 0xFF  # the first deflate block: a type that does not exist
    path.write_bytes(bytes(data))
    res = fetch(s, "z.xlsx")
    e = error(res)
    assert e.code == "EXCEL_UNREADABLE" and "z.xlsx" in e.message and "(zlib.error)" in e.message
    never_shown(s, res, "hunter2")

    def ended(*args, **kwargs):
        raise EOFError("Compressed file ended before the end-of-stream marker was reached")

    book(s, "e.xlsx", [["id"], [1]])
    monkeypatch.setattr(openpyxl, "load_workbook", ended)
    assert error(fetch(s, "e.xlsx")).code == "EXCEL_UNREADABLE"


def test_openpyxl_s_warnings_never_show_a_value(s, capfd):
    """openpyxl warns with a cell's value in the text (a date serial out of range), and a
    runtime's stderr reaches a notebook: its warnings are caught, and that one becomes an
    EXCEL_DATE_OUT_OF_RANGE warning naming the sheet and the cell."""

    def as_dates(wb, ws):
        ws["B2"].number_format = ws["B3"].number_format = "yyyy-mm-dd"

    book(s, "d.xlsx", [["id", "when"], [1, date(2026, 1, 2)], [2, 987654321987]], extra=as_dates)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = ok(fetch(s, "d.xlsx"))
    assert [str(w.message) for w in caught if "987654321987" in str(w.message)] == []
    assert "987654321987" not in capfd.readouterr().err
    (out_of_range,) = [w for w in res.warnings if w.code == "EXCEL_DATE_OUT_OF_RANGE"]
    assert "d.xlsx, sheet Data" in out_of_range.message and "B3" in out_of_range.message
    never_shown(s, res, "987654321987")
