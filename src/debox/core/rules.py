"""Quality rules over any DuckDB view: read, validate, compile and evaluate.

Rule types: not_null, unique, accepted_values, range, relationship, freshness, sql and
expect (each compiles to a query returning the violating rows), plus row_count (min/max,
a count) and columns (expected names, or name -> type family; no SQL). Every rule has an
optional ``level`` of ``error`` (default) or ``warn`` and an optional ``name``.

Core imports no driver. ``compile_rule`` turns a rule into a ``Query``; ``evaluate`` runs
the queries on a connection its caller opens (DuckDB's satisfies ``Connection``) and
returns one ``Verdict`` per rule. Dataset's ``check`` and the pipeline's check step both
call it, so a rule gives the same SQL and the same verdict in both.
"""

from __future__ import annotations

import difflib
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal, Protocol
from uuid import UUID

from debox.core import dsl
from debox.core.ages import parse_age
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.sql import (
    SANDBOX_ERROR,
    SQL_ERROR,
    SQL_TEXT_ERRORS,
    Statements,
    single_select,
    sql_error,
)

INVALID_RULES = "INVALID_RULES"
MESSAGE_CHARS = 300
RULES: dict[str, tuple[set[str], set[str]]] = {
    "not_null": ({"column"}, set()),
    "unique": ({"columns"}, set()),
    "accepted_values": ({"column", "values"}, set()),
    "range": ({"column"}, {"min", "max"}),
    "relationship": ({"column", "to", "to_column"}, set()),
    "freshness": ({"column", "max_age"}, set()),
    "sql": ({"sql"}, set()),
    "row_count": (set(), {"min", "max"}),
    "columns": ({"expect"}, set()),
    "expect": ({"expr"}, set()),
}
COMMON_FIELDS = {"name", "level"}
LEVELS = ("error", "warn")
FAMILIES = {"boolean", "integer", "decimal", "float", "string", "date", "timestamp", "binary"}
# source family -> target families it converts to without an explicit cast
WIDENS = {
    "integer": {"decimal", "float"},
    "decimal": {"float"},
    "date": {"timestamp"},
}
_FAMILY_PREFIXES = (
    ("bool", "boolean"),
    ("int", "integer"),
    ("uint", "integer"),
    ("bigint", "integer"),
    ("smallint", "integer"),
    ("tinyint", "integer"),
    ("decimal", "decimal"),
    ("numeric", "decimal"),
    ("number", "decimal"),
    ("float", "float"),
    ("double", "float"),
    ("real", "float"),
    ("halffloat", "float"),
    ("string", "string"),
    ("large_string", "string"),
    ("utf8", "string"),
    ("varchar", "string"),
    ("char", "string"),
    ("text", "string"),
    ("date", "date"),
    ("timestamp", "timestamp"),
    ("binary", "binary"),
    ("large_binary", "binary"),
    ("bytea", "binary"),
)
_RULE_HINTS = {
    "sql": "A sql rule reads the table as `data` and selects the rows that break the rule.",
    "expect": "An expect rule is a condition each row must meet, such as amount >= 0.",
}
_NOT_FOUND = re.compile(r'column "([^"]+)"', re.IGNORECASE)
_UNIT_HINT = "Ages look like 7d, 12h, 30m or 90s (at most 5 digits: write 604800s as 7d)."


def family(type_name: Any) -> str:
    t = str(type_name or "").lower()
    for prefix, fam in _FAMILY_PREFIXES:
        if t.startswith(prefix):
            return fam
    return "other"


def compatible(source: str, target: str) -> bool:
    if "other" in (source, target) or source == target:
        return True
    if target == "string":
        return source != "binary"
    return target in WIDENS.get(source, set())


# -- reading and validating ---------------------------------------------------------------


def parse_rules_toml(text: str, *, source: str) -> list[dict[str, Any]]:
    """The `[[rules]]` tables of a TOML text. `source` is a display name for messages (a
    file name the caller chose, never a host path). TOML dates and times become ISO text,
    so the result is JSON-safe and DuckDB casts the `?` text where it needs a date."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        where = re.search(r"\(at (line \d+(?:, column \d+)?)\)", str(exc))
        what = re.sub(r"\s*\(at line.*\)$", "", str(exc).splitlines()[0] if str(exc) else "")
        raise _invalid(
            f"{source}: not valid TOML" + (f" at {where.group(1)}" if where else "") + f": {what}",
            "Write each rule as a [[rules]] table with `key = value` lines, and quote text.",
        ) from None
    rules = data.get("rules", [])
    if not isinstance(rules, list):
        raise _invalid(
            f"{source}: `rules` must be a list of [[rules]] tables",
            "Start each rule with a [[rules]] line, not [rules].",
        )
    return json_safe(rules)


def load_rules(rules: object) -> list[dict[str, Any]]:
    """Check `rules` (a non-empty list of rule tables) and return plain dicts with `level`
    filled in. Validation only: no I/O. Every refusal is INVALID_RULES with a hint."""
    if not isinstance(rules, list) or not rules or not all(isinstance(r, Mapping) for r in rules):
        raise _invalid(
            "rules must be a non-empty list of rule tables",
            "Give a list such as [{'type': 'not_null', 'column': 'id'}], or [[rules]] "
            "tables in a TOML file.",
        )
    checked = []
    for n, rule in enumerate(rules, 1):
        _check_rule(n, rule)
        checked.append({**rule, "level": rule.get("level", "error")})
    return checked


def _check_rule(n: int, rule: Mapping[str, Any]) -> None:
    kind = rule.get("type")
    if not isinstance(kind, str) or kind not in RULES:
        raise _invalid(
            f"rule {n}: type {kind!r} is not a rule type",
            _did_you_mean(kind, RULES) or f"The types are {', '.join(RULES)}.",
        )
    who = _who(n, rule)
    required, optional = RULES[kind]
    allowed = required | optional | COMMON_FIELDS
    unknown = sorted(set(rule) - allowed - {"type"}, key=str)
    if unknown:
        tips = [_did_you_mean(f, allowed) for f in unknown]
        raise _invalid(
            f"{who} has no field {', '.join(repr(f) for f in unknown)}",
            " ".join(t for t in tips if t) or f"A {kind} rule takes {', '.join(sorted(allowed))}.",
        )
    missing = sorted(required - set(rule))
    if missing:
        raise _invalid(
            f"{who} needs {', '.join(missing)}",
            f"A {kind} rule takes {', '.join(sorted(required | optional))}.",
        )
    if kind in ("range", "row_count") and not ({"min", "max"} & set(rule)):
        raise _invalid(f"{who} needs min or max", "Give min, max, or both.")
    if "name" in rule and not (isinstance(rule["name"], str) and rule["name"]):
        raise _invalid(f"{who}: name must be text", "Give the rule a short name, or leave it out.")
    if rule.get("level", "error") not in LEVELS:
        raise _invalid(
            f"{who}: level must be error or warn",
            "Use level = 'warn' for a rule "
            "that reports without failing, or leave level out for error.",
        )
    _FIELD_CHECKS[kind](who, rule)


def _text(who: str, rule: Mapping[str, Any], *fields: str) -> None:
    for field in fields:
        if not (isinstance(rule[field], str) and rule[field]):
            raise _invalid(f"{who}: {field} must be text", f"Write {field} = 'name' in quotes.")


def _check_column(who: str, rule: Mapping[str, Any]) -> None:
    _text(who, rule, "column")


def _check_unique(who: str, rule: Mapping[str, Any]) -> None:
    cols = rule["columns"]
    if not (isinstance(cols, list) and cols and all(isinstance(c, str) and c for c in cols)):
        raise _invalid(
            f"{who}: columns must be a non-empty list of names", "Write columns = ['id', 'date']."
        )


def _check_accepted(who: str, rule: Mapping[str, Any]) -> None:
    _text(who, rule, "column")
    values = rule["values"]
    ok = isinstance(values, list) and values
    if not ok or not all(isinstance(v, str | int | float) for v in values):
        raise _invalid(
            f"{who}: values must be a non-empty list of text or numbers",
            "Write values = ['open', 'paid']; null is not an accepted value.",
        )


def _check_range(who: str, rule: Mapping[str, Any]) -> None:
    _text(who, rule, "column")
    for bound in ("min", "max"):
        if bound in rule and (
            isinstance(rule[bound], bool) or not isinstance(rule[bound], str | int | float)
        ):
            raise _invalid(
                f"{who}: {bound} must be a number or text",
                "Use a number, or an ISO date such as '2024-01-31'.",
            )


def _check_relationship(who: str, rule: Mapping[str, Any]) -> None:
    _text(who, rule, "column", "to", "to_column")
    if "@" in rule["to"]:
        raise _invalid(
            f"{who}: to {rule['to']!r} names a version",
            "A relationship checks the other table's current version: write alias.table "
            "without @N.",
        )


def _check_freshness(who: str, rule: Mapping[str, Any]) -> None:
    _text(who, rule, "column")
    if not isinstance(rule["max_age"], str):
        raise _invalid(f"{who}: max_age must be text", _UNIT_HINT)
    try:
        parse_age(rule["max_age"], "max_age")
    except DeboxError as exc:
        raise _invalid(f"{who}: max_age {rule['max_age']!r} is not an age", _UNIT_HINT) from exc


def _check_sql(who: str, rule: Mapping[str, Any]) -> None:
    _text(who, rule, "sql")


def _check_row_count(who: str, rule: Mapping[str, Any]) -> None:
    for bound in ("min", "max"):
        if bound in rule and (
            isinstance(rule[bound], bool) or not isinstance(rule[bound], int) or rule[bound] < 0
        ):
            raise _invalid(
                f"{who}: {bound} must be a whole number, 0 or more", f"Write {bound} = 1000."
            )


def _check_columns(who: str, rule: Mapping[str, Any]) -> None:
    expect = rule["expect"]
    if isinstance(expect, list):
        ok = bool(expect) and all(isinstance(x, str) for x in expect)
    elif isinstance(expect, Mapping):
        ok = bool(expect) and all(
            isinstance(k, str) and isinstance(v, str) and v in FAMILIES for k, v in expect.items()
        )
    else:
        ok = False
    if not ok:
        raise _invalid(
            f"{who}: expect must be a non-empty list of names or a mapping of name -> type family",
            f"The families are {', '.join(sorted(FAMILIES))}. Write expect = ['id', 'name'] "
            "or expect = { id = 'integer' }.",
        )


def _check_expect(who: str, rule: Mapping[str, Any]) -> None:
    try:  # syntax only: column names are checked when the rule compiles
        dsl.parse_predicate(rule["expr"])
    except dsl.ExpressionError as exc:
        raise _invalid(f"{who}: {exc.message}", exc.hint) from exc


_FIELD_CHECKS = {
    "not_null": _check_column,
    "unique": _check_unique,
    "accepted_values": _check_accepted,
    "range": _check_range,
    "relationship": _check_relationship,
    "freshness": _check_freshness,
    "sql": _check_sql,
    "row_count": _check_row_count,
    "columns": _check_columns,
    "expect": _check_expect,
}


# -- compiling ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Query:
    """What a rule needs run. `rows`: `sql` selects the violating rows. `count`: `sql`
    counts rows and `evaluate` compares the count. `schema`: no SQL, `evaluate` compares
    the view's columns with the rule's."""

    sql: str
    binds: tuple[Any, ...]
    kind: Literal["rows", "count", "schema"]


def compile_rule(
    rule: Mapping[str, Any],
    now: datetime,
    *,
    view: str,
    columns: Mapping[str, str],
    views: Mapping[str, str] = {},
) -> Query:
    """The query for one validated rule over `view` (a view name, quoted here). `columns`
    is the view's name -> type, which an `expect` rule is checked against; `views` maps a
    `relationship` rule's `to` to the name of the view that holds that table."""
    kind = rule["type"]
    src = _ident(view)
    if kind == "not_null":
        return _rows(f"SELECT * FROM {src} WHERE {_ident(rule['column'])} IS NULL")
    if kind == "unique":
        keys = [_ident(c) for c in rule["columns"]]
        present = " AND ".join(f"{k} IS NOT NULL" for k in keys)
        return _rows(
            f"SELECT {', '.join(keys)}, count(*) AS duplicates FROM {src} WHERE ({present}) "
            f"GROUP BY {', '.join(keys)} HAVING count(*) > 1"
        )
    if kind == "accepted_values":
        marks = ", ".join("?" for _ in rule["values"])
        sql = f"SELECT * FROM {src} WHERE {_ident(rule['column'])} NOT IN ({marks})"
        return _rows(sql, *rule["values"])
    if kind == "range":
        column, tests, binds = _ident(rule["column"]), [], []
        for bound, op in (("min", "<"), ("max", ">")):
            if bound in rule:
                tests.append(f"{column} {op} ?")
                binds.append(rule[bound])
        return _rows(f"SELECT * FROM {src} WHERE {' OR '.join(tests)}", *binds)
    if kind == "relationship":
        return _rows(_relationship_sql(rule, src, views))
    if kind == "freshness":
        cutoff = now - parse_age(rule["max_age"], "max_age")
        newest = f"max({_ident(rule['column'])})"
        return _rows(
            f"SELECT {newest} AS newest FROM {src} "
            f"HAVING {newest} IS NULL OR {newest}::TIMESTAMPTZ < ?::TIMESTAMPTZ",
            cutoff.isoformat(),
        )
    if kind == "sql":
        return _rows(re.sub(r"[;\s]+$", "", rule["sql"]))
    if kind == "expect":
        test = dsl.predicate_to_sql(rule["expr"], list(columns))
        return _rows(f"SELECT * FROM {src} WHERE NOT COALESCE({test}, false)")
    if kind == "row_count":
        return Query(f"SELECT count(*) FROM {src}", (), "count")
    return Query("", (), "schema")  # columns


def _rows(sql: str, *binds: Any) -> Query:
    return Query(sql, binds, "rows")


def _relationship_sql(rule: Mapping[str, Any], src: str, views: Mapping[str, str]) -> str:
    target = rule["to"]
    if target not in views:
        raise _invalid(
            f"relationship target {target!r} has no table to read",
            _did_you_mean(target, views) or "Name a table the check can read, as alias.table.",
        )
    column, other = _ident(rule["column"]), _ident(rule["to_column"])
    return (
        f"SELECT * FROM {src} WHERE {column} IS NOT NULL AND {column} NOT IN "
        f"(SELECT {other} FROM {_ident(views[target])} WHERE {other} IS NOT NULL)"
    )


# -- evaluating ---------------------------------------------------------------------------


class Cursor(Protocol):
    @property
    def description(self) -> Sequence[Sequence[Any]]: ...

    def fetchall(self) -> Sequence[Sequence[Any]]: ...


class Connection(Statements, Protocol):
    """What `evaluate` needs of a connection: a DuckDB connection has it."""

    def execute(self, sql: str, params: Sequence[Any] = ..., /) -> Cursor: ...


@dataclass(frozen=True)
class Verdict:
    rule: str
    type: str
    name: str | None
    level: str
    passed: bool
    violations: int
    sample: list[dict[str, Any]]
    detail: str | None = None  # numbers only, for a rule a violation count cannot describe

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if data["detail"] is None:  # the shape of every other verdict stays as it was
            del data["detail"]
        return data


def evaluate(
    con: Connection,
    view: str,
    rules: Sequence[Mapping[str, Any]],
    now: datetime,
    *,
    sample: int,
    views: Mapping[str, str] = {},
) -> list[Verdict]:
    """Run `rules` over `view` on `con`; one verdict per rule. Up to `sample` violating
    rows come back per rule (0: none, but the count is still made). A `sql` rule leaves a temp
    view `data` on `con` (when `view` is not `data`), so give each call its own connection."""
    columns = _describe(con, view)
    verdicts = []
    for n, rule in enumerate(rules, 1):
        label = rule.get("name") or f"{n}:{rule['type']}"
        try:
            failed, count, rows, detail = _run(con, view, rule, now, sample, columns, views)
        except DeboxError as exc:
            raise _labelled(exc, label) from None
        except (AttributeError, TypeError):  # the caller's bug, not the rule's: let it show
            raise
        except Exception as exc:  # the driver's boundary: core cannot name its classes
            raise _driver_error(exc, label, rule["type"], columns) from None
        verdicts.append(
            Verdict(
                rule=label,
                type=rule["type"],
                name=rule.get("name"),
                level=rule.get("level", "error"),
                passed=not failed,
                violations=count,
                sample=rows,
                detail=detail,
            )
        )
    return verdicts


def _describe(con: Connection, view: str) -> dict[str, str]:
    try:
        return {r[0]: r[1] for r in con.execute(f"DESCRIBE {_ident(view)}").fetchall()}
    except (AttributeError, TypeError):
        raise
    except Exception as exc:  # the driver's boundary
        raise DeboxError(
            ErrorCategory.INTERNAL,
            "VIEW_MISSING",
            f'the view "{view}" could not be read ({type(exc).__name__})',
            f'Register the view "{view}" on the connection before checking rules: '
            "the rules are not at fault.",
        ) from None


def _run(
    con: Connection,
    view: str,
    rule: Mapping[str, Any],
    now: datetime,
    sample: int,
    columns: Mapping[str, str],
    views: Mapping[str, str],
) -> tuple[bool, int, list[dict[str, Any]], str | None]:
    """(failed, violation count, sample rows, detail) for one rule."""
    if rule["type"] == "sql":
        try:
            single_select(con, rule["sql"], code=INVALID_RULES)
        except DeboxError as exc:
            if exc.code != SQL_ERROR:  # single_select maps a parse error to SQL_ERROR
                raise
            raise _invalid(exc.message, _RULE_HINTS["sql"]) from None
        if view != "data":  # the rule's SQL reads the view as `data`
            con.execute(f"CREATE OR REPLACE TEMP VIEW data AS SELECT * FROM {_ident(view)}")
    query = compile_rule(rule, now, view=view, columns=columns, views=views)
    if query.kind == "schema":
        problems = _column_problems(rule["expect"], columns)
        return bool(problems), len(problems), problems[:sample], None
    if query.kind == "count":
        total = con.execute(query.sql).fetchall()[0][0]
        if rule.get("min") is not None and total < rule["min"]:
            bound = f"min {rule['min']}"
        elif rule.get("max") is not None and total > rule["max"]:
            bound = f"max {rule['max']}"
        else:
            return False, 0, [], None
        # the table is one violation; the detail says how far off it is
        return True, 1, ([{"rows": total}] if sample > 0 else []), f"{total} rows, {bound}"
    # newlines around the SQL: a trailing `-- comment` must not swallow the closing bracket
    inner = f"(\n{query.sql}\n)"
    counted = con.execute(f"SELECT count(*) FROM {inner}", list(query.binds))
    count = counted.fetchall()[0][0]
    if sample <= 0 or not count:
        return bool(count), count, [], None
    cursor = con.execute(f"SELECT * FROM {inner} LIMIT {int(sample)}", list(query.binds))
    names = [d[0] for d in cursor.description]
    rows = [json_safe(dict(zip(names, r, strict=True))) for r in cursor.fetchall()]
    return True, count, rows, None


def _column_problems(expect: Any, columns: Mapping[str, str]) -> list[dict[str, Any]]:
    wanted = dict.fromkeys(expect) if isinstance(expect, list) else dict(expect)
    problems = []
    for name, fam in wanted.items():
        if name not in columns:
            problems.append({"column": name, "problem": "missing"})
        elif fam is not None and family(columns[name]) != fam:
            found = family(columns[name])
            problems.append({"column": name, "problem": f"expected {fam}, found {found}"})
    return problems


def json_safe(value: Any) -> Any:
    """`value` with what JSON cannot hold made text: Decimal, UUID and timedelta (an
    INTERVAL) as `str()` text, dates and times as ISO text, bytes as hex; lists and tuples
    become lists, and a mapping's keys become text, converted inside as well."""
    if isinstance(value, Decimal | UUID | timedelta):
        return str(value)
    if isinstance(value, date | time):  # datetime is a date
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value).hex()
    if isinstance(value, Mapping):
        return {_key(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    return value


def _key(key: Any) -> str:
    return key if isinstance(key, str) else str(json_safe(key))


# -- errors -------------------------------------------------------------------------------


def _labelled(exc: DeboxError, label: str) -> DeboxError:
    """`exc` with the rule's label in front of its message."""
    return DeboxError(exc.category, exc.code, f"{label}: {exc.message}", exc.hint)


def _driver_error(
    exc: BaseException, label: str, kind: str, columns: Mapping[str, str]
) -> DeboxError:
    """A driver error as a DeboxError safe to keep. Errors about the SQL text or the schema
    keep the driver's first line (INVALID_RULES); the sandbox's refusal and any other
    error go through `sql_error`, which keeps no row values."""
    name = type(exc).__name__
    if name in SQL_TEXT_ERRORS:
        line = (str(exc).strip().splitlines() or [name])[0][:MESSAGE_CHARS]
        return _invalid(f"{label}: {line}", _text_error_hint(line, kind, columns))
    safe = sql_error(exc)
    hint = safe.hint
    if name == SANDBOX_ERROR:
        hint = "A rule reads only the table it checks (as `data` in a sql rule): no files, "
        hint += "extensions or other databases."
    return DeboxError(safe.category, safe.code, f"{label}: {safe.message}", hint)


def _text_error_hint(line: str, kind: str, columns: Mapping[str, str]) -> str:
    found = _NOT_FOUND.search(line)
    if found and columns:
        close = difflib.get_close_matches(found.group(1), columns, n=3)
        if close:
            return f"Did you mean {', '.join(close)}?"
        return f"The table's columns are {', '.join(columns)}."
    base = _RULE_HINTS.get(kind, f"Check the {kind} rule's fields against the table's columns.")
    return f"{base} The message says what the database could not read."


def _who(n: int, rule: Mapping[str, Any]) -> str:
    name = rule.get("name")
    return f"rule {n} ({rule['type']}{f', {name}' if isinstance(name, str) and name else ''})"


def _did_you_mean(word: object, options: Any) -> str:
    close = difflib.get_close_matches(str(word), [str(o) for o in options], n=3)
    return f"Did you mean {', '.join(close)}?" if close else ""


def _invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, INVALID_RULES, message, hint)


def _ident(name: Any) -> str:
    if not isinstance(name, str) or not name:
        raise _invalid("a name in a rule must be text", "Write column names in quotes.")
    return '"' + name.replace('"', '""') + '"'
