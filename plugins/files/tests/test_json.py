"""JSON and JSON Lines files (ported from the old reader's tests): numbers never pass through
float, record paths, the flatten modes, widening and drift, and errors that name the line,
never its content."""

from __future__ import annotations

from decimal import Decimal

import pyarrow as pa
from plugins.files.tests.files_helpers import error, fetch, never_shown, ok, put

import debox_files
from debox.core.errors import ErrorCategory
from debox.testing import inline_session
from debox_files.configs import FilesConfig


def test_money_and_ids_never_pass_through_float(s):
    put(
        s,
        "pay.json",
        '{"data": {"items": ['
        '{"id": 123456789012345678901, "amount": 0.10, "who": {"name": "An", "vip": true}},'
        '{"id": 2, "amount": 1234567.89, "who": {"name": "Bo", "vip": false}}]}}',
    )
    res = ok(fetch(s, "pay.json", json={"records": "data.items"}))
    table = res.value
    assert table.column_names == ["id", "amount", "who.name", "who.vip"]
    assert table.column("amount").to_pylist() == [Decimal("0.10"), Decimal("1234567.89")]
    assert table.column("id").to_pylist() == [Decimal("123456789012345678901"), Decimal(2)]
    (widened,) = res.warnings
    assert widened.code == "JSON_TYPE_WIDENED" and "`id`" in widened.message


def test_flatten_modes(s):
    put(s, "a.json", '[{"k": 1, "n": {"x": "a"}, "tags": ["p", "q"]}]')
    table = ok(fetch(s, "a.json")).value
    assert table.to_pylist() == [{"k": 1, "n.x": "a", "tags": '["p", "q"]'}]
    table = ok(fetch(s, "a.json", json={"flatten": "struct"})).value
    assert table.to_pylist() == [{"k": 1, "n": {"x": "a"}, "tags": ["p", "q"]}]
    table = ok(fetch(s, "a.json", json={"flatten": "none"})).value
    assert table.to_pylist() == [{"json": '{"k": 1, "n": {"x": "a"}, "tags": ["p", "q"]}'}]


def test_jsonl_widening_drift_and_bad_lines(s):
    put(s, "w.jsonl", '{"a": 1, "b": "x"}\n{"a": 2.5, "b": 3}\n')
    res = ok(fetch(s, "w.jsonl"))
    assert res.value.column("a").to_pylist() == [Decimal("1.0"), Decimal("2.5")]
    assert res.value.column("b").to_pylist() == ["x", "3"]
    assert sorted((w.code, w.message.split("`")[1]) for w in res.warnings) == [
        ("JSON_TYPE_WIDENED", "a"),
        ("JSON_TYPE_WIDENED", "b"),
    ]
    put(s, "d.jsonl", '{"a": 1}\n{"a": 2, "late": "hunter3"}\n')
    res = fetch(s, "d.jsonl", json={"sample_rows": 1})
    e = error(res)
    assert e.code == "SCHEMA_DRIFT" and "`late`" in e.message and "sample_rows" in e.hint
    never_shown(s, res, "hunter3")
    put(s, "bad.ndjson", '{"a": 1}\n{"a": secret-value}\n')
    res = fetch(s, "bad.ndjson")
    e = error(res)
    assert (e.code, "line 2" in e.message) == ("JSON_BAD_LINE", True)
    never_shown(s, res, "secret-value")


def test_types_option_and_duplicate_keys(s):
    put(s, "s.jsonl", '{"id": "001", "amt": 5, "amt": 6}\n')
    res = ok(fetch(s, "s.jsonl", json={"types": {"id": "string", "amt": "decimal128(10, 2)"}}))
    assert res.value.to_pylist() == [{"id": "001", "amt": Decimal("6.00")}]
    assert [w.code for w in res.warnings] == ["JSON_DUPLICATE_KEY"]
    # types set the type of a column the records have; a name they lack is a typo
    put(s, "x.jsonl", '{"id": "hunter2", "other": 1}\n')
    res = fetch(s, "x.jsonl", json={"types": {"idd": "string"}})
    e = error(res)
    assert e.code == "COLUMN_NOT_FOUND" and "`id`" in e.hint
    never_shown(s, res, "hunter2")


def test_record_path_errors(s):
    put(s, "p.json", '{"data": {"rows": [], "token": "hunter2"}}')
    res = fetch(s, "p.json", json={"records": "data.items"})
    e = error(res)
    assert e.code == "RECORD_PATH_NOT_FOUND" and "`rows`" in e.hint
    never_shown(s, res, "hunter2")
    res = ok(fetch(s, "p.json", json={"records": "data.rows"}))
    assert res.value.num_rows == 0


def test_a_document_that_is_no_list_of_records_says_where_the_lists_are(s):
    put(s, "o.json", '{"meta": {"n": 2}, "items": [{"a": 1}], "secret": "hunter2"}')
    res = fetch(s, "o.json")
    e = error(res)
    assert e.code == "NOT_RECORDS" and "json={'records': 'items'}" in e.hint
    never_shown(s, res, "hunter2")
    put(s, "scalars.jsonl", "1\n2\n")
    assert error(fetch(s, "scalars.jsonl")).code == "NOT_RECORDS"


def test_unreadable_json_names_the_line_never_the_content(s):
    put(s, "broken.json", '[{"a": 1},\n {"a": hunter2}]')
    res = fetch(s, "broken.json")
    e = error(res)
    assert e.code == "JSON_UNREADABLE" and "line 2" in e.message
    never_shown(s, res, "hunter2")
    put(s, "latin.json", '[{"a": "Café"}]'.encode("cp1252"))
    assert error(fetch(s, "latin.json")).code == "JSON_UNREADABLE"


def test_values_that_do_not_fit_the_sample_s_type(s):
    put(s, "v.jsonl", '{"a": 1}\n{"a": "hunter2"}\n')
    res = fetch(s, "v.jsonl", json={"sample_rows": 1})
    e = error(res)
    assert e.code == "SCHEMA_DRIFT" and "`a`" in e.message and "line 2" in e.message
    never_shown(s, res, "hunter2")
    # with every record in the sample, the column widens to text instead
    assert ok(fetch(s, "v.jsonl")).value.column("a").to_pylist() == ["1", "hunter2"]


def test_json_with_a_byte_order_mark_and_mixed_types_in_struct_mode(s):
    put(s, "bom.json", b'\xef\xbb\xbf[{"a": 1}]')
    assert ok(fetch(s, "bom.json")).value.to_pylist() == [{"a": 1}]
    put(s, "mixed.json", '[{"a": {"x": 1}}, {"a": {"x": "hunter2"}}]')
    res = fetch(s, "mixed.json", json={"flatten": "struct"})
    e = error(res)
    assert e.code == "JSON_TYPE_CONFLICT" and "flatten" in e.hint
    never_shown(s, res, "hunter2")


def test_json_lines_types_and_empty_lines(s):
    put(s, "t.jsonl", '{"day": "2026-01-02", "n": 1}\n\n{"day": "2026-01-03", "n": null}\n')
    res = ok(fetch(s, "t.jsonl", json={"types": {"day": "date32"}}))
    assert res.value.schema == pa.schema([("day", pa.date32()), ("n", pa.int64())])
    assert res.value.column("n").to_pylist() == [1, None]


def test_text_is_never_cast_into_a_column_the_sample_made_numeric(s):
    # a later file of a pattern: "007766554433" must not become 7766554433
    put(s, "d/a.jsonl", '{"id": 1}\n')
    put(s, "d/b.jsonl", '{"id": "007766554433"}\n')
    res = fetch(s, "d/*.jsonl", json={"sample_rows": 1})
    e = error(res)
    assert e.code == "SCHEMA_DRIFT" and "d/b.jsonl, line 1" in e.message and "`id`" in e.message
    never_shown(s, res, "007766554433", "7766554433")
    # set as text, it reads as written
    res = ok(fetch(s, "d/*.jsonl", json={"sample_rows": 1, "types": {"id": "string"}}))
    assert res.value.column("id").to_pylist() == ["1", "007766554433"]


def test_text_in_a_numeric_column_is_found_in_a_mixed_batch():
    put_ = '{"id": 1}\n{"id": 2}\n{"id": 3}\n{"id": "000555444"}\n'
    with inline_session(modules=(debox_files.MODULE,), files=FilesConfig(fetch_size=2)) as s:
        ok(s.dispatch("storage.create", scope="raw"))
        put(s, "c.jsonl", put_)
        res = fetch(s, "c.jsonl", json={"sample_rows": 1})
        e = error(res)
        assert e.code == "SCHEMA_DRIFT" and "line 4" in e.message
        never_shown(s, res, "000555444", "555444")
        # a batch of text only is no different
        put(s, "t.jsonl", '{"id": 1}\n{"id": "000555444"}\n')
        e = error(fetch(s, "t.jsonl", json={"sample_rows": 1}, verb="fetch_many", size=1))
        assert e.code == "SCHEMA_DRIFT" and "line 2" in e.message


def test_decimals_of_29_to_38_digits_read_exactly(s):
    put(s, "w.json", '[{"a": 1234567890123456789.1234567890}, {"a": 1.5}]')
    res = ok(fetch(s, "w.json"))
    assert res.value.schema.field("a").type == pa.decimal128(38, 10)
    assert res.value.column("a").to_pylist() == [
        Decimal("1234567890123456789.1234567890"),
        Decimal("1.5000000000"),
    ]
    put(s, "big.jsonl", '{"n": 12345678901234567890123456789}\n{"n": 1}\n')
    res = ok(fetch(s, "big.jsonl"))
    assert res.value.schema.field("n").type == pa.decimal128(38, 0)
    assert res.value.column("n").to_pylist() == [Decimal("12345678901234567890123456789"), 1]
    # a later value wider than the sample's type is drift, never a crash
    put(s, "late.jsonl", '{"n": 1.5}\n{"n": 12345678901234567890123456789012345678.5}\n')
    res = fetch(s, "late.jsonl", json={"sample_rows": 1})
    e = error(res)
    assert e.code == "SCHEMA_DRIFT" and "line 2" in e.message
    never_shown(s, res, "12345678901234567890123456789012345678")


def test_decimals_are_38_digits_wide_whatever_the_day_s_values(s):
    """Only the scale comes from the values, as CSV's: two days' files of one recurring load
    give one type, so the second day's rows append to the table the first day made."""
    put(s, "day1.json", '[{"amount": 1.5}]')
    put(s, "day2.json", '[{"amount": 123456.5}]')
    for day in ("day1.json", "day2.json"):
        assert ok(fetch(s, day)).value.schema.field("amount").type == pa.decimal128(38, 1)
    put(s, "mixed.jsonl", '{"n": 1}\n{"n": 2.25}\n')
    res = ok(fetch(s, "mixed.jsonl"))
    assert res.value.schema.field("n").type == pa.decimal128(38, 2)
    (widened,) = res.warnings
    assert widened.message.endswith("read as decimal128(38, 2)")


def test_columns_of_lists_and_objects_are_json_text_without_a_warning(s):
    put(s, "l.json", '[{"k": 1, "tags": ["p"], "meta": {}, "none": []}, {"k": 2, "tags": []}]')
    res = ok(fetch(s, "l.json"))
    assert res.value.column("tags").to_pylist() == ['["p"]', "[]"]
    assert res.value.column("meta").to_pylist() == ["{}", None]
    assert res.warnings == ()


def test_a_dotted_key_that_collides_with_a_nested_one_is_refused(s):
    for text in (
        '[{"a.b": "hunter2", "a": {"b": 2}}]',
        '[{"x": 0}, {"a": {"b": "hunter2"}, "a.b": 1}]',
    ):
        put(s, "c.json", text)
        res = fetch(s, "c.json")
        e = error(res)
        assert (e.code, e.category) == ("JSON_KEY_COLLISION", ErrorCategory.INVALID_INPUT)
        assert "`a.b`" in e.message and "record" in e.message
        assert "json={'flatten': 'struct'}" in e.hint
        never_shown(s, res, "hunter2")
    assert ok(fetch(s, "c.json", json={"flatten": "struct"})).value.num_rows == 2


def test_the_files_of_a_pattern_share_the_first_file_s_keys(s):
    put(s, "d/a.json", '[{"id": 1, "x": 2}]')
    put(s, "d/b.json", '[{"id": 2, "y": "hunter2"}]')
    res = fetch(s, "d/*.json")
    e = error(res)
    assert e.code == "SCHEMA_MISMATCH" and "d/b.json" in e.message and "`y`" in e.message
    never_shown(s, res, "hunter2")
    # a key the sample never saw, in a later file, is a mismatch too, not drift
    put(s, "l/a.jsonl", '{"id": 1}\n{"id": 2}\n')
    put(s, "l/b.jsonl", '{"id": 3, "late": "hunter3"}\n')
    res = fetch(s, "l/*.jsonl", json={"sample_rows": 1})
    e = error(res)
    assert e.code == "SCHEMA_MISMATCH" and "l/b.jsonl" in e.message and "`late`" in e.message
    never_shown(s, res, "hunter3")
    # a later file without a key at all
    put(s, "m/a.jsonl", '{"id": 1, "x": 1}\n')
    put(s, "m/b.jsonl", '{"id": 2}\n{"id": "hunter4"}\n')
    res = fetch(s, "m/*.jsonl")
    e = error(res)
    assert e.code == "SCHEMA_MISMATCH" and "m/b.jsonl has no column `x`" in e.message
    never_shown(s, res, "hunter4")
    # a key some records leave out is no mismatch; a file of no records has nothing to compare
    put(s, "n/a.jsonl", '{"id": 1}\n{"id": 2, "x": 1}\n')
    put(s, "n/b.jsonl", '{"x": null, "id": 3}\n')
    put(s, "n/c.jsonl", "")
    res = ok(fetch(s, "n/*.jsonl"))
    assert res.value.column_names == ["id", "x"] and res.value.num_rows == 3
