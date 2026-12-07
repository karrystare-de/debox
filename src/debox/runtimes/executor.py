"""The runtime executor: main's Dispatcher hands it every `runs_in="runtime"` call, and it
runs the call in a runtime's worker process (the runtimes spec, "The executor").

One call, in order:

1. a temp scope for the call (`storage.temp_create`): the worker works in it, and main
   reads the call's value from it;
2. the plan (`debox.runtime.calls.plan_call`): features, questions answered in main,
   children, deferred writes;
3. the runtime, made ready and held (`ensure_runtime`): its use lock is released when the
   call ends, in a `finally`, never by a finalizer;
4. the worker, `python -m debox.worker` in the runtime (`storage.env_spawn`): main sends it
   the ticket and receives its one result over the channel (`WorkerChannel`), while the
   worker's stderr is copied to main's `sys.stderr` (in a notebook, the cell's output);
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

Cursors (`fetch_many`; the runtimes spec, "Cursors"). A cursor call runs steps 1 to 4 as any
call does, but a cursor ticket's first message may be its result: the worker refused the
ticket, or the source failed or was empty before its first batch. That result is applied
and no cursor stays open. Otherwise the first message is the first batch, and the cursor
stays open in its worker, which keeps the runtime's use lock and the call's temp scope until
the cursor closes (a runtime with an open cursor is busy):

- `next_batch` sends a request and gets the next batch back. The batch the source runs out in
  closes the cursor, and so does a request answered with the result (its batch could not be
  sent).
- `close_cursor` sends a close and gets the final result within the exit wait (`EXIT_WAIT_S`):
  a worker that does not answer in time is killed, its effects dropped (CURSOR_NOT_CLOSED).
- Every close applies the final result here, stops the worker, frees the runtime and lets go
  of the temp scope.
- A batch is read through `value_path`: a file name that is not a plain name inside the
  scope closes the cursor FAILED (VALUE_NOT_IN_TEMP). A batch does not hold the scope: its
  file is removed at the next step once its table is released, and the scope goes when the
  cursor closes (`TempScopes.batch`).
- A worker that dies closes the cursor FAILED (RUNTIME_CRASHED, whose hint says where its
  stderr went). Ctrl-C during a step kills the worker, frees the runtime, discards the scope
  and drops the cursor without its effects; the KeyboardInterrupt goes on.
- `close()` abandons what main's Dispatcher left open (it closes its cursors first): the
  worker is stopped, the runtime freed, the effects dropped, and nothing raises.

The idle timer. Each request restarts the cursor's timer (`cursor_idle_s` of the runtimes
config). When it fires, its own thread closes the worker side: it sends the close, receives
the final result within the exit wait, stops the worker and frees the runtime, so the runtime
is free and the secrets are gone at once. It keeps that result on the cursor's record and
hands the cursor to main's Dispatcher with why it ended (`release_cursor`, the one thing of
the Dispatcher's the executor keeps). The Dispatcher closes it at its next safe point through
`close_cursor`, which applies the kept result instead of talking to the worker, lets go of
the temp scope and finishes the run (with a CURSOR_IDLE_CLOSED warning). Nothing on the
timer's thread touches a catalog, applies an effect or records a run. One lock per cursor
orders the two threads: a timer that fires during a step does nothing (the step restarts the
timer when it ends), and a step that finds the worker side closed by the timer says why and
leaves the close to the release queue.
"""

from __future__ import annotations

import codecs
import contextlib
import dataclasses
import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import IO, Any, TypeVar, cast

from debox.contracts import BatchMessage, BatchRequest, Issue, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.runtime import (
    HISTORY_TEXT_MAX,
    HandlerContext,
    Outcome,
    RuntimeCall,
    apply_result,
    debugging,
)
from debox.runtime import channel as worker_channel
from debox.runtime.calls import Temp, TempScopes, logged, plan_call, ticket_for, with_issue
from debox.runtime.channel import WorkerChannel, WorkerProcess, check_hint
from debox.runtime.dispatcher import unexpected
from debox.runtime.executor import cursor_not_found
from debox.runtime.fetch import opens_cursor
from debox.runtime.ticketrun import fail_result
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.ensure import Ready, ensure_runtime

log = logging.getLogger("debox.runtimes")

WORKER_ARGV = ("-m", "debox.worker")
JOIN_S = 5.0  # how long main waits for its own helper threads once the worker is gone
_POLL_S = 0.1  # main waits for the worker in steps this long, so Ctrl-C is felt at once
_CHUNK = 64 * 1024
_STDERR_NOTE = "What the worker printed is above, on stderr (in a notebook, in the cell's output)."

T = TypeVar("T")


@dataclass(eq=False)
class _OpenCursor:
    """A cursor open in its worker: what it holds until it closes (the worker, the runtime's
    use lock, the call's temp scope). `lock` is held by whatever acts on it: a step, the
    idle timer, `close`. `generation` counts the timer's restarts, so a timer that fired
    after a restart does nothing; `kept` is the final result (or why there is none) once the
    idle timer closed the worker side; `ended` once the cursor is closed or dropped."""

    cursor_id: str
    operation: str
    ticket: Ticket
    worker: _Worker
    ready: Ready
    temp: Temp
    lock: threading.Lock = field(default_factory=threading.Lock)
    timer: threading.Timer | None = None
    generation: int = 0
    kept: RuntimeResult | Issue | None = None
    ended: bool = False


class RuntimeExecutor:
    """Runs runtime calls in a runtime's worker process. `context` is the runtimes module's
    context: the temp scope, the runtime's changes and the spawn are its child calls."""

    def __init__(self, context: HandlerContext) -> None:
        self.context = context
        self._temps = TempScopes(context)
        self._cursors: dict[str, _OpenCursor] = {}
        self._idle_s = cast(RuntimesConfig, context.config).cursor_idle_s
        # the idle timer's only way to main: a queue the Dispatcher drains at a safe point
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

    def _spawn(self, ready: Ready, temp: Temp) -> _Worker:
        """A worker for one ticket, in the runtime and the call's temp scope."""
        spawned = self.context.dispatch(
            "storage.env_spawn", scope=ready.row.scope, argv=worker_argv(), temp=temp.scope
        )
        worker = None if spawned.value is None else _Worker(spawned.value, ready.row.name)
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
        except BaseException:  # Ctrl-C or a bug: nothing is left running
            worker.stop()
            raise
        with record.lock:
            self._arm(record)
        self._cursors[cursor_id] = record
        return Outcome(value=table, cursor=cursor_id)

    def _step(self, cursor_id: str, request: BatchRequest) -> Outcome:
        """One request to an open cursor: its next batch, or its close."""
        self._temps.drain()
        record = self._cursors.get(cursor_id)
        if record is None:
            raise cursor_not_found(cursor_id)
        with record.lock:
            if record.ended:  # closed meanwhile (another step took it, or `close`)
                raise cursor_not_found(cursor_id)
            if record.timer is not None:
                record.timer.cancel()
            try:
                outcome = self._serve(record, request)
            except BaseException:  # Ctrl-C or a bug: the cursor is dropped, its effects too
                self._drop(record)
                raise
            if outcome.cursor is not None and record.kept is None:
                self._arm(record)
            return outcome

    def _serve(self, record: _OpenCursor, request: BatchRequest) -> Outcome:
        """`request` to the open cursor `record` (its lock held)."""
        if record.kept is not None:  # the idle timer closed its worker side
            if request.close:
                return self._end(record, record.kept, warning=self._idled(record))
            # the release queue closes it: until then it stays the Dispatcher's. Queued again
            # in case the timer's entry was drained before the Dispatcher held the cursor (a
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

    def _close_worker(self, record: _OpenCursor, *, ask: bool) -> RuntimeResult | Issue:
        """The worker side of a close: ask the cursor to close (unless its last batch came),
        receive its final result within the exit wait, then stop the worker and free the
        runtime. The result, or why there is none."""
        try:
            return record.worker.final(ask=ask, limit=worker_channel.EXIT_WAIT_S)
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
        record.ended = True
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
        if record.ended:  # its close went far enough to let go of everything itself
            return
        record.ended = True
        self._cursors.pop(record.cursor_id, None)
        if record.timer is not None:
            record.timer.cancel()
        try:
            self._let_worker_go(record)
        finally:
            logged(self._temps.let_go(record.temp))

    def _abandon(self, record: _OpenCursor) -> None:
        """Drop a cursor main left open. Its worker is killed first, so a step or a timer
        that waits on it ends and lets go of the cursor's lock."""
        if record.timer is not None:
            record.timer.cancel()
        try:
            record.worker.channel.stop()
        finally:
            with record.lock:
                self._drop(record)

    # -- the idle timer ----------------------------------------------------------------

    def _arm(self, record: _OpenCursor) -> None:
        """(Re)start the cursor's idle timer (its lock held)."""
        if record.timer is not None:
            record.timer.cancel()
        record.generation += 1
        timer = threading.Timer(self._idle_s, self._on_idle, args=(record, record.generation))
        timer.name = "debox-cursor-idle"
        timer.daemon = True
        record.timer = timer
        timer.start()

    def _on_idle(self, record: _OpenCursor, generation: int) -> None:
        """The idle timer fired, on its own thread: close the worker side, keep the result,
        and hand the cursor to main's release queue. Never touches a catalog, an effect or
        a run: the Dispatcher's close does that, on main's side."""
        if not record.lock.acquire(blocking=False):
            return  # a step is in progress: it restarts the timer when it ends
        try:
            if generation != record.generation or record.ended or record.kept is not None:
                return  # restarted, closed, or idled meanwhile
            if record.timer is not None:
                record.timer.cancel()  # this one, or one left behind by a direct call
                record.timer = None
            try:
                record.kept = self._close_worker(record, ask=True)
            except Exception as exc:  # a boundary: this thread has nobody to raise to
                record.kept = unexpected(exc, record.operation, record.cursor_id)
        finally:
            record.lock.release()
        self._release(record.cursor_id, self._idle_reason(record))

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


def _applied(
    context: HandlerContext, ticket: Ticket, result: RuntimeResult, worker: _Worker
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


class _NoAnswer(Exception):
    """The worker did not answer within the wait's limit (it was killed)."""


class _Worker:
    """One worker process for one ticket: its channel, its stderr copied to main's, and a
    `stop` that leaves nothing running."""

    def __init__(self, process: WorkerProcess, runtime: str) -> None:
        self.process = process
        self.runtime = runtime
        self.channel = WorkerChannel(process, runtime=runtime)
        stderr: IO[bytes] | None = getattr(process, "stderr", None)
        self._stderr = None if stderr is None else _Forward(stderr)
        self._step: threading.Thread | None = None

    def run(self, ticket: Ticket) -> RuntimeResult:
        """Send a one-shot ticket and receive its one result."""
        got = self.open(ticket)
        if isinstance(got, BatchMessage):  # a one-shot ticket: its first message is its result
            raise _batch_for_one_shot(ticket.ticket_id, self.runtime)
        return got

    def open(self, ticket: Ticket) -> BatchMessage | RuntimeResult:
        """Send the ticket and receive its first message: the result, or a cursor's first
        batch (a cursor ticket's first message may be its result)."""
        if self._stderr is not None:
            self._stderr.start()

        def exchange() -> BatchMessage | RuntimeResult:
            self.channel.send_ticket(ticket)
            return self.channel.receive()

        return self._exchange(exchange)

    def ask(self, request: BatchRequest) -> BatchMessage | RuntimeResult:
        """Ask the open cursor for its next batch: the batch, or its final result."""

        def exchange() -> BatchMessage | RuntimeResult:
            self.channel.request(request)
            return self.channel.receive()

        return self._exchange(exchange)

    def final(self, *, ask: bool, limit: float) -> RuntimeResult:
        """The cursor's final result: asked for with a close (`ask`), or the one that follows
        its last batch. A worker that does not answer within `limit` seconds is killed
        (CURSOR_NOT_CLOSED)."""

        def answer() -> BatchMessage | RuntimeResult:
            if ask:
                self.channel.request(BatchRequest(close=True))
            return self.channel.receive()

        try:
            got = self._exchange(answer, limit)
        except _NoAnswer:
            raise _not_closed(self.runtime, limit) from None
        if isinstance(got, BatchMessage):  # a close is answered with the result only
            raise _batch_after_close(self.runtime)
        return got

    def _exchange(
        self, step: Callable[[], BatchMessage | RuntimeResult], limit: float | None = None
    ) -> BatchMessage | RuntimeResult:
        try:
            return self._wait_for(step, limit)
        except DeboxError as exc:
            raise _said_where(exc) if exc.code == "RUNTIME_CRASHED" else exc from None

    def _wait_for(self, step: Callable[[], T], limit: float | None = None) -> T:
        """`step()` on a helper thread, while this thread waits in short steps: a blocking
        pipe read cannot be interrupted by Ctrl-C on Windows, a short wait can. Past `limit`
        seconds the worker is killed, which ends the step: an answer that came all the same
        counts (only its exit was slow), otherwise it is `_NoAnswer`."""
        box: dict[str, Any] = {}
        done = threading.Event()

        def target() -> None:
            try:
                box["value"] = step()
            except BaseException as exc:  # handed to the waiting thread, raised there
                box["error"] = exc
            finally:
                done.set()

        self._step = threading.Thread(target=target, name="debox-worker-channel", daemon=True)
        self._step.start()
        deadline = None if limit is None else time.monotonic() + limit
        while not done.wait(_POLL_S):
            if deadline is not None and time.monotonic() >= deadline:
                self.channel.stop()
                if not done.wait(JOIN_S) or "value" not in box:
                    raise _NoAnswer
        if "error" in box:
            raise box["error"]
        return box["value"]

    def stop(self) -> None:
        """Leave nothing running: kill the worker and what it started (harmless once it
        exited), reap it, then close main's ends of its pipes once no thread reads them
        (closing a stream another thread reads blocks): stdin and stdout through the
        channel, whose drain may still read stdout, once this worker's own step is done.
        Harmless a second time."""
        self.channel.stop()
        if _joined(self._step):
            self.channel.close_pipes()
        if self._stderr is not None and _joined(self._stderr):
            _close(self._stderr.stream)


class _Forward(threading.Thread):
    """Copies the worker's stderr to main's `sys.stderr` as it comes, decoded as UTF-8 (the
    worker writes UTF-8). In a notebook `sys.stderr` is the cell's output."""

    def __init__(self, stream: IO[bytes]) -> None:
        super().__init__(name="debox-worker-stderr", daemon=True)
        self.stream = stream

    def run(self) -> None:
        decode = codecs.getincrementaldecoder("utf-8")(errors="replace").decode
        read = getattr(self.stream, "read1", self.stream.read)
        with contextlib.suppress(OSError, ValueError):  # the pipe closed under it: done
            while chunk := read(_CHUNK):
                _write(decode(chunk))
        _write(decode(b"", final=True))


def _write(text: str) -> None:
    """Write to main's stderr as it is now. A stderr that is gone or refuses (closed, a
    broken pipe) drops the text: the copy goes on reading, so the worker never blocks on a
    full pipe."""
    err = sys.stderr
    if not text or err is None:
        return
    with contextlib.suppress(OSError, ValueError):
        err.write(text)
        err.flush()


def _joined(thread: threading.Thread | None) -> bool:
    """Whether `thread` ended (waiting up to JOIN_S for it); True if it never started."""
    if thread is None or thread.ident is None:
        return True
    thread.join(JOIN_S)
    return not thread.is_alive()


def _close(stream: IO[bytes] | None) -> None:
    if stream is not None:
        with contextlib.suppress(OSError):  # a broken pipe: the worker is gone
            stream.close()


def _said_where(exc: DeboxError) -> DeboxError:
    """RUNTIME_CRASHED, saying first where the worker's own words went (they may say what
    broke), then how to fix the runtime."""
    return DeboxError(exc.category, exc.code, exc.message, f"{_STDERR_NOTE} Then run: {exc.hint}")


def _batch_for_one_shot(ticket_id: str, runtime: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.PERMISSION,
        "TICKET_MISMATCH",
        f"the worker sent a batch for ticket {ticket_id}, which opens no cursor; main "
        "accepts one result per ticket",
        "Main accepts one result per ticket, from the worker it started for it. Run the call "
        f"again; if it repeats, check the runtime: debox runtimes check {runtime}.",
    )


def _batch_after_close(runtime: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.PERMISSION,
        "TICKET_MISMATCH",
        "the worker sent a batch where its cursor's final result was due; main accepts only "
        "the result once a cursor closes",
        "The cursor was closed without its effects. Run the call again; if it repeats, check "
        f"the runtime: debox runtimes check {runtime}.",
    )


def _not_closed(runtime: str, limit: float) -> DeboxError:
    return DeboxError(
        ErrorCategory.EXTERNAL,
        "CURSOR_NOT_CLOSED",
        f"the runtime's worker did not answer its cursor's close within {limit:g} s, so main "
        "stopped it",
        "The batches already fetched are complete, but what the cursor would have written "
        "was not done: run the call again for that. If it repeats, the source's close hangs: "
        f"{check_hint(runtime)}",
    )


def _no_process(runtime: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INTERNAL,
        "SPAWN_FAILED",
        f"storage.env_spawn gave no process for runtime {runtime}",
        f"This is a debox bug: report it. Meanwhile: {check_hint(runtime)}",
    )
