"""The runtime executor: main's Dispatcher hands it every `runs_in="runtime"` call, and it
runs the call in a runtime's worker process (the design, "The worker: running one ticket").

One call, in order:

1. a temp scope for the call (`storage.temp_create`): the worker works in it, and main
   reads the call's value from it;
2. the plan (`debox.dispatch.calls.plan_call`): features, questions answered in main,
   children, deferred writes;
3. the runtime, made ready and held (`ensure_runtime`): its use lock is released when the
   call ends, in a `finally`, never by a finalizer;
4. the worker, `python -m debox.worker` in the runtime (`storage.env_spawn`): main sends it
   the ticket and receives its one result over the channel (`WorkerChannel`), while the
   worker's stderr is copied to main's `sys.stderr` (in a notebook, the cell's output): the
   worker process, seen from main, is `debox.runtimes.process.Worker`;
5. the effects the worker asked for, applied in main (`apply_result`);
6. the call's value, read from its file in the temp scope (memory-mapped): the value holds
   the scope until it is released (`TempScopes`).

The report gains `runtime` (where it ran), `installed` (what was installed for it, comma
separated; a long list ends "and N more", so run history keeps it) and `ticket_id`, under
keys the handler's own report does not use; run history keeps those three, never the ticket.

Whatever happens after the spawn, the worker is gone when the call returns: killed if it
still runs (with everything it started: `storage.procs`), reaped, its pipes closed. A
worker that exits without a result is RUNTIME_CRASHED. Ctrl-C kills it, the run is
recorded as cancelled, the temp scope is discarded, the runtime released, and the
KeyboardInterrupt goes on. Main waits for the worker in short steps, never in a blocking
pipe read, so Ctrl-C is felt at once (on Windows a blocking read cannot be interrupted).

With DEBOX_DEBUG=1 main starts the worker with `--debug`: the worker's clean environment
has no DEBOX_* variable to carry it.

Cursors (`fetch_many`; the design, "Cursors (`fetch_many`)"). A cursor call runs steps 1 to 4 as any
call does, but a cursor ticket's first message may be its result: the worker refused the
ticket, or the source failed or was empty before its first batch. That result is applied
and no cursor stays open. Otherwise the first message is the first batch, and the cursor
stays open in its worker, which keeps the runtime's use lock and the call's temp scope until
the cursor closes (a runtime with an open cursor is busy):

- `next_batch` sends a request and gets the next batch back. The batch the source runs out in
  closes the cursor, and so does a request answered with the result (its batch could not be
  sent).
- `close_cursor` sends a close and waits for the final result as a one-shot call waits for
  its result (Ctrl-C works), so a slow source cleanup keeps its effects. Only the idle
  watch's close is bounded, by the exit wait (`EXIT_WAIT_S`), because it must free the
  runtime: a worker that does not answer it in time is killed, its effects dropped
  (CURSOR_NOT_CLOSED).
- Every close applies the final result here, stops the worker, frees the runtime and lets go
  of the temp scope.
- A batch is read through `value_path`: a file name that is not a plain name inside the
  scope closes the cursor FAILED (VALUE_NOT_IN_TEMP). A batch does not hold the scope: its
  file is removed at the next step once its table is released, and the scope goes when the
  cursor closes (`TempScopes.batch`).
- A worker that dies closes the cursor FAILED (RUNTIME_CRASHED, whose hint says where its
  stderr went). Ctrl-C during a step kills the worker, frees the runtime, discards the scope
  and drops the cursor without its effects; the KeyboardInterrupt goes on. Main tries for a
  cursor's lock between short sleeps (`_taken`), so Ctrl-C is felt while the idle watch holds
  it, and never with the lock just taken.
- `close()` abandons what main's Dispatcher left open (it closes its cursors first): the
  worker is stopped, the runtime freed, the effects dropped, and nothing raises or hangs (a
  cursor's lock is waited for at most `JOIN_S`).

The idle watch. Each open cursor has one thread that sleeps until its deadline: its last
request plus `cursor_idle_s` (the runtimes config). A step moves the deadline when it starts
and when it ends, so a long batch is not idle time. When the watch wakes and no request came
since, it closes the worker side: it sends the close, receives the final result within the
exit wait (the one bounded close), stops the worker and frees the runtime, so the runtime is
free and the secrets are gone at once. It keeps that result on the cursor's record and hands
the cursor to main's Dispatcher with why it ended (`release_cursor`, the one thing of the
Dispatcher's the executor keeps). The Dispatcher closes it at its next safe point through
`close_cursor`, which applies the kept result instead of talking to the worker, lets go of
the temp scope and finishes the run (with a CURSOR_IDLE_CLOSED warning). Nothing on the
watch's thread touches a catalog, applies an effect or records a run. One lock per cursor
orders the two threads: a wake during a step does nothing (it does not wait for the lock;
the step moves the deadline), and a step that finds the worker side closed by the watch says
why and leaves the close to the release queue. The watch ends when the cursor ends, however
it ends.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, cast

from debox.contracts import BatchRequest, Issue, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import (
    HISTORY_TEXT_MAX,
    HandlerContext,
    Outcome,
    RuntimeCall,
    apply_result,
    debugging,
)
from debox.dispatch import channel as worker_channel
from debox.dispatch.calls import Temp, TempScopes, logged, plan_call, ticket_for, with_issue
from debox.dispatch.channel import check_hint
from debox.dispatch.dispatcher import unexpected
from debox.dispatch.executor import cursor_not_found
from debox.dispatch.fetch import opens_cursor
from debox.dispatch.ticketrun import fail_result
from debox.runtimes import process
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.ensure import Ready, ensure_runtime
from debox.runtimes.process import POLL_S, Worker

log = logging.getLogger("debox.runtimes")

WORKER_ARGV = ("-m", "debox.worker")


@dataclass(eq=False)
class _OpenCursor:
    """A cursor open in its worker: what it holds until it closes (the worker, the runtime's
    use lock, the call's temp scope). `lock` is held by whatever acts on it: a step, the
    idle watch, `close`. `watch` is the idle watch's thread and `last_request` when a step
    last started or ended (`time.monotonic()`); `kept` is the final result (or why there is
    none) once the watch closed the worker side; `ended` is set once the cursor is closed or
    dropped, which ends the watch."""

    cursor_id: str
    operation: str
    ticket: Ticket
    worker: Worker
    ready: Ready
    temp: Temp
    lock: threading.Lock = field(default_factory=threading.Lock)
    watch: threading.Thread | None = None
    last_request: float = 0.0
    kept: RuntimeResult | Issue | None = None
    ended: threading.Event = field(default_factory=threading.Event)


class RuntimeExecutor:
    """Runs runtime calls in a runtime's worker process. `context` is the runtimes module's
    context: the temp scope, the runtime's changes and the spawn are its child calls."""

    def __init__(self, context: HandlerContext) -> None:
        self.context = context
        self._temps = TempScopes(context)
        self._cursors: dict[str, _OpenCursor] = {}
        self._idle_s = cast(RuntimesConfig, context.config).cursor_idle_s
        # the idle watch's only way to main: a queue the Dispatcher drains at a safe point
        self._release = context.dispatcher.release_cursor

    def __repr__(self) -> str:
        return "RuntimeExecutor()"

    def execute(self, call: RuntimeCall) -> Outcome:
        self._temps.drain()
        temp = self._temps.make(call.request)
        try:
            outcome = self._run(call, temp)
        except DeboxError as exc:  # failed: still report a temp scope left behind
            outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
        except BaseException:  # Ctrl-C or a bug: a temp scope left behind is logged
            logged(self._temps.let_go(temp))
            raise
        if outcome.cursor is not None:  # an open cursor keeps its temp scope
            return outcome
        return with_issue(outcome, self._temps.let_go(temp))

    def next_batch(self, cursor_id: str, size: int | None) -> Outcome:
        return self._step(cursor_id, BatchRequest(size=size))

    def close_cursor(self, cursor_id: str) -> Outcome:
        return self._step(cursor_id, BatchRequest(close=True))

    def close(self) -> None:
        """Main's Dispatcher is closing (it closed its cursors first): abandon the cursors
        still open, without their effects, and leave the temp scopes still held to the
        session's closing sweep. Never raises."""
        self._temps.close()
        for record in list(self._cursors.values()):
            try:
                self._abandon(record)
            except Exception as exc:  # a boundary: the others still go; the type is logged
                log.warning(
                    "abandoned cursor %s not stopped: %s", record.cursor_id, type(exc).__name__
                )

    # -- one call ----------------------------------------------------------------------

    def _run(self, call: RuntimeCall, temp: Temp) -> Outcome:
        plan = plan_call(self.context, call, temp)
        ready = ensure_runtime(
            self.context, plan.features, runtime=plan.runtime, made_for=plan.made_for
        )
        outcome = None
        try:
            where: dict[str, Any] = {
                "runtime": ready.row.name,
                "installed": installed_text(ready.installed),
            }
            try:  # the ticket names the runtime it runs in, for the worker's hints
                ticket = ticket_for(
                    self.context, call, dataclasses.replace(plan, runtime=ready.row.name), temp
                )
                where["ticket_id"] = ticket.ticket_id
                if opens_cursor(call.handler):
                    outcome = self._open(call.request.run_id, ready, ticket, temp)
                else:
                    outcome = self._in_worker(ready, ticket, temp)
            except DeboxError as exc:
                outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
            warnings = (*ready.warnings, *outcome.warnings)
            return dataclasses.replace(outcome, warnings=warnings, execution=where)
        finally:
            if outcome is None or outcome.cursor is None:  # an open cursor keeps the runtime
                ready.lock.release()

    def _in_worker(self, ready: Ready, ticket: Ticket, temp: Temp) -> Outcome:
        """Run the ticket in a worker in the runtime, then apply its result here."""
        worker = self._spawn(ready, temp)
        try:
            result = worker.run(ticket)
        finally:
            worker.stop()
        outcome = _applied(self.context, ticket, result, worker)
        return self._temps.value_of(outcome, temp, result.value_file)

    def _spawn(self, ready: Ready, temp: Temp) -> Worker:
        """A worker for one ticket, in the runtime and the call's temp scope."""
        spawned = self.context.dispatch(
            "storage.env_spawn", scope=ready.row.scope, argv=worker_argv(), temp=temp.scope
        )
        worker = None if spawned.value is None else Worker(spawned.value, ready.row.name)
        try:
            spawned.raise_for_error()
            if worker is None:
                raise _no_process(ready.row.name)
        except BaseException:  # a process a failed spawn left is still stopped
            if worker is not None:
                worker.stop()
            raise
        return worker

    # -- cursors -----------------------------------------------------------------------

    def _open(self, cursor_id: str, ready: Ready, ticket: Ticket, temp: Temp) -> Outcome:
        """Run a cursor's call up to its first message; keep the cursor open unless that
        message was its result or its last batch."""
        worker = self._spawn(ready, temp)
        record: _OpenCursor | None = None
        try:
            got = worker.open(ticket)
            record = _OpenCursor(cursor_id, ticket.operation, ticket, worker, ready, temp)
            if isinstance(got, RuntimeResult):  # refused, or ended before its first batch
                worker.stop()
                return self._outcome(record, got)
            try:
                table = self._temps.batch(temp, got.value_file)
            except DeboxError as exc:  # its batch can't be read: the cursor ends, failed
                closed = self._close_worker(record, ask=not got.done)
                return self._outcome(record, closed, Issue.from_error(exc))
            if got.done:
                closed = self._close_worker(record, ask=False)
                return dataclasses.replace(self._outcome(record, closed), value=table)
            with _taken(record.lock):
                self._watch_idle(record)  # a thread that cannot start fails the call as above
        except BaseException:  # Ctrl-C or a bug: nothing is left running
            if record is not None:
                record.ended.set()  # its idle watch, if it started, ends at once
            worker.stop()
            raise
        self._cursors[cursor_id] = record
        return Outcome(value=table, cursor=cursor_id)

    def _step(self, cursor_id: str, request: BatchRequest) -> Outcome:
        """One request to an open cursor: its next batch, or its close."""
        self._temps.drain()
        record = self._cursors.get(cursor_id)
        if record is None:
            raise cursor_not_found(cursor_id)
        with _taken(record.lock):  # tried between sleeps, so Ctrl-C is felt while it waits
            if record.ended.is_set():  # closed meanwhile (another step took it, or `close`)
                raise cursor_not_found(cursor_id)
            record.last_request = time.monotonic()  # a request: the idle deadline moves
            try:
                outcome = self._serve(record, request)
            except BaseException:  # Ctrl-C or a bug: the cursor is dropped, its effects too
                self._drop(record)
                raise
            record.last_request = time.monotonic()  # and again once it is answered
            return outcome

    def _serve(self, record: _OpenCursor, request: BatchRequest) -> Outcome:
        """`request` to the open cursor `record` (its lock held)."""
        if record.kept is not None:  # the idle watch closed its worker side
            if request.close:
                return self._end(record, record.kept, warning=self._idled(record))
            # the release queue closes it: until then it stays the Dispatcher's. Queued again
            # in case the watch's entry was drained before the Dispatcher held the cursor (a
            # close of a cursor no longer open does nothing)
            reason = self._idle_reason(record)
            self._release(record.cursor_id, reason)
            return Outcome(Status.FAILED, errors=(reason,), cursor=record.cursor_id)
        if request.close:
            return self._end(record, self._close_worker(record, ask=True))
        try:
            got = record.worker.ask(request)
        except DeboxError as exc:  # the worker died, or its channel broke: closed, failed
            self._let_worker_go(record)
            return self._end(record, Issue.from_error(exc))
        if isinstance(got, RuntimeResult):  # its batch could not be sent: the cursor ended
            self._let_worker_go(record)
            return self._end(record, got)
        try:
            table = self._temps.batch(record.temp, got.value_file)
        except DeboxError as exc:  # its batch can't be read: the cursor ends, failed
            closed = self._close_worker(record, ask=not got.done)
            return self._end(record, closed, Issue.from_error(exc))
        if not got.done:
            return Outcome(value=table, cursor=record.cursor_id)
        closed = self._close_worker(record, ask=False)
        return dataclasses.replace(self._end(record, closed), value=table)

    def _close_worker(
        self, record: _OpenCursor, *, ask: bool, bounded: bool = False
    ) -> RuntimeResult | Issue:
        """The worker side of a close: ask the cursor to close (unless its last batch came),
        receive its final result (`bounded`, the idle close: within the exit wait), then stop
        the worker and free the runtime. The result, or why there is none."""
        try:
            limit = worker_channel.EXIT_WAIT_S if bounded else None  # the idle close only
            return record.worker.final(ask=ask, limit=limit)
        except DeboxError as exc:
            return Issue.from_error(exc)
        finally:
            self._let_worker_go(record)

    def _end(
        self,
        record: _OpenCursor,
        got: RuntimeResult | Issue,
        failure: Issue | None = None,
        warning: Issue | None = None,
    ) -> Outcome:
        """The main side of a close, once its worker side is done: the final result applied
        here, then the temp scope let go."""
        record.ended.set()  # its idle watch ends
        self._cursors.pop(record.cursor_id, None)
        try:
            outcome = self._outcome(record, got, failure)
        finally:
            problem = self._temps.let_go(record.temp)
        return with_issue(with_issue(outcome, warning), problem)

    def _outcome(
        self, record: _OpenCursor, got: RuntimeResult | Issue, failure: Issue | None = None
    ) -> Outcome:
        """The cursor's outcome: its final result applied (failed by `failure`, a batch main
        could not read; its effects still apply), or failed with why there is none."""
        if isinstance(got, Issue):  # no result: nothing it deferred is applied
            return Outcome(Status.FAILED, errors=(got,) if failure is None else (failure, got))
        if failure is not None:
            got = fail_result(got, failure)
        try:
            return _applied(self.context, record.ticket, got, record.worker)
        except DeboxError as exc:
            return Outcome(Status.FAILED, errors=(Issue.from_error(exc),))

    def _let_worker_go(self, record: _OpenCursor) -> None:
        """Stop the worker and free the runtime (both harmless a second time)."""
        try:
            record.worker.stop()
        finally:
            record.ready.lock.release()

    def _drop(self, record: _OpenCursor) -> None:
        """Drop a cursor without its effects (its lock held): interrupted, or main closing."""
        if record.ended.is_set():  # its close went far enough to let go of everything itself
            return
        record.ended.set()  # its idle watch ends
        self._cursors.pop(record.cursor_id, None)
        try:
            self._let_worker_go(record)
        finally:
            logged(self._temps.let_go(record.temp))

    def _abandon(self, record: _OpenCursor) -> None:
        """Drop a cursor main left open. Its worker is killed first, so a step or the idle watch
        that waits on it ends and lets go of the cursor's lock. The wait for the lock is
        bounded: a thread that was interrupted holding it never lets it go, and closing must
        not hang, so past the bound the cursor is dropped without it."""
        try:
            record.worker.channel.stop()
        finally:
            limit = process.JOIN_S
            with _taken(record.lock, limit) as taken:
                if not taken:
                    log.warning(
                        "abandoned cursor %s: its lock was still held after %g s; dropped "
                        "without it",
                        record.cursor_id,
                        limit,
                    )
                self._drop(record)

    # -- the idle watch ----------------------------------------------------------------

    def _watch_idle(self, record: _OpenCursor) -> None:
        """Start the cursor's idle watch (its lock held): one thread for the open cursor."""
        record.last_request = time.monotonic()
        watch = threading.Thread(
            target=self._watch, args=(record,), name="debox-cursor-idle", daemon=True
        )
        record.watch = watch
        watch.start()

    def _watch(self, record: _OpenCursor) -> None:
        """The idle watch's thread: sleep until the cursor's deadline, wake, look, and sleep
        again until the cursor idled or ended."""
        while not record.ended.wait(self._idle_left(record)):
            if self._on_idle(record):
                return

    def _idle_left(self, record: _OpenCursor) -> float:
        return max(0.0, record.last_request + self._idle_s - time.monotonic())

    def _on_idle(self, record: _OpenCursor) -> bool:
        """The watch woke at the cursor's deadline: close the worker side unless a request
        came since, keep the result, and hand the cursor to main's release queue. Whether the
        watch is done (the cursor idled or ended). Never touches a catalog, an effect or a
        run: the Dispatcher's close does that, on main's side."""
        if not record.lock.acquire(timeout=POLL_S):
            return False  # a step is in progress: it moves the deadline, look again
        try:
            if record.ended.is_set() or record.kept is not None:
                return True
            if self._idle_left(record) > 0:
                return False  # a request came since: a stale wake
            try:
                record.kept = self._close_worker(record, ask=True, bounded=True)
            except Exception as exc:  # a boundary: this thread has nobody to raise to
                record.kept = unexpected(exc, record.operation, record.cursor_id)
        finally:
            record.lock.release()
        self._release(record.cursor_id, self._idle_reason(record))
        return True

    def _idle_reason(self, record: _OpenCursor) -> Issue:
        """Why an idle cursor is gone, for its user's next fetch."""
        return Issue.from_error(
            DeboxError(
                ErrorCategory.NOT_FOUND,
                "CURSOR_NOT_FOUND",
                f"cursor {record.cursor_id} was closed: it got no request for {self._idle_s:g} s",
                f"See what it fetched: debox runs show {record.cursor_id}. Open a new one with "
                f"{record.operation}; to keep cursors open longer, raise the runtimes config "
                "cursor_idle_s.",
            )
        )

    def _idled(self, record: _OpenCursor) -> Issue:
        return Issue(
            "CURSOR_IDLE_CLOSED",
            f"the cursor got no request for {self._idle_s:g} s, so it was closed; what it "
            "fetched until then is complete",
            "To keep cursors open longer, raise the runtimes config cursor_idle_s.",
        )


@contextlib.contextmanager
def _taken(lock: threading.Lock, limit: float | None = None) -> Iterator[bool]:
    """`lock`, tried between short sleeps; whether it was taken (always, unless `limit`
    seconds passed first). On Windows Ctrl-C is not felt while main waits for a lock, only as
    the wait returns: a wait that got the lock would raise with it held and nobody to let it
    go. A try does not wait, and Ctrl-C is felt in the sleep between tries, the lock not ours."""
    deadline = None if limit is None else time.monotonic() + limit
    taken = lock.acquire(blocking=False)
    while not taken and (deadline is None or time.monotonic() < deadline):
        time.sleep(POLL_S)
        taken = lock.acquire(blocking=False)
    try:
        yield taken
    finally:
        if taken:
            lock.release()


def _applied(
    context: HandlerContext, ticket: Ticket, result: RuntimeResult, worker: Worker
) -> Outcome:
    """The worker's result applied here, with what went wrong around it on the channel."""
    outcome = apply_result(context, ticket, result)
    return dataclasses.replace(outcome, warnings=(*outcome.warnings, *worker.channel.warnings))


def installed_text(names: tuple[str, ...], limit: int = HISTORY_TEXT_MAX) -> str:
    """What was installed for a call, comma separated, at most `limit` characters (what run
    history keeps): a list too long for that ends "and N more"."""
    text = ", ".join(names)
    shown = len(names)
    while len(text) > limit and shown > 1:
        shown -= 1
        text = f"{', '.join(names[:shown])} and {len(names) - shown} more"
    if len(text) <= limit:
        return text
    return "1 feature" if len(names) == 1 else f"{len(names)} features"  # no name fits


def worker_argv() -> list[str]:
    """How main starts the worker: `--debug` when main runs with DEBOX_DEBUG=1."""
    return [*WORKER_ARGV, *(["--debug"] if debugging() else [])]


def _no_process(runtime: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INTERNAL,
        "SPAWN_FAILED",
        f"storage.env_spawn gave no process for runtime {runtime}",
        f"This is a debox bug: report it. Meanwhile: {check_hint(runtime)}",
    )
