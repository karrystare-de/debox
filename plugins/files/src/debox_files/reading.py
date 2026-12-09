"""What every reader shares (light: pyarrow only, imported where it is used).

A reader is a function `read(inputs, options, config, warn)` in `types/<format>/reader.py`
(`config` is the module's FilesConfig: `fetch_size` rows a batch, and the size limits). It
yields `(index, batch)`: the batches of each input in order, tagged with the input's index,
all with one schema (the first file's columns, in its order), and at least one batch, empty,
when there are no rows. It reports what it met without stopping through `warn`, and fails
with a DeboxError whose message names the file, the column and the row, never a value.

`rows` then picks the `columns` asked for and adds the file column.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, Protocol

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.paths import held_open
from debox.dispatch.files import TYPE_NAMES
from debox_files.sources import Input

if TYPE_CHECKING:
    import pyarrow as pa

Warn = Callable[[Issue], None]
Tagged = Iterator[tuple[int, "pa.RecordBatch"]]
INT64 = (-(2**63), 2**63 - 1)  # the whole numbers int64 holds
# what `unreadable` says to do: about a file held open, one the user may not read, or else
HELD_OPEN_HINT = (
    "Close the program that has it open (Excel holds a file it shows), then read it again."
)
NOT_READABLE_HINT = "Make the file readable to you, then read it again."
FORMAT_HINT = (
    "Check that the file is complete and in the format its name says; pass format= if the "
    "extension is wrong."
)
# a file with no format option to pass: an archive, or what files.show looks at
BROKEN_HINT = (
    "Check that the file is complete and in the format its name says (a copy that stopped "
    "part way is broken)."
)


class FromInput(Protocol):
    """A record or a row a reader made, and the input it came from."""

    @property
    def index(self) -> int: ...


def chunks[Item: FromInput](items: Iterable[Item], size: int) -> Iterator[list[Item]]:
    """`items` in lists of `size` at most, each from one input: a batch names one file."""
    chunk: list[Item] = []
    for item in items:
        if chunk and (len(chunk) >= size or item.index != chunk[0].index):
            yield chunk
            chunk = []
        chunk.append(item)
    if chunk:
        yield chunk


def rows(
    tagged: Tagged,
    inputs: Sequence[Input],
    columns: Sequence[str] | None,
    file_column: str | None,
) -> Iterator[pa.RecordBatch]:
    """The reader's batches with only `columns` (all when None), in that order, and a
    `file_column` naming each row's file. The names are checked against the first batch:
    COLUMN_NOT_FOUND with close names, FILE_COLUMN_CLASH when the data has the file column."""
    import pyarrow as pa

    checked = False
    for index, batch in tagged:
        if not checked:
            _check_names(batch.schema.names, columns, file_column, inputs[index].label)
            checked = True
        if columns is not None:
            batch = batch.select(list(columns))
        if file_column is not None:
            label = pa.array([inputs[index].label] * batch.num_rows, pa.string())
            batch = batch.append_column(pa.field(file_column, pa.string()), label)
        yield batch


def _check_names(
    names: Sequence[str], columns: Sequence[str] | None, file_column: str | None, label: str
) -> None:
    for name in columns or ():
        if name not in names:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "COLUMN_NOT_FOUND",
                f"{label} has no column `{name}`",
                near_column(name, names) + f"The file has {_columns(len(names))}.",
            )
    if file_column is not None and file_column in (columns if columns is not None else names):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "FILE_COLUMN_CLASH",
            f"{label} already has a column `{file_column}`, the name add_file_column gives",
            "Rename the column, or drop add_file_column (or give it another name, e.g. "
            "add_file_column='_source_file').",
        )


def column_names(header: Sequence[str | None] | None, count: int) -> tuple[list[str], list[str]]:
    """The columns' names: the header's; `column_N` for a column without one (every column,
    with no header); `a_2` for a second `a`. And the names that differ from the header."""
    names: list[str] = []
    renamed: list[str] = []
    for i in range(count):
        given = header[i] if header is not None and i < len(header) else None
        base = given if given and given.strip() else f"column_{i + 1}"
        name, n = base, 2
        while name in names:
            name, n = f"{base}_{n}", n + 1
        names.append(name)
        if header is not None and name != given:
            renamed.append(name)
    return names, renamed


def near_column(name: str, names: Sequence[str]) -> str:
    """The hint's "Did you mean `amount`? " for a close name, else nothing. Only a close name
    is ever given: a file with no header row read with one takes its first row for the names, so
    the whole list could be values (card numbers)."""
    near = difflib.get_close_matches(name, names, n=1)
    return f"Did you mean `{near[0]}`? " if near else ""


def _columns(count: int) -> str:
    return f"{count} column" + ("" if count == 1 else "s")


def same_columns(
    first: Input,
    item: Input,
    want: Sequence[str],
    got: Sequence[str],
    *,
    no_header: str | None = None,
) -> None:
    """A file of a pattern must have the first file's columns (in any order):
    SCHEMA_MISMATCH naming the file and the columns that differ. Files that share no
    column are named without any: their names may be values, from files with no header row
    (whose option `no_header` gives, `csv={'header': False}`, as a cause in the hint)."""
    missing = [n for n in want if n not in got]
    extra = [n for n in got if n not in want]
    if not missing and not extra:
        return
    if not set(want) & set(got):
        cause = (
            f" Files with no header row share no column names: read them with {no_header}."
            if no_header
            else ""
        )
        raise _mismatch(f"{item.label} shares no column with {first.label}", cause)
    parts = [f"has no {_names(missing)}"] if missing else []
    parts += [f"has {_names(extra)}, which {first.label} has not"] if extra else []
    raise _mismatch(f"{item.label} {' and '.join(parts)}")


def same_type(first: Input, item: Input, column: str, want: object, got: object) -> None:
    """A column of a pattern's file must have the type it has in the first file."""
    if got != want:
        raise _mismatch(f"{item.label} has `{column}` as {got}, and {first.label} as {want}")


def _names(names: Sequence[str]) -> str:
    return ("column " if len(names) == 1 else "columns ") + ", ".join(f"`{n}`" for n in names)


def _mismatch(message: str, cause: str = "") -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "SCHEMA_MISMATCH",
        f"the files do not share one set of columns: {message}",
        "Every file a pattern matches is read as one table: read the odd file on its own, "
        "or narrow the pattern to the files that match." + cause,
    )


def unreadable(
    code: str, label: str, exc: BaseException, broken_hint: str = FORMAT_HINT
) -> DeboxError:
    """A file the reader could not read: the exception's type only, never its message (a
    parser's message can quote the file's content). A type named only `error` is named with
    its module (`zlib.error`). The hint says what to do: close the program that holds the
    file open (`held_open`, as storage tells it), make it readable, or else `broken_hint`
    (check its format)."""
    kind = type(exc).__name__
    if kind == "error":
        kind = f"{type(exc).__module__}.error"
    if held_open(exc):
        category, hint = ErrorCategory.RESOURCE, HELD_OPEN_HINT
    elif isinstance(exc, PermissionError):
        category, hint = ErrorCategory.PERMISSION, NOT_READABLE_HINT
    else:
        category, hint = ErrorCategory.INVALID_INPUT, broken_hint
    return DeboxError(category, code, f"{label} could not be read ({kind})", hint)


def unsafe_xml(label: str, hint: str) -> DeboxError:
    """XML that declares entities or points at an outside resource, which defusedxml refuses:
    an entity can expand without limit (a billion laughs), an outside one read another file.
    Neither the entity's name nor its text is named: both come from the file."""
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "XML_UNSAFE",
        f"{label} declares XML entities or refers to an outside resource, which are never "
        "read: they can expand without limit or read other files",
        hint,
    )


# -- text into a type (CSV, and the columns XML's `types` names) -------------------------

TRUE = ("true", "t", "yes", "1")
FALSE = ("false", "f", "no", "0")


class CastFailed(Exception):
    """Text that does not cast: `at` is the index of the first value that does not fit, or
    None when no text casts to the type at all."""

    def __init__(self, at: int | None) -> None:
        super().__init__(at)
        self.at = at


def cast_text(column: pa.Array, type_: pa.DataType) -> pa.Array:
    """Text `column` as `type_`, each value trimmed first (unless the type keeps text as it
    is: binary, large_string): pyarrow's cast, with true/false, t/f, yes/no and 1/0 as
    booleans and times of day as times. CastFailed names the first value that does not fit."""
    import pyarrow as pa
    import pyarrow.compute as pc

    values = column if _keeps_text(type_) else pc.utf8_trim_whitespace(column)
    try:
        return _cast(values, type_)
    except pa.ArrowNotImplementedError:
        raise CastFailed(None) from None
    except pa.ArrowException:
        raise CastFailed(_first_bad(values, type_)) from None


def casts(values: pa.Array, type_: pa.DataType) -> bool:
    """Whether every one of text `values` casts to `type_` as `cast_text` casts it."""
    import pyarrow as pa

    try:
        _cast(values, type_)
    except pa.ArrowException:
        return False
    return True


def _cast(values: pa.Array, type_: pa.DataType) -> pa.Array:
    import pyarrow as pa
    import pyarrow.compute as pc

    if pa.types.is_boolean(type_):
        lower = pc.utf8_lower(values)
        true = pc.is_in(lower, value_set=pa.array(TRUE))
        false = pc.is_in(lower, value_set=pa.array(FALSE))
        if pc.any(pc.and_(pc.is_valid(values), pc.invert(pc.or_(true, false)))).as_py():
            raise pa.ArrowInvalid("a value is not a boolean")
        return pc.if_else(true, True, pc.if_else(false, False, pa.scalar(None, pa.bool_())))
    if pa.types.is_time(type_):  # pyarrow casts no text to a time: read it as one on 1970-01-01
        stamps = pc.binary_join_element_wise("1970-01-01T", values, "")
        return pc.cast(pc.cast(stamps, pa.timestamp(type_.unit)), type_)
    return pc.cast(values, type_)


def _first_bad(values: pa.Array, type_: pa.DataType) -> int:
    """The index of the first value that does not cast (the whole array does not)."""
    good, bad = 0, len(values)  # values[:good] casts, values[:bad] does not
    while bad - good > 1:
        middle = (good + bad) // 2
        if casts(values.slice(0, middle), type_):
            good = middle
        else:
            bad = middle
    return bad - 1


def _keeps_text(type_: pa.DataType) -> bool:
    import pyarrow as pa

    t = pa.types
    return t.is_large_string(type_) or t.is_binary(type_) or t.is_large_binary(type_)


def cast_failed(code: str, label: str, field: pa.Field, what: str, block: str) -> DeboxError:
    """`code` (CSV_CAST_FAILED, XML_CAST_FAILED) for a column `types` set: the file, the
    column, its type and where (`what`), never the value."""
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        code,
        f"{label}, column `{field.name}` as {field.type}: {what}",
        f"Read the column as text: {block}={{'types': {{{field.name!r}: 'string'}}}}, or fix "
        f"the file. Types text can become: {', '.join(TYPE_NAMES)}.",
    )


def no_typed_column(label: str, name: str, names: Sequence[str], block: str) -> DeboxError:
    """COLUMN_NOT_FOUND for a column `types` names that the file has not, with the close one
    (`near_column`) and how many columns the file has."""
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "COLUMN_NOT_FOUND",
        f"{label} has no column `{name}`, which {block} types names",
        near_column(name, names) + f"The file has {_columns(len(names))}.",
    )
