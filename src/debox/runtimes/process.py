"""One worker process, seen from main (the runtime executor's step 4): its channel, its
stderr copied to main's `sys.stderr` as it comes, and a `stop` that leaves nothing running.

`Worker` sends the ticket and the cursor's requests and receives the worker's messages on a
helper thread, while main's thread waits in short steps (`POLL_S`): a blocking pipe read
cannot be interrupted by Ctrl-C on Windows, a short wait can. A cursor's final result may be
waited for with a limit (the idle close's): past it the worker is killed (`final`,
CURSOR_NOT_CLOSED). A worker that exits without a result is RUNTIME_CRASHED, whose hint says
first where its stderr went.
"""

from __future__ import annotations

import codecs
import contextlib
import sys
import threading
import time
from collections.abc import Callable
from typing import IO, Any, TypeVar

from debox.contracts import BatchMessage, BatchRequest, RuntimeResult, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch.channel import WorkerChannel, WorkerProcess, check_hint

JOIN_S = 5.0  # how long main waits for its own helper threads once the worker is gone
POLL_S = 0.1  # main waits for the worker in steps this long, so Ctrl-C is felt at once
_CHUNK = 64 * 1024
_STDERR_NOTE = "What the worker printed is above, on stderr (in a notebook, in the cell's output)."

T = TypeVar("T")


class _NoAnswer(Exception):
    """The worker did not answer within the wait's limit (it was killed)."""


class Worker:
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

    def final(self, *, ask: bool, limit: float | None = None) -> RuntimeResult:
        """The cursor's final result: asked for with a close (`ask`), or the one that follows
        its last batch. Waited for as a one-shot call's result is, unless `limit` is given: a
        worker that does not answer within `limit` seconds is killed (CURSOR_NOT_CLOSED)."""

        def answer() -> BatchMessage | RuntimeResult:
            if ask:
                self.channel.request(BatchRequest(close=True))
            return self.channel.receive()

        try:
            got = self._exchange(answer, limit)
        except _NoAnswer:
            raise _not_closed(self.runtime, limit or 0) from None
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
        while not done.wait(POLL_S):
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
        f"the runtime's worker did not answer the idle close of its cursor within {limit:g} s, "
        "so main stopped it",
        "The batches already fetched are complete, but what the cursor would have written "
        "was not done: run the call again for that. If it repeats, the source's close hangs: "
        f"{check_hint(runtime)}",
    )
