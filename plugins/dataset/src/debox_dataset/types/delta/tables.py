"""Lake tables through deltalake: the only place the dataset plugin imports it.

deltalake's own messages can hold row values (a value that does not cast to its column, a
producer's exception text), so every error raised here names the exception's type only.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from debox.core.errors import DeboxError, ErrorCategory
from debox_dataset.refs import DELTA_LOG, Located, table_not_found

if TYPE_CHECKING:
    import pyarrow as pa

RUN_ID_KEY = "debox.run_id"  # the commit's custom metadata: which debox run wrote it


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
    version = _next_version(found, data.schema, mode, scratch)
    pieces = _Pieces(data, batch_rows)
    try:
        for _ in pieces:
            pass
    except Exception:
        if pieces.failed is None:  # not the producer: a bug, reported by its type
            raise
        raise _stream_failed(pieces.failed) from None
    return Written(version, pieces.rows, pieces.batches)


def _next_version(found: Located, schema: pa.Schema, mode: str, scratch: Path) -> int:
    if not exists(found):
        return 0
    dl = deltalake()
    table = open_table(found)
    if mode == "append":
        current = table.to_pyarrow_dataset().schema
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
        dl.write_deltalake(
            str(found.path) if table is None else table,
            reader,
            mode=mode,
            commit_properties=dl.CommitProperties(custom_metadata={RUN_ID_KEY: run_id}),
            **extra,
        )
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
    """Which columns differ, by name and type only."""
    extra = [n for n in given.names if n not in current.names]
    missing = [n for n in current.names if n not in given.names]
    parts = []
    if extra:
        parts.append(f"the table has no {', '.join(extra)}")
    if missing:
        parts.append(f"the data has no {', '.join(missing)}")
    if parts:
        return "; ".join(parts)
    changed = [
        f"{n} ({given.field(n).type} for {current.field(n).type})"
        for n in given.names
        if not given.field(n).type.equals(current.field(n).type)
    ]
    return "types differ: " + ", ".join(changed) if changed else "they differ"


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
