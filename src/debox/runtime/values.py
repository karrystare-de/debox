"""Values between main and a runtime: Arrow IPC files in the call's temp folder.

A worker writes a call's output value with `write_value` and sends its name in the result
(`RuntimeResult.value_file`); main reads it back with `read_value`, memory-mapped, so a large
table is not copied. A value file is written beside its final name and moved into place, so
a reader never sees half a file.

On Windows a memory-mapped file may not be deletable while a table still uses it: storage
leaves such a temp scope for the next sweep (see the design, "Temp scopes").
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from debox.contracts import Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id

if TYPE_CHECKING:  # imported when used: main's start-up does not need pyarrow
    import pyarrow as pa

SUFFIX = ".arrow"
_SEPARATORS = frozenset("/:" + chr(92) + chr(0))  # a path, a drive or a stream, not a name


def write_value(value: Any, folder: Path) -> str:
    """Write `value` (a `pyarrow.Table` or `RecordBatch`) into `folder` as an Arrow IPC file;
    returns its name. Anything else is refused with VALUE_NOT_ARROW; a folder that is missing
    or full gives VALUE_NOT_WRITTEN."""
    import pyarrow as pa

    table = _table(value)
    name = f"value-{new_id()}{SUFFIX}"
    final = folder / name
    partial = folder / f".{name}.part"
    try:
        with pa.OSFile(str(partial), "wb") as sink, pa.ipc.new_file(sink, table.schema) as w:
            w.write_table(table)
        os.replace(partial, final)
    except (OSError, pa.ArrowException) as exc:
        _discard(partial)
        raise DeboxError(
            ErrorCategory.RESOURCE,
            "VALUE_NOT_WRITTEN",
            f"the call's value was not written ({type(exc).__name__})",
            "Check that the call's temp folder exists and its disk has room, then run the "
            "call again.",
        ) from None
    except BaseException:
        _discard(partial)
        raise
    return name


def write_value_in(value: Any, folder: Path) -> str:
    """Write a call's input value, which main sends to the runtime, as `write_value` does.
    Anything but a `pyarrow.Table` or `RecordBatch` is VALUE_NOT_ARROW with a hint for the
    caller: a `RecordBatchReader` is read into a table first."""
    import pyarrow as pa

    if not isinstance(value, pa.Table | pa.RecordBatch):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "VALUE_NOT_ARROW",
            f"the call's value is a {type(value).__name__}; main sends it to the runtime as a "
            "table",
            "Pass the rows as value=: a pyarrow.Table (or RecordBatch). Read a "
            "pyarrow.RecordBatchReader into one first: value=reader.read_all().",
        )
    return write_value(value, folder)


def value_path(temp: Path, name: str) -> Path:
    """The path of the value file `name` in the call's `temp` folder. A name that came over the
    channel is untrusted: only a plain file name that stays inside `temp` is accepted, anything
    else (a folder, `..`, an absolute or drive path, a backslash, a NUL byte, empty) is
    VALUE_NOT_IN_TEMP. The name is checked before anything resolves it: `resolve()` raises a
    bare ValueError on a NUL byte."""
    plain = name not in ("", ".", "..") and not _SEPARATORS.intersection(name)
    if not plain:
        raise _not_in_temp()
    root = temp.resolve()
    path = (root / name).resolve()
    if path.parent != root:  # a link out of the folder
        raise _not_in_temp()
    return path


def _not_in_temp() -> DeboxError:
    return DeboxError(
        ErrorCategory.PERMISSION,
        "VALUE_NOT_IN_TEMP",
        "a value file is not a plain file name inside the call's temp folder",
        "A runtime reads and writes values only in its own temp folder, by file name. "
        "This is a debox bug: report it.",
    )


def _discard(partial: Path) -> None:
    with contextlib.suppress(OSError):  # best effort: the temp folder goes with the call
        partial.unlink(missing_ok=True)


def read_value(path: Path) -> pa.Table:
    """The table in the Arrow IPC file at `path`, memory-mapped (read in place, not copied).
    A missing file is VALUE_NOT_FOUND; one that is not an Arrow IPC file, VALUE_UNREADABLE."""
    import pyarrow as pa

    try:
        with pa.memory_map(str(path), "r") as source:
            return pa.ipc.open_file(source).read_all()
    except FileNotFoundError:
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "VALUE_NOT_FOUND",
            f"the call's value file {path.name} is missing",
            "The call's temp folder was removed before its value was read. Run the call "
            "again, and keep its session open until the value is read.",
        ) from None
    except (pa.ArrowInvalid, OSError) as exc:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "VALUE_UNREADABLE",
            f"the call's value file {path.name} is not an Arrow IPC file ({type(exc).__name__})",
            "The file was damaged or not written by debox. Run the call again; if it repeats, "
            "check the runtime: debox runtimes check NAME.",
        ) from None


def read_value_in(ticket: Ticket) -> pa.Table | None:
    """The call's input value: the file main wrote into the ticket's temp folder (None
    when the call takes none)."""
    if ticket.value_in is None:
        return None
    return read_value(value_path(Path(ticket.temp), ticket.value_in))


def _table(value: Any) -> pa.Table:
    import pyarrow as pa

    if isinstance(value, pa.Table):
        return value
    if isinstance(value, pa.RecordBatch):
        return pa.Table.from_batches([value])
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "VALUE_NOT_ARROW",
        f"the call's value is a {type(value).__name__}, which a runtime cannot send to main",
        "A runtime operation returns its data as a pyarrow.Table (or a RecordBatch). Put "
        "anything else in the report, as JSON values.",
    )
