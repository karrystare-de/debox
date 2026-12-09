"""Notes and contracts of lake tables, through the Dispatcher: annotate, contract, show, drop
and restore, check with no rules, and the contract every write keeps."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa
import pytest
from plugins.dataset.tests.dataset_helpers import (
    artifact_ids,
    error,
    lake_folder,
    ok,
    orders,
    own,
    read,
    write,
)

import debox_dataset
from debox.contracts import Status
from debox.core import locks
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.core.tenant import TenantContext
from debox.dispatch import Handler, ModuleSpec, Outcome, Request
from debox.testing import inline_session
from debox_dataset import handlers
from debox_dataset.catalog import DatasetCatalog
from debox_dataset.types.delta import tables

SENTINEL = "ROW-SENTINEL-c0d4"
LOCK = "_debox_write.lock"
UNIQUE = [{"type": "unique", "columns": ["id"]}]
NOT_NULL = {"type": "not_null", "column": "id"}
RULES_TOML = """
[[rules]]
type = "unique"
columns = ["id"]

[[rules]]
type = "row_count"
min = 1
"""


@pytest.fixture
def t(s):
    """The session with sales.orders written: ids 0 and 1."""
    ok(write(s, "sales.orders", orders(2)))
    return s


def annotate(s, table="sales.orders", note="The web shop's orders."):
    return s.dispatch("dataset.annotate", table=table, note=note)


def contract(s, table="sales.orders", **params):
    return s.dispatch("dataset.contract", table=table, **params)


def contract_rules(s, table="sales.orders") -> list[dict]:
    """contract_rules is child-only: the session runs it as a write's planner does."""
    res = ok(s.dispatcher.session_call("dataset.contract_rules", table=table))
    return list(res.report["rules"])


def shown(s, table="sales.orders") -> dict:
    return dict(ok(s.dispatch("dataset.show", table=table)).report)


def put_rules(s, scope: str, path: str, text: str = RULES_TOML) -> None:
    ok(s.dispatch("storage.write_file", text.encode("utf-8"), scope=scope, path=path))


def with_ids(*ids: int, note: str = "x") -> pa.Table:
    """Orders with these ids (the other columns as `orders()` makes them)."""
    rows = orders(len(ids), note=note)
    return rows.set_column(0, "id", pa.array(ids, pa.int64()))


def explain(s, operation: str, **params) -> dict:
    return dict(ok(s.dispatch("runtimes.explain", operation=operation, params=params)).report)


def lock_file(s, table: str = "orders"):
    return lake_folder(s) / table / LOCK


# -- the operations ------------------------------------------------------------------------


def test_notes_and_contracts_run_in_main_and_the_planners_ops_are_child_only(s):
    for name, tier, hidden in (
        ("dataset.annotate", "S1", False),
        ("dataset.contract", "S1", False),
        ("dataset.contract_rules", "S0", True),
        ("dataset.entry", "S0", True),
    ):
        cls = s.dispatcher.handler_for(name)
        assert (cls.runs_in, cls.safety_tier, cls.hidden, cls.child_only) == (
            "main",
            tier,
            hidden,
            hidden,
        ), name
        if hidden:
            assert s.dispatch(name, table="sales.orders").errors[0].code == "CHILD_ONLY"
    assert not hasattr(s.dataset, "contract_rules") and not hasattr(s.dataset, "entry")


def test_the_dataset_catalog_stays_in_main(tmp_path):
    runtime = TenantContext.for_runtime("t", None, tmp_path)
    with pytest.raises(DeboxError) as e:
        DatasetCatalog.for_tenant(runtime)
    assert e.value.code == "NOT_GRANTED"


def test_annotate_and_contract_refuse_missing_table(t):
    (lake_folder(t) / "notes").mkdir()  # a folder without a Delta log is not a table
    for table in ("sales.order", "sales.notes"):
        for res in (annotate(t, table), contract(t, table, rules=UNIQUE)):
            e = error(res)
            assert (e.code, e.category) == ("TABLE_NOT_FOUND", ErrorCategory.NOT_FOUND)
            assert "Did you mean `sales.orders`?" in e.hint or "holds: orders" in e.hint
    e = error(annotate(t, "sale.orders"))
    assert e.code == "LAKE_NOT_FOUND" and "Did you mean `sales`?" in e.hint
    e = error(contract(t, "sales.orders@0", rules=UNIQUE))
    assert e.code == "TABLE_VERSION_INVALID" and "every version" in e.message
    assert contract_rules(t, "sales.order") == [] and contract_rules(t) == []  # nothing kept


def test_annotate_empty_note_clears(t):
    res = ok(annotate(t, note="  The web shop's orders.\nOne row per order.  "))
    assert res.report["table"] == "sales.orders"
    assert res.report["note"] == "The web shop's orders.\nOne row per order."
    assert res.report["updated_at"].endswith("+00:00")
    # the table's artifact is touched: @last finds the table
    assert res.artifacts == (artifact_ids(t)["sales.orders"],)
    assert ok(t.dispatch("dataset.show", table="@last")).report["note"].startswith("The web")
    ok(contract(t, rules=UNIQUE))
    for empty in ("", "   "):
        cleared = ok(annotate(t, note=empty))
        assert cleared.report["note"] is None and shown(t)["note"] is None
    assert shown(t)["contract"]["count"] == 1  # the contract stays
    e = error(annotate(t, note="x" * 4001))
    assert (e.code, e.category) == ("INVALID_PARAMS", ErrorCategory.INVALID_INPUT)
    assert "4000" in e.message and "x" * 20 not in e.message
    assert ok(annotate(t, note="x" * 4000)).report["note"] == "x" * 4000


def test_contract_replaces_and_clear_removes(t):
    first = ok(contract(t, rules=UNIQUE))
    assert first.report == {
        "table": "sales.orders",
        "rules": 1,
        "replaced": False,
        "cleared": False,
    }
    assert first.artifacts == (artifact_ids(t)["sales.orders"],)
    second = ok(contract(t, rules=[NOT_NULL, {"type": "row_count", "min": 1}]))
    assert (second.report["rules"], second.report["replaced"]) == (2, True)
    assert contract_rules(t) == [  # the whole list replaced, with levels filled in
        {**NOT_NULL, "level": "error"},
        {"type": "row_count", "min": 1, "level": "error"},
    ]
    ok(annotate(t, note="kept"))
    gone = ok(contract(t, clear=True))
    assert gone.report == {"table": "sales.orders", "rules": 0, "replaced": False, "cleared": True}
    assert contract_rules(t) == [] and shown(t)["note"] == "kept"  # the note stays
    ok(annotate(t, note=""))
    assert shown(t)["contract"] == {"count": 0, "rules": []}


def test_contract_rules_come_inline_or_from_a_file_and_are_validated_in_main(t):
    ok(t.dispatch("storage.create", scope="work/rules"))
    put_rules(t, "work/rules", "orders.toml")
    res = ok(contract(t, rules_scope="work/rules", rules_file="orders.toml"))
    assert res.report["rules"] == 2
    assert [r["type"] for r in contract_rules(t)] == ["unique", "row_count"]
    for params, code in (
        ({}, "RULES_REQUIRED"),
        ({"rules": [{"type": "not_null"}]}, "INVALID_RULES"),
        ({"rules": []}, "INVALID_RULES"),
        ({"rules": UNIQUE, "rules_scope": "work/rules", "rules_file": "a.toml"}, "INVALID_PARAMS"),
        ({"rules_scope": "work/rules"}, "INVALID_PARAMS"),
        ({"rules_scope": "work/rules", "rules_file": "orderz.toml"}, "RULES_UNREADABLE"),
    ):
        e = error(contract(t, **params))
        assert e.code == code, params
    e = error(contract(t))
    assert "--clear" in e.hint and "--rules-file" in e.hint
    e = error(contract(t, rules_scope="work/rules", rules_file="orderz.toml"))
    assert "Did you mean `orders.toml`?" in e.hint
    assert len(contract_rules(t)) == 2  # every refusal left the contract as it was
    # a column the table does not have is not checked in main: the rules are kept
    assert ok(contract(t, rules=[{"type": "not_null", "column": "nope"}])).report["rules"] == 1


def test_a_contract_refuses_a_relationship_target_that_is_not_there(t):
    """A relationship rule's other table is looked up when the contract is set: a typo is
    refused then, with the close name, instead of refusing every later write."""
    ok(write(t, "sales.customers", orders(5)))
    rel = {"type": "relationship", "column": "id", "to": "sales.customers", "to_column": "id"}
    for to, code, near in (
        ("sales.custmers", "TABLE_NOT_FOUND", "Did you mean `sales.customers`?"),
        ("sale.customers", "LAKE_NOT_FOUND", "Did you mean `sales`?"),
    ):
        e = error(contract(t, rules=[*UNIQUE, {**rel, "to": to}]))
        assert (e.code, e.category) == (code, ErrorCategory.NOT_FOUND)
        assert near in e.hint and "contract" not in e.message  # nothing is kept yet
    assert contract_rules(t) == []
    ok(contract(t, rules=[*UNIQUE, rel]))  # a table that is there: kept
    assert [r["to"] for r in contract_rules(t) if r["type"] == "relationship"] == [
        "sales.customers"
    ]
    ok(write(t, "sales.orders", with_ids(3)))  # 3 is a customer
    # the table itself is no other table: it is read as the write leaves it
    ok(contract(t, rules=[{**rel, "to": "sales.orders"}]))


def test_contract_clear_with_rules_refused(t):
    ok(contract(t, rules=UNIQUE))
    for given in ({"rules": UNIQUE}, {"rules_scope": "work/rules", "rules_file": "a.toml"}):
        e = error(contract(t, clear=True, **given))
        assert (e.code, e.category) == ("INVALID_PARAMS", ErrorCategory.INVALID_INPUT)
        assert "clear" in e.message and e.hint
    assert len(contract_rules(t)) == 1  # unchanged


def test_show_includes_note_and_contract(t):
    before = shown(t)
    assert before["note"] is None and before["contract"] == {"count": 0, "rules": []}
    ok(annotate(t, note="The web shop's orders."))
    ok(contract(t, rules=UNIQUE))
    after = shown(t)
    assert after["note"] == "The web shop's orders."
    assert after["contract"] == {
        "count": 1,
        "rules": [{"type": "unique", "columns": ["id"], "level": "error"}],
    }
    assert shown(t, "sales.orders@0")["note"] == "The web shop's orders."  # every version's
    params = {"table": "sales.orders"}
    planned = ok(t.dispatch("runtimes.explain", operation="dataset.show", params=params))
    assert "dataset.entry" in planned.report["reads"]  # asked while planning, in main


def test_drop_hides_and_restore_brings_back_note_and_contract(t):
    ok(annotate(t, note="The web shop's orders."))
    ok(contract(t, rules=UNIQUE))
    ok(t.dispatch("dataset.drop", table="sales.orders", dry_run=True))
    assert len(contract_rules(t)) == 1  # a dry run hides nothing
    tid = ok(t.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    assert contract_rules(t) == []  # hidden while the table is dropped
    ok(write(t, "sales.orders", orders(1)))  # a new table of the name gets none of it
    assert (shown(t)["note"], shown(t)["contract"]["count"]) == (None, 0)
    refused = error(t.dispatch("dataset.restore", trash_id=tid))
    assert refused.code == "RESTORE_CONFLICT"
    assert contract_rules(t) == []  # a refused restore brings back nothing
    ok(t.dispatch("dataset.drop", table="sales.orders"))  # the new one out of the way
    ok(t.dispatch("dataset.restore", trash_id=tid))
    back = shown(t)
    assert back["note"] == "The web shop's orders." and back["contract"]["count"] == 1
    assert back["rows"] == 2 and len(contract_rules(t)) == 1


@pytest.mark.parametrize(
    "failure",
    [
        sqlite3.OperationalError("disk I/O error"),
        DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "the catalog is busy", "Retry."),
    ],
)
def test_a_drop_whose_entry_cannot_be_marked_warns_and_keeps_its_report(t, monkeypatch, failure):
    """The table is in the trash, which is the drop: a mark that fails is a warning, and the
    entry stays live (fail-closed: a new table of the name is checked against it)."""
    ok(annotate(t, note="The web shop's orders."))
    ok(contract(t, rules=UNIQUE))

    def broken(self, key, trash_id):
        raise failure

    monkeypatch.setattr(DatasetCatalog, "mark", broken)
    res = ok(t.dispatch("dataset.drop", table="sales.orders"))
    tid = res.report["trash_id"]
    assert res.report["restore"] == f"debox dataset restore {tid}"
    (w,) = res.warnings
    assert w.code == "ENTRY_NOT_MARKED" and "sales.orders" in w.message
    assert "note and contract" in w.message and "checked against them" in w.message
    assert tid in w.hint and "debox dataset doctor --repair" in w.hint
    assert str(failure) not in w.message + w.hint  # the error's type or code only
    assert len(contract_rules(t)) == 1  # still live
    assert "sales.orders" not in artifact_ids(t)  # the artifact was archived all the same
    assert "sales.orders" in artifact_ids(t, "archived")


def test_a_new_table_of_a_dropped_ones_name_warns_when_it_replaces_its_entry(t):
    ok(contract(t, rules=UNIQUE))
    tid = ok(t.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    ok(write(t, "sales.orders", orders(1)))
    assert ok(annotate(t, note="")).warnings == ()  # clearing replaces nothing
    res = ok(annotate(t, note="the new one"))
    (w,) = res.warnings
    assert w.code == "DROPPED_ENTRY_REPLACED" and tid in w.message
    assert f"debox dataset restore {tid}" in w.hint  # its trash item is there
    assert ok(contract(t, rules=[NOT_NULL])).warnings == ()  # now its own entry
    assert [r["type"] for r in contract_rules(t)] == ["not_null"]


def test_a_replaced_dropped_entry_whose_trash_item_is_gone_names_no_restore(t):
    """Once the trash is emptied the dropped table cannot come back: the warning says its
    trash item is gone, and names no restore that would fail."""
    ok(contract(t, rules=UNIQUE))
    tid = ok(t.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    ok(t.dispatch("storage.gc", older_than="0m"))
    ok(write(t, "sales.orders", orders(1)))
    (w,) = ok(contract(t, rules=[NOT_NULL])).warnings
    assert w.code == "DROPPED_ENTRY_REPLACED"
    assert w.message == (
        f"a dropped table named sales.orders (trash id {tid}) had a note or contract, which "
        "this one replaced; its trash item is gone, so that table cannot come back"
    )
    assert "debox dataset restore" not in w.hint and w.hint


def test_contract_survives_alias_change(t):
    ok(annotate(t, note="The web shop's orders."))
    ok(contract(t, rules=UNIQUE))
    ok(t.dispatch("storage.mark", scope="work/sales", alias="shop"))
    moved = shown(t, "shop.orders")
    assert moved["note"] == "The web shop's orders." and moved["contract"]["count"] == 1
    assert len(contract_rules(t, "shop.orders")) == 1
    ok(t.dispatch("storage.rename", scope="work/sales", new="store"))
    assert len(contract_rules(t, "shop.orders")) == 1
    # every write is still checked: a duplicate is refused under the new alias
    assert error(write(t, "shop.orders", with_ids(1))).code == "CONTRACT_FAILED"
    assert ok(write(t, "shop.orders", with_ids(2))).report["verdicts"][0]["passed"] is True
    # a new lake that takes the old alias starts with nothing
    ok(t.dispatch("storage.create", scope="work/sales", kind="lake", alias="sales"))
    ok(write(t, "sales.orders", orders(1)))
    assert (shown(t)["note"], contract_rules(t)) == (None, [])


def test_a_relationship_rule_names_its_target_by_alias_and_must_be_updated(t):
    """A contract survives an alias change, except a relationship rule: it names its other
    table by alias, so after the change it names no lake. Every write is then refused (it
    fails closed), and the refusal says which rule and how to update the contract."""
    ok(t.dispatch("storage.create", scope="work/hr", kind="lake"))
    ok(write(t, "hr.people", pa.table({"id": pa.array([0, 1, 2], pa.int64())})))
    rel = {"type": "relationship", "column": "id", "to": "hr.people", "to_column": "id"}
    ok(contract(t, rules=[*UNIQUE, rel]))
    ok(t.dispatch("storage.mark", scope="work/hr", alias="staff"))
    for res in (
        write(t, "sales.orders", with_ids(2)),
        t.dispatch("dataset.check", table="sales.orders"),  # the contract, checked
    ):
        e = error(res)
        assert e.code == "LAKE_NOT_FOUND" and "2:relationship" in e.message
        assert "sales.orders's contract" in e.message and "hr.people" in e.message
        assert "debox dataset contract sales.orders --rules-scope SCOPE" in e.hint
        assert "debox storage list --kind lake" in e.hint  # the lake's own hint is kept
    assert shown(t)["version"] == 0
    # rules given to check name their own tables: no contract to update
    e = error(t.dispatch("dataset.check", table="sales.orders", rules=[rel]))
    assert e.code == "LAKE_NOT_FOUND" and "contract" not in e.message + e.hint
    ok(contract(t, rules=[*UNIQUE, {**rel, "to": "staff.people"}]))  # updated: writes again
    assert ok(write(t, "sales.orders", with_ids(2))).report["version"] == 1


def test_run_history_keeps_every_key_annotate_and_contract_name(t):
    from debox_dataset import contracts

    noted = ok(annotate(t))
    kept_rules = ok(contract(t, rules=UNIQUE))
    for handler, res in ((contracts.Annotate, noted), (contracts.Contract, kept_rules)):
        kept = ok(t.dispatch("runs.show", run_id=res.run_id)).report
        assert set(kept["result"]["summary"]) == set(handler.history_keys), handler.name


def test_annotate_and_contract_complete_tables_and_scopes(t):
    from debox.cli.complete import candidates
    from debox.session import operations

    def complete(*words: str) -> list[str]:
        return candidates(["--tenant", "t", *words], operations())

    assert complete("dataset", "annotate", "sa") == ["sales.orders"]
    assert complete("dataset", "contract", "sa") == ["sales.orders"]
    ok(t.dispatch("storage.create", scope="work/rules"))
    assert "work/rules" in complete("dataset", "contract", "sales.orders", "--rules-scope", "")
    listed = complete("dataset", "")
    assert "annotate" in listed and "contract" in listed
    assert "contract-rules" not in listed and "entry" not in listed


@pytest.mark.parametrize(
    "damaged", [SENTINEL + "[{not json", f'[{{"type": "{SENTINEL}"}}]', "null"]
)
def test_a_damaged_contract_says_how_to_fix_it(t, damaged):
    """A contract the catalog cannot read (not JSON, or rules no contract would store):
    annotate leaves it as it is, show reports it unreadable, and every write and a check of
    the contract are refused (fail-closed) with how to set it again or clear it. Nothing of
    the stored text is shown."""
    ok(annotate(t, note="before"))
    ok(contract(t, rules=UNIQUE))
    with DatasetCatalog.for_tenant(t.dispatcher.tenant) as cat:
        cat.execute("UPDATE entries SET rules_json = ?", (damaged,))
    ok(annotate(t, note="after"))
    with DatasetCatalog.for_tenant(t.dispatcher.tenant) as cat:  # carried over, untouched
        assert [r["rules_json"] for r in cat.rows("SELECT rules_json FROM entries")] == [damaged]
    res = ok(t.dispatch("dataset.show", table="sales.orders"))
    assert (res.report["note"], res.report["contract"]) == ("after", {"unreadable": True})
    (w,) = res.warnings
    hint = (
        "Set it again: debox dataset contract sales.orders --rules-scope SCOPE --rules-file "
        "FILE, or remove it: debox dataset contract sales.orders --clear."
    )
    assert (w.code, w.message, w.hint) == (
        "CONTRACT_UNREADABLE",
        "sales.orders's contract cannot be read",
        hint,
    )
    for refused in (
        write(t, "sales.orders", with_ids(5)),
        write(t, "sales.orders", with_ids(5), dry_run=True),
        t.dispatch("dataset.check", table="sales.orders"),  # the contract, checked
    ):
        e = error(refused)
        assert (e.code, e.category) == ("CONTRACT_UNREADABLE", ErrorCategory.CONFLICT)
        assert e.message == "sales.orders's contract cannot be read"
        assert e.hint.startswith(hint)  # and the child run that read it
    assert shown(t)["version"] == 0
    ok(t.dispatch("dataset.check", table="sales.orders", rules=UNIQUE))  # rules given: no contract
    assert SENTINEL not in t.dispatch("runs.list", all=True).to_json()
    ok(contract(t, clear=True))  # put right
    assert ok(write(t, "sales.orders", with_ids(5))).report["version"] == 1
    assert shown(t)["note"] == "after"


# -- check with no rules -------------------------------------------------------------------


def test_check_without_rules_uses_the_contract(t):
    ok(contract(t, rules=[{"type": "row_count", "min": 1}]))
    res = ok(t.dispatch("dataset.check", table="sales.orders"))
    assert [v["type"] for v in res.report["verdicts"]] == ["row_count"]
    ok(contract(t, rules=[{"type": "row_count", "min": 5}]))
    failed = t.dispatch("dataset.check", table="sales.orders")
    assert failed.status is Status.FAILED and error(failed).code == "RULE_FAILED"
    # rules given win over the contract
    ok(t.dispatch("dataset.check", table="sales.orders", rules=[{"type": "row_count", "min": 1}]))


def test_check_without_rules_or_contract_is_rules_required(t):
    e = error(t.dispatch("dataset.check", table="sales.orders"))
    assert (e.code, e.category) == ("RULES_REQUIRED", ErrorCategory.INVALID_INPUT)
    assert "sales.orders has no contract" in e.message
    assert "--rules-file" in e.hint and "debox dataset contract" in e.hint
    ok(contract(t, rules=UNIQUE))
    ok(contract(t, clear=True))
    assert error(t.dispatch("dataset.check", table="sales.orders")).code == "RULES_REQUIRED"


# -- the contract on every write -----------------------------------------------------------


def test_append_duplicate_in_existing_refused_version_unchanged(t):
    ok(write(t, "sales.orders", orders(2)))  # version 1: ids 0 and 1, twice each
    ok(contract(t, rules=UNIQUE))
    res = write(t, "sales.orders", with_ids(7, 8))  # no duplicate among the new rows
    e = error(res)
    assert (e.code, e.category) == ("CONTRACT_FAILED", ErrorCategory.CONFLICT)
    assert e.message == "1 contract rule failed on sales.orders: 1:unique (2 violations)"
    (v,) = res.report["verdicts"]
    assert (v["passed"], v["violations"]) == (False, 2)  # ids 0 and 1, both in the old rows
    assert {k: res.report[k] for k in ("table", "version", "dry_run", "mode")} == {
        "table": "sales.orders",
        "version": 1,  # unchanged: nothing was written
        "dry_run": False,
        "mode": "append",
    }
    assert (res.metrics["rules"], res.metrics["failed"]) == (1, 1)
    assert (shown(t)["version"], shown(t)["rows"]) == (1, 4)
    assert not lock_file(t).exists()  # released and removed


def test_warn_rule_writes_with_warning(t):
    ok(contract(t, rules=[{"type": "not_null", "column": "amt", "level": "warn"}]))
    res = ok(write(t, "sales.orders", orders(2)))  # one null amt in the old rows, one in the new
    (w,) = res.warnings
    assert w.code == "CONTRACT_WARNING" and "1:not_null (2 violations)" in w.message
    assert w.hint and "verdicts" in w.hint
    assert res.report["version"] == 1 and res.report["rows"] == 2
    (v,) = res.report["verdicts"]
    assert (v["passed"], v["level"], len(v["sample"])) == (False, "warn", 2)
    assert (res.metrics["failed"], res.metrics["warned"]) == (0, 1)
    assert shown(t)["version"] == 1


def test_overwrite_checks_new_only(t):
    ok(write(t, "sales.orders", orders(2)))  # duplicates in the rows the overwrite replaces
    ok(contract(t, rules=UNIQUE))
    res = ok(write(t, "sales.orders", with_ids(0, 1), mode="overwrite"))
    assert res.report["verdicts"][0]["passed"] is True and res.report["version"] == 2
    bad = write(t, "sales.orders", with_ids(3, 3), mode="overwrite")
    assert error(bad).code == "CONTRACT_FAILED"
    assert (bad.report["version"], bad.report["mode"]) == (2, "overwrite")
    assert bad.report["verdicts"][0]["violations"] == 1
    assert sorted(ok(read(t, "sales.orders")).value.column("id").to_pylist()) == [0, 1]


def test_dry_run_reports_without_writing(t):
    ok(contract(t, rules=UNIQUE))
    good = ok(write(t, "sales.orders", with_ids(7, 8), dry_run=True))
    assert own(good.report) == {
        "table": "sales.orders",
        "version": 1,  # the version a write would make
        "rows": 2,
        "mode": "append",
        "created": False,
        "dry_run": True,
        "verdicts": [
            {
                "rule": "1:unique",
                "type": "unique",
                "name": None,
                "level": "error",
                "passed": True,
                "violations": 0,
                "sample": [],
            }
        ],
    }
    assert not good.artifacts  # wrote nothing, touched nothing
    bad = write(t, "sales.orders", with_ids(0, 9), dry_run=True)
    assert error(bad).code == "CONTRACT_FAILED"
    assert (bad.report["dry_run"], bad.report["version"]) == (True, 0)
    assert bad.report["verdicts"][0]["sample"] == [{"id": 0, "duplicates": 2}]
    assert shown(t)["version"] == 0
    # a dry run takes no lock: its plan has only a read path into the lake
    assert not lock_file(t).exists()
    other = error(write(t, "sales.orders", pa.table({"code": ["a"]}), dry_run=True))
    assert other.code == "SCHEMA_MISMATCH"  # the schema is checked before the contract


def test_contract_checked_in_runtime_with_rules_from_main(t, monkeypatch):
    from debox_dataset import contracts
    from debox_dataset.types.duckdb import engine

    ok(contract(t, rules=UNIQUE))
    asked, checked = [], []
    real_rules, real_check = contracts.ContractRules.on_handle, engine.contract

    def answering(self, request):
        asked.append(type(self.context.tenant).__name__)
        return real_rules(self, request)

    def checking(found, new, rules, targets, **kwargs):
        checked.append(rules)
        return real_check(found, new, rules, targets, **kwargs)

    monkeypatch.setattr(contracts.ContractRules, "on_handle", answering)
    monkeypatch.setattr(engine, "contract", checking)
    res = write(t, "sales.orders", with_ids(1))
    assert error(res).code == "CONTRACT_FAILED"
    # main answered once, while planning; the runtime got the rules from its ticket
    assert asked == ["TenantContext"]
    assert checked == [[{"type": "unique", "columns": ["id"], "level": "error"}]]
    got = explain(t, "dataset.write", table="sales.orders")
    assert "dataset.contract_rules" in got["reads"]


def test_contract_failed_message_has_no_values(t):
    ok(write(t, "sales.orders", orders(1, note=SENTINEL)))  # version 1: id 0 again
    rules = [
        {"type": "accepted_values", "column": "note", "values": ["x"], "name": "notes"},
        *UNIQUE,
        {"type": "row_count", "max": 2},
    ]
    ok(contract(t, rules=rules))
    res = write(t, "sales.orders", orders(1, note=SENTINEL))
    e = error(res)
    assert e.message == (
        "3 contract rules failed on sales.orders: notes (2 violations); "
        "2:unique (1 violations); 3:row_count (4 rows, max 2)"
    )
    assert SENTINEL not in e.message + e.hint
    assert "verdicts" in e.hint and "debox dataset check sales.orders" in e.hint
    assert "--rules-scope" in e.hint and "Nothing was written" in e.hint
    # the FAILED report keeps every verdict and their samples
    verdicts = res.report["verdicts"]
    assert [v["passed"] for v in verdicts] == [False, False, False]
    assert {r["note"] for r in verdicts[0]["sample"]} == {SENTINEL}
    stored = t.dispatch("runs.list", operation="dataset.write")
    assert SENTINEL not in stored.to_json()  # run history keeps no row values


def test_contract_failed_classification_is_lake_level(t):
    ok(t.dispatch("storage.mark", scope="work/sales", classification="confidential"))
    ok(contract(t, rules=UNIQUE))
    res = write(t, "sales.orders", with_ids(0))
    assert error(res).code == "CONTRACT_FAILED" and res.classification == "confidential"
    passed = ok(write(t, "sales.orders", with_ids(5)))  # its verdicts' samples are rows too
    assert passed.classification == "confidential"


def test_relationship_contract_checks_target_and_counts_its_level(t):
    ok(t.dispatch("storage.create", scope="work/hr", kind="lake", classification="restricted"))
    people = pa.table({"id": pa.array([0, 1, 2], pa.int64())})
    ok(write(t, "hr.people", people, allow_classification="restricted"))
    rel = {"type": "relationship", "column": "id", "to": "hr.people", "to_column": "id"}
    ok(contract(t, rules=[rel]))
    planned = explain(t, "dataset.write", table="sales.orders")
    assert planned["scopes"] == ["work/hr", "work/sales"]  # the target's read path is planned
    good = ok(write(t, "sales.orders", with_ids(2)))
    assert good.classification == "restricted"  # the target's level counts
    bad = write(t, "sales.orders", with_ids(2, 5))
    e = error(bad)
    assert e.code == "CONTRACT_FAILED" and "1:relationship (1 violations)" in e.message
    assert bad.classification == "restricted"
    assert [row["id"] for row in bad.report["verdicts"][0]["sample"]] == [5]
    # a target that goes later is refused while planning, every write until it is back
    ok(t.dispatch("dataset.drop", table="hr.people"))
    e = error(write(t, "sales.orders", with_ids(3)))
    assert e.code == "TABLE_NOT_FOUND" and "names hr.people" in e.message
    assert shown(t)["version"] == 1


def test_a_relationship_to_the_table_itself_reads_it_after_the_write(s):
    tree = pa.table({"id": pa.array([1], pa.int64()), "parent": pa.array([None], pa.int64())})
    ok(write(s, "sales.tree", tree))
    rel = {"type": "relationship", "column": "parent", "to": "sales.tree", "to_column": "id"}
    ok(contract(s, "sales.tree", rules=[rel]))
    # 3's parent is 2, which this write adds: the table after the write has it
    more = pa.table({"id": pa.array([2, 3], pa.int64()), "parent": pa.array([1, 2], pa.int64())})
    ok(write(s, "sales.tree", more))
    orphan = pa.table({"id": pa.array([4], pa.int64()), "parent": pa.array([9], pa.int64())})
    assert error(write(s, "sales.tree", orphan)).code == "CONTRACT_FAILED"


def test_no_contract_opens_no_duckdb(t, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("a write without a contract reached this")

    monkeypatch.setattr(handlers, "duckdb_engine", forbidden)
    monkeypatch.setattr(tables, "write_lock", forbidden)
    monkeypatch.setattr(tables, "staged", forbidden)
    res = ok(write(t, "sales.orders", orders(2)))
    assert own(res.report) == {
        "table": "sales.orders",
        "version": 1,
        "rows": 2,
        "mode": "append",
        "created": False,
        "dry_run": False,
    }
    assert res.classification is None and set(res.metrics) == {"rows", "batches"}
    ok(write(t, "sales.orders", orders(2), dry_run=True))
    ok(contract(t, rules=[{"type": "row_count", "min": 1}]))
    with_contract = write(t, "sales.orders", orders(2))
    assert with_contract.status is Status.FAILED  # the patched entry points are the ones used


def test_a_rule_that_fails_to_run_writes_nothing_and_releases_the_lock(t):
    ok(contract(t, rules=[{"type": "not_null", "column": "nte"}]))  # not a column
    e = error(write(t, "sales.orders", orders(2)))
    assert e.code == "INVALID_RULES" and "note" in e.hint + e.message  # a close name
    assert shown(t)["version"] == 0 and not lock_file(t).exists()
    ok(contract(t, rules=[NOT_NULL]))
    assert ok(write(t, "sales.orders", orders(2))).report["version"] == 1  # the lock is free
    e = error(write(t, "sales.orders", pa.table({"code": ["a"]})))
    assert e.code == "SCHEMA_MISMATCH" and not lock_file(t).exists()


def test_a_contract_rule_that_cannot_run_says_it_is_the_tables_contract(t):
    """A rule of the contract that cannot run on the table (a column it does not have) is
    the contract's to fix: a write and a check of the contract say so, and keep the
    engine's close names. Rules given to check directly are the caller's: not wrapped."""
    bad = {"type": "not_null", "column": "nte", "name": "note_set"}
    ok(contract(t, rules=[*UNIQUE, bad]))
    for res in (
        write(t, "sales.orders", with_ids(5)),
        t.dispatch("dataset.check", table="sales.orders"),
    ):
        e = error(res)
        assert (e.code, e.category) == ("INVALID_RULES", ErrorCategory.INVALID_INPUT)
        assert e.message.startswith("rule note_set of sales.orders's contract: Binder Error")
        assert "debox dataset contract sales.orders --rules-scope SCOPE" in e.hint
        assert "debox dataset check sales.orders --rules" in e.hint
        assert "Did you mean note" in e.hint  # the engine's own hint is kept
    e = error(t.dispatch("dataset.check", table="sales.orders", rules=[bad]))
    assert e.code == "INVALID_RULES" and e.message.startswith("note_set: Binder Error")
    assert "contract" not in e.message + e.hint
    assert shown(t)["version"] == 0


def test_two_writers_serialised_by_the_table_lock(t, monkeypatch):
    """A table with a contract takes one write at a time: from the check to the commit, the
    writer holds an OS lock on `<table>/_debox_write.lock`. Another writer waits for it, up to
    `tables.LOCK_WAIT_S`, then is refused with TABLE_BUSY."""
    ok(contract(t, rules=UNIQUE))
    path = lock_file(t)
    monkeypatch.setattr(tables, "LOCK_WAIT_S", 0.2)
    held = locks.try_lock(path)  # a second handle: another writer, mid-write
    try:
        e = error(write(t, "sales.orders", with_ids(5)))
        assert (e.code, e.category) == ("TABLE_BUSY", ErrorCategory.CONFLICT)
        assert "sales.orders" in e.message and e.hint
    finally:
        locks.unlock(held)
    assert shown(t)["version"] == 0
    monkeypatch.setattr(tables, "LOCK_WAIT_S", 30.0)
    held = locks.try_lock(path)
    releases = threading.Timer(0.3, locks.unlock, args=(held,))
    releases.start()
    try:
        res = ok(write(t, "sales.orders", with_ids(5)))  # waits until the other one is done
    finally:
        releases.join()
    assert res.report["version"] == 1 and not path.exists()


def test_the_schema_is_checked_again_only_when_the_table_changed_meanwhile(t, monkeypatch):
    """A contract write checks the schema before it stages a row and waits for the lock.
    Under the lock it checks again only if the table changed in between: here another
    writer replaces its columns, so the write is refused instead of making a mixed table."""
    import deltalake

    ok(contract(t, rules=UNIQUE))
    checks = []
    real_check = tables.check_schema

    def counted(*args, **kwargs):
        checks.append(args[2])
        return real_check(*args, **kwargs)

    monkeypatch.setattr(tables, "check_schema", counted)
    ok(write(t, "sales.orders", with_ids(5)))
    assert len(checks) == 1  # the table was as the first check saw it

    real_lock = tables.write_lock

    @contextlib.contextmanager
    def replaced_then_locked(found):
        other = pa.table({"code": ["a"]})
        deltalake.write_deltalake(str(found.path), other, mode="overwrite", schema_mode="overwrite")
        with real_lock(found):
            yield

    checks.clear()
    monkeypatch.setattr(tables, "write_lock", replaced_then_locked)
    e = error(write(t, "sales.orders", with_ids(6)))
    assert e.code == "SCHEMA_MISMATCH" and len(checks) == 2
    assert shown(t)["version"] == 2  # the other writer's, and nothing of this write


NS = 1_765_022_400_000_000_000  # 2025-12-06 12:00 UTC, in nanoseconds


def test_a_contract_checks_the_rows_as_the_table_will_keep_them(t):
    """Two ns timestamps in one microsecond are one value once Delta keeps them: the rows are
    staged through the write's own cast, so a unique rule sees the duplicates the table would
    hold. The write's cast then has nothing left to cut, and TIMESTAMP_TRUNCATED is given
    once. (A reader's spooled rows: plugins/files/tests/test_read.py.)"""

    def given(*values: int) -> pa.Table:
        return pa.table({"at": pa.array(values, pa.timestamp("ns"))})

    ok(write(t, "sales.u", given(NS)))
    ok(contract(t, "sales.u", rules=[{"type": "unique", "columns": ["at"]}]))
    for dry_run in (True, False):
        res = write(t, "sales.u", given(NS + 1_001, NS + 1_002), dry_run=dry_run)
        assert error(res).code == "CONTRACT_FAILED"
        assert [v["passed"] for v in res.report["verdicts"]] == [False]
    assert (shown(t, "sales.u")["version"], shown(t, "sales.u")["rows"]) == (0, 1)
    for dry_run in (True, False):
        res = ok(write(t, "sales.u", given(NS + 1_001, NS + 2_002), dry_run=dry_run))
        cut = [w.message for w in res.warnings if w.code == "TIMESTAMP_TRUNCATED"]
        assert cut == [
            "sales.u keeps timestamps to the microsecond, so the sub-microsecond part was cut "
            "from 2 values of at"
        ]
    back = ok(read(t, "sales.u")).value.column("at").cast(pa.int64()).to_pylist()
    assert sorted(back) == [NS // 1000, NS // 1000 + 1, NS // 1000 + 2]


def test_a_table_dropped_while_its_write_runs_is_table_gone(t, monkeypatch):
    """POSIX lets a drop move a table's folder while a write holds the lock file in it; the
    write would then make a new version-0 table, with no contract, where the table was.
    Right before it commits, the write checks that the table is still there: TABLE_GONE,
    and nothing is written."""
    from debox_dataset.types.duckdb import engine

    ok(contract(t, rules=UNIQUE))
    log = lake_folder(t) / "orders" / "_delta_log"
    away = log.with_name("_delta_log.away")
    real = engine.contract

    def contract_then_dropped(*args, **kwargs):
        got = real(*args, **kwargs)
        log.rename(away)  # the table is gone from where the write found it
        return got

    with monkeypatch.context() as m:
        m.setattr(engine, "contract", contract_then_dropped)
        e = error(write(t, "sales.orders", with_ids(5)))
    assert (e.code, e.category) == ("TABLE_GONE", ErrorCategory.CONFLICT)
    assert "sales.orders" in e.message and "debox dataset restore" in e.hint
    assert not log.exists()  # no new table made in its place
    assert not lock_file(t).exists()
    away.rename(log)
    assert shown(t)["version"] == 0  # nothing was written
    assert ok(write(t, "sales.orders", with_ids(5))).report["version"] == 1


def test_a_lock_that_cannot_be_taken_is_table_lock_failed(t, monkeypatch):
    ok(contract(t, rules=UNIQUE))

    def refused(path):
        raise PermissionError(f"{path} is not yours")

    monkeypatch.setattr(tables.locks, "try_lock", refused)
    e = error(write(t, "sales.orders", with_ids(5)))
    assert (e.code, e.category) == ("TABLE_LOCK_FAILED", ErrorCategory.RESOURCE)
    assert e.message == "the write lock of sales.orders could not be taken (PermissionError)"
    assert "debox storage show work/sales" in e.hint  # the lake's own scope
    assert shown(t)["version"] == 0


@dataclass(frozen=True, kw_only=True)
class PourParams(Params):
    table: str = field(metadata={"help": "The lake table to write."})
    dry_run: bool = field(default=False, metadata={"help": "Write nothing."})
    real_child: bool = field(
        default=False, metadata={"help": "A dry run whose child write is not one (a bug)."}
    )
    fail: bool = field(default=False, metadata={"help": "Break the stream after a batch."})
    mismatch: bool = field(default=False, metadata={"help": "Rows of other columns."})


def _child_dry_run(p: PourParams) -> bool:
    return p.dry_run and not p.real_child


PULLED: list[int] = []  # the batches the producer gave, across the runtime's call
WATCHED: list[Path] = []  # lock files the producer looks at as it gives each batch
LOCKED: list[bool] = []  # whether any of them existed then


class Pour(Handler):
    """Write two batches of three rows to a lake table as a reader, from the runtime."""

    name = "pourer.pour"
    module = "pourer"
    params_cls = PourParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.child("dataset.write", table=params.table, dry_run=_child_dry_run(params))

    def on_handle(self, request: Request) -> Outcome:
        def rows(start: int) -> pa.RecordBatch:
            if request.params.mismatch:
                return pa.record_batch({"code": [str(start)]})
            return with_ids(start, start + 1, start + 2).to_batches()[0]

        def batches() -> Iterator[pa.RecordBatch]:
            for start in (10, 13):
                PULLED.append(start)
                LOCKED.append(any(path.exists() for path in WATCHED))
                yield rows(start)
                if request.params.fail:
                    raise ValueError(f"the source broke at {SENTINEL}")

        reader = pa.RecordBatchReader.from_batches(rows(0).schema, batches())
        p = request.params
        dry_run = _child_dry_run(p)
        res = self.context.dispatch("dataset.write", value=reader, table=p.table, dry_run=dry_run)
        return Outcome(report=dict(res.report), metrics=dict(res.metrics))


POURER = ModuleSpec("pourer", ModuleConfig, (Pour,))


def test_reader_value_is_staged_once_and_written():
    with inline_session(modules=(debox_dataset.MODULE, POURER)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.orders", orders(2)))
        # the contract sees every row: 2 old and 6 new, all unique
        ok(contract(s, rules=[*UNIQUE, {"type": "row_count", "min": 8, "max": 8}]))
        PULLED.clear()
        dry = ok(s.dispatch("pourer.pour", table="sales.orders", dry_run=True)).report
        assert (dry["rows"], dry["version"]) == (6, 1) and PULLED == [10, 13]
        PULLED.clear()
        res = ok(s.dispatch("pourer.pour", table="sales.orders"))
        assert PULLED == [10, 13]  # the reader was read once: staged, then read twice from disk
        assert (res.report["rows"], res.report["version"]) == (6, 1)
        assert all(v["passed"] for v in res.report["verdicts"])
        ids = ok(read(s, "sales.orders")).value.column("id").to_pylist()
        assert sorted(ids) == [0, 1, *range(10, 16)]
        again = s.dispatch("pourer.pour", table="sales.orders")  # duplicates now
        assert error(again).code == "CONTRACT_FAILED"
        assert ok(s.dispatch("dataset.show", table="sales.orders")).report["version"] == 1


def test_a_reader_is_staged_before_the_table_lock_is_taken():
    """Staging reads only the producer, so it comes first: a slow source does not hold the
    table's lock while it is read. The lock covers the schema check, the contract and the
    write."""
    with inline_session(modules=(debox_dataset.MODULE, POURER)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.orders", orders(2)))
        ok(contract(s, rules=UNIQUE))
        WATCHED[:] = [lock_file(s)]
        LOCKED.clear()
        try:
            res = ok(s.dispatch("pourer.pour", table="sales.orders"))
        finally:
            WATCHED.clear()
        assert LOCKED == [False, False] and res.report["version"] == 1
        assert not lock_file(s).exists()


def test_a_reader_of_other_columns_is_refused_before_it_is_read():
    """A reader's columns are known before a row is read: one the table cannot take is
    SCHEMA_MISMATCH at once, before staging spools the whole source (and before the lock)."""
    with inline_session(modules=(debox_dataset.MODULE, POURER)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.orders", orders(2)))
        ok(contract(s, rules=UNIQUE))
        for dry_run in (False, True):
            PULLED.clear()
            res = s.dispatch("pourer.pour", table="sales.orders", mismatch=True, dry_run=dry_run)
            e = error(res)
            assert e.code == "SCHEMA_MISMATCH" and "code" in e.message
            assert PULLED == []  # not one batch read
        assert shown(s)["version"] == 0 and not lock_file(s).exists()
        temp = s.dispatcher._context_for("dataset").tenant.temp
        assert not list(temp.rglob("stage-*"))


def test_a_producer_failing_while_staged_writes_nothing_and_leaves_nothing():
    with inline_session(modules=(debox_dataset.MODULE, POURER)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.orders", orders(2)))
        ok(contract(s, rules=UNIQUE))
        WATCHED[:] = [lock_file(s)]
        LOCKED.clear()
        try:
            e = error(s.dispatch("pourer.pour", table="sales.orders", fail=True))
        finally:
            WATCHED.clear()
        assert (e.code, e.category) == ("VALUE_STREAM_FAILED", ErrorCategory.INVALID_INPUT)
        assert SENTINEL not in e.message + e.hint and "ValueError" in e.message
        assert LOCKED == [False] and not lock_file(s).exists()  # never taken
        assert shown(s)["version"] == 0
        temp = s.dispatcher._context_for("dataset").tenant.temp  # every call's temp is in it
        assert not list(temp.rglob("stage-*"))
        stored = s.dispatch("runs.list", all=True)
        assert SENTINEL not in stored.to_json()


def test_fetch_all_to_refused_by_contract_names_rules(t):
    ok(write(t, "sales.raw", orders(2)))  # ids 0 and 1, which sales.orders has too
    ok(contract(t, rules=UNIQUE))
    res = t.dispatch("dataset.fetch_all", table="sales.raw", to="sales.orders")
    e = error(res)
    assert (e.code, e.category) == ("CONTRACT_FAILED", ErrorCategory.CONFLICT)
    assert e.message == "1 contract rule failed on sales.orders: 1:unique (2 violations)"
    # the hint's `verdicts` are in the call's report: the write's, under `written`
    assert "`verdicts`" in e.hint
    (verdict,) = res.report["written"]["verdicts"]
    assert sorted(row["id"] for row in verdict["sample"]) == [0, 1]
    assert res.report["table"] == "sales.raw" and res.classification == "internal"
    assert shown(t)["version"] == 0
    ok(t.dispatch("dataset.fetch_all", table="sales.raw", to="sales.copy"))  # no contract


# -- a dry run's child write (C7) ------------------------------------------------------------


def test_dry_run_parent_child_write_refused_at_plan_time():
    with inline_session(modules=(debox_dataset.MODULE, POURER)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.orders", orders(2)))
        PULLED.clear()
        for table in ("sales.orders", "sales.new"):
            res = s.dispatch("pourer.pour", table=table, dry_run=True, real_child=True)
            e = error(res)
            assert (e.code, e.category) == ("DRY_RUN_CHILD_WRITES", ErrorCategory.INVALID_INPUT)
            assert table in e.message and "pass dry_run=True to dataset.write" in e.hint
        assert PULLED == []  # refused while planning: the runtime never ran the parent
        assert shown(s)["version"] == 0 and not (lake_folder(s) / "new").exists()
        # explaining the call says what running it would: the same refusal
        got = s.dispatch(
            "runtimes.explain",
            operation="pourer.pour",
            params={"table": "sales.orders", "dry_run": True, "real_child": True},
        )
        assert error(got).code == "DRY_RUN_CHILD_WRITES"
        # the parent's dry run passed on to its child write: allowed, nothing written
        dry = ok(s.dispatch("pourer.pour", table="sales.orders", dry_run=True)).report
        assert (dry["dry_run"], dry["version"]) == (True, 1) and shown(s)["version"] == 0


def test_top_level_write_and_explain_unaffected(s):
    for dry_run in (False, True):  # a top-level call's planner is a dry run only if it is
        got = explain(s, "dataset.write", table="sales.orders", dry_run=dry_run)
        assert got["writes"] == ([] if dry_run else ["artifacts.register"])
    dry = ok(write(s, "sales.orders", orders(2), dry_run=True)).report
    assert (dry["dry_run"], dry["version"]) == (True, 0)
    assert not (lake_folder(s) / "orders").exists()
    res = ok(write(s, "sales.orders", orders(2)))
    assert (res.report["version"], res.report["created"]) == (0, True)
    assert explain(s, "dataset.write", table="sales.orders")["writes"] == []  # registered
    ok(write(s, "sales.orders", orders(2), dry_run=True))
    assert shown(s)["version"] == 0
