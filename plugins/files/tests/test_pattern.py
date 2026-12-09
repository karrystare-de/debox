"""Reading every file a pattern matches in one folder of a scope: listed in the plan, read in
name order as one table, and written to a lake table with fetch_all(to=)."""

from __future__ import annotations

import os
import sys
from decimal import Decimal

import pyarrow as pa
import pytest
from plugins.files.tests.files_helpers import (
    error,
    explain,
    fetch,
    folder,
    never_shown,
    ok,
    put,
    put_parquet,
)


def test_pattern_reads_in_name_order_with_file_column(s):
    put(s, "in/orders_2.csv", "id,amount\n3,7\n")
    put(s, "in/orders_10.csv", "id,amount\n1,1.5\n2,\n")  # sorted by name: _10 before _2
    put(s, "in/other.csv", "id,amount\n9,9\n")
    res = ok(fetch(s, "in/orders_*.csv", add_file_column="_file"))
    assert res.value.to_pylist() == [
        {"id": 1, "amount": Decimal("1.5"), "_file": "in/orders_10.csv"},
        {"id": 2, "amount": None, "_file": "in/orders_10.csv"},
        {"id": 3, "amount": Decimal("7.0"), "_file": "in/orders_2.csv"},
    ]
    assert [i["path"] for i in res.report["inputs"]] == ["in/orders_10.csv", "in/orders_2.csv"]
    assert res.report["format"] == "csv"


def test_pattern_types_come_from_every_file(s):
    put(s, "a_1.csv", "code\n12\n")
    put(s, "a_2.csv", "code\n007\n")  # a leading zero in the second file keeps the column text
    res = ok(fetch(s, "a_*.csv"))
    assert res.value.column("code").to_pylist() == ["12", "007"]


def test_pattern_reorders_columns_to_the_first_file(s):
    put(s, "p_1.csv", "id,name\n1,a\n")
    put(s, "p_2.csv", "name,id\nb,2\n")
    assert ok(fetch(s, "p_*.csv")).value.to_pylist() == [
        {"id": 1, "name": "a"},
        {"id": 2, "name": "b"},
    ]
    put_parquet(s, "q_1.parquet", pa.table({"id": [1], "name": ["a"]}))
    put_parquet(s, "q_2.parquet", pa.table({"name": ["b"], "id": [2]}))
    assert ok(fetch(s, "q_*.parquet")).value.column("id").to_pylist() == [1, 2]


def test_pattern_schema_mismatch_names_file(s):
    put(s, "m_1.csv", "id,amount\n1,2\n")
    put(s, "m_2.csv", "id,amount,secret\n1,2,hunter2\n")
    res = fetch(s, "m_*.csv")
    e = error(res)
    assert e.code == "SCHEMA_MISMATCH"
    assert "m_2.csv" in e.message and "`secret`" in e.message
    never_shown(s, res, "hunter2")
    put_parquet(s, "t_1.parquet", pa.table({"id": pa.array([1], pa.int64())}))
    put_parquet(s, "t_2.parquet", pa.table({"id": pa.array(["hunter3"], pa.string())}))
    res = fetch(s, "t_*.parquet")
    e = error(res)
    assert e.code == "SCHEMA_MISMATCH" and "t_2.parquet" in e.message and "int64" in e.message
    never_shown(s, res, "hunter3")


CARD_1, CARD_2 = "4111111111111111", "5500005555555559"


def test_headerless_files_name_no_header_value(s):
    """Files with no header row, read with the default header=True, take their first row
    for names, so the names are values: files that share no column name none of them, with
    header=False as a cause; COLUMN_NOT_FOUND names only close names and how many there are."""
    put(s, "h_1.csv", f"{CARD_1},12.50\n4000000000000002,3.00\n")
    put(s, "h_2.csv", f"{CARD_2},7.25\n")
    res = fetch(s, "h_*.csv")
    e = error(res)
    assert e.code == "SCHEMA_MISMATCH"
    assert e.message.endswith(": h_2.csv shares no column with h_1.csv")
    assert "csv={'header': False}" in e.hint
    never_shown(s, res, CARD_1, CARD_2, "12.50", "7.25")
    res = fetch(s, "h_1.csv", columns=("amount",))
    e = error(res)
    assert e.code == "COLUMN_NOT_FOUND" and e.hint == "The file has 2 columns."
    never_shown(s, res, CARD_1, "12.50")
    res = fetch(s, "h_1.csv", csv={"types": {"amount": "decimal128(10, 2)"}})
    e = error(res)
    assert e.code == "COLUMN_NOT_FOUND" and e.hint == "The file has 2 columns."
    never_shown(s, res, CARD_1, "12.50")
    # files that share some columns still name the ones that differ
    put(s, "p_1.csv", "id,amount\n1,2\n")
    put(s, "p_2.csv", "id,amt\n1,2\n")
    e = error(fetch(s, "p_*.csv"))
    assert "has no column `amount` and has column `amt`" in e.message
    assert "header" not in e.hint
    # and a near name is offered, without the rest
    put(s, "n.csv", "id,amount,note\n1,2,x\n")
    e = error(fetch(s, "n.csv", columns=("amont",)))
    assert e.hint == "Did you mean `amount`? The file has 3 columns."


def test_no_match_suggests_close_names(s):
    put(s, "in/orders_1.csv", "id\n1\n")
    e = error(fetch(s, "in/order_*.csv"))
    assert e.code == "FILE_NOT_FOUND"
    assert "in/order_*.csv" in e.message
    assert "`orders_1.csv`" in e.hint
    assert error(explain(s, scope="raw", dir="in", name="order_*.csv")).code == "FILE_NOT_FOUND"
    e = error(fetch(s, "nowhere/*.csv"))
    assert e.code == "FILE_NOT_FOUND"


def test_a_file_named_as_given_wins_over_a_pattern(s):
    """A name holding `[` (`*`, `?`) is the file that has exactly that name, when one does:
    `Invoice [2026-01].csv` is common. Otherwise it is a pattern, and one that matches nothing
    says `[` starts one and `[[]` matches a literal `[`."""
    put(s, "in/report [final].csv", "id\n1\n")
    put(s, "in/report a.csv", "id\n2\n")
    put(s, "in/report b.csv", "id\n3\n")
    res = ok(fetch(s, "in/report [final].csv"))
    assert res.value.column("id").to_pylist() == [1]
    assert [i["path"] for i in res.report["inputs"]] == ["in/report [final].csv"]
    res = ok(fetch(s, "in/report [ab].csv"))  # no file has that name: a pattern
    assert res.value.column("id").to_pylist() == [2, 3]
    assert ok(fetch(s, "in/report [[]final].csv")).value.column("id").to_pylist() == [1]
    e = error(fetch(s, "in/report [final].cvs"))
    assert e.code == "FILE_NOT_FOUND" and "in/report [final].cvs" in e.message
    assert "`report [final].csv`" in e.hint
    assert "`[` starts a pattern" in e.hint and "`[[]` matches a literal `[`" in e.hint
    # the file's level is its folder's scope's, as a pattern's is
    ok(s.dispatch("storage.create", scope="raw/hr", classification="confidential"))
    put(s, "hr/pay [1].csv", "id\n1\n")
    assert ok(fetch(s, "hr/pay [1].csv")).classification == "confidential"


def test_a_link_named_as_given_is_not_followed(s, tmp_path):
    """Storage gates a name holding `[` at its folder only, so the file that has exactly
    that name wins only when it is a regular file, as a pattern reads: a link there (here to
    a file outside the scope) is never followed, by fetch, show or unpack."""
    import zipfile

    outside = tmp_path / "outside.csv"
    outside.write_text("id,secret\n99,hunter2\n", encoding="utf-8")
    with zipfile.ZipFile(tmp_path / "outside.zip", "w") as z:
        z.writestr("secret.csv", "id,secret\n99,hunter2\n")
    put(s, "in/report 1.csv", "id\n1\n")
    try:
        os.symlink(outside, folder(s) / "in" / "report [1].csv")
        os.symlink(tmp_path / "outside.zip", folder(s) / "in" / "pack [1].zip")
    except OSError:
        pytest.skip("this account can't make links")
    res = fetch(s, "in/report [1].csv")  # the pattern: report 1.csv, never the link
    assert ok(res).value.column("id").to_pylist() == [1]
    never_shown(s, res, "hunter2")
    for op, name in (("files.show", "report [1].csv"), ("files.unpack", "pack [1].zip")):
        args = {"to_scope": "raw"} if op == "files.unpack" else {}
        res = s.dispatch(op, scope="raw", dir="in", name=name, **args)
        e = error(res)
        assert e.code == "INVALID_PARAMS", op  # a pattern, and they take one file
        assert e.hint.startswith(f"{name!r} is a link, never followed for a name holding ")
        never_shown(s, res, "hunter2")
    assert not (folder(s) / "secret.csv").exists()


def test_a_close_name_is_never_the_name_given(s):
    from debox_files.params import SourceParams
    from debox_files.sources import not_found

    given = SourceParams(scope="raw", name="report [final].csv")
    e = not_found(given, "report [final].csv", ["report [final].csv", "report [final].cvs"])
    assert e.hint.startswith("Did you mean `report [final].cvs`? ")


def test_pattern_skips_dotfiles_folders_and_links(s):
    put(s, "d/a.csv", "id\n1\n")
    put(s, "d/.hidden.csv", "id\n2\n")
    put(s, "d/b.csv.part", "id\n3\n")
    put(s, "d/sub.csv/c.csv", "id\n4\n")  # a folder whose name matches
    linked = False
    try:
        os.symlink(folder(s) / "d" / "a.csv", folder(s) / "d" / "z.csv")
        linked = True
    except OSError:
        if sys.platform != "win32":
            raise
    res = ok(fetch(s, "d/*"))  # every name; only a.csv is a file to read
    assert res.value.column("id").to_pylist() == [1]
    assert [i["path"] for i in res.report["inputs"]] == ["d/a.csv"]
    if linked:
        (skipped,) = res.warnings
        assert skipped.code == "LINKS_SKIPPED" and "1 link" in skipped.message


def test_pattern_without_extension_needs_format(s):
    put(s, "x/data_1", "id\n1\n")
    put(s, "x/data_2", "id\n2\n")
    e = error(fetch(s, "x/data_*"))
    assert e.code == "FORMAT_REQUIRED"
    assert "csv" in e.hint and "parquet" in e.hint
    assert ok(fetch(s, "x/data_*", format="csv")).value.num_rows == 2
    # without one in the pattern, the files' own extensions say it, if they agree
    put(s, "y/a_1.csv", "id\n1\n")
    put(s, "y/a_2.csv", "id\n2\n")
    assert ok(fetch(s, "y/a_*")).report["format"] == "csv"
    put(s, "y/a_3.json", '[{"id": 3}]')
    e = error(fetch(s, "y/a_*"))
    assert e.code == "FORMAT_MIXED"
    assert e.message == "the pattern y/a_* matches .csv and .json files"
    put(s, "y/a_4", "id\n4\n")
    put(s, "y/a_5.XLSX", b"PK")
    e = error(fetch(s, "y/a_*"))
    assert e.message == (
        "the pattern y/a_* matches .csv, .json and .xlsx files, and files with no extension"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="case-insensitive matching is Windows'")
def test_pattern_case_follows_the_platform(s):
    put(s, "c/Orders_1.CSV", "id\n1\n")
    assert ok(fetch(s, "c/orders_*.csv")).value.num_rows == 1


def test_pattern_in_a_lake_is_refused(s):
    ok(s.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    put_parquet(s, "orders/part-0.parquet", pa.table({"id": [1]}), scope="lakes/sales")
    e = error(fetch(s, "orders/*.parquet", scope="lakes/sales"))
    assert e.code == "LAKE_FILES_REFUSED"


def test_pattern_rows_take_the_folder_s_level(s):
    ok(s.dispatch("storage.create", scope="raw/hr", classification="confidential"))
    put(s, "hr/pay_1.csv", "id\n1\n")
    put(s, "hr/pay_2.csv", "id\n2\n")
    assert ok(fetch(s, "hr/pay_*.csv")).classification == "confidential"
    # a pattern reads one folder's files, never a child scope's: raw's own level
    put(s, "top_1.csv", "id\n1\n")
    res = ok(fetch(s, "top_*.csv"))
    assert (res.classification, res.value.num_rows) == ("internal", 1)


def test_fetch_all_to_lake(s):
    ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
    put(s, "in/orders_1.csv", "id,amount\n1,1.50\n")
    put(s, "in/orders_2.csv", "id,amount\n2,2.25\n")
    res = ok(fetch(s, "in/orders_*.csv", to="sales.orders"))
    assert res.report["written"]["rows"] == 2
    assert res.report["format"] == "csv" and len(res.report["inputs"]) == 2
    back = ok(s.dispatch("dataset.fetch_all", table="sales.orders")).value.sort_by("id")
    assert back.column("amount").to_pylist() == [Decimal("1.50"), Decimal("2.25")]
    # explain plans the write and reads nothing
    planned = ok(explain(s, scope="raw", dir="in", name="orders_*.csv", to="sales.orders"))
    assert "dataset.write" in planned.to_json()
