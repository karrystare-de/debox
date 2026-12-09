"""Trash, restore, trash_list and gc (Task 10)."""

from __future__ import annotations

import errno
import os
import sys

import pytest
from tests.unit.storage.storage_helpers import (  # noqa: F401 (pytest fixtures)
    as_,
    d_fixture,
    err,
    files,
    lake_table,
    make_d_fixture,
    ok,
)

from debox.core.tenant import debox_home, resolve_tenant
from debox.storage import trash as trash_mod
from debox.storage.catalog import StorageCatalog

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="symlinks")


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
    assert rep["kind"] == "scope"
    assert rep["scopes"] == [
        {"name": "work", "kind": "folder"},
        {"name": "work/q3", "kind": "folder"},
    ]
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
        cat.execute('UPDATE project_state SET approved_secrets = \'{"A": "p"}\'')
        made = cat.one("SELECT scaffold_commit, approved_secrets FROM project_state")
    tid = ok(d.dispatch("storage.trash", scope="proj"))["trash_id"]
    ok(d.dispatch("storage.restore", trash_id=tid))
    with cat:
        row = cat.one("SELECT scaffold_commit, approved_secrets FROM project_state")
    assert row == made and made["approved_secrets"] == '{"A": "p"}'
    assert ok(d.dispatch("storage.trash", scope="proj"))  # the guard still knows the scaffold


def test_dry_run_changes_nothing(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"abc", scope="work", path="a.txt"))
    rep = ok(d.dispatch("storage.trash", scope="work", dry_run=True))
    assert rep["dry_run"] is True and rep["bytes"] == 3
    assert rep["scopes"] == [{"name": "work", "kind": "folder"}]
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
    e = err(d.dispatch("storage.restore", trash_id=rep["trash_id"]), "LAKE_READ_ONLY")
    assert "debox dataset restore" in e.hint
    ok(as_(d, "dataset", "storage.restore", trash_id=rep["trash_id"]))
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
    e = err(as_(d, "dataset", "storage.restore", trash_id=tid), "LAKE_NOT_FOUND")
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


def test_restore_keeps_a_scope_s_own_name_made_before_the_dot_rule(d):
    """A scope named before scope names refused a trailing dot (`x.`) is still restored
    under its own name; only a new name (--as, --to) must follow today's rule."""
    ok(d.dispatch("storage.create", scope="old"))
    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        cat.execute("UPDATE scopes SET name = 'old.' WHERE name = 'old'")
    if sys.platform != "win32":  # Windows drops the dot: `old.` is the folder `old` there
        (files() / "old").rename(files() / "old.")
    tid = ok(d.dispatch("storage.trash", scope="old."))["trash_id"]
    rep = ok(d.dispatch("storage.restore", trash_id=tid))
    assert rep["scope"] == "old."
    assert ok(d.dispatch("storage.show", scope="old."))["children"] == []
    tid = ok(d.dispatch("storage.trash", scope="old."))["trash_id"]
    e = err(d.dispatch("storage.restore", trash_id=tid, as_="new."), "INVALID_NAME")
    assert "ends in a dot" in e.message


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
    assert [i["trash_id"] for i in rep["emptied"]] == [old] and rep["skipped"] == []
    assert not (trash_dir() / old).exists() and (trash_dir() / new).exists()
    assert [i["trash_id"] for i in ok(d.dispatch("storage.trash_list"))["trash"]] == [new]
    assert ok(d.dispatch("storage.gc", older_than="0m"))["emptied"][0]["trash_id"] == new


@pytest.mark.parametrize("bad", ["7", "d7", "7w", "-1d", "", "99999999999d", "999999999999999m"])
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


# -- review fixes ---------------------------------------------------------------------


@POSIX
@pytest.mark.parametrize("where", ["sibling", "lake", "outside"])
def test_trashing_a_link_moves_the_link_only(d, tmp_path, where):
    lake_table(d)
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"s", scope="work", path="sib.txt"))
    (tmp_path / "out.txt").write_bytes(b"o")
    target = {
        "sibling": files() / "work/sib.txt",
        "lake": files() / "sales/orders/part-0.parquet",
        "outside": tmp_path / "out.txt",
    }[where]
    (files() / "work/ln").symlink_to(target)
    rep = ok(d.dispatch("storage.trash", scope="work", path="ln"))
    assert rep["kind"] == "link" and rep["path"] == "ln"
    assert target.exists() and not (files() / "work/ln").is_symlink()
    ok(d.dispatch("storage.restore", trash_id=rep["trash_id"]))
    assert (files() / "work/ln").is_symlink() and target.exists()


def test_empty_path_is_not_the_whole_scope(d):
    ok(d.dispatch("storage.create", scope="work"))
    e = err(d.dispatch("storage.trash", scope="work", path=""), "INVALID_PARAMS")
    assert "Leave out" in e.hint
    ok(d.dispatch("storage.show", scope="work"))


def test_whole_scope_lists_kinds(d):
    ok(d.dispatch("storage.create", scope="data"))
    ok(d.dispatch("storage.create", scope="data/sales", kind="lake"))
    ok(d.dispatch("storage.create", scope="data/p", kind="project"))
    rep = ok(d.dispatch("storage.trash", scope="data", dry_run=True))
    assert rep["scopes"] == [
        {"name": "data", "kind": "folder"},
        {"name": "data/p", "kind": "project"},
        {"name": "data/sales", "kind": "lake"},
    ]
    assert "lake data/sales" in rep["note"] and "project data/p" in rep["note"]


def test_restore_whole_scope_with_missing_data_refused(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work"))["trash_id"]
    import shutil

    shutil.rmtree(trash_dir() / tid / "data")
    err(d.dispatch("storage.restore", trash_id=tid), "TRASH_NOT_FOUND")
    err(d.dispatch("storage.show", scope="work"), "SCOPE_NOT_FOUND")


def test_scope_without_folder_restores_empty(d):
    ok(d.dispatch("storage.create", scope="work"))
    (files() / "work").rmdir()
    tid = ok(d.dispatch("storage.trash", scope="work"))["trash_id"]
    ok(d.dispatch("storage.restore", trash_id=tid))
    assert (files() / "work").is_dir()


def test_restore_refuses_a_slot_being_emptied(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="a.txt"))["trash_id"]
    (trash_dir() / tid).rename(trash_dir() / f"{tid}.deleting")
    e = err(d.dispatch("storage.restore", trash_id=tid), "TRASH_NOT_FOUND")
    assert "being emptied" in e.message


def test_restore_checks_classification(d):
    ok(d.dispatch("storage.create", scope="work", classification="confidential"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="a.txt"))["trash_id"]
    ok(d.dispatch("storage.mark", scope="work", classification="public"))
    err(d.dispatch("storage.restore", trash_id=tid), "CLASSIFICATION_BLOCKED")
    assert not (files() / "work/a.txt").exists()
    rep = ok(d.dispatch("storage.restore", trash_id=tid, allow_classification="confidential"))
    assert rep["classification_override"]["value"] == "confidential"


def test_restore_to_another_scope_and_hint_when_gone(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.create", scope="works"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="raw/a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="raw/a.txt"))["trash_id"]
    ok(d.dispatch("storage.trash", scope="work"))
    e = err(d.dispatch("storage.restore", trash_id=tid), "SCOPE_NOT_FOUND")
    assert f"debox storage restore {tid} --to works" in e.hint
    rep = ok(d.dispatch("storage.restore", trash_id=tid, to="works"))
    assert rep["scope"] == "works" and (files() / "works/raw/a.txt").read_bytes() == b"x"
    ok(d.dispatch("storage.create", scope="a/b"))
    tid = ok(d.dispatch("storage.trash", scope="a/b"))["trash_id"]
    ok(d.dispatch("storage.create", scope="c"))
    assert ok(d.dispatch("storage.restore", trash_id=tid, to="c"))["scope"] == "c/b"
    ok(d.dispatch("storage.show", scope="c/b"))


def test_trash_list_age_total_and_scope_filter(d):
    for s in ("work", "notes"):
        ok(d.dispatch("storage.create", scope=s))
        ok(d.dispatch("storage.write_file", b"123", scope=s, path="a.txt"))
        ok(d.dispatch("storage.trash", scope=s, path="a.txt"))
    rep = ok(d.dispatch("storage.trash_list"))
    assert rep["total_bytes"] == 6 and all(i["age"] == "0m" for i in rep["trash"])
    rep = ok(d.dispatch("storage.trash_list", scope="work"))
    assert [i["scope"] for i in rep["trash"]] == ["work"] and rep["total_bytes"] == 3


def test_gc_skips_busy_items_and_cleans_leftovers(d, monkeypatch):
    ok(d.dispatch("storage.create", scope="work"))
    ids = []
    for n in ("a", "b"):
        ok(d.dispatch("storage.write_file", b"x", scope="work", path=f"{n}.txt"))
        ids.append(ok(d.dispatch("storage.trash", scope="work", path=f"{n}.txt"))["trash_id"])
    leftover = trash_dir() / "OLD.deleting"
    (leftover / "data").mkdir(parents=True)
    _busy_rename(monkeypatch, ids[0])
    rep = ok(d.dispatch("storage.gc", older_than="0m"))
    assert [i["trash_id"] for i in rep["emptied"]] == [ids[1]]
    assert [i["trash_id"] for i in rep["skipped"]] == [ids[0]]
    assert "close the program" in rep["skipped"][0]["hint"].lower()
    assert not leftover.exists() and (trash_dir() / ids[0] / "data").exists()
    assert [i["trash_id"] for i in ok(d.dispatch("storage.trash_list"))["trash"]] == [ids[0]]


def test_move_across_devices_mapped(d, monkeypatch):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    real = os.rename

    def rename(src, dst, *a, **k):
        if str(src).endswith("a.txt"):
            raise OSError(errno.EXDEV, "cross-device link")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", rename)
    e = err(d.dispatch("storage.trash", scope="work", path="a.txt"), "MOVE_ACROSS_DEVICES")
    assert "disk" in e.hint
    assert (files() / "work/a.txt").exists()


def test_failed_move_back_is_not_buried(d, monkeypatch):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    real_move = trash_mod._move

    def move_then_fail(src, dst, label):
        real_move(src, dst, label)
        _busy_rename(monkeypatch, "data")  # the move back fails too
        raise RuntimeError("commit failed")

    monkeypatch.setattr(trash_mod, "_move", move_then_fail)
    e = err(d.dispatch("storage.trash", scope="work", path="a.txt"), "TRASH_STRANDED")
    assert "data" in e.message and "a.txt" in e.hint
    monkeypatch.undo()
    stranded = ok(d.dispatch("storage.trash_list"))["trash"]
    assert [i["kind"] for i in stranded] == ["stranded"]


# -- review round 2 -------------------------------------------------------------------


def test_whole_scope_records_strictest_level_and_round_trips(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.create", scope="work/hr", classification="restricted"))
    tid = ok(d.dispatch("storage.trash", scope="work"))["trash_id"]
    assert ok(d.dispatch("storage.trash_list"))["trash"][0]["level"] == "restricted"
    ok(d.dispatch("storage.restore", trash_id=tid))
    assert ok(d.dispatch("storage.show", scope="work/hr"))["classification"] == "restricted"


def _strand(d, path="a.txt"):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path=path))
    tid = ok(d.dispatch("storage.trash", scope="work", path=path))["trash_id"]
    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        cat.execute("DELETE FROM trash WHERE id = ?", (tid,))  # as after TRASH_STRANDED
    return tid


def test_restore_a_stranded_slot(d):
    tid = _strand(d)
    assert [i["kind"] for i in ok(d.dispatch("storage.trash_list"))["trash"]] == ["stranded"]
    rep = ok(d.dispatch("storage.restore", trash_id=tid))
    assert rep["kind"] == "stranded"
    assert (files() / "work/a.txt").read_bytes() == b"x"
    assert not (trash_dir() / tid).exists()
    assert ok(d.dispatch("storage.trash_list"))["trash"] == []


def test_restore_a_stranded_slot_conflict(d):
    tid = _strand(d)
    ok(d.dispatch("storage.write_file", b"new", scope="work", path="a.txt"))
    err(d.dispatch("storage.restore", trash_id=tid), "RESTORE_CONFLICT")


def test_gc_dry_run_and_list_report_stranded_and_leftovers(d):
    tid = _strand(d)
    (trash_dir() / "OLD.deleting").mkdir()
    rep = ok(d.dispatch("storage.gc", dry_run=True))
    assert rep["stranded"] == [tid] and rep["leftover_deleting"] == 1
    rep = ok(d.dispatch("storage.trash_list"))
    assert rep["leftover_deleting"] == 1


# -- review round 3 -------------------------------------------------------------------


def test_stranded_restore_checks_the_destination(d):
    tid = _strand(d)
    ok(d.dispatch("storage.create", scope="works"))
    ok(d.dispatch("storage.trash", scope="work"))
    e = err(d.dispatch("storage.restore", trash_id=tid), "SCOPE_NOT_FOUND")
    assert "--to works" in e.hint
    rep = ok(d.dispatch("storage.restore", trash_id=tid, to="works", as_="b.txt"))
    assert rep["kind"] == "stranded" and (files() / "works/b.txt").read_bytes() == b"x"
    assert rep["level"] == "internal"


def test_stranded_restore_checks_classification(d):
    ok(d.dispatch("storage.create", scope="work", classification="confidential"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="a.txt"))["trash_id"]
    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        cat.execute("DELETE FROM trash WHERE id = ?", (tid,))
    assert ok(d.dispatch("storage.trash_list"))["trash"][0]["level"] == "confidential"
    ok(d.dispatch("storage.mark", scope="work", classification="public"))
    err(d.dispatch("storage.restore", trash_id=tid), "CLASSIFICATION_BLOCKED")
    ok(d.dispatch("storage.restore", trash_id=tid, allow_classification="confidential"))


def test_stranded_whole_scope_refuses_to_and_as(d):
    ok(d.dispatch("storage.create", scope="work"))
    tid = ok(d.dispatch("storage.trash", scope="work"))["trash_id"]
    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        cat.execute("DELETE FROM trash WHERE id = ?", (tid,))  # rows of `work` were never removed
        cat.execute(
            "INSERT INTO scopes (id, name, kind, created_at, updated_at) "
            "VALUES ('x', 'work', 'folder', '', '')"
        )
    err(d.dispatch("storage.restore", trash_id=tid, as_="w2"), "INVALID_PARAMS")
    ok(d.dispatch("storage.restore", trash_id=tid))
    assert (files() / "work").is_dir()


def test_stranded_with_broken_origin(d):
    tid = _strand(d)
    (trash_dir() / tid / "origin.json").write_text("{not json", encoding="utf-8")
    e = err(d.dispatch("storage.restore", trash_id=tid), "TRASH_STRANDED")
    assert str(trash_dir() / tid / "data") in e.hint


def test_gc_removes_stale_copy_staging_but_keeps_backups(d):
    work = debox_home() / "tenants/acme/temp/copy"
    (work / "stale/s").mkdir(parents=True)
    (work / "kept/b").mkdir(parents=True)
    old = 1_000_000_000
    for w in ("stale", "kept"):
        os.utime(work / w, (old, old))
    rep = ok(d.dispatch("storage.gc", dry_run=True))
    assert rep["copy_leftovers"] == 1 and rep["copy_backups"] == [str(work / "kept/b")]
    rep = ok(d.dispatch("storage.gc"))
    assert not (work / "stale").exists() and (work / "kept/b").exists()


# -- review round 4 -------------------------------------------------------------------


def test_gc_cleans_staging_whose_owner_is_gone(d):
    work = debox_home() / "tenants/acme/temp/copy"
    (work / "dead/s").mkdir(parents=True)
    (work / "dead/lock").touch()  # a lock file nobody holds: the copy's process died
    (work / "half.deleting/s").mkdir(parents=True)  # an earlier gc stopped halfway
    (work / "fresh/s").mkdir(parents=True)
    old = 1_000_000_000
    for w in ("dead", "half.deleting"):
        os.utime(work / w, (old, old))
    assert ok(d.dispatch("storage.gc", dry_run=True))["copy_leftovers"] == 2
    assert ok(d.dispatch("storage.gc"))["copy_leftovers"] == 2
    assert [p.name for p in work.iterdir()] == ["fresh"]


def test_gc_keeps_staging_that_is_locked(d):
    from debox.core.locks import try_lock

    work = debox_home() / "tenants/acme/temp/copy"
    (work / "live/s").mkdir(parents=True)
    held = try_lock(work / "live/lock")
    os.utime(work / "live", (1_000_000_000, 1_000_000_000))
    try:
        assert try_lock(work / "live/lock") is None
        rep = ok(d.dispatch("storage.gc"))
    finally:
        held.close()
    assert rep["copy_leftovers"] == 0 and rep["copy_running"] == 1
    assert (work / "live/s").is_dir()


def test_gc_puts_back_staging_that_gained_a_backup(d, monkeypatch):
    """The merge creates b/ after gc decided there was none: gc must not delete it."""
    work = debox_home() / "tenants/acme/temp/copy"
    (work / "racy/s").mkdir(parents=True)
    os.utime(work / "racy", (1_000_000_000, 1_000_000_000))
    real = os.rename

    def rename(a, b, *args, **kw):
        if str(a) == str(work / "racy"):
            (work / "racy/b").mkdir()
            (work / "racy/b/orig").write_bytes(b"original")
        return real(a, b, *args, **kw)

    monkeypatch.setattr(os, "rename", rename)
    rep = ok(d.dispatch("storage.gc"))
    monkeypatch.setattr(os, "rename", real)
    assert (work / "racy/b/orig").read_bytes() == b"original"
    assert rep["copy_leftovers"] == 0 and rep["copy_backups"] == [str(work / "racy/b")]


def test_gc_reports_what_it_could_not_remove(d, monkeypatch):
    from debox.storage import trash

    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"hello", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="a.txt"))["trash_id"]
    work = debox_home() / "tenants/acme/temp/copy"
    (work / "dead/s").mkdir(parents=True)
    os.utime(work / "dead", (1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(trash, "remove_tree", lambda path, **k: False)  # e.g. a busy file
    rep = ok(d.dispatch("storage.gc", older_than="0m"))
    assert rep["emptied"] == [] and rep["total_bytes"] == 0
    assert rep["leftover_deleting"] == 1 and (trash_dir() / f"{tid}.deleting").exists()
    assert rep["copy_leftovers"] == 1 and rep["copy_not_removed"] == 1
    assert "next gc" in rep["note"]
