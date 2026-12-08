"""The channel between main and a worker: frames, and `WorkerChannel` over a fake process."""

from __future__ import annotations

import io
import struct
import subprocess
import threading
import time

import pytest

from debox.contracts import BatchMessage, BatchRequest, RuntimeResult, Ticket
from debox.core.errors import DeboxError
from debox.dispatch import channel as channel_module
from debox.dispatch.channel import WorkerChannel, read_frame, write_frame

CRASH_HINT = "debox runtimes check NAME, then debox runtimes reset NAME"


def ticket(ticket_id: str = "T1") -> Ticket:
    return Ticket(
        ticket_id=ticket_id,
        debox_version="0.1.0",
        plugin_versions={},
        tenant="t",
        environment="",
        run_id="R1",
        operation="echo.say",
        params={"text": "hi"},
        configs={},
        features=("echo",),
        answers=(),
        children=(),
        deferred=(),
        temp="temp",
        value_in=None,
        runtime=None,
    )


def result(ticket_id: str = "T1") -> RuntimeResult:
    return RuntimeResult(ticket_id, {"status": "success"})


def frames(*items: tuple[str, bytes]) -> bytes:
    out = io.BytesIO()
    for kind, payload in items:
        write_frame(out, kind, payload)
    return out.getvalue()


class Pipe(io.BytesIO):
    """A stdin whose bytes stay readable after the channel closes it."""

    def close(self) -> None:
        self.closed_by_channel = True


class Broken(io.RawIOBase):
    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        raise BrokenPipeError(32, "Broken pipe")


class FakeProcess:
    """A worker that has exited with `code` (or, with `runs_on`, one that runs on until it is
    killed), its output `out`."""

    def __init__(self, out: bytes = b"", code: int = 0, stdin=None, runs_on: bool = False):
        self.stdin = Pipe() if stdin is None else stdin
        self.stdout = io.BytesIO(out)
        self.code = code
        self.waited = False
        self.killed = threading.Event()
        self.runs_on = runs_on

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        if self.runs_on and not self.killed.wait(timeout):
            raise subprocess.TimeoutExpired("worker", timeout or 0)
        return -9 if self.runs_on else self.code

    def poll(self) -> int | None:
        if self.runs_on and not self.killed.is_set():
            return None
        return -9 if self.runs_on else self.code

    def kill(self) -> None:
        self.killed.set()


class Endless(io.RawIOBase):
    """A stdout that holds its result frame, then neither ends nor sends more until the
    worker is killed (something the call started keeps the pipe open)."""

    def __init__(self, first: bytes, process: FakeProcess) -> None:
        self.first = io.BytesIO(first)
        self.process = process

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        got = self.first.readinto(buffer)
        if got:
            return got
        self.process.killed.wait(30)
        return 0


class Held(io.RawIOBase):
    """A stdout that holds its result frame, then neither ends nor sends more until
    `release` is set, killed or not (something outside the worker's reach keeps the pipe
    open). Unbuffered, so closing it never waits for a read: `closed_in_read` says if it
    was closed while a read was still in progress."""

    def __init__(self, first: bytes, release: threading.Event) -> None:
        self.first = io.BytesIO(first)
        self.release = release
        self.reading = 0
        self.closed_in_read = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        got = self.first.readinto(buffer)
        if got:
            return got
        self.reading += 1
        try:
            self.release.wait(30)
            return 0
        finally:
            self.reading -= 1

    def close(self) -> None:
        self.closed_in_read = self.closed_in_read or self.reading > 0
        super().close()


# -- frames --------------------------------------------------------------------------------


def test_frames_round_trip_in_order():
    stream = io.BytesIO(
        frames(("ticket", b"{}"), ("request", b"[1]"), ("batch", b""), ("result", b"x" * 300))
    )
    assert read_frame(stream) == ("ticket", b"{}")
    assert read_frame(stream) == ("request", b"[1]")
    assert read_frame(stream) == ("batch", b"")
    assert read_frame(stream) == ("result", b"x" * 300)
    with pytest.raises(EOFError):
        read_frame(stream)


def test_frame_header_is_magic_kind_and_length():
    assert frames(("result", b"abc")) == b"DBXR" + struct.pack(">I", 3) + b"abc"


def test_read_frame_cut_short_is_eof():
    whole = frames(("result", b"0123456789"))
    for cut in (3, 8, 12):
        with pytest.raises(EOFError):
            read_frame(io.BytesIO(whole[:cut]))


@pytest.mark.parametrize("garbage", [b"hello world!", b"DBXZ\x00\x00\x00\x01x"])
def test_read_frame_refuses_what_is_not_a_frame(garbage):
    with pytest.raises(DeboxError) as e:
        read_frame(io.BytesIO(garbage))
    assert e.value.code == "CHANNEL_CORRUPT" and e.value.hint


def test_write_frame_refuses_an_unknown_kind():
    with pytest.raises(DeboxError) as e:
        write_frame(io.BytesIO(), "answer", b"{}")
    assert e.value.code == "UNKNOWN_FRAME_KIND" and "ticket, request, batch, result" in e.value.hint


def test_frames_over_the_limit_refused_both_ways(monkeypatch):
    monkeypatch.setattr(channel_module, "MAX_FRAME", 4)
    with pytest.raises(DeboxError) as e:
        write_frame(io.BytesIO(), "result", b"12345")
    assert e.value.code == "FRAME_TOO_LARGE" and e.value.hint
    big = b"DBXR" + struct.pack(">I", 5) + b"12345"
    with pytest.raises(DeboxError) as e:
        read_frame(io.BytesIO(big))
    assert e.value.code == "FRAME_TOO_LARGE"


def test_frame_too_large_hint_fits_each_case(monkeypatch):
    monkeypatch.setattr(channel_module, "MAX_FRAME", 4)
    with pytest.raises(DeboxError) as e:  # a result: its data belongs in the call's value
        write_frame(io.BytesIO(), "result", b"12345")
    assert "value" in e.value.hint and "Arrow" in e.value.hint
    with pytest.raises(DeboxError) as e:  # a ticket: its params are what is big
        write_frame(io.BytesIO(), "ticket", b"12345")
    assert "params" in e.value.hint and "Arrow table" not in e.value.hint
    big = b"DBXQ" + struct.pack(">I", 5) + b"12345"  # a length no debox end sends: corrupt
    with pytest.raises(DeboxError) as e:
        read_frame(io.BytesIO(big), runtime="default")
    assert e.value.code == "FRAME_TOO_LARGE"
    assert "debox runtimes check default" in e.value.hint and "Arrow table" not in e.value.hint


def test_send_ticket_too_large_has_the_ticket_hint(monkeypatch):
    monkeypatch.setattr(channel_module, "MAX_FRAME", 10)
    channel = WorkerChannel(FakeProcess())
    with pytest.raises(DeboxError) as e:
        channel.send_ticket(ticket())
    assert e.value.code == "FRAME_TOO_LARGE" and "params" in e.value.hint


# -- WorkerChannel -------------------------------------------------------------------------


def test_send_ticket_writes_one_ticket_frame():
    process = FakeProcess()
    channel = WorkerChannel(process)
    channel.send_ticket(ticket())
    process.stdin.seek(0)
    assert read_frame(process.stdin) == ("ticket", ticket().to_bytes())
    with pytest.raises(DeboxError) as e:
        channel.send_ticket(ticket("T2"))
    assert e.value.code == "TICKET_USED" and e.value.hint


def test_request_writes_a_request_frame():
    process = FakeProcess()
    channel = WorkerChannel(process)
    channel.send_ticket(ticket())
    channel.request(BatchRequest(size=7))
    process.stdin.seek(0)
    read_frame(process.stdin)
    kind, payload = read_frame(process.stdin)
    assert kind == "request" and BatchRequest.from_bytes(payload) == BatchRequest(size=7)


def test_receive_reads_batches_then_the_result():
    out = frames(
        ("batch", BatchMessage(3, "v1.arrow", False).to_bytes()),
        ("result", result().to_bytes()),
    )
    process = FakeProcess(out)
    channel = WorkerChannel(process)
    channel.send_ticket(ticket())
    assert channel.receive() == BatchMessage(3, "v1.arrow", False)
    got = channel.receive()
    assert isinstance(got, RuntimeResult) and got.ticket_id == "T1"
    assert process.waited and process.stdin.closed_by_channel


def test_second_result_frame_is_ticket_mismatch():
    out = frames(("result", result().to_bytes()), ("result", result().to_bytes()))
    channel = WorkerChannel(FakeProcess(out))
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "TICKET_MISMATCH" and e.value.hint


def test_result_for_another_ticket_is_ticket_mismatch():
    channel = WorkerChannel(FakeProcess(frames(("result", result("OTHER").to_bytes()))))
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "TICKET_MISMATCH"
    assert "OTHER" in e.value.message and "T1" in e.value.message


def test_a_worker_sending_a_ticket_frame_is_corrupt():
    channel = WorkerChannel(FakeProcess(frames(("ticket", b"{}"))))
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "CHANNEL_CORRUPT"


def test_exit_without_result_is_runtime_crashed():
    channel = WorkerChannel(FakeProcess(code=3))
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "RUNTIME_CRASHED"
    assert "exited with code 3" in e.value.message
    assert e.value.hint == CRASH_HINT


def test_a_corrupt_frame_kills_the_worker_still_running():
    process = FakeProcess(b"hello world!", runs_on=True)
    channel = WorkerChannel(process, exit_wait_s=5)
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "CHANNEL_CORRUPT"
    assert process.killed.is_set() and process.waited  # killed and reaped, not left running


def test_a_worker_that_does_not_exit_after_its_result_is_killed_and_its_result_kept():
    """Its result is complete and checked: it counts (the runtime may have written what it
    reports), with a warning."""
    process = FakeProcess(frames(("result", result().to_bytes())), runs_on=True)
    channel = WorkerChannel(process, runtime="default", exit_wait_s=0.2)
    channel.send_ticket(ticket())
    assert channel.warnings == ()
    started = time.monotonic()
    got = channel.receive()
    assert time.monotonic() - started < 5
    assert isinstance(got, RuntimeResult) and got.ticket_id == "T1"
    (warning,) = channel.warnings
    assert warning.code == "WORKER_NOT_EXITED" and "0.2 s" in warning.message
    assert "applied" in warning.hint and "debox runtimes check default" in warning.hint
    assert process.killed.is_set()


def test_output_that_never_ends_after_the_result_is_bounded():
    process = FakeProcess(runs_on=True)
    process.stdout = io.BufferedReader(Endless(frames(("result", result().to_bytes())), process))
    channel = WorkerChannel(process, exit_wait_s=0.2)
    channel.send_ticket(ticket())
    started = time.monotonic()
    assert channel.receive().ticket_id == "T1"
    assert time.monotonic() - started < 5
    assert [w.code for w in channel.warnings] == ["WORKER_NOT_EXITED"]
    assert process.killed.is_set() and process.stdout.closed


def test_a_stdout_the_drain_still_reads_is_never_closed():
    """Closing a stream another thread reads waits for that read: a hang. Main's ends of
    the pipes close only once nothing reads them."""
    release = threading.Event()
    process = FakeProcess(runs_on=True)
    process.stdout = Held(frames(("result", result().to_bytes())), release)
    channel = WorkerChannel(process, exit_wait_s=0.05)
    channel.send_ticket(ticket())
    assert channel.receive().ticket_id == "T1"
    assert [w.code for w in channel.warnings] == ["WORKER_NOT_EXITED"]
    assert channel.close_pipes() is False  # the drain still reads stdout
    assert process.stdin.closed_by_channel and not process.stdout.closed
    release.set()  # what held the pipe let go: the drain ends, then stdout can close
    deadline = time.monotonic() + 10
    while not channel.close_pipes():
        assert time.monotonic() < deadline, "the drain never ended"
        time.sleep(0.01)
    assert process.stdout.closed and not process.stdout.closed_in_read


def test_a_worker_whose_output_ended_but_runs_on_is_killed_as_crashed():
    process = FakeProcess(runs_on=True)
    channel = WorkerChannel(process, exit_wait_s=0.2)
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "RUNTIME_CRASHED" and process.killed.is_set()
    assert "exited with code -9" in e.value.message


def test_the_exit_wait_defaults_to_the_modules_bound(monkeypatch):
    monkeypatch.setattr(channel_module, "EXIT_WAIT_S", 0.2)
    process = FakeProcess(frames(("result", result().to_bytes())), runs_on=True)
    channel = WorkerChannel(process)
    channel.send_ticket(ticket())
    channel.receive()
    assert [w.code for w in channel.warnings] == ["WORKER_NOT_EXITED"]


def test_crash_hint_names_the_runtime_when_known():
    channel = WorkerChannel(FakeProcess(code=-9), runtime="default")
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert "exited with code -9" in e.value.message
    assert e.value.hint == "debox runtimes check default, then debox runtimes reset default"


@pytest.mark.parametrize("out", [b"hello world!", frames(("ticket", b"{}"))])
def test_corrupt_hint_names_the_runtime(out):
    channel = WorkerChannel(FakeProcess(out), runtime="default")
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "CHANNEL_CORRUPT"
    assert "debox runtimes check default" in e.value.hint and "NAME" not in e.value.hint


@pytest.mark.parametrize(
    "out",
    [
        frames(("result", result("OTHER").to_bytes())),
        frames(("result", result().to_bytes()), ("result", result().to_bytes())),
    ],
)
def test_mismatch_hint_names_the_runtime(out):
    channel = WorkerChannel(FakeProcess(out), runtime="default")
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "TICKET_MISMATCH"
    assert "debox runtimes check default" in e.value.hint and "NAME" not in e.value.hint


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b"not json", "INVALID_CONTRACT"),
        (b'{"schema_version": 99, "ticket_id": "T1", "outcome": {}}', "RESULT_VERSION"),
    ],
)
def test_an_unreadable_result_still_reaps_the_worker(payload, code):
    process = FakeProcess(frames(("result", payload)))
    channel = WorkerChannel(process)
    channel.send_ticket(ticket())
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == code
    assert process.waited and process.stdin.closed_by_channel  # reaped, not left running
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "CHANNEL_CLOSED"


def test_a_broken_pipe_on_send_is_runtime_crashed():
    channel = WorkerChannel(FakeProcess(code=1, stdin=Broken()))
    with pytest.raises(DeboxError) as e:
        channel.send_ticket(ticket())
    assert e.value.code == "RUNTIME_CRASHED" and "exited with code 1" in e.value.message


def test_receive_after_the_result_is_refused():
    channel = WorkerChannel(FakeProcess(frames(("result", result().to_bytes()))))
    channel.send_ticket(ticket())
    channel.receive()
    with pytest.raises(DeboxError) as e:
        channel.receive()
    assert e.value.code == "CHANNEL_CLOSED" and e.value.hint
    with pytest.raises(DeboxError) as e:
        channel.request(BatchRequest(close=True))
    assert e.value.code == "CHANNEL_CLOSED"


def test_a_request_after_the_done_batch_is_refused_with_a_hint():
    out = frames(("batch", BatchMessage(1, None, True).to_bytes()), ("result", result().to_bytes()))
    channel = WorkerChannel(FakeProcess(out), runtime="default")
    channel.send_ticket(ticket())
    assert channel.receive() == BatchMessage(1, None, True)
    with pytest.raises(DeboxError) as e:
        channel.request(BatchRequest(size=2))
    assert e.value.code == "CURSOR_DONE"
    assert "receive" in e.value.hint and "result" in e.value.hint
    got = channel.receive()  # the result was not discarded
    assert isinstance(got, RuntimeResult) and got.ticket_id == "T1"


def test_a_broken_pipe_on_request_still_delivers_a_result_in_the_pipe():
    # the worker ended on its own with its whole result written: not a crash
    process = FakeProcess(frames(("result", result().to_bytes())), stdin=Pipe())
    channel = WorkerChannel(process)
    channel.send_ticket(ticket())
    process.stdin = Broken()  # the worker exited: its end of the pipe is gone
    channel.request(BatchRequest(size=2))
    got = channel.receive()
    assert isinstance(got, RuntimeResult) and got.ticket_id == "T1"


def test_a_broken_pipe_on_request_without_a_result_is_runtime_crashed():
    process = FakeProcess(code=3, stdin=Pipe())
    channel = WorkerChannel(process)
    channel.send_ticket(ticket())
    process.stdin = Broken()
    with pytest.raises(DeboxError) as e:
        channel.request(BatchRequest(size=2))
    assert e.value.code == "RUNTIME_CRASHED" and "exited with code 3" in e.value.message


def test_finishing_closes_stdin_then_drains_stdout_and_closes_it():
    order: list[str] = []

    class Stdout(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            order.append("read")
            assert size > 0  # in bounded chunks, never all at once
            return super().read(size)

        def close(self) -> None:
            order.append("close stdout")
            super().close()

    class Stdin(Pipe):
        def close(self) -> None:
            order.append("close stdin")
            super().close()

    process = FakeProcess(stdin=Stdin())
    process.stdout = Stdout(frames(("result", result().to_bytes())))
    channel = WorkerChannel(process)
    channel.send_ticket(ticket())
    channel.receive()
    assert order.index("close stdin") < order.index("read", order.index("close stdin"))
    assert order[-1] == "close stdout" and process.stdout.closed


def test_a_worker_waiting_on_stdin_after_its_result_does_not_hang_main(tmp_path):
    import subprocess
    import sys
    import threading
    import time

    script = chr(10).join(
        [
            "import sys",
            "from debox.contracts import RuntimeResult, Ticket",
            "from debox.dispatch.channel import read_frame, write_frame",
            "_, raw = read_frame(sys.stdin.buffer)",
            "ticket_id = Ticket.from_bytes(raw).ticket_id",
            "write_frame(sys.stdout.buffer, 'result', RuntimeResult(ticket_id, {}).to_bytes())",
            "sys.stdin.buffer.read()",  # waits for main to close stdin before it exits
        ]
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        cwd=tmp_path,
    )
    killer = threading.Timer(30, process.kill)  # a hang fails the test below, not the run
    killer.start()
    try:
        channel = WorkerChannel(process)
        channel.send_ticket(ticket())
        started = time.monotonic()
        got = channel.receive()
        assert time.monotonic() - started < 15, "main waited for a worker that waits for main"
    finally:
        killer.cancel()
        process.kill()
        process.wait()
    assert isinstance(got, RuntimeResult) and got.ticket_id == "T1"


def test_channel_repr_shows_no_ticket():
    channel = WorkerChannel(FakeProcess())
    channel.send_ticket(ticket())
    assert "hi" not in repr(channel) and "T1" in repr(channel)
