"""Trash, restore, trash_list and gc (Task 10)."""

from __future__ import annotations

import os

import pytest
from storage_helpers import as_, d_fixture, err, files, lake_table, make_d_fixture, ok  # noqa: F401 (pytest fixtures)

from debox.core.tenant import debox_home, resolve_tenant
from debox.storage.catalog import StorageCatalog


def trash_dir():
    return debox_home() / "tenants/acme/temp/trash"


def test_file_round_trip_prints_restore_command(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"hello", scope="work", path="raw/a.csv"))
    rep = ok(d.dispatch("storage.trash", scope="work", path="raw/a.csv"))
    tid = rep["trash_id"]
    assert rep["restore"] == f"debox storage restore {tid}"
    assert rep["kind"] == "file" and rep["bytes"] == 5
    assert not (files() / "work/raw/a.csv").exists()
    assert (trash_dir() / tid).is_dir()
    items = ok(d.dispatch("storage.trash_list"))["trash"]
    assert [(i["trash_id"], i["scope"], i["path"]) for i in items] == [(tid, "work", "raw/a.csv")]
    back = ok(d.dispatch("storage.restore", trash_id=tid))
    assert back["scope"] == "work" and back["path"] == "raw/a.csv"
    assert (files() / "work/raw/a.csv").read_bytes() == b"hello"
    assert ok(d.dispatch("storage.trash_list"))["trash"] == []
    assert not (trash_dir() / tid).exists()


def test_whole_scope_round_trip_keeps_rows(d):
    ok(d.dispatch("storage.create", scope="work", classification="confidential"))
    ok(d.dispatch("storage.create", scope="work/q3", purpose="numbers"))
    ok(d.dispatch("storage.write_file", b"x", scope="work/q3", path="a.txt"))
    rep = ok(d.dispatch("storage.trash", scope="work"))
    assert rep["kind"] == "scope" and rep["scopes"] == ["work", "work/q3"]
    err(d.dispatch("storage.show", scope="work"), "SCOPE_NOT_FOUND")
    err(d.dispatch("storage.show", scope="work/q3"), "SCOPE_NOT_FOUND")
    assert not (files() / "work").exists()
    ok(d.dispatch("storage.restore", trash_id=rep["trash_id"]))
    assert ok(d.dispatch("storage.show", scope="work"))["classification"] == "confidential"
    assert ok(d.dispatch("storage.show", scope="work/q3"))["purpose"] == "numbers"
    assert (files() / "work/q3/a.txt").read_bytes() == b"x"


def test_project_state_comes_back_with_the_project(d):
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    cat = StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme"))
    with cat:
        cat.execute("INSERT INTO project_state (scope, scaffold_commit) VALUES ('proj', 'abc')")
    tid = ok(d.dispatch("storage.trash", scope="proj"))["trash_id"]
    ok(d.dispatch("storage.restore", trash_id=tid))
    with cat:
        row = cat.one("SELECT scaffold_commit FROM project_state WHERE scope = 'proj'")
    assert row == {"scaffold_commit": "abc"}


def test_dry_run_changes_nothing(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"abc", scope="work", path="a.txt"))
    rep = ok(d.dispatch("storage.trash", scope="work", dry_run=True))
    assert rep["dry_run"] is True and rep["bytes"] == 3 and rep["scopes"] == ["work"]
    assert (files() / "work/a.txt").exists()
    assert ok(d.dispatch("storage.trash_list"))["trash"] == []


def test_missing_path_suggests_close_name(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="orders.csv"))
    e = err(d.dispatch("storage.trash", scope="work", path="order.csv"), "FILE_NOT_FOUND")
    assert "orders.csv" in e.hint


def test_path_holding_a_child_scope_refused(d):
    ok(d.dispatch("storage.create", scope="work/q3"))
    e = err(d.dispatch("storage.trash", scope="work", path="q3"), "SCOPE_IN_PATH")
    assert "debox storage trash work/q3" in e.hint


def test_module_scopes_refused(d):
    ok(as_(d, "pipeline", "storage.ensure_module_scope", module="pipeline"))
    err(d.dispatch("storage.trash", scope="pipeline"), "SCOPE_OWNED")
    err(as_(d, "pipeline", "storage.trash", scope="pipeline"), "SCOPE_OWNED")
    p = ok(as_(d, "pipeline", "storage.path", scope="pipeline", relative="r.txt", write=True))
    with open(p["path"], "wb") as f:
        f.write(b"x")
    err(d.dispatch("storage.trash", scope="pipeline", path="r.txt"), "SCOPE_OWNED")
    ok(as_(d, "pipeline", "storage.trash", scope="pipeline", path="r.txt"))


def test_lake_tables_only_by_owner(d):
    lake_table(d)
    e = err(d.dispatch("storage.trash", scope="sales", path="orders"), "LAKE_READ_ONLY")
    assert "debox dataset drop" in e.hint
    # lake_table is internal: a user cannot even pass it
    err(
        d.dispatch("storage.trash", scope="sales", path="orders", lake_table=True), "INVALID_PARAMS"
    )
    err(
        as_(d, "pipeline", "storage.trash", scope="sales", path="orders", lake_table=True),
        "LAKE_READ_ONLY",
    )
    ok(d.dispatch("storage.create", scope="work"))
    err(as_(d, "dataset", "storage.trash", scope="work", path="x", lake_table=True), "NOT_A_LAKE")
    rep = ok(as_(d, "dataset", "storage.trash", scope="sales", path="orders", lake_table=True))
    assert rep["kind"] == "table" and not (files() / "sales/orders").exists()
    ok(d.dispatch("storage.restore", trash_id=rep["trash_id"]))
    assert (files() / "sales/orders/part-0.parquet").exists()


def test_user_trashes_a_whole_lake(d):
    lake_table(d)
    tid = ok(d.dispatch("storage.trash", scope="sales"))["trash_id"]
    err(d.dispatch("storage.show", scope="sales"), "SCOPE_NOT_FOUND")
    ok(d.dispatch("storage.restore", trash_id=tid))
    row = ok(d.dispatch("storage.show", scope="sales"))
    assert row["kind"] == "lake" and row["owner"] == "dataset" and row["alias"] == "sales"


def test_restore_table_into_missing_lake_refused(d):
    lake_table(d)
    tid = ok(as_(d, "dataset", "storage.trash", scope="sales", path="orders", lake_table=True))[
        "trash_id"
    ]
    ok(d.dispatch("storage.trash", scope="sales"))
    e = err(d.dispatch("storage.restore", trash_id=tid), "LAKE_NOT_FOUND")
    assert "restore" in e.hint.lower()


def test_restore_under_a_new_project_refused(d):
    ok(d.dispatch("storage.create", scope="a/b"))
    tid = ok(d.dispatch("storage.trash", scope="a/b"))["trash_id"]
    ok(d.dispatch("storage.trash", scope="a"))
    ok(d.dispatch("storage.create", scope="a", kind="project"))
    err(d.dispatch("storage.restore", trash_id=tid), "INSIDE_PROJECT")


def test_restore_conflict_offers_free_name_and_as(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"old", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="a.txt"))["trash_id"]
    ok(d.dispatch("storage.write_file", b"new", scope="work", path="a.txt"))
    e = err(d.dispatch("storage.restore", trash_id=tid), "RESTORE_CONFLICT")
    assert "--as a-2.txt" in e.hint
    rep = ok(d.dispatch("storage.restore", trash_id=tid, as_="a-2.txt"))
    assert rep["path"] == "a-2.txt"
    assert (files() / "work/a-2.txt").read_bytes() == b"old"
    assert (files() / "work/a.txt").read_bytes() == b"new"


def test_restore_scope_as_another_name(d):
    ok(d.dispatch("storage.create", scope="work/q3"))
    tid = ok(d.dispatch("storage.trash", scope="work"))["trash_id"]
    ok(d.dispatch("storage.create", scope="work"))
    e = err(d.dispatch("storage.restore", trash_id=tid), "RESTORE_CONFLICT")
    assert "--as work-2" in e.hint
    ok(d.dispatch("storage.restore", trash_id=tid, as_="work-2"))
    assert ok(d.dispatch("storage.show", scope="work-2"))["children"] == ["work-2/q3"]


def test_unknown_trash_id(d):
    e = err(d.dispatch("storage.restore", trash_id="nope"), "TRASH_NOT_FOUND")
    assert "trash_list" in e.hint


def _backdate(tid: str, when: str) -> None:
    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        cat.execute("UPDATE trash SET deleted_at = ? WHERE id = ?", (when, tid))


def test_gc_age_filter_and_dry_run(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"12345", scope="work", path="old.txt"))
    ok(d.dispatch("storage.write_file", b"1", scope="work", path="new.txt"))
    old = ok(d.dispatch("storage.trash", scope="work", path="old.txt"))["trash_id"]
    new = ok(d.dispatch("storage.trash", scope="work", path="new.txt"))["trash_id"]
    _backdate(old, "2026-01-01T00:00:00+00:00")
    rep = ok(d.dispatch("storage.gc", dry_run=True))
    assert [i["trash_id"] for i in rep["items"]] == [old]
    assert rep["items"][0]["bytes"] == 5 and rep["items"][0]["age"].endswith("d")
    assert rep["total_bytes"] == 5 and rep["dry_run"] is True
    assert (trash_dir() / old).exists()
    rep = ok(d.dispatch("storage.gc", older_than="7d"))
    assert [i["trash_id"] for i in rep["items"]] == [old]
    assert not (trash_dir() / old).exists() and (trash_dir() / new).exists()
    assert [i["trash_id"] for i in ok(d.dispatch("storage.trash_list"))["trash"]] == [new]
    assert ok(d.dispatch("storage.gc", older_than="0m"))["items"][0]["trash_id"] == new


@pytest.mark.parametrize("bad", ["7", "d7", "7w", "-1d", ""])
def test_gc_bad_duration(d, bad):
    e = err(d.dispatch("storage.gc", older_than=bad), "INVALID_PARAMS")
    assert "7d" in e.hint


def test_gc_default_comes_from_config(make_d):
    from debox.storage.configs import StorageConfig

    d = make_d(storage=StorageConfig(trash_days=0))
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"1", scope="work", path="a.txt"))
    ok(d.dispatch("storage.trash", scope="work", path="a.txt"))
    assert ok(d.dispatch("storage.gc", dry_run=True))["older_than"] == "0d"
    assert len(ok(d.dispatch("storage.gc", dry_run=True))["items"]) == 1


def _busy_rename(monkeypatch, tail: str):
    real = os.rename

    def rename(src, dst, *a, **k):
        if str(src).endswith(tail):
            exc = PermissionError(13, "in use")
            exc.winerror = 32
            raise exc
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", rename)


def test_busy_file_is_resource_busy(d, monkeypatch):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    _busy_rename(monkeypatch, "work")
    e = err(d.dispatch("storage.trash", scope="work"), "RESOURCE_BUSY")
    assert "close the program using it and retry" in e.hint.lower()
    ok(d.dispatch("storage.show", scope="work"))  # rows stay when the move fails
    assert (files() / "work/a.txt").exists()
    assert ok(d.dispatch("storage.trash_list"))["trash"] == []
    monkeypatch.undo()
    tid = ok(d.dispatch("storage.trash", scope="work"))["trash_id"]
    _busy_rename(monkeypatch, "data")
    err(d.dispatch("storage.restore", trash_id=tid), "RESOURCE_BUSY")
    err(d.dispatch("storage.show", scope="work"), "SCOPE_NOT_FOUND")  # rows roll back too
    assert len(ok(d.dispatch("storage.trash_list"))["trash"]) == 1


def test_operations_tiers_and_as_flag():
    from debox.cli.render import flag
    from debox.core.params import describe
    from debox.session import operations

    ops = {o.name: o for o in operations()}
    tiers = {n: ops[f"storage.{n}"].safety_tier for n in ("trash", "restore", "gc", "trash_list")}
    assert tiers == {"trash": "S1", "restore": "S1", "gc": "S1", "trash_list": "S0"}
    assert ops["storage.trash"].dry_run and ops["storage.gc"].dry_run
    fields = {f.name: f for f in describe(ops["storage.restore"].params_cls)}
    assert flag(fields["as_"]) == "--as"
    assert fields["trash_id"].complete == "trash"
