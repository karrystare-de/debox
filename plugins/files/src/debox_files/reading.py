"""What every reader shares (light: pyarrow only, imported where it is used).

A reader is a function `read(inputs, options, size, warn)` in `types/<format>/reader.py`. It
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
from debox_files.sources import Input

if TYPE_CHECKING:
    import pyarrow as pa

Warn = Callable[[Issue], None]
Tagged = Iterator[tuple[int, "pa.RecordBatch"]]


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
            near = difflib.get_close_matches(name, names, n=1)
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "COLUMN_NOT_FOUND",
                f"{label} has no column `{name}`",
                (f"Did you mean `{near[0]}`? " if near else "")
                + f"Its columns: {', '.join(names)}.",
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


def same_columns(first: Input, item: Input, want: Sequence[str], got: Sequence[str]) -> None:
    """A file of a pattern must have the first file's columns (in any order):
    SCHEMA_MISMATCH naming the file and the columns that differ."""
    missing = [n for n in want if n not in got]
    extra = [n for n in got if n not in want]
    if not missing and not extra:
        return
    parts = [f"has no {_names(missing)}"] if missing else []
    parts += [f"has {_names(extra)}, which {first.label} has not"] if extra else []
    raise _mismatch(f"{item.label} {' and '.join(parts)}")


def same_type(first: Input, item: Input, column: str, want: object, got: object) -> None:
    """A column of a pattern's file must have the type it has in the first file."""
    if got != want:
        raise _mismatch(f"{item.label} has `{column}` as {got}, and {first.label} as {want}")


def _names(names: Sequence[str]) -> str:
    return ("column " if len(names) == 1 else "columns ") + ", ".join(f"`{n}`" for n in names)


def _mismatch(message: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "SCHEMA_MISMATCH",
        f"the files do not share one set of columns: {message}",
        "Every file a pattern matches is read as one table: read the odd file on its own, "
        "or narrow the pattern to the files that match.",
    )


def unreadable(code: str, label: str, exc: BaseException) -> DeboxError:
    """A file the reader could not read: the exception's type only, never its message (a
    parser's message can quote the file's content)."""
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        code,
        f"{label} could not be read ({type(exc).__name__})",
        "Check that the file is complete and in the format its name says; pass format= "
        "if the extension is wrong.",
    )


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
