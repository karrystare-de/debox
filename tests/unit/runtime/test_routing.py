"""Routing: a `runs_in="runtime"` operation goes to the executor, never to its handler."""

from __future__ import annotations

from pathlib import Path

import pytest

import debox_echo
from debox import modules
from debox.contracts import Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError
from debox.core.tenant import TenantContext
from debox.runtime import Dispatcher, FetchConfig, ModuleSpec, Outcome
from debox.testing import inline_session


class Store:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def started(self, **run):
        self.events.append(("started", run["operation"]))

    def finished(self, result):
        self.events.append(("finished", result.operation))

    def cancelled(self, run_id, reason):
        self.events.append(("cancelled", run_id))


class FakeExecutor:
    def __init__(self, context) -> None:
        self.context = context
        self.calls = []
        self.closed = False

    def execute(self, call):
        self.calls.append(call)
        return Outcome(report={"ran": call.request.operation})

    def next_batch(self, cursor_id, size):
        raise AssertionError("not used")

    def close_cursor(self, cursor_id):
        raise AssertionError("not used")

    def close(self):
        self.closed = True


def tenant(tmp_path: Path) -> TenantContext:
    return TenantContext("acme", tmp_path / "acme", None, False)


def test_runtime_op_without_executor_refused(tmp_path):
    store = Store()
    d = Dispatcher(tenant(tmp_path), {}, store)
    d.register(debox_echo.MODULE)
    res = d.dispatch("echo.say", text="hi")
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert e.code == "NO_EXECUTOR"
    assert "use debox.session(), which registers runtimes" in e.hint
    assert store.events == []  # refused before anything ran: not recorded


def test_runtime_op_goes_to_the_executor_and_is_recorded(tmp_path):
    made: list[FakeExecutor] = []

    def provide(context):
        made.append(FakeExecutor(context))
        return made[-1]

    store = Store()
    cfg = FetchConfig(scope="x")  # echo fetches rows: its config is a FetchConfig
    d = Dispatcher(tenant(tmp_path), {"echo": cfg}, store)
    d.register(debox_echo.MODULE)
    d.register(ModuleSpec("exec", ModuleConfig, (), executor=provide))
    assert len(d.session_id) == 26  # a ULID made at init
    res = d.dispatch("echo.say", text="hi")
    assert res.status is Status.SUCCESS, res.errors
    assert dict(res.report) == {"ran": "echo.say"}
    (ex,) = made
    (call,) = ex.calls
    assert call.handler.name == "echo.say"
    assert call.request.params.text == "hi" and call.request.run_id == res.run_id
    assert call.configs["echo"] is cfg
    assert ex.context.module == "exec"
    assert store.events == [("started", "echo.say"), ("finished", "echo.say")]
    d.dispatch("echo.say", text="again")
    assert len(made) == 1  # one executor per dispatcher
    d.close()
    assert ex.closed


def test_history_keeps_how_an_executor_ran_a_call_never_over_the_handlers_keys(tmp_path):
    """Every executed call's history says which runtime ran it, what was installed for it
    and its ticket's id, though the handler names none of them; never the ticket itself.
    The report gains them only under keys the handler's own report does not use."""
    kept: list = []

    class Keeping(Store):
        def finished(self, result):
            kept.append((result.operation, dict(result.report)))

    ran = {"runtime": "default", "installed": "echo", "ticket_id": "T1", "ticket": {"s": "x"}}

    class Reporting(FakeExecutor):
        def execute(self, call):
            if call.request.operation == "echo.fetch_many":
                return Outcome(cursor="C1", execution=ran)
            return Outcome(report={"text": "hi", "runtime": "its own"}, execution=ran)

        def close_cursor(self, cursor_id):
            return Outcome(report={"rows": 0})

    d = Dispatcher(tenant(tmp_path), {}, Keeping())
    d.register(debox_echo.MODULE)
    d.register(ModuleSpec("exec", ModuleConfig, (), executor=Reporting))
    res = d.dispatch("echo.say", text="hi")
    assert res.ok, res.errors
    assert dict(res.report) == {
        "text": "hi",
        "runtime": "its own",  # the handler's, never overwritten
        "installed": "echo",
        "ticket_id": "T1",
    }
    opened = d.dispatch("echo.fetch_many", n=2, size=1)
    assert opened.ok and opened.report["ticket_id"] == "T1"
    closed = d.close_cursor("C1")  # the cursor's run finishes when it closes
    assert closed.ok and closed.report["runtime"] == "default"
    where = {"runtime": "default", "installed": "echo", "ticket_id": "T1"}
    assert kept == [("echo.say", where), ("echo.fetch_many", where)]
    d.close()


def test_inline_echo_round_trip_records_run():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        res = s.dispatch("echo.say", text="hi")
        assert res.status is Status.SUCCESS, res.errors
        assert dict(res.report) == {"text": "hi"}
        shown = s.dispatch("runs.show", run_id=res.run_id).raise_for_error().report
        assert (shown["operation"], shown["status"]) == ("echo.say", "success")
        assert shown["params"] == {"text": "hi", "shout": False}
        scopes = s.context.temp / "scopes"
        assert scopes.is_dir() and not any(scopes.iterdir())  # the call's temp scope is gone
        assert s.dispatch("storage.list", kind="temp").report["scopes"] == []


def test_inline_session_registers_a_stand_in_runtimes_module():
    with inline_session("other", modules=(debox_echo.MODULE,)) as s:
        assert s.context.name == "other"
        assert s.dispatcher.executor_module() == "runtimes"
        names = {m.name for m in s.dispatcher.modules()}
        assert {"storage", "artifacts", "runs", "echo", "runtimes"} <= names
    with pytest.raises(DeboxError) as ei:
        inline_session(echo=ModuleConfig())  # echo is not registered: its config is refused
    assert ei.value.code == "INVALID_CONFIG"


def test_executor_close_failure_is_reported(tmp_path):
    class Stuck(FakeExecutor):
        def close(self):
            raise OSError("stuck")

    d = Dispatcher(tenant(tmp_path), {}, Store())
    d.register(debox_echo.MODULE)
    d.register(ModuleSpec("exec", ModuleConfig, (), executor=Stuck))
    assert d.dispatch("echo.say", text="hi").status is Status.SUCCESS
    (problem,) = d.close()
    assert problem.code == "SHUTDOWN_FAILED" and problem.hint


def test_inline_temp_left_behind_is_a_warning(monkeypatch):
    def refuse(path, **kw):
        raise PermissionError("in use")

    with inline_session(modules=(debox_echo.MODULE,)) as s, monkeypatch.context() as m:
        m.setattr("debox.storage.temp.remove_tree", refuse)  # undone before the session closes
        res = s.dispatch("echo.say", text="hi")
    assert res.status is Status.SUCCESS
    assert [w.code for w in res.warnings] == ["TEMP_NOT_REMOVED"] and res.warnings[0].hint


def test_inline_temp_left_behind_after_a_failure_is_a_warning(monkeypatch):
    def refuse(path, **kw):
        raise PermissionError("in use")

    with inline_session(modules=(debox_echo.MODULE,)) as s, monkeypatch.context() as m:
        m.setattr("debox.storage.temp.remove_tree", refuse)  # undone before the session closes
        res = s.dispatch("echo.secret", profile="prod")  # planning fails: no vault module here
    assert res.status is Status.FAILED
    assert [e.code for e in res.errors] == ["UNKNOWN_OPERATION"]
    assert [w.code for w in res.warnings] == ["TEMP_NOT_REMOVED"] and res.warnings[0].hint


def test_inline_session_never_registers_the_real_runtimes(monkeypatch):
    def real(context):
        raise AssertionError("the real runtimes executor ran")

    real_spec = ModuleSpec("runtimes", ModuleConfig, (), executor=real)
    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, real_spec))
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        (spec,) = [m for m in s.dispatcher.modules() if m.name == "runtimes"]
        assert spec.executor is not real
        res = s.dispatch("echo.say", text="hi")
        assert res.status is Status.SUCCESS, res.errors
