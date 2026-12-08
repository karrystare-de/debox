"""The SQL check in core: one SELECT, errors safe to keep, and the DuckDB sandbox's settings.

Core imports no driver, so these tests drive it with a fake connection and with exceptions
named like DuckDB's: `sql_error` judges an exception by its class name.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.sql import sandbox_statements, single_select, sql_error

SENTINEL = "ROW-SENTINEL-5e1d"


@dataclass(frozen=True)
class _Type:
    name: str


@dataclass(frozen=True)
class _Statement:
    type: _Type


class FakeConnection:
    """What `single_select` needs of a DuckDB connection: `extract_statements`."""

    def __init__(self, *types: str, raises: BaseException | None = None) -> None:
        self.types = types
        self.raises = raises
        self.parsed: list[str] = []

    def extract_statements(self, sql: str) -> Sequence[_Statement]:
        self.parsed.append(sql)
        if self.raises is not None:
            raise self.raises
        return [_Statement(_Type(t)) for t in self.types]


# named like DuckDB's own exceptions, which core never imports
class ParserException(Exception):
    pass


class BinderException(Exception):
    pass


class CatalogException(Exception):
    pass


class PermissionException(Exception):
    pass


class ConversionException(Exception):
    pass


def refused(con: FakeConnection, sql: str, **kw: str) -> DeboxError:
    with pytest.raises(DeboxError) as e:
        single_select(con, sql, **kw)
    assert e.value.hint, e.value.code
    return e.value


def test_one_select_passes():
    con = FakeConnection("SELECT")
    assert single_select(con, "SELECT 1") is None
    assert con.parsed == ["SELECT 1"]


@pytest.mark.parametrize(
    "types",
    [
        ("INSERT",),
        ("CREATE",),
        ("COPY",),
        ("ATTACH",),
        ("LOAD",),
        ("SET",),
        ("PRAGMA",),
        ("CALL",),
        ("SELECT", "SELECT"),
        # the multi-statement exploit (#104): a SELECT, a view replaced, a SELECT
        ("SELECT", "CREATE", "SELECT"),
        (),  # a comment or a lone `;` parses to no statement
    ],
)
def test_single_select_refuses_other_statements(types):
    sql = f"SELECT '{SENTINEL}'"  # the fake parses it as `types`; the text is never quoted
    e = refused(FakeConnection(*types), sql)
    assert (e.code, e.category) == ("READ_ONLY_SQL", ErrorCategory.INVALID_INPUT)
    assert "one SELECT" in e.hint and ";" in e.hint
    for name in types:
        assert name in e.message
    assert SENTINEL not in e.message and SENTINEL not in e.hint


@pytest.mark.parametrize(
    ("kind", "says"),
    [
        ("EXPLAIN", "an EXPLAIN statement cannot run here"),
        ("INSERT", "an INSERT statement cannot run here"),
        ("CREATE", "a CREATE statement cannot run here"),
    ],
)
def test_one_other_statement_is_named_in_plain_english(kind, says):
    assert refused(FakeConnection(kind), "x").message == f"{says}: only one SELECT may"


def test_a_dynamic_pivot_is_told_to_list_its_values():
    """DuckDB runs a PIVOT whose values it must find first as several statements (MULTI);
    one that lists them is a SELECT."""
    e = refused(FakeConnection("MULTI"), "PIVOT t ON c USING sum(x)")
    assert "PIVOT" in e.hint and "IN (" in e.hint and "one SELECT" in e.hint


def test_the_caller_names_the_refusal_code():
    e = refused(FakeConnection("SELECT", "DROP"), "SELECT 1; DROP VIEW v", code="INVALID_RULES")
    assert e.code == "INVALID_RULES" and "2 statements" in e.message


@pytest.mark.parametrize("sql", ["", "   ", "\n\t "])
def test_blank_sql_is_refused_before_it_is_parsed(sql):
    con = FakeConnection("SELECT")
    e = refused(con, sql, code="INVALID_RULES")
    assert e.code == "INVALID_RULES" and "empty" in e.message
    assert con.parsed == []


def test_a_parse_error_is_mapped_and_keeps_duckdbs_words():
    text = 'Parser Error: syntax error at or near "SELEC"\n\nLINE 1: SELEC 1\n        ^^^^^'
    e = refused(FakeConnection(raises=ParserException(text)), "SELEC 1")
    assert (e.code, e.category) == ("SQL_ERROR", ErrorCategory.INVALID_INPUT)
    assert e.message == 'Parser Error: syntax error at or near "SELEC"'


def test_any_other_error_while_parsing_names_only_its_type():
    exc = ConversionException(f"Conversion Error: '{SENTINEL}'")
    e = refused(FakeConnection(raises=exc), "SELECT 1")
    assert e.code == "SQL_ERROR" and "ConversionException" in e.message
    assert SENTINEL not in e.message


@pytest.mark.parametrize("bug", [AttributeError("no extract_statements"), TypeError("1 arg")])
def test_a_callers_bug_is_not_an_sql_error(bug):
    """A connection without extract_statements, or one called wrongly, is the caller's bug:
    it propagates as it is, never dressed up as an error in the SQL."""
    with pytest.raises(type(bug)) as e:
        single_select(FakeConnection(raises=bug), "SELECT 1")
    assert e.value is bug


@pytest.mark.parametrize(
    ("exc", "kept"),
    [
        (
            ParserException('Parser Error: syntax error at or near "FORM"\n\nLINE 1: ...'),
            'Parser Error: syntax error at or near "FORM"',
        ),
        (
            BinderException(
                'Binder Error: Referenced column "nme" not found in FROM clause!\n'
                'Candidate bindings: "name"'
            ),
            'Binder Error: Referenced column "nme" not found in FROM clause! '
            'Candidate bindings: "name"',
        ),
        (
            CatalogException(
                'Catalog Error: Table with name orderz does not exist!\nDid you mean "orders"?'
            ),
            'Catalog Error: Table with name orderz does not exist! Did you mean "orders"?',
        ),
    ],
)
def test_errors_about_the_sql_text_keep_their_message(exc, kept):
    e = sql_error(exc)
    assert (e.code, e.category) == ("SQL_ERROR", ErrorCategory.INVALID_INPUT)
    assert e.message == kept and e.hint


def test_the_sandbox_refusal_is_hinted_and_quotes_nothing():
    exc = PermissionException(f'Permission Error: Cannot access file "C:/{SENTINEL}/x.csv"')
    e = sql_error(exc)
    assert (e.code, e.category) == ("SQL_SANDBOX_REFUSED", ErrorCategory.PERMISSION)
    assert SENTINEL not in e.message and SENTINEL not in e.hint
    assert "lake tables" in e.hint
    for word in ("files", "extensions", "attached databases"):
        assert word in e.hint


@pytest.mark.parametrize(
    "exc",
    [
        ConversionException(f"Conversion Error: Could not convert string '{SENTINEL}' to INT32"),
        OSError(f"Mystery Error: {SENTINEL}"),  # not a kind on the allowlist
        OSError(f"Detail: Conversion Error: {SENTINEL}"),  # a kind only at the start counts
        RuntimeError(""),
    ],
)
def test_any_other_error_names_only_its_type(exc):
    e = sql_error(exc)
    assert (e.code, e.category) == ("SQL_ERROR", ErrorCategory.INVALID_INPUT)
    assert type(exc).__name__ in e.message
    assert SENTINEL not in e.message and SENTINEL not in e.hint
    assert "row values" in e.message and e.hint


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        (f"Conversion Error: Could not convert string '{SENTINEL}' to INT32", "Conversion"),
        (f"Invalid Input Error: {SENTINEL}", "Invalid Input"),
        (f"Out of Range Error: {SENTINEL} is out of range", "Out of Range"),
        (f"Out of Memory Error: failed to allocate ({SENTINEL})", "Out of Memory"),
        (f"IO Error: could not write {SENTINEL}", "IO"),
    ],
)
def test_a_failure_while_rows_stream_names_duckdbs_kind_only(text, kind):
    """Arrow hands a failure while a result streams over as an OSError whose text starts
    with DuckDB's kind: the kind is kept when it is on the allowlist, nothing after it."""
    e = sql_error(OSError(f"{text}\n\nLINE 1: SELECT '{SENTINEL}'"))
    assert (e.code, e.category) == ("SQL_ERROR", ErrorCategory.INVALID_INPUT)
    assert f"({kind} Error)" in e.message and "OSError" not in e.message
    assert SENTINEL not in e.message and SENTINEL not in e.hint
    for cause in ("cast", "memory", "disk"):
        assert cause in e.hint


def test_sandbox_statements_lock_duckdb_into_its_folders(tmp_path):
    temp = tmp_path / "temp"
    got = sandbox_statements([temp, tmp_path / "other"], temp)
    assert got == [
        "SET TimeZone = 'UTC'",
        "SET autoinstall_known_extensions = false",
        "SET autoload_known_extensions = false",
        f"SET temp_directory = '{temp / 'duckdb'}'",
        f"SET allowed_directories = ['{temp}', '{tmp_path / 'other'}']",
        # off, it locks only temp_directory, allowed_directories and itself
        "SET enable_external_access = false",
        # last: DuckDB then refuses to change any setting, the ones above included
        "SET lock_configuration = true",
    ]


def test_sandbox_statements_quote_a_path_with_a_quote():
    temp = Path("/data/O'Brien's temp")
    got = sandbox_statements([temp], temp)
    assert "SET temp_directory = '/data/O''Brien''s temp/duckdb'" in [
        s.replace("\\", "/") for s in got
    ]
    assert "SET allowed_directories = ['/data/O''Brien''s temp']" in [
        s.replace("\\", "/") for s in got
    ]


def test_no_allowed_folder_is_an_empty_list(tmp_path):
    assert "SET allowed_directories = []" in sandbox_statements([], tmp_path)
