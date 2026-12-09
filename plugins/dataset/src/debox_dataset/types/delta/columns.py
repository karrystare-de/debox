"""Column types as Delta keeps them, and which new rows fit a table's columns.

Delta has fewer types than Arrow, so a first write keeps some as others (`stored`): every
timestamp in microseconds (an aware one in UTC), an unsigned integer as the signed one a size
wider, views, large and fixed types as the plain ones, date64 as date32, decimal32/64 as
decimal128, and a dictionary as its values. Delta has no type for the rest (`held`: float16,
time, duration, interval, a decimal of more than 38 digits, unions and others), so a column
of one is refused before deltalake sees it (TYPE_NOT_IN_DELTA).

An append takes the rows a first write took, and the lossless widenings of them (`fits`):
deltalake would cast an appended column to the table's type, also when that changes the
value (1.5 into int64 is 1, a number into text is text).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING

from debox.core.errors import DeboxError, ErrorCategory

if TYPE_CHECKING:
    import pyarrow as pa

MAX_DIGITS = 38  # decimal128's most digits, and Delta's: such a column cannot widen
_SIGNED_BITS = {8: 16, 16: 32, 32: 64, 64: 64}  # an unsigned integer's bits: Delta's signed


def stored(type_: pa.DataType) -> pa.DataType:
    """The type Delta keeps for a column of `type_`, as a first write makes it; `type_`
    itself when Delta keeps it as it is, or has none for it (see `held`)."""
    return _retyped(type_, _kept)


def held(type_: pa.DataType) -> bool:
    """Whether Delta has a type for `type_`, a type `stored` gives: null, bool, a signed
    integer, float32/64, string, binary, date32, a timestamp in microseconds, a decimal of at
    most 38 digits, and lists, maps and structs of those. deltalake refuses any other
    (float16, time, duration, interval, decimal256(76, 2), a union) with an error that names
    no column, so `Fit` refuses it first."""
    import pyarrow as pa

    t = pa.types
    if t.is_struct(type_):
        return all(held(field.type) for field in type_)
    if t.is_map(type_):
        return held(type_.key_type) and held(type_.item_type)
    if t.is_list(type_):
        return held(type_.value_type)
    if t.is_timestamp(type_):
        return type_.unit == "us"
    if t.is_decimal128(type_):
        return type_.precision <= MAX_DIGITS
    leaves = (t.is_null, t.is_boolean, t.is_signed_integer, t.is_float32, t.is_float64)
    plain = (t.is_string, t.is_binary, t.is_date32)
    return any(kind(type_) for kind in (*leaves, *plain))


def _kept(type_: pa.DataType) -> pa.DataType:
    """`stored` for a type outside lists, maps, structs and dictionaries."""
    import pyarrow as pa

    t = pa.types
    if t.is_timestamp(type_):
        return pa.timestamp("us", "UTC" if type_.tz else None)
    if t.is_unsigned_integer(type_):
        return pa.type_for_alias(f"int{_SIGNED_BITS[type_.bit_width]}")
    if t.is_large_string(type_) or t.is_string_view(type_):
        return pa.string()
    if t.is_large_binary(type_) or t.is_binary_view(type_) or t.is_fixed_size_binary(type_):
        return pa.binary()
    if t.is_date64(type_):
        return pa.date32()
    if t.is_decimal(type_) and not t.is_decimal128(type_) and type_.precision <= MAX_DIGITS:
        return pa.decimal128(type_.precision, type_.scale)
    return type_


def _retyped(type_: pa.DataType, leaf: Callable[[pa.DataType], pa.DataType]) -> pa.DataType:
    """`type_` with `leaf` applied to each type in it that is not a list, map, struct or
    dictionary; a dictionary becomes its values' type, and every kind of list a plain one."""
    import pyarrow as pa

    t = pa.types
    if t.is_dictionary(type_):
        return _retyped(type_.value_type, leaf)
    if t.is_struct(type_):
        return pa.struct([field.with_type(_retyped(field.type, leaf)) for field in type_])
    if t.is_map(type_):
        item = type_.item_field.with_type(_retyped(type_.item_type, leaf))
        return pa.map_(_retyped(type_.key_type, leaf), item, keys_sorted=type_.keys_sorted)
    if _is_list(type_):
        return pa.list_(type_.value_field.with_type(_retyped(type_.value_type, leaf)))
    return leaf(type_)


def fits(given: pa.DataType, column: pa.DataType) -> bool:
    """Whether an appended column of type `given` goes into a table's column of type
    `column` with every value kept: the type Delta keeps for it (`stored`) is the column's,
    or widens into it without loss.

    A widening is an integer into a wider one of its sign; a float into one as wide or
    wider; a decimal into one with at least its scale and its whole digits (an integer is a
    decimal of its whole digits: int64 has 19); a timestamp into one of its zone, or of any
    zone when both have one (the same instant); dictionaries, lists, maps and structs whose
    parts fit; and an all-null column into any. No integer fits a float (a float holds 24 or
    53 bits of one), and number and text never mix.

    A decimal column of `MAX_DIGITS` cannot be widened, so it takes a decimal of a smaller
    scale or an integer even when its whole digits are fewer; an unsigned integer also fits
    a signed column of its own width (tables made before Delta's types were chosen here hold
    such columns). The write's cast refuses a value too large for the column in both."""
    import pyarrow as pa

    t = pa.types
    if t.is_dictionary(given):
        return fits(given.value_type, column)
    if t.is_struct(given) and t.is_struct(column):
        theirs = {field.name: field.type for field in column}
        names = {field.name for field in given}
        return names == set(theirs) and all(fits(f.type, theirs[f.name]) for f in given)
    if t.is_map(given) and t.is_map(column):
        return fits(given.key_type, column.key_type) and fits(given.item_type, column.item_type)
    if _is_list(given) and _is_list(column):
        return fits(given.value_type, column.value_type)
    if t.is_unsigned_integer(given) and t.is_signed_integer(column):
        return column.bit_width >= given.bit_width
    return _widens(stored(given), column)


def _widens(given: pa.DataType, column: pa.DataType) -> bool:
    """`fits` for a type Delta keeps, outside lists, maps and structs."""
    import pyarrow as pa

    t = pa.types
    if given.equals(column) or t.is_null(given):
        return True
    if t.is_integer(given) and t.is_integer(column):
        if t.is_signed_integer(given) == t.is_signed_integer(column):
            return column.bit_width >= given.bit_width
        return t.is_signed_integer(column) and column.bit_width > given.bit_width
    if t.is_floating(given) and t.is_floating(column):
        return column.bit_width >= given.bit_width
    if t.is_decimal128(column) and (t.is_decimal128(given) or t.is_integer(given)):
        whole, scale = _digits(given)
        room = column.precision - column.scale >= whole or column.precision == MAX_DIGITS
        return column.scale >= scale and room
    if t.is_timestamp(given) and t.is_timestamp(column):
        zones = given.tz == column.tz or bool(given.tz and column.tz)
        return given.unit == column.unit and zones
    return False


def _digits(type_: pa.DataType) -> tuple[int, int]:
    """A decimal's whole digits and scale; an integer's whole digits (the most its values
    have) and 0."""
    import pyarrow as pa

    if pa.types.is_integer(type_):
        signed = pa.types.is_signed_integer(type_)
        return len(str(2 ** (type_.bit_width - signed))), 0
    return type_.precision - type_.scale, type_.scale


def _is_list(type_: pa.DataType) -> bool:
    import pyarrow as pa

    t = pa.types
    return t.is_list(type_) or t.is_large_list(type_) or t.is_fixed_size_list(type_) or _view(type_)


def _view(type_: pa.DataType) -> bool:
    import pyarrow as pa

    return pa.types.is_list_view(type_) or pa.types.is_large_list_view(type_)


def _holds(type_: pa.DataType, kind: Callable[[pa.DataType], bool]) -> bool:
    """Whether `type_` is of `kind`, or holds one in a list, map, struct or dictionary."""
    import pyarrow as pa

    t = pa.types
    if kind(type_):
        return True
    if t.is_dictionary(type_):
        return _holds(type_.value_type, kind)
    if t.is_struct(type_):
        return any(_holds(field.type, kind) for field in type_)
    if t.is_map(type_):
        return _holds(type_.key_type, kind) or _holds(type_.item_type, kind)
    return _is_list(type_) and _holds(type_.value_type, kind)


def _unview(values: pa.Array) -> pa.Array:
    """`values` with every list view in it made a plain list, and every dictionary decoded,
    values kept. pyarrow casts a list view wrong (26.0.1: an invalid offsets buffer, or
    `[[1]]` read back as `[[]]`), and decodes no dictionary of string or binary views (no
    `take` kernel), so neither reaches a cast."""
    import pyarrow as pa
    import pyarrow.compute as pc

    type_ = values.type
    if not _holds(type_, _view_or_dictionary):
        return values
    if pa.types.is_dictionary(type_):
        return _decoded(values)
    mask = values.is_null()
    if pa.types.is_struct(type_):
        children = [_unview(child) for child in values.flatten()]
        fields = [field.with_type(child.type) for field, child in zip(type_, children, strict=True)]
        return pa.StructArray.from_arrays(children, fields=fields, mask=mask)
    if pa.types.is_map(type_):
        offsets, keys, items = _map_parts(values)
        return pa.MapArray.from_arrays(offsets, _unview(keys), _unview(items), mask=mask)
    lengths = pc.fill_null(pc.list_value_length(values), 0)
    zero = pa.array([0], pa.int32())
    offsets = pa.concat_arrays([zero, pc.cumulative_sum(lengths).cast(pa.int32())])
    inner = _unview(values.flatten())  # the slice's values, without those behind a null
    listed = pa.list_(type_.value_field.with_type(inner.type))
    return pa.ListArray.from_arrays(offsets, inner, type=listed, mask=mask)


def _decoded(values: pa.DictionaryArray) -> pa.Array:
    """A dictionary column's values, row by row: the dictionary's own values are made plain
    first (views cast to string and binary), then looked up by the indices, so a null in
    either, and a slice's offset, are kept."""
    import pyarrow as pa

    words = _unview(values.dictionary)
    words = words.cast(_retyped(words.type, _unviewed), safe=True)
    return pa.DictionaryArray.from_arrays(values.indices, words).dictionary_decode()


def _view_or_dictionary(type_: pa.DataType) -> bool:
    import pyarrow as pa

    return _view(type_) or pa.types.is_dictionary(type_)


def _unviewed(type_: pa.DataType) -> pa.DataType:
    import pyarrow as pa

    if pa.types.is_string_view(type_):
        return pa.string()
    return pa.binary() if pa.types.is_binary_view(type_) else type_


def _map_parts(values: pa.MapArray) -> tuple[pa.Array, pa.Array, pa.Array]:
    """A map array's offsets (from 0), keys and items: no kernel flattens a map."""
    import pyarrow.compute as pc

    ends = values.offsets
    first, last = ends[0].as_py(), ends[-1].as_py()
    entries = values.values.slice(first, last - first)
    return pc.subtract(ends, first), entries.field(0), entries.field(1)


def _nanos(type_: pa.DataType) -> bool:
    import pyarrow as pa

    return pa.types.is_timestamp(type_) and type_.unit == "ns"


def _micros(type_: pa.DataType) -> pa.DataType:
    import pyarrow as pa

    return pa.timestamp("us", type_.tz) if _nanos(type_) else type_


def _as_decimal(type_: pa.DataType) -> pa.DataType:
    import pyarrow as pa

    return pa.decimal128(MAX_DIGITS, 0) if pa.types.is_integer(type_) else type_


def _sub_micros(values: pa.Array) -> int:
    """How many ns timestamps in `values` (also in its lists, maps and structs) have a part
    below the microsecond."""
    import pyarrow as pa
    import pyarrow.compute as pc

    type_ = values.type
    if _nanos(type_):
        ns = values.cast(pa.int64())
        whole = pc.multiply(pc.divide(ns, 1000), 1000)
        return pc.sum(pc.not_equal(ns, whole)).as_py() or 0
    if pa.types.is_struct(type_):
        return sum(_sub_micros(child) for child in values.flatten())
    if pa.types.is_map(type_):
        _, keys, items = _map_parts(values)
        return _sub_micros(keys) + _sub_micros(items)
    return _sub_micros(values.flatten()) if _is_list(type_) else 0


class Fit:
    """The types new rows are written as, and each batch cast to them: for a column the
    table has (an append), the table's own type; otherwise the type Delta keeps for it
    (`stored`). Nothing changes on the way in, unseen:

    - a null in a column the table requires, or in a struct field it requires where the
      struct is there, is NULL_IN_REQUIRED_COLUMN, named by its path (`s.t.x`); with no
      table to append to (a first write, an overwrite), what the rows' own schema requires,
      as the table will (deltalake would keep such a struct as a null one, its other
      fields lost);
    - a timestamp's part below the microsecond is cut, as Delta keeps no less, and counted
      in `truncated` (TIMESTAMP_TRUNCATED), the one change a write makes;
    - any other value the safe cast would change is VALUE_DOES_NOT_FIT.

    A column of a type Delta has none for is TYPE_NOT_IN_DELTA, here, before a row is read;
    so is a cast pyarrow has no kernel for. No error holds a value: pyarrow's message does, so
    it is never used."""

    def __init__(self, table: str, given: pa.Schema, current: pa.Schema | None) -> None:
        import pyarrow as pa

        unheld = [(field.name, field.type) for field in given if not held(stored(field.type))]
        if unheld:  # all at once: one retry can cast them all
            raise _not_in_delta(unheld)
        theirs = {} if current is None else {field.name: field.type for field in current}
        fields = [
            field.with_type(theirs[field.name] if field.name in theirs else stored(field.type))
            for field in given
        ]
        self.schema: pa.Schema = pa.schema(fields, metadata=given.metadata)
        self.table = table
        self.own = current is None  # the rows' own schema is the table's
        required = _required(given if current is None else current)
        self.required: tuple[tuple[str, ...], ...] = tuple(sorted(required))
        self.truncated: dict[str, int] = {}

    def require(self, rows: pa.Table | pa.RecordBatch, *, every: bool) -> None:
        """NULL_IN_REQUIRED_COLUMN when a column or struct field the table requires has a
        null in `rows` (with no table, their own schema's); `every` when they are all the
        rows, so the count is theirs."""
        for path in self.required:
            indices = rows.schema.get_all_field_indices(path[0])
            nulls = sum(_missing(rows.column(i), path[1:]) for i in indices)
            if nulls:
                raise _null_in_required(self.table, path, nulls, every=every, own=self.own)

    def __call__(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        import pyarrow as pa

        self.require(batch, every=False)
        if batch.schema.equals(self.schema):
            return batch
        columns = [
            self._column(field.name, values, to.type)
            for values, field, to in zip(batch.columns, batch.schema, self.schema, strict=True)
        ]
        return pa.RecordBatch.from_arrays(columns, schema=self.schema)

    def _column(self, name: str, values: pa.Array, to: pa.DataType) -> pa.Array:
        import pyarrow as pa

        given = values.type
        if given.equals(to):
            return values
        try:
            values = _unview(values)
            if _holds(values.type, _nanos):
                cut = _sub_micros(values)
                if cut:
                    self.truncated[name] = self.truncated.get(name, 0) + cut
                values = values.cast(_retyped(values.type, _micros), safe=False)
            if _holds(values.type, pa.types.is_integer) and _holds(to, pa.types.is_decimal):
                # pyarrow refuses int64 into decimal128(38, 20) outright, even for 5
                values = values.cast(_retyped(values.type, _as_decimal), safe=True)
            return _cast(values, to)
        except pa.ArrowInvalid:
            raise _does_not_fit(self.table, name, given, to) from None
        except pa.ArrowNotImplementedError:  # the type, not a value: no kernel casts it
            raise _not_in_delta([(name, given)]) from None


def _cast(values: pa.Array, to: pa.DataType) -> pa.Array:
    """`values` cast to `to` with a safe cast; a struct field by field, into `to`'s fields
    with its own nulls kept. A field `to` requires can hold a null under a null struct
    (Parquet puts one there), where nothing is missing; pyarrow's cast, and its view,
    refuse such a field, and `Fit.require` has already refused one that is missing."""
    import pyarrow as pa

    if not (pa.types.is_struct(values.type) and pa.types.is_struct(to)):
        return values.cast(to, safe=True)
    children = [_cast(values.field(field.name), field.type) for field in to]
    return pa.StructArray.from_arrays(children, fields=list(to), mask=values.is_null())


def _does_not_fit(table: str, column: str, given: pa.DataType, to: pa.DataType) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "VALUE_DOES_NOT_FIT",
        f"a value in {column} ({given}) doesn't fit {table}'s {to} column; nothing was written",
        "Write it as a wider type (for a file, its `types` option), or replace the table with "
        "--mode overwrite.",
    )


def _not_in_delta(columns: list[tuple[str, pa.DataType]]) -> DeboxError:
    """TYPE_NOT_IN_DELTA naming every column and its type: `t is time64[us] and d is
    duration[us]`."""
    said = [f"{name} is {type_}" for name, type_ in columns]
    listed = said[0] if len(said) == 1 else f"{', '.join(said[:-1])} and {said[-1]}"
    return DeboxError(
        ErrorCategory.UNSUPPORTED,
        "TYPE_NOT_IN_DELTA",
        f"{listed}, which a lake table can't hold",
        "Cast them first: for a CSV, Excel, JSON or XML file, its `types` option (e.g. a time "
        "of day as `string`); for a Parquet file or a table you pass, cast the columns before "
        "you write them; or leave them out.",
    )


def _required(fields: Iterable[pa.Field], path: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """The path of each column the table requires, and of each field it requires inside a
    struct, at any depth: `("s", "t", "x")`."""
    import pyarrow as pa

    for field in fields:
        here = (*path, field.name)
        if not field.nullable:
            yield here
        if pa.types.is_struct(field.type):
            yield from _required(field.type, here)


def _missing(values: pa.Array | pa.ChunkedArray, path: tuple[str, ...]) -> int:
    """How many rows of a column have no value at `path` (struct fields in it; none: the
    column itself) where every struct on the way is there: a null struct misses nothing.
    A column that is no struct there is left to the cast."""
    import pyarrow as pa
    import pyarrow.compute as pc

    if not path:
        return values.null_count
    parent = values
    for name in path[:-1]:
        if not pa.types.is_struct(parent.type):
            return 0
        parent = pc.struct_field(parent, name)  # null where a struct on the way is
    if not pa.types.is_struct(parent.type):
        return 0
    child = pc.struct_field(parent, path[-1])
    return pc.sum(pc.and_(pc.is_null(child), pc.is_valid(parent))).as_py() or 0


def _null_in_required(
    table: str, path: tuple[str, ...], nulls: int, *, every: bool, own: bool
) -> DeboxError:
    """`own` when the rows' own schema requires the value (a first write, an overwrite):
    replacing the table would not help, the schema would."""
    rows = f"{nulls} row has" if nulls == 1 else f"{nulls} rows have"
    counted = f"{'' if every else 'at least '}{rows} none"
    name = ".".join(path)
    kind = "column" if len(path) == 1 else "field"
    if own:
        return DeboxError(
            ErrorCategory.INVALID_INPUT,
            "NULL_IN_REQUIRED_COLUMN",
            f"the rows' own schema requires their {name} {kind}, and {counted}; nothing was "
            f"written to {table}",
            f"Fill or drop the rows with no {name}, or make {name} nullable in the schema of "
            "the rows you write.",
        )
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "NULL_IN_REQUIRED_COLUMN",
        f"{table}'s {name} {kind} is required, and {counted}; nothing was written",
        f"Fill or drop the rows with no {name}, or replace the table with --mode overwrite.",
    )
