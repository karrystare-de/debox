"""Cursors in a runtime (Task 15c): `fetch_many` opens a cursor that stays open in its worker
across calls, holding the worker, the runtime's use lock and the call's temp scope until it
closes, by `close`, by running out, by its owner dropping it, by its session closing, or by
idling for `cursor_idle_s`.

The worker is the fake one from `executor_helpers` (the real worker loop on a thread, or one
that misbehaves on purpose); one test starts the real `python -m debox.worker`."""

from __future__ import annotations

import gc
import os
import threading

import pytest
from tests.unit.runtimes.executor_helpers import (  # noqa: F401 (pytest fixtures)
    after,
    exec_d_fixture,
    make_exec_d_fixture,
    shown,
    spawns_fixture,
    temps,
)
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    checkout_fixture,
    err,
    free,
    ok,
    storage_fixture,
)

from debox.api import Cursor, OperationError
from debox.contracts import Status
from debox.dispatch import channel as channel_module
from debox.runtimes import process as process_module
from debox.runtimes.configs import RuntimesConfig
from debox.storage import procs, scopes
from debox.worker import __main__ as worker_main


def ids(table) -> list[int]:
    return table.column("id").to_pylist()


def found(d) -> list[str]:
    """The echo artifacts registered (a top-level call: a safe point)."""
    return [a["name"] for a in ok(d.dispatch("artifacts.find", type="echo"))["artifacts"]]


def batch_files(d) -> set[str]:
    return {p.name for p in scopes.temp_root(d.tenant).rglob("value-*.arrow")}


def warned(d, run_id: str) -> list[str]:
    return [w["code"] for w in shown(d, run_id)["result"]["warnings"]]


def releases(d, monkeypatch) -> threading.Event:
    """An event set each time something hands the Dispatcher a cursor to close (the idle
    watch does, from its own thread)."""
    released = threading.Event()
    release = d.release_cursor

    def releasing(cursor_id, reason=None):
        release(cursor_id, reason)
        released.set()

    monkeypatch.setattr(d, "release_cursor", releasing)
    return released


def open_record(d, cursor_id: str):
    """The executor's own record of an open cursor (for the edge cases a test drives
    directly)."""
    return d._executor._cursors[cursor_id]


# -- opening, stepping and closing through the Dispatcher -------------------------------------


def test_a_cursor_stays_open_in_its_worker_until_it_is_closed(d, spawns):
    res = d.dispatch("echo.fetch_many", n=7, size=2, register="early")
    report = ok(res)
    cursor = report["cursor"]
    assert (cursor, report["done"]) == (res.run_id, False)
    assert (report["runtime"], report["installed"]) == ("default", "echo")
    assert len(report["ticket_id"]) == 26
    assert ids(res.value) == [0, 1]
    (proc,) = spawns.started
    assert proc.poll() is None  # the worker keeps the cursor open
    assert found(d) == []  # deferred: applied when the cursor closes
    assert shown(d, cursor)["status"] == "running"
    assert ids(d.next_batch(cursor).value) == [2, 3]
    assert ids(d.next_batch(cursor).value) == [4, 5]
    step = d.next_batch(cursor, 1)  # a request names its own size
    assert ids(step.value) == [6] and ok(step)["done"] is False
    closed = d.close_cursor(cursor)
    assert ok(closed)["done"] is True and closed.report["closed"] == 1  # the source closed
    assert found(d) == ["early"]  # applied once, at the close
    run = shown(d, cursor)
    assert run["status"] == "success"
    assert run["result"]["metrics"] == {"rows": 7, "batches": 4}
    assert spawns.started == [proc] and proc.gone  # one worker served the whole cursor
    assert d.close_cursor(cursor).errors[0].code == "CURSOR_NOT_FOUND"  # closing twice
    assert found(d) == ["early"]  # ...applies nothing twice
    after(d)


def test_the_batch_the_source_runs_out_in_closes_the_cursor(d, spawns):
    cursor = ok(d.dispatch("echo.fetch_many", n=3, size=2))["cursor"]
    last = d.next_batch(cursor)
    assert ids(last.value) == [2] and ok(last)["done"] is True
    assert shown(d, cursor)["status"] == "success"
    (proc,) = spawns.started
    assert proc.gone
    assert d.next_batch(cursor).errors[0].code == "CURSOR_NOT_FOUND"
    after(d)


def test_a_cursor_whose_first_batch_is_its_last_closes_at_once(d, spawns):
    res = d.dispatch("echo.fetch_many", n=2, size=5)
    assert ok(res)["done"] is True and ids(res.value) == [0, 1]
    assert shown(d, res.run_id)["status"] == "success"
    (proc,) = spawns.started
    assert proc.gone
    after(d)


def test_a_cursor_ticket_refused_before_it_opens_gets_its_result_first(d, spawns, monkeypatch):
    """A cursor ticket's first message may be its result: the worker refused it (here a
    stale runtime) before any batch."""
    monkeypatch.setattr(worker_main, "debox_version", lambda: "0.0.0-other")
    res = d.dispatch("echo.fetch_many", n=9, size=2)
    e = err(res, "RUNTIME_STALE")
    assert "debox runtimes reset default" in e.hint
    assert res.report["done"] is True and res.value is None
    (proc,) = spawns.started
    assert proc.gone
    assert d.next_batch(res.run_id).errors[0].code == "CURSOR_NOT_FOUND"
    after(d)


def test_a_source_that_fails_before_its_first_batch_keeps_its_effects(d, spawns):
    res = d.dispatch("echo.fetch_many", n=9, size=2, register="early", fault="fail", fault_at=0)
    err(res, "ECHO_SOURCE_FAILED")
    assert found(d) == ["early"]  # what it deferred until then is still applied
    assert shown(d, res.run_id)["status"] == "failed"
    (proc,) = spawns.started
    assert proc.gone
    after(d)


def test_a_source_that_fails_mid_cursor_closes_it_failed_with_its_effects(d, spawns):
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2, register="early", fault="fail"))[
        "cursor"
    ]
    e = err(d.next_batch(cursor), "ECHO_SOURCE_FAILED")
    assert e.hint
    assert found(d) == ["early"]
    assert shown(d, cursor)["status"] == "failed"
    (proc,) = spawns.started
    assert proc.gone
    after(d)


# -- what main refuses, and what stops a cursor --------------------------------------------------


# batch file names that are not a plain name inside the temp scope
outside_the_scope = pytest.mark.parametrize(
    "name",
    ["../value-x.arrow", os.path.abspath("value-x.arrow"), "value-\0x.arrow"],
    ids=["dot-dot", "absolute", "nul"],
)


@outside_the_scope
def test_a_batch_outside_the_temp_scope_is_refused_and_closes_the_cursor(d, spawns, name):
    spawns.mode, spawns.arg = "cursor-bad-batch", name
    res = d.dispatch("echo.fetch_many", n=9, size=2, register="early")
    err(res, "VALUE_NOT_IN_TEMP")
    assert res.report["done"] is True and res.value is None
    assert shown(d, res.run_id)["status"] == "failed"
    assert found(d) == ["early"]  # what it deferred until then is still applied
    (proc,) = spawns.started
    assert proc.gone and proc.poll() == 0  # asked to close, it answered and exited
    after(d)


@outside_the_scope
def test_a_later_batch_outside_the_temp_scope_closes_the_cursor_failed(d, spawns, name):
    spawns.mode, spawns.arg = "cursor-bad-second-batch", name
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2, register="early"))["cursor"]
    step = d.next_batch(cursor)
    err(step, "VALUE_NOT_IN_TEMP")
    assert step.report["done"] is True and step.value is None
    assert shown(d, cursor)["status"] == "failed"
    assert found(d) == ["early"]  # its effects still apply
    (proc,) = spawns.started
    assert proc.gone and proc.poll() == 0  # asked to close, it answered and exited
    assert d.next_batch(cursor).errors[0].code == "CURSOR_NOT_FOUND"
    after(d)


def test_a_worker_that_dies_mid_cursor_fails_it_and_frees_everything(d, spawns, capsys):
    spawns.mode = "cursor-crash"
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    e = err(d.next_batch(cursor), "RUNTIME_CRASHED")
    assert e.hint.startswith("What the worker printed is above, on stderr")
    assert "debox runtimes check default" in e.hint
    assert "worker: something broke mid-cursor" in capsys.readouterr().err
    assert shown(d, cursor)["status"] == "failed"
    (proc,) = spawns.started
    assert proc.gone
    assert d.next_batch(cursor).errors[0].code == "CURSOR_NOT_FOUND"
    after(d)


def test_ctrl_c_during_a_batch_kills_the_worker_and_cancels_the_run(d, spawns):
    spawns.mode = "cursor-ctrl-c"
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    with pytest.raises(KeyboardInterrupt):
        d.next_batch(cursor)
    (proc,) = spawns.started
    assert proc.killed.is_set() and proc.gone
    assert shown(d, cursor)["status"] == "cancelled"
    assert d.next_batch(cursor).errors[0].code == "CURSOR_NOT_FOUND"  # dropped
    after(d)


class InterruptedWait:
    """A cursor's lock that another thread holds, with Ctrl-C pressed while main waits for
    it. On Windows Ctrl-C is raised only as a wait for a lock returns, so a wait that got the
    lock would raise with the lock held and nobody to let it go: main may only try for it,
    and any wait is refused here."""

    def __init__(self, lock: threading.Lock) -> None:
        self.lock = lock
        self.waits = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.waits += 1
        if self.waits > 1:
            raise KeyboardInterrupt  # Ctrl-C, felt between two tries
        if blocking:
            raise AssertionError("main waited for the cursor's lock instead of trying for it")
        return self.lock.acquire(blocking, timeout)

    def release(self) -> None:
        self.lock.release()

    def __enter__(self) -> InterruptedWait:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def test_ctrl_c_while_a_step_waits_for_the_cursor_goes_through(d, spawns):
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    record = open_record(d, cursor)
    lock = record.lock
    held, let_go = threading.Event(), threading.Event()

    def holding() -> None:  # the idle watch, say, closing the worker side
        with lock:
            held.set()
            let_go.wait(10)

    holder = threading.Thread(target=holding)
    holder.start()
    assert held.wait(10)
    record.lock = InterruptedWait(lock)
    try:
        with pytest.raises(KeyboardInterrupt):
            d.next_batch(cursor)
    finally:
        record.lock = lock
        let_go.set()
        holder.join(10)
    assert shown(d, cursor)["status"] == "cancelled"


def test_a_released_batch_has_its_file_removed_at_the_next_step(d):
    cur = Cursor(d, d.dispatch("echo.fetch_many", n=40, size=2))
    seen = batch_files(d)
    assert len(seen) == 1
    for _ in range(5):
        cur.fetch_many()  # the cursor lets go of the batch before it
        gc.collect()
        files = batch_files(d)
        assert len(files) == 2, files  # the released one stays until the next step
        seen |= files
    assert len(seen) == 6  # one file per batch, each gone a step after its release
    cur.close()
    after(d)


# -- a runtime with an open cursor --------------------------------------------------------------


def test_a_runtime_with_an_open_cursor_is_busy_until_it_closes(make_exec_d):
    d = make_exec_d(runtimes=RuntimesConfig(busy_wait_s=0.2))
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    e = err(d.dispatch("runtimes.install", name="default", features=["db"]), "RUNTIME_BUSY")
    assert "in use (1 call or open cursor)" in e.message
    assert "close its open cursors" in e.hint
    ok(d.close_cursor(cursor))
    assert ok(d.dispatch("runtimes.install", name="default", features=["db"]))["features"] == [
        "db",
        "echo",
    ]


# -- closing without close() ----------------------------------------------------------------------


def test_abandoned_cursor_frees_runtime(d, spawns):
    """A notebook drops an open cursor (Review Focus 3): the next safe point closes its
    source, applies its effects, finishes its run, stops its worker and frees the runtime."""
    cur = Cursor(d, d.dispatch("echo.fetch_many", n=9, size=2, register="early"))
    run_id = cur.run_id
    (proc,) = spawns.started
    del cur
    gc.collect()
    assert proc.poll() is None  # the GC only queued it
    assert found(d) == ["early"]  # the next call is a safe point: closed first
    run = shown(d, run_id)
    assert run["status"] == "success"
    assert run["result"]["summary"]["closed"] == 1  # its source was closed
    assert proc.gone
    after(d)


def test_a_cursor_dropped_as_its_session_closes_frees_runtime(make_exec_d, spawns):
    d = make_exec_d()
    cur = Cursor(d, d.dispatch("echo.fetch_many", n=9, size=2, register="early"))
    run_id = cur.run_id
    del cur
    gc.collect()
    assert d.close() == []  # no other call came: closing is the safe point
    (proc,) = spawns.started
    assert proc.gone
    again = make_exec_d()
    assert shown(again, run_id)["status"] == "success"
    assert found(again) == ["early"]
    after(again)


def test_closing_the_dispatcher_closes_open_cursors_with_their_effects(make_exec_d, spawns):
    d = make_exec_d()
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2, register="early"))["cursor"]
    assert d.close() == []
    (proc,) = spawns.started
    assert proc.gone
    again = make_exec_d()
    assert shown(again, cursor)["status"] == "success"
    assert found(again) == ["early"]
    after(again)


def test_the_executor_abandons_a_cursor_still_open_when_it_closes(d, spawns):
    """What the Dispatcher did not close before the executor (it closes its cursors first)
    is abandoned: worker stopped, runtime freed, temp scope left to the closing sweep, its
    effects dropped, and nothing raised."""
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2, register="early"))["cursor"]
    d._executor.close()
    (proc,) = spawns.started
    assert proc.gone
    free("default")
    assert len(temps(d)) == 1  # the session's closing sweep takes it
    d._executor.close()  # twice does nothing
    assert d.next_batch(cursor).status is Status.FAILED
    assert found(d) == []  # its effects were dropped


def test_closing_the_executor_raises_nothing_when_a_worker_will_not_stop(
    d, spawns, monkeypatch, caplog
):
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    record = open_record(d, cursor)
    stop = record.worker.channel.stop

    def refusing():
        raise OSError("access denied")

    monkeypatch.setattr(record.worker.channel, "stop", refusing)
    d._executor.close()  # nothing raised: the type is logged
    assert "OSError" in caplog.text and "access denied" not in caplog.text
    free("default")  # the runtime is freed all the same
    monkeypatch.setattr(record.worker.channel, "stop", stop)  # it stops after all
    record.worker.stop()
    (proc,) = spawns.started
    assert proc.gone  # killed, reaped, and main's ends of its pipes closed


def test_closing_the_executor_does_not_wait_for_ever_for_a_cursor_lock_nobody_holds(
    d, spawns, monkeypatch, caplog
):
    """A cursor's lock still held by a thread that is gone (one Ctrl-C hit the instant it
    got the lock, say) does not hang closing: the wait for it is bounded, and the cursor is
    dropped without it."""
    monkeypatch.setattr(process_module, "JOIN_S", 0.2)
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    record = open_record(d, cursor)
    gone = threading.Thread(target=record.lock.acquire)
    gone.start()
    gone.join(10)
    assert record.lock.locked()  # and nobody will let it go
    closing = threading.Thread(target=d._executor.close, daemon=True)
    closing.start()
    try:
        closing.join(10)
        assert not closing.is_alive()
    finally:
        if closing.is_alive():  # hung: let it end, so the session can close after the test
            record.lock.release()
            closing.join(10)
    (proc,) = spawns.started
    assert proc.gone
    free("default")
    assert "still held" in caplog.text and cursor in caplog.text
    assert d.next_batch(cursor).status is Status.FAILED  # the cursor is gone


# -- the idle watch -------------------------------------------------------------------------------


def test_a_cursor_whose_idle_watch_cannot_start_leaves_nothing_running(d, spawns, monkeypatch):
    start = threading.Thread.start

    def refusing(thread):
        if thread.name == "debox-cursor-idle":
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", refusing)
    res = d.dispatch("echo.fetch_many", n=9, size=2)
    err(res, "UNEXPECTED_ERROR")
    assert shown(d, res.run_id)["status"] == "failed"
    (proc,) = spawns.started
    assert proc.gone  # stopped as at any other failure to open
    after(d)  # the runtime is free and the temp scope gone


def test_ctrl_c_just_after_the_idle_watch_starts_ends_it(d, spawns, monkeypatch):
    """Ctrl-C while a cursor opens, its idle watch already started: the open goes as at any
    other Ctrl-C, and the watch ends at once instead of sleeping out cursor_idle_s."""
    start = threading.Thread.start
    watches = []

    def interrupted(thread):
        start(thread)
        if thread.name == "debox-cursor-idle":
            watches.append(thread)
            raise KeyboardInterrupt

    monkeypatch.setattr(threading.Thread, "start", interrupted)
    with pytest.raises(KeyboardInterrupt):
        d.dispatch("echo.fetch_many", n=9, size=2)
    (watch,) = watches
    watch.join(5)
    assert not watch.is_alive()
    (proc,) = spawns.started
    assert proc.gone
    after(d)


def test_idle_cursor_closed_and_effects_applied(make_exec_d, spawns, monkeypatch):
    d = make_exec_d(runtimes=RuntimesConfig(cursor_idle_s=0.2))
    released = releases(d, monkeypatch)
    cur = Cursor(d, d.dispatch("echo.fetch_many", n=9, size=2, register="early"))
    cursor = cur.run_id
    assert released.wait(10)  # no request for cursor_idle_s: the idle watch closed it
    (proc,) = spawns.started
    assert proc.gone  # the worker is gone at once (its secrets with it)...
    free("default")  # ...and the runtime is free: a change does not wait for it
    other = make_exec_d()  # nothing on the watch's thread applied or recorded anything
    assert shown(other, cursor)["status"] == "running" and found(other) == []
    assert found(d) == ["early"]  # the next safe point applies its effects
    run = shown(d, cursor)
    assert run["status"] == "success"
    assert run["result"]["metrics"] == {"rows": 2, "batches": 1}
    assert warned(d, cursor) == ["CURSOR_IDLE_CLOSED"]
    with pytest.raises(OperationError) as e:
        cur.fetch_many()  # the user's next fetch says what happened
    assert e.value.code == "CURSOR_NOT_FOUND"
    assert "no request for 0.2 s" in e.value.message
    assert "cursor_idle_s" in e.value.hint and f"debox runs show {cursor}" in e.value.hint
    cur.close()  # closed already: nothing to do, nothing raised
    assert found(d) == ["early"]
    after(d)


def test_idle_cursor_closed_at_its_own_next_step(make_exec_d, spawns, monkeypatch):
    """The user's next fetch is the safe point: it closes the idle cursor first (effects
    applied, run finished), then says why the cursor is gone."""
    d = make_exec_d(runtimes=RuntimesConfig(cursor_idle_s=0.2))
    released = releases(d, monkeypatch)
    cur = Cursor(d, d.dispatch("echo.fetch_many", n=9, size=2, register="early"))
    assert released.wait(10)
    with pytest.raises(OperationError) as e:
        cur.fetch_many()
    assert e.value.code == "CURSOR_NOT_FOUND" and "cursor_idle_s" in e.value.hint
    assert shown(d, cur.run_id)["status"] == "success"
    assert found(d) == ["early"]
    after(d)


def test_one_idle_watch_serves_a_cursor_and_each_request_moves_its_deadline(d):
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    record = open_record(d, cursor)
    watch = record.watch
    assert watch.is_alive() and watch.name == "debox-cursor-idle"
    for _ in range(2):
        record.last_request = 0.0  # long ago: the request below moves it to now
        ok(d.next_batch(cursor))
        assert record.last_request > 0.0
    assert record.watch is watch  # one thread for the whole cursor, not one per request
    ok(d.close_cursor(cursor))
    watch.join(5)
    assert not watch.is_alive()


@pytest.mark.parametrize("how", ["close", "run-out", "crash", "ctrl-c", "abandon", "idle"])
def test_the_idle_watch_ends_however_its_cursor_closes(make_exec_d, spawns, monkeypatch, how):
    d = make_exec_d(runtimes=RuntimesConfig(cursor_idle_s=0.2 if how == "idle" else 600))
    released = releases(d, monkeypatch)
    spawns.mode = {"crash": "cursor-crash", "ctrl-c": "cursor-ctrl-c"}.get(how, "serve")
    cursor = ok(d.dispatch("echo.fetch_many", n=3 if how == "run-out" else 9, size=2))["cursor"]
    watch = open_record(d, cursor).watch
    assert watch.is_alive()
    if how == "close":
        ok(d.close_cursor(cursor))
    elif how == "run-out":
        assert ok(d.next_batch(cursor))["done"] is True
    elif how == "crash":
        err(d.next_batch(cursor), "RUNTIME_CRASHED")
    elif how == "ctrl-c":
        with pytest.raises(KeyboardInterrupt):
            d.next_batch(cursor)
    elif how == "abandon":
        d._executor.close()
    else:
        assert released.wait(10)
    watch.join(5)
    assert not watch.is_alive()


def test_an_idle_wake_during_a_step_does_nothing(d, spawns):
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    record = open_record(d, cursor)
    record.last_request -= 10_000  # its deadline is long past
    with record.lock:  # a step is in progress
        woke = threading.Thread(target=d._executor._on_idle, args=(record,))
        woke.start()
        woke.join(10)
        assert not woke.is_alive()  # it did not wait for the step
    assert record.kept is None  # nothing closed
    (proc,) = spawns.started
    assert proc.poll() is None
    step = d.next_batch(cursor)
    assert ok(step)["done"] is False and ids(step.value) == [2, 3]
    assert d._executor._on_idle(record) is False  # the step moved the deadline: a stale wake
    assert record.kept is None and proc.poll() is None
    ok(d.close_cursor(cursor))
    after(d)


def test_a_step_that_finds_its_cursor_idled_leaves_it_to_the_release_queue(d, spawns):
    """The idle watch closed the worker side between the step's safe point and the step: the
    step says so and leaves the main side to the release queue, which closes the cursor once."""
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2, register="early"))["cursor"]
    record = open_record(d, cursor)
    record.last_request -= 10_000  # its deadline is long past
    assert d._executor._on_idle(record) is True  # the watch's wake, on this thread
    (proc,) = spawns.started
    assert proc.gone and record.kept is not None
    step = d._executor.next_batch(cursor, None)  # past the Dispatcher's safe point
    assert step.status is Status.FAILED and step.cursor == cursor  # still the queue's to close
    assert step.errors[0].code == "CURSOR_NOT_FOUND" and "cursor_idle_s" in step.errors[0].hint
    assert found(d) == ["early"]  # the queue's close applied it
    assert shown(d, cursor)["status"] == "success"
    record.watch.join(5)
    assert not record.watch.is_alive()
    after(d)


@pytest.mark.parametrize("how", ["close", "session"])
def test_a_slow_close_is_waited_for_and_keeps_its_effects(make_exec_d, spawns, monkeypatch, how):
    """Only the idle watch's close is bounded (it must free the runtime): a user's close, or
    a session's, waits for the worker's answer as a one-shot call does."""
    monkeypatch.setattr(channel_module, "EXIT_WAIT_S", 0.2)
    spawns.mode, spawns.arg = "cursor-slow-close", "0.8"  # four exit waits
    d = make_exec_d()
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2, register="early"))["cursor"]
    if how == "close":
        ok(d.close_cursor(cursor))
    else:
        d.close()
        d = make_exec_d()
    assert found(d) == ["early"]
    assert shown(d, cursor)["status"] == "success"
    after(d)


def test_a_slow_idle_close_is_cut_off_and_drops_its_effects(make_exec_d, spawns, monkeypatch):
    monkeypatch.setattr(channel_module, "EXIT_WAIT_S", 0.2)
    spawns.mode, spawns.arg = "cursor-slow-close", "30"
    d = make_exec_d(runtimes=RuntimesConfig(cursor_idle_s=0.1))
    released = releases(d, monkeypatch)
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2, register="early"))["cursor"]
    assert released.wait(10)
    (proc,) = spawns.started
    assert proc.gone and proc.poll() == -9  # killed while it was still closing
    assert found(d) == []  # a safe point: the close applied nothing
    run = shown(d, cursor)
    assert [e["code"] for e in run["result"]["errors"]] == ["CURSOR_NOT_CLOSED"]
    after(d)


def test_an_idle_worker_that_does_not_answer_its_close_is_stopped(make_exec_d, spawns, monkeypatch):
    """The idle close's wait for the final result is bounded: a worker that does not answer
    is killed, its effects are dropped, and the run fails saying so."""
    monkeypatch.setattr(channel_module, "EXIT_WAIT_S", 0.2)
    spawns.mode = "cursor-hang"
    d = make_exec_d(runtimes=RuntimesConfig(cursor_idle_s=0.1))
    released = releases(d, monkeypatch)
    cursor = ok(d.dispatch("echo.fetch_many", n=9, size=2))["cursor"]
    assert released.wait(10)
    (proc,) = spawns.started
    assert proc.killed.is_set() and proc.gone
    free("default")
    run = shown(d, cursor)  # a safe point
    assert run["status"] == "failed"
    assert [e["code"] for e in run["result"]["errors"]] == ["CURSOR_NOT_CLOSED"]
    after(d)


# -- the real worker ------------------------------------------------------------------------------


def test_a_real_worker_serves_a_cursor(d, spawns):
    spawns.mode = "real"
    cur = Cursor(d, d.dispatch("echo.fetch_many", n=7, size=2))
    assert ids(cur.to_arrow()) == [0, 1]
    assert ids(cur.fetch_many()) == [2, 3]
    assert ids(cur.fetch_many(3)) == [4, 5, 6]
    cur.close()
    (proc,) = spawns.started
    assert isinstance(proc, procs.RuntimeProcess) and proc.poll() == 0
    assert shown(d, cur.run_id)["result"]["metrics"] == {"rows": 7, "batches": 3}
    after(d)
