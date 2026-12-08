"""The SQL check every DuckDB caller shares: one SELECT, errors safe to keep, and the sandbox.

Dataset's `fetch_*(sql=...)` uses it; the `sql` rule and the pipeline's `sql` step will too.
Core imports no driver: `single_select` takes the caller's connection through `Statements`,
`sql_error` judges an exception by its class name, and `sandbox_statements` is text.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from debox.core.errors import DeboxError, ErrorCategory

READ_ONLY_SQL = "READ_ONLY_SQL"
SQL_ERROR = "SQL_ERROR"
SQL_SANDBOX_REFUSED = "SQL_SANDBOX_REFUSED"
# errors about the SQL text and the schema, never about row values: their message is kept
SQL_TEXT_ERRORS = frozenset({"ParserException", "BinderException", "CatalogException"})
SANDBOX_ERROR = "PermissionException"  # DuckDB's, when the sandbox refuses an access
SPILL_FOLDER = "duckdb"  # under the caller's temp folder: DuckDB's spill files
# DuckDB's error kinds that hold no value themselves. A failure while a result streams
# reaches the caller as Arrow's plain OSError whose text starts "<kind> Error: ..."; only a
# kind on this list is kept, and nothing after it.
STREAM_ERROR_KINDS = ("Conversion", "Invalid Input", "Out of Range", "Out of Memory", "IO")
_STREAM_KIND = re.compile("(" + "|".join(map(re.escape, STREAM_ERROR_KINDS)) + ") Error:")

_ONE_SELECT = (
    "Pass exactly one SELECT statement (a WITH ... SELECT is one): no ;-joined statements, "
    "and nothing that changes, sets, loads or attaches anything."
)
# DuckDB parses a PIVOT whose values it must find first as several statements (MULTI)
_LIST_THE_VALUES = (
    "A PIVOT without IN (...) runs as more than one statement: list its values, as in "
    "PIVOT sales.orders ON status IN ('open', 'paid') USING count(*). "
)


class StatementType(Protocol):
    @property
    def name(self) -> str: ...


class Statement(Protocol):
    @property
    def type(self) -> StatementType: ...


class Statements(Protocol):
    """What `single_select` needs of a connection: a DuckDB connection has it."""

    def extract_statements(self, sql: str, /) -> Sequence[Statement]: ...


def single_select(con: Statements, sql: str, *, code: str = READ_ONLY_SQL) -> None:
    """Refuse anything but exactly one SELECT, with `code` (the caller's: READ_ONLY_SQL for
    a fetch, INVALID_RULES for a rule). Blank SQL is refused before it is parsed; a parse
    error comes back through `sql_error`, but an AttributeError or TypeError (a connection
    without extract_statements, or one called wrongly) is the caller's bug and propagates.
    Messages name statement types, never the SQL."""
    if not sql.strip():
        raise DeboxError(ErrorCategory.INVALID_INPUT, code, "the SQL is empty", _ONE_SELECT)
    try:
        statements = con.extract_statements(sql)
    except (AttributeError, TypeError):  # the caller's bug, not the SQL's: let it show
        raise
    except Exception as exc:  # the driver's boundary: core cannot name its classes
        raise sql_error(exc) from None
    types = [s.type.name for s in statements]
    if types == ["SELECT"]:
        return
    if not types:
        why = "the SQL holds no statement"
    elif len(types) == 1:
        article = "an" if types[0][:1] in "AEIOU" else "a"
        why = f"{article} {types[0]} statement cannot run here: only one SELECT may"
    else:
        why = f"the SQL holds {len(types)} statements ({', '.join(types)}): only one SELECT may run"
    hint = (_LIST_THE_VALUES if "MULTI" in types else "") + _ONE_SELECT
    raise DeboxError(ErrorCategory.INVALID_INPUT, code, why, hint)


def sql_error(exc: BaseException) -> DeboxError:
    """A DuckDB error as a DeboxError that is safe to keep in run history. Errors about the
    SQL text and the schema keep DuckDB's words (without the query excerpt); the sandbox's
    refusal is SQL_SANDBOX_REFUSED; any other error names its type only, because DuckDB puts
    row values in conversion, constraint and range errors. A failure while a result streams
    comes as Arrow's OSError: it names DuckDB's kind instead, when that is on the allowlist."""
    kind = type(exc).__name__
    if kind in SQL_TEXT_ERRORS:
        return DeboxError(
            ErrorCategory.INVALID_INPUT,
            SQL_ERROR,
            _words(str(exc)) or kind,
            "Fix the query and run it again: the message says what DuckDB could not read.",
        )
    if kind == SANDBOX_ERROR:
        return DeboxError(
            ErrorCategory.PERMISSION,
            SQL_SANDBOX_REFUSED,
            "the query reached outside what it may read, and the SQL sandbox refused it",
            "Query the lake tables only: they are the only thing a query can read. No files "
            "(read_csv, read_text, COPY), no extensions and no attached databases.",
        )
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        SQL_ERROR,
        f"the query failed ({_stream_kind(exc) or kind}); DuckDB's message is not kept, as it "
        "can hold row values",
        "Check the query's casts, conversions and functions against the columns' types, and "
        "narrow it to the rows that fail. If the runtime ran out of memory or disk, read fewer "
        "rows or columns, or free disk space for the runtime's temp folder.",
    )


def sandbox_statements(allowed: Sequence[Path], temp: Path) -> list[str]:
    """The SETs that lock a new DuckDB connection in: UTC timestamps, no extension installed
    or loaded on its own, spill files under `temp`, files only in `allowed`, and no other
    file, extension or database. Run them in order, before anything else. Turning external
    access off locks only the folders and itself; the last SET, `lock_configuration`, makes
    DuckDB refuse to change any setting after it, so a later statement cannot undo these."""
    folders = ", ".join(_quoted(p) for p in allowed)
    return [
        "SET TimeZone = 'UTC'",  # else timestamps come back in the machine's local time
        "SET autoinstall_known_extensions = false",
        "SET autoload_known_extensions = false",
        f"SET temp_directory = {_quoted(temp / SPILL_FOLDER)}",  # else <cwd>/.tmp, allowed too
        f"SET allowed_directories = [{folders}]",
        "SET enable_external_access = false",
        "SET lock_configuration = true",
    ]


def _stream_kind(exc: BaseException) -> str | None:
    """`<kind> Error` from the start of an OSError's text, for an allowlisted kind only."""
    if not isinstance(exc, OSError):
        return None
    found = _STREAM_KIND.match(str(exc))
    return f"{found.group(1)} Error" if found else None


def _quoted(path: Path) -> str:
    """A path as an SQL string literal: a `'` in it is doubled."""
    return "'" + str(path).replace("'", "''") + "'"


def _words(text: str) -> str:
    """DuckDB's message on one line, without the query excerpt (`LINE 1: ...`) it adds
    after a blank line."""
    lines = []
    for line in text.strip().splitlines():
        if not line.strip() or line.startswith("LINE "):
            break
        lines.append(line.strip())
    return " ".join(lines)
