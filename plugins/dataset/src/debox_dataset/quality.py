"""`dataset.profile` and `dataset.check`: what a lake table holds, and whether it keeps its rules.

Both read every row of one table version in a runtime, on a DuckDB connection of the call's
own. `check` takes its rules inline or from a TOML file in a scope: main reads the file while
planning (`dataset.read_rules`), so the ticket carries the parsed rules and the runtime reads
no file. A failed rule is a *returned* FAILED outcome, not a raised error, so the verdicts (and
their sample rows) survive in the report.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
from debox_dataset.params import CheckParams, ProfileParams

if TYPE_CHECKING:
    from debox.dispatch import Planner

_SHOWN = 5  # the failed rules a message names; the report's verdicts hold them all
_INLINE_FORM = 'debox dataset check sales.orders --rules \'[{"type": "not_null", "column": "id"}]\''
_FILE_FORM = "debox dataset check sales.orders --rules-scope work/rules --rules-file orders.toml"
_RULES_FORMS = f"Pass rules inline: {_INLINE_FORM}; or from a TOML file in a scope: {_FILE_FORM}"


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
    tables (`rules_scope` and `rules_file`); `alias.table@3` checks version 3. The types are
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


def _setup(
    ask: refs.Ask, params: CheckParams
) -> tuple[refs.Located, list[dict[str, Any]], dict[str, refs.Located]]:
    """What a check needs, in the order its refusals come: the table, the rules, then each
    relationship target. `plan()` and the runtime both call it, so they ask the same things."""
    found = find_table(ask, refs.parse_table(params.table))
    rules = _rules_of(ask, params)
    return found, rules, _targets(ask, rules)


def _rules_of(ask: refs.Ask, params: CheckParams) -> list[dict[str, Any]]:
    """The rules: inline (validated here), or the file's (main reads and validates it)."""
    pair = (params.rules_scope, params.rules_file)
    if params.rules is None and pair == (None, None):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "RULES_REQUIRED",
            "dataset.check needs rules to check",
            _RULES_FORMS,
        )
    if params.rules is not None and pair != (None, None):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "pass rules or a rules file, not both",
            "Leave out rules_scope and rules_file to check inline rules, or leave out rules "
            "to read a file.",
        )
    if params.rules is not None:
        return core_rules.load_rules(params.rules)
    scope, path = pair
    if scope is None or path is None:
        missing = "rules_scope" if scope is None else "rules_file"
        given = "rules_file" if scope is None else "rules_scope"
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{given} needs {missing} too: a rules file is a path inside a scope",
            f"Add {missing}, as in: {_FILE_FORM}",
        )
    return list(ask("dataset.read_rules", scope=scope, path=path)["rules"])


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
    shown = [f"{v.rule} ({v.violations} violations)" for v in verdicts[:_SHOWN]]
    more = len(verdicts) - _SHOWN
    return "; ".join(shown) + (f"; and {more} more" if more > 0 else "")


HANDLERS = (Profile, Check)
