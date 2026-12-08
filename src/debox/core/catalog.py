"""SQLite catalog files with numbered migrations (ported from the old state/sqlite).

``PRAGMA user_version`` counts applied migrations. Each runs in its own
``BEGIN IMMEDIATE`` so two processes opening a fresh file never apply one twice.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol, Self

from debox.core.errors import DeboxError, ErrorCategory

BUSY_TIMEOUT_MS = 5000
# How hard each commit is flushed to disk (PRAGMA synchronous). FULL survives a power cut. The
# root conftest.py sets OFF: tests never need that, and the flushes were most of their time.
SYNCHRONOUS = "FULL"


class _HasCatalogPath(Protocol):
    def catalog_path(self, name: str) -> Path: ...


def _busy(exc: sqlite3.OperationalError, path: Path) -> DeboxError | None:
    if "locked" in str(exc) or "busy" in str(exc):
        return DeboxError(
            ErrorCategory.RESOURCE,
            "CATALOG_BUSY",
            f"{path.name} is locked by another process",
            "another debox process is writing; retry",
        )
    return None


class Catalog:
    """One SQLite catalog file. A Catalog's connection is bound to the thread that opened it."""

    NAME: str = ""
    MIGRATIONS: tuple[str, ...] = ()

    def __init__(self, path: Path, migrations: Sequence[str]) -> None:
        self.path = path
        self.migrations = tuple(migrations)
        self._con: sqlite3.Connection | None = None
        self._in_tx = False

    @classmethod
    def for_tenant(cls, ctx: _HasCatalogPath) -> Self:
        return cls(ctx.catalog_path(cls.NAME), cls.MIGRATIONS)

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def open(self) -> sqlite3.Connection:
        if self._con is not None:
            return self._con
        os.makedirs(self.path.parent, mode=0o700, exist_ok=True)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        con = sqlite3.connect(self.path, autocommit=True)
        try:
            con.row_factory = sqlite3.Row
            con.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            con.execute("PRAGMA foreign_keys = ON")
            self._enable_wal(con)
            con.execute(f"PRAGMA synchronous = {SYNCHRONOUS}")
            while self._migrate_one(con):
                pass
        except sqlite3.DatabaseError as exc:
            con.close()
            raise self._open_error(exc) from exc
        except BaseException:
            con.close()
            raise
        self._con = con
        return con

    def _open_error(self, exc: sqlite3.DatabaseError) -> DeboxError:
        if isinstance(exc, sqlite3.OperationalError):
            return _busy(exc, self.path) or DeboxError(
                ErrorCategory.RESOURCE,
                "CATALOG_UNAVAILABLE",
                f"cannot open {self.path.name}: {exc}",
                f"check disk space and permissions for {self.path}",
            )
        return DeboxError(
            ErrorCategory.RESOURCE,
            "CATALOG_CORRUPT",
            f"{self.path.name} is not a readable catalog: {exc}",
            f"move {self.path} aside or restore a backup (debox backup restore)",
        )

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    @staticmethod
    def _enable_wal(con: sqlite3.Connection) -> None:
        # Switching a fresh file to WAL fails at once with SQLITE_BUSY under contention
        # (busy_timeout does not apply); the mode persists, so retry until it sticks.
        deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                con.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() > deadline:
                    raise
                time.sleep(0.01)

    def _migrate_one(self, con: sqlite3.Connection) -> bool:
        con.execute("BEGIN IMMEDIATE")
        try:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version > len(self.migrations):
                raise DeboxError(
                    ErrorCategory.UNSUPPORTED,
                    "CATALOG_TOO_NEW",
                    f"{self.path.name} schema v{version} is newer than this debox "
                    f"(v{len(self.migrations)})",
                    "upgrade debox; this catalog was written by a newer version",
                )
            if version == len(self.migrations):
                con.execute("COMMIT")
                return False
            try:
                con.executescript(
                    f"{self.migrations[version]};\nPRAGMA user_version = {version + 1};"
                )
            except sqlite3.Error as exc:
                # Disk full, read-only, busy: not the migration's fault; open() maps them.
                if (
                    isinstance(exc, sqlite3.OperationalError)
                    and (exc.sqlite_errorcode or 0) & 0xFF != sqlite3.SQLITE_ERROR
                ):
                    raise
                raise DeboxError(
                    ErrorCategory.INTERNAL,
                    "CATALOG_MIGRATION_FAILED",
                    f"{self.path.name} migration {version + 1} failed: {exc}",
                    "this is a debox bug; report it with this message",
                ) from exc
            con.execute("COMMIT")
            return True
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise

    @contextmanager
    def transaction(self) -> Iterator[None]:
        con = self.open()
        if self._in_tx:
            raise DeboxError(
                ErrorCategory.INTERNAL, "NESTED_TRANSACTION", "transactions cannot be nested"
            )
        try:
            con.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise _busy(exc, self.path) or exc from exc
        self._in_tx = True
        try:
            yield
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            self._in_tx = False

    def _run(self, sql: str, args: Sequence[Any]) -> sqlite3.Cursor:
        try:
            return self.open().execute(sql, tuple(args))
        except sqlite3.OperationalError as exc:
            raise _busy(exc, self.path) or exc from exc

    def execute(self, sql: str, args: Sequence[Any] = ()) -> None:
        self._run(sql, args).close()

    def rows(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self._run(sql, args).fetchall()]

    def one(self, sql: str, args: Sequence[Any] = ()) -> dict[str, Any] | None:
        row = self._run(sql, args).fetchone()
        return dict(row) if row else None
