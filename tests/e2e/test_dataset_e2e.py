"""End to end (Task 18b): the dataset plugin in a real runtime, with no fake anywhere.

`runtimes fetch dataset` fills the package store (debox, the dataset plugin and its `run`
extra: deltalake and duckdb); it is the only step that may use the network. Then, offline,
the first dataset call makes the `default` runtime and installs the `dataset` feature into
it, and the worker loads `debox_dataset` by name. A table goes in from a value made here
(it travels to the runtime as an Arrow file), comes back, and `fetch_all(to=)` copies it
into a second table inside the runtime (a `dataset.write` child fed a RecordBatchReader).
One SQL fetch (Task 19) queries the lake through DuckDB's sandbox in the same runtime. Then
(Task 21) a contract refuses a `fetch_all(to=)` in the runtime, its verdicts kept in the
fetch's report, and `dataset doctor --deep` opens each table there and finds a damaged one."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from tests.e2e.e2e_helpers import offline, ok

from debox.contracts import DispatchResult, Status
from debox.session import session
from debox.testing import MemorySecrets
from debox.vault.configs import VaultConfig

pytestmark = pytest.mark.e2e

ROWS = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "name": ["a", "b", "c"]})
SQL = (
    "SELECT o.id, c.name FROM sales.orders o JOIN sales.copy c USING (id)"
    " WHERE o.id > 1 ORDER BY o.id"
)


@dataclass
class World:
    fetched: dict[str, Any]
    written: DispatchResult
    back: DispatchResult
    copied: DispatchResult
    copy: DispatchResult
    tables: list[dict[str, Any]]
    copied_run: dict[str, Any]
    queried: DispatchResult
    refused: DispatchResult
    after: DispatchResult
    doctor: DispatchResult


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    home = tmp_path_factory.mktemp("e2e-dataset") / "debox_home"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DEBOX_HOME", str(home))
        mp.delenv("DEBOX_TENANT", raising=False)
        with session() as admin:
            ok(admin.dispatch("tenant.create", name="acme"))
        vault = VaultConfig(secret_store=MemorySecrets())  # never the real keychain
        with session("acme", vault=vault) as s:
            fetched = ok(s.dispatch("runtimes.fetch", features=["dataset"])).report
            offline(mp)
            ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
            written = s.dispatch("dataset.write", ROWS, table="sales.orders")
            back = s.dispatch("dataset.fetch_all", table="sales.orders")
            copied = s.dispatch("dataset.fetch_all", table="sales.orders", to="sales.copy")
            copy = s.dispatch("dataset.fetch_all", table="sales.copy")
            tables = [dict(t) for t in ok(s.dispatch("dataset.tables")).report["tables"]]
            copied_run = dict(s.dispatch("runs.show", run_id=copied.run_id).report)
            queried = s.dispatch("dataset.fetch_all", sql=SQL)
            unique = [{"type": "unique", "columns": ["id"]}]
            ok(s.dispatch("dataset.contract", table="sales.orders", rules=unique))
            # the copy's ids are all in sales.orders already
            refused = s.dispatch("dataset.fetch_all", table="sales.copy", to="sales.orders")
            after = s.dispatch("dataset.show", table="sales.orders")
            ok(s.dispatch("dataset.write", ROWS, table="sales.broken"))
            lake = Path(ok(s.dispatch("storage.path", scope="work/sales")).report["path"])
            for log in (lake / "broken" / "_delta_log").glob("*.json"):
                log.write_text("not a Delta log", encoding="utf-8")  # damaged by hand
            doctor = s.dispatch("dataset.doctor", deep=True)
            yield World(
                dict(fetched),
                written,
                back,
                copied,
                copy,
                tables,
                copied_run,
                queried,
                refused,
                after,
                doctor,
            )


def _sorted(table: pa.Table) -> pa.Table:
    return table.sort_by("id")  # a table's files come back in any order


def test_a_table_is_written_from_a_value_in_a_real_runtime(world: World) -> None:
    assert world.fetched["features"] == ["dataset"]
    report = ok(world.written).report
    assert (report["runtime"], report["installed"]) == ("default", "dataset")  # first use
    assert (report["table"], report["rows"], report["created"]) == ("sales.orders", 3, True)
    (effect,) = report["effects"]  # main registered the new table once the call ended
    assert (effect["type"], effect["name"]) == ("lake_table", "sales.orders")


def test_the_table_reads_back_from_the_runtime(world: World) -> None:
    back = ok(world.back)
    assert _sorted(back.value).equals(ROWS)
    assert back.report["runtime"] == "default" and back.report["installed"] == ""
    assert back.classification == "internal"  # the lake's level


def test_fetch_all_to_writes_one_more_table_inside_the_runtime(world: World) -> None:
    copied = ok(world.copied)
    assert copied.value is None and copied.report["written"]["rows"] == 3
    assert copied.report["written"]["created"] is True
    children = [c["operation"].strip() for c in world.copied_run["children"]]
    assert "dataset.write" in children  # the write ran in the runtime, as a child
    assert _sorted(ok(world.copy).value).equals(ROWS)
    assert [(t["table"], t["registered"]) for t in world.tables] == [
        ("sales.copy", True),
        ("sales.orders", True),
    ]


def test_sql_queries_the_lake_in_the_runtime(world: World) -> None:
    queried = ok(world.queried)
    assert queried.value.to_pydict() == {"id": [2, 3], "name": ["b", "c"]}
    assert queried.report["runtime"] == "default"
    assert queried.report["versions"] == {"sales.copy": 0, "sales.orders": 0}
    assert queried.classification == "internal"  # the strictest active lake's level


def test_a_contract_refuses_fetch_all_to_in_the_runtime(world: World) -> None:
    refused = world.refused
    assert refused.status is Status.FAILED
    (e,) = refused.errors
    assert e.code == "CONTRACT_FAILED" and "1:unique (3 violations)" in e.message
    assert refused.report["runtime"] == "default"
    (verdict,) = refused.report["written"]["verdicts"]  # the write's, kept in the fetch's
    assert (verdict["rule"], verdict["passed"], verdict["violations"]) == ("1:unique", False, 3)
    assert sorted(row["id"] for row in verdict["sample"]) == [1, 2, 3]
    assert refused.classification == "internal"
    after = ok(world.after).report
    assert (after["version"], after["rows"]) == (0, 3)  # nothing was written
    assert after["contract"]["count"] == 1


def test_the_deep_doctor_finds_a_damaged_table_in_the_runtime(world: World) -> None:
    doctor = ok(world.doctor)
    assert [w.code for w in doctor.warnings] == ["BAD_TABLE"]
    (bad,) = doctor.warnings
    assert bad.message.startswith("sales.broken cannot be opened (")
    assert "debox dataset drop sales.broken" in bad.hint
    (lake,) = doctor.report["lakes"]
    assert (lake["lake"], lake["tables"], lake["opened"], lake["issues"]) == ("sales", 3, 2, 1)
