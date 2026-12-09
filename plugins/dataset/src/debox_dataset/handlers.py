"""Handlers of the dataset plugin: lake tables written, read and inspected in a runtime.

Every operation touches a Delta table, so it runs in a runtime. `plan()` asks main where the
table is (`refs.locate`), and the runtime asks again with the same params, answered from the
ticket: one function makes both sets of calls, so they always match. Rows travel only as the
call's value; reports, metrics and errors carry names, versions and counts.
"""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue, Status
from debox.core import rules as core_rules
from debox.core.classification import check_classification, strictest
from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import FetchHandler, Handler, HandlerContext, Outcome, Request
from debox_dataset import refs
from debox_dataset.catalog import contract_unreadable
from debox_dataset.params import HistoryParams, RowsParams, TableParams, WriteParams

if TYPE_CHECKING:
    import pyarrow as pa

    from debox.dispatch import Planner

# A value's level is its producer's: an operation that writes its rows says so (fetch_all's
# to= passes `classification`); a value from the top level is internal.
VALUE_LEVEL: Classification = "internal"
_SHOWN = 5  # the failed rules a message names; the report's verdicts hold them all


def delta_engine() -> Any:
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

    A table with a contract (`dataset.contract`) is checked as the write would leave it: an
    append's existing rows and new rows, an overwrite's new rows. A failed error-level rule
    writes nothing and fails the call with CONTRACT_FAILED, the verdicts in its report
    (`report["verdicts"]`, with sample rows); a failed warn-level rule writes, with a
    CONTRACT_WARNING. A dry run checks the contract too. A report's `version` is the version
    the write made (or, in a dry run, would make); on CONTRACT_FAILED it is the table's
    current version, as nothing was written. Such a table takes one write at a time: another
    waits for the first (TABLE_BUSY after a minute).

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
        _no_real_write_in_a_dry_run(params, planner)
        ref = _target(params)
        # a dry run or explain gets a read path: nothing may be written (C9)
        found = refs.locate(planner.ask, ref, write=not (planner.dry_run or params.dry_run))
        # refused here, before a runtime starts or a value (or a query's rows) is sent;
        # on_handle checks again, with the same answers
        _check_level(params, found)
        _contract_of(planner.ask, ref)  # the rules, from main, and their targets' read paths
        # a new table is registered after the write; a write that is a dry run itself (a
        # child of a call that is not) registers nothing, so it plans no register either
        if refs.artifact_id(planner.ask, ref) is None and not params.dry_run:
            planner.defer("artifacts.register", **_registration(found))

    def on_handle(self, request: Request) -> Outcome:
        p: WriteParams = request.params
        ref = _target(p)
        ask = asker(self.context)
        found = refs.locate(ask, ref, write=not p.dry_run)
        artifact = refs.artifact_id(ask, ref)
        contract = _contract_of(ask, ref)
        delta = delta_engine()
        data = delta.arrow_value(request.value)
        _check_columns(ref, data)
        override = _check_level(p, found)
        if contract.rules:
            return self._checked(request, found, data, contract, artifact, override)
        batch_rows = self.context.config.write_batch_rows
        if p.dry_run:
            temp = self.context.tenant.temp
            done = delta.dry_run(found, data, mode=p.mode, batch_rows=batch_rows, scratch=temp)
        else:
            done = delta.write(
                found, data, mode=p.mode, run_id=request.run_id, batch_rows=batch_rows
            )
        return self._written(p, found, done, artifact, override)

    def _checked(
        self,
        request: Request,
        found: refs.Located,
        data: pa.Table | pa.RecordBatchReader,
        contract: _Contract,
        artifact: str | None,
        override: dict[str, str] | None,
    ) -> Outcome:
        """A write to a table with a contract, in this order: the data's columns checked (a
        quick refusal, before a reader's whole source is staged or a lock waited for), the new
        rows staged once, cast to the types the table keeps (so the contract sees the values
        the table will hold, timestamps cut to the microsecond), the table's write lock (held
        until the commit; a dry run takes none), the schema check again only if the table
        changed meanwhile (or staging left other types than those checked), the contract over
        the table as the write would leave it, then the write, once the table is confirmed
        still there (TABLE_GONE: a drop moved it meanwhile)."""
        p: WriteParams = request.params
        delta = delta_engine()
        temp = self.context.tenant.temp
        batch_rows = self.context.config.write_batch_rows
        # the verdicts' samples hold the table's rows, the new rows and the targets' rows
        level = strictest(
            found.level,
            p.classification or VALUE_LEVEL,
            *(target.level for target in contract.targets.values()),
        )
        first = delta.check_schema(found, data.schema, p.mode, temp)  # before a row is read
        with contextlib.ExitStack() as held:
            # staging reads only the producer, so a slow source holds no lock while it runs
            rows = held.enter_context(delta.staged(data, temp, batch_rows, first.fit))
            if not p.dry_run:
                held.enter_context(delta.write_lock(found))
            there = delta.exists(found)
            same = rows.schema.equals(first.fit.schema) and delta.unchanged(found, first)
            checked = first if same else delta.check_schema(found, rows.schema, p.mode, temp)
            try:
                current, verdicts = duckdb_engine().contract(
                    found,
                    rows.source,
                    contract.rules,
                    contract.targets,
                    mode=p.mode,
                    temp=temp,
                    now=datetime.now(UTC),
                    sample=self.context.config.sample_rows,
                )
            except DeboxError as exc:
                raise contract_rule_failed(exc, found.ref.name, contract.rules) from None
            if failed_rules(verdicts):
                return _contract_failed(p, found.ref, current, verdicts, level)
            if p.dry_run:
                counted = delta.count(rows.rows(), batch_rows, checked.fit)
                done = delta.Written(checked.version, *counted)
            elif there and not delta.exists(found):  # a new table here would lack the contract
                raise delta.table_gone(found)
            else:
                done = delta.write(
                    found, rows.rows(), mode=p.mode, run_id=request.run_id, batch_rows=batch_rows
                )
            done = dataclasses.replace(done, truncated=rows.truncated)  # cut once, by staging
        written = self._written(p, found, done, artifact, override)
        return dataclasses.replace(
            written,
            report={**written.report, "verdicts": [v.to_dict() for v in verdicts]},
            warnings=(
                *written.warnings,
                *(_contract_warning(found.ref, v) for v in warned_rules(verdicts)),
            ),
            metrics={**written.metrics, **verdict_counts(verdicts)},
            classification=level,
        )

    def _written(
        self,
        p: WriteParams,
        found: refs.Located,
        done: Any,
        artifact: str | None,
        override: dict[str, str] | None,
    ) -> Outcome:
        """A write that went through (or a dry run): a new table is registered, unless it
        was a dry run."""
        created = artifact is None
        if created and not p.dry_run:
            self.context.dispatch("artifacts.register", **_registration(found))
        report: dict[str, Any] = {
            "table": found.ref.name,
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
        cut = done.truncated
        return Outcome(
            report=report,
            warnings=(_truncated_warning(found.ref, cut),) if cut else (),
            metrics={"rows": done.rows, "batches": done.batches},
            artifacts=touched,
        )


def _registration(found: refs.Located) -> dict[str, Any]:
    """A new table's `artifacts.register` params, as `plan()` defers them and the runtime
    asks: named alias.table, and tagged with its lake's scope id (`refs.lake_tag`)."""
    return {
        "type": refs.ARTIFACT_TYPE,
        "name": found.ref.name,
        "tags": [refs.lake_tag(found.lake_id)],
    }


@dataclass(frozen=True)
class _Contract:
    """A table's contract as a write plans it: the rules main keeps, and each relationship
    target's place (read at its current version)."""

    rules: list[dict[str, Any]]
    targets: dict[str, refs.Located]


def _contract_of(ask: refs.Ask, ref: refs.TableRef) -> _Contract:
    """The table's contract (`dataset.contract_rules`, answered in main) and its targets:
    `plan()` and the runtime ask the same things. A rule whose `to` is the table itself
    reads the table as the write leaves it, so it needs no other place."""
    rules = list(ask("dataset.contract_rules", table=ref.name)["rules"])
    return _Contract(rules, relationship_targets(ask, rules, own=ref.name, contract_of=ref.name))


def _contract_failed(
    p: WriteParams,
    ref: refs.TableRef,
    version: int | None,
    verdicts: Sequence[core_rules.Verdict],
    level: Classification,
) -> Outcome:
    """CONTRACT_FAILED, returned so the verdicts stay in the report: the message names the
    failed rules and counts, never a value; nothing was written (`version` is the table's)."""
    failed = failed_rules(verdicts)
    name, n = ref.name, len(failed)
    return Outcome(
        status=Status.FAILED,
        report={
            "table": name,
            "version": version,
            "verdicts": [v.to_dict() for v in verdicts],
            "dry_run": p.dry_run,
            "mode": p.mode,
        },
        warnings=tuple(_contract_warning(ref, v) for v in warned_rules(verdicts)),
        errors=(
            Issue(
                "CONTRACT_FAILED",
                f"{n} contract rule{'s' * (n != 1)} failed on {name}: {rule_labels(failed)}",
                "Nothing was written. The report's `verdicts` hold every rule's result and up "
                "to `sample_rows` violating rows each (--json; from Python, OperationError's "
                f".result.report). Check the table as it is now: debox dataset check {name}; "
                f"try other rules first: debox dataset check {name} --rules-scope SCOPE "
                "--rules-file FILE. Then fix the rows, or the contract (debox dataset "
                "contract).",
                ErrorCategory.CONFLICT,
            ),
        ),
        metrics=verdict_counts(verdicts),
        classification=level,
    )


def _truncated_warning(ref: refs.TableRef, cut: Mapping[str, int]) -> Issue:
    """TIMESTAMP_TRUNCATED: Delta keeps timestamps to the microsecond, so a write cuts what
    is below it, the one change it makes to a value; each column and how many values."""
    counts = ", ".join(f"{n} value{'s' * (n != 1)} of {column}" for column, n in cut.items())
    return Issue(
        "TIMESTAMP_TRUNCATED",
        f"{ref.name} keeps timestamps to the microsecond, so the sub-microsecond part was cut "
        f"from {counts}",
        "Nothing to do if microseconds are enough; to keep the nanoseconds, write them as an "
        "integer column of their own as well.",
    )


def _contract_warning(ref: refs.TableRef, verdict: core_rules.Verdict) -> Issue:
    return Issue(
        "CONTRACT_WARNING",
        f"a warn rule of {ref.name}'s contract failed: {rule_labels([verdict])}",
        "A warn-level rule does not stop the write; the report's `verdicts` hold its sample rows.",
    )


def failed_rules(verdicts: Sequence[core_rules.Verdict]) -> list[core_rules.Verdict]:
    """The error-level rules that failed: a check or a write fails on them."""
    return [v for v in verdicts if v.level == "error" and not v.passed]


def warned_rules(verdicts: Sequence[core_rules.Verdict]) -> list[core_rules.Verdict]:
    """The warn-level rules that failed: a warning each."""
    return [v for v in verdicts if v.level != "error" and not v.passed]


def verdict_counts(verdicts: Sequence[core_rules.Verdict]) -> dict[str, int]:
    """The metrics of a check or a checked write: rules run, failed and warned."""
    failed, warned = failed_rules(verdicts), warned_rules(verdicts)
    return {"rules": len(verdicts), "failed": len(failed), "warned": len(warned)}


def relationship_targets(
    ask: refs.Ask,
    rules: Sequence[Mapping[str, Any]],
    *,
    own: str | None = None,
    contract_of: str | None = None,
) -> dict[str, refs.Located]:
    """Each relationship rule's other table, by the rule's `to`, and it must exist
    (TABLE_NOT_FOUND, with close names, while planning). Its current version is read: a `to`
    with `@N` is refused by `load_rules`, which runs first. `own` (a write's table) is left
    out: a rule naming it reads the table itself. `contract_of`: the table whose contract
    holds the rules, which a refusal then says to update."""
    targets: dict[str, refs.Located] = {}
    for n, rule in enumerate(rules, 1):
        to = rule["to"] if rule["type"] == "relationship" else None
        if to is None or to in targets or to == own:
            continue
        try:
            targets[to] = find_table(ask, refs.parse_table(to))
        except DeboxError as exc:
            if contract_of is None or exc.category is not ErrorCategory.NOT_FOUND:
                raise
            raise _stale_target(exc, contract_of, _label(n, rule), to) from None
    return targets


def _label(n: int, rule: Mapping[str, Any]) -> str:
    """A rule's label, as the engine names it in a verdict or an error: its name, else
    `<n>:<type>` (n counts from 1)."""
    return str(rule.get("name") or f"{n}:{rule['type']}")


def contract_rule_failed(
    exc: DeboxError, table: str, rules: Sequence[Mapping[str, Any]]
) -> DeboxError:
    """A rule of `table`'s contract that cannot run on it (INVALID_RULES: a column the table
    does not have, a `sql` rule the engine refuses): the contract is what to fix, so the
    error says whose rule it is, as `_stale_target` does, and keeps the engine's hint (its
    close names). The engine puts the rule's label first; any other error is returned as
    it is."""
    if exc.code != core_rules.INVALID_RULES:
        return exc
    labels = [_label(n, rule) for n, rule in enumerate(rules, 1)]
    label = max((x for x in labels if exc.message.startswith(f"{x}: ")), key=len, default=None)
    why = exc.message if label is None else exc.message[len(label) + 2 :]
    whose = f"{table}'s contract" if label is None else f"rule {label} of {table}'s contract"
    return DeboxError(
        exc.category,
        exc.code,
        f"{whose}: {why}",
        f"Fix the rule in the contract: debox dataset contract {table} --rules-scope SCOPE "
        f"--rules-file FILE (or --rules '[...]'); try rules first with debox dataset check "
        f"{table} --rules '[...]'. {exc.hint or ''}".rstrip(),
    )


def _stale_target(exc: DeboxError, table: str, label: str, to: str) -> DeboxError:
    """A contract's relationship target that is not there: the rule names it by alias, so a
    lake's alias change leaves it behind. Every write stays refused (fail-closed) until the
    contract names the table as it is now."""
    return DeboxError(
        exc.category,
        exc.code,
        f"rule {label} of {table}'s contract names {to}: {exc.message}",
        f"A relationship rule names its other table by its lake's alias, which an alias "
        f"change does not follow. Update the contract to name the table as it is now: debox "
        f"dataset contract {table} --rules-scope SCOPE --rules-file FILE (or --rules "
        f"'[...]'); see it with debox dataset show {table}. {exc.hint}".rstrip(),
    )


def rule_labels(verdicts: Sequence[core_rules.Verdict]) -> str:
    """The rules' labels and violation counts (the first few): never a value from a row."""
    shown = [f"{v.rule} ({v.detail or f'{v.violations} violations'})" for v in verdicts[:_SHOWN]]
    more = len(verdicts) - _SHOWN
    return "; ".join(shown) + (f"; and {more} more" if more > 0 else "")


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


def _no_real_write_in_a_dry_run(params: WriteParams, planner: Planner) -> None:
    """DRY_RUN_CHILD_WRITES: a child write that is not a dry run, of a call that is one. A
    top-level call's planner is a dry run exactly when the call is (`call_dry_run`), and a
    child's planner keeps its parent's, so a top-level write is never refused. Explaining
    the parent refuses as running it would; a dry run is granted no write path, so without
    this the write would fail in the runtime, after the parent had started."""
    if planner.call_dry_run and not params.dry_run:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "DRY_RUN_CHILD_WRITES",
            f"dataset.write of {params.table} would write, and the call it runs in is a dry run",
            "A dry run writes nothing, its children included: pass dry_run=True to "
            "dataset.write when the calling operation is a dry run (pass its own dry_run "
            "on), or run that operation without dry_run.",
        )


def _check_columns(ref: refs.TableRef, data: pa.Table | pa.RecordBatchReader) -> None:
    """No table can hold rows with no columns, or with two columns (or two fields of a
    struct) of one name, as Delta takes `a` and `A` as one: refused here, not by Delta, whose
    error says only that the table was not written, or by a pyarrow error that names no
    column."""
    if not data.schema.names:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "NO_COLUMNS",
            f"the rows passed have no columns, so {ref.name} was not written",
            "Pass a table with at least one column.",
        )
    if repeated := _repeated(data.schema):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "DUPLICATE_COLUMNS",
            "the rows passed repeat column names, which Delta does not tell apart by case: "
            f"{'; '.join(repeated)}; {ref.name} was not written",
            "Rename or drop one of each pair, then write again.",
        )


def _repeated(fields: Iterable[pa.Field], path: str = "") -> list[str]:
    """Each name given more than once among `fields`, ignoring case, by its path, in the
    order first given (`id twice`, or `a and A` when the cases differ); then those inside
    each struct, also one in a list, map or dictionary (`s.a and s.A`)."""
    groups: dict[str, list[str]] = {}
    for field in fields:
        groups.setdefault(field.name.casefold(), []).append(path + field.name)
    said: list[str] = []
    for group in (group for group in groups.values() if len(group) > 1):
        if len(set(group)) == 1:
            times = "twice" if len(group) == 2 else f"{len(group)} times"
            said.append(f"{group[0]} {times}")
        else:
            said.append(f"{', '.join(group[:-1])} and {group[-1]}")
    for field in fields:
        said += _repeated(_struct_fields(field.type), f"{path}{field.name}.")
    return said


def _struct_fields(type_: pa.DataType) -> list[pa.Field]:
    """The fields of the struct `type_` is or holds: in a list or dictionary its values',
    in a map its items'. None for any other type."""
    import pyarrow as pa

    while not pa.types.is_struct(type_):
        if pa.types.is_map(type_):
            type_ = type_.item_type
            continue
        type_ = getattr(type_, "value_type", None)  # every list kind, and a dictionary
        if type_ is None:
            return []
    return list(type_)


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
        facts = delta_engine().describe(found)
        rules = list(entry["rules"])
        contract: dict[str, Any] = {"count": len(rules), "rules": rules}
        warnings: tuple[Issue, ...] = ()
        if entry["unreadable"]:  # damaged: shown as such, with how to put it right
            contract = {"unreadable": True}
            warnings = (Issue.from_error(contract_unreadable(found.ref.name)),)
        return Outcome(
            report={
                "table": found.ref.name,
                "lake": found.ref.alias,
                "scope": found.scope,
                **facts,
                "level": found.level,
                "artifact_id": artifact,
                "note": entry["note"],
                "contract": contract,
            },
            warnings=warnings,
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
        versions = delta_engine().history(found, p.limit)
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
        version, batches = delta_engine().read_batches(found, context.config.fetch_size)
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
