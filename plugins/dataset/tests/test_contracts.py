"""Notes and contracts of lake tables, through the Dispatcher: annotate, contract, show, drop
and restore, check with no rules, and the contract every write keeps."""

from __future__ import annotations

import pytest
from plugins.dataset.tests.dataset_helpers import (
    artifact_ids,
    error,
    lake_folder,
    ok,
    orders,
    write,
)

from debox.contracts import Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import TenantContext
from debox_dataset.catalog import DatasetCatalog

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


def test_a_new_table_of_a_dropped_ones_name_warns_when_it_replaces_its_entry(t):
    ok(contract(t, rules=UNIQUE))
    tid = ok(t.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    ok(write(t, "sales.orders", orders(1)))
    assert ok(annotate(t, note="")).warnings == ()  # clearing replaces nothing
    res = ok(annotate(t, note="the new one"))
    (w,) = res.warnings
    assert w.code == "DROPPED_ENTRY_REPLACED" and tid in w.message and tid in w.hint
    assert ok(contract(t, rules=[NOT_NULL])).warnings == ()  # now its own entry
    assert [r["type"] for r in contract_rules(t)] == ["not_null"]


def test_contract_survives_alias_change(t):
    ok(annotate(t, note="The web shop's orders."))
    ok(contract(t, rules=UNIQUE))
    ok(t.dispatch("storage.mark", scope="work/sales", alias="shop"))
    moved = shown(t, "shop.orders")
    assert moved["note"] == "The web shop's orders." and moved["contract"]["count"] == 1
    assert len(contract_rules(t, "shop.orders")) == 1
    ok(t.dispatch("storage.rename", scope="work/sales", new="store"))
    assert len(contract_rules(t, "shop.orders")) == 1
    # a new lake that takes the old alias starts with nothing
    ok(t.dispatch("storage.create", scope="work/sales", kind="lake", alias="sales"))
    ok(write(t, "sales.orders", orders(1)))
    assert (shown(t)["note"], contract_rules(t)) == (None, [])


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
