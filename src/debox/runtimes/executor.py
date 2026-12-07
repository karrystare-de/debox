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

A call that opens a cursor (`fetch_many`) is refused with CURSOR_NOT_READY for now: cursors
in a runtime are Task 15c. `execute` refuses it before anything is made, and `next_batch`
and `close_cursor` find no cursor open; that is where cursors go in.
"""

from __future__ import annotations

import codecs
import contextlib
import dataclasses
import sys
import threading
from collections.abc import Callable
from typing import IO, Any, TypeVar

from debox.contracts import BatchMessage, Issue, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.runtime import (
    HISTORY_TEXT_MAX,
    HandlerContext,
    Outcome,
    RuntimeCall,
    apply_result,
    debugging,
)
from debox.runtime.calls import Temp, TempScopes, logged, plan_call, ticket_for, with_issue
from debox.runtime.channel import WorkerChannel, WorkerProcess, check_hint
from debox.runtime.executor import cursor_not_found
from debox.runtime.fetch import opens_cursor
from debox.runtimes.ensure import Ready, ensure_runtime

WORKER_ARGV = ("-m", "debox.worker")
JOIN_S = 5.0  # how long main waits for its own helper threads once the worker is gone
_POLL_S = 0.1  # main waits for the worker in steps this long, so Ctrl-C is felt at once
_CHUNK = 64 * 1024
_STDERR_NOTE = "What the worker printed is above, on stderr (in a notebook, in the cell's output)."

T = TypeVar("T")


class RuntimeExecutor:
    """Runs runtime calls in a runtime's worker process. `context` is the runtimes module's
    context: the temp scope, the runtime's changes and the spawn are its child calls."""

    def __init__(self, context: HandlerContext) -> None:
        self.context = context
        self._temps = TempScopes(context)

    def __repr__(self) -> str:
        return "RuntimeExecutor()"

    def execute(self, call: RuntimeCall) -> Outcome:
        if opens_cursor(call.handler):
            raise cursor_not_ready(call.request.operation)  # before anything is made
        self._temps.drain()
        temp = self._temps.make(call.request)
        try:
            outcome = self._run(call, temp)
        except DeboxError as exc:  # failed: still report a temp scope left behind
            outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
        except BaseException:  # Ctrl-C or a bug: a temp scope left behind is logged
            logged(self._temps.let_go(temp))
            raise
        return with_issue(outcome, self._temps.let_go(temp))

    def next_batch(self, cursor_id: str, size: int | None) -> Outcome:
        raise cursor_not_found(cursor_id)  # no cursor is ever open here before Task 15c

    def close_cursor(self, cursor_id: str) -> Outcome:
        raise cursor_not_found(cursor_id)

    def close(self) -> None:
        """Main's Dispatcher is closing: the session's closing sweep takes the temp scopes
        values still hold. No worker outlives the call that started it."""
        self._temps.close()

    # -- one call ----------------------------------------------------------------------

    def _run(self, call: RuntimeCall, temp: Temp) -> Outcome:
        plan = plan_call(self.context, call, temp)
        ready = ensure_runtime(
            self.context, plan.features, runtime=plan.runtime, made_for=plan.made_for
        )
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
                outcome = self._in_worker(ready, ticket, temp)
            except DeboxError as exc:
                outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
            warnings = (*ready.warnings, *outcome.warnings)
            return dataclasses.replace(outcome, warnings=warnings, execution=where)
        finally:
            ready.lock.release()

    def _in_worker(self, ready: Ready, ticket: Ticket, temp: Temp) -> Outcome:
        """Run the ticket in a worker in the runtime, then apply its result here."""
        spawned = self.context.dispatch(
            "storage.env_spawn", scope=ready.row.scope, argv=worker_argv(), temp=temp.scope
        )
        worker = None if spawned.value is None else _Worker(spawned.value, ready.row.name)
        try:
            spawned.raise_for_error()  # a process a failed spawn left is still stopped below
            if worker is None:
                raise _no_process(ready.row.name)
            result = worker.run(ticket)
        finally:
            if worker is not None:
                worker.stop()
        outcome = apply_result(self.context, ticket, result)
        outcome = dataclasses.replace(
            outcome, warnings=(*outcome.warnings, *worker.channel.warnings)
        )
        return self._temps.value_of(outcome, temp, result.value_file)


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
        """Send the ticket and receive its one result."""
        if self._stderr is not None:
            self._stderr.start()

        def exchange() -> BatchMessage | RuntimeResult:
            self.channel.send_ticket(ticket)
            return self.channel.receive()

        try:
            got = self._wait_for(exchange)
        except DeboxError as exc:
            raise _said_where(exc) if exc.code == "RUNTIME_CRASHED" else exc from None
        if isinstance(got, BatchMessage):  # a one-shot ticket: its first message is its result
            raise _batch_for_one_shot(ticket.ticket_id, self.runtime)
        return got

    def _wait_for(self, step: Callable[[], T]) -> T:
        """`step()` on a helper thread, while this thread waits in short steps: a blocking
        pipe read cannot be interrupted by Ctrl-C on Windows, a short wait can."""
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
        while not done.wait(_POLL_S):
            pass
        if "error" in box:
            raise box["error"]
        return box["value"]

    def stop(self) -> None:
        """Leave nothing running: kill the worker and what it started (harmless once it
        exited), reap it, then close main's ends of its pipes once no thread reads them
        (closing a stream another thread reads blocks): stdin and stdout through the
        channel, whose drain may still read stdout, once this worker's own step is done."""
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


def cursor_not_ready(operation: str) -> DeboxError:
    module = operation.split(".", 1)[0]
    return DeboxError(
        ErrorCategory.UNSUPPORTED,
        "CURSOR_NOT_READY",
        f"{operation} opens a cursor, and cursors do not run in a runtime yet",
        f"Fetch it in one go: {module}.fetch_all (or fetch_one for the first row).",
    )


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


def _no_process(runtime: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INTERNAL,
        "SPAWN_FAILED",
        f"storage.env_spawn gave no process for runtime {runtime}",
        f"This is a debox bug: report it. Meanwhile: {check_hint(runtime)}",
    )
