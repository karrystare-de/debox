"""The dataset operations that run in main: tables, drop and restore."""

from __future__ import annotations

import os

from plugins.dataset.tests.dataset_helpers import (
    artifact_ids,
    error,
    lake_folder,
    ok,
    orders,
    read,
    tables,
    write,
)

from debox.contracts import Status
from debox.core import locks
from debox.core.errors import ErrorCategory
from debox_dataset import manage


def test_tables_lists_each_lakes_delta_tables_with_their_artifacts(s):
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    ok(s.dispatch("storage.mark", scope="work/hr", classification="confidential"))
    assert tables(s) == []
    ok(write(s, "sales.orders", orders()))
    ok(write(s, "hr.staff", orders(1)))
    (lake_folder(s) / "notes").mkdir()  # no Delta log: not a table
    (lake_folder(s) / "readme.txt").write_text("not a table", encoding="utf-8")
    ids = artifact_ids(s)
    assert tables(s) == [
        {
            "lake": "hr",
            "table": "hr.staff",
            "artifact_id": ids["hr.staff"],
            "level": "confidential",
            "registered": True,
        },
        {
            "lake": "sales",
            "table": "sales.orders",
            "artifact_id": ids["sales.orders"],
            "level": "internal",
            "registered": True,
        },
    ]
    assert [t["table"] for t in tables(s, lake="sales")] == ["sales.orders"]
    e = error(s.dispatch("dataset.tables", lake="sale"))
    assert (e.code, e.category) == ("LAKE_NOT_FOUND", ErrorCategory.NOT_FOUND)
    assert "Did you mean `sales`?" in e.hint
    # a table folder with no active artifact is still a table: listed, not registered
    ok(s.dispatch("artifacts.set_status", id=ids["sales.orders"], status="archived"))
    (row,) = tables(s, lake="sales")
    assert (row["table"], row["artifact_id"], row["registered"]) == ("sales.orders", None, False)


def test_drop_and_restore(s):
    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.orders", orders(3), mode="overwrite"))
    artifact = artifact_ids(s)["sales.orders"]
    folder = lake_folder(s) / "orders"

    dry = dict(ok(s.dispatch("dataset.drop", table="sales.orders", dry_run=True)).report)
    assert dry.pop("bytes") > 0
    assert dry == {
        "table": "sales.orders",
        "scope": "work/sales",
        "artifact_id": artifact,
        "dry_run": True,
    }
    assert folder.is_dir() and artifact_ids(s) == {"sales.orders": artifact}  # unchanged

    dropped = ok(s.dispatch("dataset.drop", table="sales.orders"))
    tid = dropped.report["trash_id"]
    assert dropped.report["restore"] == f"debox dataset restore {tid}"
    assert (dropped.report["table"], dropped.report["artifact_id"]) == ("sales.orders", artifact)
    assert not folder.exists() and tables(s) == []
    assert artifact_ids(s) == {} and artifact_ids(s, "archived") == {"sales.orders": artifact}
    assert error(read(s, "sales.orders")).code == "TABLE_NOT_FOUND"
    (item,) = s.dispatch("storage.trash_list").report["trash"]
    assert (item["trash_id"], item["kind"], item["path"]) == (tid, "table", "orders")
    e = error(s.dispatch("storage.restore", trash_id=tid))  # a person's restore: refused
    assert e.code == "LAKE_READ_ONLY" and "debox dataset restore" in e.hint

    back = ok(s.dispatch("dataset.restore", trash_id=tid))
    assert dict(back.report) == {
        "trash_id": tid,
        "table": "sales.orders",
        "scope": "work/sales",
        "artifact_id": artifact,
        "artifact": "reactivated",
    }
    assert artifact_ids(s) == {"sales.orders": artifact}  # the same artifact, active again
    assert ok(read(s, "sales.orders")).value.num_rows == 3
    assert ok(read(s, "sales.orders@0")).value.num_rows == 2  # every version came back
    assert [t["registered"] for t in tables(s)] == [True]


def test_restore_registers_a_table_whose_artifact_is_gone(s):
    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.other", orders()))
    ids = artifact_ids(s)
    gone = {"id": ids["sales.orders"], "superseded_by": ids["sales.other"]}
    ok(
        s.dispatch("artifacts.set_status", status="superseded", **gone)
    )  # neither active nor archived
    dropped = ok(s.dispatch("dataset.drop", table="sales.orders"))
    assert dropped.report["artifact_id"] is None and not dropped.warnings
    back = ok(s.dispatch("dataset.restore", trash_id=dropped.report["trash_id"]))
    assert back.report["artifact"] == "registered"
    assert back.report["artifact_id"] not in ids.values()
    assert artifact_ids(s) == {
        "sales.orders": back.report["artifact_id"],
        **{"sales.other": ids["sales.other"]},
    }
    # registered anew as a write registers one: tagged with its lake's id
    lake_id = ok(s.dispatch("storage.show", scope="work/sales")).report["id"]
    got = ok(s.dispatch("artifacts.get", id=back.report["artifact_id"])).report
    assert got["tags"] == [f"lake-{lake_id}"]


def test_drop_refuses_what_is_not_a_table(s):
    ok(write(s, "sales.orders", orders()))
    for table, code in (
        ("sales.order", "TABLE_NOT_FOUND"),
        ("sale.orders", "LAKE_NOT_FOUND"),
        ("sales.orders@0", "TABLE_VERSION_INVALID"),
    ):
        assert error(s.dispatch("dataset.drop", table=table)).code == code, table
    assert artifact_ids(s) == {"sales.orders": artifact_ids(s)["sales.orders"]}
    assert (lake_folder(s) / "orders").is_dir()


def test_windows_busy_drop(s, monkeypatch):
    """A table a program holds open (Windows error 32) cannot move to the trash: the drop is
    RESOURCE_BUSY, nothing changes, and it works once the file is closed. Simulated on every
    OS, as storage's own tests do."""
    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]

    def busy(src, dst):
        exc = PermissionError(13, "in use")
        exc.winerror = 32
        raise exc

    with monkeypatch.context() as m:
        m.setattr(os, "rename", busy)
        e = error(s.dispatch("dataset.drop", table="sales.orders"))
    assert (e.code, e.category) == ("RESOURCE_BUSY", ErrorCategory.RESOURCE)
    assert "Close" in e.hint
    assert (lake_folder(s) / "orders").is_dir() and artifact_ids(s) == {"sales.orders": artifact}
    assert s.dispatch("storage.trash_list").report["trash"] == []
    again = ok(s.dispatch("dataset.drop", table="sales.orders"))  # closed now: it works
    assert artifact_ids(s, "archived") == {"sales.orders": artifact} and again.report["trash_id"]


def test_a_drop_while_a_write_holds_the_table_lock_is_table_busy(s, monkeypatch):
    """A write to a table with a contract holds its write lock until it commits. A drop
    waits a few seconds for it, then refuses (TABLE_BUSY) and moves nothing: moving the
    folder under the writer would let it make a new table with no contract. Once the write
    is done, the drop works and leaves no lock file in the trash."""
    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]
    lock = lake_folder(s) / "orders" / "_debox_write.lock"
    monkeypatch.setattr(manage, "DROP_LOCK_WAIT_S", 0.2)
    held = locks.try_lock(lock)  # another handle: a write, mid-way
    try:
        e = error(s.dispatch("dataset.drop", table="sales.orders"))
    finally:
        locks.unlock(held)
    assert (e.code, e.category) == ("TABLE_BUSY", ErrorCategory.CONFLICT)
    assert "sales.orders" in e.message and "drop" in e.hint and "write" in e.hint
    assert (lake_folder(s) / "orders" / "_delta_log").is_dir()  # nothing moved
    assert s.dispatch("storage.trash_list").report["trash"] == []
    assert artifact_ids(s) == {"sales.orders": artifact}
    lock.unlink()  # what the write's own release does
    tid = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    assert not (lake_folder(s) / "orders").exists()
    ok(s.dispatch("dataset.restore", trash_id=tid))
    assert not lock.exists()  # the drop released and removed its own lock before the move


def test_a_drop_that_cannot_take_the_table_lock_moves_nothing(s, monkeypatch):
    ok(write(s, "sales.orders", orders()))

    def refused(path):
        raise PermissionError(f"{path} is not yours")

    monkeypatch.setattr(manage.locks, "try_lock", refused)
    e = error(s.dispatch("dataset.drop", table="sales.orders"))
    assert (e.code, e.category) == ("TABLE_LOCK_FAILED", ErrorCategory.RESOURCE)
    assert e.message == "the write lock of sales.orders could not be taken (PermissionError)"
    assert "debox storage show work/sales" in e.hint and "not yours" not in e.hint
    assert (lake_folder(s) / "orders" / "_delta_log").is_dir()
    assert ok(s.dispatch("dataset.drop", table="sales.orders", dry_run=True))  # takes no lock


def test_a_drop_whose_artifact_update_fails_warns_artifact_missing(s, monkeypatch):
    from debox.artifacts import handlers as artifact_handlers
    from debox.core.errors import DeboxError

    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]

    def broken(self, cat, p, r):
        raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "the catalog is busy", "Retry.")

    monkeypatch.setattr(artifact_handlers.SetStatus, "run", broken)
    dropped = s.dispatch("dataset.drop", table="sales.orders")
    assert dropped.status is Status.SUCCESS  # the table is in the trash: that is the drop
    (w,) = dropped.warnings
    assert w.code == "ARTIFACT_MISSING" and "CATALOG_BUSY" in w.message
    assert f"debox artifacts set_status {artifact} archived" in w.hint
    assert not (lake_folder(s) / "orders").exists() and dropped.report["trash_id"]


def test_a_restore_whose_artifact_update_fails_warns_artifact_missing(s, monkeypatch):
    from debox.artifacts import handlers as artifact_handlers
    from debox.core.errors import DeboxError

    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]
    tid = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]

    def broken(self, cat, p, r):
        raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "the catalog is busy", "Retry.")

    monkeypatch.setattr(artifact_handlers.SetStatus, "run", broken)
    back = s.dispatch("dataset.restore", trash_id=tid)
    assert back.status is Status.SUCCESS  # the table is back: that is the restore
    (w,) = back.warnings
    assert w.code == "ARTIFACT_MISSING" and "CATALOG_BUSY" in w.message
    assert f"debox artifacts set_status {artifact} active" in w.hint
    assert (back.report["artifact"], back.report["artifact_id"]) == ("missing", None)
    assert ok(read(s, "sales.orders")).value.num_rows == 2


def test_restore_refuses_a_trash_id_that_is_not_a_dropped_table(s):
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("storage.create", scope="work/docs"))
    ok(s.dispatch("storage.write_file", b"x", scope="work/docs", path="a.txt"))
    plain = ok(s.dispatch("storage.trash", scope="work/docs", path="a.txt")).report["trash_id"]
    e = error(s.dispatch("dataset.restore", trash_id=plain))
    assert (e.code, e.category) == ("NOT_A_LAKE_TABLE", ErrorCategory.INVALID_INPUT)
    assert f"debox storage restore {plain}" in e.hint
    dropped = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    typo = dropped[:-1] + ("Y" if dropped.endswith("Z") else "Z")
    e = error(s.dispatch("dataset.restore", trash_id=typo))
    assert e.code == "TRASH_NOT_FOUND" and f"Did you mean `{dropped}`?" in e.hint
    assert "debox storage trash_list" in e.hint


def test_a_dropped_table_whose_lake_is_gone(s):
    ok(write(s, "sales.orders", orders()))
    tid = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    lake = ok(s.dispatch("storage.trash", scope="work/sales")).report["trash_id"]
    assert tables(s) == []  # no lake, no tables: nothing to fail on
    e = error(s.dispatch("dataset.restore", trash_id=tid))
    assert (e.code, e.category) == ("LAKE_NOT_FOUND", ErrorCategory.NOT_FOUND)
    assert "debox storage restore" in e.hint and f"debox dataset restore {tid}" in e.hint
    assert "--to" not in e.hint  # a table goes back into its own lake
    ok(s.dispatch("storage.restore", trash_id=lake))
    ok(s.dispatch("dataset.restore", trash_id=tid))
    assert [t["table"] for t in tables(s)] == ["sales.orders"]


def test_restore_when_the_table_was_made_again(s):
    ok(write(s, "sales.orders", orders()))
    tid = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    ok(write(s, "sales.orders", orders(1)))  # a new table of the same name
    e = error(s.dispatch("dataset.restore", trash_id=tid))
    assert (e.code, e.category) == ("RESTORE_CONFLICT", ErrorCategory.CONFLICT)
    assert "debox dataset drop sales.orders" in e.hint and "--as" not in e.hint


def tags_of(s, artifact: str) -> list[str]:
    return list(ok(s.dispatch("artifacts.get", id=artifact)).report["tags"])


def test_restore_brings_back_the_artifact_its_own_drop_archived(s):
    """Drop T1 (artifact A), write the name again (B), drop T2: restoring T1 reactivates A,
    the artifact its drop tagged with the trash id, not B, the newest archived of that name."""
    ok(write(s, "sales.orders", orders()))
    first = artifact_ids(s)["sales.orders"]
    tid1 = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    assert f"trash-{tid1}" in tags_of(s, first)
    ok(write(s, "sales.orders", orders(3)))
    second = artifact_ids(s)["sales.orders"]
    assert second != first
    tid2 = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]

    back = ok(s.dispatch("dataset.restore", trash_id=tid1))
    assert (back.report["artifact_id"], back.report["artifact"]) == (first, "reactivated")
    assert artifact_ids(s) == {"sales.orders": first}
    assert artifact_ids(s, "archived") == {"sales.orders": second}
    assert f"trash-{tid1}" not in tags_of(s, first)  # the link is used up
    assert f"trash-{tid2}" in tags_of(s, second)
    assert ok(read(s, "sales.orders")).value.num_rows == 2  # T1's rows, with T1's artifact

    ok(s.dispatch("dataset.drop", table="sales.orders"))
    again = ok(s.dispatch("dataset.restore", trash_id=tid2))
    assert (again.report["artifact_id"], again.report["artifact"]) == (second, "reactivated")
    assert ok(read(s, "sales.orders")).value.num_rows == 3


def busy_catalog(self, cat, p, r):
    from debox.core.errors import DeboxError

    raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "the catalog is busy", "Retry.")


def test_a_drop_that_cannot_tag_the_artifact_leaves_it_active_and_says_what_is_left(s, monkeypatch):
    from debox.artifacts import handlers as artifact_handlers

    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]
    with monkeypatch.context() as m:
        m.setattr(artifact_handlers.Tag, "run", busy_catalog)
        dropped = ok(s.dispatch("dataset.drop", table="sales.orders"))
    tid = dropped.report["trash_id"]
    (w,) = dropped.warnings
    assert w.code == "ARTIFACT_MISSING" and "CATALOG_BUSY" in w.message
    assert f"debox artifacts tag {artifact} trash-{tid}" in w.hint
    assert f"debox artifacts set_status {artifact} archived" in w.hint
    assert artifact_ids(s) == {"sales.orders": artifact}  # never archived: no tag to find it
    back = ok(s.dispatch("dataset.restore", trash_id=tid))
    assert (back.report["artifact_id"], back.report["artifact"]) == (artifact, "active")


def test_a_restore_that_cannot_untag_the_artifact_warns_and_keeps_it(s, monkeypatch):
    from debox.artifacts import handlers as artifact_handlers

    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]
    tid = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    monkeypatch.setattr(artifact_handlers.Untag, "run", busy_catalog)
    back = ok(s.dispatch("dataset.restore", trash_id=tid))
    assert (back.report["artifact_id"], back.report["artifact"]) == (artifact, "reactivated")
    (w,) = back.warnings
    assert w.code == "ARTIFACT_TAG_LEFT" and "CATALOG_BUSY" in w.message
    assert f"debox artifacts untag {artifact} trash-{tid}" in w.hint
    assert artifact_ids(s) == {"sales.orders": artifact}


def strand(tid: str) -> None:
    """Forget the trash item's row, as after TRASH_STRANDED: only its slot is left."""
    from debox.core.tenant import debox_home, resolve_tenant
    from debox.storage.catalog import StorageCatalog

    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "t")) as cat:
        cat.execute("DELETE FROM trash WHERE id = ?", (tid,))


def test_restore_takes_a_stranded_table_from_a_lake_and_refuses_one_from_elsewhere(s):
    """A slot moved to the trash but never recorded is `stranded`: one from a lake can only be
    a dropped table (nobody else trashes inside a lake), so restore takes it back."""
    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]
    tid = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    strand(tid)
    (item,) = s.dispatch("storage.trash_list").report["trash"]
    assert (item["trash_id"], item["kind"], item["scope"]) == (tid, "stranded", "work/sales")
    back = ok(s.dispatch("dataset.restore", trash_id=tid))
    assert (back.report["table"], back.report["artifact_id"]) == ("sales.orders", artifact)
    assert back.report["artifact"] == "reactivated"
    assert ok(read(s, "sales.orders")).value.num_rows == 2
    assert s.dispatch("storage.trash_list").report["trash"] == []

    ok(s.dispatch("storage.create", scope="work/docs"))
    ok(s.dispatch("storage.write_file", b"x", scope="work/docs", path="a.txt"))
    plain = ok(s.dispatch("storage.trash", scope="work/docs", path="a.txt")).report["trash_id"]
    strand(plain)
    e = error(s.dispatch("dataset.restore", trash_id=plain))
    assert (e.code, e.category) == ("NOT_A_LAKE_TABLE", ErrorCategory.INVALID_INPUT)
    assert "a stranded item from work/docs" in e.message
    assert f"debox storage restore {plain}" in e.hint


def test_run_history_keeps_every_key_each_main_operation_names(s):
    """history_keys pick report keys for run history: each one a main-side operation names is
    in its report, so history keeps it. `tables` names none (its report is the list); its
    params (the lake) and its count (a metric) are kept anyway."""
    from debox_dataset import manage

    ok(write(s, "sales.orders", orders()))
    listed = ok(s.dispatch("dataset.tables", lake="sales"))
    dropped = ok(s.dispatch("dataset.drop", table="sales.orders"))
    back = ok(s.dispatch("dataset.restore", trash_id=dropped.report["trash_id"]))
    for handler, res in ((manage.Tables, listed), (manage.Drop, dropped), (manage.Restore, back)):
        kept = ok(s.dispatch("runs.show", run_id=res.run_id)).report
        assert set(kept["result"]["summary"]) == set(handler.history_keys), handler.name
    kept = ok(s.dispatch("runs.show", run_id=listed.run_id)).report
    assert kept["params"] == {"lake": "sales"} and kept["result"]["metrics"] == {"tables": 1}
    assert "orders" not in str(kept["result"])  # the list itself is never stored


def test_restore_completes_only_the_trash_items_it_takes(s):
    """`debox dataset restore <TAB>` offers dropped tables, a stranded one from a lake too, and
    nothing restore refuses: a file's trash item, a stranded item from another scope."""
    from debox.cli.complete import candidates
    from debox.session import operations

    def complete(*words: str) -> list[str]:
        return candidates(["--tenant", "t", *words], operations())

    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.lines", orders()))
    table = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    stranded = ok(s.dispatch("dataset.drop", table="sales.lines")).report["trash_id"]
    strand(stranded)
    ok(s.dispatch("storage.create", scope="work/docs"))
    for name in ("a.txt", "b.txt"):
        ok(s.dispatch("storage.write_file", b"x", scope="work/docs", path=name))
    plain = ok(s.dispatch("storage.trash", scope="work/docs", path="a.txt")).report["trash_id"]
    elsewhere = ok(s.dispatch("storage.trash", scope="work/docs", path="b.txt")).report["trash_id"]
    strand(elsewhere)

    offered = complete("dataset", "restore", "")
    assert sorted(offered) == sorted([table, stranded])  # no @last: a trash id is no artifact
    for tid in (plain, elsewhere):
        assert error(s.dispatch("dataset.restore", trash_id=tid)).code == "NOT_A_LAKE_TABLE"
    for tid in offered:
        ok(s.dispatch("dataset.restore", trash_id=tid))


def test_tables_asks_for_the_artifacts_once_and_never_loses_one_to_a_limit(s, monkeypatch):
    """One `artifacts.find` for every table, not one per table; and a list cut at its limit
    never makes a table look unregistered: the tables it missed are asked one by one."""
    from debox_dataset import manage

    for name in ("a", "b", "c"):
        ok(write(s, f"sales.{name}", orders(1)))
    ids = artifact_ids(s)
    listed = ok(s.dispatch("dataset.tables"))
    run = ok(s.dispatch("runs.show", run_id=listed.run_id)).report
    finds = [c for c in run["children"] if c["operation"].strip() == "artifacts.find"]
    assert len(finds) == 1
    want = [(f"sales.{n}", ids[f"sales.{n}"], True) for n in ("a", "b", "c")]
    assert [(t["table"], t["artifact_id"], t["registered"]) for t in tables(s)] == want

    monkeypatch.setattr(manage, "FIND_LIMIT", 2)  # the list comes back cut
    assert [(t["table"], t["artifact_id"], t["registered"]) for t in tables(s)] == want
