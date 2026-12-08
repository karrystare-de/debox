"""`Cursor`: a fetch_many cursor in a notebook or script, DB-API style."""

from __future__ import annotations

import gc
import json
import threading
from dataclasses import dataclass
from typing import Literal

import pyarrow as pa
import pytest

import debox_echo
from debox.api import Cursor, OperationError
from debox.contracts import Issue, Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.dispatch import FetchConfig, FetchHandler, Handler, ModuleSpec, Outcome, Request
from debox.testing import inline_session

NOTES: list[str] = []  # the effects applied in main
EVENTS: list[str] = []  # what the source did where it runs
HELD, RELEASE = threading.Event(), threading.Event()  # a source's close, held


@dataclass(frozen=True, kw_only=True)
class NoteParams(Params):
    text: str


class Note(Handler):
    """Keep a note (a main-side write)."""

    name = "tally.note"
    module = "tally"
    params_cls = NoteParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        NOTES.append(request.params.text)
        return Outcome(report={"noted": request.params.text})


@dataclass(frozen=True, kw_only=True)
class CollectParams(Params):
    run_id: str


class Collect(Handler):
    """Collect garbage inside a call, then say how a run stands (a child call)."""

    name = "tally.collect"
    module = "tally"
    params_cls = CollectParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        gc.collect()
        shown = self.context.dispatch("runs.show", run_id=request.params.run_id)
        return Outcome(report={"status": shown.report["status"], "notes": len(NOTES)})


@dataclass(frozen=True, kw_only=True)
class TallyParams(Params):
    n: int
    fail_at: int = -1  # the row where the source fails
    fail: Literal["source", "bug", "ctrl-c", "drift", "sneak"] = "source"
    close_fails: bool = False  # the source's own cleanup raises
    report_fails: bool = False  # the source's report fails (so does the cursor's close)
    hold_close: bool = False  # the source's close waits for RELEASE


def _fail(kind: str) -> BaseException:
    if kind == "bug":  # a driver's message can carry a secret
        return RuntimeError("connect failed: password=hunter2")
    if kind == "ctrl-c":
        return KeyboardInterrupt()
    return DeboxError(ErrorCategory.RESOURCE, "SOURCE_DOWN", "the source went away", "Retry.")


class Tally(FetchHandler):
    """Count to n in pairs, noting that it opened (a deferred write)."""

    module = "tally"
    source_cls = TallyParams

    @classmethod
    def plan(cls, params, planner):
        planner.defer("tally.note", text=f"opened {params.n}")

    def batches(self, params, context):
        self.report_fails = params.report_fails
        context.dispatch("tally.note", text=f"opened {params.n}")
        try:
            for start in range(0, params.n, 2):
                rows = pa.array(range(start, min(start + 2, params.n)))
                if start == params.fail_at and params.fail == "drift":
                    yield pa.record_batch({"j": rows})  # a second schema: a module's bug
                elif start == params.fail_at and params.fail == "sneak":
                    # a call plan() never declared, made while a later batch is read
                    context.dispatch("tally.collect", run_id="r").raise_for_error()
                elif start == params.fail_at:
                    raise _fail(params.fail)
                yield pa.record_batch({"i": rows})
        finally:
            EVENTS.append("closed")
            if params.hold_close:
                HELD.set()
                RELEASE.wait(10)
            if params.close_fails:
                raise RuntimeError("cleanup failed: password=hunter2")

    def source_report(self):
        if getattr(self, "report_fails", False):
            raise DeboxError(ErrorCategory.RESOURCE, "REPORT_DOWN", "no report", "Retry.")
        return {}


TALLY = ModuleSpec("tally", FetchConfig, (Note, Collect, *Tally.verbs()))


@pytest.fixture(autouse=True)
def _clean():
    NOTES.clear()
    EVENTS.clear()
    HELD.clear()
    RELEASE.clear()


def ids(table: pa.Table, column: str = "id") -> list[int]:
    return table.column(column).to_pylist()


def run_of(s, run_id: str) -> dict:
    return dict(s.dispatch("runs.show", run_id=run_id).raise_for_error().report)


def test_cursor_fetch_one_and_fetch_all_continue_position():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        cur = s.echo.fetch_many(n=10, size=4)
        assert isinstance(cur, Cursor)
        assert ids(cur.to_arrow()) == [0, 1, 2, 3]  # the first batch
        one = cur.fetch_one()
        assert ids(one) == [4] and one.column_names == ["id", "name"]
        assert ids(cur.fetch_many(2)) == [5, 6]
        assert ids(cur.fetch_all()) == [7, 8, 9]
        # done: as in DB-API, more fetches give empty tables, with the columns
        for empty in (cur.fetch_one(), cur.fetch_many(), cur.fetch_all()):
            assert empty.num_rows == 0 and empty.column_names == ["id", "name"]
        shown = run_of(s, cur.run_id)
        assert shown["status"] == "success"
        assert shown["result"]["metrics"] == {"rows": 10, "batches": 4}
        html = cur._repr_html_()
        assert "<table>" in html and "done" in html and "10 rows" in html
        assert "done" in repr(cur)
        cur.close()  # nothing left to close


def test_cursor_close_applies_effects_and_finishes_one_run():
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=7, size=2)
        assert ids(cur.to_arrow(), "i") == [0, 1]
        assert ids(cur.fetch_many(), "i") == [2, 3]
        assert NOTES == []  # deferred in the runtime: applied when the cursor closes
        assert run_of(s, cur.run_id)["status"] == "running"
        assert "open" in cur._repr_html_()
        cur.close()
        assert NOTES == ["opened 7"]
        cur.close()  # a second close does nothing
        assert NOTES == ["opened 7"]
        shown = run_of(s, cur.run_id)
        assert shown["status"] == "success"
        assert shown["result"]["metrics"] == {"rows": 4, "batches": 2}
        (child,) = shown["children"]  # the effect, recorded under the cursor's run
        assert child["operation"].strip() == "tally.note"
        top = s.dispatch("runs.recent", limit=20, top_level=True).report["runs"]
        assert [r["operation"] for r in top] == ["tally.fetch_many"]
        with pytest.raises(OperationError) as e:
            cur.fetch_many()
        assert e.value.code == "CURSOR_CLOSED" and "fetch_many" in e.value.hint

        with s.tally.fetch_many(n=7, size=2) as again:  # a context manager closes it too
            assert ids(again.fetch_one(), "i") == [2]
        assert NOTES == ["opened 7", "opened 7"]
        assert run_of(s, again.run_id)["result"]["metrics"] == {"rows": 3, "batches": 2}


def test_cursor_gc_closes():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        cur = s.echo.fetch_many(n=9, size=2)
        run_id = cur.run_id
        temps = s.context.temp / "scopes"
        assert len(list(temps.iterdir())) == 1  # an open cursor keeps its temp folder
        del cur
        gc.collect()
        shown = run_of(s, run_id)
        assert shown["status"] == "success"
        assert shown["result"]["summary"] == {"opened": 1, "closed": 1, "yielded": 1}
        assert shown["result"]["metrics"] == {"rows": 2, "batches": 1}
        assert list(temps.iterdir()) == []
        assert s.dispatcher.next_batch(run_id).errors[0].code == "CURSOR_NOT_FOUND"


def test_session_close_closes_open_cursors():
    s = inline_session(modules=(debox_echo.MODULE,))
    a = s.echo.fetch_many(n=9, size=2)
    b = s.echo.fetch_many(n=9, size=4)
    temps = s.context.temp / "scopes"
    assert len(list(temps.iterdir())) == 2
    s.close()
    assert list(temps.iterdir()) == []
    a.close()  # closing after the session closed does nothing
    with pytest.raises(OperationError) as e:
        b.fetch_many()
    assert e.value.code == "CURSOR_NOT_FOUND" and e.value.hint
    with inline_session(modules=(debox_echo.MODULE,)) as again:
        for cur in (a, b):
            shown = run_of(again, cur.run_id)
            assert shown["status"] == "success"
            assert shown["result"]["summary"]["closed"] == 1


def temps_of(s) -> list:
    folder = s.context.temp / "scopes"
    return list(folder.iterdir()) if folder.exists() else []


def batch_files(s) -> set[str]:
    (scope,) = temps_of(s)
    return {p.name for p in scope.glob("value-*.arrow")}


def test_a_released_batch_has_its_file_removed_at_the_next_step():
    """A long cursor does not fill the disk: once a batch's table is released its file goes,
    at the cursor's next step (a finalizer only queues it, never removes it there)."""
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        cur = s.echo.fetch_many(n=40, size=2)
        seen = batch_files(s)
        assert len(seen) == 1
        for _ in range(5):
            cur.fetch_many()  # the cursor lets go of the batch before it
            gc.collect()
            files = batch_files(s)
            assert len(files) == 2, files  # the released one is still there until a step
            seen |= files
        assert len(seen) == 6  # one file per batch, each gone a step after its release
        held = cur.to_arrow()  # a batch still used keeps its file
        cur.fetch_many()
        cur.fetch_many()
        assert ids(held) == [10, 11] and len(batch_files(s)) == 3
        cur.close()
        assert temps_of(s) == []


def test_gc_close_waits_for_the_next_top_level_call():
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=9, size=2)
        run_id = cur.run_id
        gc.disable()  # only the collection inside the call below frees the cursor
        try:
            holder: list = [cur]
            holder.append(holder)  # a cycle: only the cyclic GC frees it
            del cur, holder
            inside = s.dispatch("tally.collect", run_id=run_id)
        finally:
            gc.enable()
        # collected in the middle of a call: nothing ran there, the run is still open
        assert inside.ok, inside.errors
        assert dict(inside.report) == {"status": "running", "notes": 0}
        assert NOTES == []
        shown = run_of(s, run_id)  # the next top-level call closes it first
        assert shown["status"] == "success"
        assert NOTES == ["opened 9"] and EVENTS == ["closed"]
        assert temps_of(s) == []


def test_a_dropped_session_closes_when_dropped_not_inside_another_sessions_call():
    """A session nobody names, dropped with its open cursor, closes right where it is dropped
    (it is in no reference cycle), never later inside another session's call when the cyclic
    GC happens to run there (the probe from the PR 4.2 review)."""
    with inline_session(modules=(TALLY,)) as a:
        gc.disable()  # only a collection inside a's call could free a cycle
        try:
            cur = inline_session(modules=(TALLY,)).tally.fetch_many(n=9, size=2)
            run_id = cur.run_id
            del cur  # the cursor and its session go here, outside any call
            assert NOTES == ["opened 9"] and EVENTS == ["closed"]
            inside = a.dispatch("tally.collect", run_id=run_id)
        finally:
            gc.enable()
        assert inside.ok, inside.errors
        assert dict(inside.report) == {"status": "success", "notes": 1}  # nothing new inside


def test_a_session_collected_inside_a_call_closes_at_the_next_safe_point():
    """A session caught in a reference cycle is freed by the cyclic GC, which may run in the
    middle of another session's call: it is closed at the next top-level call instead."""
    with inline_session(modules=(TALLY,)) as a:
        b = inline_session(modules=(TALLY,))
        cur = b.tally.fetch_many(n=9, size=2)
        run_id = cur.run_id
        gc.disable()
        try:
            holder: list = [b, cur]
            holder.append(holder)  # a cycle: only the cyclic GC frees it
            del b, cur, holder
            inside = a.dispatch("tally.collect", run_id=run_id)
        finally:
            gc.enable()
        assert inside.ok, inside.errors
        assert dict(inside.report) == {"status": "running", "notes": 0}  # nothing ran inside
        assert NOTES == []
        shown = run_of(a, run_id)  # a's next call closes b first
        assert shown["status"] == "success"
        assert NOTES == ["opened 9"] and EVENTS == ["closed"]


def test_a_cursor_released_with_a_reason_says_it_at_its_next_step():
    """An executor that closes a cursor on its own (a runtime's idle watch) releases it with
    the reason: the next safe point closes it, effects applied and run finished, and a later
    step on the id says why it is gone instead of a bare CURSOR_NOT_FOUND."""
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=9, size=2)
        reason = Issue(
            "CURSOR_NOT_FOUND",
            f"cursor {cur.run_id} was closed: it got no request for a while",
            "Open a new one.",
            ErrorCategory.NOT_FOUND,
        )
        s.dispatcher.release_cursor(cur.run_id, reason)
        assert NOTES == []  # only queued
        with pytest.raises(OperationError) as e:
            cur.fetch_many()  # its safe point closes the cursor, then the step says why
        assert (e.value.code, e.value.message, e.value.hint) == (
            reason.code,
            reason.message,
            reason.hint,
        )
        assert NOTES == ["opened 9"] and EVENTS == ["closed"]
        assert run_of(s, cur.run_id)["status"] == "success"
        cur.close()  # gone already: nothing to close, nothing raised
        other = s.tally.fetch_many(n=9, size=2)  # a cursor closed without a reason
        other.close()
        bare = s.dispatcher.next_batch(other.run_id).errors[0]
        assert bare.code == "CURSOR_NOT_FOUND" and bare.message != reason.message


def test_a_safe_point_close_learns_whether_the_cursor_was_open():
    """The closes at a safe point (released cursors, a session closing) close a cursor only
    if it is still open, and learn whether it was without reading a not-found result."""
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=9, size=2)
        closed = s.dispatcher._close_open(cur.run_id)
        assert closed is not None and closed.ok and closed.run_id == cur.run_id
        assert s.dispatcher._close_open(cur.run_id) is None  # closed already
        assert s.dispatcher._close_open("01JNEVEROPENED0000000000000") is None
        cur.close()  # gone already: nothing raised


def test_cursor_keeps_its_session_alive():
    cur = inline_session(modules=(debox_echo.MODULE,)).echo.fetch_many(n=9, size=2)
    gc.collect()  # the session nobody names is not collected while its cursor lives
    assert ids(cur.fetch_many()) == [2, 3]
    cur.close()
    del cur
    gc.collect()


def test_session_close_applies_cursor_effects():
    s = inline_session(modules=(TALLY,))
    cur = s.tally.fetch_many(n=9, size=2)
    assert NOTES == []
    s.close()
    assert NOTES == ["opened 9"] and EVENTS == ["closed"]
    with inline_session(modules=(TALLY,)) as again:
        shown = run_of(again, cur.run_id)
        assert shown["status"] == "success"
        assert shown["result"]["metrics"] == {"rows": 2, "batches": 1}


def test_source_failing_mid_cursor_fails_its_run_and_applies_effects():
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=9, size=2, fail_at=4)
        assert ids(cur.fetch_many(), "i") == [2, 3]
        with pytest.raises(OperationError) as e:
            cur.fetch_many()
        assert e.value.code == "SOURCE_DOWN" and e.value.hint
        assert NOTES == ["opened 9"]  # what it deferred until then is still applied
        assert EVENTS == ["closed"] and temps_of(s) == []
        shown = run_of(s, cur.run_id)
        assert shown["status"] == "failed"
        assert shown["result"]["metrics"] == {"rows": 4, "batches": 2}
        assert [c["operation"].strip() for c in shown["children"]] == ["tally.note"]
        empty = cur.fetch_many()  # done: an empty table with the columns, as in DB-API
        assert empty.num_rows == 0 and empty.column_names == ["i"]
        assert cur.to_arrow().num_rows == 0  # what the last fetch returned
        cur.close()


def test_next_batch_cannot_reach_an_operation_the_plan_did_not_grant():
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=9, size=2, fail_at=4, fail="sneak")
        assert ids(cur.fetch_many(), "i") == [2, 3]
        with pytest.raises(OperationError) as e:
            cur.fetch_many()  # the batch that asks for tally.collect
        assert e.value.code == "NOT_GRANTED" and e.value.hint
        assert NOTES == ["opened 9"]  # the effects granted so far are applied
        assert EVENTS == ["closed"] and temps_of(s) == []
        shown = run_of(s, cur.run_id)
        assert shown["status"] == "failed"
        assert [c["operation"].strip() for c in shown["children"]] == ["tally.note"]
        cur.close()


def test_source_failing_in_first_batch():
    with inline_session(modules=(TALLY,)) as s:
        with pytest.raises(OperationError) as e:
            s.tally.fetch_many(n=9, size=2, fail_at=0)
        assert e.value.code == "SOURCE_DOWN"
        assert NOTES == ["opened 9"] and EVENTS == ["closed"] and temps_of(s) == []
        assert run_of(s, e.value.result.run_id)["status"] == "failed"
        assert s.dispatcher.next_batch(e.value.result.run_id).errors[0].code == ("CURSOR_NOT_FOUND")


def test_source_bug_shows_only_its_type():
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=9, size=2, fail_at=2, fail="bug")
        with pytest.raises(OperationError) as e:
            cur.fetch_many()
        assert e.value.code == "UNEXPECTED_ERROR" and "RuntimeError" in e.value.message
        assert "hunter2" not in str(e.value) and "hunter2" not in e.value.result.to_json()
        assert NOTES == ["opened 9"]
        shown = run_of(s, cur.run_id)
        assert shown["status"] == "failed" and "hunter2" not in json.dumps(shown)
        one = s.dispatch("tally.fetch_one", n=9, fail_at=0, fail="bug")
        assert [x.code for x in one.errors] == ["UNEXPECTED_ERROR"]
        assert "hunter2" not in one.to_json()


def test_source_not_closed_is_a_warning():
    with inline_session(modules=(TALLY,)) as s:
        one = s.dispatch("tally.fetch_one", n=9, close_fails=True)
        assert one.status is Status.SUCCESS and ids(one.value, "i") == [0]
        (w,) = one.warnings
        assert w.code == "SOURCE_NOT_CLOSED" and "RuntimeError" in w.message and w.hint
        assert "hunter2" not in one.to_json()

        cur = s.tally.fetch_many(n=9, size=2, close_fails=True)
        with pytest.warns(UserWarning, match="SOURCE_NOT_CLOSED"):
            cur.close()
        assert NOTES == ["opened 9", "opened 9"]  # fetch_one's and the cursor's
        assert "hunter2" not in json.dumps(run_of(s, cur.run_id))

        # left open until the session ends: the dispatcher's close still reports it
        s.tally.fetch_many(n=9, size=2, close_fails=True)
        problems = s.dispatcher.close()
        assert [p.code for p in problems] == ["SOURCE_NOT_CLOSED"]


def test_failed_read_keeps_the_close_problem():
    # a source that changes its schema fails the read while it is still open
    with inline_session(modules=(TALLY,)) as s:
        for op, params in (("tally.fetch_many", {"size": 4}), ("tally.fetch_all", {})):
            res = s.dispatch(op, n=9, fail_at=2, fail="drift", close_fails=True, **params)
            assert res.status is Status.FAILED, op
            assert [e.code for e in res.errors] == ["SCHEMA_CHANGED"], op
            assert res.errors[0].hint
            assert [w.code for w in res.warnings] == ["SOURCE_NOT_CLOSED"], op
        assert EVENTS == ["closed", "closed"] and temps_of(s) == []


def test_ctrl_c_in_a_batch_cancels_the_run_and_drops_its_effects():
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=9, size=2, fail_at=4, fail="ctrl-c")
        with pytest.raises(KeyboardInterrupt):
            cur.fetch_many(4)
        assert NOTES == []  # an interrupted cursor applies nothing
        assert EVENTS == ["closed"] and temps_of(s) == []
        assert run_of(s, cur.run_id)["status"] == "cancelled"
        with pytest.raises(OperationError) as e:
            cur.fetch_many()
        assert e.value.code == "CURSOR_NOT_FOUND"
        cur.close()  # nothing left to close


def test_with_block_error_is_not_hidden_by_a_failing_close():
    with inline_session(modules=(TALLY,)) as s:
        with (
            pytest.raises(ValueError, match="in the block"),
            pytest.warns(UserWarning, match="REPORT_DOWN"),
            s.tally.fetch_many(n=9, size=2, report_fails=True),
        ):
            raise ValueError("in the block")
        cur = s.tally.fetch_many(n=9, size=2, report_fails=True)
        with pytest.raises(OperationError) as e:
            cur.close()  # with nothing else in flight, a failed close raises
        assert e.value.code == "REPORT_DOWN"
        assert NOTES == ["opened 9", "opened 9"]  # effects applied all the same


def test_overlapping_closes_finish_the_run_once():
    with inline_session(modules=(TALLY,)) as s:
        opened = s.dispatch("tally.fetch_many", n=9, size=2, hold_close=True)
        cursor = opened.report["cursor"]
        first: dict = {}
        closer = threading.Thread(
            target=lambda: first.update(result=s.dispatcher.close_cursor(cursor))
        )
        closer.start()
        try:
            assert HELD.wait(10)  # the first close is in the source's cleanup
            second = s.dispatcher.close_cursor(cursor)
            meanwhile = run_of(s, cursor)["status"]
        finally:
            RELEASE.set()
            closer.join(10)
        assert second.errors[0].code == "CURSOR_NOT_FOUND"
        assert meanwhile == "running"  # the second close did not finish the run
        assert first["result"].status is Status.SUCCESS
        assert run_of(s, cursor)["status"] == "success"
        assert NOTES == ["opened 9"]
