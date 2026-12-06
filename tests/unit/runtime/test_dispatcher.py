from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from debox.contracts import DispatchResult, ErrorCategory, Issue, Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError
from debox.core.params import Params
from debox.core.tenant import TenantContext
from debox.runtime import (
    Dispatcher,
    Handler,
    HandlerError,
    ModuleSpec,
    NullRunStore,
    Outcome,
    Request,
)

SEEN: list[Request] = []


@dataclass(frozen=True, kw_only=True)
class EchoParams(Params):
    name: str
    count: int = 1
    token: str | None = field(default=None, metadata={"internal": True})


class Echo(Handler):
    """Echo the params back.

    Longer text that is not the one-line help.
    """

    name = "a.echo"
    module = "a"
    params_cls = EchoParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        SEEN.append(request)
        return Outcome(report={"name": request.params.name, "count": request.params.count})


class Write(Handler):
    """Pretend to write."""

    name = "a.write"
    module = "a"
    safety_tier = "S1"

    def on_handle(self, request):
        return Outcome(report={"wrote": True})


class Child(Handler):
    """Child op that records its request."""

    name = "b.child"
    module = "b"
    params_cls = EchoParams
    safety_tier = "S0"

    def on_handle(self, request):
        SEEN.append(request)
        if request.params.name == "fail":
            raise DeboxError(ErrorCategory.CONFLICT, "CHILD_BROKE", "child broke", "fix the child")
        return Outcome(report={"token": request.params.token}, value=[1, 2])


@dataclass(frozen=True, kw_only=True)
class ParentParams(Params):
    child_name: str = "ok"
    check: bool = True


class Parent(Handler):
    """Call the child."""

    name = "a.parent"
    module = "a"
    params_cls = ParentParams
    safety_tier = "S0"

    def on_handle(self, request):
        SEEN.append(request)
        p = request.params
        res = self.context.dispatch(
            "b.child", value="v", check=p.check, name=p.child_name, token="secret-ok"
        )
        return Outcome(report={"child_status": res.status.value}, value=res.value)


class Loop(Handler):
    """Calls itself forever."""

    name = "a.loop"
    module = "a"
    safety_tier = "S0"

    def on_handle(self, request):
        return Outcome(value=self.context.dispatch("a.loop").value)


class Boom(Handler):
    """Raise an unexpected error."""

    name = "a.boom"
    module = "a"
    safety_tier = "S0"

    def on_handle(self, request):
        raise ValueError("password=hunter2 dsn=oracle://x")


EVENTS: list[str] = []


class BadInit(Handler):
    """Fails to start."""

    name = "a.badinit"
    module = "a"
    safety_tier = "S0"

    def on_init(self, context):
        EVENTS.append("init")
        raise RuntimeError("cannot open password=hunter2")

    def on_handle(self, request):  # pragma: no cover - never reached
        return Outcome()

    def on_shutdown(self):
        EVENTS.append("shutdown")


class Counted(Handler):
    """Counts lifecycle calls."""

    name = "a.counted"
    module = "a"
    safety_tier = "S0"

    def on_init(self, context):
        EVENTS.append(f"init:{context.config.scope}")

    def on_handle(self, request):
        return Outcome()

    def on_shutdown(self):
        EVENTS.append("shutdown")


class Global(Handler):
    """Runs without a tenant."""

    name = "g.list"
    module = "g"
    safety_tier = "S1"
    needs_tenant = False

    def on_handle(self, request):
        return Outcome(report={"tenant": self.context.tenant})


class Store:
    def __init__(self, fail: bool = False) -> None:
        self.events: list[tuple] = []
        self.fail = fail

    def started(self, request, *, module, safety_tier):
        if self.fail:
            raise OSError("disk full")
        self.events.append(
            (
                "started",
                request.run_id,
                request.operation,
                request.caller,
                request.parent_run_id,
                module,
                safety_tier,
            )
        )

    def finished(self, result):
        self.events.append(("finished", result.run_id, result.status))

    def cancelled(self, run_id, reason):
        self.events.append(("cancelled", run_id, reason))


A = ModuleSpec("a", ModuleConfig, (Echo, Write, Parent, Loop, Boom, BadInit, Counted))
B = ModuleSpec("b", ModuleConfig, (Child,))
G = ModuleSpec("g", ModuleConfig, (Global,))


@pytest.fixture(autouse=True)
def _reset():
    SEEN.clear()
    EVENTS.clear()


def tenant(archived=False) -> TenantContext:
    return TenantContext("acme", Path("/nowhere/acme"), None, archived)


def make(store=None, archived=False, configs=None, t="default") -> Dispatcher:
    d = Dispatcher(
        tenant(archived) if t == "default" else t, configs or {}, store or NullRunStore()
    )
    for spec in (A, B, G):
        d.register(spec)
    return d


def err(res: DispatchResult) -> Issue:
    assert res.status is Status.FAILED, res
    assert res.errors[0].hint, res.errors[0]  # QoL: every failure says how to fix it
    return res.errors[0]


# -- the seven named tests ------------------------------------------------------------


def test_params_parsed_before_handle():
    res = make().dispatch("a.echo", name="x", count=3)
    assert res.status is Status.SUCCESS
    assert res.report == {"name": "x", "count": 3}
    (req,) = SEEN
    assert isinstance(req.params, EchoParams) and req.params.count == 3
    assert req.caller is None and req.parent_run_id is None and req.operation == "a.echo"
    # CLI strings are coerced
    assert make().dispatch("a.echo", from_cli=True, name="x", count="4").report["count"] == 4


def test_unknown_param_refused_with_hint():
    res = make().dispatch("a.echo", name="x", cuont=2)
    e = err(res)
    assert e.code == "INVALID_PARAMS" and e.category is ErrorCategory.INVALID_INPUT
    assert "Did you mean `count`?" in e.hint
    assert SEEN == []
    # internal fields are refused at top level
    assert err(make().dispatch("a.echo", name="x", token="t")).code == "INVALID_PARAMS"


def test_child_dispatch_sets_caller_and_parent():
    store = Store()
    res = make(store).dispatch("a.parent")
    assert res.status is Status.SUCCESS and res.value == [1, 2]
    parent, child = SEEN
    assert child.caller == "a" and child.parent_run_id == parent.run_id
    assert child.value == "v"
    assert child.params.token == "secret-ok"  # internal field allowed for a child
    started = [e for e in store.events if e[0] == "started"]
    assert started[0][2:7] == ("a.parent", None, None, "a", "S0")
    assert started[1][2:7] == ("b.child", "a", parent.run_id, "b", "S0")
    assert [e[0] for e in store.events] == ["started", "started", "finished", "finished"]


def test_child_failure_raises_in_parent():
    res = make().dispatch("a.parent", child_name="fail")
    e = err(res)
    assert (e.code, e.message, e.hint, e.category) == (
        "CHILD_BROKE",
        "child broke",
        "fix the child",
        ErrorCategory.CONFLICT,
    )
    res = make().dispatch("a.parent", child_name="fail", check=False)
    assert res.status is Status.SUCCESS and res.report == {"child_status": "failed"}


def test_archived_tenant_refuses_s1_allows_s0():
    d = make(archived=True)
    e = err(d.dispatch("a.write"))
    assert e.code == "TENANT_ARCHIVED" and "debox tenant unarchive acme" in e.hint
    assert d.dispatch("a.echo", name="x").status is Status.SUCCESS
    # tenant operations (needs_tenant=False) are exempt
    assert d.dispatch("g.list").status is Status.SUCCESS


def test_unexpected_exception_type_only():
    store = Store()
    res = make(store).dispatch("a.boom")
    e = err(res)
    assert e.category is ErrorCategory.INTERNAL and "ValueError" in e.message
    text = res.to_json()
    assert "hunter2" not in text and "oracle://" not in text
    assert store.events[-1] == ("finished", res.run_id, Status.FAILED)


def test_shutdown_after_failed_init():
    d = make()
    e = err(d.dispatch("a.badinit"))
    assert e.category is ErrorCategory.INTERNAL and "RuntimeError" in e.message
    assert "hunter2" not in e.message
    assert EVENTS == ["init"]
    assert d.close() == []
    assert EVENTS == ["init", "shutdown"]


# -- more behaviour -------------------------------------------------------------------


def test_init_once_and_shutdown_on_close_with_config():
    d = make(configs={"a": ModuleConfig(scope="s1")})
    for _ in range(3):
        assert d.dispatch("a.counted").status is Status.SUCCESS
    assert EVENTS == ["init:s1"]
    d.close()
    d.close()  # idempotent
    assert EVENTS == ["init:s1", "shutdown"]
    e = err(d.dispatch("a.counted"))
    assert e.code == "DISPATCHER_CLOSED"


def test_missing_config_uses_defaults():
    with make() as d:
        d.dispatch("a.counted")
    assert EVENTS == ["init:None", "shutdown"]


def test_unknown_operation_and_module_suggest():
    d = make()
    e = err(d.dispatch("a.ecoh"))
    assert e.code == "UNKNOWN_OPERATION" and e.category is ErrorCategory.NOT_FOUND
    assert "a.echo" in e.hint
    e = err(d.dispatch("bb.child"))
    assert e.code == "UNKNOWN_MODULE" and "`b`" in e.hint


def test_dispatch_depth_guard():
    e = err(make().dispatch("a.loop"))
    assert e.code == "DISPATCH_TOO_DEEP" and e.category is ErrorCategory.INTERNAL


def test_no_tenant_only_global_operations():
    d = make(t=None)
    assert d.dispatch("g.list").report == {"tenant": None}
    e = err(d.dispatch("a.echo", name="x"))
    assert e.code == "TENANT_REQUIRED" and "debox tenant create" in e.hint


def test_run_store_failure_does_not_break_run():
    assert make(Store(fail=True)).dispatch("a.echo", name="x").status is Status.SUCCESS


def test_interrupt_recorded_as_cancelled():
    class Stop(Handler):
        """Interrupted."""

        name = "c.stop"
        module = "c"
        safety_tier = "S0"

        def on_handle(self, request):
            raise KeyboardInterrupt

    store = Store()
    d = make(store)
    d.register(ModuleSpec("c", ModuleConfig, (Stop,)))
    with pytest.raises(KeyboardInterrupt):
        d.dispatch("c.stop")
    assert store.events[-1][0] == "cancelled" and store.events[-1][2] == "KeyboardInterrupt"


def test_operations_listing():
    ops = {o.name: o for o in make().operations()}
    echo = ops["a.echo"]
    assert (echo.module, echo.safety_tier, echo.help) == ("a", "S0", "Echo the params back.")
    assert echo.params_cls is EchoParams
    assert ops["g.list"].needs_tenant is False


def test_register_refuses_bad_specs():
    d = make()
    with pytest.raises(HandlerError) as e:
        d.register(A)
    assert e.value.code == "MODULE_EXISTS" and e.value.hint
    with pytest.raises(HandlerError) as e:
        d.register(ModuleSpec("z", ModuleConfig, (Echo,)))
    assert e.value.code == "HANDLER_MODULE_MISMATCH" and e.value.hint

    class NoTier(Handler):
        """x"""

        name = "y.x"
        module = "y"
        safety_tier = "S9"

        def on_handle(self, request):
            return Outcome()

    with pytest.raises(HandlerError) as e:
        d.register(ModuleSpec("y", ModuleConfig, (NoTier,)))
    assert e.value.code == "INVALID_SAFETY_TIER"
    d2 = Dispatcher(tenant(), {"a": object()}, NullRunStore())
    with pytest.raises(HandlerError) as e:
        d2.register(A)
    assert e.value.code == "INVALID_CONFIG"


def test_result_contract_round_trip():
    res = make().dispatch("a.echo", name="x")
    data = res.to_dict()
    assert data["schema_version"] == 1 and data["operation"] == "a.echo"
    assert "value" not in data
    back = DispatchResult.from_dict({**data, "future_field": 1})
    assert back.status is Status.SUCCESS and back.run_id == res.run_id
    bad = err(make().dispatch("a.boom")).to_dict()
    assert Issue.from_dict(bad).category is ErrorCategory.INTERNAL
    with pytest.raises(DeboxError) as e:
        DispatchResult.from_dict({**data, "schema_version": 2})
    assert e.value.code == "UNSUPPORTED_SCHEMA_VERSION"


def test_raise_for_error():
    res = make().dispatch("a.ecoh")
    with pytest.raises(DeboxError) as e:
        res.raise_for_error()
    assert e.value.code == "UNKNOWN_OPERATION" and e.value.hint
    ok = make().dispatch("a.echo", name="x")
    assert ok.raise_for_error() is ok
