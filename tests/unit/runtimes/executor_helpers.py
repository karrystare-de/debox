"""Shared helpers for the runtime executor's tests (`test_executor`, `test_cursors`).

Storage is the fake one (`runtimes_helpers`) with the real temp-scope operations, and an
`env_spawn` that starts a `FakeProcess`: the real worker loop (`serve`) on a thread over OS
pipes, or a worker that misbehaves on purpose; with `Spawns.mode = "real"` it starts the real
`python -m debox.worker` (this interpreter, with the echo plugin) instead."""

from __future__ import annotations

import _thread
import contextlib
import dataclasses
import itertools
import os
import subprocess
import sys
import threading
from pathlib import Path

import pyarrow as pa
import pytest
from tests.unit.runtimes.runtimes_helpers import FakeStorage, fake_storage, free

import debox_echo
from debox.artifacts import MODULE as ARTIFACTS
from debox.contracts import (
    BatchMessage,
    DeferredGrant,
    DispatchResult,
    Effect,
    RuntimeResult,
    Status,
    Ticket,
)
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, Handler, Outcome, Request
from debox.dispatch.channel import read_frame, write_frame
from debox.dispatch.values import write_value
from debox.runs import MODULE as RUNS
from debox.runtimes import MODULE as RUNTIMES
from debox.storage import handlers as real
from debox.storage import procs, projects, scopes
from debox.tenants import service
from debox.worker.__main__ import serve

_PIDS = itertools.count(90001)


class FakeProcess:
    """A worker process: `mode` runs on a thread over OS pipes, as a real worker would on
    its stdin, stdout and stderr. "serve" is the real worker loop; the others misbehave
    (`arg` is what a mode needs, such as a batch's file name)."""

    def __init__(self, mode: str, arg: str | None = None) -> None:
        self.mode = mode
        self.arg = arg
        self.pid = next(_PIDS)
        self.returncode: int | None = None
        self.killed = threading.Event()
        self._done = threading.Event()
        to_r, to_w = os.pipe()
        from_r, from_w = os.pipe()
        err_r, err_w = os.pipe()
        self.stdin = os.fdopen(to_w, "wb")
        self.stdout = os.fdopen(from_r, "rb")
        self.stderr = os.fdopen(err_r, "rb")
        self._in = os.fdopen(to_r, "rb")
        self._out = os.fdopen(from_w, "wb")
        self._err = os.fdopen(err_w, "wb")
        threading.Thread(target=self._main, name="fake-worker", daemon=True).start()

    # -- the process handle main sees -------------------------------------------------------

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("fake worker", timeout or 0)
        assert self.returncode is not None
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode if self._done.is_set() else None

    def kill(self) -> None:
        self.killed.set()
        if self.mode == "serve":  # the real loop ends when its stdin does, as at a kill
            with contextlib.suppress(OSError):
                self.stdin.close()

    @property
    def gone(self) -> bool:
        """Reaped, with main's ends of its pipes closed."""
        streams = (self.stdin, self.stdout, self.stderr)
        return self.poll() is not None and all(s.closed for s in streams)

    # -- the worker -------------------------------------------------------------------------

    def _main(self) -> None:
        code = 1
        try:
            code = getattr(self, f"_{self.mode.replace('-', '_')}")()
        finally:
            for stream in (self._in, self._out, self._err):
                with contextlib.suppress(OSError):
                    stream.close()
            self.returncode = -9 if self.killed.is_set() and self.mode != "serve" else code
            self._done.set()

    def _serve(self) -> int:
        return serve(self._in, self._out)

    def _ticket(self) -> Ticket:
        _, raw = read_frame(self._in)
        return Ticket.from_bytes(raw)

    def _until_killed(self) -> int:
        self.killed.wait(30)
        return -9

    def _crash(self) -> int:
        self._ticket()
        self._err.write(b"worker: something broke\n")
        self._err.flush()
        return 3

    def _ctrl_c(self) -> int:
        self._ticket()
        _thread.interrupt_main()  # Ctrl-C in main while it waits for the result
        return self._until_killed()

    def _linger(self) -> int:
        ticket = self._ticket()
        write_frame(self._out, "result", _result(ticket).to_bytes())
        return self._until_killed()  # never exits, never closes its stdout

    def _held(self) -> int:
        """Exits after its result, but something outside its reach holds its stdout open
        (`held_fd`, until the test closes it)."""
        ticket = self._ticket()
        write_frame(self._out, "result", _result(ticket).to_bytes())
        self.held_fd = os.dup(self._out.fileno())
        return 0

    def _batch(self) -> int:
        self._ticket()
        write_frame(self._out, "batch", BatchMessage(1, None, False).to_bytes())
        return self._until_killed()

    def _garbage(self) -> int:
        self._ticket()
        self._out.write(b"this is not a frame at all")
        self._out.flush()
        return self._until_killed()

    def _outside(self) -> int:
        """A result whose value file is outside the call's temp scope, after the effects
        its ticket allowed (one each)."""
        ticket = self._ticket()
        result = _with_effects(_result(ticket, value_file="../out.arrow"), ticket)
        write_frame(self._out, "result", result.to_bytes())
        return 0

    def _rows(self) -> int:
        ticket = self._ticket()
        write_frame(self._out, "result", _result(ticket, report={"items": ROWS}).to_bytes())
        return 0

    def _own_keys(self) -> int:
        ticket = self._ticket()
        write_frame(self._out, "result", _result(ticket, report=OWN_KEYS).to_bytes())
        return 0

    # -- a cursor's worker ------------------------------------------------------------------

    def _first_batch(self, name: str | None = None) -> Ticket:
        """Read the ticket and send a first batch of two rows (`name`: the file it names)."""
        ticket = self._ticket()
        written = write_value(pa.table({"id": [0, 1]}), Path(ticket.temp))
        message = BatchMessage(2, written if name is None else name, False)
        write_frame(self._out, "batch", message.to_bytes())
        return ticket

    def _cursor_crash(self) -> int:
        """Dies on the request for the second batch."""
        self._first_batch()
        read_frame(self._in)
        self._err.write(b"worker: something broke mid-cursor\n")
        self._err.flush()
        return 3

    def _cursor_ctrl_c(self) -> int:
        """Ctrl-C in main while it waits for the second batch."""
        self._first_batch()
        read_frame(self._in)
        _thread.interrupt_main()
        return self._until_killed()

    def _cursor_bad_batch(self) -> int:
        """A first batch whose file name (`arg`) is not a plain name in the temp scope; it
        answers the close that follows with its result and the effects its ticket allows."""
        ticket = self._first_batch(self.arg)
        read_frame(self._in)
        write_frame(self._out, "result", _with_effects(_result(ticket), ticket).to_bytes())
        return 0

    def _cursor_bad_second_batch(self) -> int:
        """A good first batch, then one whose file name (`arg`) is not a plain name in the
        temp scope; the close that follows is answered as `_cursor_bad_batch` does."""
        ticket = self._first_batch()
        read_frame(self._in)
        write_frame(self._out, "batch", BatchMessage(2, self.arg, False).to_bytes())
        read_frame(self._in)
        write_frame(self._out, "result", _with_effects(_result(ticket), ticket).to_bytes())
        return 0

    def _cursor_hang(self) -> int:
        """Never answers a request, a close included."""
        self._first_batch()
        read_frame(self._in)
        return self._until_killed()

    def _cursor_slow_close(self) -> int:
        """Takes `arg` seconds to close its source, then answers the close with its result
        and the effects its ticket allows (unless it is killed first)."""
        ticket = self._first_batch()
        read_frame(self._in)
        if self.killed.wait(float(self.arg or 0)):
            return -9
        write_frame(self._out, "result", _with_effects(_result(ticket), ticket).to_bytes())
        return 0


ROWS = [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
OWN_KEYS = {"text": "hi", "runtime": "theirs", "installed": 7, "ticket_id": None}


def _effect(grant: DeferredGrant) -> Effect:
    """What a worker asks main to do under `grant`; a folder grant's file goes inside it."""
    params = dict(grant.call.params)
    if grant.path_under is not None:
        params["path"] = f"{grant.path_under}/a.csv"
    return Effect(grant.call.module, grant.call.operation, params)


def _with_effects(result: RuntimeResult, ticket: Ticket) -> RuntimeResult:
    """`result` asking main for one effect under each deferred grant of its ticket."""
    effects = tuple(_effect(grant) for grant in ticket.deferred)
    return dataclasses.replace(result, effects=effects)


def _result(
    ticket: Ticket, value_file: str | None = None, report: dict | None = None
) -> RuntimeResult:
    report = {"text": "hi"} if report is None else report
    ran = DispatchResult(ticket.run_id, ticket.operation, Status.SUCCESS, report=report)
    return RuntimeResult(ticket.ticket_id, ran.to_dict(), value_file=value_file)


class Spawns:
    """What the fake env_spawn starts: a FakeProcess in `mode`, or with "real" this
    interpreter, isolated, in the call's temp folder with a clean environment."""

    def __init__(self) -> None:
        self.mode = "serve"
        self.arg: str | None = None  # what the mode needs (FakeProcess.arg)
        self.argv: list[list[str]] = []
        self.started: list = []

    def start(self, argv: list[str], folder: Path):
        self.argv.append(argv)
        if self.mode == "real":
            env = projects.base_env(folder)
            proc = procs.start([sys.executable, "-I", *argv], cwd=folder, env=env)
        else:
            proc = FakeProcess(self.mode, self.arg)
        self.started.append(proc)
        return proc


def executor_storage(state: FakeStorage, spawns: Spawns):
    """The fake storage, with the real temp-scope operations and a fake env_spawn."""

    class Spawn(Handler):
        name = "storage.env_spawn"
        module = "storage"
        params_cls = real.EnvSpawnParams
        safety_tier = "S0"
        hidden = True

        def on_handle(self, request: Request) -> Outcome:
            p = request.params
            state.calls.append((self.name, request.caller, {"scope": p.scope, "argv": p.argv}))
            if self.name in state.fail:
                raise state.fail[self.name]
            proc = spawns.start(list(p.argv), scopes.temp_root(self.context.tenant) / p.temp)
            return Outcome(report={"scope": p.scope, "temp": p.temp, "pid": proc.pid}, value=proc)

    class WriteFile(Handler):
        """Writes nothing: reports the file as storage would."""

        name = "storage.write_file"
        module = "storage"
        params_cls = real.WriteFileParams
        safety_tier = "S1"

        def on_handle(self, request: Request) -> Outcome:
            p = request.params
            state.calls.append((self.name, request.caller, {"scope": p.scope, "path": p.path}))
            written = {"scope": p.scope, "rel_path": p.path, "size": 0, "sha256": "-"}
            return Outcome(report={**written, "action": "written"})

    class TempCreate(real.TempCreate):
        def on_handle(self, request: Request) -> Outcome:
            if self.name in state.fail:
                raise state.fail[self.name]
            return super().on_handle(request)

    spec = fake_storage(state)
    temp_ops = (TempCreate, real.TempDiscard, real.TempSweep)
    return dataclasses.replace(spec, handlers=(*spec.handlers, *temp_ops, Spawn, WriteFile))


@pytest.fixture(name="spawns")
def spawns_fixture() -> Spawns:
    return Spawns()


@pytest.fixture(name="make_exec_d")
def make_exec_d_fixture(storage, checkout, spawns):
    """make_exec_d(**configs): a dispatcher for tenant acme with the real runtimes module
    (and its executor), the fake storage, artifacts, run history and the echo plugin."""
    made = []

    def make(**configs):
        if not (debox_home() / "tenants" / "acme").exists():
            service.create(debox_home(), "acme")
        tenant = resolve_tenant(debox_home(), "acme")
        disp = Dispatcher(tenant, configs, RUNS.run_store(tenant))
        specs = (executor_storage(storage, spawns), RUNTIMES, ARTIFACTS, RUNS, debox_echo.MODULE)
        for spec in specs:
            disp.register(spec)
        made.append(disp)
        return disp

    yield make
    for disp in made:
        disp.close()


@pytest.fixture(name="d")
def exec_d_fixture(make_exec_d):
    return make_exec_d()


def temps(d) -> list[str]:
    root = scopes.temp_root(d.tenant)
    return sorted(p.name for p in root.iterdir()) if root.is_dir() else []


def shown(d, run_id: str) -> dict:
    return dict(d.dispatch("runs.show", run_id=run_id).raise_for_error().report)


def after(d) -> None:
    """What every call leaves: its temp scope discarded and the runtime free."""
    assert temps(d) == []
    free("default")
