"""Handlers of the dataset plugin: lake tables written, read and inspected in a runtime.

Every operation touches a Delta table, so it runs in a runtime. `plan()` asks main where the
table is (`refs.locate`), and the runtime asks again with the same params, answered from the
ticket: one function makes both sets of calls, so they always match. Rows travel only as the
call's value; reports, metrics and errors carry names, versions and counts.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.classification import check_classification, strictest
from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import FetchHandler, Handler, HandlerContext, Outcome, Request
from debox_dataset import refs
from debox_dataset.params import HistoryParams, RowsParams, TableParams, WriteParams

if TYPE_CHECKING:
    import pyarrow as pa

    from debox.dispatch import Planner

# A value's level is its producer's: an operation that writes its rows says so (fetch_all's
# to= passes `classification`); a value from the top level is internal.
VALUE_LEVEL: Classification = "internal"


def _delta() -> Any:
    """The Delta engine, imported when a call runs (it imports deltalake)."""
    from debox_dataset.types.delta import tables

    return tables


def duckdb_engine() -> Any:
    """The DuckDB engine, imported when an SQL fetch runs (it imports duckdb)."""
    from debox_dataset.types.duckdb import engine

    return engine


def asker(context: HandlerContext) -> refs.Ask:
    """A runtime's `ask`: the same calls as `plan()`'s, answered from the ticket."""
    return lambda operation, **params: context.dispatch(operation, **params).report


def find_table(ask: refs.Ask, ref: refs.TableRef) -> refs.Located:
    """An existing table: TABLE_NOT_FOUND, with close names, otherwise."""
    found = refs.locate(ask, ref)
    refs.require_table(found)
    return found


class DatasetHandler(Handler):
    module = "dataset"
    safety_tier = "S0"
    runs_in = "runtime"


class Write(DatasetHandler):
    """Write rows to a lake table: append them, or overwrite the table; the first write makes it.

    The rows are the call's value: a pyarrow.Table (or RecordBatch) from Python, or a
    pyarrow.RecordBatchReader from an operation running in the same runtime (a value sent to
    a runtime travels as a file, which a reader cannot). Each write makes a new version and
    keeps the old ones readable (alias.table@N). `dry_run=True` checks the table and the
    columns and counts the rows, and writes nothing. Rows above the lake's level are refused
    unless `allow_classification` allows them. From the CLI, write with a fetch:
    `debox dataset fetch-all sales.raw --to sales.orders`.

    The report's `created` means the write registered a new lake_table artifact (none was
    active under alias.table), not that the folder is new: after a lake's alias changes, its
    tables' first writes say created.
    """

    name = "dataset.write"
    params_cls = WriteParams
    safety_tier = "S1"
    takes_value = True
    value_required = (
        "Write from Python with the rows as the value: "
        "s.dataset.write(table='sales.orders', value=table). From the CLI, write a fetch's "
        "rows: debox dataset fetch-all sales.raw --to sales.orders (every module's "
        "fetch-all takes --to)."
    )
    history_keys = ("table", "version", "rows", "mode", "created", "dry_run")

    @classmethod
    def plan(cls, params: WriteParams, planner: Planner) -> None:
        ref = _target(params)
        # a dry run or explain gets a read path: nothing may be written (C9)
        found = refs.locate(planner.ask, ref, write=not (planner.dry_run or params.dry_run))
        # refused here, before a runtime starts or a value (or a query's rows) is sent;
        # on_handle checks again, with the same answers
        _check_level(params, found)
        # a new table is registered after the write; a write that is a dry run itself (a
        # child of a call that is not) registers nothing, so it plans no register either
        if refs.artifact_id(planner.ask, ref) is None and not params.dry_run:
            planner.defer("artifacts.register", type=refs.ARTIFACT_TYPE, name=ref.name)

    def on_handle(self, request: Request) -> Outcome:
        p: WriteParams = request.params
        ref = _target(p)
        ask = asker(self.context)
        found = refs.locate(ask, ref, write=not p.dry_run)
        artifact = refs.artifact_id(ask, ref)
        created = artifact is None
        delta = _delta()
        data = delta.arrow_value(request.value)
        override = _check_level(p, found)
        batch_rows = self.context.config.write_batch_rows
        if p.dry_run:
            temp = self.context.tenant.temp
            done = delta.dry_run(found, data, mode=p.mode, batch_rows=batch_rows, scratch=temp)
        else:
            done = delta.write(
                found, data, mode=p.mode, run_id=request.run_id, batch_rows=batch_rows
            )
            if created:
                self.context.dispatch("artifacts.register", type=refs.ARTIFACT_TYPE, name=ref.name)
        report: dict[str, Any] = {
            "table": ref.name,
            "version": done.version,
            "rows": done.rows,
            "mode": p.mode,
            "created": created,
            "dry_run": p.dry_run,
        }
        if override is not None:
            report["classification_override"] = override
        # the table's artifact, touched by a real write (`@last`); a new table's joins the
        # call when main applies its deferred register
        touched = (artifact,) if artifact is not None and not p.dry_run else ()
        return Outcome(
            report=report,
            metrics={"rows": done.rows, "batches": done.batches},
            artifacts=touched,
        )


def _check_level(params: WriteParams, found: refs.Located) -> dict[str, str] | None:
    """The rows' level (their producer's, else a top-level value's) against the lake's:
    CLASSIFICATION_BLOCKED, or the override `allow_classification` records. The refusal's
    hint names what set the level when the producer said (`level_from`)."""
    level = params.classification or VALUE_LEVEL
    try:
        return check_classification(
            level, found.level, params.allow_classification, scope=found.scope
        )
    except DeboxError as exc:
        if params.level_from is None:
            raise
        why = f"The rows are {level} because of {params.level_from}. "
        raise DeboxError(exc.category, exc.code, exc.message, why + exc.hint) from None


def _target(params: WriteParams) -> refs.TableRef:
    """The table a write goes to; how it may write is checked first."""
    if params.mode == "merge":
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "MERGE_NOT_YET",
            "dataset.write cannot merge yet",
            "Use mode append (add the rows) or overwrite (replace the table); merge by keys "
            "lands with Task 44.",
        )
    if params.keys:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "KEYS_NEED_MERGE",
            f"keys name the columns a merge matches on, and mode is {params.mode}",
            "Leave out keys for append or overwrite.",
        )
    ref = refs.parse_table(params.table)
    refs.no_version(ref, "a write makes the next version itself")
    return ref


class Show(DatasetHandler):
    """Show a lake table: version, rows, files, columns, level, artifact, note and contract."""

    name = "dataset.show"
    params_cls = TableParams
    history_keys = ("table", "version", "rows")

    @classmethod
    def plan(cls, params: TableParams, planner: Planner) -> None:
        _shown(planner.ask, params)

    def on_handle(self, request: Request) -> Outcome:
        found, artifact, entry = _shown(asker(self.context), request.params)
        facts = _delta().describe(found)
        rules = list(entry["rules"])
        return Outcome(
            report={
                "table": found.ref.name,
                "lake": found.ref.alias,
                "scope": found.scope,
                **facts,
                "level": found.level,
                "artifact_id": artifact,
                "note": entry["note"],
                "contract": {"count": len(rules), "rules": rules},
            }
        )


def _shown(
    ask: refs.Ask, params: TableParams
) -> tuple[refs.Located, str | None, Mapping[str, Any]]:
    """What show reads in main: the table, its artifact, and its note and contract."""
    found = find_table(ask, refs.parse_table(params.table))
    artifact = refs.artifact_id(ask, found.ref)
    return found, artifact, ask("dataset.entry", table=found.ref.name)


class History(DatasetHandler):
    """List a lake table's versions, newest first: when, the operation, rows added, the run."""

    name = "dataset.history"
    params_cls = HistoryParams
    history_keys = ("table",)

    @classmethod
    def plan(cls, params: HistoryParams, planner: Planner) -> None:
        _history_of(planner.ask, params)

    def on_handle(self, request: Request) -> Outcome:
        p: HistoryParams = request.params
        found = _history_of(asker(self.context), p)
        versions = _delta().history(found, p.limit)
        return Outcome(
            report={"table": found.ref.name, "versions": versions},
            metrics={"versions": len(versions)},
        )


def _history_of(ask: refs.Ask, params: HistoryParams) -> refs.Located:
    if params.limit < 1:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"limit {params.limit} is below 1",
            "Pass --limit 1 or more (default 50).",
        )
    ref = refs.parse_table(params.table)
    refs.no_version(ref, "history lists every version of the table")
    return find_table(ask, ref)


class Rows(FetchHandler):
    """A lake table's rows, at its latest version or at alias.table@N; or the rows of one
    SELECT over every active lake's tables (sql=...), each a view "alias"."table".

    An SQL result is as strict as the strictest lake the query can see, even when it reads
    none of them (fail-closed: telling which tables a query reads would take a parse). A
    table that cannot be read is left out of the query, with a warning."""

    module = "dataset"
    source_cls = RowsParams
    history_keys = ("table", "version")

    def __init__(self) -> None:
        super().__init__()
        self._read: dict[str, Any] = {}  # the table and version read, for the report
        self._query: Any = None  # an SQL fetch's engine.Query: its versions and skipped tables
        self._strictest: str | None = None  # an SQL fetch's strictest lake, by alias
        self._levels: dict[tuple[str, str], Classification] = {}  # by `_source(params)`

    @classmethod
    def plan(cls, params: RowsParams, planner: Planner) -> None:
        kind, text = _source(params)
        if kind == "sql":
            refs.visible_lakes(planner.ask)  # the paths the runtime reads; no scratch database
        else:
            find_table(planner.ask, refs.parse_table(text))
        super().plan(params, planner)

    def batches(self, params: RowsParams, context: HandlerContext) -> Iterator[pa.RecordBatch]:
        kind, text = _source(params)
        self._read, self._query = {}, None
        if kind == "sql":
            yield from self._select(text, context)
            return
        found = find_table(asker(context), refs.parse_table(text))
        self._levels[(kind, text)] = found.level
        version, batches = _delta().read_batches(found, context.config.fetch_size)
        self._read = {"table": found.ref.name, "version": version}
        yield from batches

    def _select(self, sql: str, context: HandlerContext) -> Iterator[pa.RecordBatch]:
        """The SELECT's rows, on a DuckDB connection of the call's own whose spill files go
        to the call's temp folder (and nothing else to any folder)."""
        lakes = refs.visible_lakes(asker(context))
        self._levels[("sql", sql)] = _strictest(lakes)
        self._strictest = _strictest_lake(lakes)
        temp = context.tenant.temp  # the call's own in a runtime
        self._query = duckdb_engine().Query(sql, lakes, temp=temp, size=context.config.fetch_size)
        yield from self._query.batches()

    def source_report(self) -> Mapping[str, Any]:
        if self._query is not None:  # what the query could see, at which version
            report = {"versions": dict(sorted(self._query.versions.items()))}
            if self._strictest is not None:  # the lake that set the result's level
                report["strictest_lake"] = self._strictest
            return report
        return dict(self._read)

    def source_warnings(self) -> Sequence[Issue]:
        return () if self._query is None else tuple(self._query.skipped)

    def source_classification(self, params: RowsParams) -> Classification | None:
        return self._levels.get(_source(params))  # the lake's (or the lakes') effective level

    @classmethod
    def planned_classification(cls, params: RowsParams, ask: refs.Ask) -> Classification:
        """The questions plan() asks, so the answer is the run's too."""
        kind, text = _source(params)
        if kind == "sql":
            return _strictest(refs.visible_lakes(ask))
        return find_table(ask, refs.parse_table(text)).level

    @classmethod
    def classification_origin(cls, params: RowsParams, ask: refs.Ask) -> str | None:
        """An SQL result's level comes from a lake the query may not even read: name it. A
        table's comes from its own lake, which the refusal already names."""
        kind, _ = _source(params)
        alias = _strictest_lake(refs.visible_lakes(ask)) if kind == "sql" else None
        return None if alias is None else f"lake {alias}, the strictest lake the query can see"


def _source(params: RowsParams) -> tuple[str, str]:
    """("table", alias.table) or ("sql", the query): exactly one, TABLE_OR_SQL otherwise."""
    if (params.table is None) == (params.sql is None):
        both = params.table is not None
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "TABLE_OR_SQL",
            "pass table or sql, not both" if both else "pass a table or an SQL query to read",
            "Read one table with table= (debox dataset fetch-all sales.orders), or query the "
            "lakes with sql= (debox dataset fetch-all --sql 'SELECT * FROM sales.orders').",
        )
    if params.sql is None:
        return ("table", str(params.table))
    if not params.sql.strip():
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "`sql` is empty",
            "Pass one SELECT, e.g. sql='SELECT * FROM sales.orders', or read a table with table=.",
        )
    return ("sql", params.sql)


def _strictest(lakes: Sequence[refs.Lake]) -> Classification:
    """An SQL result's level: the strictest lake it can see (internal when there is none)."""
    return strictest(*(lake.level for lake in lakes))


def _strictest_lake(lakes: Sequence[refs.Lake]) -> str | None:
    """The alias of the lake that sets an SQL result's level (the first by alias of the
    strictest); None when the query can see no lake."""
    if not lakes:
        return None
    level = _strictest(lakes)
    return min(lake.alias for lake in lakes if lake.level == level)


HANDLERS = (Write, Show, History, *Rows.verbs())
