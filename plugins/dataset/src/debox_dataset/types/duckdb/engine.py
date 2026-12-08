"""SQL over lake tables through DuckDB: the only place the dataset plugin imports it.

A query gets a DuckDB connection of its own, opened when its first rows are asked for and
closed when they are all read or the call stops early. debox.core.sql's sandbox locks it
in: its only files are its spill files in the call's temp folder, and it loads no extension
and attaches no database. Each active lake's tables are views "<alias>"."<table>" over the
tables' Arrow datasets, which deltalake reads (types/delta): DuckDB's file system never
touches a lake. The one-SELECT check runs here, on that connection, because the driver
lives in the runtime.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core import rules as core_rules
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.sql import sandbox_statements, single_select, sql_error
from debox_dataset.refs import Lake, Located, TableRef, table_names
from debox_dataset.types.delta import tables
from debox_dataset.types.duckdb import reconcile as reconcile_sql
from debox_dataset.types.duckdb.sqltext import ident

if TYPE_CHECKING:
    import pyarrow as pa

# the table a catalog or binder error names: `Table with name x does not exist`, `Table
# with name "a.x" does not exist because ...`, `Referenced table "a.x" not found`
_MISSING_TABLE = re.compile(
    r'(?:Table with name|Referenced table) "?([^"!]+?)"? (?:does not exist|not found)'
)
# a function DuckDB does not have: `Scalar Function with name x does not exist!`, `Table
# Function with name "delta_scan" is not in the catalog, but it exists in the delta extension`
_MISSING_FUNCTION = re.compile(r'Function with name "?[^"\s!]+"? (?:does not exist|is not in)')
_LISTED = 10  # the most views a hint lists


def duckdb() -> Any:
    try:
        import duckdb
    except ModuleNotFoundError as exc:
        if exc.name != "duckdb":  # duckdb is there; something it imports is not
            raise
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NOT_INSTALLED",
            "duckdb is not installed, so lake tables cannot be queried with SQL",
            "Install the dataset plugin's `run` extra: a runtime gets it with the `dataset` "
            "feature (debox runtimes install RUNTIME dataset); in a checkout run: "
            "uv sync --all-packages --all-extras",
        ) from None
    return duckdb


def sandboxed(temp: Path) -> Any:
    """A new in-memory DuckDB connection (no database file), locked in by debox.core.sql's
    sandbox before anything else runs on it; closed again if a SET fails. No folder is
    allowed: DuckDB allows its own spill folder, `<temp>/duckdb`, and nothing else."""
    con = duckdb().connect()
    try:
        for statement in sandbox_statements([], temp):
            con.execute(statement)
    except BaseException:
        con.close()
        raise
    return con


class Query:
    """One SELECT over every readable table of `lakes`. `versions` (each view's table
    version) and `skipped` (TABLE_SKIPPED warnings) fill in as the query opens."""

    def __init__(self, sql: str, lakes: Sequence[Lake], *, temp: Path, size: int) -> None:
        self.sql = sql
        self.lakes = lakes
        self.temp = temp  # the call's temp folder: DuckDB's only files, its spill files
        self.size = size
        self.versions: dict[str, int] = {}  # "alias.table": the version its view reads
        self.skipped: list[Issue] = []

    def batches(self) -> Iterator[pa.RecordBatch]:
        """The rows in batches of up to `size`; one empty batch with the columns when there
        are none. The connection closes when this generator does, on every path."""
        db = duckdb()
        tables.deltalake()  # NOT_INSTALLED now, not as a skipped table for every table
        con = sandboxed(self.temp)
        reader = None
        try:
            single_select(con, self.sql)
            views = self._views(con)
            try:
                reader = con.sql(self.sql).to_arrow_reader(self.size)
            except db.Error as exc:
                raise _query_error(db, exc, views) from None
            yield from _rows(db, reader)
        finally:
            try:
                if reader is not None:
                    reader.close()
            finally:  # a reader that will not close must not keep the connection open
                con.close()

    def _views(self, con: Any) -> list[TableRef]:
        """Each readable table as a view "<alias>"."<table>". A table that cannot be read is
        left out, with a warning naming it and the error's type, so one broken table does
        not break every query."""
        unreadable = _unreadable()
        made: list[TableRef] = []
        found = [
            Located(
                TableRef(lake.alias, name), lake.scope, lake.level, lake.root / name, lake.lake_id
            )
            for lake in self.lakes
            for name in table_names(lake.root)
        ]
        for lake in {f.ref.alias for f in found}:
            con.execute(f"CREATE SCHEMA {ident(lake)}")
        for n, table in enumerate(found):
            try:
                self.versions[table.ref.name] = _view(con, table, f"__lake_{n}")
            except unreadable as exc:
                self.skipped.append(_skipped(table.ref, exc))
                continue
            made.append(table.ref)
        return sorted(made, key=lambda ref: (ref.alias, ref.table))


DATA = "data"  # the view a `sql` rule reads; the table checked or profiled is registered as it


def _register(con: Any, found: Located, name: str) -> int:
    """The table at its version (`@N`, else the latest) as view `name`; that version."""
    table = tables.open_table(found)
    con.register(name, table.to_pyarrow_dataset())
    return table.version()


def profile(found: Located, *, temp: Path) -> tuple[int, list[dict[str, Any]]]:
    """DuckDB's SUMMARIZE over every row of the table, one dict per column, in JSON-safe
    values: the table's version and its columns. The connection is closed on every path. A
    failure while the data is read (a file gone, a value that cannot be read) comes through
    `sql_error`: its type only, as DuckDB's message can hold a value."""
    import pyarrow as pa

    db = duckdb()
    con = sandboxed(temp)
    try:
        version = _register(con, found, DATA)
        try:
            cursor = con.execute(f"SUMMARIZE SELECT * FROM {ident(DATA)}")
            names = [d[0] for d in cursor.description]
            columns = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        except (db.Error, pa.ArrowException, OSError) as exc:
            raise sql_error(exc) from None
        return version, core_rules.json_safe(columns)
    finally:
        con.close()


def check(
    found: Located,
    rules: Sequence[Mapping[str, Any]],
    targets: Mapping[str, Located],
    *,
    temp: Path,
    now: datetime,
    sample: int,
) -> tuple[int, list[core_rules.Verdict]]:
    """The rules over the table (view `data`), each relationship target a view of its own
    (`targets` maps a rule's `to` to the table): the table's version and a verdict per
    rule. A `sql` rule sees `data` (and the targets' view names), no other table of any
    lake. The connection is closed on every path."""
    con = sandboxed(temp)
    try:
        version = _register(con, found, DATA)
        views: dict[str, str] = {}
        for n, (to, target) in enumerate(targets.items()):
            views[to] = f"__to_{n}"
            _register(con, target, views[to])
        return version, core_rules.evaluate(con, DATA, rules, now, sample=sample, views=views)
    finally:
        con.close()


NEW, CURRENT = "__new", "__current"  # a contract's views of the new rows and the table


def contract(
    found: Located,
    new: Any,
    rules: Sequence[Mapping[str, Any]],
    targets: Mapping[str, Located],
    *,
    mode: str,
    temp: Path,
    now: datetime,
    sample: int,
) -> tuple[int | None, list[core_rules.Verdict]]:
    """A table's contract over the table as a write would leave it, view `data`: an append's
    is the current version `UNION ALL BY NAME` the new rows (`new`: an Arrow table or
    dataset), an overwrite's (or a new table's) the new rows alone. Each relationship target
    is a view of its own, at its current version; a rule whose `to` is the table itself reads
    `data`. Only Arrow data is registered: DuckDB reads no file. The table's current version
    (None for a new table) and a verdict per rule. The connection is closed on every path."""
    db = duckdb()
    con = sandboxed(temp)
    try:
        con.register(NEW, new)
        current = tables.open_table(found) if tables.exists(found) else None
        rows = f"SELECT * FROM {ident(NEW)}"
        if current is not None and mode == "append":
            con.register(CURRENT, current.to_pyarrow_dataset())
            rows = f"SELECT * FROM {ident(CURRENT)} UNION ALL BY NAME {rows}"
        try:
            con.execute(f"CREATE VIEW {ident(DATA)} AS {rows}")
        except db.Error as exc:
            raise sql_error(exc) from None
        views = {to: f"__to_{n}" for n, to in enumerate(targets)}
        for to, target in targets.items():
            _register(con, target, views[to])
        views.setdefault(found.ref.name, DATA)  # the table itself, after the write
        verdicts = core_rules.evaluate(con, DATA, rules, now, sample=sample, views=views)
        return (None if current is None else current.version()), verdicts
    finally:
        con.close()


def reconcile(
    left: Located,
    right: Located,
    *,
    keys: Sequence[str],
    group_by: Sequence[str],
    measures: Sequence[str],
    exclude: Sequence[str],
    tolerance: float,
    temp: Path,
    sample: int,
) -> tuple[int, int, reconcile_sql.Comparison]:
    """The two tables, each at its version, as views `__left` and `__right` (so one table
    at two versions works), compared: both versions and the comparison. The connection is
    closed on every path."""
    con = sandboxed(temp)
    try:
        left_version = _register(con, left, reconcile_sql.LEFT)
        right_version = _register(con, right, reconcile_sql.RIGHT)
        got = reconcile_sql.compare(
            con,
            keys=keys,
            group_by=group_by,
            measures=measures,
            exclude=exclude,
            tolerance=tolerance,
            sample=sample,
        )
        return left_version, right_version, got
    finally:
        con.close()


def _view(con: Any, found: Located, registered: str) -> int:
    """The table's latest version as view "<alias>"."<table>"; its version."""
    version = _register(con, found, registered)
    view = f"{ident(found.ref.alias)}.{ident(found.ref.table)}"
    con.execute(f"CREATE VIEW {view} AS SELECT * FROM {ident(registered)}")
    return version


def _unreadable() -> tuple[type[BaseException], ...]:
    """What reading a table into a view can raise when the table, not the code, is at fault:
    debox's own (a damaged log: TABLE_UNREADABLE), deltalake's, Arrow's, the file system's
    and DuckDB's (two folders whose names differ only in case)."""
    import pyarrow as pa

    return (
        DeboxError,
        tables.deltalake().exceptions.DeltaError,
        pa.ArrowException,
        OSError,
        duckdb().Error,
    )


def _skipped(ref: TableRef, exc: BaseException) -> Issue:
    why = exc.code if isinstance(exc, DeboxError) else type(exc).__name__
    return Issue(
        "TABLE_SKIPPED",
        f"{ref.name} cannot be read, so the query cannot see it ({why})",
        f"The other tables were queried. See what is wrong with: debox dataset show {ref.name}",
    )


def _rows(db: Any, reader: pa.RecordBatchReader) -> Iterator[pa.RecordBatch]:
    """The reader's batches. A failure while they stream (a value that does not cast) comes
    through Arrow with DuckDB's message, which can hold the value: `sql_error` keeps only
    its type."""
    import pyarrow as pa

    batches = iter(reader)
    empty = True
    while True:
        try:
            batch = next(batches)
        except StopIteration:
            break
        except (db.Error, pa.ArrowException, OSError) as exc:
            raise sql_error(exc) from None
        empty = False
        yield batch
    if empty:  # the verbs keep the columns from it
        yield pa.RecordBatch.from_pylist([], schema=reader.schema)


def _query_error(db: Any, exc: Exception, views: Sequence[TableRef]) -> DeboxError:
    """`sql_error`, with close view names in the hint for an unknown table or column."""
    error = sql_error(exc)
    if not isinstance(exc, db.CatalogException | db.BinderException):
        return error
    return DeboxError(error.category, error.code, error.message, _names_hint(error.message, views))


def _names_hint(message: str, views: Sequence[TableRef]) -> str:
    if _MISSING_FUNCTION.search(message):
        return (
            "The function is not available in the SQL sandbox: it loads no extension and "
            "reads no file (delta_scan, read_csv and the like), so only DuckDB's built-in "
            "functions run, over the lakes' views. The message may name a close built-in one."
        )
    missing = _MISSING_TABLE.search(message)
    if missing is None:  # a column: DuckDB's message names the candidates
        return (
            "Fix the query: the message says what DuckDB could not find. See a table's "
            "columns with: debox dataset show alias.table"
        )
    near = _close(missing.group(1), views)
    listed = ", ".join(_name(v) for v in views[:_LISTED])
    listed += ", ..." if len(views) > _LISTED else ""
    did = f"Did you mean {_name(near)}? " if near else ""
    where = f"The query can read: {listed}." if views else "No lake has a readable table yet."
    return f"{did}{where} See the lakes' tables with: debox dataset tables"


def _close(name: str, views: Sequence[TableRef]) -> TableRef | None:
    """The view closest to `name`: `alias.table`, or a table name alone (DuckDB names an
    unknown table without its schema)."""
    if "." in name:
        by_name = {v.name: v for v in views}
        near = difflib.get_close_matches(name, list(by_name), n=1)
        return by_name[near[0]] if near else None
    by_table: dict[str, TableRef] = {}
    for view in views:
        by_table.setdefault(view.table, view)
    near = difflib.get_close_matches(name, list(by_table), n=1)
    return by_table[near[0]] if near else None


def _name(ref: TableRef) -> str:
    """A view's name as SQL: "alias"."table"."""
    return f"{ident(ref.alias)}.{ident(ref.table)}"
