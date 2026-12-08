"""The expression language in core: rejections, SQL text and predicates. No driver."""

from __future__ import annotations

import pickle

import pytest

from debox.core.dsl import ExpressionError, parse, parse_predicate, predicate_to_sql, to_sql
from debox.core.errors import DeboxError, ErrorCategory

COLUMNS = ("CLIENT_NM", "DOB", "AMT", "CODE")


@pytest.mark.parametrize(
    "expr",
    [
        "__import__('os')",
        "__class__",
        "CLIENT_NM.__class__",
        "CLIENT_NM[0]",
        "eval('1')",
        "trim(CLIENT_NM, chars=' ')",
        "trim(*CLIENT_NM)",
        "CLIENT_NM + 'x'",
        "(lambda: 1)()",
        "[c for c in CLIENT_NM]",
        "cast(AMT, 'text; DROP TABLE t')",
        "cast(AMT, CODE)",
        "parse_date(DOB, CODE)",
        "substr(CLIENT_NM)",
        "True",
        "-CLIENT_NM",
        "[CLIENT_NM]",
        "",
        "   ",
        "trim(",
    ],
)
def test_rejected_with_hint(expr):
    with pytest.raises(ExpressionError) as exc:
        parse(expr)
    assert exc.value.code == "EXPRESSION_INVALID"
    assert exc.value.category is ErrorCategory.INVALID_INPUT
    assert exc.value.hint


def test_unknown_column_is_refused_when_it_compiles():
    parse("OTHER")  # syntax only
    with pytest.raises(ExpressionError) as exc:
        to_sql("OTHER", COLUMNS)
    assert exc.value.code == "EXPRESSION_INVALID"


def test_expression_error_has_hint_with_close_names():
    with pytest.raises(ExpressionError) as exc:
        to_sql("trim(CLIENT_NN)", COLUMNS)
    assert "CLIENT_NM" in exc.value.hint
    with pytest.raises(ExpressionError) as exc:
        to_sql("trimm(CODE)", COLUMNS)
    assert "trim" in exc.value.hint
    with pytest.raises(ExpressionError) as exc:
        to_sql("zzz", COLUMNS)
    assert "AMT" in exc.value.hint  # nothing is close: the available columns
    with pytest.raises(ExpressionError) as exc:
        to_sql("eval('1')", COLUMNS)
    assert "coalesce" in exc.value.hint  # the allowed functions


def test_messages_do_not_speak_of_mapping():
    with pytest.raises(ExpressionError) as exc:
        to_sql("OTHER", COLUMNS)
    assert "mapping" not in exc.value.message + exc.value.hint
    assert "source" not in exc.value.message + exc.value.hint


def test_expression_error_is_a_deboxerror_and_pickles():
    err = pickle.loads(pickle.dumps(ExpressionError("m", "h")))
    assert isinstance(err, DeboxError) and (err.message, err.hint) == ("m", "h")


@pytest.mark.parametrize(
    ("expr", "sql"),
    [
        ("trim(CLIENT_NM)", 'trim("CLIENT_NM")'),
        ("upper(trim(CLIENT_NM))", 'upper(trim("CLIENT_NM"))'),
        ("lower(CODE)", 'lower("CODE")'),
        ("substr(trim(CLIENT_NM), 1, 3)", 'substr(trim("CLIENT_NM"), 1, 3)'),
        ("substr(DOB, 5)", 'substr("DOB", 5)'),
        ("concat(CODE, '-', trim(CLIENT_NM))", 'concat("CODE", \'-\', trim("CLIENT_NM"))'),
        ("coalesce(CODE, CLIENT_NM, 'none')", 'coalesce("CODE", "CLIENT_NM", \'none\')'),
        ("cast(AMT, 'decimal(12,2)')", 'CAST("AMT" AS DECIMAL(12,2))'),
        ("cast(AMT, 'varchar')", 'CAST("AMT" AS VARCHAR)'),
        ("cast(substr(DOB, 1, 4), 'integer')", 'CAST(substr("DOB", 1, 4) AS INTEGER)'),
        ("parse_date(DOB, '%Y%m%d')", "CAST(strptime(\"DOB\", '%Y%m%d') AS DATE)"),
        ("nullif(CODE, 'X')", "nullif(\"CODE\", 'X')"),
        ("round(AMT, 1)", 'round("AMT", 1)'),
        ("round(-2.5)", "round(-2.5)"),
        ("coalesce(CODE, None)", 'coalesce("CODE", NULL)'),
        ('upper("it\'s")', "upper('it''s')"),
    ],
)
def test_to_sql(expr, sql):
    assert to_sql(expr, COLUMNS) == sql


@pytest.mark.parametrize(
    ("op", "sql"),
    [("==", "="), ("!=", "<>"), ("<", "<"), ("<=", "<="), (">", ">"), (">=", ">=")],
)
def test_predicate_operators(op, sql):
    assert predicate_to_sql(f"AMT {op} 0", COLUMNS) == f'("AMT" {sql} 0)'


@pytest.mark.parametrize(
    ("expr", "sql"),
    [
        ("CODE == None", '("CODE" IS NULL)'),
        ("CODE != None", '("CODE" IS NOT NULL)'),
        ("None == CODE", '("CODE" IS NULL)'),
        ("upper(CODE) != None", '(upper("CODE") IS NOT NULL)'),
        ("not CODE == None", '(NOT ("CODE" IS NULL))'),
    ],
)
def test_predicate_compares_with_none_as_is_null(expr, sql):
    # `= NULL` is never true, so `!= None` would otherwise flag every row
    assert predicate_to_sql(expr, COLUMNS) == sql


def test_predicate_nesting():
    got = predicate_to_sql("AMT > 0 and (CODE == 'X' or not CODE == 'Y')", COLUMNS)
    assert got == '(("AMT" > 0) AND (("CODE" = \'X\') OR (NOT ("CODE" = \'Y\'))))'


def test_predicate_operands_are_dsl_calls():
    assert predicate_to_sql("upper(CODE) == 'X'", COLUMNS) == "(upper(\"CODE\") = 'X')"
    assert predicate_to_sql("CODE", COLUMNS) == '"CODE"'


@pytest.mark.parametrize(
    "expr", ["AMT < 1 < 2", "AMT in (1, 2)", "AMT is None", "AMT +", "NOPE > 1"]
)
def test_predicate_refusals_have_hints(expr):
    with pytest.raises(ExpressionError) as exc:
        predicate_to_sql(expr, COLUMNS)
    assert exc.value.hint


def test_parse_predicate_checks_syntax_only():
    parse_predicate("NOPE > 1 and not upper(CODE) == 'X'")  # names are checked when compiled
    for bad in ("AMT < 1 < 2", "evil(AMT) > 1", "AMT >"):
        with pytest.raises(ExpressionError):
            parse_predicate(bad)


@pytest.mark.parametrize("expr", ["round(1e999)", "round(-1e999)", "coalesce(CODE, 1e999)"])
def test_non_finite_literals_are_refused(expr):
    with pytest.raises(ExpressionError) as exc:
        parse(expr)
    assert exc.value.code == "EXPRESSION_INVALID" and exc.value.hint
