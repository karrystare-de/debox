"""Shared helpers for the worker tests: a real worker process started like a runtime starts
one, and the tickets to send it."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
from pathlib import Path

from debox.contracts import RuntimeResult, Ticket
from debox.core.ids import new_id
from debox.dispatch.channel import WorkerChannel
from debox.dispatch.planner import debox_version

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


def errors_of(result: RuntimeResult) -> list[dict]:
    assert result.outcome["status"] == "failed"
    return list(result.outcome["errors"])
