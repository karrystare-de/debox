"""The fetch verbs: one `batches()` per module gives fetch_one, fetch_many and fetch_all."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pytest

import debox_echo
from debox.api import Cursor, OperationError
from debox.contracts import Issue, Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.dispatch import FetchConfig, FetchHandler, Handler, ModuleSpec
from debox.testing import inline_session


def ids(table: pa.Table) -> list[int]:
    return table.column("id").to_pylist()


def run_of(s, run_id: str) -> dict:
    return dict(s.dispatch("runs.show", run_id=run_id).raise_for_error().report)


@pytest.fixture
def s():
    with inline_session(modules=(debox_echo.MODULE,)) as session:
        yield session


def test_fetch_all_truncates_partial_with_hint(s):
    res = s.dispatch("echo.fetch_all", n=10, max_rows=4)
    assert res.status is Status.PARTIAL, res.errors
    assert ids(res.value) == [0, 1, 2, 3]
    (w,) = res.warnings
    assert w.code == "TRUNCATED" and "fetch_many" in w.hint and "to=" in w.hint
    assert res.metrics["rows"] == 4
    # the source is cancelled once it is known to hold more, not read to its end
    assert res.report["closed"] == 1 and res.report["yielded"] == 2
    shown = run_of(s, res.run_id)
    assert shown["status"] == "partial" and shown["result"]["metrics"]["rows"] == 4

    exact = s.dispatch("echo.fetch_all", n=4, max_rows=4)  # exactly max_rows is not truncated
    assert exact.status is Status.SUCCESS and not exact.warnings
    assert ids(exact.value) == [0, 1, 2, 3]

    # the module's max_rows is the default; a notebook gets the table and the warning
    capped = inline_session(modules=(debox_echo.MODULE,), echo=FetchConfig(max_rows=5))
    with capped, pytest.warns(UserWarning, match="TRUNCATED"):
        table = capped.echo.fetch_all(n=10)
    assert isinstance(table, pa.Table) and ids(table) == [0, 1, 2, 3, 4]


def test_fetch_all_to_plans_the_dataset_write(s):
    """`to` makes the real dataset.write a child of the call: its own plan checks the
    target before anything runs (without the plugin: test_files, NEEDS_DATASET)."""
    for params, code in (
        ({"to": "nolake.orders"}, "LAKE_NOT_FOUND"),
        ({"to": "sales.orders", "mode": "overwrite", "keys": ("id",)}, "KEYS_NEED_MERGE"),
        ({"to": "sales.orders", "mode": "merge", "keys": ("id",)}, "MERGE_NOT_YET"),
    ):
        res = s.dispatch("echo.fetch_all", n=3, **params)
        assert res.status is Status.FAILED, params
        (e,) = res.errors
        assert e.code == code and e.hint, params
        assert "opened" not in res.report  # refused while planning: no runtime ran


def test_fetch_all_takes_a_list_for_its_keys(s):
    """`keys` is a tuple field: a list from Python is taken and planned as the tuple is (the
    dataset.write child refuses the merge), and a list of the wrong items is refused with a
    hint that names what each key must be."""
    res = s.dispatch("echo.fetch_all", n=3, to="sales.orders", mode="merge", keys=["id"])
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert e.code == "MERGE_NOT_YET", e.message

    bad = s.dispatch("echo.fetch_all", n=3, to="sales.orders", mode="merge", keys=[1])
    (e,) = bad.errors
    assert e.code == "INVALID_PARAMS"
    assert "`keys`: expected tuple[str, ...], got list of int" in e.message
    assert e.hint.startswith('Set `keys` to a list or tuple of str, e.g. `keys=["id"]`.')


def test_fetch_one_closes_source_and_keeps_columns_when_empty(s):
    res = s.dispatch("echo.fetch_one", n=9)
    assert res.status is Status.SUCCESS, res.errors
    assert ids(res.value) == [0] and res.value.column_names == ["id", "name"]
    # one batch of three was read, then the source was closed: the rest was never made
    assert dict(res.report) == {"opened": 1, "closed": 1, "yielded": 1}
    assert res.metrics["rows"] == 1

    empty = s.echo.fetch_one(n=0)  # the facade gives the table itself
    assert isinstance(empty, pa.Table) and empty.num_rows == 0
    assert empty.schema == pa.schema([("id", pa.int64()), ("name", pa.string())])


def test_fetch_many_returns_successive_batches_until_empty(s):
    first = s.dispatch("echo.fetch_many", n=7, size=3)
    assert first.status is Status.SUCCESS, first.errors
    cursor = first.report["cursor"]
    assert cursor == first.run_id and first.report["done"] is False
    assert ids(first.value) == [0, 1, 2]
    assert run_of(s, cursor)["status"] == "running"  # one run, open while the cursor is

    second = s.dispatcher.next_batch(cursor)
    assert second.run_id == cursor and second.report["done"] is False
    assert ids(second.value) == [3, 4, 5]
    last = s.dispatcher.next_batch(cursor, 2)  # the source runs out while filling it
    assert ids(last.value) == [6] and last.report["done"] is True
    assert dict(last.metrics) == {"rows": 7, "batches": 3}
    gone = s.dispatcher.next_batch(cursor)  # an empty cursor is closed
    assert gone.errors[0].code == "CURSOR_NOT_FOUND"

    shown = run_of(s, cursor)
    assert shown["status"] == "success"
    assert shown["result"]["metrics"] == {"rows": 7, "batches": 3}
    assert shown["result"]["summary"] == {"opened": 1, "closed": 1, "yielded": 3}
    runs = s.dispatch("runs.recent", limit=20).report["runs"]
    assert [r["operation"] for r in runs] == ["echo.fetch_many"]  # batches are not runs

    # a source that ends on a batch boundary gives a last, empty batch with the columns
    edge = s.dispatch("echo.fetch_many", n=6, size=3)
    assert ids(s.dispatcher.next_batch(edge.run_id).value) == [3, 4, 5]
    tail = s.dispatcher.next_batch(edge.run_id)
    assert tail.report["done"] is True and tail.value.num_rows == 0
    assert tail.value.column_names == ["id", "name"]

    # a source done in its first batch closes at once
    small = s.dispatch("echo.fetch_many", n=2, size=3)
    assert ids(small.value) == [0, 1] and small.report["done"] is True
    assert run_of(s, small.run_id)["status"] == "success"

    # size defaults to the module's fetch_size
    with inline_session(modules=(debox_echo.MODULE,), echo=FetchConfig(fetch_size=2)) as sized:
        opened = sized.dispatch("echo.fetch_many", n=5)
        assert ids(opened.value) == [0, 1]
        assert ids(sized.dispatcher.next_batch(opened.run_id).value) == [2, 3]


def test_unknown_cursor_id_refused(s):
    for res in (s.dispatcher.next_batch("01NOPE"), s.dispatcher.close_cursor("01NOPE")):
        assert res.status is Status.FAILED
        (e,) = res.errors
        assert e.code == "CURSOR_NOT_FOUND" and "fetch_many" in e.hint
        assert "no request for cursor_idle_s" in e.hint  # a runtime's idle cursor closes too
    assert s.dispatch("runs.recent", limit=20).report["runs"] == []  # refusals are not runs

    # a bad size is refused before it reaches the cursor, which stays where it was
    opened = s.dispatch("echo.fetch_many", n=5, size=2)
    bad = s.dispatcher.next_batch(opened.run_id, 0)
    assert bad.status is Status.FAILED
    assert bad.errors[0].code == "INVALID_PARAMS" and "size" in bad.errors[0].hint
    assert ids(s.dispatcher.next_batch(opened.run_id).value) == [2, 3]


def test_fetch_sizes_must_be_positive(s):
    for op, params in (("echo.fetch_many", {"size": 0}), ("echo.fetch_all", {"max_rows": -1})):
        res = s.dispatch(op, n=3, **params)
        assert res.status is Status.FAILED
        (e,) = res.errors
        assert e.code == "INVALID_PARAMS" and e.hint
    with pytest.raises(DeboxError) as e:
        FetchConfig(fetch_size=0)
    assert e.value.code == "INVALID_CONFIG" and "fetch_size" in e.value.hint


def test_fetch_verbs_have_real_signatures(s):
    many = s.echo.fetch_many
    sig = inspect.signature(many)
    assert list(sig.parameters) == [
        "n",
        "batch",
        "register",
        "fault",
        "fault_at",
        "size",
        "allow_classification",
    ]
    assert sig.parameters["batch"].default == 3 and sig.parameters["size"].default is None
    assert sig.return_annotation is Cursor
    assert inspect.signature(s.echo.fetch_all).return_annotation == "pyarrow.Table"
    assert list(inspect.signature(s.echo.fetch_all).parameters) == [
        "n",
        "batch",
        "register",
        "fault",
        "fault_at",
        "max_rows",
        "to",
        "mode",
        "keys",
        "allow_classification",
    ]
    assert many.__doc__.startswith("Open a cursor")
    ops = {o.name: o for o in s.operations()}
    assert ops["echo.fetch_many"].opens_cursor and ops["echo.fetch_many"].returns_value
    assert ops["echo.fetch_one"].returns_value and not ops["echo.fetch_one"].opens_cursor
    assert all(ops[f"echo.{v}"].runs_in == "runtime" for v in ("fetch_one", "fetch_all"))
    with pytest.raises(OperationError) as e:
        s.echo.fetch_one(n=3, size=2)  # fetch_one takes no size
    assert e.value.code == "INVALID_PARAMS"


def test_fetch_all_mode_and_keys_need_to(s):
    for params in ({"mode": "merge"}, {"keys": ("id",)}):
        res = s.dispatch("echo.fetch_all", n=3, **params)
        assert res.status is Status.FAILED, params
        (e,) = res.errors
        assert e.code == "INVALID_PARAMS" and "`to`" in e.message and "to=" in e.hint


@dataclass(frozen=True, kw_only=True)
class SizedParams(Params):
    size: int = 1  # clashes with fetch_many's own `size`


@dataclass(frozen=True, kw_only=True)
class CountParams(Params):
    n: int


class Count(FetchHandler):
    """Count to n."""

    module = "plain"
    source_cls = CountParams

    def batches(self, params, context):
        yield pa.record_batch({"i": pa.array(range(params.n))})


class Classified(Count):
    """Count to n, from a confidential source."""

    module = "secretive"

    def source_classification(self, params):
        return "confidential"


def test_source_classification_reaches_every_verb_and_the_cursor():
    """A module's `source_classification` is the level of what its verbs return: on the
    result of fetch_one and fetch_all, and on a cursor's run (main has it when it closes)."""
    spec = ModuleSpec("secretive", FetchConfig, Classified.verbs())
    with inline_session(modules=(spec,)) as s:
        assert s.dispatch("secretive.fetch_one", n=3).classification == "confidential"
        whole = s.dispatch("secretive.fetch_all", n=3)
        assert whole.classification == "confidential"
        assert run_of(s, whole.run_id)["result"]["classification"] == "confidential"
        at_once = s.dispatch("secretive.fetch_many", n=2, size=5)  # done in its first batch
        assert at_once.report["done"] is True and at_once.classification == "confidential"
        opened = s.dispatch("secretive.fetch_many", n=3, size=2)
        assert opened.report["done"] is False
        # an open cursor's batches carry no level (BatchMessage has no field for it): main
        # gets it with the close. Whoever adds it updates this, fetch.py and the docs.
        assert opened.classification is None
        closed = s.dispatcher.close_cursor(opened.run_id)
        assert closed.status is Status.SUCCESS and closed.classification == "confidential"
        assert run_of(s, opened.run_id)["result"]["classification"] == "confidential"
    with inline_session(modules=(debox_echo.MODULE,)) as s:  # by default a source names none
        assert s.dispatch("echo.fetch_all", n=2).classification is None


def test_fetch_param_clash_refused():
    class Sized(Count):
        source_cls = SizedParams

    with pytest.raises(DeboxError) as e:
        Sized.verbs()
    assert e.value.code == "FETCH_PARAM_CLASH" and e.value.category is ErrorCategory.INTERNAL
    assert "size" in e.value.message and e.value.hint


def test_fetch_verbs_need_a_fetch_config():
    plain = ModuleSpec("plain", ModuleConfig, Count.verbs())
    with inline_session(modules=(plain,)) as s:
        for op in ("plain.fetch_one", "plain.fetch_many", "plain.fetch_all"):
            res = s.dispatch(op, n=3)
            assert res.status is Status.FAILED, op
            (e,) = res.errors
            assert e.code == "NOT_A_FETCH_CONFIG" and e.category is ErrorCategory.INTERNAL
            assert "FetchConfig" in e.hint


def lake_tables(s) -> list[str]:
    found = s.dispatch("artifacts.find", type="lake_table").raise_for_error()
    return sorted(a["name"] for a in found.report["artifacts"])


def test_fetch_all_to_writes_the_rows_to_the_lake_table(s):
    """`to` writes every row through the dataset.write child, as the source gives them, and
    returns no table: the call reports the source and the write."""
    assert s.dispatch("storage.create", scope="work/sales", kind="lake").ok
    res = s.dispatch("echo.fetch_all", n=7, batch=2, to="sales.orders")
    assert res.status is Status.SUCCESS, res.errors
    assert res.value is None  # written, not returned
    report = dict(res.report)
    (effect,) = report.pop("effects")  # main applied the new table's register after the call
    assert (effect["type"], effect["name"]) == ("lake_table", "sales.orders")
    assert report == {
        "opened": 1,
        "closed": 1,
        "yielded": 4,
        "written": {
            "table": "sales.orders",
            "version": 0,
            "rows": 7,
            "mode": "append",
            "created": True,
            "dry_run": False,
        },
    }
    assert res.metrics["rows"] == 7
    assert lake_tables(s) == ["sales.orders"]
    back = s.dispatch("dataset.fetch_all", table="sales.orders").raise_for_error().value
    assert sorted(ids(back)) == list(range(7))
    children = [c["operation"].strip() for c in run_of(s, res.run_id)["children"]]
    assert "dataset.write" in children  # the write is a child run of the fetch

    again = s.dispatch("echo.fetch_all", n=2, to="sales.orders", mode="overwrite")
    assert again.status is Status.SUCCESS, again.errors
    assert (again.report["written"]["version"], again.report["written"]["created"]) == (1, False)
    assert s.dispatch("dataset.show", table="sales.orders").report["rows"] == 2
    # from Python, a fetch that writes returns its report: there is no table to return
    done = s.echo.fetch_all(n=4, to="sales.orders")
    assert done["written"]["rows"] == 4 and done["written"]["version"] == 2


def test_fetch_all_to_is_as_strict_as_the_verdict_samples_its_write_reports(s):
    """A write's contract verdicts hold rows of the table it writes: a fetch from a looser
    source that reports them is as strict as the table's lake, not the source."""
    made = s.dispatch(
        "storage.create", scope="work/vault", kind="lake", classification="confidential"
    )
    assert made.ok, made.errors
    assert s.dispatch("echo.fetch_all", n=2, to="vault.orders").ok
    warn = [{"type": "accepted_values", "column": "id", "values": [0], "level": "warn"}]
    assert s.dispatch("dataset.contract", table="vault.orders", rules=warn).ok
    res = s.dispatch("echo.fetch_all", n=2, to="vault.orders")
    assert res.status is Status.SUCCESS, res.errors
    (verdict,) = res.report["written"]["verdicts"]
    assert [row["id"] for row in verdict["sample"]] == [1, 1]  # the table's row, the new one
    assert [w.code for w in res.warnings] == ["CONTRACT_WARNING"]
    assert res.classification == "confidential"


def test_fetch_all_to_refused_by_a_contract_keeps_the_writes_verdicts(s):
    """A contract that refuses the write fails the fetch, and the fetch's report keeps the
    write's: its `verdicts`, with their sample rows, which the error's hint points to. The
    call is as strict as those rows (the table's lake), the source is closed, and nothing
    of the write is left (no lock, no staged rows)."""
    made = s.dispatch(
        "storage.create", scope="work/vault", kind="lake", classification="confidential"
    )
    assert made.ok, made.errors
    assert s.dispatch("echo.fetch_all", n=2, to="vault.orders").ok
    unique = [{"type": "unique", "columns": ["id"]}]
    assert s.dispatch("dataset.contract", table="vault.orders", rules=unique).ok
    res = s.dispatch("echo.fetch_all", n=2, to="vault.orders")  # ids 0 and 1 again
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert (e.code, e.category) == ("CONTRACT_FAILED", ErrorCategory.CONFLICT)
    assert "verdicts" in e.hint
    written = res.report["written"]
    (verdict,) = written["verdicts"]
    assert (verdict["rule"], verdict["passed"], verdict["violations"]) == ("1:unique", False, 2)
    assert sorted(row["id"] for row in verdict["sample"]) == [0, 1]
    assert (written["table"], written["version"], written["dry_run"]) == ("vault.orders", 0, False)
    assert (res.report["opened"], res.report["closed"]) == (1, 1)  # the source's, closed
    assert res.metrics["failed"] == 1
    assert res.classification == "confidential"  # the samples are the table's rows
    lake = Path(s.dispatch("storage.path", scope="work/vault").report["path"])
    assert not (lake / "orders" / "_debox_write.lock").exists()
    temp = s.dispatcher._context_for("dataset").tenant.temp
    assert not list(temp.rglob("stage-*"))
    shown = s.dispatch("dataset.show", table="vault.orders").report
    assert shown["version"] == 0 and shown["rows"] == 2


def test_fetch_all_to_fails_with_the_source_and_writes_nothing(s):
    assert s.dispatch("storage.create", scope="work/sales", kind="lake").ok
    res = s.dispatch("echo.fetch_all", n=6, batch=2, fault="fail", fault_at=1, to="sales.t")
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert e.code == "ECHO_SOURCE_FAILED" and res.value is None
    assert res.report["closed"] == 1  # the source was closed on the way out
    assert lake_tables(s) == []
    shown = s.dispatch("dataset.show", table="sales.t")
    assert shown.errors[0].code == "TABLE_NOT_FOUND"  # no version was committed


def test_fetch_all_to_writes_every_row_so_it_takes_no_max_rows(s):
    assert s.dispatch("storage.create", scope="work/sales", kind="lake").ok
    res = s.dispatch("echo.fetch_all", n=3, max_rows=2, to="sales.orders")
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert e.code == "INVALID_PARAMS" and "max_rows" in e.message and "fetch_many" in e.hint
    assert "opened" not in res.report  # refused while planning
    capped = inline_session("t2", modules=(debox_echo.MODULE,), echo=FetchConfig(max_rows=2))
    with capped:  # the module's own max_rows caps returned tables, never a write
        assert capped.dispatch("storage.create", scope="work/sales", kind="lake").ok
        res = capped.dispatch("echo.fetch_all", n=5, to="sales.orders")
        assert res.status is Status.SUCCESS and res.report["written"]["rows"] == 5


class Columnless(Count):
    """A source that holds no records, so its one batch has no columns (a JSON `[]`)."""

    module = "columnless"

    def batches(self, params, context):
        yield pa.RecordBatch.from_pylist([], schema=pa.schema([]))


def test_fetch_all_to_writes_nothing_from_a_source_with_no_columns():
    """No records give no columns, which no table can take: fetch_all(to=) writes nothing,
    succeeds with NO_RECORDS, and leaves the table as it was; the report has `written` as a
    write's, with no rows and no version made."""
    spec = ModuleSpec("columnless", FetchConfig, Columnless.verbs())
    with inline_session(modules=(spec, debox_echo.MODULE)) as s:
        assert s.dispatch("storage.create", scope="work/sales", kind="lake").ok
        res = s.dispatch("columnless.fetch_all", n=0, to="sales.orders")
        assert res.status is Status.SUCCESS, res.errors
        (w,) = res.warnings
        assert w.code == "NO_RECORDS"
        # true whether the table exists or not: the call looks nothing up
        assert w.message == "the source holds no records: nothing was written to sales.orders"
        assert w.hint == (
            "Nothing to do if the export was empty today; otherwise check the file and its "
            "records option."
        )
        assert dict(res.report["written"]) == {
            "table": "sales.orders",
            "version": None,
            "rows": 0,
            "mode": "append",
            "created": False,
            "dry_run": False,
        }
        assert res.metrics["rows"] == 0 and res.value is None
        assert lake_tables(s) == []  # no table was made, nor registered
        children = [c["operation"].strip() for c in run_of(s, res.run_id)["children"]]
        assert "dataset.write" not in children
        assert s.dispatch("echo.fetch_all", n=2, to="sales.orders").ok
        res = s.dispatch("columnless.fetch_all", n=0, to="sales.orders", mode="overwrite")
        assert res.status is Status.SUCCESS, res.errors
        assert res.warnings[0].message == (
            "the source holds no records: nothing was written to sales.orders; an overwrite "
            "with no records leaves any earlier rows in place"
        )
        shown = s.dispatch("dataset.show", table="sales.orders").raise_for_error().report
        assert (shown["version"], shown["rows"]) == (0, 2)


def test_an_archived_tenant_refuses_fetch_all_to_while_planning():
    """fetch_all is a read (S0), but `to=` plans a dataset.write child (S1): on an archived
    tenant the call is refused while planning, so no runtime writes a table nobody may
    register. A plain fetch_all still reads."""
    from debox.core.tenant import debox_home
    from debox.tenants import service

    with inline_session("arch", modules=(debox_echo.MODULE,)) as s:
        assert s.dispatch("storage.create", scope="work/sales", kind="lake").ok
        lake = Path(s.dispatch("storage.path", scope="work/sales").report["path"])
    service.archive(debox_home(), "arch")
    with inline_session("arch", modules=(debox_echo.MODULE,)) as s:
        res = s.dispatch("echo.fetch_all", n=3, to="sales.copy")
        assert res.status is Status.FAILED
        (e,) = res.errors
        assert e.code == "TENANT_ARCHIVED" and e.hint == "debox tenant unarchive arch"
        assert "dataset.write" in e.message
        assert "opened" not in res.report  # refused while planning: no runtime ran
        assert not (lake / "copy").exists() and lake_tables(s) == []
        plain = s.dispatch("echo.fetch_all", n=3)
        assert plain.status is Status.SUCCESS and ids(plain.value) == [0, 1, 2]


CLOSED: list[str] = []  # the sources below that were closed, by module


class Unplanned(Classified):
    """Confidential, but only once it runs: no planned_classification."""

    module = "unplanned"

    def batches(self, params, context):
        try:
            yield pa.record_batch({"i": pa.array(range(params.n))})
        finally:
            CLOSED.append(self.module)


class Agreed(Unplanned):
    """Confidential while planning and while it runs."""

    module = "agreed"

    @classmethod
    def planned_classification(cls, params, ask):
        return "confidential"


class Under(Unplanned):
    """Planned internal, but confidential once it runs: its two hooks disagree."""

    module = "under"

    @classmethod
    def planned_classification(cls, params, ask):
        return "internal"


class Over(Unplanned):
    """Planned stricter (confidential) than it turns out (public): over-classified."""

    module = "over"

    def source_classification(self, params):
        return "public"

    @classmethod
    def planned_classification(cls, params, ask):
        return "confidential"


def levelled(*sources: type[FetchHandler]):
    specs = tuple(ModuleSpec(src.module, FetchConfig, src.verbs()) for src in sources)
    return inline_session("levels", modules=specs)


def test_a_source_level_the_plan_never_saw_is_refused_before_the_write():
    """A source that names its level only while it runs (source_classification) cannot have
    its rows written: the write was granted at the planned level (none: internal), so the
    call fails closed after the first batch, closes the source, and writes nothing."""
    CLOSED.clear()
    with levelled(Unplanned) as s:
        assert s.dispatch("storage.create", scope="work/pub", kind="lake").ok
        res = s.dispatch("unplanned.fetch_all", n=3, to="pub.t")
        assert res.status is Status.FAILED
        (e,) = res.errors
        assert e.code == "CLASSIFICATION_NOT_PLANNED" and "confidential" in e.message
        assert "planned_classification" in e.hint
        assert res.classification == "confidential"  # the call keeps the source's level
        assert CLOSED == ["unplanned"] and res.value is None
        children = [c["operation"].strip() for c in run_of(s, res.run_id)["children"]]
        assert "dataset.write" not in children  # refused before the write was dispatched
        assert lake_tables(s) == []
        lake = s.dispatch("storage.path", scope="work/pub").raise_for_error().report["path"]
        assert not (Path(lake) / "t").exists()
        allowed = s.dispatch(
            "unplanned.fetch_all", n=3, to="pub.t", allow_classification="restricted"
        )
        assert allowed.errors[0].code == "CLASSIFICATION_NOT_PLANNED"  # no grant to widen


def test_a_source_level_stricter_than_its_planned_one_is_refused():
    CLOSED.clear()
    with levelled(Under) as s:
        assert s.dispatch("storage.create", scope="work/pub", kind="lake").ok
        res = s.dispatch("under.fetch_all", n=3, to="pub.t")
        (e,) = res.errors
        assert e.code == "CLASSIFICATION_NOT_PLANNED" and "planned at internal" in e.message
        assert "agree" in e.hint and res.classification == "confidential"
        assert CLOSED == ["under"] and lake_tables(s) == []


def test_a_source_whose_two_hooks_agree_writes_at_that_level():
    CLOSED.clear()
    with levelled(Agreed) as s:
        assert s.dispatch("storage.create", scope="work/pub", kind="lake").ok
        blocked = s.dispatch("agreed.fetch_all", n=3, to="pub.t")  # the lake is internal
        assert blocked.errors[0].code == "CLASSIFICATION_BLOCKED"
        assert CLOSED == []  # refused while planning: the source never opened
        res = s.dispatch("agreed.fetch_all", n=3, to="pub.t", allow_classification="confidential")
        assert res.status is Status.SUCCESS, res.errors
        assert res.report["written"]["rows"] == 3 and res.classification == "confidential"
        override = res.report["written"]["classification_override"]
        assert override["value"] == "confidential"
        assert CLOSED == ["agreed"]


def test_a_planned_level_stricter_than_the_sources_writes_at_the_planned_level():
    """Over-classified is allowed, never under: the write takes the planned level."""
    with levelled(Over) as s:
        assert s.dispatch("storage.create", scope="work/pub", kind="lake").ok
        blocked = s.dispatch("over.fetch_all", n=3, to="pub.t")
        assert blocked.errors[0].code == "CLASSIFICATION_BLOCKED"  # confidential, as planned
        res = s.dispatch("over.fetch_all", n=3, to="pub.t", allow_classification="confidential")
        assert res.status is Status.SUCCESS, res.errors
        assert res.report["written"]["classification_override"]["value"] == "confidential"
        assert res.classification == "confidential"


class Skippy(Count):
    """Count to n, skipping a part of the source it cannot read; n below 0 fails."""

    module = "skippy"

    def batches(self, params, context):
        if params.n < 0:
            raise DeboxError(ErrorCategory.EXTERNAL, "SKIPPY_FAILED", "failed", "Retry.")
        yield pa.record_batch({"i": pa.array(range(params.n))})

    def source_warnings(self):
        return (Issue("PART_SKIPPED", "part 2 cannot be read and is skipped", "Fix part 2."),)


def test_source_warnings_reach_every_verb_and_the_cursor():
    """A source that met a problem without stopping (dataset's SQL fetch skips a table it
    cannot read) says so through `source_warnings`, asked once it is closed, as
    `source_report`: on every verb's result, a failed one's too, and on a cursor's close."""

    def codes(res) -> list[str]:
        return [w.code for w in res.warnings]

    spec = ModuleSpec("skippy", FetchConfig, Skippy.verbs())
    with inline_session(modules=(spec,)) as s:
        assert codes(s.dispatch("skippy.fetch_one", n=3)) == ["PART_SKIPPED"]
        assert codes(s.dispatch("skippy.fetch_all", n=3)) == ["PART_SKIPPED"]
        partial = s.dispatch("skippy.fetch_all", n=3, max_rows=1)
        assert partial.status is Status.PARTIAL
        assert codes(partial) == ["TRUNCATED", "PART_SKIPPED"]
        failed = s.dispatch("skippy.fetch_all", n=-1)
        assert failed.errors[0].code == "SKIPPY_FAILED" and codes(failed) == ["PART_SKIPPED"]
        opened = s.dispatch("skippy.fetch_many", n=3, size=2)
        assert opened.report["done"] is False
        assert codes(s.dispatcher.close_cursor(opened.run_id)) == ["PART_SKIPPED"]
        assert s.dispatch("storage.create", scope="work/pub", kind="lake").ok
        written = s.dispatch("skippy.fetch_all", n=3, to="pub.t")
        assert written.status is Status.SUCCESS, written.errors
        assert codes(written) == ["PART_SKIPPED"]
    with inline_session(modules=(debox_echo.MODULE,)) as s:  # by default a source has none
        assert s.dispatch("echo.fetch_all", n=2).warnings == ()


def test_opens_cursor_is_a_handler_class_variable():
    from pathlib import Path

    import debox.dispatch.dispatcher

    assert Handler.opens_cursor is False
    verbs = {v.name: v for v in Count.verbs()}
    assert verbs["plain.fetch_many"].opens_cursor is True
    assert not verbs["plain.fetch_one"].opens_cursor and not verbs["plain.fetch_all"].opens_cursor
    # the Dispatcher reads it from the handler: it never imports the fetch verbs
    source = Path(debox.dispatch.dispatcher.__file__).read_text(encoding="utf-8")
    assert "debox.dispatch.fetch" not in source


def test_a_session_dropped_on_another_thread_closes_at_the_next_top_level_dispatch():
    """The cyclic GC can run on any thread, a debox helper thread too: closing the dropped
    session's cursors there could stall that thread, so the close waits for a safe point."""
    import gc
    import threading

    session = inline_session(modules=(debox_echo.MODULE,))
    opened = session.dispatch("echo.fetch_many", n=9, size=2)
    assert opened.status is Status.SUCCESS, opened.errors
    dispatcher = session.dispatcher
    session.cycle = session  # only the cyclic GC can collect it now
    del session, opened
    other = threading.Thread(target=gc.collect)
    other.start()
    other.join(10)
    assert len(dispatcher._cursors) == 1  # still open: the GC thread only queued it
    with inline_session(modules=(debox_echo.MODULE,)) as later:
        assert later.dispatch("echo.fetch_all", n=1).status is Status.SUCCESS
    assert dispatcher._cursors == {}  # the next top-level dispatch closed it
