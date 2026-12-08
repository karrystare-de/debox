"""`dataset.profile`, `dataset.check` and `dataset.reconcile`: what lake tables hold, whether
they keep their rules, and whether two of them agree.

Both read every row of one table version in a runtime, on a DuckDB connection of the call's
own. `check` takes its rules inline or from a TOML file in a scope: main reads the file while
planning (`dataset.read_rules`), so the ticket carries the parsed rules and the runtime reads
no file. A failed rule is a *returned* FAILED outcome, not a raised error, so the verdicts (and
their sample rows) survive in the report; so is a reconcile that finds differences.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue, Status
from debox.core import rules as core_rules
from debox.core.classification import strictest
from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import Outcome, Request
from debox_dataset import refs
from debox_dataset.handlers import DatasetHandler, asker, duckdb_engine, find_table
from debox_dataset.params import CheckParams, ProfileParams, ReconcileParams

if TYPE_CHECKING:
    from debox.dispatch import Planner

_SHOWN = 5  # the failed rules a message names; the report's verdicts hold them all
_INLINE_FORM = 'debox dataset check sales.orders --rules \'[{"type": "not_null", "column": "id"}]\''
_FILE_FORM = "debox dataset check sales.orders --rules-scope work/rules --rules-file orders.toml"
_RULES_FORMS = f"Pass rules inline: {_INLINE_FORM}; or from a TOML file in a scope: {_FILE_FORM}"
_CONTRACT = "debox dataset contract sales.orders --rules-scope work/rules --rules-file orders.toml"


class Profile(DatasetHandler):
    """Profile a lake table: type, range, distinct count, nulls and quartiles of each column.

    DuckDB's SUMMARIZE over every row of the table (`alias.table@3`: version 3). Returns one
    row per column; values are JSON-safe (decimals and times as text)."""

    name = "dataset.profile"
    params_cls = ProfileParams
    history_keys = ("table", "version")

    @classmethod
    def plan(cls, params: ProfileParams, planner: Planner) -> None:
        find_table(planner.ask, refs.parse_table(params.table))

    def on_handle(self, request: Request) -> Outcome:
        found = find_table(asker(self.context), refs.parse_table(request.params.table))
        version, columns = duckdb_engine().profile(found, temp=self.context.tenant.temp)
        rows = columns[0]["count"] if columns else 0
        return Outcome(
            report={"table": found.ref.name, "version": version, "columns": columns},
            metrics={"columns": len(columns), "rows": rows},
            classification=found.level,
        )


class Check(DatasetHandler):
    """Check a lake table against quality rules: one verdict per rule, with sample rows.

    Rules are `rules=[{"type": "not_null", "column": "id"}, ...]` or a TOML file of [[rules]]
    tables (`rules_scope` and `rules_file`); given neither, the table's contract is checked
    (`dataset.contract`). `alias.table@3` checks version 3. The types are
    not_null, unique, accepted_values, range, relationship, freshness, sql, row_count,
    columns and expect; a rule's `level` is error (default) or warn. A `sql` rule selects the
    violating rows from view `data`, the checked table, plus the views of the relationship
    targets the same check reads (`__to_N`); every target's level counts in the result's
    classification. It never sees other lake tables.

    A failed error-level rule fails the call (CLI exit 1) but the report keeps every verdict:
    `report["verdicts"]`, with up to `sample_rows` violating rows each. From Python a failed
    check raises OperationError; its `.result.report["verdicts"]` holds them. A failed
    warn-level rule is a RULE_WARNING and the call succeeds."""

    name = "dataset.check"
    params_cls = CheckParams
    history_keys = ("table", "version")

    @classmethod
    def plan(cls, params: CheckParams, planner: Planner) -> None:
        _setup(planner.ask, params)

    def on_handle(self, request: Request) -> Outcome:
        p: CheckParams = request.params
        found, rules, targets = _setup(asker(self.context), p)
        version, verdicts = duckdb_engine().check(
            found,
            rules,
            targets,
            temp=self.context.tenant.temp,
            now=datetime.now(UTC),
            sample=self.context.config.sample_rows,
        )
        level = strictest(found.level, *(t.level for t in targets.values()))
        return _outcome(found.ref.name, version, verdicts, level)


class Reconcile(DatasetHandler):
    """Reconcile two lake tables, or two versions of one, and report what differs.

    Rows match by `keys` (case-insensitive column names). Values compare in a canonical form:
    NULL is not '', decimals compare at the wider scale, timestamps as UTC, text in NFC, floats
    within `float_tolerance`. `group_by` and `measures` also compare each measure's exact sum
    per group; `exclude` skips columns that differ by design. `alias.table@3` names version 3:
    `sales.orders@3` against `sales.orders` compares two versions.

    The report holds `summary` (exact counts), `duplicate_keys`, `mismatches` and `groups`
    (each capped at `sample_rows`). Any difference, duplicate keys included, fails the call
    (TABLES_DIFFER, CLI exit 1) and keeps the report. From Python it raises OperationError;
    its `.result.report` holds the details."""

    name = "dataset.reconcile"
    params_cls = ReconcileParams
    history_keys = ("left", "right")

    @classmethod
    def plan(cls, params: ReconcileParams, planner: Planner) -> None:
        _sides(planner.ask, params)

    def on_handle(self, request: Request) -> Outcome:
        p: ReconcileParams = request.params
        left, right = _sides(asker(self.context), p)
        left_version, right_version, got = duckdb_engine().reconcile(
            left,
            right,
            keys=p.keys,
            group_by=p.group_by,
            measures=p.measures,
            exclude=p.exclude,
            tolerance=p.float_tolerance,
            temp=self.context.tenant.temp,
            sample=self.context.config.sample_rows,
        )
        summary = got.summary
        differences = _differences(summary)
        report = core_rules.json_safe(
            {
                "left": left.ref.name,
                "left_version": left_version,
                "right": right.ref.name,
                "right_version": right_version,
                "matched": not differences,
                "summary": summary,
                "duplicate_keys": got.duplicate_keys,
                "mismatches": got.mismatches,
                "groups": got.groups,
            }
        )
        return Outcome(
            status=Status.FAILED if differences else Status.SUCCESS,
            report=report,
            errors=(_differ(summary),) if differences else (),
            warnings=tuple(got.warnings),
            metrics={k: v for k, v in summary.items() if isinstance(v, int)},
            classification=strictest(left.level, right.level),
        )


def _sides(ask: refs.Ask, params: ReconcileParams) -> tuple[refs.Located, refs.Located]:
    """What a reconcile needs, in the order its refusals come: the parameters, then the two
    tables. `plan()` and the runtime both call it, so they ask the same things."""
    _refuse_bad_params(params)
    return (
        find_table(ask, refs.parse_table(params.left)),
        find_table(ask, refs.parse_table(params.right)),
    )


def _refuse_bad_params(params: ReconcileParams) -> None:
    if not params.keys:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "keys needs at least one column: rows are matched by their key",
            "Name the columns that identify a row: debox dataset reconcile a.t b.t --keys id",
        )
    if bool(params.group_by) != bool(params.measures):
        given, missing = ("group_by", "measures") if params.group_by else ("measures", "group_by")
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{given} needs {missing} too: group sums are compared per group",
            f"Add {missing}, or leave out {given}.",
        )
    tolerance = params.float_tolerance
    if not math.isfinite(tolerance) or tolerance < 0:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "float_tolerance must be a finite number that is not negative",
            "Use a small non-negative number, e.g. 1e-9 (the default), or 0 for an exact match.",
        )


def _differences(s: Mapping[str, Any]) -> bool:
    return any(
        s[k]
        for k in (
            "mismatched_values",
            "only_left",
            "only_right",
            "group_differences",
            "left_duplicate_keys",
            "right_duplicate_keys",
        )
    )


def _differ(s: Mapping[str, Any]) -> Issue:
    """The counts of what differs: numbers only, never a key or a value."""
    return Issue(
        "TABLES_DIFFER",
        f"the tables differ: {s['mismatched_values']} value, {s['only_left'] + s['only_right']} "
        f"key-only ({s['only_left']} left, {s['only_right']} right) and "
        f"{s['group_differences']} group differences; duplicate keys: "
        f"{s['left_duplicate_keys']} left, {s['right_duplicate_keys']} right",
        "The report's `mismatches`, `groups` and `duplicate_keys` hold up to `sample_rows` "
        "of each (--json shows them). Skip columns that differ by design with exclude, "
        "or fix the data.",
        ErrorCategory.CONFLICT,
    )


def _setup(
    ask: refs.Ask, params: CheckParams
) -> tuple[refs.Located, list[dict[str, Any]], dict[str, refs.Located]]:
    """What a check needs, in the order its refusals come: the table, the rules, then each
    relationship target. `plan()` and the runtime both call it, so they ask the same things."""
    found = find_table(ask, refs.parse_table(params.table))
    rules = _rules_of(ask, params, found.ref.name)
    return found, rules, _targets(ask, rules)


def _rules_of(ask: refs.Ask, params: CheckParams, table: str) -> list[dict[str, Any]]:
    """The rules given (inline, or the file's: main reads and validates it), else the
    table's contract (`dataset.contract_rules`); RULES_REQUIRED when there are none."""

    def read(scope: str, path: str) -> list[dict[str, Any]]:
        return list(ask("dataset.read_rules", scope=scope, path=path)["rules"])

    rules = given_rules(
        params.rules, params.rules_scope, params.rules_file, read=read, file_form=_FILE_FORM
    )
    if rules is None:  # no rules given: the table's contract, if it has one
        rules = list(ask("dataset.contract_rules", table=table)["rules"])
    if not rules:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "RULES_REQUIRED",
            f"dataset.check needs rules to check, and {table} has no contract",
            f"{_RULES_FORMS}. Or give the table a contract, which check then uses: {_CONTRACT}",
        )
    return rules


def given_rules(
    rules: list[dict[str, Any]] | None,
    scope: str | None,
    path: str | None,
    *,
    read: Callable[[str, str], list[dict[str, Any]]],
    file_form: str,
) -> list[dict[str, Any]] | None:
    """The rules a call was given: inline (validated here), or the TOML file `path` in
    `scope`, which `read` reads and validates in main; None when it was given neither. Both,
    or half the file pair, is INVALID_PARAMS (`file_form` is the hint's example)."""
    pair = (scope, path)
    if rules is not None and pair != (None, None):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "pass rules or a rules file, not both",
            "Leave out rules_scope and rules_file to pass inline rules, or leave out rules "
            "to read a file.",
        )
    if rules is not None:
        return core_rules.load_rules(rules)
    if scope is None and path is None:
        return None
    if scope is None or path is None:
        missing = "rules_scope" if scope is None else "rules_file"
        given = "rules_file" if scope is None else "rules_scope"
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{given} needs {missing} too: a rules file is a path inside a scope",
            f"Add {missing}, as in: {file_form}",
        )
    return read(scope, path)


def _targets(ask: refs.Ask, rules: Sequence[Mapping[str, Any]]) -> dict[str, refs.Located]:
    """Each relationship rule's other table, by the rule's `to`, and it must exist
    (TABLE_NOT_FOUND, with close names, while planning). Its current version is read: a `to`
    with `@N` is refused by `load_rules`, which runs first."""
    targets: dict[str, refs.Located] = {}
    for rule in rules:
        if rule["type"] != "relationship" or rule["to"] in targets:
            continue
        targets[rule["to"]] = find_table(ask, refs.parse_table(rule["to"]))
    return targets


def _outcome(
    table: str, version: int, verdicts: Sequence[core_rules.Verdict], level: Classification
) -> Outcome:
    """The verdicts as an outcome: FAILED (returned, so the report stays) when an error-level
    rule failed, a warning for each failed warn-level rule."""
    failed = [v for v in verdicts if not v.passed]
    errors = [v for v in failed if v.level == "error"]
    warned = [v for v in failed if v.level != "error"]
    return Outcome(
        status=Status.FAILED if errors else Status.SUCCESS,
        report={"table": table, "version": version, "verdicts": [v.to_dict() for v in verdicts]},
        warnings=tuple(_warning(v) for v in warned),
        errors=(_failure(errors),) if errors else (),
        metrics={"rules": len(verdicts), "failed": len(errors), "warned": len(warned)},
        classification=level,
    )


def _failure(errors: Sequence[core_rules.Verdict]) -> Issue:
    return Issue(
        "RULE_FAILED",
        f"{len(errors)} rule{'s' * (len(errors) != 1)} failed: {_named(errors)}",
        "The report's `verdicts` hold every rule's result and up to `sample_rows` violating "
        "rows each (debox dataset check ... --json); fix the data, or the rule.",
        ErrorCategory.CONFLICT,
    )


def _warning(verdict: core_rules.Verdict) -> Issue:
    return Issue(
        "RULE_WARNING",
        f"warn rule failed: {_named([verdict])}",
        "A warn-level rule does not fail the call; the report's `verdicts` hold its sample rows.",
    )


def _named(verdicts: Sequence[core_rules.Verdict]) -> str:
    """The rules' labels and violation counts: never a value from a row."""
    shown = [f"{v.rule} ({v.detail or f'{v.violations} violations'})" for v in verdicts[:_SHOWN]]
    more = len(verdicts) - _SHOWN
    return "; ".join(shown) + (f"; and {more} more" if more > 0 else "")


HANDLERS = (Profile, Check, Reconcile)
