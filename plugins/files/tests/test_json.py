"""JSON and JSON Lines files (ported from the old reader's tests): numbers never pass through
float, record paths, the flatten modes, widening and drift, and errors that name the line,
never its content."""

from __future__ import annotations

from decimal import Decimal

import pyarrow as pa
from plugins.files.tests.files_helpers import error, fetch, never_shown, ok, put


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
    put(s, "d.jsonl", '{"a": 1}\n{"a": 2, "late": true}\n')
    e = error(fetch(s, "d.jsonl", json={"sample_rows": 1}))
    assert e.code == "SCHEMA_DRIFT" and "`late`" in e.message and "sample_rows" in e.hint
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
    put(s, "x.jsonl", '{"id": "1", "other": 1}\n')
    e = error(fetch(s, "x.jsonl", json={"types": {"idd": "string"}}))
    assert e.code == "COLUMN_NOT_FOUND" and "`id`" in e.hint


def test_record_path_errors(s):
    put(s, "p.json", '{"data": {"rows": []}}')
    e = error(fetch(s, "p.json", json={"records": "data.items"}))
    assert e.code == "RECORD_PATH_NOT_FOUND" and "`rows`" in e.hint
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
