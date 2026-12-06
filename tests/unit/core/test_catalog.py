from __future__ import annotations

import multiprocessing
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

from debox.core.catalog import Catalog
from debox.core.errors import DeboxError

MIGRATIONS = ("CREATE TABLE a (id INTEGER PRIMARY KEY, v TEXT)", "CREATE TABLE b (id INTEGER)")


def _open(path: str) -> None:
    with Catalog(Path(path), MIGRATIONS) as cat:
        assert cat.one("PRAGMA user_version")["user_version"] == len(MIGRATIONS)


def test_migrations_apply_once_concurrently(tmp_path: Path) -> None:
    path = str(tmp_path / "x" / "c.sqlite")
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_open, args=(path,)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
        assert p.exitcode == 0
    with Catalog(Path(path), MIGRATIONS) as cat:
        assert cat.one("PRAGMA user_version")["user_version"] == len(MIGRATIONS)


def test_newer_file_refused(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version = 9")
    con.close()
    with pytest.raises(DeboxError) as ei:
        Catalog(path, MIGRATIONS).open()
    assert ei.value.code == "CATALOG_TOO_NEW"
    assert "upgrade debox" in (ei.value.hint or "")


@pytest.mark.skipif(sys.platform == "win32", reason="no POSIX modes")
def test_file_mode_0600(tmp_path: Path) -> None:
    path = tmp_path / "d" / "c.sqlite"
    with Catalog(path, MIGRATIONS):
        pass
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


def test_transaction_rolls_back(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite", MIGRATIONS) as cat:
        with pytest.raises(ValueError), cat.transaction():
            cat.execute("INSERT INTO a (v) VALUES ('x')")
            raise ValueError
        assert cat.rows("SELECT * FROM a") == []
        with cat.transaction():
            cat.execute("INSERT INTO a (v) VALUES ('y')")
        assert cat.one("SELECT v FROM a") == {"v": "y"}


def test_nested_transaction_refused(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite", MIGRATIONS) as cat, cat.transaction():
        with pytest.raises(DeboxError) as ei, cat.transaction():
            pass
        assert ei.value.code == "NESTED_TRANSACTION"


def test_busy_maps_to_catalog_busy(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    with Catalog(path, MIGRATIONS) as cat:
        cat.execute("PRAGMA busy_timeout = 50")
        other = sqlite3.connect(path, autocommit=True)
        other.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(DeboxError) as ei:
                cat.execute("INSERT INTO a (v) VALUES ('x')")
            assert ei.value.code == "CATALOG_BUSY"
            assert ei.value.hint == "another debox process is writing; retry"
        finally:
            other.close()


def test_lazy_open_idempotent_and_for_tenant(tmp_path: Path) -> None:
    class Sub(Catalog):
        NAME = "sub"
        MIGRATIONS = ("CREATE TABLE t (id INTEGER)",)

    class Ctx:
        def catalog_path(self, name: str) -> Path:
            return tmp_path / f"{name}.sqlite"

    cat = Sub.for_tenant(Ctx())
    assert cat.rows("SELECT * FROM t") == []  # lazy open
    cat.open()
    cat.open()
    assert (tmp_path / "sub.sqlite").exists()
    cat.close()
