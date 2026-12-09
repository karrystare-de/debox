"""The fetch verbs every module that reads data shares: `fetch_one`, `fetch_many`, `fetch_all`.

A module writes one `FetchHandler` subclass with one method, `batches(params, context)`, that
yields `pyarrow.RecordBatch`es, and registers its `verbs()`: three runtime operations built
from it. No module writes its own cursor.

- `<module>.fetch_one` returns the first row as a one-row table, then closes the source.
- `<module>.fetch_many` opens a cursor and returns its first `size` rows. The cursor
  (`SourceCursor`) stays where the call runs and keeps its place between batches; main asks
  for each next batch through `Dispatcher.next_batch`.
- `<module>.fetch_all` returns every row up to `max_rows`. At the cap the call is PARTIAL
  with TRUNCATED, and the source is cancelled. With `to=alias.table` it returns no table: it
  writes every row to that lake table through a `dataset.write` child, in the runtime, as a
  `pyarrow.RecordBatchReader` that reads the source as the write goes.

Closing the generator `batches` returned is how a verb cancels the source, so `batches` must
release what it opened in a `finally`. pyarrow is imported where it is used: main's CLI
imports this module and should start fast.
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
from abc import abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from debox.contracts import Issue, Status
from debox.core.classification import LEVELS, strictest
from debox.core.config import Classification, ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.dispatch.handler import Handler, HandlerContext, Outcome, Request

if TYPE_CHECKING:
    import pyarrow as pa

    from debox.dispatch.planner import Planner

log = logging.getLogger("debox.fetch")

WriteMode = Literal["append", "overwrite", "merge"]
# a read-only question to main: `planner.ask` while planning, the ticket's answer in a runtime
Ask = Callable[..., Mapping[str, Any]]


@dataclass(frozen=True, kw_only=True)
class FetchConfig(ModuleConfig):
    """What every fetching module's config extends."""

    max_rows: int = 1_000_000  # fetch_all stops here: PARTIAL with TRUNCATED
    fetch_size: int = 10_000  # fetch_many's rows per batch

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("max_rows", "fetch_size"):
            if getattr(self, name) < 1:
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_CONFIG",
                    f"{type(self).__name__}.{name} must be 1 or more",
                    f"Set `{name}` to 1 or more (default: {getattr(FetchConfig, name):_}).",
                )


def _at_least_one(name: str, value: int | None) -> None:
    if value is not None and value < 1:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"`{name}` must be 1 or more",
            f"Pass `{name}` of 1 or more, or leave it out for the module's default.",
        )


class BatchReader:
    """A source's record batches, handed out `size` rows at a time: a batch larger than asked
    for is split, and its rest comes first in the next take."""

    def __init__(self, batches: Iterator[pa.RecordBatch]) -> None:
        import pyarrow as pa

        self._source = batches
        self._rest: pa.RecordBatch | None = None
        self._seen = False
        self.schema: pa.Schema = pa.schema([])  # the first batch's, once one came
        self.done = False  # the source has no more rows (or was closed)

    def take(self, size: int) -> pa.Table:
        """Up to `size` rows; fewer only when the source runs out, which sets `done`."""
        import pyarrow as pa

        parts: list[pa.RecordBatch] = []
        wanted = size
        while wanted > 0 and not self.done:
            batch = self._next()
            if batch is None:
                self.done = True
                break
            if batch.num_rows > wanted:
                batch, self._rest = batch.slice(0, wanted), batch.slice(wanted)
            parts.append(batch)
            wanted -= batch.num_rows
        return pa.Table.from_batches(parts, schema=self.schema)

    def stream(self) -> pa.RecordBatchReader:
        """The rest of the source as a `pyarrow.RecordBatchReader` that reads it batch by
        batch as it is read. The first batch is read now, for the schema; a failure while
        reading reaches whoever reads the stream, as it was raised. `close` still closes the
        source."""
        import pyarrow as pa

        first = self._next()

        def rest() -> Iterator[pa.RecordBatch]:
            batch = first
            while batch is not None:
                yield batch
                batch = self._next()
            self.done = True

        return pa.RecordBatchReader.from_batches(self.schema, rest())

    def _next(self) -> pa.RecordBatch | None:
        if self._rest is not None:
            batch, self._rest = self._rest, None
            return batch
        try:
            batch = next(self._source)
        except StopIteration:
            return None
        if not self._seen:
            self.schema, self._seen = batch.schema, True
        elif not batch.schema.equals(self.schema):
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "SCHEMA_CHANGED",
                "the source's batches do not share one schema",
                "A module's batches() must yield every batch with the first batch's columns "
                "and types; report it to the plugin's author with the run id.",
            )
        return batch

    def close(self) -> Issue | None:
        """Close the source: a generator's `finally` runs, so a query is cancelled. A failure
        is a warning: the rows already read are complete."""
        self.done, self._rest = True, None
        close = getattr(self._source, "close", None)
        if close is None:  # a plain iterator holds nothing to release
            return None
        try:
            close()
        except Exception as exc:  # the source's own cleanup failed: report its type only
            return Issue(
                "SOURCE_NOT_CLOSED",
                f"{type(exc).__name__} while closing the source",
                "The rows read are complete. The source may hold a connection or a file "
                "until the runtime ends; if this repeats, report it with the run id.",
            )
        return None


class SourceCursor:
    """fetch_many's open source, kept where the call runs (`TicketRun`) until it closes: it
    hands out the next batch on each request and keeps its place. Main never holds one."""

    def __init__(
        self, handler: FetchHandler, reader: BatchReader, size: int, first: pa.Table
    ) -> None:
        self.size = size  # rows per batch when a request names none
        self.first = first  # the batch taken when the cursor opened
        self.rows = first.num_rows  # rows handed out so far
        self.batches = 1
        self._handler = handler
        self._reader = reader

    def __repr__(self) -> str:
        return f"SourceCursor({self._handler.name}, rows={self.rows}, done={self.done})"

    @property
    def done(self) -> bool:
        return self._reader.done

    def take(self, size: int | None = None) -> pa.Table:
        """The next batch: up to `size` rows (default: the cursor's own size)."""
        table = self._reader.take(size or self.size)
        self.rows += table.num_rows
        self.batches += 1
        return table

    def empty(self) -> pa.Table:
        """No rows, with the source's columns."""
        return self._reader.schema.empty_table()

    def close(self) -> Outcome:
        """Close the source; the cursor's final report and its `rows` and `batches`."""
        problem = self._reader.close()
        return Outcome(
            report=dict(self._handler.source_report()),
            warnings=(*((problem,) if problem else ()), *self._handler.source_warnings()),
            metrics={"rows": self.rows, "batches": self.batches},
        )


class FetchHandler(Handler):
    """Base of a module's fetch verbs. Subclass it once per module: set `module` and
    `source_cls` (the params that name what to read), write `batches()`, and register
    `verbs()`. Each verb's params are `source_cls` plus the verb's own."""

    runs_in = "runtime"
    safety_tier = "S0"
    returns_value = True
    source_cls: ClassVar[type[Params]] = Params

    @abstractmethod
    def batches(self, params: Params, context: HandlerContext) -> Iterator[pa.RecordBatch]:
        """Yield the source's rows as record batches with one schema; with no rows, one
        empty batch with the schema. Release what you open in a `finally`: closing the
        generator is how a verb cancels the source."""

    def source_report(self) -> Mapping[str, Any]:
        """Optional: what the call's report says about the source, asked once it is closed."""
        return {}

    def source_warnings(self) -> Sequence[Issue]:
        """Optional: problems the source met without stopping (a part it could not read and
        skipped), asked once it is closed, as `source_report`; the call's warnings. Name
        what was skipped and the error's type, never its message: it can hold values."""
        return ()

    def source_label(self, params: Params) -> str:
        """Optional: how a message names the source (a file, a pattern's files), asked once
        it is closed, as `source_report`. Default: "the source"."""
        return "the source"

    def source_classification(self, params: Params) -> Classification | None:
        """Optional: the level of the data the source gives (the scope's or the lake's, the
        profile's), set on what fetch_one and fetch_all return (`Outcome.classification`) and
        on a cursor's run. An open cursor's batches carry no level: main gets it when the
        cursor closes. Asked once the first rows are read. None: the source names none."""
        return None

    @classmethod
    def planned_classification(cls, params: Params, ask: Ask) -> Classification | None:
        """Optional: the level of the rows, known before any is read, from main's answers.
        `fetch_all(to=)` passes it to its `dataset.write` child, whose grant names it, so it
        is asked twice: while planning (`ask` is `planner.ask`) and in the runtime (`ask` is
        answered from the ticket). Make the same calls both times, and agree with
        `source_classification`: a stricter level from it, once rows are read, refuses the
        write (CLASSIFICATION_NOT_PLANNED). None: the source names none (the write takes the
        rows as internal, as a value from the top level)."""
        return None

    @classmethod
    def classification_origin(cls, params: Params, ask: Ask) -> str | None:
        """Optional: what set `planned_classification`'s level, in a few words, when the
        data alone would not say (an SQL fetch: "lake crm, the strictest lake the query can
        see"). `fetch_all(to=)` passes it to its `dataset.write` child, whose
        CLASSIFICATION_BLOCKED hint names it; asked as `planned_classification` is (the same
        calls, while planning and in the runtime). None: nothing to add."""
        return None

    @classmethod
    def stage_source(cls, params: Params, planner: Planner) -> None:
        """Optional: copy what the source reads into the call's temp scope (`planner.stage`,
        which asks before a large copy). The verbs plan it last, once every other check of
        the call has passed (`fetch_all`'s `to=` write's too), so a refused call asks
        nothing and copies nothing; check the source in `plan()`."""

    @classmethod
    def verbs(cls) -> tuple[type[Handler], type[Handler], type[Handler]]:
        """`<module>.fetch_one`, `fetch_many` and `fetch_all`, built from this source."""
        return (_verb(cls, FetchOne), _verb(cls, FetchMany), _verb(cls, FetchAll))


class _Verb(FetchHandler):
    """What the three verbs share; `verbs()` combines one with the module's source."""

    op: ClassVar[str]
    head: ClassVar[str]  # the first line of the operation's help

    @classmethod
    def own_fields(cls) -> list[tuple[str, Any, Any]]:
        """The verb's own params, made fresh for each module (a dataclass field is not
        shared between classes)."""
        return []

    @classmethod
    def plan(cls, params: Any, planner: Planner) -> None:
        """The source's plan, then what the verb writes, then the source's copy: last, so
        nothing is copied for a call a check refuses."""
        super().plan(params, planner)
        cls._plan_write(params, planner)
        cls.stage_source(params, planner)

    @classmethod
    def _plan_write(cls, params: Any, planner: Planner) -> None:
        """fetch_all's `to=` write; the other verbs write nothing."""

    def _config(self) -> FetchConfig:
        config = self.context.config
        if not isinstance(config, FetchConfig):
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "NOT_A_FETCH_CONFIG",
                f"module {self.module!r} has a {type(config).__name__}, not a FetchConfig",
                f"Make the config class of `{self.module}` extend debox.dispatch.FetchConfig.",
            )
        return config

    def _open(self, params: Params) -> BatchReader:
        self._config()  # every verb refuses a module without a FetchConfig, alike
        return BatchReader(self.batches(params, self.context))

    def _failed(
        self, exc: DeboxError, reader: BatchReader, classification: Classification | None = None
    ) -> Outcome:
        """The source failed while it was read: close it, and keep both problems (and the
        level of the rows read, when it is known)."""
        problem = reader.close()
        return Outcome(
            Status.FAILED,
            dict(self.source_report()),
            warnings=(*((problem,) if problem else ()), *self.source_warnings()),
            errors=(Issue.from_error(exc),),
            classification=classification,
        )

    def _abort(self, reader: BatchReader) -> None:
        """A bug or Ctrl-C while reading: close the source on the way out. The exception
        goes on; a failure to close is logged (its code and type only), not dropped."""
        problem = reader.close()
        if problem is not None:
            log.warning("%s in %s: %s", problem.code, self.name, problem.message)

    def _outcome(
        self,
        params: Params,
        table: pa.Table,
        warnings: list[Issue],
        status: Status = Status.SUCCESS,
    ) -> Outcome:
        return Outcome(
            status,
            dict(self.source_report()),
            (*warnings, *self.source_warnings()),
            metrics={"rows": table.num_rows},
            value=table,
            classification=self.source_classification(params),
        )


def _allow() -> tuple[str, Any, Any]:
    return (
        "allow_classification",
        Classification | None,
        field(default=None, metadata={"help": "Accept data up to this level, for this call."}),
    )


class FetchOne(_Verb):
    op = "fetch_one"
    head = "Fetch the first row as a one-row table, then close the source."

    @classmethod
    def own_fields(cls) -> list[tuple[str, Any, Any]]:
        return [_allow()]

    def on_handle(self, request: Request) -> Outcome:
        reader = self._open(request.params)
        try:
            table = reader.take(1)
        except DeboxError as exc:
            return self._failed(exc, reader)
        except BaseException:
            self._abort(reader)
            raise
        problem = reader.close()
        return self._outcome(request.params, table, [problem] if problem else [])


class FetchMany(_Verb):
    op = "fetch_many"
    opens_cursor = True
    head = "Open a cursor and fetch its first `size` rows; the cursor gives the rest."

    @classmethod
    def own_fields(cls) -> list[tuple[str, Any, Any]]:
        size = field(
            default=None, metadata={"help": "Rows per batch (default: the module's fetch_size)."}
        )
        return [("size", int | None, size), _allow()]

    @classmethod
    def plan(cls, params: Any, planner: Planner) -> None:
        _at_least_one("size", params.size)
        super().plan(params, planner)

    def on_handle(self, request: Request) -> Outcome:
        size = request.params.size or self._config().fetch_size
        reader = self._open(request.params)
        try:
            first = reader.take(size)
        except DeboxError as exc:
            return self._failed(exc, reader)
        except BaseException:
            self._abort(reader)
            raise
        # the cursor's run keeps the level: main reads it from the call when the cursor closes
        level = self.source_classification(request.params)
        return Outcome(value=SourceCursor(self, reader, size, first), classification=level)


class FetchAll(_Verb):
    op = "fetch_all"
    head = "Fetch every row as one table, up to `max_rows`; or write them all to a lake table."

    @classmethod
    def own_fields(cls) -> list[tuple[str, Any, Any]]:
        def meta(default: Any, text: str, **more: Any) -> Any:
            return field(default=default, metadata={"help": text, **more})

        cap = "Stop after this many rows (default: the module's max_rows). Not with `to`."
        to = "Write every row to this lake table (alias.table) instead of returning them."
        return [
            ("max_rows", int | None, meta(None, cap)),
            ("to", str | None, meta(None, to, complete="lake_table")),
            ("mode", WriteMode, meta("append", "How `to` is written (merge: by `keys`).")),
            ("keys", tuple[str, ...], meta((), "The key columns of a merge into `to`.")),
            _allow(),
        ]

    @classmethod
    def plan(cls, params: Any, planner: Planner) -> None:
        _at_least_one("max_rows", params.max_rows)
        if params.to is None and (params.mode != "append" or params.keys):
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                "`mode` and `keys` say how `to` is written, and no `to` is given",
                "Leave out mode and keys to get the table, or pass to=<lake table>.",
            )
        if params.to is not None and params.max_rows is not None:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                "`max_rows` caps the table fetch_all returns, and `to` writes every row",
                "Leave out max_rows to write every row to the lake table, or read the first "
                f"rows with {cls.module}.fetch_many and write those with dataset.write.",
            )
        super().plan(params, planner)

    @classmethod
    def _plan_write(cls, params: Any, planner: Planner) -> None:
        if params.to is not None:
            level = cls.planned_classification(params, planner.ask)
            origin = cls.classification_origin(params, planner.ask)
            planner.fetch_targets(params, classification=level, level_from=origin)

    def on_handle(self, request: Request) -> Outcome:
        if request.params.to is not None:
            return self._write(request.params)
        cap = request.params.max_rows or self._config().max_rows
        reader = self._open(request.params)
        try:
            table = reader.take(cap)
            more = not reader.done and reader.take(1).num_rows > 0
        except DeboxError as exc:
            return self._failed(exc, reader)
        except BaseException:
            self._abort(reader)
            raise
        problem = reader.close()
        warnings = [problem] if problem else []
        if not more:
            return self._outcome(request.params, table, warnings)
        truncated = Issue(
            "TRUNCATED",
            f"{self.name} stopped at max_rows={cap:_}: the source has more rows",
            f"Read it in batches with {self.module}.fetch_many, write it to a lake table "
            "with to=..., or pass a larger max_rows.",
        )
        return self._outcome(request.params, table, [truncated, *warnings], Status.PARTIAL)

    def _write(self, params: Any) -> Outcome:
        """Every row to the lake table `to`, through the `dataset.write` child the plan
        granted (the same params: the level comes from the same answers). No table is
        returned: the call reports the source and the write (`written`), and a write that
        failed fails the call with its errors, its report kept (a contract's verdicts)."""

        def ask(operation: str, **kw: Any) -> Mapping[str, Any]:
            return self.context.dispatch(operation, **kw).report

        level = type(self).planned_classification(params, ask)
        origin = type(self).classification_origin(params, ask)
        reader = self._open(params)
        named: Classification | None = None
        try:
            rows = reader.stream()  # the first batch is read: the source knows its level
            named = self.source_classification(params)
            _check_planned(self.name, level, named)
            if not rows.schema.names:  # no records, so no columns, which no table can take
                return self._nothing_written(params, reader, level, named)
            # a failed write comes back as its result, so its report (a contract's verdicts)
            # is the call's too
            written = self.context.dispatch(
                "dataset.write",
                check=False,
                value=rows,
                table=params.to,
                mode=params.mode,
                keys=params.keys,
                allow_classification=params.allow_classification,
                classification=level,
                level_from=origin,
            )
        except DeboxError as exc:
            known = None if level is None and named is None else strictest(level, named)
            return self._failed(exc, reader, classification=known)
        except BaseException:
            self._abort(reader)
            raise
        problem = reader.close()
        # the write's report can hold rows of its table (a contract's verdict samples), so
        # the call is as strict as the write's outcome too, failed or not
        seen = written.classification
        return Outcome(
            Status.SUCCESS if written.ok else Status.FAILED,
            report={**self.source_report(), "written": dict(written.report)},
            warnings=(
                *written.warnings,
                *((problem,) if problem else ()),
                *self.source_warnings(),
            ),
            errors=written.errors,
            metrics={"rows": 0, **written.metrics},  # the write's: rows written, and so on
            classification=None if level is None and seen is None else strictest(level, seen),
        )

    def _nothing_written(
        self,
        params: Any,
        reader: BatchReader,
        level: Classification | None,
        named: Classification | None,
    ) -> Outcome:
        """A source with no records has no columns: no write is dispatched, so the table is
        left as it was (an overwrite would leave it with no columns), and the call succeeds
        with NO_RECORDS. `written` has a write's shape: no rows, and no version made."""
        problem = reader.close()
        # worded to be true whether the table exists or not: nothing looks it up
        message = (
            f"{self.source_label(params)} holds no records: nothing was written to {params.to}"
        )
        if params.mode == "overwrite":
            message += "; an overwrite with no records leaves any earlier rows in place"
        empty = Issue(
            "NO_RECORDS",
            message,
            "Nothing to do if the export was empty today; otherwise check the file and its "
            "records option.",
        )
        written = {
            "table": params.to,
            "version": None,
            "rows": 0,
            "mode": params.mode,
            "created": False,
            "dry_run": False,
        }
        return Outcome(
            Status.SUCCESS,
            report={**self.source_report(), "written": written},
            warnings=(empty, *((problem,) if problem else ()), *self.source_warnings()),
            metrics={"rows": 0},
            classification=None if level is None and named is None else strictest(level, named),
        )


def _check_planned(
    operation: str, planned: Classification | None, named: Classification | None
) -> None:
    """The level a source names while it runs must not be stricter than the planned one, the
    level the write was granted at: CLASSIFICATION_NOT_PLANNED, so rows are never written
    below their level. A planned level that is stricter is fine (over-classified)."""
    if named is None or (planned is not None and LEVELS.index(named) <= LEVELS.index(planned)):
        return
    why = (
        "The source names its level only while it runs, too late for the write's grant. Its "
        "plugin must implement planned_classification(params, ask)"
        if planned is None
        else "The source's plugin gave a lower level from planned_classification(params, ask) "
        "than its source_classification gives. The plugin must make them agree"
    )
    raise DeboxError(
        ErrorCategory.PERMISSION,
        "CLASSIFICATION_NOT_PLANNED",
        f"{operation} gives {named} rows, and its write to `to` was planned at "
        f"{planned or 'no level (internal)'}",
        f"{why}, so a write can be granted at the rows' level; report it to the plugin's "
        "author. Until then, fetch the rows without `to`.",
    )


def _verb(source: type[FetchHandler], verb: type[_Verb]) -> type[Handler]:
    """One verb over `source`: its params are the source's plus the verb's own."""
    own = verb.own_fields()
    taken = {f.name for f in dataclasses.fields(source.source_cls)}
    clash = sorted(taken & {name for name, _, _ in own})
    if clash:
        raise DeboxError(
            ErrorCategory.INTERNAL,
            "FETCH_PARAM_CLASH",
            f"{source.source_cls.__name__}.{clash[0]} clashes with a param of {verb.op}",
            "Rename it: the fetch verbs add size, max_rows, to, mode, keys and "
            "allow_classification.",
        )
    params = dataclasses.make_dataclass(
        f"{verb.__name__}Params",
        own,
        bases=(source.source_cls,),
        frozen=True,
        kw_only=True,
        module=source.__module__,
    )
    about = inspect.cleandoc(source.__doc__ or "")
    attrs = {
        "__doc__": f"{verb.head}\n\n{about}".strip(),
        "__module__": source.__module__,
        "name": f"{source.module}.{verb.op}",
        "params_cls": params,
    }
    return type(f"{source.__name__}{verb.__name__}", (verb, source), attrs)


def opens_cursor(handler: type[Handler]) -> bool:
    """Whether calls of `handler` open a cursor (a module's fetch_many)."""
    return handler.opens_cursor
