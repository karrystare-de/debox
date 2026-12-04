"""Load SQL*Plus-style fixture scripts through python-oracledb.

Fixture scripts end every statement with a line holding only ``/``, which
SQL*Plus and SQLcl accept for SQL and PL/SQL alike. SQL*Plus directives such
as ``WHENEVER`` and ``SET`` are dropped because the driver cannot run them.
"""

from __future__ import annotations

import re
from pathlib import Path

_DIRECTIVE = re.compile(r"^\s*(WHENEVER|SET|PROMPT|SPOOL|EXIT)\b", re.IGNORECASE)


def split_script(text: str) -> list[str]:
    statements: list[str] = []
    buffer: list[str] = []
    for line in text.splitlines():
        if line.strip() == "/":
            statement = _strip_comments("\n".join(buffer))
            if statement:
                statements.append(statement)
            buffer = []
        elif not _DIRECTIVE.match(line):
            buffer.append(line)
    if _strip_comments("\n".join(buffer)):
        raise ValueError("The script ends with a statement that has no terminating '/' line.")
    return statements


def _strip_comments(statement: str) -> str:
    lines = statement.strip().splitlines()
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith("--")):
        lines.pop(0)
    return "\n".join(lines).strip()


def apply_script(connection, path: str | Path) -> int:
    """Run every statement in the script and return how many ran."""
    statements = split_script(Path(path).read_text(encoding="utf-8"))
    with connection.cursor() as cur:
        for statement in statements:
            cur.execute(statement)
    connection.commit()
    return len(statements)
