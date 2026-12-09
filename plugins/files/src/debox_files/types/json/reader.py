"""JSON and JSON Lines files into Arrow, in pure Python: numbers never pass through float
(ported from main's old reader).

Values are parsed with `parse_float=Decimal` and Python's exact integers. The records are the
document's top-level list, or the list at `records` (`data.items`); in JSON Lines each line is
one, read a line at a time.

`flatten`: `dotted` (nested objects become `a.b.c` columns, lists and empty objects JSON
text; a key `a.b` beside a nested `a: {b}` is JSON_KEY_COLLISION), `struct` (Arrow structs,
their types inferred by Arrow) or `none` (one `json` text column).

The columns are the keys of the first file with records; every other file of a pattern has
the same keys (SCHEMA_MISMATCH otherwise). The types come from the first `sample_rows`
records (of every file read, in order); `types` sets a column's instead. Widening warns
JSON_TYPE_WIDENED naming the column: whole numbers and decimals mixed become decimal, a whole
number past int64 decimal, other mixes text. Decimals are decimal128(38, the widest scale),
as CSV's. A key
first seen after the sample fails with SCHEMA_DRIFT rather than being dropped, and so does a
value the sample's type cannot hold exactly: text in a column the sample made numeric is never
cast ("0012" is not 12; text is cast only into a column `types` sets); a key twice in
one object warns JSON_DUPLICATE_KEY (the last value is kept). Messages name the file, the
line or record and the column, never a value.
"""

from __future__ import annotations

import codecs
import difflib
import itertools
import json
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal, Inexact, InvalidOperation, localcontext
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import JsonOptions
from debox.dispatch.files import arrow_type
from debox_files.configs import FilesConfig
from debox_files.reading import INT64, Tagged, Warn, chunks, same_columns, unreadable
from debox_files.sources import Input

if TYPE_CHECKING:
    import pyarrow as pa

CODE = "JSON_UNREADABLE"  # a JSON or JSON Lines file that can't be read as JSON, or opened


@dataclass(frozen=True)
class _Record:
    index: int  # the input it came from
    where: str  # "line 3" (JSON Lines) or "record 3"
    value: Any


def read(inputs: Sequence[Input], options: JsonOptions, config: FilesConfig, warn: Warn) -> Tagged:
    """The records of JSON documents."""
    return _read(inputs, options, config.fetch_size, warn, _document)


def read_lines(
    inputs: Sequence[Input], options: JsonOptions, config: FilesConfig, warn: Warn
) -> Tagged:
    """The records of JSON Lines files, one per line."""
    return _read(inputs, options, config.fetch_size, warn, _lines)


Records = Callable[[int, Input, JsonOptions, "_Plan"], Iterator[_Record]]


def _read(
    inputs: Sequence[Input], options: JsonOptions, size: int, warn: Warn, records: Records
) -> Tagged:
    import pyarrow as pa

    plan = _Plan(options, warn, inputs)
    found = itertools.chain.from_iterable(
        records(i, item, options, plan) for i, item in enumerate(inputs)
    )
    sample = list(itertools.islice(found, options.sample_rows))
    schema = plan.infer(sample)
    last: int | None = None  # the input read last
    for chunk in chunks(itertools.chain(sample, found), size):
        index = chunk[0].index
        if last is not None and index != last:
            plan.ended(last)
        last = index
        yield index, plan.batch(chunk, schema)
    if last is None:
        yield 0, pa.RecordBatch.from_pylist([], schema=schema)
    else:
        plan.ended(last)


def _lines(index: int, item: Input, options: JsonOptions, plan: _Plan) -> Iterator[_Record]:
    try:
        file = item.path.open("rb")
    except OSError as exc:
        raise unreadable(CODE, item.label, exc) from None
    with file:
        for number, raw in enumerate(file, 1):
            line = raw.removeprefix(codecs.BOM_UTF8) if number == 1 else raw
            try:
                text = line.decode("utf-8")
                if not text.strip():
                    continue
                value = plan.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise _bad(
                    "JSON_BAD_LINE",
                    f"{item.label}: line {number} is not one JSON value in UTF-8",
                    "Check the line: JSON Lines holds one complete JSON object per line.",
                ) from None
            yield _Record(index, f"line {number}", value)


def _document(index: int, item: Input, options: JsonOptions, plan: _Plan) -> Iterator[_Record]:
    try:
        data = item.path.read_bytes()
    except OSError as exc:
        raise unreadable(CODE, item.label, exc) from None
    try:
        document = plan.loads(data.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise _bad(
            CODE,
            f"{item.label} is not UTF-8 text",
            "JSON files are UTF-8: save it as UTF-8 and read it again.",
        ) from None
    except json.JSONDecodeError as exc:
        raise _bad(
            CODE,
            f"{item.label} is not JSON: line {exc.lineno}, column {exc.colno} breaks it",
            "Check the file is complete; a JSON Lines file is read with format='jsonl'.",
        ) from None
    path = options.records.split(".") if options.records else []
    for depth, key in enumerate(path):
        if not isinstance(document, dict) or key not in document:
            raise _no_path(item, path, depth, document)
        document = document[key]
    if not isinstance(document, list):
        raise _not_records(item, document, bool(path))
    for number, value in enumerate(document, 1):
        yield _Record(index, f"record {number}", value)


class _Plan:
    """How records become rows and rows a schema, for one read. The columns are the keys of
    the first file with records (A3): a later file of a pattern with a key that file lacks,
    or without one of its keys in any record, is SCHEMA_MISMATCH; a file of no records has
    nothing to compare. The types come from every file's records in the sample."""

    def __init__(self, options: JsonOptions, warn: Warn, inputs: Sequence[Input]) -> None:
        self.options, self.warn, self.inputs = options, warn, inputs
        self.flatten = options.flatten
        self._twice: set[str] = set()  # duplicate keys warned about, once each
        self.first = 0  # the input the columns come from: the first with records
        self.names: list[str] = []
        self._keys: dict[int, dict[str, None]] = {}  # each input's keys, in order seen

    def loads(self, text: str) -> Any:
        # NaN and Infinity (not JSON, yet written by some tools) stay text, never a float
        return json.loads(
            text, parse_float=Decimal, parse_constant=str, object_pairs_hook=self._pairs
        )

    def _pairs(self, pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out and key not in self._twice:
                self._twice.add(key)
                self.warn(
                    Issue(
                        "JSON_DUPLICATE_KEY",
                        f"key `{key}` appears twice in one object; the last value is kept",
                        "Fix the file if the first value was the one meant.",
                    )
                )
            out[key] = value
        return out

    def row(self, record: _Record, label: str) -> dict[str, Any]:
        value = record.value
        if self.flatten == "none":
            return {"json": json.dumps(value, ensure_ascii=False, default=str)}
        if not isinstance(value, dict):
            raise _bad(
                "NOT_RECORDS",
                f"{label}: {record.where} is not a JSON object",
                "Each record must be an object ({...}); read anything else with "
                "json={'flatten': 'none'}, one `json` text column.",
            )
        if self.flatten == "struct":
            return value
        out: dict[str, Any] = {}

        def walk(prefix: str, inner: Any) -> None:
            if isinstance(inner, dict) and inner:
                for key, nested in inner.items():
                    walk(f"{prefix}.{key}" if prefix else key, nested)
            elif prefix in out:  # {"a.b": 1, "a": {"b": 2}}: one column, two values
                raise _bad(
                    "JSON_KEY_COLLISION",
                    f"{label}, {record.where}: `{prefix}` is both a key and a path of nested keys",
                    "Read the nested objects as structs: json={'flatten': 'struct'}, or rename "
                    "the key in the file.",
                )
            else:
                out[prefix] = inner

        walk("", value)
        return out

    def infer(self, sample: list[_Record]) -> pa.Schema:
        import pyarrow as pa

        if not sample:  # no records: no columns
            return pa.schema([])
        self.first = sample[0].index
        label = self.inputs[self.first].label
        rows = [self.row(r, self.inputs[r.index].label) for r in sample]
        pairs = list(zip(sample, rows, strict=True))
        names = list(dict.fromkeys(k for r, row in pairs if r.index == self.first for k in row))
        for record, row in pairs:
            self._same_keys(record.index, row, names)
        if self.flatten == "none":
            schema = pa.schema([("json", pa.string())])
        elif self.flatten == "struct":
            try:  # every record's keys (a table from a list takes the first record's only)
                inferred = pa.array(rows).type
                schema = pa.schema([inferred.field(n) for n in names])
            except (pa.ArrowInvalid, pa.ArrowTypeError):
                raise _bad(
                    "JSON_TYPE_CONFLICT",
                    f"{label}: the values of a field do not share one type",
                    "Read it with json={'flatten': 'dotted'} (a column of mixed values becomes "
                    "text), or set the types with json={'types': {...}}.",
                ) from None
        else:
            types = [self._column_type(n, [r.get(n) for r in rows]) for n in names]
            schema = pa.schema(list(zip(names, types, strict=True)))
        self.names = schema.names
        return self._typed(schema, label)

    def _same_keys(self, index: int, row: dict[str, Any], names: Sequence[str]) -> None:
        """A later file's record may not have a key the first file lacks (SCHEMA_MISMATCH)."""
        if index == self.first:
            return
        extra = [k for k in row if k not in names]
        if extra:
            first, item = self.inputs[self.first], self.inputs[index]
            same_columns(first, item, names, [*names, *extra])

    def ended(self, index: int) -> None:
        """After a file's last record: a later file of a pattern has every key the first
        file has, in some record (SCHEMA_MISMATCH otherwise)."""
        if index != self.first:
            got = list(self._keys.get(index, {}))
            same_columns(self.inputs[self.first], self.inputs[index], self.names, got)

    def _typed(self, schema: pa.Schema, label: str) -> pa.Schema:
        """`schema` with the columns `types` names set to their types."""
        import pyarrow as pa

        names = schema.names
        for name in self.options.types:
            if name not in names:
                near = difflib.get_close_matches(name, names, n=1)
                raise _bad(
                    "COLUMN_NOT_FOUND",
                    f"{label} has no column `{name}`, which json types names",
                    (f"Did you mean `{near[0]}`? " if near else "")
                    + f"The columns of the first {self.options.sample_rows:_} records: "
                    f"{', '.join(names)} (a key first seen later needs a larger sample_rows).",
                )
        types = {n: arrow_type(t) for n, t in self.options.types.items()}
        return pa.schema([pa.field(f.name, types.get(f.name, f.type)) for f in schema])

    def _column_type(self, name: str, values: list[Any]) -> pa.DataType:
        import pyarrow as pa

        kinds = {_kind(v) for v in values if v is not None}
        if not kinds:
            return pa.string()
        if kinds == {"bool"}:
            return pa.bool_()
        if kinds <= {"int", "decimal"}:
            ints = [v for v in values if _kind(v) == "int"]
            if kinds == {"int"} and all(INT64[0] <= v <= INT64[1] for v in ints):
                return pa.int64()
            # 38 digits, as CSV's: only the scale comes from the values, so one recurring
            # load's days give one type (a precision from the day's values would not append)
            decimals = [Decimal(v) for v in values if v is not None]
            scale = max(0, max(-d.as_tuple().exponent for d in decimals))
            digits = max(len(d.as_tuple().digits) + d.as_tuple().exponent for d in decimals)
            if max(digits, 1) + scale > 38:
                self._widened(name, "more than 38 digits; read as text")
                return pa.string()
            if kinds != {"decimal"}:
                self._widened(
                    name,
                    "whole numbers and decimals (or whole numbers past int64); read as "
                    f"decimal128(38, {scale})",
                )
            return pa.decimal128(38, scale)
        if kinds in ({"str"}, {"nested"}):  # lists and objects are read as JSON text
            return pa.string()
        self._widened(name, f"mixed {', '.join(sorted(kinds))}; read as text")
        return pa.string()

    def _widened(self, name: str, what: str) -> None:
        self.warn(
            Issue(
                "JSON_TYPE_WIDENED",
                f"`{name}`: {what}",
                f"Set its type with json={{'types': {{{name!r}: '...'}}}} if another fits.",
            )
        )

    def batch(self, records: list[_Record], schema: pa.Schema) -> pa.RecordBatch:
        """The records of one input as a batch of `schema`."""
        import pyarrow as pa

        index = records[0].index
        label = self.inputs[index].label
        rows = [self.row(r, label) for r in records]
        names = set(schema.names)
        keys = self._keys.setdefault(index, {})
        for record, row in zip(records, rows, strict=True):
            self._same_keys(index, row, schema.names)
            keys.update(dict.fromkeys(row))
            extra = sorted(set(row) - names)
            if extra:
                raise _bad(
                    "SCHEMA_DRIFT",
                    f"{label}, {record.where}: "
                    + ", ".join(f"`{k}`" for k in extra[:10])
                    + " not in the records the types were taken from",
                    f"Raise json={{'sample_rows': ...}} (now {self.options.sample_rows:_}) so "
                    "the sample holds every key.",
                )
        if self.flatten == "struct":
            try:
                return pa.RecordBatch.from_pylist(rows, schema=schema)
            except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
                pairs = zip(records, rows, strict=True)
                bad = next((r for r, row in pairs if not _fits(row, schema)), records[0])
                raise _drift(label, bad, None) from None
        arrays = []
        for field in schema:
            values = [row.get(field.name) for row in rows]
            text = field.name in self.options.types  # only a type set from text is cast
            try:
                arrays.append(_array(values, field.type, text))
            except (pa.ArrowException, OverflowError):
                pairs = zip(records, values, strict=True)
                bad = next((r for r, v in pairs if not _fits_one(v, field, text)), records[0])
                raise _drift(label, bad, field) from None
        return pa.RecordBatch.from_arrays(arrays, schema=schema)


def _array(values: list[Any], type_: pa.DataType, text: bool) -> pa.Array:
    """`values` as an Arrow array of `type_`: text for a text column (nested values as JSON),
    exact decimals (one that would round fails). Text is cast to another type only when
    `text` (the column's type was set with `types`, e.g. dates written as text): a column
    the sample made numeric never turns "0012" into 12."""
    import pyarrow as pa
    import pyarrow.compute as pc

    converted = [_convert(v, type_) for v in values]
    try:
        return pa.array(converted, type=type_)
    except (pa.ArrowInvalid, pa.ArrowTypeError):
        if not text or not all(isinstance(v, str) for v in converted if v is not None):
            raise
        return pc.cast(pa.array(converted, pa.string()), type_)


def _fits_one(value: Any, field: pa.Field, text: bool) -> bool:
    import pyarrow as pa

    try:
        _array([value], field.type, text)
    except (pa.ArrowException, OverflowError):
        return False
    return True


def _fits(row: dict[str, Any], schema: pa.Schema) -> bool:
    import pyarrow as pa

    try:
        pa.RecordBatch.from_pylist([row], schema=schema)
    except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
        return False
    return True


def _convert(value: Any, type_: pa.DataType) -> Any:
    import pyarrow as pa

    if value is None:
        return None
    if pa.types.is_string(type_):
        if isinstance(value, str):
            return value
        if isinstance(value, Decimal | int) and not isinstance(value, bool):
            return str(value)
        return json.dumps(value, ensure_ascii=False, default=str)
    if pa.types.is_decimal(type_) and _kind(value) in ("int", "decimal"):
        quantum = Decimal(1).scaleb(-type_.scale)
        # the column's own precision (up to 38 digits; the default context has 28), and a
        # value that would round or needs more digits fails: it does not fit the column
        try:
            with localcontext(prec=type_.precision) as exact:
                exact.traps[Inexact] = True
                return Decimal(value).quantize(quantum)
        except (InvalidOperation, Inexact):
            raise OverflowError("does not fit") from None
    return value


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, Decimal):
        return "decimal"
    if isinstance(value, str):
        return "str"
    return "nested"


def _drift(label: str, record: _Record, field: pa.Field | None) -> DeboxError:
    what = "a value" if field is None else f"`{field.name}`"
    return _bad(
        "SCHEMA_DRIFT",
        f"{label}, {record.where}: {what} does not fit the type taken from the sample"
        + ("" if field is None else f" ({field.type})"),
        "Raise json={'sample_rows': ...} so the sample holds such values, or set the type "
        "with json={'types': {...}} ('string' reads anything).",
    )


def _no_path(item: Input, path: list[str], depth: int, document: Any) -> DeboxError:
    where = ".".join(path[:depth]) or "the top"
    keys = list(document) if isinstance(document, dict) else []
    near = difflib.get_close_matches(path[depth], keys, n=1)
    return _bad(
        "RECORD_PATH_NOT_FOUND",
        f"{item.label}: no `{path[depth]}` at {where} (records={'.'.join(path)!r})",
        (f"Did you mean `{near[0]}`? " if near else "")
        + (
            f"Keys at {where}: {', '.join(f'`{k}`' for k in keys[:20])}."
            if keys
            else f"There is no object at {where} to look in."
        ),
    )


def _not_records(item: Input, document: Any, named: bool) -> DeboxError:
    lists = _lists(document)
    if lists:
        hint = f"Name the list of records: json={{'records': {lists[0]!r}}}" + (
            f" (lists: {', '.join(lists[:5])})." if len(lists) > 1 else "."
        )
    else:
        hint = "A JSON file holds a list of objects, or an object with one inside (records=)."
    where = "records names" if named else "the file holds"
    return _bad("NOT_RECORDS", f"{item.label}: {where} no list of records", hint)


def _lists(document: Any, prefix: str = "", depth: int = 0) -> list[str]:
    """The dotted paths of the lists inside `document`, three objects deep at most."""
    found: list[str] = []
    if isinstance(document, dict) and depth < 3:
        for key, value in document.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, list):
                found.append(path)
            else:
                found.extend(_lists(value, path, depth + 1))
    return found


def _bad(code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, code, message, hint)
