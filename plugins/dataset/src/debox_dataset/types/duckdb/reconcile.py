"""The comparison `dataset.reconcile` makes, in DuckDB SQL over two registered views.

Columns match by name case-insensitively (engines fold names differently). Each side is
reduced to canonical text per column before comparing:

* NULL stays NULL, distinct from `''`;
* integers and decimals become `DECIMAL(38, s)` at the wider scale of the two sides;
* timestamps with a time zone become UTC ISO; dates and naive timestamps become ISO;
* strings are NFC-normalized; binary becomes hex;
* floats are left out of the row hash and compared with `float_tolerance`.

Steps: row counts; duplicate keys per side (reported, then left out); key coverage (only
left, only right, both); row hashes; a mismatch row per differing column; and optional
groups (`group_by` + `measures`) summed exactly as `DECIMAL(38, s)` and compared at
tolerance 0. `exclude` skips columns that differ by design.

The report carries values, capped at `sample` rows per list; the counts are exact. The
temp tables have `__debox_` names, the views `__left` and `__right`, so no table or column
of the user's can clash with them.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.sql import sql_error
from debox_dataset.types.duckdb.sqltext import ident, lit

LEFT, RIGHT = "__left", "__right"
_NUMERIC = re.compile(r"^(TINYINT|SMALLINT|INTEGER|BIGINT|HUGEINT|U\w*INT|DECIMAL\((\d+),(\d+)\))$")
_FLOAT = ("FLOAT", "DOUBLE", "REAL")
_ROW = "<row>"  # the `column` of a key only one side has
_LISTED = 10  # the most columns a hint lists

_SIDES = (("l", "left"), ("r", "right"))
_CL, _CR, _CM, _CG = "__debox_cl", "__debox_cr", "__debox_cm", "__debox_cg"


@dataclass(frozen=True)
class Comparison:
    summary: dict[str, Any]
    duplicate_keys: dict[str, list[dict[str, Any]]]
    mismatches: list[dict[str, Any]]
    groups: list[dict[str, Any]]
    warnings: list[Issue]


@dataclass(frozen=True)
class Plan:
    """What to compare, by lower-case column name, once the sides' columns are known."""

    keys: list[str]
    group_by: list[str]
    measures: list[str]
    exact: list[str]  # compared as canonical text
    floats: list[str]  # compared with the tolerance
    scales: dict[str, int]  # numeric columns: the wider scale of the two sides
    skip: set[str]
    shared: list[str]  # the columns both tables have


def compare(
    con: Any,
    *,
    keys: Sequence[str],
    group_by: Sequence[str],
    measures: Sequence[str],
    exclude: Sequence[str],
    tolerance: float,
    sample: int,
) -> Comparison:
    """Compare views `__left` and `__right` on `con`. A DuckDB failure surfaces as its
    safe form (`sql_error`): its messages can hold values, such as a decimal that does
    not fit the wider scale."""
    import duckdb

    lt, rt = _types(con, LEFT), _types(con, RIGHT)
    plan = _plan(lt, rt, keys, group_by, measures, exclude)
    try:
        return _compare(con, lt, rt, plan, exclude, tolerance, sample)
    except duckdb.Error as exc:
        raise _failed(exc) from None


def _failed(exc: BaseException) -> DeboxError:
    """`sql_error` (its text is safe to keep), with a hint for a comparison."""
    error = sql_error(exc)
    if error.code != "SQL_ERROR":
        return error
    return DeboxError(
        error.category,
        error.code,
        error.message,
        "A column's values did not fit the comparison, for example a decimal too wide for "
        "DECIMAL(38, s) at the wider scale of the two tables, or an overflowing sum. Skip the "
        "column with exclude, or narrow it in the table; if it is a measure, leave it out.",
    )


def _plan(
    lt: Mapping[str, tuple[str, str]],
    rt: Mapping[str, tuple[str, str]],
    keys: Sequence[str],
    group_by: Sequence[str],
    measures: Sequence[str],
    exclude: Sequence[str],
) -> Plan:
    shared = [c for c in lt if c in rt]
    wanted = [c.lower() for c in (*keys, *group_by, *measures)]
    missing = [c for c in dict.fromkeys(wanted) if c not in shared]
    if missing:
        raise _unknown(missing, shared)
    skip = {c.lower() for c in exclude}
    scales = {}
    for c in shared:
        ls, rs = _scale(lt[c][1]), _scale(rt[c][1])
        if ls is not None and rs is not None:
            scales[c] = max(ls, rs)
    floats = [c for c in shared if c not in skip and _is_float(lt[c][1], rt[c][1])]
    exact = [c for c in shared if c not in skip and c not in floats]
    for measure in measures:
        if measure.lower() not in scales:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                f"measure {measure!r} must be an integer or decimal column in both tables",
                "Sums are compared exactly, so a measure is an integer or decimal column "
                "(not a float or text); cast it to a decimal in the table, or leave it out.",
            )
    return Plan(
        [c.lower() for c in keys],
        [c.lower() for c in group_by],
        [c.lower() for c in measures],
        exact,
        floats,
        scales,
        skip,
        shared,
    )


def _unknown(missing: Sequence[str], shared: Sequence[str]) -> DeboxError:
    near = [f"`{n[0]}` for `{c}`" for c in missing if (n := difflib.get_close_matches(c, shared))]
    did = f"Did you mean {', '.join(near)}? " if near else ""
    listed = ", ".join(shared[:_LISTED]) + (", ..." if len(shared) > _LISTED else "")
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "UNKNOWN_COLUMNS",
        f"not a column of both tables: {', '.join(missing)}",
        f"{did}The columns both tables have: {listed or '(none)'}. Names match without "
        "regard to case. See a table's columns with: debox dataset show alias.table",
    )


def _compare(
    con: Any,
    lt: Mapping[str, tuple[str, str]],
    rt: Mapping[str, tuple[str, str]],
    plan: Plan,
    exclude: Sequence[str],
    tolerance: float,
    sample: int,
) -> Comparison:
    for temp, view, types in ((_CL, LEFT, lt), (_CR, RIGHT, rt)):
        con.execute(f"CREATE TEMP TABLE {temp} AS {_side(view, types, plan)}")
    counts = {s: _one(con, f"SELECT count(*) FROM {t}") for s, t in (("l", _CL), ("r", _CR))}
    dupes = {s: _duplicates(con, t, sample) for s, t in (("l", _CL), ("r", _CR))}
    for temp in (_CL, _CR):  # duplicate keys are reported, then left out of the comparison
        con.execute(
            f"DELETE FROM {temp} WHERE k IN (SELECT k FROM {temp} GROUP BY k HAVING count(*) > 1)"
        )
    only_left = _one(con, f"SELECT count(*) FROM {_CL} ANTI JOIN {_CR} USING (k)")
    only_right = _one(con, f"SELECT count(*) FROM {_CR} ANTI JOIN {_CL} USING (k)")
    both = _one(con, f"SELECT count(*) FROM {_CL} JOIN {_CR} USING (k)")
    values = _mismatches(con, plan, tolerance, sample)
    groups = _groups(con, lt, rt, plan, sample) if plan.measures else ([], 0)
    summary = {
        "left_rows": counts["l"],
        "right_rows": counts["r"],
        "left_duplicate_keys": dupes["l"][0],
        "right_duplicate_keys": dupes["r"][0],
        "only_left": only_left,
        "only_right": only_right,
        "matched_keys": both,
        "mismatched_values": values[1],
        "group_differences": groups[1],
        "float_columns": ", ".join(plan.floats) or None,
        "excluded_columns": ", ".join(sorted(plan.skip & set(plan.shared))) or None,
    }
    named = {side: [_key_of(k, plan.keys) for k in dupes[s][1]] for s, side in _SIDES}
    return Comparison(summary, named, values[0], groups[0], _unknown_excludes(exclude, plan))


def _unknown_excludes(exclude: Sequence[str], plan: Plan) -> list[Issue]:
    """A warning for the `exclude` names that are not columns of both tables: they are
    ignored (the safe reading: nothing is skipped by mistake), but a typo should show."""
    shared = [*plan.shared]
    missing = [c for c in dict.fromkeys(exclude) if c.lower() not in shared]
    if not missing:
        return []
    near = [
        f"`{n[0]}` for `{c}`"
        for c in missing
        if (n := difflib.get_close_matches(c.lower(), shared))
    ]
    did = f"Did you mean {', '.join(near)}? " if near else ""
    return [
        Issue(
            "EXCLUDE_NOT_FOUND",
            f"exclude names columns that are not in both tables, so they are ignored: "
            f"{', '.join(missing)}",
            f"{did}The columns both tables have: {', '.join(shared[:_LISTED])}"
            f"{', ...' if len(shared) > _LISTED else ''}.",
        )
    ]


def _side(view: str, types: Mapping[str, tuple[str, str]], plan: Plan) -> str:
    canon = _canon(types, plan)
    fields = ", ".join(f"{canon[c]} AS {ident('c_' + c)}" for c in plan.exact)
    floats = "".join(
        f", CAST({ident(types[c][0])} AS DOUBLE) AS {ident('f_' + c)}" for c in plan.floats
    )
    key = "to_json([" + ", ".join(canon[k] for k in plan.keys) + "])"
    row = "md5(to_json([" + ", ".join(canon[c] for c in plan.exact) + "]))"
    return (
        f"SELECT {key} AS k, {row} AS h{', ' + fields if fields else ''}{floats} FROM {ident(view)}"
    )


def _canon(types: Mapping[str, tuple[str, str]], plan: Plan) -> dict[str, str]:
    """Each column's canonical text, for every column a key or the row hash may use."""
    used = dict.fromkeys([*plan.keys, *plan.exact])
    return {c: _canonical(types[c][0], types[c][1], plan.scales.get(c)) for c in used}


def _duplicates(con: Any, table: str, sample: int) -> tuple[int, list[str]]:
    having = f"FROM {table} GROUP BY k HAVING count(*) > 1"
    count = _one(con, f"SELECT count(*) FROM (SELECT k {having})")
    rows = con.execute(f"SELECT k {having} ORDER BY k LIMIT {sample}").fetchall()
    return count, [r[0] for r in rows]


def _mismatches(
    con: Any, plan: Plan, tolerance: float, sample: int
) -> tuple[list[dict[str, Any]], int]:
    """The value mismatches (ordered first) then the keys one side lacks: the first `sample`
    of them, and the number of value mismatches (every one, not only the first few)."""
    tests = [
        f"SELECT 0 AS o, k, {lit(c)} AS col, CAST(l.{ident('c_' + c)} AS VARCHAR) AS lv, "
        f"CAST(r.{ident('c_' + c)} AS VARCHAR) AS rv FROM {_CL} l JOIN {_CR} r USING (k) "
        f"WHERE l.h <> r.h AND l.{ident('c_' + c)} IS DISTINCT FROM r.{ident('c_' + c)}"
        for c in plan.exact
        if c not in plan.keys
    ]
    for c in plan.floats:
        lf, rf = f"l.{ident('f_' + c)}", f"r.{ident('f_' + c)}"
        tests.append(
            f"SELECT 0 AS o, k, {lit(c)} AS col, CAST({lf} AS VARCHAR) AS lv, "
            f"CAST({rf} AS VARCHAR) AS rv FROM {_CL} l JOIN {_CR} r USING (k) "
            f"WHERE ({lf} IS NULL) <> ({rf} IS NULL) "
            f"OR ({lf} IS DISTINCT FROM {rf} AND abs({lf} - {rf}) > {float(tolerance)!r})"
        )
    tests += [
        f"SELECT 1 AS o, k, '{_ROW}' AS col, 'present' AS lv, CAST(NULL AS VARCHAR) AS rv "
        f"FROM {_CL} ANTI JOIN {_CR} USING (k)",
        f"SELECT 2 AS o, k, '{_ROW}' AS col, CAST(NULL AS VARCHAR) AS lv, 'present' AS rv "
        f"FROM {_CR} ANTI JOIN {_CL} USING (k)",
    ]
    con.execute(f"CREATE TEMP TABLE {_CM} AS {' UNION ALL '.join(tests)}")
    count = _one(con, f"SELECT count(*) FROM {_CM} WHERE o = 0")
    rows = con.execute(
        f"SELECT k, col, lv, rv FROM {_CM} ORDER BY o, k, col LIMIT {sample}"
    ).fetchall()
    return [
        {"key": _key_of(k, plan.keys), "column": col, "left_value": lv, "right_value": rv}
        for k, col, lv, rv in rows
    ], count


def _groups(
    con: Any,
    lt: Mapping[str, tuple[str, str]],
    rt: Mapping[str, tuple[str, str]],
    plan: Plan,
    sample: int,
) -> tuple[list[dict[str, Any]], int]:
    """Each measure's exact sum per group on each side; the groups whose sums differ."""
    parts = []
    for measure in plan.measures:
        scale = plan.scales[measure]
        left, right = (_summed(v, t, plan, measure, scale) for v, t in ((LEFT, lt), (RIGHT, rt)))
        join = " AND ".join(
            f"l.{ident('g_' + g)} IS NOT DISTINCT FROM r.{ident('g_' + g)}" for g in plan.group_by
        )
        dims = ", ".join(
            f"coalesce(l.{ident('g_' + g)}, r.{ident('g_' + g)})" for g in plan.group_by
        )
        parts.append(
            f"SELECT {lit(measure)} AS measure, to_json([{dims}]) AS grp, "
            f"CAST(l.total AS VARCHAR) AS lv, CAST(r.total AS VARCHAR) AS rv, "
            f"CAST(coalesce(l.total, 0) - coalesce(r.total, 0) AS VARCHAR) AS diff "
            f"FROM ({left}) l FULL JOIN ({right}) r ON {join} "
            f"WHERE l.n IS NULL OR r.n IS NULL OR l.total IS DISTINCT FROM r.total"
        )
    con.execute(f"CREATE TEMP TABLE {_CG} AS {' UNION ALL '.join(parts)}")
    count = _one(con, f"SELECT count(*) FROM {_CG}")
    rows = con.execute(
        f"SELECT measure, grp, lv, rv, diff FROM {_CG} ORDER BY measure, grp LIMIT {sample}"
    ).fetchall()
    return [
        {
            "measure": measure,
            "group": dict(zip(plan.group_by, json.loads(grp), strict=True)),
            "left_value": lv,
            "right_value": rv,
            "difference": diff,
        }
        for measure, grp, lv, rv, diff in rows
    ], count


def _summed(
    view: str, types: Mapping[str, tuple[str, str]], plan: Plan, measure: str, scale: int
) -> str:
    dims = ", ".join(
        f"{_canonical(types[g][0], types[g][1], plan.scales.get(g))} AS {ident('g_' + g)}"
        for g in plan.group_by
    )
    total = f"sum(CAST({ident(types[measure][0])} AS DECIMAL(38,{scale})))"
    return f"SELECT {dims}, {total} AS total, count(*) AS n FROM {ident(view)} GROUP BY ALL"


def _key_of(text: str, names: Sequence[str]) -> dict[str, Any]:
    return dict(zip(names, json.loads(text), strict=True))


def _types(con: Any, view: str) -> dict[str, tuple[str, str]]:
    """lower name -> (native name, DuckDB type)."""
    rows = con.execute(f"DESCRIBE SELECT * FROM {ident(view)}").fetchall()
    return {r[0].lower(): (r[0], r[1]) for r in rows}


def _scale(duck_type: str) -> int | None:
    match = _NUMERIC.match(duck_type.upper().replace(" ", ""))
    if not match:
        return None
    return int(match[3]) if match[3] else 0


def _is_float(left: str, right: str) -> bool:
    return left.upper() in _FLOAT or right.upper() in _FLOAT


def _canonical(column: str, duck_type: str, scale: int | None) -> str:
    ref = ident(column)
    upper = duck_type.upper()
    if scale is not None:
        return f"CAST(CAST({ref} AS DECIMAL(38,{scale})) AS VARCHAR)"
    if upper.startswith("TIMESTAMP WITH TIME ZONE"):
        return f"strftime({ref} AT TIME ZONE 'UTC', '%Y-%m-%dT%H:%M:%S.%fZ')"
    if upper.startswith(("TIMESTAMP", "DATE")):
        return f"strftime(CAST({ref} AS TIMESTAMP), '%Y-%m-%dT%H:%M:%S.%f')"
    if upper.startswith("VARCHAR"):
        return f"nfc_normalize({ref})"
    if upper == "BLOB":
        return f"hex({ref})"
    return f"CAST({ref} AS VARCHAR)"


def _one(con: Any, sql: str) -> int:
    return int(con.execute(sql).fetchall()[0][0])
