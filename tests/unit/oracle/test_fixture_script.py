from pathlib import Path

import pytest

from debox.modules.database.types.oracle.fixture import split_script

FIXTURE = Path(__file__).parents[3] / "connections" / "oracle" / "fixture" / "setup.sql"


def test_split_handles_sql_plsql_comments_and_directives():
    script = """-- header
WHENEVER SQLERROR EXIT FAILURE

BEGIN
  NULL;
END;
/
-- a comment
CREATE TABLE t (x NUMBER)
/
"""
    assert split_script(script) == ["BEGIN\n  NULL;\nEND;", "CREATE TABLE t (x NUMBER)"]


def test_unterminated_statement_is_rejected():
    with pytest.raises(ValueError, match="terminating"):
        split_script("SELECT 1 FROM dual\n")


def test_repository_fixture_parses():
    statements = split_script(FIXTURE.read_text(encoding="utf-8"))
    assert any(s.startswith("CREATE USER debox_reader") for s in statements)
    assert not any(s.upper().startswith("WHENEVER") for s in statements)
