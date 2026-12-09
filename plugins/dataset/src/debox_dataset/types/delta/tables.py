"""Lake tables through deltalake: the only place the dataset plugin imports it.

deltalake's own messages can hold row values (a value that does not cast to its column, a
producer's exception text), so every error raised here names the exception's type only.
"""

from __future__ import annotations

import contextlib
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from debox.core import locks
from debox.core.errors import DeboxError, ErrorCategory
from debox_dataset.refs import DELTA_LOG, WRITE_LOCK, Located, table_not_found

if TYPE_CHECKING:
    import pyarrow as pa

RUN_ID_KEY = "debox.run_id"  # the commit's custom metadata: which debox run wrote it
# The write lock (`refs.WRITE_LOCK`) lives in the table's folder. Delta never reads it (a
# reader reads only the files the log names), and vacuum, deltalake's and Spark's, skips
# every name that starts with `_` as it skips `_delta_log`, so it is never taken for data or
# removed while held. The writer removes it when it is done.
LOCK_WAIT_S = 60.0  # how long a write waits for another one's lock before TABLE_BUSY
MAX_DIGITS = 38  # decimal128's most digits, and Delta's: such a column cannot widen


@dataclass(frozen=True)
class Written:
    version: int
    rows: int
    batches: int


def deltalake() -> Any:
    try:
        import deltalake
    except ModuleNotFoundError as exc:
        if exc.name != "deltalake":  # deltalake is there; something it imports is not
            raise
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NOT_INSTALLED",
            "deltalake is not installed, so lake tables cannot be read or written",
            "Install the dataset plugin's `run` extra: a runtime gets it with the `dataset` "
            "feature (debox runtimes install RUNTIME dataset); in a checkout run: "
            "uv sync --all-packages --all-extras",
        ) from None
    return deltalake


def exists(found: Located) -> bool:
    return (found.path / DELTA_LOG).is_dir()


def unopened(path: Path) -> str | None:
    """None when deltalake opens the table in `path` (its log read to the newest version);
    otherwise the type of what it raised, for dataset.doctor --deep (BAD_TABLE). Only the
    type: deltalake's message can hold paths and values."""
    dl = deltalake()
    try:
        dl.DeltaTable(str(path))
    except Exception as exc:  # a boundary: whatever it raised is the finding, by its type
        return type(exc).__name__
    return None


def open_table(found: Located) -> Any:
    """The table at its version (`@N`) or the latest. The latest is opened first, also for
    `@N`: a damaged log is TABLE_UNREADABLE whatever version is asked for, and an N above
    the newest is refused before deltalake looks for it (it can search for a huge N for
    minutes)."""
    dl = deltalake()
    ref = found.ref
    try:
        table = dl.DeltaTable(str(found.path))
    except dl.exceptions.TableNotFoundError:
        raise table_not_found(ref, found.lake_root) from None
    except dl.exceptions.DeltaError as exc:
        raise DeboxError(
            ErrorCategory.EXTERNAL,
            "TABLE_UNREADABLE",
            f"the Delta log of {ref.name} could not be read ({type(exc).__name__})",
            "If the lake's folder was changed outside debox, put the table back from a "
            "backup; otherwise report it with the run id.",
        ) from None
    newest = table.version()
    if ref.version is None or ref.version == newest:
        return table
    history = f"See its versions with: debox dataset history {ref.name}"
    if ref.version > newest:
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "TABLE_VERSION_NOT_FOUND",
            f"{ref.name} has no version {ref.version}: its newest is {newest}",
            f"Read {ref.name}@{newest} or an older one, or leave out @ for the newest. {history}",
        )
    try:
        table.load_as_version(ref.version)
    except dl.exceptions.DeltaError:  # TableNotFoundError too: deltalake's word for it
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "TABLE_VERSION_NOT_FOUND",
            f"version {ref.version} of {ref.name} cannot be read: its log entry is gone",
            f"A cleaned-up log keeps only the newer versions. {history}",
        ) from None
    return table


def arrow_value(value: Any) -> pa.Table | pa.RecordBatchReader:
    """The rows a write was given: a Table, a RecordBatch (as a table) or a reader."""
    import pyarrow as pa

    if isinstance(value, pa.RecordBatch):
        return pa.Table.from_batches([value])
    if isinstance(value, pa.Table | pa.RecordBatchReader):
        return value
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "VALUE_NOT_ARROW",
        f"dataset.write needs the rows as its value, not a {type(value).__name__}",
        "Pass the rows as value=: a pyarrow.Table (or RecordBatch), e.g. "
        "s.dataset.write(table='sales.orders', value=table). A pyarrow.RecordBatchReader "
        "works only from an operation running in the same runtime.",
    )


def read_batches(found: Located, size: int) -> tuple[int, Iterator[pa.RecordBatch]]:
    """The version read (the latest, or `@N`) and its rows in batches of up to `size`,
    one empty batch when it has none. The table is opened now, the files as they are read."""
    table = open_table(found)
    return table.version(), _batches(table.to_pyarrow_dataset(), size)


def _batches(dataset: Any, size: int) -> Iterator[pa.RecordBatch]:
    import pyarrow as pa

    empty = True
    for batch in dataset.to_batches(batch_size=size):
        empty = False
        yield batch
    if empty:  # the verbs keep the columns from it
        yield pa.RecordBatch.from_pylist([], schema=dataset.schema)


def describe(found: Located) -> dict[str, Any]:
    """Version, rows, files, bytes and columns, from the Delta log (no data file is read).
    The add actions also hold each file's min and max values: never report those."""
    import pyarrow as pa
    import pyarrow.compute as pc

    table = open_table(found)
    files = pa.table(table.get_add_actions(flatten=True))
    schema = table.to_pyarrow_dataset().schema
    return {
        "version": table.version(),
        "rows": int(pc.sum(files.column("num_records")).as_py() or 0),
        "files": files.num_rows,
        "bytes": int(pc.sum(files.column("size_bytes")).as_py() or 0),
        "columns": [{"name": f.name, "type": str(f.type)} for f in schema],
    }


def history(found: Located, limit: int) -> list[dict[str, Any]]:
    """The newest `limit` versions: when, what, rows added and the debox run. Never the
    operation's parameters: a delete's or a merge's predicate can hold values."""
    commits = []
    for commit in open_table(found).history(limit):
        added = (commit.get("operationMetrics") or {}).get("num_added_rows")
        run_id = commit.get(RUN_ID_KEY)
        commits.append(
            {
                "version": int(commit["version"]),
                "at": datetime.fromtimestamp(commit["timestamp"] / 1000, UTC).isoformat(),
                "operation": str(commit.get("operation")),
                "rows": None if added is None else int(added),
                "run_id": None if run_id is None else str(run_id),
            }
        )
    return sorted(commits, key=lambda c: c["version"], reverse=True)


def dry_run(
    found: Located,
    data: pa.Table | pa.RecordBatchReader,
    *,
    mode: str,
    batch_rows: int,
    scratch: Path,
) -> Written:
    """What a write would make (version, rows, batches), writing nothing to the table. An
    append to an existing table is first tried on an empty copy of it in `scratch`, so a
    dry run gives SCHEMA_MISMATCH exactly when the write would."""
    version = check_schema(found, data.schema, mode, scratch)
    return Written(version, *count(data, batch_rows))


def count(data: pa.Table | pa.RecordBatchReader, batch_rows: int) -> tuple[int, int]:
    """The rows and the batches a write would pass to deltalake, read through once."""
    pieces = _Pieces(data, batch_rows)
    try:
        for _ in pieces:
            pass
    except Exception:
        if pieces.failed is None:  # not the producer: a bug, reported by its type
            raise
        raise _stream_failed(pieces.failed) from None
    return pieces.rows, pieces.batches


def check_schema(found: Located, schema: pa.Schema, mode: str, scratch: Path) -> int:
    """SCHEMA_MISMATCH unless rows of `schema` can be written with `mode`; the version the
    write would make. An append's columns must fit the table's (`check_append`), then it is
    tried on an empty copy of the table in `scratch`: deltalake refuses missing and extra
    columns there."""
    if not exists(found):
        return 0
    dl = deltalake()
    table = open_table(found)
    if mode == "append":
        current = table.to_pyarrow_dataset().schema
        check_append(found, current, schema)
        probe = Path(tempfile.mkdtemp(prefix="probe-", dir=scratch))
        try:
            dl.write_deltalake(str(probe), current.empty_table())
            dl.write_deltalake(str(probe), schema.empty_table(), mode="append")
        except dl.exceptions.SchemaMismatchError:
            raise schema_mismatch(found, current, schema) from None
        finally:
            # nothing to keep: the call's temp folder goes when the call ends, with any rest
            shutil.rmtree(probe, ignore_errors=True)
    return table.version() + 1


def check_append(found: Located, current: pa.Schema, given: pa.Schema) -> None:
    """SCHEMA_MISMATCH when a column of `given` does not `fit` the table's column of that
    name: deltalake would cast it to the table's type, also when that changes its values."""
    if any(not fits(field.type, type_) for field, type_ in _shared(current, given)):
        raise schema_mismatch(found, current, given)


def fits(given: pa.DataType, column: pa.DataType) -> bool:
    """Whether every value of type `given` is kept as it is in a column of type `column`.

    The same type fits, and an all-null column fits any. Otherwise only a widening does: an
    integer into a wider one of its sign, or an unsigned one into a strictly wider signed
    one; a float into a float as wide or wider; a decimal (an integer is a decimal of its
    whole digits: int64 has 19) into one with at least its scale and its whole digits; text
    into text and bytes into bytes, whatever their size; a timestamp into one of its unit
    and zone, or of any zone when both have one (the same instant: Delta keeps UTC);
    dictionaries, lists, maps and structs whose parts fit. No integer fits a float (a float
    holds 24 or 53 bits of one).

    A decimal column of `MAX_DIGITS` cannot be widened, so it takes a decimal of a smaller
    scale or an integer even when its whole digits are fewer: a value too large for it fails
    the write, which writes nothing, instead of being changed."""
    import pyarrow as pa

    t = pa.types
    if given.equals(column) or t.is_null(given):
        return True
    if t.is_dictionary(given):
        return fits(given.value_type, column)
    if t.is_integer(given) and t.is_integer(column):
        if t.is_signed_integer(given) == t.is_signed_integer(column):
            return column.bit_width >= given.bit_width
        return t.is_signed_integer(column) and column.bit_width > given.bit_width
    if t.is_floating(given) and t.is_floating(column):
        return column.bit_width >= given.bit_width
    if t.is_decimal(column) and (t.is_decimal(given) or t.is_integer(given)):
        whole, scale = _digits(given)
        room = column.precision - column.scale >= whole or column.precision == MAX_DIGITS
        return column.scale >= scale and room
    if t.is_timestamp(given) and t.is_timestamp(column):
        zones = given.tz == column.tz or bool(given.tz and column.tz)
        return given.unit == column.unit and zones
    return _fits_alike(given, column)


def _fits_alike(given: pa.DataType, column: pa.DataType) -> bool:
    """`fits` for text and bytes (the same kind, whatever its size) and for the nested
    types (whose parts fit)."""
    import pyarrow as pa

    t = pa.types
    text = (t.is_string, t.is_large_string)
    data = (t.is_binary, t.is_large_binary)
    for kind in (text, data):
        if any(is_(given) for is_ in kind) and any(is_(column) for is_ in kind):
            return True
    if t.is_map(given) and t.is_map(column):
        return fits(given.key_type, column.key_type) and fits(given.item_type, column.item_type)
    lists = (t.is_list, t.is_large_list)
    if any(is_(given) for is_ in lists) and any(is_(column) for is_ in lists):
        return fits(given.value_type, column.value_type)
    if t.is_struct(given) and t.is_struct(column):
        theirs = {f.name: f.type for f in column}
        return {f.name for f in given} == set(theirs) and all(
            fits(f.type, theirs[f.name]) for f in given
        )
    return False


def _digits(type_: pa.DataType) -> tuple[int, int]:
    """A decimal's whole digits and scale; an integer's whole digits (the most its values
    have) and 0."""
    import pyarrow as pa

    if pa.types.is_integer(type_):
        signed = pa.types.is_signed_integer(type_)
        return len(str(2 ** (type_.bit_width - signed))), 0
    return type_.precision - type_.scale, type_.scale


def _shared(current: pa.Schema, given: pa.Schema) -> list[tuple[pa.Field, pa.DataType]]:
    """Each column of `given` that the table has too, with the table's type. By position:
    `given` may hold a name twice (the table's names are unique)."""
    names = set(current.names)
    return [(field, current.field(field.name).type) for field in given if field.name in names]


def write(
    found: Located,
    data: pa.Table | pa.RecordBatchReader,
    *,
    mode: str,
    run_id: str,
    batch_rows: int,
) -> Written:
    """Append to or overwrite the table (made if missing); overwrite replaces its columns
    too. The commit carries `run_id`. Batches go to deltalake at most `batch_rows` at a time.

    The version reported is the one this write committed, also when another writer commits
    to the table at the same time: deltalake moves the DeltaTable it writes through to its
    own commit. A table's first write has no DeltaTable to pass, so it reads the version
    again, and a writer racing that first write can make it a later one."""
    import pyarrow as pa

    dl = deltalake()
    pieces = _Pieces(data, batch_rows)
    reader = pa.RecordBatchReader.from_batches(data.schema, iter(pieces))
    extra = {"schema_mode": "overwrite"} if mode == "overwrite" else {}
    table = None
    try:
        table = _existing(found)  # in the try: a damaged log is TABLE_NOT_WRITTEN, as before
        if table is not None and mode == "append":  # deltalake casts what does not fit
            check_append(found, table.to_pyarrow_dataset().schema, data.schema)
        dl.write_deltalake(
            str(found.path) if table is None else table,
            reader,
            mode=mode,
            commit_properties=dl.CommitProperties(custom_metadata={RUN_ID_KEY: run_id}),
            **extra,
        )
    except DeboxError:
        raise
    except Exception as exc:  # deltalake's text can hold values: report the type only
        if pieces.failed is not None:
            raise _stream_failed(pieces.failed) from None
        if not _from_the_writer(exc):
            raise  # a bug, not the table: the Dispatcher names its type (UNEXPECTED_ERROR)
        if isinstance(exc, dl.exceptions.SchemaMismatchError):
            current = dl.DeltaTable(str(found.path)).to_pyarrow_dataset().schema
            raise schema_mismatch(found, current, data.schema) from None
        raise DeboxError(
            ErrorCategory.EXTERNAL,
            "TABLE_NOT_WRITTEN",
            f"{found.ref.name} was not written ({type(exc).__name__})",
            "Nothing was written. Check that every value fits its column's type (see them "
            f"with: debox dataset show {found.ref.name}), or replace the table with "
            "--mode overwrite; if it repeats, report it with the run id.",
        ) from None
    written = dl.DeltaTable(str(found.path)) if table is None else table
    return Written(written.version(), pieces.rows, pieces.batches)


@contextlib.contextmanager
def write_lock(found: Located) -> Iterator[None]:
    """Hold the table's write lock (`WRITE_LOCK`) until the block ends, waiting up to
    `LOCK_WAIT_S` for another write's: TABLE_BUSY after that. A table folder that is gone
    (removed by hand) is made for the lock, and removed again if nothing was written."""
    folder = found.path
    made = not folder.exists()
    path = folder / WRITE_LOCK
    try:
        folder.mkdir(exist_ok=True)
        fh = locks.wait_for(lambda: locks.try_lock(path), wait_s=LOCK_WAIT_S)
    except OSError as exc:
        _remove_made(found, made)
        raise DeboxError(
            ErrorCategory.RESOURCE,
            "TABLE_LOCK_FAILED",
            f"the write lock of {found.ref.name} could not be taken ({type(exc).__name__})",
            "Check free disk space and the permissions of the lake's folder (debox storage "
            f"show {found.scope}), then run the write again.",
        ) from None
    if fh is None:
        _remove_made(found, made)
        raise DeboxError(
            ErrorCategory.CONFLICT,
            "TABLE_BUSY",
            f"{found.ref.name} is being written by another call, which holds its write lock",
            f"A table with a contract takes one write at a time, and this one waited "
            f"{LOCK_WAIT_S:g} s. Run it again when the other write is done.",
        )
    try:
        yield
    finally:
        locks.drop(fh, path)
        _remove_made(found, made)


def table_gone(found: Located) -> DeboxError:
    """TABLE_GONE: the table was there when its write took the lock, and is not right before
    the commit. A drop moved its folder meanwhile (POSIX moves a folder that holds an open
    file; Windows refuses): writing now would make a new table in its place, without the
    dropped one's contract."""
    name = found.ref.name
    return DeboxError(
        ErrorCategory.CONFLICT,
        "TABLE_GONE",
        f"{name} was dropped while this write ran: nothing was written",
        "Bring it back with debox dataset restore TRASH_ID (debox storage trash_list shows the "
        f"dropped tables), then write again; or write again to make a new table {name}.",
    )


def _remove_made(found: Located, made: bool) -> None:
    """The folder `write_lock` made, if it is still empty (nothing was written)."""
    if made and not exists(found):
        with contextlib.suppress(OSError):
            found.path.rmdir()


@dataclass
class Staged:
    """New rows a write reads twice, for its contract and for the table: a Table as it is,
    or a reader's rows spooled once to a Parquet file, read back as a pyarrow dataset."""

    schema: pa.Schema
    source: Any  # the pa.Table, or the pyarrow dataset: what DuckDB registers
    _readers: list[Any] = field(default_factory=list)

    def rows(self) -> pa.Table | pa.RecordBatchReader:
        """The rows again, from the start: for the write, or a dry run's count."""
        import pyarrow as pa

        if isinstance(self.source, pa.Table):
            return self.source
        reader = self.source.scanner().to_reader()
        self._readers.append(reader)
        return reader

    def close(self) -> None:
        for reader in self._readers:
            reader.close()
        self._readers.clear()


@contextlib.contextmanager
def staged(
    data: pa.Table | pa.RecordBatchReader, scratch: Path, batch_rows: int
) -> Iterator[Staged]:
    """The new rows, ready to be read twice: a reader is read once, here, into a Parquet
    file in `scratch` (the call's temp folder), removed when the block ends, after every
    reader of it is closed (Windows keeps an open file)."""
    import pyarrow as pa

    if isinstance(data, pa.Table):
        yield Staged(data.schema, data)
        return
    import pyarrow.dataset as pads

    folder = Path(tempfile.mkdtemp(prefix="stage-", dir=scratch))
    found: Staged | None = None
    try:
        path = folder / "rows.parquet"
        _spool(data, path, batch_rows)
        rows = pads.dataset(str(path), format="parquet")
        found = Staged(rows.schema, rows)
        yield found
    finally:
        if found is not None:
            found.close()
        # nothing to keep: the call's temp folder goes when the call ends, with any rest
        shutil.rmtree(folder, ignore_errors=True)


def _spool(data: pa.RecordBatchReader, path: Path, batch_rows: int) -> None:
    """Every batch of the reader into one Parquet file; a producer that fails is
    VALUE_STREAM_FAILED (or its own DeboxError), as in a write."""
    import pyarrow.parquet as pq

    pieces = _Pieces(data, batch_rows)
    try:
        with pq.ParquetWriter(str(path), data.schema) as out:
            for piece in pieces:
                out.write_batch(piece)
    except Exception:
        if pieces.failed is None:  # not the producer: reported by its type
            raise
        raise _stream_failed(pieces.failed) from None


def _existing(found: Located) -> Any | None:
    """The table a write goes to, or None when it has none yet (the write makes it)."""
    dl = deltalake()
    try:
        return dl.DeltaTable(str(found.path))
    except dl.exceptions.TableNotFoundError:
        return None


def _from_the_writer(exc: Exception) -> bool:
    """A failed write as deltalake reports it: a DeltaError, an Arrow error, or a bare
    Exception, which deltalake 1.7 raises when a value does not cast to its column."""
    import pyarrow as pa

    delta_error = deltalake().exceptions.DeltaError
    return isinstance(exc, delta_error | pa.ArrowException) or type(exc) is Exception


def _stream_failed(failed: BaseException | None) -> DeboxError:
    """The producer's own error when it is a DeboxError (safe, with its hint); otherwise
    VALUE_STREAM_FAILED, naming its type only."""
    if isinstance(failed, DeboxError):
        return failed
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "VALUE_STREAM_FAILED",
        f"reading the value failed ({type(failed).__name__})",
        "The value's data source failed while it was read; nothing was written. Fix or "
        "re-run what produced it, then retry.",
    )


def schema_mismatch(found: Located, current: pa.Schema, given: pa.Schema) -> DeboxError:
    name = found.ref.name
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "SCHEMA_MISMATCH",
        f"the data's columns do not match {name}: {_differences(current, given)}",
        f"Write the table's columns (see them with: debox dataset show {name}), or replace "
        "the table, columns too, with --mode overwrite (older versions stay readable).",
    )


def _differences(current: pa.Schema, given: pa.Schema) -> str:
    """Which columns differ, by name and type only: the missing and extra ones, and those
    whose type does not `fit` the table's."""
    extra = [n for n in given.names if n not in current.names]
    missing = [n for n in current.names if n not in given.names]
    changed = [
        f"{field.name} ({field.type} for {type_})"
        for field, type_ in _shared(current, given)
        if not fits(field.type, type_)
    ]
    parts = []
    if extra:
        parts.append(f"the table has no {', '.join(extra)}")
    if missing:
        parts.append(f"the data has no {', '.join(missing)}")
    if changed:
        parts.append("types differ: " + ", ".join(changed))
    return "; ".join(parts) or "they differ"


class _Pieces:
    """The value's batches cut to at most `size` rows each, counted. A producer that fails
    is kept in `failed`: deltalake reports it in its own words, which can hold values."""

    def __init__(self, data: pa.Table | pa.RecordBatchReader, size: int) -> None:
        self._source: Iterable[pa.RecordBatch] = data
        self._size = size
        self.rows = 0
        self.batches = 0
        self.failed: BaseException | None = None

    def __iter__(self) -> Iterator[pa.RecordBatch]:
        import pyarrow as pa

        source = self._source
        batches = iter(source.to_batches() if isinstance(source, pa.Table) else source)
        while True:
            try:
                batch = next(batches)
            except StopIteration:
                return
            except Exception as exc:
                self.failed = exc
                raise
            for start in range(0, batch.num_rows, self._size):
                piece = batch.slice(start, self._size)
                self.rows += piece.num_rows
                self.batches += 1
                yield piece
