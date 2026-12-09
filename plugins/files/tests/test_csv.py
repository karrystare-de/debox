"""CSV files: read as text, then cast by a plan made from every value, so leading zeros and
exact decimals survive; strict decoding; errors that name the file, the column and the row,
never a value."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pyarrow as pa
import pytest
from plugins.files.tests.files_helpers import error, fetch, never_shown, ok, put

from debox.core.errors import ErrorCategory


def codes(res) -> list[str]:
    return [w.code for w in res.warnings]


def test_fetch_csv_with_options(s):
    put(s, "in/codes.csv", "code;amount;day\n001;1.50;2026-01-02\n010;2;2026-01-03\n")
    csv = {"delimiter": ";", "types": {"amount": "decimal128(10, 2)"}}
    res = ok(fetch(s, "in/codes.csv", csv=csv))
    table = res.value
    assert table.schema == pa.schema(
        [("code", pa.string()), ("amount", pa.decimal128(10, 2)), ("day", pa.date32())]
    )
    assert table.column("code").to_pylist() == ["001", "010"]
    assert table.column("amount").to_pylist() == [Decimal("1.50"), Decimal("2.00")]
    assert res.report["format"] == "csv"
    assert res.report["options"] == csv  # only what differs from the defaults
    assert codes(res) == []


def test_csv_keeps_leading_zeros(s):
    put(s, "ids.csv", "id,zip,n,code,up\n001,02134,-1,-007,+007\n2,10001,5,5,5\n")
    table = ok(fetch(s, "ids.csv")).value
    assert table.column("id").to_pylist() == ["001", "2"]
    assert table.column("zip").to_pylist() == ["02134", "10001"]
    assert table.column("n").to_pylist() == [-1, 5]  # a sign alone is not a leading zero
    # a leading zero after a sign is one too: the code keeps its zeros
    assert table.column("code").to_pylist() == ["-007", "5"]
    assert table.column("up").to_pylist() == ["+007", "5"]


def test_csv_infers_exact_types_as_the_old_reader_did(s):
    big = "9" * 25
    put(
        s,
        "t.csv",
        "i,big,flag,day,at,at_tz,clock,empty,text,padded\n"
        f"1,{big},true,2026-01-02,2026-01-02 03:04:05,2026-01-02T03:04:05Z,03:04:05,,a, 7\n"
        f"-2,1,F,2026-12-31,2026-12-31T23:59:59.5,2026-12-31 01:00:00+07:00,23:59:59.25,,+5,8 \n",
    )
    res = ok(fetch(s, "t.csv"))
    types = {f.name: f.type for f in res.value.schema}
    assert types == {
        "i": pa.int64(),
        "big": pa.decimal128(38, 0),
        "flag": pa.bool_(),
        "day": pa.date32(),
        "at": pa.timestamp("us"),
        "at_tz": pa.timestamp("us", "UTC"),
        "clock": pa.time64("us"),
        "empty": pa.string(),
        "text": pa.string(),
        "padded": pa.int64(),
    }
    row = res.value.to_pylist()[1]
    assert row["at"] == dt.datetime(2026, 12, 31, 23, 59, 59, 500000)
    assert row["at_tz"] == dt.datetime(2026, 12, 30, 18, 0, tzinfo=dt.UTC)
    assert (row["clock"], row["empty"], row["text"]) == (dt.time(23, 59, 59, 250000), None, "+5")
    assert res.value.column("big").to_pylist() == [Decimal(big), Decimal(1)]
    assert codes(res) == []


def test_csv_values_that_are_not_valid_dates_stay_text(s):
    put(s, "d.csv", "day,at\n2026-02-30,2026-01-02 25:00:00\n2026-01-01,2026-01-02 03:00:00\n")
    table = ok(fetch(s, "d.csv")).value
    assert table.schema == pa.schema([("day", pa.string()), ("at", pa.string())])


def test_csv_mixed_decimals_read_exactly_or_kept_as_text(s):
    wide = "1" * 37 + ".25"  # 39 digits: no exact decimal128 holds it
    put(s, "m.csv", f"amount,sci,wide\n1.5,1e5,{wide}\n2,2.5,1\n0.125,NaN,2\n-.5,3,3\n")
    res = ok(fetch(s, "m.csv"))
    table = res.value
    assert table.schema.field("amount").type == pa.decimal128(38, 3)
    assert table.column("amount").to_pylist() == [
        Decimal("1.500"),
        Decimal("2.000"),
        Decimal("0.125"),
        Decimal("-0.500"),
    ]
    assert table.column("sci").to_pylist() == ["1e5", "2.5", "NaN", "3"]  # never a double
    assert table.column("wide").to_pylist()[0] == wide
    (kept,) = res.warnings
    assert kept.code == "CSV_KEPT_AS_TEXT"
    assert "`sci`" in kept.message and "`wide`" in kept.message
    assert "csv={'types': {'sci': 'double'}}" in kept.hint
    # a type given in the options reads it, and is no longer kept as text
    typed = ok(fetch(s, "m.csv", csv={"types": {"sci": "double", "wide": "string"}}))
    assert typed.value.column("sci").to_pylist()[0] == 100000.0
    assert codes(typed) == []


def test_csv_cast_failure_names_column_not_value(s):
    put(s, "pay.csv", "id,amount\n1,5\n2,hunter2\n")
    res = fetch(s, "pay.csv", csv={"types": {"amount": "int64"}})
    e = error(res)
    assert e.code == "CSV_CAST_FAILED"
    assert "pay.csv" in e.message and "`amount`" in e.message and "row 3" in e.message
    assert "csv={'types': {'amount': 'string'}}" in e.hint
    never_shown(s, res, "hunter2")


def test_csv_cast_failure_counts_skipped_rows_and_the_header(s):
    put(s, "pay.csv", "exported by a tool\n\nid,amount\n1,5\n2,6\n3,hunter2\n")
    res = fetch(s, "pay.csv", csv={"skip_rows": 2, "types": {"amount": "int64"}})
    assert "row 6" in error(res).message
    never_shown(s, res, "hunter2")


def test_csv_type_that_text_cannot_become_is_refused(s):
    put(s, "a.csv", "a\n98765\n")
    res = fetch(s, "a.csv", csv={"types": {"a": "duration[s]"}})
    e = error(res)
    assert e.code == "CSV_CAST_FAILED"
    assert "`a`" in e.message and "duration[s]" in e.message
    assert "csv={'types': {'a': 'string'}}" in e.hint
    never_shown(s, res, "98765")


def test_csv_types_naming_a_missing_column_suggests_one(s):
    put(s, "a.csv", "amount,id\n70707,1\n")
    res = fetch(s, "a.csv", csv={"types": {"amout": "int64"}})
    e = error(res)
    assert e.code == "COLUMN_NOT_FOUND"
    assert "`amount`" in e.hint
    never_shown(s, res, "70707")


def test_csv_parser_failure_gives_the_error_s_type_only(s):
    put(s, "huge.csv", "id,v\n1,a\n2," + "hunter2" * 300_000 + "\n")  # a row past a block
    res = fetch(s, "huge.csv")
    e = error(res)
    assert (e.code, e.message) == ("CSV_UNREADABLE", "huge.csv could not be read (ArrowInvalid)")
    never_shown(s, res, "hunter2")


def test_csv_wrong_encoding_is_reported(s):
    put(s, "latin.csv", "id,name\n1,Café Noël\n".encode("cp1252"))
    res = fetch(s, "latin.csv")
    e = error(res)
    assert e.code == "ENCODING_MISMATCH"
    assert "latin.csv" in e.message and "byte 13" in e.message
    assert "csv={'encoding': 'cp1252'}" in e.hint
    never_shown(s, res, "Caf", "No")
    table = ok(fetch(s, "latin.csv", csv={"encoding": "cp1252"})).value
    assert table.column("name").to_pylist() == ["Café Noël"]
    # bytes cp1252 leaves undefined: only latin-1 reads them
    put(s, "odd.csv", b"id,name\n1,a\x81b\n")
    assert "csv={'encoding': 'latin-1'}" in error(fetch(s, "odd.csv")).hint


def test_csv_with_a_byte_order_mark(s):
    put(s, "bom.csv", b"\xef\xbb\xbfa,b\n1,x\n")
    res = ok(fetch(s, "bom.csv"))
    assert res.value.to_pylist() == [{"a": 1, "b": "x"}]
    assert codes(res) == []


def test_csv_header_only_and_empty(s):
    put(s, "header.csv", "a,b\n")
    res = ok(fetch(s, "header.csv"))
    assert res.value.num_rows == 0
    assert res.value.schema == pa.schema([("a", pa.string()), ("b", pa.string())])
    for name, content in (("empty.csv", ""), ("blank.csv", " \r\n\n"), ("bom.csv", "﻿")):
        put(s, name, content)
        e = error(fetch(s, name))
        assert e.code == "CSV_EMPTY", name
    put(s, "short.csv", "a,b\n1,2\n")
    e = error(fetch(s, "short.csv", csv={"skip_rows": 5}))
    assert e.code == "CSV_EMPTY" and "skip_rows" in e.hint


def test_csv_without_a_header_and_with_repeated_names(s):
    put(s, "raw.csv", "1,x\n2,y\n")
    res = ok(fetch(s, "raw.csv", csv={"header": False}))
    assert res.value.column_names == ["column_1", "column_2"]
    assert res.value.column("column_1").to_pylist() == [1, 2]
    put(s, "dup.csv", "a,a,,b\n1,2,3,4\n")
    res = ok(fetch(s, "dup.csv"))
    assert res.value.column_names == ["a", "a_2", "column_3", "b"]
    (renamed,) = res.warnings
    assert renamed.code == "COLUMNS_RENAMED"
    assert "`a_2`" in renamed.message and "`column_3`" in renamed.message


def test_csv_bad_row_names_the_row_never_its_content(s):
    put(s, "bad.csv", "a,b\n1,2\n3,4,hunter2\n5,6\n")
    res = fetch(s, "bad.csv")
    e = error(res)
    assert e.code == "CSV_BAD_ROW"
    assert "row 3" in e.message and "3 fields" in e.message and "2" in e.message
    never_shown(s, res, "hunter2")


def test_csv_null_values_and_skip_rows(s):
    put(s, "n.csv", "junk line\nx,y,z\n1,NA,\n2,3,\n")
    res = ok(fetch(s, "n.csv", csv={"skip_rows": 1, "null_values": ["NA"]}))
    assert res.value.column("y").to_pylist() == [None, 3]
    assert res.value.column("z").to_pylist() == ["", ""]  # "" is no longer null


def test_csv_quoted_values_keep_delimiters_and_line_breaks(s):
    put(s, "q.csv", 'id,note\n1,"a, b"\n2,"two\nlines"\n')
    table = ok(fetch(s, "q.csv")).value
    assert table.column("note").to_pylist() == ["a, b", "two\nlines"]


def test_csv_with_one_column_suggests_its_delimiter(s):
    put(s, "semi.csv", "a;b\n1;2\n")
    res = ok(fetch(s, "semi.csv"))
    (one,) = res.warnings
    assert one.code == "CSV_ONE_COLUMN"
    assert "csv={'delimiter': ';'}" in one.hint


@pytest.mark.parametrize("verb", ["fetch_one", "fetch_many"])
def test_csv_reads_through_every_verb(s, verb):
    put(s, "a.csv", "id\n1\n2\n3\n")
    res = ok(fetch(s, "a.csv", verb=verb, **({"size": 2} if verb == "fetch_many" else {})))
    assert res.value.column("id").to_pylist() == ([1] if verb == "fetch_one" else [1, 2])


def test_csv_quote_that_never_closes_names_its_row(s):
    put(s, "q.csv", 'id,note\n1,ok\n\n2,"SECRETQ never closes\n3,x\n4,y\n')
    res = fetch(s, "q.csv")
    e = error(res)
    assert (e.code, e.category) == ("CSV_UNTERMINATED_QUOTE", ErrorCategory.INVALID_INPUT)
    assert "q.csv, row 3" in e.message  # the header is row 1; a blank line is no row
    assert "cut short" in e.hint and "csv={'quote':" in e.hint
    never_shown(s, res, "SECRETQ")
    # another quote character
    put(s, "single.csv", "id,n\n1,'SECRETQ\n")
    e = error(fetch(s, "single.csv", csv={"quote": "'"}))
    assert e.code == "CSV_UNTERMINATED_QUOTE" and "row 2" in e.message
    assert ok(fetch(s, "single.csv")).value.column("n").to_pylist() == ["'SECRETQ"]


def test_csv_quotes_that_close_read_as_pyarrow_reads_them(s):
    text = 'id,note\n1,"a ""b"" c"\n2,"two\nlines"\n3,5" pipe\n4,"x"y"\n5,""\n'
    put(s, "fine.csv", text)
    notes = ok(fetch(s, "fine.csv")).value.column("note").to_pylist()
    assert notes == ['a "b" c', "two\nlines", '5" pipe', 'xy"', None]
    # a skipped line is not parsed: its quote opens nothing
    put(s, "title.csv", '"Report of SECRETQ\nid\n1\n')
    assert ok(fetch(s, "title.csv", csv={"skip_rows": 1})).value.num_rows == 1


@pytest.mark.parametrize(
    ("text", "open_"),
    [
        ('a,"b""\r\n","c"\r\n', False),
        ('a,"b"""\n"c', True),
        ('"x"\r\n"y""z"', False),
        ('a,b\r\n,"', True),
        ('a,5"\n"""', True),  # a quote opens, then "" is a quote in the value
        ('a,5"\n""""', False),
        ('\ufeff"a\nb"', False),
        ('\ufeff"a\nb', True),
    ],
)
def test_csv_quote_scan_gives_one_answer_however_the_text_is_cut(text, open_):
    from debox_files.types.csv.reader import _Quotes

    whole = _Quotes('"', ",", 0)
    whole.feed(text, final=True)
    assert whole.open is open_
    for cut in range(len(text) + 1):
        for second in range(cut, len(text) + 1):
            scan = _Quotes('"', ",", 0)
            for part in (text[:cut], text[cut:second], text[second:]):
                scan.feed(part, final=False)
            scan.feed("", final=True)
            assert scan.open is open_, (cut, second)


@pytest.mark.parametrize("text", ['"t\r\n"u\r\nx,"y"\n', '"t\r"u\rx\n', '"t\n"u\nx\r\n'])
def test_csv_quote_scan_skips_lines_however_they_end(text):
    from debox_files.types.csv.reader import _Quotes

    for cut in range(len(text) + 1):
        scan = _Quotes('"', ",", 2)
        scan.feed(text[:cut], final=False)
        scan.feed(text[cut:], final=True)
        assert scan.open is False, cut
