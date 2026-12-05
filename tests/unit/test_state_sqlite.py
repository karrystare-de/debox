import os
import sqlite3
import stat
import threading

import pytest

from debox.runtime import HandlerError
from debox.state.sqlite import fts_query, open_db

MIGRATIONS = [
    "CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)",
    "ALTER TABLE t ADD COLUMN note TEXT; CREATE INDEX t_v ON t (v)",
]


def version(con):
    return con.execute("PRAGMA user_version").fetchone()[0]


def test_migrations_run_once_and_resume_where_they_stopped(tmp_path):
    path = tmp_path / "state" / "r.sqlite"
    con = open_db(path, MIGRATIONS[:1])
    assert version(con) == 1
    con.execute("INSERT INTO t (v) VALUES ('kept')")
    con.close()
    con = open_db(path, MIGRATIONS)
    assert version(con) == 2
    assert con.execute("SELECT v, note FROM t").fetchone()["v"] == "kept"
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    con.close()
    assert version(open_db(path, MIGRATIONS)) == 2  # idempotent


def test_a_failed_migration_rolls_back_entirely(tmp_path):
    path = tmp_path / "r.sqlite"
    open_db(path, MIGRATIONS[:1]).close()
    with pytest.raises(sqlite3.OperationalError):
        open_db(path, [MIGRATIONS[0], "CREATE TABLE u (x); CREATE TABLE t (dup)"])
    con = sqlite3.connect(path)
    assert version(con) == 1
    assert con.execute("SELECT count(*) FROM sqlite_master WHERE name = 'u'").fetchone()[0] == 0


def test_newer_files_are_refused(tmp_path):
    path = tmp_path / "r.sqlite"
    open_db(path, MIGRATIONS).close()
    with pytest.raises(HandlerError) as exc:
        open_db(path, MIGRATIONS[:1])
    assert exc.value.code == "STATE_TOO_NEW"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_new_files_are_private(tmp_path):
    path = tmp_path / "r.sqlite"
    open_db(path, MIGRATIONS).close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_concurrent_first_opens_and_writers_do_not_collide(tmp_path):
    path = tmp_path / "r.sqlite"
    errors = []

    def worker(n):
        try:
            con = open_db(path, MIGRATIONS)
            for i in range(20):
                con.execute("BEGIN IMMEDIATE")
                con.execute("INSERT INTO t (v) VALUES (?)", (f"{n}-{i}",))
                con.execute("COMMIT")
            con.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    con = open_db(path, MIGRATIONS)
    assert con.execute("SELECT count(*) FROM t").fetchone()[0] == 120


@pytest.mark.parametrize("text", ["ORA-01031", "a:b", "NEAR", 'unbalanced "quote', "OR AND NOT *"])
def test_fts_query_searches_user_text_literally(tmp_path, text):
    con = open_db(tmp_path / "f.sqlite", ["CREATE VIRTUAL TABLE f USING fts5(body)"])
    con.execute("INSERT INTO f VALUES (?)", (f"error {text} seen",))
    con.execute("INSERT INTO f VALUES ('something else')")
    rows = con.execute("SELECT body FROM f WHERE f MATCH ?", (fts_query(text),)).fetchall()
    assert [r[0] for r in rows] == [f"error {text} seen"]


def test_fts_query_of_blank_text_is_empty():
    assert fts_query("  ") == ""
