"""The worker process: one ticket in on stdin, one result out on stdout (`python -m debox.worker`).

Each test starts a real worker from the dev environment, as a runtime starts it: no `DEBOX_*`
variables, and the temp folders pointing at the ticket's temp folder.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from importlib.metadata import version
from pathlib import Path

import pyarrow as pa
import pytest

from debox.contracts import Answer, Call, RuntimeResult, Ticket
from debox.core.errors import DeboxError
from debox.core.ids import new_id
from debox.runtime.channel import WorkerChannel
from debox.runtime.planner import debox_version
from debox.runtime.values import read_value

SECRET = "TICKET-SECRET-9c4e"
TIMEOUT_S = 120  # a hung worker is killed, so the test fails instead of hanging
CRASH_HINT = "debox runtimes check NAME, then debox runtimes reset NAME"


def make_ticket(tmp_path: Path, operation: str = "echo.say", params=None, **changes) -> Ticket:
    temp = tmp_path / "temp"
    temp.mkdir(exist_ok=True)
    fields = {
        "ticket_id": new_id(),
        "debox_version": debox_version(),
        "plugin_versions": {},
        "tenant": "t",
        "environment": "",
        "run_id": new_id(),
        "operation": operation,
        "params": {"text": "hi"} if params is None else params,
        "configs": {},
        "features": ("echo",),
        "answers": (),
        "children": (),
        "deferred": (),
        "temp": str(temp),
        "value_in": None,
        "runtime": None,
    }
    return Ticket(**{**fields, **changes})


class Worker:
    """A worker started like a runtime starts one, with its channel."""

    def __init__(self, tmp_path: Path, argv: tuple[str, ...] = ("-m", "debox.worker")) -> None:
        temp = tmp_path / "temp"
        temp.mkdir(exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("DEBOX_")}
        env.update(TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp))
        self.err_path = tmp_path / "worker.err"
        self._err = self.err_path.open("wb")
        self.process = subprocess.Popen(
            [sys.executable, *argv],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._err,
            env=env,
            cwd=tmp_path,
        )
        self._timer = threading.Timer(TIMEOUT_S, self.process.kill)
        self._timer.start()
        self.channel = WorkerChannel(self.process)

    def run(self, ticket: Ticket) -> RuntimeResult:
        self.channel.send_ticket(ticket)
        result = self.channel.receive()
        assert isinstance(result, RuntimeResult)
        return result

    def stderr(self) -> str:
        self._err.flush()
        return self.err_path.read_text(encoding="utf-8", errors="replace")

    def close(self) -> None:
        self._timer.cancel()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):  # the worker is gone: a broken pipe
                    stream.close()
        self._err.close()


@pytest.fixture
def worker(tmp_path):
    w = Worker(tmp_path)
    yield w
    w.close()


def errors_of(result: RuntimeResult) -> list[dict]:
    assert result.outcome["status"] == "failed"
    return list(result.outcome["errors"])


def test_worker_runs_echo_and_returns_envelope(worker, tmp_path):
    ticket = make_ticket(tmp_path, params={"text": "hi"})
    result = worker.run(ticket)
    assert result.ticket_id == ticket.ticket_id
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert result.outcome["report"] == {"text": "hi"}
    assert result.outcome["run_id"] == ticket.run_id
    assert result.outcome["operation"] == "echo.say"
    assert result.value_file is None and result.effects == ()
    assert worker.process.wait(timeout=TIMEOUT_S) == 0  # exits once its result is sent


def test_plugin_print_does_not_corrupt_channel(worker, tmp_path):
    ticket = make_ticket(tmp_path, params={"text": "hi", "shout": True})
    result = worker.run(ticket)
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert result.outcome["report"] == {"text": "HI"}
    assert worker.process.wait(timeout=TIMEOUT_S) == 0
    printed = worker.stderr()  # print() and a write to file descriptor 1 both end up here
    assert "echo: HI" in printed and "echo (fd 1): HI" in printed


def test_worker_refuses_other_ticket_version(worker, tmp_path):
    ticket = make_ticket(tmp_path, schema_version=2)
    result = worker.run(ticket)
    (error,) = errors_of(result)
    assert error["code"] == "TICKET_VERSION"
    assert "debox runtimes reset" in error["hint"]
    assert result.ticket_id == ticket.ticket_id  # still answered, so main can tell why
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"debox_version": "0.0.0+other"},
        {"plugin_versions": {"echo": "9.9.9"}},
        {"plugin_versions": {"nope": "1.0.0"}},
    ],
)
def test_worker_stale_debox_version(tmp_path, changes):
    w = Worker(tmp_path)
    try:
        result = w.run(make_ticket(tmp_path, **changes))
    finally:
        w.close()
    (error,) = errors_of(result)
    assert error["code"] == "RUNTIME_STALE"
    assert "debox runtimes reset NAME" in error["hint"]


def test_worker_matches_its_plugin_versions(worker, tmp_path):
    ticket = make_ticket(tmp_path, plugin_versions={"echo": version("debox-echo")})
    assert worker.run(ticket).outcome["status"] == "success"


def test_worker_value_written_as_ipc_in_temp(worker, tmp_path):
    ticket = make_ticket(tmp_path, operation="echo.fetch_all", params={"n": 5, "batch": 2})
    result = worker.run(ticket)
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert result.value_file is not None
    path = Path(ticket.temp) / result.value_file
    assert path.parent == Path(ticket.temp)
    assert sorted(p.name for p in Path(ticket.temp).iterdir()) == [result.value_file]
    with pa.OSFile(str(path), "rb") as f:  # the Arrow IPC file format, not the stream
        assert pa.ipc.open_file(f).num_record_batches >= 1
    table = read_value(path)
    assert table.num_rows == 5
    assert table.column("id").to_pylist() == [0, 1, 2, 3, 4]
    assert table.column_names == ["id", "name"]
    del table  # Windows: the memory map holds the file until the table is gone


def test_a_value_that_cannot_be_written_still_answers(worker, tmp_path):
    gone = tmp_path / "gone"  # the call's temp folder vanished while it ran
    ticket = make_ticket(tmp_path, operation="echo.fetch_all", params={"n": 2}, temp=str(gone))
    result = worker.run(ticket)
    (error,) = errors_of(result)
    assert error["code"] == "VALUE_NOT_WRITTEN" and result.value_file is None
    assert result.outcome["report"]  # the call's own report still goes back
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_exit_without_envelope_is_crash(worker, tmp_path):
    # a frame cut short: the worker exits without a result
    worker.process.stdin.write(b"DBXT\x00\x00\x00\x64" + b"{" * 10)
    worker.process.stdin.close()
    with pytest.raises(DeboxError) as e:
        worker.channel.receive()
    assert e.value.code == "RUNTIME_CRASHED"
    assert "exited with code 2" in e.value.message
    assert e.value.hint == CRASH_HINT
    assert "debox worker:" in worker.stderr()


def test_a_process_that_dies_is_a_crash_naming_the_runtime(tmp_path):
    w = Worker(tmp_path, ("-c", "import sys; sys.stdin.buffer.read(); sys.exit(3)"))
    try:
        channel = WorkerChannel(w.process, runtime="default")
        channel.send_ticket(make_ticket(tmp_path))
        w.process.stdin.close()  # the stand-in reads to the end, then dies
        with pytest.raises(DeboxError) as e:
            channel.receive()
    finally:
        w.close()
    assert e.value.code == "RUNTIME_CRASHED" and "exited with code 3" in e.value.message
    assert e.value.hint == "debox runtimes check default, then debox runtimes reset default"


def test_ticket_never_written_to_disk(worker, tmp_path):
    unused = Answer(Call("echo", "storage.path", {"scope": "x"}), {"path": SECRET})
    ticket = make_ticket(tmp_path, params={"text": "hi"}, answers=(unused,))
    result = worker.run(ticket)
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert worker.process.wait(timeout=TIMEOUT_S) == 0
    assert SECRET.encode() not in result.to_bytes()  # the envelope never echoes the ticket
    worker.close()  # flush and release the stderr file, so it is checked too
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files  # the stderr file at least
    assert not [p for p in files if SECRET.encode() in p.read_bytes()]


def test_worker_unknown_plugin_is_a_hinted_error(worker, tmp_path):
    result = worker.run(make_ticket(tmp_path, operation="nope.say"))
    (error,) = errors_of(result)
    assert error["code"] == "PLUGIN_NOT_INSTALLED"
    assert "debox-nope" in error["message"] and "debox runtimes install" in error["hint"]


def test_worker_reads_value_in_only_from_temp(worker, tmp_path):
    outside = tmp_path / "outside.arrow"
    outside.write_bytes(b"x")
    result = worker.run(make_ticket(tmp_path, value_in="../outside.arrow"))
    (error,) = errors_of(result)
    assert error["code"] == "VALUE_NOT_IN_TEMP" and error["hint"]


def test_worker_env_reports_names_without_debox_variables(worker, tmp_path):
    result = worker.run(make_ticket(tmp_path, operation="echo.env", params={}))
    assert result.outcome["status"] == "success", result.outcome["errors"]
    names = result.outcome["report"]["names"]
    assert names == sorted(names)
    assert not [n for n in names if n.upper().startswith("DEBOX_")]
    assert "TEMP" in {n.upper() for n in names}
    assert str(tmp_path) not in json.dumps(result.outcome["report"])  # names, never values


def test_self_test_prints_versions(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("DEBOX_")}
    done = subprocess.run(
        [sys.executable, "-m", "debox.worker", "--self-test"],
        capture_output=True,
        env=env,
        cwd=tmp_path,
        timeout=TIMEOUT_S,
    )
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    report = json.loads(done.stdout)
    assert report["debox"] == debox_version()
    assert report["packages"]["debox-echo"] == version("debox-echo")
    assert report["packages"]["pyarrow"] == pa.__version__
    assert report["failed"] == {}
