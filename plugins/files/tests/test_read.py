"""Reading a file in a scope: the fetch verbs, the level of the rows, the columns picked and
the file column, and the refusals made while planning (a lake's files, a missing file)."""

from __future__ import annotations

import decimal
import sys
from pathlib import Path
from typing import get_args

import pyarrow as pa
import pytest
from plugins.files.tests.files_helpers import (
    error,
    explain,
    fetch,
    never_shown,
    ok,
    put,
    put_parquet,
)

from debox.core.errors import ErrorCategory
from debox.dispatch.files import FileFormat
from debox_files.handlers import READERS, Read
from debox_files.params import SourceParams

ORDERS = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "note": ["a", "b", "c"]})


def test_fetch_all_reads_a_parquet_file_in_a_folder(s):
    path = put_parquet(s, "2026/orders.parquet", ORDERS)
    res = ok(fetch(s, "2026/orders.parquet"))
    assert res.value.equals(ORDERS)
    assert res.report["format"] == "parquet"
    assert res.report["inputs"] == [{"path": "2026/orders.parquet", "bytes": path.stat().st_size}]
    assert res.metrics["rows"] == 3
    assert res.classification == "internal"


def test_fetch_one_and_fetch_many(s):
    put_parquet(s, "orders.parquet", ORDERS)
    one = ok(fetch(s, "orders.parquet", verb="fetch_one"))
    assert one.value.to_pylist() == [{"id": 1, "note": "a"}]
    cur = ok(fetch(s, "orders.parquet", verb="fetch_many", size=2))
    assert cur.value.num_rows == 2 and cur.report["done"] is False
    last = ok(s.dispatcher.next_batch(cur.run_id))
    assert last.value.to_pylist() == [{"id": 3, "note": "c"}]


def test_rows_take_the_level_of_a_child_scope_under_the_folder_read(s):
    ok(s.dispatch("storage.create", scope="raw/hr", classification="restricted"))
    put_parquet(s, "hr/pay.parquet", ORDERS)
    res = ok(fetch(s, "hr/pay.parquet"))
    assert res.classification == "restricted"


def test_a_lake_s_files_are_refused_while_planning(s):
    ok(s.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    put_parquet(s, "orders/part-0.parquet", ORDERS, scope="lakes/sales")
    res = fetch(s, "orders/part-0.parquet", scope="lakes/sales")
    e = error(res)
    assert e.code == "LAKE_FILES_REFUSED"
    assert "dataset fetch-all" in e.hint
    planned = explain(s, scope="lakes/sales", dir="orders", name="part-0.parquet")
    assert error(planned).code == "LAKE_FILES_REFUSED"


def test_missing_file_suggests_close_names(s):
    put_parquet(s, "orders.parquet", ORDERS)
    e = error(fetch(s, "ordrs.parquet"))
    assert e.code == "FILE_NOT_FOUND"
    assert "`orders.parquet`" in e.hint
    assert "debox storage search --scope raw" in e.hint
    # the plan finds it: explain fails the same way, before a runtime starts
    assert error(explain(s, scope="raw", name="ordrs.parquet")).code == "FILE_NOT_FOUND"


def test_a_folder_is_not_a_file(s):
    put_parquet(s, "2026/orders.parquet", ORDERS)
    e = error(fetch(s, "2026", format="parquet"))
    assert e.code == "NOT_A_FILE"
    assert "name='*.csv'" in e.hint


def test_every_file_format_has_a_reader():
    """Every format FileSource names is read here, by a reader under types/, so the plugin
    never meets a format it cannot read: a format added to FileFormat fails this test until
    it has a reader."""
    assert set(get_args(FileFormat)) == set(READERS)


def test_unreadable_parquet_names_the_file_never_its_content(s):
    put(s, "broken.parquet", "id,secret\n1,hunter2\n")
    res = fetch(s, "broken.parquet")
    e = error(res)
    assert e.code == "PARQUET_UNREADABLE"
    assert "broken.parquet" in e.message
    never_shown(s, res, "hunter2")


CLOSE_IT = "Close the program that has it open (Excel holds a file it shows), then read it again."
READ_IT = "Make the file readable to you, then read it again."


def cannot_open(monkeypatch, name: str, winerror: int | None) -> None:
    """Opening the file `name` fails: with `winerror` 32 as Windows says of a file another
    program holds open, or with errno 13 alone as a file the user may not read. The readers
    open through Path.open (and read_bytes), and Parquet through pyarrow."""
    import errno
    import pathlib

    import pyarrow.parquet as pq

    def refuse():
        exc = PermissionError(errno.EACCES, "Permission denied")
        if winerror is not None:
            exc.winerror = winerror
        raise exc

    real_open, real_parquet = pathlib.Path.open, pq.ParquetFile

    def open_(self, *args, **kw):
        if self.name == name:
            refuse()
        return real_open(self, *args, **kw)

    def parquet(source, *args, **kw):
        if pathlib.Path(source).name == name:
            refuse()
        return real_parquet(source, *args, **kw)

    monkeypatch.setattr(pathlib.Path, "open", open_)
    monkeypatch.setattr(pq, "ParquetFile", parquet)


@pytest.mark.parametrize(
    ("name", "code", "options"),
    [
        ("a.csv", "CSV_UNREADABLE", {}),
        ("a.json", "JSON_UNREADABLE", {}),
        ("a.jsonl", "JSON_UNREADABLE", {}),
        ("a.parquet", "PARQUET_UNREADABLE", {}),
        ("a.xlsx", "EXCEL_UNREADABLE", {}),
        ("a.xml", "XML_UNREADABLE", {"xml": {"records": "r/o"}}),
    ],
    ids=["csv", "json", "jsonl", "parquet", "excel", "xml"],
)
@pytest.mark.parametrize(
    ("winerror", "hint", "category"),
    [(32, CLOSE_IT, ErrorCategory.RESOURCE), (None, READ_IT, ErrorCategory.PERMISSION)],
    ids=["held-open", "not-readable"],
)
def test_a_file_that_cannot_be_opened_says_why_in_every_reader(
    s, monkeypatch, name, code, options, winerror, hint, category
):
    """Every reader names a file it can't open alike: its code, the file, and a hint for a
    file another program holds open (Excel's) or one the user may not read, not the hint
    about a broken file in another format."""
    put(s, f"in/{name}", "id\n1\n")
    cannot_open(monkeypatch, name, winerror)
    e = error(fetch(s, f"in/{name}", **options))
    assert (e.code, e.category, e.hint) == (code, category, hint)
    assert e.message == f"in/{name} could not be read (PermissionError)"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' sharing modes")
def test_a_file_held_open_for_real_says_to_close_the_program(s):
    """Held with no sharing, as Excel holds a file it shows: Python's open() says errno 13
    alone, and the reader still tells it from a permission."""
    import _winapi

    path = put(s, "in/held.json", '[{"id": 1}]')
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        e = error(fetch(s, "in/held.json"))
    finally:
        _winapi.CloseHandle(handle)
    assert (e.code, e.category, e.hint) == ("JSON_UNREADABLE", ErrorCategory.RESOURCE, CLOSE_IT)


def test_columns_pick_and_order_the_columns(s):
    put_parquet(s, "orders.parquet", ORDERS)
    res = ok(fetch(s, "orders.parquet", columns=("note", "id")))
    assert res.value.column_names == ["note", "id"]


def test_columns_typo_suggests_name(s):
    put_parquet(s, "orders.parquet", pa.table({"id": [1], "amount": ["hunter2"]}))
    res = fetch(s, "orders.parquet", columns=("id", "amout"))
    e = error(res)
    assert e.code == "COLUMN_NOT_FOUND"
    assert "`amount`" in e.hint
    never_shown(s, res, "hunter2")


@pytest.mark.parametrize(
    ("columns", "code"),
    [((), "INVALID_PARAMS"), (("id", "id"), "INVALID_PARAMS"), (("",), "INVALID_PARAMS")],
)
def test_columns_that_name_nothing_are_refused(s, columns, code):
    put_parquet(s, "orders.parquet", ORDERS)
    assert error(fetch(s, "orders.parquet", columns=columns)).code == code


def test_file_column_names_each_row_s_file(s):
    put_parquet(s, "2026/orders.parquet", ORDERS)
    res = ok(fetch(s, "2026/orders.parquet", add_file_column="_file"))
    assert res.value.column_names == ["id", "note", "_file"]
    assert res.value.column("_file").to_pylist() == ["2026/orders.parquet"] * 3
    assert res.value.schema.field("_file").type == pa.string()


def test_file_column_that_clashes_with_the_data_is_refused(s):
    put_parquet(s, "orders.parquet", pa.table({"id": [1], "_file": ["hunter2"]}))
    res = fetch(s, "orders.parquet", add_file_column="_file")
    e = error(res)
    assert e.code == "FILE_COLUMN_CLASH"
    never_shown(s, res, "hunter2")
    # picking the other columns leaves no clash
    res = ok(fetch(s, "orders.parquet", columns=("id",), add_file_column="_file"))
    assert res.value.column_names == ["id", "_file"]


def test_empty_parquet_gives_its_columns_and_no_rows(s):
    put_parquet(s, "empty.parquet", ORDERS.slice(0, 0))
    res = ok(fetch(s, "empty.parquet"))
    assert res.value.num_rows == 0
    assert res.value.column_names == ["id", "note"]


def test_fetch_all_writes_to_a_lake_table_at_the_file_s_level(s):
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake", classification="restricted"))
    ok(s.dispatch("storage.create", scope="raw/hr", classification="confidential"))
    put_parquet(s, "hr/pay.parquet", ORDERS)
    res = ok(fetch(s, "hr/pay.parquet", to="sales.pay"))
    assert res.report["written"]["rows"] == 3
    assert res.classification == "confidential"
    back = ok(s.dispatch("dataset.fetch_all", table="sales.pay"))
    assert back.value.sort_by("id").select(["id", "note"]).equals(ORDERS)


def test_a_day_s_file_whose_column_would_lose_its_values_is_refused(s):
    """Monday's amounts are whole (int64), Tuesday's are not (decimal128(38, 1)): appending
    Tuesday's would store 1.5 as 1, so it is SCHEMA_MISMATCH and the table keeps its rows.
    A day of whole numbers after a day of decimals is written: a decimal holds them."""
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
    put(s, "in/mon.csv", "id,amount\n1,5\n")
    put(s, "in/tue.csv", "id,amount\n2,1.5\n")
    ok(fetch(s, "in/mon.csv", to="sales.t"))
    e = error(fetch(s, "in/tue.csv", to="sales.t"))
    assert (e.code, e.category) == ("SCHEMA_MISMATCH", ErrorCategory.INVALID_INPUT)
    assert e.message.endswith("types differ: amount (decimal128(38, 1) for int64)")
    back = ok(s.dispatch("dataset.fetch_all", table="sales.t")).value
    assert back.select(["id", "amount"]).to_pylist() == [{"id": 1, "amount": 5}]

    ok(fetch(s, "in/tue.csv", to="sales.d"))
    ok(fetch(s, "in/mon.csv", to="sales.d"))
    back = ok(s.dispatch("dataset.fetch_all", table="sales.d")).value.sort_by("id")
    assert back.column("amount").to_pylist() == [decimal.Decimal("5.0"), decimal.Decimal("1.5")]


def test_a_pandas_style_parquet_file_loads_into_one_table_every_day(s):
    """pandas writes ns timestamps, uint8 and large strings, which Delta keeps as us, int16
    and string: the second day's file, of the same types, appends with its values kept."""
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
    ns = 1_765_022_400_000_001_000  # a whole microsecond
    day = pa.table(
        {
            "at": pa.array([ns], pa.timestamp("ns")),
            "qty": pa.array([200], pa.uint8()),
            "note": pa.array(["a"], pa.large_string()),
        }
    )
    put_parquet(s, "in/mon.parquet", day)
    put_parquet(s, "in/tue.parquet", day)
    ok(fetch(s, "in/mon.parquet", to="sales.daily"))
    assert ok(fetch(s, "in/tue.parquet", to="sales.daily")).report["written"]["version"] == 1
    back = ok(s.dispatch("dataset.fetch_all", table="sales.daily")).value.select(
        ["at", "qty", "note"]
    )
    assert [str(f.type) for f in back.schema] == ["timestamp[us]", "int16", "string"]
    assert back.column("at").cast(pa.int64()).to_pylist() == [ns // 1000] * 2
    assert back.column("qty").to_pylist() == [200, 200]
    assert back.column("note").to_pylist() == ["a", "a"]


def test_a_day_s_amount_too_large_for_the_table_is_refused_unseen(s):
    """Monday's 1.25 makes decimal128(38, 2); Tuesday's amount has 37 whole digits, which its
    own decimal128(38, 1) holds and the table's column does not: VALUE_DOES_NOT_FIT, by type
    only, and the table keeps Monday's row."""
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
    big = "1234567890123456789012345678901234567"
    put(s, "in/mon.csv", "id,amount\n1,1.25\n")
    put(s, "in/tue.csv", f"id,amount\n2,{big}.5\n")
    ok(fetch(s, "in/mon.csv", to="sales.t"))
    res = fetch(s, "in/tue.csv", to="sales.t")
    e = error(res)
    assert (e.code, e.message) == (
        "VALUE_DOES_NOT_FIT",
        "a value in amount (decimal128(38, 1)) doesn't fit sales.t's decimal128(38, 2) "
        "column; nothing was written",
    )
    assert "its `types` option" in e.hint
    never_shown(s, res, big)
    shown = ok(s.dispatch("dataset.show", table="sales.t")).report
    assert (shown["version"], shown["rows"]) == (0, 1)


def test_a_csv_s_nanoseconds_are_cut_with_a_warning_the_fetch_passes_on(s):
    """Seven fraction digits make the column ns; Delta keeps us, so the write cuts the rest
    and says so, and fetch_all(to=) passes the warning on."""
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
    put(s, "in/at.csv", "id,at\n1,2025-12-06 12:00:00.0000011\n2,2025-12-06 12:00:00.0000020\n")
    res = ok(fetch(s, "in/at.csv", to="sales.at"))
    (w,) = [w for w in res.warnings if w.code == "TIMESTAMP_TRUNCATED"]
    assert w.message == (
        "sales.at keeps timestamps to the microsecond, so the sub-microsecond part was cut "
        "from 1 value of at"
    )
    back = ok(s.dispatch("dataset.fetch_all", table="sales.at")).value.sort_by("id")
    assert [t.microsecond for t in back.column("at").to_pylist()] == [1, 2]


def test_a_contract_sees_a_csv_s_timestamps_as_the_table_keeps_them(s):
    """A day's file reaches the table as a reader, staged once before its contract runs:
    two ns timestamps in one microsecond are staged cut, so a unique rule refuses the
    duplicates the table would hold, and nothing is written."""
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
    put(s, "in/day1.csv", "id,at\n1,2025-12-06 12:00:00.0000010\n")
    ok(fetch(s, "in/day1.csv", to="sales.at"))
    rules = [{"type": "unique", "columns": ["at"]}]
    ok(s.dispatch("dataset.contract", table="sales.at", rules=rules))
    put(s, "in/day2.csv", "id,at\n2,2025-12-06 12:00:00.0000021\n3,2025-12-06 12:00:00.0000022\n")
    assert error(fetch(s, "in/day2.csv", to="sales.at")).code == "CONTRACT_FAILED"
    assert ok(s.dispatch("dataset.show", table="sales.at")).report["rows"] == 1


def test_a_csv_s_time_of_day_is_refused_by_its_type_before_a_table_is_made(s):
    """Delta has no time-of-day type: the column is refused by its type, the same by the
    dry run of its rows and by fetch_all(to=), and no table folder is left."""
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
    put(s, "in/at.csv", "id,at\n1,10:00:00.123456\n")
    csv = {"types": {"at": "time64[us]"}}
    rows = ok(fetch(s, "in/at.csv", csv=csv)).value
    dry = error(s.dispatch("dataset.write", rows, table="sales.at", dry_run=True))
    written = error(fetch(s, "in/at.csv", to="sales.at", csv=csv))
    for e in (dry, written):
        assert (e.code, e.category) == ("TYPE_NOT_IN_DELTA", ErrorCategory.UNSUPPORTED)
        assert e.message == "at is time64[us], which a lake table can't hold"
    lake = ok(s.dispatch("storage.path", scope="work/sales")).report["path"]
    assert not (Path(lake) / "at").exists()


def test_a_file_with_no_records_writes_nothing_to_a_lake_table(s):
    """JSON `[]`, an empty JSON Lines file and XML whose records' parent is empty hold no
    records, so no columns: fetch_all(to=) writes nothing and says so (NO_RECORDS), into a
    new table or an existing one, which keeps its rows whatever the mode."""
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
    put(s, "in/day2.json", "[]")
    put(s, "in/day2.jsonl", "")
    put(s, "in/day2.xml", "<orders/>")
    put(s, "in/p_1.json", "[]")
    put(s, "in/p_2.json", "[]")
    xml = {"xml": {"records": "orders/order"}}
    for name, options in (("day2.json", {}), ("day2.jsonl", {}), ("day2.xml", xml)):
        res = ok(fetch(s, f"in/{name}", to="sales.orders", **options))
        (w,) = res.warnings
        assert (w.code, w.message) == (
            "NO_RECORDS",
            f"in/{name} holds no records: nothing was written to sales.orders",
        )
        assert "records option" in w.hint
        assert res.report["written"]["rows"] == 0 and res.report["written"]["version"] is None
    res = ok(fetch(s, "in/p_*.json", to="sales.orders"))
    assert res.warnings[0].message.startswith("every file in/p_*.json matches holds no records")
    assert error(s.dispatch("dataset.show", table="sales.orders")).code == "TABLE_NOT_FOUND"
    put(s, "in/day1.json", '[{"id": 1, "amount": 2.5}]')
    ok(fetch(s, "in/day1.json", to="sales.orders"))
    written = "in/day2.json holds no records: nothing was written to sales.orders"
    overwrite = "; an overwrite with no records leaves any earlier rows in place"
    for mode, more in (("append", ""), ("overwrite", overwrite)):
        res = ok(fetch(s, "in/day2.json", to="sales.orders", mode=mode))
        assert res.warnings[0].message == written + more
    shown = ok(s.dispatch("dataset.show", table="sales.orders")).report
    assert (shown["version"], shown["rows"]) == (0, 1)


def test_a_stricter_level_the_calling_operation_passes_is_kept():
    """A6: a file in a temp scope is internal, unless the operation reading it (a shortcut
    reading its own download) passes its source's stricter level; so is an outside file."""
    temp = {"path": "x", "scope": "01TEMP", "kind": "temp", "level": "internal"}

    def ask(operation, **params):
        assert (operation, params["scope"]) == ("storage.path", "01TEMP")
        return temp

    for given, expected in (
        (None, "internal"),
        ("public", "internal"),
        ("restricted", "restricted"),
    ):
        params = SourceParams(scope="01TEMP", name="a.csv", classification=given)
        assert Read.planned_classification(params, ask) == expected
        assert Read.classification_origin(params, ask) == "scope:01TEMP"
    outside = SourceParams(outside="/drop/a.csv", classification="confidential")
    assert Read.planned_classification(outside, ask) == "confidential"
    assert Read.classification_origin(outside, ask) == "outside"


def test_a_file_without_an_extension_needs_format(s):
    put(s, "x/export", "id\n1\n")
    e = error(fetch(s, "x/export"))
    assert e.code == "FORMAT_REQUIRED" and "format='csv'" in e.hint
    assert ok(fetch(s, "x/export", format="csv")).value.num_rows == 1


def test_run_history_keeps_the_format_the_input_count_and_the_rows(s):
    put(s, "d/a_1.csv", "id\n1\n")
    put(s, "d/a_2.csv", "id\n2\n")
    res = ok(fetch(s, "d/a_*.csv"))
    assert res.report["input_count"] == 2 and len(res.report["inputs"]) == 2
    kept = ok(s.dispatch("runs.show", run_id=res.run_id)).report["result"]
    assert kept["summary"] == {"format": "csv", "input_count": 2}
    assert kept["metrics"] == {"rows": 2}
