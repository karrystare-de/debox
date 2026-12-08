"""The expression language: a few whitelisted calls over named columns.

An expression is parsed with ``ast`` (``mode="eval"``) and only these nodes are accepted:
a call to one of ``FUNCTIONS`` (positional arguments only), a name (a column), and a
literal (string, number, ``None``, or a negative number). Nothing is evaluated: there is no
``eval``, no attribute access, no subscripts and no operators. A valid expression compiles
to DuckDB SQL (``to_sql``). ``predicate_to_sql`` adds comparisons, ``and``, ``or`` and
``not`` on top, for rules that select rows. ``parse`` checks the syntax only; the column
names are checked when the expression compiles, against the columns the caller has.
"""

from __future__ import annotations

import ast
import difflib
import math
import re
from collections.abc import Collection

from debox.core.errors import DeboxError, ErrorCategory

# name -> (min args, max args); None means any number (at least min)
FUNCTIONS: dict[str, tuple[int, int | None]] = {
    "trim": (1, 1),
    "upper": (1, 1),
    "lower": (1, 1),
    "substr": (2, 3),
    "concat": (1, None),
    "coalesce": (1, None),
    "cast": (2, 2),
    "parse_date": (2, 2),
    "nullif": (2, 2),
    "round": (1, 2),
}
CAST_TYPE = re.compile(
    r"^(varchar|integer|bigint|double|boolean|date|timestamp|decimal\((\d{1,2}),\s*(\d{1,2})\))$"
)
EXPRESSION_INVALID = "EXPRESSION_INVALID"
_OPS = {
    ast.Eq: "=", ast.NotEq: "<>", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
}  # fmt: skip
_SHAPE_HINT = (
    "An expression is a column name, a literal, or a call such as trim(name); the calls "
    f"are {', '.join(FUNCTIONS)}."
)


class ExpressionError(DeboxError):
    """The expression is not in the language. The message is safe to show."""

    def __init__(self, message: str, hint: str) -> None:
        super().__init__(ErrorCategory.INVALID_INPUT, EXPRESSION_INVALID, message, hint)

    def __reduce__(self):
        return (type(self), (self.message, self.hint))


def parse(expr: str) -> ast.expr:
    """Check the syntax of `expr` against the language; return its tree. Column names are
    not checked here (`to_sql` does)."""
    return _check_tree(_tree(expr))


def to_sql(expr: str, columns: Collection[str]) -> str:
    """`expr` as DuckDB SQL over `columns`."""
    return _sql(parse(expr), frozenset(columns))


def parse_predicate(expr: str) -> ast.expr:
    """Check the syntax of a boolean `expr`: comparisons joined by `and`, `or` and `not`,
    over operands that `parse` accepts. Column names are not checked here."""
    return _check_predicate(_tree(expr))


def predicate_to_sql(expr: str, columns: Collection[str]) -> str:
    """A boolean `expr` as SQL: comparisons (`== != < <= > >=`) joined by `and`, `or` and
    `not` over `to_sql` operands. A bare operand is a boolean column or call."""
    names = tuple(columns)

    def operand(node: ast.AST) -> str:  # the one place a predicate calls to_sql
        return to_sql(ast.unparse(node), names)

    def walk(node: ast.AST) -> str:
        if isinstance(node, ast.BoolOp):
            glue = " AND " if isinstance(node.op, ast.And) else " OR "
            return "(" + glue.join(walk(v) for v in node.values) + ")"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return f"(NOT {walk(node.operand)})"
        if isinstance(node, ast.Compare):
            op, other = node.ops[0], node.comparators[0]
            if isinstance(op, ast.Eq | ast.NotEq) and (_is_none(node.left) or _is_none(other)):
                # `= NULL` is never true in SQL: `x != None` would flag every row
                value = node.left if _is_none(other) else other
                test = "IS NULL" if isinstance(op, ast.Eq) else "IS NOT NULL"
                return f"({operand(value)} {test})"
            left, right = operand(node.left), operand(other)
            return f"({left} {_OPS[type(op)]} {right})"
        return operand(node)

    return walk(parse_predicate(expr))


def _check_predicate(node: ast.expr) -> ast.expr:
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            _check_predicate(value)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        _check_predicate(node.operand)
    elif isinstance(node, ast.Compare):
        if len(node.ops) != 1 or type(node.ops[0]) not in _OPS:
            raise ExpressionError(
                "only one comparison at a time is allowed in the expression",
                "Compare with == != < <= > >=, and join comparisons with and, or, not.",
            )
        _check(node.left)
        _check(node.comparators[0])
    else:
        _check(node)
    return node


def _tree(expr: object) -> ast.expr:
    if not isinstance(expr, str) or not expr.strip():
        raise ExpressionError("the expression must be non-empty text", _SHAPE_HINT)
    try:
        return ast.parse(expr.strip(), mode="eval").body
    except SyntaxError as exc:
        raise ExpressionError(
            f"the expression is not valid: {exc.msg}", "Check brackets and quotes. " + _SHAPE_HINT
        ) from exc


def _check_tree(node: ast.expr) -> ast.expr:
    _check(node)
    return node


def _check(node: ast.AST) -> None:
    if isinstance(node, ast.Constant):
        if not isinstance(node.value, str | int | float | type(None)) or isinstance(
            node.value, bool
        ):
            raise ExpressionError(f"the literal {node.value!r} is not allowed", _SHAPE_HINT)
        _finite(node.value)
        return
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        if isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float):
            _finite(node.operand.value)
            return
        raise ExpressionError("'-' is only allowed before a number", _SHAPE_HINT)
    if isinstance(node, ast.Name):
        if node.id.startswith("__") and node.id.endswith("__"):
            raise ExpressionError(
                f"the name {node.id!r} is not allowed", "Use a column name: " + _SHAPE_HINT
            )
        return
    if isinstance(node, ast.Call):
        _check_call(node)
        return
    raise ExpressionError(f"{type(node).__name__} is not allowed in the expression", _SHAPE_HINT)


def _finite(value: object) -> None:
    # repr(inf) is `inf`, which SQL would read as a column name and skip the column check
    if isinstance(value, float) and not math.isfinite(value):
        raise ExpressionError(
            "a number in the expression is too large to use",
            "Use a number that fits a double, such as 1e300.",
        )


def _check_call(node: ast.Call) -> None:
    if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS:
        name = node.func.id if isinstance(node.func, ast.Name) else "this call"
        close = difflib.get_close_matches(name, FUNCTIONS, n=3)
        hint = f"Did you mean {', '.join(close)}? " if close else ""
        raise ExpressionError(
            f"{name!r} is not allowed in the expression",
            f"{hint}The functions are {', '.join(FUNCTIONS)}.",
        )
    name = node.func.id
    if node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
        raise ExpressionError(
            f"{name}: positional arguments only", f"Write {name}(a, b), not {name}(x=a)."
        )
    low, high = FUNCTIONS[name]
    if len(node.args) < low or (high is not None and len(node.args) > high):
        count = f"{low}" if low == high else f"{low} to {high}" if high else f"at least {low}"
        raise ExpressionError(f"{name}: wrong number of arguments", f"{name} takes {count}.")
    if name == "cast" and not (
        _is_str(node.args[1]) and CAST_TYPE.match(node.args[1].value.lower())
    ):
        raise ExpressionError(
            "cast: the type must be a literal such as 'decimal(12,2)'",
            "Types: varchar, integer, bigint, double, boolean, date, timestamp, decimal(p,s).",
        )
    if name == "parse_date" and not _is_str(node.args[1]):
        raise ExpressionError(
            "parse_date: the format must be a string literal", "Write parse_date(col, '%Y%m%d')."
        )
    for arg in node.args:
        _check(arg)


def _is_none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _is_str(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _sql(node: ast.AST, columns: frozenset[str]) -> str:
    if isinstance(node, ast.Constant):
        if node.value is None:
            return "NULL"
        if isinstance(node.value, str):
            return "'" + node.value.replace("'", "''") + "'"
        return repr(node.value)
    if isinstance(node, ast.UnaryOp):
        return "-" + repr(node.operand.value)
    if isinstance(node, ast.Name):
        if node.id not in columns:
            raise _unknown_column(node.id, columns)
        return '"' + node.id.replace('"', '""') + '"'
    name, args = node.func.id, node.args
    if name == "cast":
        return f"CAST({_sql(args[0], columns)} AS {args[1].value.upper()})"
    if name == "parse_date":
        return f"CAST(strptime({_sql(args[0], columns)}, {_sql(args[1], columns)}) AS DATE)"
    return f"{name}(" + ", ".join(_sql(a, columns) for a in args) + ")"


def _unknown_column(name: str, columns: Collection[str]) -> ExpressionError:
    close = difflib.get_close_matches(name, columns, n=3)
    if close:
        hint = f"Did you mean {', '.join(close)}?"
    elif columns:
        hint = f"The columns are {', '.join(sorted(columns))}."
    else:
        hint = "There are no columns to name here."
    return ExpressionError(f"{name!r} is not a column here", hint)
