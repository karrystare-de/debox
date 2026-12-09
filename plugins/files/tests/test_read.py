"""Reading a file in a scope: the fetch verbs, the level of the rows, the columns picked and
the file column, and the refusals made while planning (a lake's files, a missing file)."""

from __future__ import annotations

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

from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch.files import FileFormat
from debox_files import sources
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
    """Every format FileSource names is read here, by a reader under types/; a format added to
    FileFormat without one is FORMAT_NOT_SUPPORTED while planning, not a crash in a runtime."""
    assert set(sources.READABLE) == set(get_args(FileFormat)) == set(READERS)
    with pytest.raises(DeboxError) as e:
        sources.readable("zip")
    assert e.value.code == "FORMAT_NOT_SUPPORTED"
    assert e.value.category == ErrorCategory.UNSUPPORTED


def test_unreadable_parquet_names_the_file_never_its_content(s):
    put(s, "broken.parquet", "id,secret\n1,hunter2\n")
    res = fetch(s, "broken.parquet")
    e = error(res)
    assert e.code == "PARQUET_UNREADABLE"
    assert "broken.parquet" in e.message
    never_shown(s, res, "hunter2")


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
