from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from debox.contracts import DispatchResult, ErrorCategory, Issue, Status
from debox.core.config import Config, ModuleConfig
from debox.core.errors import DeboxError
from debox.core.params import Params
from debox.core.tenant import TenantContext
from debox.dispatch import (
    Dispatcher,
    Handler,
    HandlerError,
    ModuleSpec,
    NullRunStore,
    Outcome,
    Request,
)

SEEN: list[Request] = []
CAUGHT: list[DeboxError] = []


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
        try:
            res = self.context.dispatch(
                "b.child", value="v", check=p.check, name=p.child_name, token="secret-ok"
            )
        except DeboxError as exc:
            CAUGHT.append(exc)
            raise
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
        self.started_runs: list[dict] = []
        self.fail = fail

    def started(self, **run):
        if self.fail:
            raise OSError("disk full")
        self.started_runs.append(run)
        self.events.append(
            (
                "started",
                run["run_id"],
                run["operation"],
                run["caller"],
                run["parent_run_id"],
                run["module"],
                run["safety_tier"],
            )
        )

    def finished(self, result):
        self.events.append(("finished", result.run_id, result.status))

    def cancelled(self, run_id, reason):
        self.events.append(("cancelled", run_id, reason))


@dataclass(frozen=True, kw_only=True)
class DryParams(Params):
    password: str = field(default="", metadata={"secret": True})
    binds: dict = field(default_factory=dict)
    dry_run: bool = False


class Dry(Handler):
    """Supports dry runs."""

    name = "a.dry"
    module = "a"
    params_cls = DryParams
    safety_tier = "S1"

    def on_handle(self, request):
        return Outcome()


A = ModuleSpec("a", ModuleConfig, (Echo, Write, Parent, Loop, Boom, BadInit, Counted, Dry))
B = ModuleSpec("b", ModuleConfig, (Child,))
G = ModuleSpec("g", ModuleConfig, (Global,))


@pytest.fixture(autouse=True)
def _reset():
    SEEN.clear()
    CAUGHT.clear()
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
    child_run = SEEN[1].run_id
    assert (e.code, e.message, e.hint, e.category) == (
        "CHILD_BROKE",
        "child broke",
        f"fix the child (child run {child_run})",
        ErrorCategory.CONFLICT,
    )
    assert CAUGHT[-1].child_run_id == child_run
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
    assert e.code == "UNKNOWN_OPERATION" and "`b.child`" in e.hint and "Modules: a, b, g" in e.hint
    e = err(d.dispatch("echo"))  # did-you-mean over full operation names too
    assert "`a.echo`" in e.hint


def test_a_moved_operation_says_where_it_went(monkeypatch):
    """An operation that moved (MOVED_OPERATIONS) names its new home before any close name:
    the Dispatcher's hint, and the facade's."""
    from debox.api import Facade
    from debox.dispatch import dispatcher, moved_hint

    monkeypatch.setattr(dispatcher, "MOVED_OPERATIONS", {"a.old_echo": "a.echo"})
    assert moved_hint("a.old_echo") == "a.old_echo moved: use a.echo"
    assert moved_hint("a.echo") is None
    e = err(make().dispatch("a.old_echo"))
    assert e.code == "UNKNOWN_OPERATION" and e.hint == "a.old_echo moved: use a.echo"
    facade = Facade("a", {"echo": lambda **kw: kw})
    with pytest.raises(AttributeError, match="^a.old_echo moved: use a.echo$"):
        facade.old_echo  # noqa: B018
    assert moved_hint("storage.write_parquet") is None  # patched away: the map is read live


def test_dispatch_depth_guard():
    e = err(make().dispatch("a.loop"))
    assert e.code == "DISPATCH_TOO_DEEP" and e.category is ErrorCategory.INTERNAL


def test_no_tenant_only_global_operations():
    d = make(t=None)
    assert d.dispatch("g.list").report == {"tenant": None}
    e = err(d.dispatch("a.echo", name="x"))
    assert e.code == "TENANT_REQUIRED" and "debox tenant create" in e.hint
    # the same hint as tenant resolution: it lists existing tenants
    from debox.core.tenant import debox_home
    from debox.tenants import service

    service.create(debox_home(), "acme")
    service.create(debox_home(), "beta")
    e = err(d.dispatch("a.echo", name="x"))
    assert "existing: acme, beta" in e.hint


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
    assert ops["a.dry"].dry_run is True and echo.dry_run is False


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


# -- review fixes ---------------------------------------------------------------------


def test_top_level_cannot_forge_caller():
    d = make()
    for forged in ({"caller": "a"}, {"parent_run_id": "X"}):
        e = err(d.dispatch("a.echo", name="x", **forged))
        assert (
            e.code == "INVALID_PARAMS" and f"unknown parameter `{next(iter(forged))}`" in e.message
        )
    assert "internal" in err(d.dispatch("a.echo", name="x", token="t")).message
    assert SEEN == []
    # nothing public hands out a context that dispatches as another module
    assert not [n for n in dir(Dispatcher) if not n.startswith("_") and "context" in n]


def test_run_store_gets_sanitized_params():
    store = Store()
    d = Dispatcher(TenantContext("acme", Path("/n"), "dev", False), {}, store)
    d.register(A)
    d.dispatch("a.dry", password="hunter2", binds={"id": 42})
    (run,) = store.started_runs
    assert run["params"] == {"password": "<redacted>", "binds": "<redacted>", "dry_run": False}
    assert run["environment"] == "dev" and run["module"] == "a" and run["caller"] is None
    assert "hunter2" not in repr(run)


def test_failed_init_retry_replaces_previous_instance():
    d = make()
    d.dispatch("a.badinit")
    d.dispatch("a.badinit")
    assert EVENTS == ["init", "shutdown", "init"]
    d.close()
    assert EVENTS == ["init", "shutdown", "init", "shutdown"]


def test_close_finishes_all_handlers_on_base_exception():
    class Interrupting(Handler):
        """Ctrl-C during shutdown."""

        name = "c.int"
        module = "c"
        safety_tier = "S0"

        def on_handle(self, request):
            return Outcome()

        def on_shutdown(self):
            raise KeyboardInterrupt

    d = make()
    d.register(ModuleSpec("c", ModuleConfig, (Interrupting,)))
    d.dispatch("a.counted")
    d.dispatch("c.int")  # started last, shut down first
    with pytest.raises(KeyboardInterrupt):
        d.close()
    assert EVENTS[-1] == "shutdown"


def test_read_only_mappings():
    from types import MappingProxyType

    spec = ModuleSpec("x", ModuleConfig, (), connector_configs={"pg": ModuleConfig})
    assert isinstance(spec.connector_configs, MappingProxyType)
    assert isinstance(ModuleSpec("y", ModuleConfig, ()).connector_configs, MappingProxyType)
    report = {"a": 1}
    res = DispatchResult("r", "op", Status.SUCCESS, report=report, metrics={"rows": 1})
    report["a"] = 2
    assert res.report == {"a": 1}
    with pytest.raises(TypeError):
        res.metrics["rows"] = 2


def test_refusal_hints_do_not_point_at_unrecorded_runs():
    d = make()
    for res in (
        d.dispatch("a.ecoh"),
        d.dispatch("a.echo", bad=1),
        make(archived=True).dispatch("a.write"),
    ):
        assert "runs show" not in err(res).hint and res.run_id
    failed = DispatchResult("r", "op", Status.FAILED)
    with pytest.raises(DeboxError) as e:
        failed.raise_for_error()
    assert "runs show" not in e.value.hint


def test_debug_traceback_to_stderr(monkeypatch, capsys):
    make().dispatch("a.boom")
    assert capsys.readouterr().err == ""
    monkeypatch.setenv("DEBOX_DEBUG", "1")
    make().dispatch("a.boom")
    make().dispatch("a.badinit")
    out = capsys.readouterr().err
    assert "test_dispatcher.py" in out and "on_handle" in out and "on_init" in out
    assert "ValueError" in out and "hunter2" not in out and "oracle://" not in out


def test_dispatch_after_close_race():
    d = make()
    d._preflight("a.counted", 0)  # passed preflight, then the dispatcher closes
    d.close()
    with pytest.raises(DeboxError) as e:
        d._acquire(Counted)
    assert e.value.code == "DISPATCHER_CLOSED"
    assert EVENTS == []


def test_run_store_failure_is_noted_on_the_result():
    res = make(Store(fail=True)).dispatch("a.echo", name="x")
    assert res.status is Status.SUCCESS
    (note,) = res.warnings
    assert note.code == "RUN_NOT_RECORDED" and "OSError" in note.message
    assert "debox doctor" in note.hint and "another debox process" not in note.hint.lower()


def test_finish_is_retried_once():
    class Flaky(Store):
        def finished(self, result):
            if not self.events or self.events[-1][0] != "retry":
                self.events.append(("retry",))
                raise OSError("blip")
            super().finished(result)

    store = Flaky()
    res = make(store).dispatch("a.echo", name="x")
    assert not res.warnings and store.events[-1][0] == "finished"


def test_history_gets_scalar_history_keys_only():
    class Report(Handler):
        """Reports things."""

        name = "c.report"
        module = "c"
        safety_tier = "S0"
        history_keys = ("count", "label", "long", "lines", "missing")

        def on_handle(self, request):
            report = {"count": 2, "label": "ok", "long": "x" * 201, "lines": ["pw=1"], "x": 1}
            return Outcome(report=report, metrics={"rows": 3, "ratio": 0.5, "who": "pw=1"})

    seen = []

    class Keep(Store):
        def finished(self, result):
            seen.append(result)

    d = make(Keep())
    d.register(ModuleSpec("c", ModuleConfig, (Report,)))
    res = d.dispatch("c.report")
    assert len(res.report) == 5  # the caller gets everything
    assert dict(seen[0].report) == {"count": 2, "label": "ok"}
    assert dict(seen[0].metrics) == {"rows": 3, "ratio": 0.5}  # numbers only


def test_unrecorded_operations_skip_the_store():
    class Peek(Handler):
        """Reads history."""

        name = "c.peek"
        module = "c"
        safety_tier = "S0"
        recorded = False

        def on_handle(self, request):
            return Outcome()

    store = Store(fail=True)
    d = make(store)
    d.register(ModuleSpec("c", ModuleConfig, (Peek,)))
    res = d.dispatch("c.peek")
    assert res.ok and not res.warnings and store.events == []


def test_runs_in_defaults_to_main():
    assert Handler.runs_in == "main"
    assert Echo.runs_in == "main"
    assert {o.runs_in for o in make().operations()} == {"main"}


def test_register_refuses_bad_runs_in():
    class Remote(Handler):
        """x"""

        name = "y.x"
        module = "y"
        safety_tier = "S0"
        runs_in = "cloud"

        def on_handle(self, request):
            return Outcome()

    with pytest.raises(HandlerError) as e:
        make().register(ModuleSpec("y", ModuleConfig, (Remote,)))
    assert e.value.code == "INVALID_RUNS_IN"
    assert e.value.hint


@dataclass(frozen=True, kw_only=True)
class Opts(Config):
    pretty: bool = False


@dataclass(frozen=True, kw_only=True)
class TenantParams(Params):
    tenant: str


@dataclass(frozen=True, kw_only=True)
class VersionParams(Params):
    version_: int = 1  # `version_` is --version on the CLI


@dataclass(frozen=True, kw_only=True)
class FineParams(Params):
    json: Opts | dict = field(default_factory=dict)  # an option block: --json-opts
    help: str = field(default="", metadata={"internal": True})  # never on the CLI


def _module_taking(params_cls: type[Params]) -> ModuleSpec:
    class Op(Handler):
        """x"""

        name = "y.x"
        module = "y"
        safety_tier = "S0"

        def on_handle(self, request):
            return Outcome()

    Op.params_cls = params_cls
    return ModuleSpec("y", ModuleConfig, (Op,))


@pytest.mark.parametrize("params_cls", [TenantParams, VersionParams])
def test_register_refuses_a_param_named_like_a_global_flag(params_cls):
    with pytest.raises(HandlerError) as e:
        make().register(_module_taking(params_cls))
    assert e.value.code == "PARAM_NAME_RESERVED"
    assert "--" in e.value.message and "Rename" in e.value.hint


def test_register_takes_an_option_block_or_internal_field_with_a_global_name():
    make().register(_module_taking(FineParams))


def test_child_only_runs_as_a_child_or_for_the_session():
    seen: list = []

    class Inner(Handler):
        """Runs only for another module (or the session)."""

        name = "c.inner"
        module = "c"
        safety_tier = "S0"
        hidden = True
        child_only = True

        def on_handle(self, request):
            seen.append(request.caller)
            return Outcome()

    class Outer(Handler):
        """Calls it."""

        name = "c.outer"
        module = "c"
        safety_tier = "S0"

        def on_handle(self, request):
            return Outcome(report=dict(self.context.dispatch("c.inner").report))

    store = Store()
    d = make(store)
    d.register(ModuleSpec("c", ModuleConfig, (Inner, Outer)))
    e = err(d.dispatch("c.inner"))
    assert e.code == "CHILD_ONLY" and "c.inner" in e.message and "debox c --help" in e.hint
    assert e.category is ErrorCategory.PERMISSION
    assert store.events == [] and seen == []  # refused before anything ran: not recorded
    assert d.dispatch("c.outer").ok and seen == ["c"]
    assert d.session_call("c.inner").ok and seen == ["c", "session"]
    assert err(d.session_call("a.echo", name="x")).code == "NOT_CHILD_ONLY"  # dispatch() it
    assert err(d.session_call("c.nope")).code == "UNKNOWN_OPERATION"
    assert seen == ["c", "session"]
    # `session` is the session's own caller: no module may take the name and act as it
    with pytest.raises(DeboxError) as ei:
        d.register(ModuleSpec("session", ModuleConfig, ()))
    assert ei.value.code == "MODULE_NAME_RESERVED" and ei.value.hint


def test_a_top_level_call_without_the_value_it_needs_is_refused_first():
    """`value_required`: an operation whose rows come only as the call's value (the CLI can
    never give one) is refused in main, before it is planned or run, with its own hint."""
    seen: list = []

    class Load(Handler):
        """Load rows."""

        name = "v.load"
        module = "v"
        safety_tier = "S1"
        takes_value = True
        value_required = "Pass the rows: s.v.load(value=table)."

        def on_handle(self, request):
            seen.append(request.value)
            return Outcome()

    class Feed(Handler):
        """Feeds it nothing."""

        name = "v.feed"
        module = "v"
        safety_tier = "S1"

        def on_handle(self, request):
            res = self.context.dispatch("v.load", check=False)
            return Outcome(report={"child": res.status.value})

    store = Store()
    d = make(store)
    d.register(ModuleSpec("v", ModuleConfig, (Load, Feed)))
    e = err(d.dispatch("v.load", from_cli=True))
    assert (e.code, e.category) == ("VALUE_REQUIRED", ErrorCategory.INVALID_INPUT)
    assert "v.load" in e.message and e.hint == "Pass the rows: s.v.load(value=table)."
    assert seen == [] and store.events == []  # refused before anything ran: not recorded
    assert err(d.dispatch("v.load", nope=1)).code == "INVALID_PARAMS"  # its params first
    assert d.dispatch("v.load", [1]).ok and seen == [[1]]
    assert d.dispatch("v.feed").report["child"] == "success"  # a child's value is its caller's
    assert Handler.value_required is None


def test_in_call_only_while_a_call_runs():
    from debox.dispatch.dispatcher import in_call

    seen: list = []

    class Probe(Handler):
        """Looks."""

        name = "c.probe"
        module = "c"
        safety_tier = "S0"

        def on_handle(self, request):
            seen.append(in_call())
            return Outcome()

    d = make()
    d.register(ModuleSpec("c", ModuleConfig, (Probe,)))
    assert not in_call()
    assert d.dispatch("c.probe").ok and seen == [True]
    assert not in_call()  # reset after the call, also when it fails
    assert d.dispatch("a.boom").status is Status.FAILED and not in_call()
