"""The runtime executor (Task 15b): a runtime call runs in a worker process in a runtime.

Storage is the fake one (`runtimes_helpers`) with the real temp-scope operations, and an
`env_spawn` that starts a `FakeProcess`: the real worker loop (`serve`) on a thread over OS
pipes, or a worker that misbehaves on purpose. One test starts the real
`python -m debox.worker` (this interpreter, with the echo plugin) instead."""

from __future__ import annotations

import _thread
import contextlib
import dataclasses
import gc
import itertools
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    FakeStorage,
    checkout_fixture,
    err,
    fake_storage,
    ok,
    storage_fixture,
)
from tests.unit.runtimes.test_select import free

import debox_echo
from debox.artifacts import MODULE as ARTIFACTS
from debox.contracts import BatchMessage, DispatchResult, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home, resolve_tenant
from debox.runs import MODULE as RUNS
from debox.runtime import Dispatcher, Handler, Outcome, Request
from debox.runtime import channel as channel_module
from debox.runtime.channel import read_frame, write_frame
from debox.runtimes import MODULE as RUNTIMES
from debox.storage import handlers as real
from debox.storage import procs, projects, scopes
from debox.tenants import service
from debox.worker.__main__ import serve

_PIDS = itertools.count(90001)


class FakeProcess:
    """A worker process: `mode` runs on a thread over OS pipes, as a real worker would on
    its stdin, stdout and stderr. "serve" is the real worker loop; the others misbehave."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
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
        ticket = self._ticket()
        write_frame(self._out, "result", _result(ticket, value_file="../out.arrow").to_bytes())
        return 0


def _result(ticket: Ticket, value_file: str | None = None) -> RuntimeResult:
    ran = DispatchResult(ticket.run_id, ticket.operation, Status.SUCCESS, report={"text": "hi"})
    return RuntimeResult(ticket.ticket_id, ran.to_dict(), value_file=value_file)


class Spawns:
    """What the fake env_spawn starts: a FakeProcess in `mode`, or with "real" this
    interpreter, isolated, in the call's temp folder with a clean environment."""

    def __init__(self) -> None:
        self.mode = "serve"
        self.argv: list[list[str]] = []
        self.started: list = []

    def start(self, argv: list[str], folder: Path):
        self.argv.append(argv)
        if self.mode == "real":
            env = projects.base_env(folder)
            proc = procs.start([sys.executable, "-I", *argv], cwd=folder, env=env)
        else:
            proc = FakeProcess(self.mode)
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

    spec = fake_storage(state)
    temp_ops = (real.TempCreate, real.TempDiscard, real.TempSweep)
    return dataclasses.replace(spec, handlers=(*spec.handlers, *temp_ops, Spawn))


@pytest.fixture
def spawns() -> Spawns:
    return Spawns()


@pytest.fixture
def d(storage, checkout, spawns):
    if not (debox_home() / "tenants" / "acme").exists():
        service.create(debox_home(), "acme")
    tenant = resolve_tenant(debox_home(), "acme")
    disp = Dispatcher(tenant, {}, RUNS.run_store(tenant))
    for spec in (executor_storage(storage, spawns), RUNTIMES, ARTIFACTS, RUNS, debox_echo.MODULE):
        disp.register(spec)
    yield disp
    disp.close()


def temps(d) -> list[str]:
    root = scopes.temp_root(d.tenant)
    return sorted(p.name for p in root.iterdir()) if root.is_dir() else []


def shown(d, run_id: str) -> dict:
    return dict(d.dispatch("runs.show", run_id=run_id).raise_for_error().report)


def after(d) -> None:
    """What every call leaves: its temp scope discarded and the runtime free."""
    assert temps(d) == []
    free("default")


# -- a call through the worker --------------------------------------------------------------


def test_a_call_runs_in_a_worker_in_the_runtime_and_says_where(d, spawns, storage):
    res = d.dispatch("echo.say", text="hi")
    report = ok(res)
    assert report["text"] == "hi"
    assert (report["runtime"], report["installed"]) == ("default", "echo")  # its first use
    assert len(report["ticket_id"]) == 26
    assert spawns.argv == [["-m", "debox.worker"]]
    (proc,) = spawns.started
    assert proc.gone
    after(d)
    again = ok(d.dispatch("echo.say", text="again"))
    assert (again["runtime"], again["installed"]) == ("default", "")  # nothing new to install
    assert again["ticket_id"] != report["ticket_id"]
    assert [op for op, _, _ in storage.calls].count("storage.env_spawn") == 2


def test_history_has_runtime_and_ticket_id_not_ticket(d):
    res = d.dispatch("echo.say", text="hi")
    report = ok(res)
    run = shown(d, res.run_id)
    assert run["status"] == "success"
    assert run["result"]["summary"] == {
        "runtime": "default",
        "installed": "echo",
        "ticket_id": report["ticket_id"],
    }
    catalogs = Path(d.tenant.root) / "catalogs"
    stored = b"".join(p.read_bytes() for p in catalogs.glob("runs.sqlite*"))
    for ticket_field in (b"plugin_versions", b"debox_version", b"planned_at"):
        assert ticket_field not in stored  # nothing of the ticket itself


def test_crashed_worker_runtime_crashed_hint(d, spawns, capsys):
    spawns.mode = "crash"
    res = d.dispatch("echo.say", text="hi")
    e = err(res, "RUNTIME_CRASHED")
    assert "exited with code 3" in e.message
    assert "debox runtimes check default, then debox runtimes reset default" in e.hint
    assert "stderr" in e.hint and "notebook" in e.hint  # where the worker's words went
    assert "worker: something broke" in capsys.readouterr().err  # ...and they did
    assert res.report["runtime"] == "default" and res.report["ticket_id"]
    assert shown(d, res.run_id)["status"] == "failed"
    (proc,) = spawns.started
    assert proc.gone
    after(d)


def test_ctrl_c_kills_worker_and_cancels_run(d, spawns):
    spawns.mode = "ctrl-c"
    with pytest.raises(KeyboardInterrupt):
        d.dispatch("echo.say", text="hi")
    (proc,) = spawns.started
    assert proc.killed.is_set() and proc.gone
    runs = d.dispatch("runs.recent", limit=5, top_level=True).raise_for_error().report["runs"]
    (run,) = [r for r in runs if r["operation"] == "echo.say"]
    assert run["status"] == "cancelled"
    after(d)


# -- the value and the effects ----------------------------------------------------------------


def test_the_value_holds_its_temp_scope_until_it_is_released(d):
    res = d.dispatch("echo.fetch_all", n=4)
    assert ok(res)["runtime"] == "default"
    table = res.value
    assert table.column("id").to_pylist() == [0, 1, 2, 3]
    assert len(temps(d)) == 1  # the table is memory-mapped from its file there
    del res, table
    gc.collect()
    assert temps(d) == []


def test_effects_the_worker_asked_for_are_applied_in_main(d):
    ok(d.dispatch("echo.register", name="made-in-a-runtime"))
    found = ok(d.dispatch("artifacts.find", type="echo"))
    assert [a["name"] for a in found["artifacts"]] == ["made-in-a-runtime"]


def test_a_value_file_outside_the_temp_scope_is_refused(d, spawns):
    spawns.mode = "outside"
    res = d.dispatch("echo.say", text="hi")
    err(res, "VALUE_NOT_IN_TEMP")
    after(d)


# -- one result per ticket, and nothing left running ------------------------------------------


@pytest.mark.parametrize(
    ("mode", "code"),
    [("batch", "TICKET_MISMATCH"), ("garbage", "CHANNEL_CORRUPT")],
)
def test_a_worker_that_breaks_the_channel_is_killed_and_reaped(d, spawns, mode, code):
    spawns.mode = mode
    res = d.dispatch("echo.say", text="hi")
    err(res, code)
    (proc,) = spawns.started
    assert proc.killed.is_set() and proc.gone
    after(d)


def test_a_worker_that_lingers_after_its_result_is_stopped(d, spawns, monkeypatch):
    monkeypatch.setattr(channel_module, "EXIT_WAIT_S", 0.2)
    spawns.mode = "linger"
    res = d.dispatch("echo.say", text="hi")
    e = err(res, "WORKER_NOT_EXITED")
    assert "run the call again" in e.hint.lower()
    (proc,) = spawns.started
    assert proc.killed.is_set() and proc.gone
    after(d)


def test_a_runtime_whose_python_does_not_start_releases_everything(d, storage):
    storage.fail["storage.env_spawn"] = DeboxError(
        ErrorCategory.EXTERNAL, "SPAWN_FAILED", "it did not start", "debox runtimes reset dev"
    )
    res = d.dispatch("echo.say", text="hi")
    err(res, "SPAWN_FAILED")
    assert res.report["runtime"] == "default"
    after(d)


# -- what is not here yet, and the debug switch -----------------------------------------------


def test_a_cursor_call_is_refused_until_cursors_run_in_runtimes(d, storage):
    res = d.dispatch("echo.fetch_many", n=4, size=2)
    e = err(res, "CURSOR_NOT_READY")
    assert "echo.fetch_all" in e.hint
    assert storage.calls == [] and temps(d) == []  # nothing made, no runtime touched


def test_debug_reaches_the_worker_as_a_flag(d, spawns, monkeypatch):
    monkeypatch.setenv("DEBOX_DEBUG", "1")
    ok(d.dispatch("echo.say", text="hi"))
    assert spawns.argv == [["-m", "debox.worker", "--debug"]]


# -- the real worker --------------------------------------------------------------------------


def test_a_real_worker_runs_echo_and_its_stderr_reaches_main(d, spawns, capsys):
    """This interpreter with the echo plugin stands in for a runtime's Python: what the
    plugin prints (print() and file descriptor 1) reaches main's stderr, never the channel."""
    spawns.mode = "real"
    res = d.dispatch("echo.say", text="héllo", shout=True)
    assert ok(res)["text"] == "HÉLLO"
    err_text = capsys.readouterr().err
    assert "echo: HÉLLO" in err_text and "echo (fd 1): HÉLLO" in err_text
    (proc,) = spawns.started
    assert isinstance(proc, procs.RuntimeProcess) and proc.poll() == 0
    after(d)
