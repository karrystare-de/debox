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

import debox_dataset
from debox.contracts import Status
from debox.core.config import ModuleConfig
from debox.core.errors import ErrorCategory
from debox.core.params import Params
from debox.runtime import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Planner, Request
from debox.testing import inline_session
from debox_dataset import handlers, refs
from debox_dataset.configs import DatasetConfig

SENTINEL = "ROW-SENTINEL-91c2"


def orders(n: int = 2, note: str = "x") -> pa.Table:
    return pa.table(
        {
            "id": pa.array(range(n), pa.int64()),
            "amt": pa.array(
                [decimal.Decimal("1.50"), None][:n] + [None] * max(0, n - 2), pa.decimal128(18, 2)
            ),
            "ts": pa.array(
                [dt.datetime(2026, 12, 6, tzinfo=dt.UTC)] * n, pa.timestamp("us", "UTC")
            ),
            "note": pa.array([note] * n, pa.string()),
        }
    )


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res


def error(res):
    assert res.status is Status.FAILED, res.report
    (e,) = res.errors
    assert e.hint, e.code
    return e


def write(s, table, value, **params):
    return s.dispatch("dataset.write", value, table=table, **params)


def read(s, table, **params):
    return s.dispatch("dataset.fetch_all", table=table, **params)


def own(report) -> dict:
    """A write's own report: main adds the deferred writes it applied as `effects`."""
    return {k: v for k, v in report.items() if k != "effects"}


def lake_table_artifacts(s) -> list[str]:
    found = s.dispatch("artifacts.find", type="lake_table").raise_for_error()
    return sorted(a["name"] for a in found.report["artifacts"])


@pytest.fixture
def s():
    with inline_session(modules=(debox_dataset.MODULE,)) as session:
        ok(session.dispatch("storage.create", scope="work/sales", kind="lake"))
        yield session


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


def lake_folder(s) -> Path:
    return Path(s.dispatch("storage.path", scope="work/sales").raise_for_error().report["path"])


def test_the_plugin_registers_runtime_operations_with_whole_sentences_of_help():
    d = Dispatcher(None, {}, NullRunStore())
    d.register(debox_dataset.MODULE)
    ops = {o.name: o for o in d.operations()}
    in_main = {"dataset.tables", "dataset.drop", "dataset.restore"}  # folders and artifacts
    assert set(ops) == {
        "dataset.write",
        "dataset.show",
        "dataset.history",
        "dataset.fetch_one",
        "dataset.fetch_many",
        "dataset.fetch_all",
        *in_main,
    }
    assert {n for n, o in ops.items() if o.runs_in == "main"} == in_main
    assert [n for n, o in ops.items() if not o.help.endswith(".")] == []
    tiers = {n: o.safety_tier for n, o in ops.items() if o.safety_tier != "S0"}
    assert tiers == {"dataset.write": "S1", "dataset.drop": "S1", "dataset.restore": "S1"}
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


def test_no_row_values_in_history(s, tmp_path):
    results = [
        ok(write(s, "sales.orders", orders(note=SENTINEL))),
        ok(read(s, "sales.orders")),
        ok(s.dispatch("dataset.show", table="sales.orders")),
        ok(s.dispatch("dataset.history", table="sales.orders")),
        ok(write(s, "sales.orders", orders(note=SENTINEL), dry_run=True)),
    ]
    # a value that cannot cast to the column's type: deltalake's message holds the value
    bad = orders(1).set_column(0, "id", pa.array([SENTINEL], pa.string()))
    failed = write(s, "sales.orders", bad)
    e = error(failed)
    assert (e.code, e.category) == ("TABLE_NOT_WRITTEN", ErrorCategory.EXTERNAL)
    assert "debox dataset show sales.orders" in e.hint
    for res in (*results, failed):
        assert SENTINEL not in res.to_json() and SENTINEL not in repr(res)
    home = Path(os.environ["DEBOX_HOME"])
    catalogs = [p for p in home.rglob("*.sqlite*") if p.is_file()]
    assert catalogs  # so the check below reads something
    assert all(SENTINEL.encode() not in p.read_bytes() for p in catalogs)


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
    assert names == ["table", "mode", "keys", "dry_run", "allow_classification", "classification"]
    assert dataclasses.fields(write_params)[-1].metadata["internal"] is True  # callers only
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
    assert got["reads"] == ["artifacts.find", "storage.list", "storage.path", "storage.show"]
    assert got["writes"] == ["artifacts.register"]  # a new table: registered after the write
    assert got["scopes"] == ["work/sales"] and got["children"] == []
    assert not [r for r in got["reads"] if "contract" in r]  # contracts come with Task 21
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


def tables(s, **params) -> list[dict]:
    return [dict(row) for row in ok(s.dispatch("dataset.tables", **params)).report["tables"]]


def artifact_ids(s, status: str = "active") -> dict[str, str]:
    found = s.dispatch("artifacts.find", type="lake_table", status=status).raise_for_error()
    return {a["name"]: a["id"] for a in found.report["artifacts"]}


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


def test_the_facade_reads_a_table_by_name(s):
    from debox.api import Item, OperationError

    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.orders", orders(1)))
    assert s.dataset["sales.orders"].num_rows == 3  # the latest version
    assert s.dataset["sales.orders@0"].equals(orders())
    with pytest.raises(OperationError) as e:
        s.dataset["sales.order"]
    assert e.value.code == "TABLE_NOT_FOUND" and "sales.orders" in e.value.hint
    with pytest.raises(TypeError, match="alias.table"):
        s.dataset[0]
    made = s.dataset.write(table="sales.new", value=orders())
    assert isinstance(made, Item) and made["created"] is True
    assert [t["table"] for t in s.dataset.tables()] == ["sales.new", "sales.orders"]
    assert {"write", "fetch_all", "tables", "drop", "restore"} <= set(dir(s.dataset))
    assert '["alias.table"]' in repr(s.dataset) and "write(" in repr(s.dataset)
    with pytest.raises(AttributeError, match="'write'"):
        _ = s.dataset.wirte


def test_debox_datasets(s, monkeypatch):
    import debox

    ok(write(s, "sales.orders", orders()))
    assert debox.Datasets is debox.Datasets and debox.Datasets.__module__ == "debox"
    ds = debox.Datasets(session=s)
    assert ds["sales.orders"].equals(orders())
    ds.write(table="sales.orders", value=orders(1))
    assert ds.fetch_all(table="sales.orders").num_rows == 3
    ds.close()  # a session it was given stays open
    assert s.dataset["sales.orders"].num_rows == 3

    monkeypatch.setenv("DEBOX_TENANT", "t")
    with debox.Datasets() as own:  # its own session, debox.session(): closed with it
        assert [t["table"] for t in own.tables()] == ["sales.orders"]
        opened = own.session
    assert opened is not s and not opened._finalizer.alive
    assert "Datasets" in dir(debox)


def test_the_facades_signatures_are_the_operations_params(s):
    import inspect

    import debox
    from debox.core.params import describe

    for facade in (s.dataset, debox.Datasets(session=s)):
        for handler in debox_dataset.MODULE.handlers:
            method = getattr(facade, handler.name.partition(".")[2])
            names = list(inspect.signature(method).parameters)
            want = [f.name for f in describe(handler.params_cls)]
            assert names == want + (["value"] if handler.takes_value else []), handler.name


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
