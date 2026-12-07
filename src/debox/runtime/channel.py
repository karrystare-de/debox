"""The channel between main and a worker (`python -m debox.worker`): frames on its stdin and
stdout.

A frame is an 8-byte header, then the payload:
- `DBX`, the magic, so a stream that is not a debox channel is refused (CHANNEL_CORRUPT);
- one byte for the kind: `T` ticket and `Q` request (main to worker), `B` batch and `R`
  result (worker to main);
- the payload's length, 4 bytes, big-endian, at most `MAX_FRAME`;
- the payload: the kind's contract as JSON bytes (`Ticket`, `BatchRequest`, `BatchMessage`,
  `RuntimeResult`). Values never travel here: they are Arrow IPC files in the call's temp
  folder (`debox.runtime.values`).

Main sends one ticket, then (for a cursor) requests; the worker answers with batches, then
one final result and exits. `WorkerChannel` is main's end: it refuses a result for another
ticket or a second one (TICKET_MISMATCH), and a worker that exits or dies before its result
is RUNTIME_CRASHED. Frames are never logged: a ticket carries secrets.

A payload over `MAX_FRAME` is refused both ways, when it is written and when it is read
(FRAME_TOO_LARGE; a read one is a corrupt length). The worker checks its result first
(`check_frame_size`): one over the limit goes back as a failed result carrying that error
instead.
"""

from __future__ import annotations

import contextlib
import struct
from typing import IO, Literal, Protocol

from debox.contracts import BatchMessage, BatchRequest, RuntimeResult, Ticket
from debox.core.errors import DeboxError, ErrorCategory

FrameKind = Literal["ticket", "request", "batch", "result"]
MAX_FRAME = 64 * 1024 * 1024  # a report this large belongs in a value file
_DRAIN_CHUNK = 64 * 1024
_RESULT_HINT = "Return large data as the call's value (an Arrow table), not in its report."
_TICKET_HINT = (
    "A call's ticket carries its params, configs and answers: pass big inputs as a file "
    "(a scope and a name) or as the call's input value, not as params."
)
_MAGIC = b"DBX"
_HEADER = struct.Struct(">3scI")  # magic, kind, payload length
_CODES: dict[str, bytes] = {"ticket": b"T", "request": b"Q", "batch": b"B", "result": b"R"}
_KINDS = {code: kind for kind, code in _CODES.items()}


def write_frame(stream: IO[bytes], kind: FrameKind, payload: bytes) -> None:
    """Write one frame and flush it."""
    code = _CODES.get(kind)
    if code is None:
        raise DeboxError(
            ErrorCategory.INTERNAL,
            "UNKNOWN_FRAME_KIND",
            f"{kind!r} is not a frame kind",
            f"Frames are one of: {', '.join(_CODES)}.",
        )
    check_frame_size(len(payload), kind)
    stream.write(_HEADER.pack(_MAGIC, code, len(payload)) + payload)
    stream.flush()


def read_frame(stream: IO[bytes], *, runtime: str | None = None) -> tuple[str, bytes]:
    """The next frame's kind and payload. EOFError when the stream ends before a whole frame
    (the writer exited or died); CHANNEL_CORRUPT for bytes that are not a debox frame (its hint
    names `runtime`, the runtime the stream comes from)."""
    magic, code, size = _HEADER.unpack(_read_exactly(stream, _HEADER.size))
    kind = _KINDS.get(code)
    if magic != _MAGIC or kind is None:
        raise channel_corrupt("bytes that are not a debox frame", runtime)
    if size > MAX_FRAME:  # no debox end writes one: the length field is not a length
        raise _too_large(size, "a length no debox end sends", _read_hint(runtime))
    return kind, _read_exactly(stream, size)


class WorkerProcess(Protocol):
    """What the channel needs of a worker process (`subprocess.Popen` has it)."""

    stdin: IO[bytes] | None
    stdout: IO[bytes] | None

    def wait(self, timeout: float | None = None) -> int: ...


class WorkerChannel:
    """Main's end of one worker's channel, for one ticket. `runtime` names the runtime the
    worker runs in, for the hint when it crashes."""

    def __init__(self, process: WorkerProcess, *, runtime: str | None = None) -> None:
        self._process = process
        self._runtime = runtime
        self._ticket_id: str | None = None
        self._done = False  # the final result arrived: the channel serves nothing more
        self._cursor_done = False  # the cursor's last batch arrived: only its result is left
        self._pending: BatchMessage | RuntimeResult | None = None  # read after a broken pipe

    def __repr__(self) -> str:  # the ticket's id only: a ticket carries secrets
        return f"WorkerChannel(ticket_id={self._ticket_id!r}, runtime={self._runtime!r})"

    def send_ticket(self, ticket: Ticket) -> None:
        """Send the one ticket this channel carries."""
        if self._ticket_id is not None:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "TICKET_USED",
                f"this worker already has ticket {self._ticket_id}",
                "A worker runs one ticket: start a new worker for the next call.",
            )
        self._ticket_id = ticket.ticket_id
        self._send("ticket", ticket.to_bytes())

    def request(self, req: BatchRequest) -> None:
        """Ask an open cursor for its next batch, or to close (then `receive` the answer).
        Refused after the cursor's last batch (CURSOR_DONE). If the worker is already gone
        the answer may still be in the pipe: it is kept for `receive`; a crash is raised only
        when nothing complete is there."""
        self._check_open()
        if self._cursor_done:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "CURSOR_DONE",
                f"the cursor of ticket {self._ticket_id} already sent its last batch",
                "Nothing more can be asked of it: receive() its final result.",
            )
        stdin = self._process.stdin
        if stdin is None:
            raise _no_pipe("stdin")
        try:
            write_frame(stdin, "request", req.to_bytes())
        except OSError:  # a broken pipe: the worker is gone, maybe after a whole result
            self._pending = self._read()

    def receive(self) -> BatchMessage | RuntimeResult:
        """The worker's next message: a cursor's batch, or the final result. Once the result
        is in, the worker must exit with nothing more on stdout (TICKET_MISMATCH)."""
        if self._pending is not None:
            message, self._pending = self._pending, None
            return message
        self._check_open()
        return self._read()

    def _read(self) -> BatchMessage | RuntimeResult:
        try:
            kind, payload = read_frame(self._stdout(), runtime=self._runtime)
        except EOFError:
            raise self._crashed() from None
        if kind == "batch":
            batch = BatchMessage.from_bytes(payload)
            self._cursor_done = batch.done
            return batch
        if kind != "result":
            raise channel_corrupt(f"a {kind} frame, which only main sends", self._runtime)
        self._done = True  # the worker's one result is in, readable or not
        try:
            result = RuntimeResult.from_bytes(payload)
        finally:  # reap the worker even when its result is unreadable
            extra = self._finish()
        if result.ticket_id != self._ticket_id:
            raise _mismatch(
                f"the worker sent a result for ticket {result.ticket_id}, but it was given "
                f"ticket {self._ticket_id}",
                self._runtime,
            )
        if extra:
            raise _mismatch(
                f"the worker sent more after its result for ticket {self._ticket_id}; main "
                "accepts one result per ticket",
                self._runtime,
            )
        return result

    def _send(self, kind: FrameKind, payload: bytes) -> None:
        stdin = self._process.stdin
        if stdin is None:
            raise _no_pipe("stdin")
        try:
            write_frame(stdin, kind, payload)
        except OSError:  # a broken pipe: the worker is gone (Windows says EINVAL)
            raise self._crashed() from None

    def _stdout(self) -> IO[bytes]:
        stdout = self._process.stdout
        if stdout is None:
            raise _no_pipe("stdout")
        return stdout

    def _finish(self) -> bool:
        """After the result: whether anything followed it, once the worker has exited."""
        stdin = self._process.stdin
        if stdin is not None:  # first: a worker may wait for it to close before it exits
            with contextlib.suppress(OSError):  # already broken: the worker is gone
                stdin.close()
        stdout = self._stdout()
        extra = False
        while stdout.read(_DRAIN_CHUNK):  # discarded, never held in memory
            extra = True
        with contextlib.suppress(OSError):
            stdout.close()
        self._process.wait()
        return extra

    def _crashed(self) -> DeboxError:
        code = self._process.wait()
        return DeboxError(
            ErrorCategory.EXTERNAL,
            "RUNTIME_CRASHED",
            f"the runtime's worker exited with code {code} before it sent a result",
            check_hint(self._runtime),
        )

    def _check_open(self) -> None:
        if self._done:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "CHANNEL_CLOSED",
                f"the worker for ticket {self._ticket_id} already sent its final result",
                "A worker serves one ticket and exits after its result: start a new one.",
            )


def check_hint(runtime: str | None) -> str:
    """The hint for a runtime that may be broken: check it, then rebuild it."""
    name = _name(runtime)
    return f"debox runtimes check {name}, then debox runtimes reset {name}"


def check_frame_size(size: int, kind: FrameKind = "result") -> None:
    """Refuse a frame payload of `size` bytes if it is over `MAX_FRAME` (FRAME_TOO_LARGE),
    with a hint that fits what `kind` of frame is being written."""
    if size > MAX_FRAME:
        hint = _TICKET_HINT if kind == "ticket" else _RESULT_HINT
        raise _too_large(size, f"a {kind} frame", hint)


def _too_large(size: int, what: str, hint: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        "FRAME_TOO_LARGE",
        f"{what} of {size} bytes is over the {MAX_FRAME} byte limit",
        hint,
    )


def _read_hint(runtime: str | None) -> str:
    return (
        f"Something wrote into the channel. Run debox runtimes check {_name(runtime)}; if it "
        "repeats, report it as a debox bug."
    )


def _name(runtime: str | None) -> str:
    return runtime or "NAME"  # not known here: the person fills in the runtime's name


def _read_exactly(stream: IO[bytes], size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise EOFError(f"the channel ended {len(data)} of {size} bytes into a frame part")
        data += chunk
    return bytes(data)


def channel_corrupt(what: str, runtime: str | None) -> DeboxError:
    """CHANNEL_CORRUPT: the channel carried `what`; its hint names `runtime` when known."""
    return DeboxError(
        ErrorCategory.INTERNAL,
        "CHANNEL_CORRUPT",
        f"the worker's channel carried {what}",
        _read_hint(runtime),
    )


def _mismatch(message: str, runtime: str | None) -> DeboxError:
    return DeboxError(
        ErrorCategory.PERMISSION,
        "TICKET_MISMATCH",
        message,
        "Main accepts one result per ticket, from the worker it started for it. Run the call "
        f"again; if it repeats, check the runtime: debox runtimes check {_name(runtime)}.",
    )


def _no_pipe(which: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INTERNAL,
        "NO_WORKER_PIPE",
        f"the worker process has no {which} pipe",
        f"Start the worker with {which}=subprocess.PIPE: the channel runs over its stdin "
        "and stdout.",
    )
