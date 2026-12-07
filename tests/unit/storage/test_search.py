"""storage.search: names and text, read-only everywhere, links not followed (Task 10)."""

from __future__ import annotations

import sys

import pytest
from tests.unit.storage.storage_helpers import (  # noqa: F401 (pytest fixtures)
    as_,
    d_fixture,
    err,
    fake_module,
    files,
    lake_table,
    make_d_fixture,
    ok,
)

from debox.storage import reading

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="symlinks")


@pytest.fixture
def tree(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.create", scope="notes"))
    ok(
        d.dispatch(
            "storage.write_file", b"id,name\n1,Orders\n", scope="work", path="raw/orders.csv"
        )
    )
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="raw/customers.csv"))
    ok(d.dispatch("storage.write_file", b"todo\nfix ORDERS job\n", scope="notes", path="n.md"))
    return d


def test_name_glob_and_substring(tree):
    hits = ok(tree.dispatch("storage.search", name="*.csv"))["matches"]
    assert sorted((h["scope"], h["path"]) for h in hits) == [
        ("work", "raw/customers.csv"),
        ("work", "raw/orders.csv"),
    ]
    hits = ok(tree.dispatch("storage.search", name="ORDER"))["matches"]
    assert [h["path"] for h in hits] == ["raw/orders.csv"]
    assert hits[0]["bytes"] == 17


def test_text_shows_lines_with_numbers(tree):
    hits = ok(tree.dispatch("storage.search", text="orders"))["matches"]
    got = sorted((h["scope"], h["path"], h["line"], h["text"]) for h in hits)
    assert got == [
        ("notes", "n.md", 2, "fix ORDERS job"),
        ("work", "raw/orders.csv", 2, "1,Orders"),
    ]


def test_scope_filter(tree):
    hits = ok(tree.dispatch("storage.search", scope="notes", text="orders"))["matches"]
    assert [h["scope"] for h in hits] == ["notes"]
    err(tree.dispatch("storage.search", scope="nope"), "SCOPE_NOT_FOUND")


def test_text_skips_binary_and_large_files(tree, monkeypatch):
    ok(tree.dispatch("storage.write_file", b"orders\x00\x01", scope="work", path="b.bin"))
    ok(tree.dispatch("storage.write_file", b"orders " * 20, scope="work", path="big.txt"))
    monkeypatch.setattr(reading, "TEXT_SEARCH_MAX_BYTES", 100)
    rep = ok(tree.dispatch("storage.search", scope="work", text="orders"))
    assert [h["path"] for h in rep["matches"]] == ["raw/orders.csv"]
    assert rep["skipped_large"] == 1


def test_lines_per_file_and_limit_capped(d):
    ok(d.dispatch("storage.create", scope="work"))
    body = "".join(f"hit {i}\n" for i in range(50)).encode()
    for i in range(3):
        ok(d.dispatch("storage.write_file", body, scope="work", path=f"f{i}.txt"))
    rep = ok(d.dispatch("storage.search", text="hit", limit=200))
    assert len(rep["matches"]) == 3 * reading.SEARCH_LINES_PER_FILE
    rep = ok(d.dispatch("storage.search", text="hit", limit=4))
    assert len(rep["matches"]) == 4 and rep["truncated"] is True


def test_reads_lakes_and_module_scopes(d):
    lake_table(d)
    hits = ok(d.dispatch("storage.search", name="part-*"))["matches"]
    assert [(h["scope"], h["path"]) for h in hits] == [("sales", "orders/part-0.parquet")]


@POSIX
def test_links_out_of_the_scope_not_followed(d, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("orders here\n", encoding="utf-8")
    ok(d.dispatch("storage.create", scope="work"))
    (files() / "work" / "dir").symlink_to(outside)
    (files() / "work" / "f.txt").symlink_to(outside / "secret.txt")
    assert ok(d.dispatch("storage.search", text="orders"))["matches"] == []
    assert ok(d.dispatch("storage.search", name="secret"))["matches"] == []


# -- review fixes ---------------------------------------------------------------------


@POSIX
def test_dangling_links_and_fifos_skipped(d):
    import os

    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"orders\n", scope="work", path="a.txt"))
    (files() / "work/dangling.txt").symlink_to(files() / "work/gone.txt")
    os.mkfifo(files() / "work/pipe.txt")  # reading it would block forever
    rep = ok(d.dispatch("storage.search", text="orders"))
    assert [h["path"] for h in rep["matches"]] == ["a.txt"]
    assert [h["path"] for h in ok(d.dispatch("storage.search", name=".txt"))["matches"]] == [
        "a.txt"
    ]


def test_size_and_age_filters_and_skip_counts(d):
    import os
    import time

    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x" * 10, scope="work", path="small.txt"))
    ok(d.dispatch("storage.write_file", b"x" * 1000, scope="work", path="big.txt"))
    ok(d.dispatch("storage.write_file", b"x\x00", scope="work", path="bin.dat"))
    old = time.time() - 10 * 86400
    os.utime(files() / "work/big.txt", (old, old))

    def names(**kw):
        return sorted(h["path"] for h in ok(d.dispatch("storage.search", **kw))["matches"])

    assert names(min_bytes=100) == ["big.txt"]
    assert names(max_bytes=10) == ["bin.dat", "small.txt"]
    assert names(older_than="7d") == ["big.txt"]
    assert names(newer_than="1d") == ["bin.dat", "small.txt"]
    err(d.dispatch("storage.search", newer_than="soon"), "INVALID_PARAMS")
    rep = ok(d.dispatch("storage.search", text="x"))
    assert rep["skipped_binary"] == 1 and rep["skipped_large"] == 0


def test_tenant_wide_search_skips_runtimes_and_the_store_but_a_scope_search_reads_them(tree):
    tree.register(fake_module("runtimes"))
    ok(as_(tree, "runtimes", "storage.ensure_module_scope", module="runtimes"))
    ok(as_(tree, "runtimes", "storage.create", scope="runtimes/dev", kind="runtime"))
    ok(as_(tree, "runtimes", "storage.create", scope="runtimes/store", kind="store"))
    (files() / "runtimes/dev/lib.py").write_text("orders helper\n", encoding="utf-8")
    (files() / "runtimes/store/pkg.txt").write_text("orders wheel\n", encoding="utf-8")
    everywhere = ok(tree.dispatch("storage.search", text="orders"))["matches"]
    assert {h["scope"] for h in everywhere} == {"notes", "work"}
    by_name = ok(tree.dispatch("storage.search", name="*.py"))["matches"]
    assert by_name == []
    inside = ok(tree.dispatch("storage.search", scope="runtimes/dev", text="orders"))["matches"]
    assert [(h["scope"], h["path"]) for h in inside] == [("runtimes/dev", "lib.py")]
