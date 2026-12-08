from __future__ import annotations

import multiprocessing
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from debox.core import catalog as catalog_module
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


def test_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    path.write_bytes(b"this is not a sqlite database at all" * 10)
    with pytest.raises(DeboxError) as ei:
        Catalog(path, MIGRATIONS).open()
    assert ei.value.code == "CATALOG_CORRUPT"
    assert ei.value.category.value == "RESOURCE"
    assert "c.sqlite" in ei.value.message
    assert ei.value.hint == f"move {path} aside or restore a backup (debox backup restore)"


def test_migration_failure_names_file_and_number(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    cat = Catalog(path, ("CREATE TABLE a (id INTEGER)", "CREATE TABLE b (id INTEGER); NOT SQL"))
    with pytest.raises(DeboxError) as ei:
        cat.open()
    assert ei.value.code == "CATALOG_MIGRATION_FAILED"
    assert "c.sqlite" in ei.value.message and "migration 2" in ei.value.message
    assert isinstance(ei.value.__cause__, sqlite3.Error)
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 1
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert tables == {"a"}


def test_migration_resource_error_is_unavailable(tmp_path: Path) -> None:
    cat = Catalog(tmp_path / "c.sqlite", ("PRAGMA query_only = 1; CREATE TABLE a (id INTEGER)",))
    with pytest.raises(DeboxError) as ei:
        cat.open()
    assert ei.value.code == "CATALOG_UNAVAILABLE"
    assert ei.value.category.value == "RESOURCE"


def test_busy_message_names_file(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    with Catalog(path, MIGRATIONS) as cat:
        cat.execute("PRAGMA busy_timeout = 50")
        other = sqlite3.connect(path, autocommit=True)
        other.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(DeboxError) as ei:
                cat.execute("INSERT INTO a (v) VALUES ('x')")
            assert ei.value.code == "CATALOG_BUSY"
            assert "c.sqlite" in ei.value.message
        finally:
            other.close()


def test_other_operational_error_unavailable(tmp_path: Path, monkeypatch) -> None:
    def boom(con: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(Catalog, "_enable_wal", staticmethod(boom))
    with pytest.raises(DeboxError) as ei:
        Catalog(tmp_path / "c.sqlite", MIGRATIONS).open()
    assert ei.value.code == "CATALOG_UNAVAILABLE"
    assert ei.value.category.value == "RESOURCE"
    assert "c.sqlite" in ei.value.message


def test_open_applies_the_synchronous_setting(tmp_path: Path, monkeypatch) -> None:
    for setting, pragma in (("FULL", 2), ("OFF", 0)):
        monkeypatch.setattr(catalog_module, "SYNCHRONOUS", setting)
        with Catalog(tmp_path / f"{setting}.sqlite", MIGRATIONS) as cat:
            assert cat.one("PRAGMA synchronous")["synchronous"] == pragma


def test_outside_the_tests_a_catalog_flushes_every_commit(tmp_path: Path) -> None:
    """The root conftest.py turns fsync off for the tests; debox itself keeps FULL."""
    script = (
        "import sys; from pathlib import Path; from debox.core.catalog import Catalog\n"
        "with Catalog(Path(sys.argv[1]), ()) as cat:\n"
        "    print(cat.one('PRAGMA synchronous')['synchronous'])\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "c.sqlite")],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "2"  # FULL
