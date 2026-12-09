"""The dataset plugin's operations, through the Dispatcher: write, read, show and history."""

from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa
import pytest
from plugins.dataset.tests.dataset_helpers import (
    artifact_ids,
    error,
    lake_folder,
    lake_table_artifacts,
    ok,
    orders,
    own,
    read,
    write,
)

import debox_dataset
from debox.contracts import Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.dispatch import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Planner, Request
from debox.testing import inline_session
from debox_dataset import handlers, refs
from debox_dataset.configs import DatasetConfig

SENTINEL = "ROW-SENTINEL-91c2"


@pytest.fixture
def plan_only(monkeypatch):
    """Call it to make reaching the runtime fail the call (UNEXPECTED_ERROR): a refusal
    seen after that came from plan(), before any runtime ran."""

    def ran(*args, **kwargs):
        raise AssertionError("the call reached the runtime")

    def forbid() -> None:
        for cls in (handlers.Write, handlers.Show, handlers.History):
            monkeypatch.setattr(cls, "on_handle", ran)
        monkeypatch.setattr(handlers.Rows, "batches", ran)  # the three fetch verbs

    return forbid


def test_the_plugin_registers_runtime_operations_with_whole_sentences_of_help():
    d = Dispatcher(None, {}, NullRunStore())
    d.register(debox_dataset.MODULE)
    ops = {o.name: o for o in d.operations()}
    # folders, artifacts and the catalog, and the doctor that checks them; the rules file
    # `check` plans, a contract's rules a write plans and the entry `show` plans (hidden,
    # child-only)
    in_main = {
        "dataset.tables",
        "dataset.drop",
        "dataset.restore",
        "dataset.doctor",
        "dataset.read_rules",
        "dataset.annotate",
        "dataset.contract",
        "dataset.contract_rules",
        "dataset.entry",
    }
    assert set(ops) == {
        "dataset.write",
        "dataset.show",
        "dataset.history",
        "dataset.profile",
        "dataset.check",
        "dataset.reconcile",
        "dataset.fetch_one",
        "dataset.fetch_many",
        "dataset.fetch_all",
        "dataset.inspect_tables",
        *in_main,
    }
    assert {n for n, o in ops.items() if o.runs_in == "main"} == in_main
    assert [n for n, o in ops.items() if not o.help.endswith(".")] == []
    tiers = {n: o.safety_tier for n, o in ops.items() if o.safety_tier != "S0"}
    assert tiers == {
        "dataset.write": "S1",
        "dataset.drop": "S1",
        "dataset.restore": "S1",
        "dataset.annotate": "S1",
        "dataset.contract": "S1",
    }
    spec = debox_dataset.MODULE
    assert (spec.owns_scope, spec.artifact_types, spec.config_cls) == (
        False,
        ("lake_table",),
        DatasetConfig,
    )


def test_write_then_read_exact_types(s):
    out = ok(write(s, "sales.orders", orders()))
    assert own(out.report) == {
        "table": "sales.orders",
        "version": 0,
        "rows": 2,
        "mode": "append",
        "created": True,
        "dry_run": False,
    }
    back = ok(read(s, "sales.orders"))
    assert back.value.equals(orders())
    assert back.metrics["rows"] == 2 and back.report["version"] == 0
    assert back.classification == "internal"  # the lake's level


def test_zero_row_table_keeps_schema(s):
    assert ok(write(s, "sales.empty", orders(0))).report["rows"] == 0
    back = ok(read(s, "sales.empty")).value
    assert back.num_rows == 0 and back.schema.equals(orders(0).schema)
    assert ok(s.dispatch("dataset.fetch_one", table="sales.empty")).value.num_rows == 0


def test_write_append_overwrite_versions(s):
    ok(write(s, "sales.orders", orders()))
    assert ok(write(s, "sales.orders", orders())).report["version"] == 1
    assert ok(read(s, "sales.orders")).value.num_rows == 4
    out = ok(write(s, "sales.orders", orders(1), mode="overwrite"))
    assert (out.report["version"], out.report["mode"], out.report["created"]) == (
        2,
        "overwrite",
        False,
    )
    assert ok(read(s, "sales.orders")).value.num_rows == 1
    assert ok(read(s, "sales.orders@0")).value.num_rows == 2


def test_fetch_all_table_version(s):
    ok(write(s, "sales.orders", orders(2)))
    ok(write(s, "sales.orders", orders(3)))
    old = ok(read(s, "sales.orders@0"))
    assert old.value.num_rows == 2 and dict(old.report) == {"table": "sales.orders", "version": 0}
    assert ok(s.dispatch("dataset.fetch_one", table="sales.orders@1")).value.num_rows == 1
    cur = ok(s.dispatch("dataset.fetch_many", table="sales.orders@1", size=2))
    assert cur.value.num_rows == 2 and cur.report["done"] is False
    closed = s.dispatcher.close_cursor(cur.run_id)
    assert closed.status is Status.SUCCESS and closed.classification == "internal"
    assert ok(s.dispatch("dataset.show", table="sales.orders@0")).report["rows"] == 2
    e = error(read(s, "sales.orders@7"))
    assert (e.code, e.category) == ("TABLE_VERSION_NOT_FOUND", ErrorCategory.NOT_FOUND)
    assert "newest is 1" in e.message and "sales.orders@1" in e.hint
    assert "debox dataset history sales.orders" in e.hint


def test_a_version_must_fit_a_signed_64_bit_integer(s):
    ok(write(s, "sales.orders", orders()))
    for big in ("9223372036854775808", "99999999999999999999", "9" * 5000):
        e = error(read(s, f"sales.orders@{big}"))
        assert (e.code, e.category) == ("TABLE_VERSION_INVALID", ErrorCategory.INVALID_INPUT)
        assert "9223372036854775807" in e.message and big not in e.message
    assert refs.parse_table("sales.orders@" + "0" * 5000 + "1").version == 1


def test_the_largest_version_is_compared_with_the_newest_before_it_is_loaded(s):
    ok(write(s, "sales.orders", orders()))
    e = error(read(s, "sales.orders@9223372036854775807"))  # deltalake would take ages
    assert e.code == "TABLE_VERSION_NOT_FOUND" and "newest is 0" in e.message


def test_a_version_whose_log_entry_is_gone(s):
    import deltalake

    for n in (1, 2, 3):
        ok(write(s, "sales.orders", orders(n)))
    folder = lake_folder(s) / "orders"
    deltalake.DeltaTable(str(folder)).create_checkpoint()  # the newest no longer needs 0
    (folder / "_delta_log" / "00000000000000000000.json").unlink()
    e = error(read(s, "sales.orders@0"))
    assert (e.code, e.category) == ("TABLE_VERSION_NOT_FOUND", ErrorCategory.NOT_FOUND)
    assert "log entry is gone" in e.message
    assert ok(read(s, "sales.orders")).value.num_rows == 6


def test_table_version_invalid(s):
    ok(write(s, "sales.orders", orders()))
    for res in (
        read(s, "sales.orders@abc"),
        s.dispatch("dataset.show", table="sales.orders@"),
        write(s, "sales.orders@1", orders()),
        s.dispatch("dataset.history", table="sales.orders@0"),
    ):
        e = error(res)
        assert e.code == "TABLE_VERSION_INVALID", e
    assert "leave out @1" in error(write(s, "sales.orders@1", orders())).hint
    assert ok(read(s, "sales.orders")).value.num_rows == 2  # nothing written


def test_a_write_reports_its_own_version_when_another_writer_commits_right_after(s, monkeypatch):
    import deltalake

    ok(write(s, "sales.orders", orders()))
    folder = str(lake_folder(s) / "orders")
    real = deltalake.write_deltalake

    def and_then_another_writer(*args, **kwargs):
        real(*args, **kwargs)
        real(folder, orders(1), mode="append")  # someone else's commit, version 2

    monkeypatch.setattr(deltalake, "write_deltalake", and_then_another_writer)
    out = ok(write(s, "sales.orders", orders()))
    assert out.report["version"] == 1
    versions = ok(s.dispatch("dataset.history", table="sales.orders")).report["versions"]
    assert {v["version"]: v["run_id"] for v in versions}[1] == out.run_id


def test_overwrite_replaces_columns(s):
    ok(write(s, "sales.orders", orders()))
    new = pa.table({"x": pa.array([1, 2, 3], pa.int32())})
    out = ok(write(s, "sales.orders", new, mode="overwrite"))
    assert out.report["version"] == 1
    assert ok(read(s, "sales.orders")).value.equals(new)
    old = ok(read(s, "sales.orders@0")).value
    assert "amt" in old.column_names and old.num_rows == 2


def test_schema_mismatch_hint(s):
    ok(write(s, "sales.orders", orders()))
    other = pa.table({"id": pa.array([1], pa.int64()), "extra": ["y"]})
    for res in (write(s, "sales.orders", other), write(s, "sales.orders", other, dry_run=True)):
        e = error(res)
        assert (e.code, e.category) == ("SCHEMA_MISMATCH", ErrorCategory.INVALID_INPUT)
        assert "--mode overwrite" in e.hint and "debox dataset show sales.orders" in e.hint
        assert "extra" in e.message and "amt" in e.message  # which columns differ
    assert ok(s.dispatch("dataset.show", table="sales.orders")).report["version"] == 0


def test_history_has_run_id(s):
    first = ok(write(s, "sales.orders", orders()))
    second = ok(write(s, "sales.orders", orders(3), mode="overwrite"))
    out = ok(s.dispatch("dataset.history", table="sales.orders"))
    versions = out.report["versions"]
    assert [v["version"] for v in versions] == [1, 0]
    assert [v["run_id"] for v in versions] == [second.run_id, first.run_id]
    assert [v["rows"] for v in versions] == [3, 2]
    assert {v["operation"] for v in versions} == {"WRITE"}
    assert all(set(v) == {"version", "at", "operation", "rows", "run_id"} for v in versions)
    assert dt.datetime.fromisoformat(versions[0]["at"]).tzinfo is not None
    assert [v["version"] for v in ok(s.dispatch(
        "dataset.history", table="sales.orders", limit=1
    )).report["versions"]] == [1]  # fmt: skip
    e = error(s.dispatch("dataset.history", table="sales.orders", limit=0))
    assert e.code == "INVALID_PARAMS"


def test_show_reports_the_table_the_lake_level_and_the_artifact(s):
    ok(write(s, "sales.orders", orders(3)))
    (artifact,) = s.dispatch("artifacts.find", type="lake_table").report["artifacts"]
    ok(s.dispatch("storage.mark", scope="work/sales", classification="confidential"))
    report = dict(ok(s.dispatch("dataset.show", table="sales.orders")).report)
    assert report.pop("bytes") > 0
    assert report == {
        "table": "sales.orders",
        "lake": "sales",
        "scope": "work/sales",
        "version": 0,
        "rows": 3,
        "files": 1,
        "columns": [
            {"name": "id", "type": "int64"},
            {"name": "amt", "type": "decimal128(18, 2)"},
            {"name": "ts", "type": "timestamp[us, tz=UTC]"},
            {"name": "note", "type": "string"},
        ],
        "level": "confidential",
        "artifact_id": artifact["id"],
        "note": None,  # annotate and contract set them (test_contracts.py)
        "contract": {"count": 0, "rules": []},
    }
    assert ok(read(s, "sales.orders")).classification == "confidential"


def test_a_public_lake_needs_allow_classification_for_internal_rows(s):
    ok(s.dispatch("storage.mark", scope="work/sales", classification="public"))
    e = error(write(s, "sales.orders", orders()))
    assert (e.code, e.category) == ("CLASSIFICATION_BLOCKED", ErrorCategory.PERMISSION)
    assert "--allow-classification internal" in e.hint
    assert lake_table_artifacts(s) == [] and not (lake_folder(s) / "orders").exists()
    out = ok(write(s, "sales.orders", orders(), allow_classification="internal"))
    assert out.report["classification_override"] == {
        "value": "internal",
        "scope": "public",
        "allowed": "internal",
    }


def test_a_write_above_the_lakes_level_is_refused_while_planning(s, plan_only):
    """Write.plan has the lake's level and the rows' (internal for a top-level value), so a
    write into a public lake stops before a runtime starts or the value is sent."""
    ok(s.dispatch("storage.mark", scope="work/sales", classification="public"))
    ok(write(s, "sales.allowed", orders(), allow_classification="internal"))  # still lets it
    plan_only()  # from here, reaching the runtime fails the call
    e = error(write(s, "sales.orders", orders()))
    assert (e.code, e.category) == ("CLASSIFICATION_BLOCKED", ErrorCategory.PERMISSION)
    assert "--allow-classification internal" in e.hint
    assert "AssertionError" not in e.message
    assert lake_table_artifacts(s) == ["sales.allowed"]
    assert not (lake_folder(s) / "orders").exists()
    # explain refuses it as it refuses the other plan-time refusals (MERGE_NOT_YET)
    for params, code in (
        ({"table": "sales.orders"}, "CLASSIFICATION_BLOCKED"),
        ({"table": "sales.orders", "mode": "merge"}, "MERGE_NOT_YET"),
    ):
        explained = s.dispatch("runtimes.explain", operation="dataset.write", params=params)
        assert error(explained).code == code
    allowed = {"table": "sales.orders", "allow_classification": "internal"}
    ok(s.dispatch("runtimes.explain", operation="dataset.write", params=allowed))


def test_unknown_names(s, plan_only):
    ok(write(s, "sales.orders", orders()))
    e = error(write(s, "sales.t", [1, 2]))  # the top level sends Arrow only
    assert e.code == "VALUE_NOT_ARROW"
    e = error(write(s, "sales.t", None))  # refused before planning: see below
    assert e.code == "VALUE_REQUIRED" and "value=" in e.hint
    plan_only()  # every refusal below comes from plan(): no runtime starts for it
    for res in (read(s, "sale.orders"), write(s, "sale.orders", orders())):
        e = error(res)
        assert (e.code, e.category) == ("LAKE_NOT_FOUND", ErrorCategory.NOT_FOUND)
        assert "Did you mean `sales`?" in e.hint
    for op in ("dataset.fetch_all", "dataset.fetch_one", "dataset.show", "dataset.history"):
        e = error(s.dispatch(op, table="sales.order"))
        assert (e.code, e.category) == ("TABLE_NOT_FOUND", ErrorCategory.NOT_FOUND), op
        assert "Did you mean `sales.orders`?" in e.hint
    assert error(read(s, "sales")).code == "INVALID_NAME"
    assert error(write(s, "sales.Bad", orders())).code == "INVALID_NAME"


def test_merge_not_yet(s, plan_only):
    plan_only()  # refused while planning
    e = error(write(s, "sales.orders", orders(), mode="merge", keys=("id",)))
    assert (e.code, e.category) == ("MERGE_NOT_YET", ErrorCategory.UNSUPPORTED)
    assert "append" in e.hint and "overwrite" in e.hint
    assert lake_table_artifacts(s) == [] and not (lake_folder(s) / "orders").exists()


def test_keys_need_merge(s, plan_only):
    plan_only()  # refused while planning
    for mode in ("append", "overwrite"):
        e = error(write(s, "sales.orders", orders(), mode=mode, keys=("id",)))
        assert (e.code, e.category) == ("KEYS_NEED_MERGE", ErrorCategory.INVALID_INPUT)
        assert "keys" in e.hint
    assert lake_table_artifacts(s) == []


def plan_of(s, dry_run: bool):
    handler = s.dispatcher.handler_for("dataset.write")
    params = handler.params_cls(table="sales.orders", dry_run=dry_run)
    planner = Planner(
        s.dispatcher._context_for("dataset"), run_id="R", temp_scope="tmp", dry_run=dry_run
    )
    return planner.plan(handler, params)


def test_dry_run_write_has_no_write_answer(s):
    (path_answer,) = [a for a in plan_of(s, True).answers if a.call.operation == "storage.path"]
    assert path_answer.call.params["write"] is False  # a read path: nothing may be written
    assert plan_of(s, True).deferred == ()
    (path_answer,) = [a for a in plan_of(s, False).answers if a.call.operation == "storage.path"]
    assert path_answer.call.params["write"] is True

    out = ok(write(s, "sales.orders", orders(), dry_run=True))
    assert dict(out.report) == {
        "table": "sales.orders",
        "version": 0,
        "rows": 2,
        "mode": "append",
        "created": True,
        "dry_run": True,
    }
    assert lake_table_artifacts(s) == [] and not (lake_folder(s) / "orders").exists()
    ok(write(s, "sales.orders", orders()))
    again = ok(write(s, "sales.orders", orders(5), dry_run=True))
    assert (again.report["version"], again.report["rows"], again.report["created"]) == (1, 5, False)
    assert ok(s.dispatch("dataset.show", table="sales.orders")).report["version"] == 0


def test_new_table_artifact_registered_via_effect(s):
    (grant,) = plan_of(s, False).deferred
    assert grant.call.operation == "artifacts.register" and grant.call.module == "dataset"
    assert (grant.call.params["type"], grant.call.params["name"]) == ("lake_table", "sales.orders")
    assert grant.call.params["id"] is None and grant.ids == {}  # artifacts gives it its own id

    first = ok(write(s, "sales.orders", orders()))
    assert first.report["created"] is True
    (effect,) = first.report["effects"]  # main applied the deferred register after the call
    assert (effect["type"], effect["name"]) == ("lake_table", "sales.orders")
    assert lake_table_artifacts(s) == ["sales.orders"]
    second = ok(write(s, "sales.orders", orders()))
    assert second.report["created"] is False and "effects" not in second.report
    assert plan_of(s, False).deferred == ()  # the table has its artifact: nothing to register
    # a name that holds another (find matches a part of a name) is still a new table
    assert ok(write(s, "sales.order", orders())).report["created"] is True
    assert lake_table_artifacts(s) == ["sales.order", "sales.orders"]


def test_a_new_tables_artifact_is_tagged_with_its_lake_id(s):
    """The artifact is named alias.table, which an alias change leaves behind; its tag
    `lake-<scope id>` names the lake whatever its alias (dataset.doctor follows it). The
    register that main applies after the write carries it: one write, never untagged."""
    lake_id = ok(s.dispatch("storage.show", scope="work/sales")).report["id"]
    (grant,) = plan_of(s, False).deferred
    assert grant.call.params["tags"] == [f"lake-{lake_id}"]
    ok(write(s, "sales.orders", orders()))
    got = ok(s.dispatch("artifacts.get", id=artifact_ids(s)["sales.orders"])).report
    assert got["tags"] == [f"lake-{lake_id}"]


@dataclass(frozen=True, kw_only=True)
class FillParams(Params):
    prefix: str = field(metadata={"help": "Names start with it."})
    count: int = field(metadata={"help": "How many to register."})


class Fill(Handler):
    """Register `count` lake_table artifacts named PREFIX_000, PREFIX_001, and so on."""

    name = "lakefill.fill"
    module = "lakefill"
    params_cls = FillParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        for n in range(p.count):
            name = f"{p.prefix}_{n:03}"
            self.context.dispatch("artifacts.register", type="lake_table", name=name)
        return Outcome()


LAKEFILL = ModuleSpec("lakefill", ModuleConfig, (Fill,), artifact_types=("lake_table",))


def test_a_table_keeps_its_artifact_among_many_newer_names_that_contain_it():
    """`artifacts.find` matches a part of a name and returns the newest 100: the table's
    own artifact must still be found among 100 newer names that contain its name."""
    with inline_session(modules=(debox_dataset.MODULE, LAKEFILL)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.orders", orders()))
        (mine,) = s.dispatch("artifacts.find", type="lake_table").report["artifacts"]
        ok(s.dispatch("lakefill.fill", prefix="sales.orders", count=100))
        again = ok(write(s, "sales.orders", orders()))
        assert again.report["created"] is False and "effects" not in again.report
        shown = ok(s.dispatch("dataset.show", table="sales.orders")).report
        assert shown["artifact_id"] == mine["id"] and shown["version"] == 1


@dataclass(frozen=True, kw_only=True)
class FeedParams(Params):
    table: str = field(metadata={"help": "The lake table to write."})
    fail: bool = field(default=False, metadata={"help": "Break the stream after a batch."})
    dry_run: bool = field(default=False, metadata={"help": "Write nothing; say what would be."})
    check: bool = field(
        default=False, metadata={"help": "A call that writes, whose child write is a dry run."}
    )


class Feed(Handler):
    """Write two batches of three rows to a lake table as a reader, from the runtime."""

    name = "feeder.feed"
    module = "feeder"
    params_cls = FeedParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.child("dataset.write", table=params.table, dry_run=params.dry_run or params.check)

    def on_handle(self, request: Request) -> Outcome:
        schema = orders(0).schema

        def batches() -> Iterator[pa.RecordBatch]:
            for start in (0, 3):
                yield pa.RecordBatch.from_pylist(
                    [r | {"id": start + r["id"]} for r in orders(3).to_pylist()], schema=schema
                )
                if request.params.fail:
                    raise ValueError(f"the source broke at {SENTINEL}")

        reader = pa.RecordBatchReader.from_batches(schema, batches())
        p = request.params
        res = self.context.dispatch(
            "dataset.write", value=reader, table=p.table, dry_run=p.dry_run or p.check
        )
        return Outcome(report=dict(res.report), metrics=dict(res.metrics))


FEEDER = ModuleSpec("feeder", ModuleConfig, (Feed,))


def test_write_batches():
    small = DatasetConfig(write_batch_rows=2)
    with inline_session(modules=(debox_dataset.MODULE, FEEDER), dataset=small) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        out = ok(write(s, "sales.orders", orders(5)))
        assert (out.report["rows"], out.metrics["batches"]) == (5, 3)  # 2 + 2 + 1
        fed = ok(s.dispatch("feeder.feed", table="sales.fed"))  # a reader, inside the runtime
        assert (fed.report["rows"], fed.report["created"], fed.metrics["batches"]) == (6, True, 4)
        fed_ids = ok(read(s, "sales.fed")).value.column("id").to_pylist()
        assert sorted(fed_ids) == list(range(6))  # a table's files come back in any order
        assert lake_table_artifacts(s) == ["sales.fed", "sales.orders"]

        broken = s.dispatch("feeder.feed", table="sales.broken", fail=True)
        e = error(broken)
        assert (e.code, e.category) == ("VALUE_STREAM_FAILED", ErrorCategory.INVALID_INPUT)
        assert "ValueError" in e.message and SENTINEL not in broken.to_json()
        assert "sales.broken" not in lake_table_artifacts(s)


def test_a_dry_run_fed_a_reader_in_the_runtime_checks_the_table_and_writes_nothing():
    with inline_session(modules=(debox_dataset.MODULE, FEEDER)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        new = ok(s.dispatch("feeder.feed", table="sales.fed", dry_run=True)).report
        assert (new["dry_run"], new["version"], new["rows"], new["created"]) == (True, 0, 6, True)
        assert not (lake_folder(s) / "fed").exists()
        assert lake_table_artifacts(s) == []

        ok(write(s, "sales.fed", orders()))
        again = ok(s.dispatch("feeder.feed", table="sales.fed", dry_run=True)).report
        assert (again["version"], again["rows"], again["created"]) == (1, 6, False)
        assert ok(s.dispatch("dataset.show", table="sales.fed")).report["version"] == 0

        ok(write(s, "sales.other", pa.table({"code": pa.array(["a"])})))
        for dry_run in (True, False):  # other columns: the dry run refuses as the write does
            e = error(s.dispatch("feeder.feed", table="sales.other", dry_run=dry_run))
            assert (e.code, e.category) == ("SCHEMA_MISMATCH", ErrorCategory.INVALID_INPUT)
        assert ok(s.dispatch("dataset.show", table="sales.other")).report["version"] == 0


def test_a_dry_run_and_the_write_agree_on_an_int32_column_into_an_int64_table(s):
    ok(write(s, "sales.orders", orders()))
    narrow = orders(3).set_column(0, "id", pa.array([7, 8, 9], pa.int32()))
    dry = ok(write(s, "sales.orders", narrow, dry_run=True)).report
    assert (dry["version"], dry["rows"]) == (1, 3)
    done = ok(write(s, "sales.orders", narrow)).report
    assert (done["version"], done["rows"]) == (1, 3)
    back = ok(read(s, "sales.orders")).value
    assert back.schema.field("id").type == pa.int64()  # the table keeps its type
    assert sorted(back.column("id").to_pylist()) == [0, 1, 7, 8, 9]


def dec(text: str, scale: int) -> pa.Array:
    return pa.array([decimal.Decimal(text)], pa.decimal128(38, scale))


@pytest.mark.parametrize(
    ("table", "given", "named"),
    [
        (pa.array([5], pa.int64()), dec("1.5", 1), "amount (decimal128(38, 1) for int64)"),
        (pa.array(["a"]), dec("1.5", 1), "amount (decimal128(38, 1) for string)"),
        (dec("1.5", 1), dec("1.25", 2), "amount (decimal128(38, 2) for decimal128(38, 1))"),
        (pa.array([5], pa.int32()), pa.array([7], pa.int64()), "amount (int64 for int32)"),
        (pa.array([5], pa.int64()), pa.array([1.5]), "amount (double for int64)"),
        (pa.array([1.5]), pa.array([7], pa.int64()), "amount (int64 for double)"),
        (pa.array([True]), pa.array([2], pa.int64()), "amount (int64 for bool)"),
        (pa.array([5], pa.int64()), pa.array(["7"]), "amount (string for int64)"),
        (
            pa.array([1], pa.timestamp("us")),
            pa.array([1], pa.timestamp("us", tz="UTC")),
            "amount (timestamp[us, tz=UTC] for timestamp[us])",
        ),
        (
            pa.array([1], pa.timestamp("us", tz="UTC")),
            pa.array([1], pa.timestamp("ns")),
            "amount (timestamp[ns] for timestamp[us, tz=UTC])",
        ),
        (
            pa.array([decimal.Decimal("1.5")], pa.decimal128(10, 2)),
            pa.array([7], pa.int64()),
            "amount (int64 for decimal128(10, 2))",
        ),
        (
            pa.array([[1]], pa.list_(pa.int64())),
            pa.array([[1.5]], pa.list_(pa.float64())),
            "amount (list<item: double> for list<element: int64>)",
        ),
        (
            pa.array([[1]], pa.list_(pa.int32())),
            pa.array([[2]], pa.list_(pa.int64())),
            "amount (list<item: int64> for list<element: int32>)",
        ),
    ],
    ids=[
        "decimal-into-int64",
        "decimal-into-string",
        "wider-scale",
        "int64-into-int32",
        "double-into-int64",
        "int64-into-double",
        "int64-into-bool",
        "string-into-int64",
        "tz-into-naive",
        "naive-into-tz",
        "int64-into-few-digits",
        "list-of-doubles-into-ints",
        "list-of-int64-into-int32",
    ],
)
def test_an_append_that_would_change_a_value_is_refused(s, table, given, named):
    """deltalake casts an appended column to the table's type, also when that loses the
    value (1.5 into int64 is 1, a decimal into text is text): an append whose column does not
    fit the table's type without loss is SCHEMA_MISMATCH naming it and both types, the dry
    run's verdict too, and the table keeps its rows."""
    ok(write(s, "sales.t", pa.table({"id": pa.array([1], pa.int64()), "amount": table})))
    rows = pa.table({"id": pa.array([2], pa.int64()), "amount": given})
    for dry_run in (True, False):
        e = error(write(s, "sales.t", rows, dry_run=dry_run))
        assert (e.code, e.category) == ("SCHEMA_MISMATCH", ErrorCategory.INVALID_INPUT)
        assert e.message == f"the data's columns do not match sales.t: types differ: {named}"
    shown = ok(s.dispatch("dataset.show", table="sales.t")).report
    assert (shown["version"], shown["rows"]) == (0, 1)
    assert ok(read(s, "sales.t")).value.column("amount").to_pylist() == table.to_pylist()


@pytest.mark.parametrize(
    ("table", "given", "back"),
    [
        (pa.array([5], pa.int64()), pa.array([7], pa.int32()), [5, 7]),
        (pa.array([5], pa.int64()), pa.array([7], pa.uint32()), [5, 7]),
        (pa.array([5], pa.int16()), pa.array([7], pa.int8()), [5, 7]),
        (dec("1.50", 2), dec("2.5", 1), [decimal.Decimal("1.50"), decimal.Decimal("2.50")]),
        (
            dec("1.5", 1),
            pa.array([decimal.Decimal("2.5")], pa.decimal128(10, 1)),
            [decimal.Decimal("1.5"), decimal.Decimal("2.5")],
        ),
        (pa.array([1.5]), pa.array([2.5], pa.float32()), [1.5, 2.5]),
        (pa.array(["a"]), pa.array(["b"], pa.large_string()), ["a", "b"]),
        (pa.array(["a"]), pa.array(["b"]).dictionary_encode(), ["a", "b"]),
        (pa.array([5], pa.int64()), pa.array([None], pa.null()), [5, None]),
        (
            dec("1.5", 1),
            pa.array([7], pa.int64()),
            [decimal.Decimal("1.5"), decimal.Decimal("7.0")],
        ),
        (
            pa.array([1], pa.timestamp("us", tz="UTC")),
            pa.array([2], pa.timestamp("us", tz="Europe/Paris")),
            [dt.datetime(1970, 1, 1, 0, 0, 0, us, tzinfo=dt.UTC) for us in (1, 2)],
        ),
        (
            pa.array([[1]], pa.list_(pa.int64())),
            pa.array([[2]], pa.large_list(pa.int32())),
            [[1], [2]],
        ),
        (pa.array([5], pa.int8()), pa.array([100], pa.uint8()), [5, 100]),
        (
            dec("1.50", 2),
            pa.array([decimal.Decimal("3.5")], pa.decimal64(10, 1)),
            [decimal.Decimal("1.50"), decimal.Decimal("3.50")],
        ),
    ],
    ids=[
        "int32-into-int64",
        "uint32-into-int64",
        "int8-into-int16",
        "narrower-scale",
        "fewer-digits",
        "float-into-double",
        "large-string",
        "dictionary",
        "nulls",
        "int64-into-decimal",
        "zone-into-utc",
        "large-list",
        "uint8-into-an-older-int8-column",
        "decimal64",
    ],
)
def test_an_append_that_widens_without_loss_is_written(s, table, given, back):
    ok(write(s, "sales.t", pa.table({"id": pa.array([1], pa.int64()), "amount": table})))
    rows = pa.table({"id": pa.array([2], pa.int64()), "amount": given})
    assert ok(write(s, "sales.t", rows, dry_run=True)).report["version"] == 1
    assert ok(write(s, "sales.t", rows)).report["version"] == 1
    got = ok(read(s, "sales.t")).value.sort_by("id")
    assert got.schema.field("amount").type == table.type  # the table keeps its type
    assert got.column("amount").to_pylist() == back


NS = 1_765_022_400_000_000_000  # 2025-12-06 12:00 UTC, in nanoseconds


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        (pa.array([NS, NS + 1_000], pa.timestamp("ns")), pa.timestamp("us")),
        (pa.array([NS], pa.timestamp("ns", tz="UTC")), pa.timestamp("us", tz="UTC")),
        (pa.array([NS // 10**6], pa.timestamp("ms")), pa.timestamp("us")),
        (pa.array([NS // 10**9], pa.timestamp("s", tz="Europe/Paris")), pa.timestamp("us", "UTC")),
        (pa.array([200, 255, 7], pa.uint8()), pa.int16()),
        (pa.array([40_000], pa.uint16()), pa.int32()),
        (pa.array([3_000_000_000], pa.uint32()), pa.int64()),
        (pa.array([5, 1], pa.uint64()), pa.int64()),
        (pa.array(["a", "b"], pa.string_view()), pa.string()),
        (pa.array(["a"], pa.large_string()), pa.string()),
        (pa.array([b"a"], pa.binary_view()), pa.binary()),
        (pa.array([b"ab"], pa.binary(2)), pa.binary()),
        (pa.array([dt.date(2026, 1, 1)], pa.date64()), pa.date32()),
        (pa.array([[1, 2], []], pa.large_list(pa.int64())), pa.list_(pa.int64())),
        (pa.array([[1]], pa.list_view(pa.int64())), pa.list_(pa.int64())),
        (pa.array([[1, 2]], pa.list_(pa.int64(), 2)), pa.list_(pa.int64())),
        (pa.array([decimal.Decimal("2.5")], pa.decimal64(10, 1)), pa.decimal128(10, 1)),
        (pa.array([decimal.Decimal("2.5")], pa.decimal256(20, 1)), pa.decimal128(20, 1)),
        (
            pa.array(
                [{"t": NS, "u": 200}], pa.struct([("t", pa.timestamp("ns")), ("u", pa.uint8())])
            ),
            pa.struct([("t", pa.timestamp("us")), ("u", pa.int16())]),
        ),
        (
            pa.array([[("k", 200)]], pa.map_(pa.large_string(), pa.uint8())),
            pa.map_(pa.string(), pa.int16()),
        ),
    ],
    ids=[
        "ns",
        "ns-utc",
        "ms",
        "s-paris",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
        "string-view",
        "large-string",
        "binary-view",
        "fixed-size-binary",
        "date64",
        "large-list",
        "list-view",
        "fixed-size-list",
        "decimal64",
        "decimal256",
        "struct",
        "map",
    ],
)
def test_the_rows_a_first_write_took_append_again_unchanged(s, given, kept):
    """A first write keeps each column as Delta stores it (ns timestamps in us, any zone in
    UTC, uint8 as int16, views, large and fixed types as plain ones), and an append takes
    those same rows again: the values read back are the rows' own, twice."""
    rows = pa.table({"id": pa.array(range(len(given)), pa.int64()), "v": given})
    assert ok(write(s, "sales.t", rows)).report["version"] == 0
    assert ok(write(s, "sales.t", rows, dry_run=True)).report["version"] == 1
    assert ok(write(s, "sales.t", rows)).report["version"] == 1
    back = ok(read(s, "sales.t")).value.sort_by([("id", "ascending")])
    assert back.schema.field("v").type.equals(kept)
    # a safe cast refuses a changed value; pyarrow casts a list view wrong, so not one
    view = pa.types.is_list_view(given.type)
    exact = given.to_pylist() if view else given.cast(kept, safe=True).to_pylist()
    assert back.column("v").to_pylist() == [value for value in exact for _ in (1, 2)]


def test_a_contract_write_refuses_a_lossy_append_too(s):
    """A table with a contract checks the schema itself (check_schema), before the rules."""
    ok(write(s, "sales.t", pa.table({"id": pa.array([1], pa.int64())})))
    rules = [{"type": "not_null", "column": "id"}]
    ok(s.dispatch("dataset.contract", table="sales.t", rules=rules))
    e = error(write(s, "sales.t", pa.table({"id": dec("1.5", 1)})))
    assert e.message.endswith("types differ: id (decimal128(38, 1) for int64)")
    assert ok(s.dispatch("dataset.show", table="sales.t")).report["version"] == 0


def unchanged_and_unseen(s, table: str, res, value: str, rows: int | None) -> None:
    """The write failed with nothing written (`rows` None: no table was made), and `value`
    is in no result, no run history and no catalog."""
    if rows is None:
        assert error(s.dispatch("dataset.show", table=table)).code == "TABLE_NOT_FOUND"
    else:
        assert ok(s.dispatch("dataset.show", table=table)).report["rows"] == rows
    assert value not in res.to_json() and value not in repr(res)
    home = Path(os.environ["DEBOX_HOME"])
    catalogs = [p for p in home.rglob("*.sqlite*") if p.is_file()]
    assert catalogs and all(value.encode() not in p.read_bytes() for p in catalogs)


VALUE_HINT = (
    "Write it as a wider type (for a file, its `types` option), or replace the table with "
    "--mode overwrite."
)


def test_a_value_too_large_for_its_column_is_refused_and_named_by_its_type(s):
    """Each batch is cast to the table's types with a safe cast, so no value changes on its
    way in: one that does not fit is VALUE_DOES_NOT_FIT, from the dry run and the write,
    naming the column and both types, never the value."""
    huge = 2**63 + 5
    rows = pa.table({"v": pa.array([1, huge], pa.uint64())})
    for dry_run in (True, False):
        res = write(s, "sales.u", rows, dry_run=dry_run)
        e = error(res)
        assert (e.code, e.category) == ("VALUE_DOES_NOT_FIT", ErrorCategory.INVALID_INPUT)
        assert e.message == (
            "a value in v (uint64) doesn't fit sales.u's int64 column; nothing was written"
        )
        assert e.hint == VALUE_HINT
        unchanged_and_unseen(s, "sales.u", res, str(huge), None)

    most = 2**63 - 1
    ok(write(s, "sales.d", pa.table({"v": pa.array([decimal.Decimal(1)], pa.decimal128(38, 20))})))
    for dry_run in (True, False):
        res = write(s, "sales.d", pa.table({"v": pa.array([most])}), dry_run=dry_run)
        assert error(res).message == (
            "a value in v (int64) doesn't fit sales.d's decimal128(38, 20) column; "
            "nothing was written"
        )
        unchanged_and_unseen(s, "sales.d", res, str(most), 1)
    ok(write(s, "sales.d", pa.table({"v": pa.array([5])})))  # through decimal128(38, 0)
    back = ok(read(s, "sales.d")).value.column("v").to_pylist()
    assert sorted(back) == [decimal.Decimal(1), decimal.Decimal("5." + "0" * 20)]

    wide = "123456789012345678901234567890123456"  # 36 whole digits: the column holds 34
    ok(write(s, "sales.w", pa.table({"v": pa.array([decimal.Decimal(1)], pa.decimal128(38, 4))})))
    given = pa.table({"v": pa.array([decimal.Decimal(f"{wide}.5")], pa.decimal256(38, 2))})
    res = write(s, "sales.w", given)
    assert error(res).message == (
        "a value in v (decimal256(38, 2)) doesn't fit sales.w's decimal128(38, 4) column; "
        "nothing was written"
    )
    unchanged_and_unseen(s, "sales.w", res, wide, 1)


def test_an_older_table_s_signed_column_takes_unsigned_values_that_fit(s):
    """Before Delta's types were chosen here, deltalake made an int8 column of uint8 rows.
    Such a column takes uint8 values up to 127, and refuses a larger one."""
    import deltalake

    folder = lake_folder(s) / "old"
    deltalake.write_deltalake(str(folder), pa.table({"v": pa.array([7], pa.uint8())}))
    made = pa.schema(deltalake.DeltaTable(str(folder)).schema().to_arrow())
    assert made.field("v").type == pa.int8()
    ok(write(s, "sales.old", pa.table({"v": pa.array([100], pa.uint8())})))
    res = write(s, "sales.old", pa.table({"v": pa.array([200], pa.uint8())}))
    assert error(res).message == (
        "a value in v (uint8) doesn't fit sales.old's int8 column; nothing was written"
    )
    assert sorted(ok(read(s, "sales.old")).value.column("v").to_pylist()) == [7, 100]


def test_a_null_in_a_required_column_is_refused_by_the_dry_run_and_the_write(s):
    required = pa.schema([pa.field("id", pa.int64(), nullable=False), ("note", pa.string())])
    ok(write(s, "sales.t", pa.table({"id": [1], "note": ["a"]}, schema=required)))
    rows = pa.table({"id": pa.array([2, None, None]), "note": ["b", "c", "d"]})
    for dry_run in (True, False):
        e = error(write(s, "sales.t", rows, dry_run=dry_run))
        assert (e.code, e.category) == ("NULL_IN_REQUIRED_COLUMN", ErrorCategory.INVALID_INPUT)
        assert (
            e.message
            == "sales.t's id column is required, and 2 rows have none; nothing was written"
        )
        assert e.hint == (
            "Fill or drop the rows with no id, or replace the table with --mode overwrite."
        )
    assert ok(s.dispatch("dataset.show", table="sales.t")).report["rows"] == 1
    ok(write(s, "sales.t", rows.filter(pa.compute.is_valid(rows.column("id")))))


def test_a_null_in_a_struct_s_required_field_is_refused_by_the_dry_run_and_the_write(s):
    """A struct field the table requires is named by its path: an x of None under a t that
    is there is missing; under a t or an s that is not (a null struct), it is not."""
    inner = pa.struct([pa.field("x", pa.int64(), nullable=False), ("y", pa.string())])
    schema = pa.schema([("id", pa.int64()), ("s", pa.struct([("t", inner)]))])
    first = pa.table({"id": [0], "s": [{"t": {"x": 1, "y": "a"}}]}, schema=schema)
    ok(write(s, "sales.t", first))

    def given(x: list[int | None]) -> pa.Table:
        t = pa.StructArray.from_arrays(
            [pa.array(x, pa.int64()), pa.array(["b", "c", "d", "e", "f"])],
            names=["x", "y"],
            mask=pa.array([False, False, True, False, False]),  # row 2: no t, its x 7 unseen
        )
        mask = pa.array([False, False, False, False, True])  # row 4: no s at all
        return pa.table({"id": range(1, 6), "s": pa.StructArray.from_arrays([t], ["t"], mask=mask)})

    for dry_run in (True, False):
        e = error(write(s, "sales.t", given([2, None, 7, None, None]), dry_run=dry_run))
        assert (e.code, e.category) == ("NULL_IN_REQUIRED_COLUMN", ErrorCategory.INVALID_INPUT)
        assert e.message == (
            "sales.t's s.t.x field is required, and 2 rows have none; nothing was written"
        )
        assert e.hint == (
            "Fill or drop the rows with no s.t.x, or replace the table with --mode overwrite."
        )
    assert ok(s.dispatch("dataset.show", table="sales.t")).report["rows"] == 1
    ok(write(s, "sales.t", given([2, 3, 7, 5, None])))
    back = ok(read(s, "sales.t")).value.sort_by("id").column("s").to_pylist()
    assert [row and row["t"] and row["t"]["x"] for row in back] == [1, 2, 3, None, 5, None]


REQUIRED_X = pa.struct([pa.field("x", pa.int64(), nullable=False), ("y", pa.int64())])


@pytest.mark.parametrize(
    ("rows", "path", "kind"),
    [
        (
            pa.table({"s": pa.array([{"x": 1, "y": 1}, {"x": None, "y": 2}], REQUIRED_X)}),
            "s.x",
            "field",
        ),
        (
            pa.table({"id": [1, None]}, schema=pa.schema([pa.field("id", pa.int64(), False)])),
            "id",
            "column",
        ),
    ],
    ids=["struct-field", "column"],
)
def test_rows_missing_what_their_own_schema_requires_are_refused(s, rows, path, kind):
    """A first write or an overwrite takes its columns from the rows, so a null where the
    rows' own schema requires a value is refused, as an append's is. deltalake would keep
    such a struct as a null struct, its other fields lost, or fail without a name."""
    ok(write(s, "sales.kept", pa.table({"v": ["a"]})))
    for table, mode in (("sales.new", "append"), ("sales.kept", "overwrite")):
        for dry_run in (True, False):
            e = error(write(s, table, rows, mode=mode, dry_run=dry_run))
            assert (e.code, e.category) == ("NULL_IN_REQUIRED_COLUMN", ErrorCategory.INVALID_INPUT)
            assert e.message == (
                f"the rows' own schema requires their {path} {kind}, and 1 row has none; "
                f"nothing was written to {table}"
            )
            assert e.hint == (
                f"Fill or drop the rows with no {path}, or make {path} nullable in the "
                "schema of the rows you write."
            )
    assert not (lake_folder(s) / "new").exists()
    shown = ok(s.dispatch("dataset.show", table="sales.kept")).report
    assert (shown["version"], shown["rows"]) == (0, 1)


def test_a_timestamp_s_nanoseconds_are_cut_with_a_warning(s):
    """Delta keeps microseconds: a timestamp's sub-microsecond part is the one change the
    write makes, on a first write and on an append, with TIMESTAMP_TRUNCATED naming each
    column and how many values lost it (the dry run's report says so too)."""
    at = pa.array([NS + 1_001, NS + 2_000, None, NS + 3_999], pa.timestamp("ns"))
    rows = pa.table({"id": pa.array([1, 2, 3, 4]), "at": at, "end": at})
    for version in (0, 1):
        for dry_run in (True, False):
            res = ok(write(s, "sales.t", rows, dry_run=dry_run))
            assert res.report["version"] == version
            (w,) = res.warnings
            assert (w.code, w.message) == (
                "TIMESTAMP_TRUNCATED",
                "sales.t keeps timestamps to the microsecond, so the sub-microsecond part was "
                "cut from 2 values of at, 2 values of end",
            )
    back = ok(read(s, "sales.t")).value.sort_by("id").column("at").cast(pa.int64())
    micros = [NS // 1000 + 1, NS // 1000 + 2, None, NS // 1000 + 3]
    assert back.to_pylist() == [m for m in micros for _ in (1, 2)]


NOT_IN_DELTA_HINT = (
    "Cast them first: for a CSV, Excel, JSON or XML file, its `types` option (e.g. a time of "
    "day as `string`); for a Parquet file or a table you pass, cast the columns before you "
    "write them; or leave them out."
)
NOT_IN_DELTA = {
    "float16": pa.array([None, None], pa.float16()),
    "decimal256(76,2)": pa.array([decimal.Decimal("1.50"), None], pa.decimal256(76, 2)),
    "time64": pa.array([1, None], pa.time64("us")),
    "duration": pa.array([1, None], pa.duration("s")),
    "interval": pa.array([(1, 2, 3), None], pa.month_day_nano_interval()),
    "list<time32>": pa.array([[1], None], pa.list_(pa.time32("s"))),
    "struct<float16>": pa.array([{"x": None}, None], pa.struct([("x", pa.float16())])),
}


@pytest.mark.parametrize("values", NOT_IN_DELTA.values(), ids=NOT_IN_DELTA.keys())
def test_a_type_a_lake_table_cannot_hold_is_refused_by_the_dry_run_and_the_write(s, values):
    """Delta has no type for these: refused by their type before deltalake sees a row, the
    same by the dry run and the write, a first write, an append or an overwrite (before an
    append's columns are compared: decimal256(76, 2) is this, not SCHEMA_MISMATCH)."""
    ok(write(s, "sales.kept", pa.table({"id": [0], "v": ["a"]})))
    rows = pa.table({"id": [1, 2], "v": values})
    for table, mode in (
        ("sales.new", "append"),
        ("sales.kept", "append"),
        ("sales.kept", "overwrite"),
    ):
        for dry_run in (True, False):
            e = error(write(s, table, rows, mode=mode, dry_run=dry_run))
            assert (e.code, e.category) == ("TYPE_NOT_IN_DELTA", ErrorCategory.UNSUPPORTED)
            assert e.message == f"v is {values.type}, which a lake table can't hold"
            assert e.hint == NOT_IN_DELTA_HINT
    assert not (lake_folder(s) / "new").exists()
    assert ok(s.dispatch("dataset.show", table="sales.kept")).report["rows"] == 1


def test_every_column_a_lake_table_cannot_hold_is_named_in_one_refusal(s):
    """An Excel sheet's time and duration columns are refused together, in their order,
    the dry run as the write: one retry can cast them all."""
    rows = pa.table(
        {
            "id": [1],
            "t": pa.array([1], pa.time64("us")),
            "d": pa.array([1], pa.duration("us")),
            "f": pa.array([None], pa.float16()),
        }
    )
    for dry_run in (True, False):
        e = error(write(s, "sales.e", rows, dry_run=dry_run))
        assert (e.code, e.hint) == ("TYPE_NOT_IN_DELTA", NOT_IN_DELTA_HINT)
        assert e.message == (
            "t is time64[us], d is duration[us] and f is halffloat, which a lake table can't hold"
        )
    two = rows.drop_columns(["f"])
    assert error(write(s, "sales.e", two)).message == (
        "t is time64[us] and d is duration[us], which a lake table can't hold"
    )


def test_a_cast_pyarrow_has_no_kernel_for_is_refused_by_its_type():
    """No type found reaches it (each is refused first, or cast), so a stand-in array whose
    cast has no kernel: the column is named by its type, never pyarrow's text."""
    from debox_dataset.types.delta.columns import Fit

    @dataclass
    class NoKernel:
        type: pa.DataType = field(default_factory=pa.int64)

        def cast(self, to, safe=True):
            raise pa.ArrowNotImplementedError(f"no kernel for {SENTINEL}")

    fit = Fit("sales.t", pa.schema([("v", pa.int64())]), pa.schema([("v", pa.string())]))
    with pytest.raises(DeboxError) as raised:
        fit._column("v", NoKernel(), pa.string())
    e = raised.value
    assert (e.code, e.category) == ("TYPE_NOT_IN_DELTA", ErrorCategory.UNSUPPORTED)
    assert (e.message, e.hint) == ("v is int64, which a lake table can't hold", NOT_IN_DELTA_HINT)
    assert SENTINEL not in str(e) and e.__cause__ is None and e.__suppress_context__


def test_a_dictionary_of_string_views_is_written_twice_exactly(s):
    """A dictionary's values are cast before it is decoded: Delta keeps it as its values'
    type, nulls (in the indices and in the dictionary) and a slice's offset kept."""
    words = pa.array(["a", None, "ccc", "a", "dd"], pa.string_view())
    indices = pa.array([0, 1, None, 2, 0, 4, 3], pa.int8())
    column = pa.DictionaryArray.from_arrays(indices, words).slice(1)
    rows = pa.table({"id": pa.array(range(6)), "v": column})
    want = [None, None, "ccc", "a", "dd", "a"]
    ok(write(s, "sales.words", rows))
    ok(write(s, "sales.words", rows))
    back = ok(read(s, "sales.words")).value.sort_by("id")
    assert back.schema.field("v").type == pa.string()
    assert back.column("v").to_pylist() == [v for v in want for _ in (1, 2)]


def _pair(first: str, second: str) -> pa.Array:
    """A struct column of two uint8 fields: the cast into the table's int16 reads each."""
    fields = [pa.field(first, pa.uint8()), pa.field(second, pa.uint8())]
    return pa.StructArray.from_arrays([pa.array([1], pa.uint8())] * 2, fields=fields)


@pytest.mark.parametrize(
    ("names", "repeated"),
    [
        (["id", "note", "id"], "id twice"),
        (["id", "Note", "note", "NOTE"], "Note, note and NOTE"),
        (["id", "id", "Id", "note", "note"], "id, id and Id; note twice"),
        (["id", "s"], "s.a and s.A"),
        (["id", "l"], "l.x twice"),
        (["id", "m"], "m.a and m.A"),
    ],
    ids=["exact", "case-only", "both", "in-a-struct", "in-a-list", "in-a-map"],
)
@pytest.mark.parametrize("table", ["sales.new", "sales.kept"], ids=["first-write", "append"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "write"])
def test_repeated_column_names_are_refused(s, names, repeated, table, dry_run):
    """Delta takes `a` and `A` as one column, in a struct too: names repeated, exactly or in
    another case, are refused before Delta sees the rows, named by their path, and nothing
    is written."""
    ok(write(s, "sales.kept", pa.table({"id": [0], "note": ["a"]})))
    nested = {
        "s": _pair("a", "A"),
        "l": pa.ListArray.from_arrays(pa.array([0, 1], pa.int32()), _pair("x", "x")),
        "m": pa.MapArray.from_arrays(pa.array([0, 1], pa.int32()), ["k"], _pair("a", "A")),
    }
    columns = [
        nested.get(n, pa.array([1]) if n.casefold() == "id" else pa.array(["b"])) for n in names
    ]
    rows = pa.Table.from_arrays(columns, names=names)
    e = error(write(s, table, rows, dry_run=dry_run))
    assert (e.code, e.category) == ("DUPLICATE_COLUMNS", ErrorCategory.INVALID_INPUT)
    assert e.message == (
        f"the rows passed repeat column names, which Delta does not tell apart by case: "
        f"{repeated}; {table} was not written"
    )
    assert e.hint == "Rename or drop one of each pair, then write again."
    assert not (lake_folder(s) / "new").exists()
    assert ok(s.dispatch("dataset.show", table="sales.kept")).report["rows"] == 1


def test_a_refused_first_write_leaves_no_folder_and_a_refused_append_removes_nothing(s):
    """deltalake makes a table's folder before it reads a row: a first write refused while
    it reads (VALUE_DOES_NOT_FIT) removes the folder it made, so the doctor finds nothing
    stray. A folder that was there before, and a table refused an append, keep all."""
    lake = lake_folder(s)
    too_big = pa.table({"v": pa.array([2**63 + 5], pa.uint64())})
    assert error(write(s, "sales.u64", too_big)).code == "VALUE_DOES_NOT_FIT"
    assert not (lake / "u64").exists()
    assert [w.code for w in ok(s.dispatch("dataset.doctor")).warnings] == []

    (lake / "kept").mkdir()  # made by hand: not this write's to remove
    assert error(write(s, "sales.kept", too_big)).code == "VALUE_DOES_NOT_FIT"
    assert (lake / "kept").is_dir()

    ok(write(s, "sales.t", pa.table({"v": pa.array([1], pa.int64())})))
    before = sorted(p.relative_to(lake) for p in (lake / "t").rglob("*"))
    assert error(write(s, "sales.t", too_big)).code == "VALUE_DOES_NOT_FIT"
    assert sorted(p.relative_to(lake) for p in (lake / "t").rglob("*")) == before


def test_no_row_values_in_history(s, tmp_path):
    results = [
        ok(write(s, "sales.orders", orders(note=SENTINEL))),
        ok(read(s, "sales.orders")),
        ok(s.dispatch("dataset.show", table="sales.orders")),
        ok(s.dispatch("dataset.history", table="sales.orders")),
        ok(write(s, "sales.orders", orders(note=SENTINEL), dry_run=True)),
    ]
    # text for an int64 column: refused by its type, before deltalake sees the value
    refused = write(s, "sales.orders", orders(1).set_column(0, "id", pa.array([SENTINEL])))
    assert error(refused).code == "SCHEMA_MISMATCH"
    # a value too large for its column, of a type that fits it: pyarrow's message holds it
    big = "3141592653589793238462643383279502884"
    ok(write(s, "sales.amounts", pa.table({"amount": dec("1.50", 2)})))
    failed = write(s, "sales.amounts", pa.table({"amount": dec(f"{big}.1", 1)}))
    assert error(failed).code == "VALUE_DOES_NOT_FIT"
    for res in (*results, refused, failed):
        for value in (SENTINEL, big):
            assert value not in res.to_json() and value not in repr(res)
    home = Path(os.environ["DEBOX_HOME"])
    catalogs = [p for p in home.rglob("*.sqlite*") if p.is_file()]
    assert catalogs  # so the check below reads something
    for value in (SENTINEL, big):
        assert all(value.encode() not in p.read_bytes() for p in catalogs)


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (TypeError, "UNEXPECTED_ERROR"),  # a bug, not the table: the Dispatcher names its type
        (KeyError, "UNEXPECTED_ERROR"),
        (pa.ArrowInvalid, "TABLE_NOT_WRITTEN"),
        (Exception, "TABLE_NOT_WRITTEN"),  # deltalake 1.7's own, for a value that does not cast
    ],
)
def test_only_what_the_writer_raises_is_table_not_written(s, monkeypatch, raised, code):
    import deltalake

    def broken(*args, **kwargs):
        raise raised(f"failed at {SENTINEL}")

    monkeypatch.setattr(deltalake, "write_deltalake", broken)
    res = write(s, "sales.orders", orders())
    assert error(res).code == code
    assert SENTINEL not in res.to_json()


def test_a_delta_error_from_the_writer_is_table_not_written(s, monkeypatch):
    import deltalake

    def broken(*args, **kwargs):
        raise deltalake.exceptions.DeltaError(f"failed at {SENTINEL}")

    monkeypatch.setattr(deltalake, "write_deltalake", broken)
    res = write(s, "sales.orders", orders())
    assert error(res).code == "TABLE_NOT_WRITTEN" and SENTINEL not in res.to_json()


def test_a_damaged_delta_log_is_named_by_type_only(s):
    ok(write(s, "sales.orders", orders()))
    log = lake_folder(s) / "orders" / "_delta_log" / "00000000000000000000.json"
    log.write_bytes(f"not json {SENTINEL}".encode())
    for res in (
        s.dispatch("dataset.show", table="sales.orders"),
        read(s, "sales.orders"),
        read(s, "sales.orders@0"),  # damaged, not a missing version
        s.dispatch("dataset.history", table="sales.orders"),
    ):
        e = error(res)
        assert (e.code, e.category) == ("TABLE_UNREADABLE", ErrorCategory.EXTERNAL)
        assert SENTINEL not in res.to_json()


def test_without_deltalake_the_call_says_how_to_install_it(s, monkeypatch):
    ok(write(s, "sales.orders", orders()))
    monkeypatch.setitem(sys.modules, "deltalake", None)  # importing it raises ImportError
    for res in (write(s, "sales.orders", orders()), read(s, "sales.orders")):
        e = error(res)
        assert (e.code, e.category) == ("NOT_INSTALLED", ErrorCategory.UNSUPPORTED)
        assert "dataset" in e.hint


def test_params_are_typed_and_the_write_value_is_described():
    d = Dispatcher(None, {}, NullRunStore())
    d.register(debox_dataset.MODULE)
    write_params = d.handler_for("dataset.write").params_cls
    names = [f.name for f in dataclasses.fields(write_params)]
    assert names == [
        "table",
        "mode",
        "keys",
        "dry_run",
        "allow_classification",
        "classification",
        "level_from",
    ]
    for internal in dataclasses.fields(write_params)[-2:]:  # callers only
        assert internal.metadata["internal"] is True, internal.name
    assert d.handler_for("dataset.write").takes_value is True
    assert "RecordBatchReader" in d.handler_for("dataset.write").__doc__


def explain(s, operation: str, **params) -> dict:
    return dict(ok(s.dispatch("runtimes.explain", operation=operation, params=params)).report)


def test_write_plans_path_and_register(s):
    got = explain(s, "dataset.write", table="sales.orders")
    assert (got["operation"], got["runs_in"], got["features"]) == (
        "dataset.write",
        "runtime",
        ["dataset"],
    )
    assert got["reads"] == [
        "artifacts.find",
        "dataset.contract_rules",  # the table's contract, read in main (none here)
        "storage.list",
        "storage.path",
        "storage.show",
    ]
    assert got["writes"] == ["artifacts.register"]  # a new table: registered after the write
    assert got["scopes"] == ["work/sales"] and got["children"] == []
    # the path is asked as a read: explaining must not grant a write (C9)
    handler = s.dispatcher.handler_for("dataset.write")
    planner = Planner.for_explain(s.dispatcher._context_for("dataset"))
    plan = planner.plan(handler, handler.params_cls(table="sales.orders"))
    (path,) = [c for c in (a.call for a in plan.answers) if c.operation == "storage.path"]
    assert path.params["write"] is False
    assert lake_table_artifacts(s) == [] and not (lake_folder(s) / "orders").exists()

    ok(write(s, "sales.orders", orders()))
    assert explain(s, "dataset.write", table="sales.orders")["writes"] == []  # registered


def test_a_child_write_that_is_a_dry_run_plans_no_register():
    with inline_session(modules=(debox_dataset.MODULE, FEEDER)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        assert explain(s, "feeder.feed", table="sales.fed")["writes"] == ["artifacts.register"]
        got = explain(s, "feeder.feed", table="sales.fed", check=True)  # not a dry run itself
        assert got["children"] == ["dataset.write"] and got["writes"] == []
        assert explain(s, "feeder.feed", table="sales.fed", dry_run=True)["writes"] == []
        assert ok(s.dispatch("feeder.feed", table="sales.fed", check=True)).report["dry_run"]
        assert lake_table_artifacts(s) == [] and not (lake_folder(s) / "fed").exists()


def test_classification_blocked():
    """fetch_all(to=) tells its dataset.write child the source's level: confidential rows
    never land in an internal lake unless the call allows it."""
    with inline_session(modules=(debox_dataset.MODULE,)) as s:
        for scope in ("work/conf", "work/internal"):
            ok(s.dispatch("storage.create", scope=scope, kind="lake"))
        ok(s.dispatch("storage.mark", scope="work/conf", classification="confidential"))
        ok(write(s, "conf.t", orders(3)))
        refused = s.dispatch("dataset.fetch_all", table="conf.t", to="internal.t")
        e = error(refused)
        assert (e.code, e.category) == ("CLASSIFICATION_BLOCKED", ErrorCategory.PERMISSION)
        assert "--allow-classification confidential" in e.hint
        assert refused.value is None and lake_table_artifacts(s) == ["conf.t"]
        assert error(s.dispatch("dataset.show", table="internal.t")).code == "TABLE_NOT_FOUND"

        res = ok(
            s.dispatch(
                "dataset.fetch_all",
                table="conf.t",
                to="internal.t",
                allow_classification="confidential",
            )
        )
        assert res.classification == "confidential" and res.value is None
        written = res.report["written"]
        assert (written["table"], written["rows"], written["created"]) == ("internal.t", 3, True)
        assert written["classification_override"] == {
            "value": "confidential",
            "scope": "internal",
            "allowed": "confidential",
        }
        assert lake_table_artifacts(s) == ["conf.t", "internal.t"]
        back = ok(read(s, "internal.t"))
        assert back.value.equals(orders(3)) and back.classification == "internal"
        # rows from an internal lake into the confidential one need nothing
        assert ok(s.dispatch("dataset.fetch_all", table="internal.t", to="conf.t")).ok
        # the rows' level is the calling operation's to give, never a person's
        e = error(write(s, "internal.t", orders(), classification="public"))
        assert e.code == "INVALID_PARAMS" and "internal" in e.message


def test_fetch_all_to_writes_a_table_read_in_many_batches():
    small = DatasetConfig(fetch_size=3, write_batch_rows=2)
    with inline_session(modules=(debox_dataset.MODULE,), dataset=small) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.raw", orders(7)))
        ok(write(s, "sales.raw", orders(1)))
        res = ok(s.dispatch("dataset.fetch_all", table="sales.raw@0", to="sales.copy"))
        assert res.report["table"] == "sales.raw" and res.report["version"] == 0  # the source
        assert own(res.report["written"]) == {
            "table": "sales.copy",
            "version": 0,
            "rows": 7,
            "mode": "append",
            "created": True,
            "dry_run": False,
        }
        # read as it is written, 3 rows at a time, and cut to 2: 2 + 1, 2 + 1, 1
        assert (res.metrics["rows"], res.metrics["batches"]) == (7, 5)
        copy = ok(read(s, "sales.copy")).value
        assert sorted(copy.column("id").to_pylist()) == list(range(7))
        assert copy.schema.equals(orders(0).schema)
        again = ok(s.dispatch("dataset.fetch_all", table="sales.raw", to="sales.copy"))
        assert (again.report["written"]["version"], again.metrics["rows"]) == (1, 8)


def test_tables_and_lakes_complete_and_last_finds_the_table_written(s):
    from debox.cli.complete import candidates
    from debox.session import operations

    def complete(*words: str) -> list[str]:
        return candidates(["--tenant", "t", *words], operations())

    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    ok(write(s, "sales.orders", orders()))
    ok(write(s, "hr.staff", orders()))
    assert complete("dataset", "show", "") == ["hr.staff", "sales.orders", "@last"]
    assert complete("dataset", "show", "sa") == ["sales.orders"]
    assert complete("dataset", "drop", "") == ["hr.staff", "sales.orders", "@last"]
    assert complete("dataset", "fetch-all", "sales.orders", "--to", "") == [
        "hr.staff",
        "sales.orders",
        "@last",
    ]
    assert complete("dataset", "tables", "--lake", "") == ["hr", "sales"]  # aliases, no @last

    # a write to a table that exists touches its artifact: @last names it
    assert ok(s.dispatch("dataset.show", table="@last")).report["table"] == "hr.staff"
    again = ok(write(s, "sales.orders", orders()))
    assert again.artifacts == (artifact_ids(s)["sales.orders"],)
    assert ok(s.dispatch("dataset.show", table="@last")).report["table"] == "sales.orders"
    assert s.dataset.history(table="@last")["table"] == "sales.orders"
    assert not ok(write(s, "sales.orders", orders(), dry_run=True)).artifacts  # wrote nothing
    e = error(s.dispatch("dataset.tables", lake="@last"))
    assert (e.code, e.category) == ("NOT_AVAILABLE", ErrorCategory.NOT_FOUND)
    assert "debox storage list --kind lake" in e.hint


@dataclass(frozen=True, kw_only=True)
class IntrudeParams(Params):
    scope: str = field(metadata={"help": "The lake's scope."})


class Intrude(Handler):
    """Ask for a write path into a lake while planning, as a plugin that is not its owner."""

    name = "intruder.write"
    module = "intruder"
    params_cls = IntrudeParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.ask("storage.path", scope=params.scope, relative="orders", write=True)

    def on_handle(self, request: Request) -> Outcome:
        raise AssertionError("a refused plan never runs")


INTRUDER = ModuleSpec("intruder", ModuleConfig, (Intrude,))


def test_non_owner_cannot_write_lake_folder():
    """Only the dataset module writes inside a lake: another plugin's plan asking for a write
    path there is refused while planning, before any runtime starts."""
    with inline_session(modules=(debox_dataset.MODULE, INTRUDER)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        res = s.dispatch("intruder.write", scope="work/sales")
        e = error(res)
        assert (e.code, e.category) == ("LAKE_READ_ONLY", ErrorCategory.PERMISSION)
        assert "dataset" in e.hint, e.hint
        assert not (lake_folder(s) / "orders").exists()
        # its read path is anyone's to ask for: reading a lake is allowed
        assert s.dispatch("storage.path", scope="work/sales", relative="orders").ok


def test_a_write_without_rows_is_refused_before_it_is_planned(s, monkeypatch):
    """The CLI never has rows to give dataset.write: main refuses the call before it plans
    it (no runtime is picked or installed for it), and says how to write instead."""

    def planned(cls, params, planner):
        raise AssertionError("the write was planned")

    monkeypatch.setattr(handlers.Write, "plan", classmethod(planned))
    e = error(write(s, "sales.orders", None))
    assert (e.code, e.category) == ("VALUE_REQUIRED", ErrorCategory.INVALID_INPUT)
    assert "s.dataset.write(table='sales.orders', value=table)" in e.hint
    assert "debox dataset fetch-all sales.raw --to sales.orders" in e.hint


def test_a_write_of_rows_with_no_columns_is_refused_before_delta_sees_it(s):
    """No table can hold rows with no columns: NO_COLUMNS, not Delta's TABLE_NOT_WRITTEN,
    and nothing is written, into a new table or an existing one."""
    nothing = pa.table({})
    e = error(write(s, "sales.orders", nothing))
    assert (e.code, e.category) == ("NO_COLUMNS", ErrorCategory.INVALID_INPUT)
    assert e.hint == "Pass a table with at least one column."
    assert not (lake_folder(s) / "orders").exists() and lake_table_artifacts(s) == []
    ok(write(s, "sales.orders", orders()))
    for mode in ("append", "overwrite"):
        assert error(write(s, "sales.orders", nothing, mode=mode)).code == "NO_COLUMNS"
    shown = ok(s.dispatch("dataset.show", table="sales.orders")).report
    assert (shown["version"], shown["rows"]) == (0, 2)


def test_write_keys_take_a_list_from_python(s):
    e = error(write(s, "sales.orders", orders(), mode="merge", keys=["id"]))
    assert e.code == "MERGE_NOT_YET"  # past the params check
