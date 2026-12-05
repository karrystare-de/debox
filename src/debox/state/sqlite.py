"""SQLite state files with numbered migrations, shared by the vault and registries.

``PRAGMA user_version`` records how many migrations ran. Each migration runs in its
own ``BEGIN IMMEDIATE`` transaction, which takes the write lock *before* the version
is re-read, so two processes opening a fresh file never apply the same migration
twice. A file migrated by a newer debox is refused rather than misread.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from debox.contracts import ErrorCategory
from debox.runtime import HandlerError

BUSY_TIMEOUT_MS = 5000


def open_db(path: Path, migrations: Sequence[str]) -> sqlite3.Connection:
    """Open (creating with mode 0600) and migrate ``path``. Autocommit; use ``BEGIN``."""
    os.makedirs(path.parent, mode=0o700, exist_ok=True)  # state folders are private
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))  # private before any data
    con = sqlite3.connect(path, autocommit=True)  # explicit transactions only
    try:
        con.row_factory = sqlite3.Row
        con.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        con.execute("PRAGMA foreign_keys = ON")
        _enable_wal(con)
        while _migrate_one(con, path, migrations):
            pass
    except BaseException:
        con.close()
        raise
    return con


def _enable_wal(con: sqlite3.Connection) -> None:
    # Switching a fresh file to WAL fails at once with SQLITE_BUSY while another
    # connection holds it: the busy timeout does not cover it. The mode is persistent,
    # so retrying until the first opener has switched it is enough.
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            con.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() > deadline:
                raise
            time.sleep(0.01)


def _migrate_one(con: sqlite3.Connection, path: Path, migrations: Sequence[str]) -> bool:
    con.execute("BEGIN IMMEDIATE")
    try:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version > len(migrations):
            raise HandlerError(
                ErrorCategory.UNSUPPORTED,
                "STATE_TOO_NEW",
                f"{path.name} schema v{version} is newer than this debox "
                f"(v{len(migrations)}); upgrade debox.",
            )
        if version == len(migrations):
            con.execute("COMMIT")
            return False
        con.executescript(f"{migrations[version]};\nPRAGMA user_version = {version + 1};")
        con.execute("COMMIT")
        return True
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise


@contextmanager
def transaction(con: sqlite3.Connection) -> Iterator[None]:
    """A ``BEGIN IMMEDIATE`` write transaction; joins one that is already open."""
    if con.in_transaction:
        yield
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def fts_query(text: str) -> str:
    """User text as an FTS5 query: each whitespace-separated token is a quoted phrase.

    So ``ORA-01031``, ``a:b`` or ``NEAR`` are searched literally instead of being read
    as FTS5 syntax, and tokens are ANDed. Empty text gives ``""``, which callers skip.
    """
    return " ".join('"' + token.replace('"', '""') + '"' for token in text.split())
