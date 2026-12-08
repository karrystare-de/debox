from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from debox.contracts import Call
from debox.core.config import ConnectorConfig, ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.core.tenant import TenantContext
from debox.dispatch import (
    Dispatcher,
    Handler,
    HandlerContext,
    ModuleSpec,
    NullRunStore,
    Outcome,
    Request,
)
from debox.dispatch.calls import explain_plan
from debox.dispatch.planner import Plan, Planner, call_of

SEEN: list[tuple[str, str | None]] = []  # (operation, caller)
SECRET = "s3cr3t-value-xyz"


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str


class Resolve(Handler):
    """Resolve a connection profile."""

    name = "vault.resolve"
    module = "vault"
    params_cls = NameParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        SEEN.append((self.name, request.caller))
        return Outcome(
            report={
                "platform": "oracle",
                "settings": {"host": "h"},
                "connector": "oracle",
                "classification": "internal",
                "environment": "dev",
            }
        )


class Secret(Handler):
    """Return a profile's secret."""

    name = "vault.secret"
    module = "vault"
    params_cls = NameParams
    safety_tier = "S2"

    def on_handle(self, request: Request) -> Outcome:
        SEEN.append((self.name, request.caller))
        return Outcome(report={"secret": SECRET})


@dataclass(frozen=True, kw_only=True)
class PathParams(Params):
    write: bool = False
    tags: tuple[str, ...] = ()


class PathOp(Handler):
    """Resolve a path."""

    name = "storage.path"
    module = "storage"
    params_cls = PathParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        SEEN.append((self.name, request.caller))
        return Outcome(report={"path": "/x"})


@dataclass(frozen=True, kw_only=True)
class WriteParams(Params):
    path: str


class WriteOp(Handler):
    """Write a file."""

    name = "storage.write_file"
    module = "storage"
    params_cls = WriteParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        SEEN.append((self.name, request.caller))
        return Outcome()


@dataclass(frozen=True, kw_only=True)
class QueryParams(Params):
    conn: str | None = field(default=None, metadata={"complete": "profile"})
    sql: str = "select 1"


class Query(Handler):
    """Run a query."""

    name = "fake.query"
    module = "fake"
    params_cls = QueryParams
    safety_tier = "S0"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.ask("storage.path", tags=("b", "a"))

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class Outer(Handler):
    """Runs a child."""

    name = "fake.outer"
    module = "fake"
    params_cls = QueryParams
    safety_tier = "S0"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.child("fake.query", conn="other")
        planner.feature("extra")

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class MainOp(Handler):
    """Main-only op."""

    name = "fake.mainop"
    module = "fake"
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class Refuser(Handler):
    """Calls dispatch_for without being the executor module."""

    name = "fake.refuse"
    module = "fake"
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        self.context.dispatch_for("fake", "storage.path")
        return Outcome()


class Acts(Handler):
    """The executor's module acting for a plugin."""

    name = "exec.act"
    module = "exec"
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        self.context.dispatch_for("fake", "storage.path")
        return Outcome()


class OracleConfig(ConnectorConfig):
    pass


FAKE = ModuleSpec(
    "fake",
    ModuleConfig,
    (Query, Outer, MainOp, Refuser),
    connector_configs={"oracle": OracleConfig},
)


@dataclass(frozen=True, kw_only=True)
class KeepParams(Params):
    name: str
    id: str | None = field(default=None, metadata={"internal": True})


class Keep(Handler):
    """Keep a named thing under an id main allocates."""

    name = "storage.keep"
    module = "storage"
    params_cls = KeepParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


VAULT = ModuleSpec("vault", ModuleConfig, (Resolve, Secret))
STORAGE = ModuleSpec("storage", ModuleConfig, (PathOp, WriteOp, Keep))
EXEC = ModuleSpec("exec", ModuleConfig, (Acts,), executor=lambda ctx: None)


@pytest.fixture(autouse=True)
def _reset():
    SEEN.clear()


def make() -> Dispatcher:
    t = TenantContext("acme", Path("/nowhere/acme"), "dev", False)
    d = Dispatcher(t, {}, NullRunStore())
    for spec in (FAKE, VAULT, STORAGE, EXEC):
        d.register(spec)
    return d


def planner(d: Dispatcher, **kw) -> Planner:
    ctx = HandlerContext(d.tenant, ModuleConfig(), "fake", d)
    return Planner(ctx, run_id="R1", temp_scope=kw.pop("temp_scope", None), **kw)


def test_profile_field_planned_automatically():
    d = make()
    plan = planner(d).plan(Query, QueryParams(conn="prod"))
    assert "fake[oracle]" in plan.features
    assert [a.call.operation for a in plan.answers].count("vault.resolve") == 1
    assert [a.call.operation for a in plan.answers].count("vault.secret") == 1
    assert ("vault.resolve", "fake") in SEEN
    assert SECRET not in repr(plan)


def test_base_feature_always_added():
    plan = planner(make()).plan(Query, QueryParams())
    assert plan.features[0] == "fake"


def test_ask_runs_as_plugin_module():
    d = make()
    plan = planner(d).plan(Query, QueryParams())
    assert ("storage.path", "fake") in SEEN
    (answer,) = plan.answers
    assert answer.call.module == "fake"
    assert answer.call.operation == "storage.path"
    assert answer.call.params == {"write": False, "tags": ["b", "a"]}
    assert answer.report["path"] == "/x"


def test_call_of_matches_defaults_left_out():
    p = PathParams(tags=("b", "a"))
    assert call_of("fake", "storage.path", p) == Call(
        "fake", "storage.path", {"write": False, "tags": ["b", "a"]}
    )


def test_child_planned_recursively():
    d = make()
    plan = planner(d).plan(Outer, QueryParams())
    assert "extra" in plan.features
    assert "fake[oracle]" in plan.features
    assert [c.operation for c in plan.children] == ["fake.query"]
    assert plan.children[0].module == "fake"
    ops = [a.call.operation for a in plan.answers]
    assert "storage.path" in ops and "vault.resolve" in ops


def test_child_main_operation_refused():
    p = planner(make())
    with pytest.raises(DeboxError) as ei:
        p.child("fake.mainop")
    assert ei.value.code == "NOT_A_RUNTIME_OPERATION"
    assert ei.value.hint


def test_child_unknown_and_bad_params_raise_normal_errors():
    p = planner(make())
    with pytest.raises(DeboxError) as e1:
        p.child("fake.nothing")
    assert e1.value.code == "UNKNOWN_OPERATION"
    with pytest.raises(DeboxError) as e2:
        p.ask("storage.path", bogus=1)
    assert e2.value.code == "INVALID_PARAMS"


def test_dry_run_records_no_deferred_and_refuses_write_asks():
    d = make()
    p = planner(d, dry_run=True)
    ids = p.defer("storage.keep", name="a", allocate=("id",))
    assert set(ids) == {"id"} and all(ids.values())
    with pytest.raises(DeboxError) as ei:
        p.ask("storage.path", write=True)
    assert ei.value.code == "PLAN_WRITE_IN_DRY_RUN"
    assert ei.value.hint
    assert p.finish().deferred == ()


def test_explain_never_fetches_secrets():
    d = make()
    p = Planner.for_explain(HandlerContext(d.tenant, ModuleConfig(), "fake", d))
    report = p.profile("prod")
    assert report["platform"] == "oracle"
    assert ("vault.secret", "fake") not in SEEN
    assert [a.call.operation for a in p.finish().answers] == ["vault.resolve"]


def test_explain_names_what_it_would_grant_and_grants_nothing():
    d = make()
    p = Planner.for_explain(HandlerContext(d.tenant, ModuleConfig(), "fake", d))
    p.profile("prod")
    p.profile("prod")  # planned twice, named once
    ids = p.defer("storage.keep", name="a", allocate=("id",))
    plan = p.finish()
    assert set(ids) == {"id"}  # the ids a plan hook needs, as in a dry run
    assert plan.deferred == () and [a.call.operation for a in plan.answers] == ["vault.resolve"]
    assert plan.profiles == ("prod",)
    assert [(c.module, c.operation, dict(c.params)) for c in plan.would_ask] == [
        ("fake", "vault.secret", {"name": "prod"})
    ]
    assert [g.call.operation for g in plan.would_defer] == ["storage.keep"]
    assert ("vault.secret", "fake") not in SEEN  # named, never fetched
    assert SECRET not in repr(plan)
    # a plan that may run names nothing it leaves out: it grants what it plans
    for real in (planner(d), planner(d, dry_run=True)):
        real.profile("prod")
        real.defer("storage.keep", name="a")
        done = real.finish()
        assert (done.would_ask, done.would_defer, done.profiles) == ((), (), ("prod",))


def test_explaining_a_dry_run_names_no_write_it_would_never_be_granted():
    d = make()
    p = Planner.for_explain(HandlerContext(d.tenant, ModuleConfig(), "fake", d), dry_run=True)
    p.profile("prod")
    ids = p.defer("storage.keep", name="a", allocate=("id",))
    plan = p.finish()
    assert set(ids) == {"id"} and (plan.deferred, plan.would_defer) == ((), ())
    assert [c.operation for c in plan.would_ask] == ["vault.secret"]  # a dry run asks still
    assert p.dry_run and p.explain  # it changes nothing either


def test_explain_plan_is_the_executor_modules_only():
    d = make()

    def ctx(module):
        return HandlerContext(d.tenant, ModuleConfig(), module, d)

    with pytest.raises(DeboxError) as ei:  # it plans as any plugin: not for any module
        explain_plan(ctx("fake"), "fake.query", {"conn": "prod"})
    assert ei.value.code == "NOT_EXECUTOR" and "exec" in ei.value.hint
    handler, plan = explain_plan(ctx("exec"), "fake.query", {"conn": "prod"})
    assert handler is Query and plan is not None and plan.profiles == ("prod",)
    assert [c.operation for c in plan.would_ask] == ["vault.secret"]
    assert ("vault.secret", "fake") not in SEEN and ("storage.path", "fake") in SEEN
    assert explain_plan(ctx("exec"), "fake.mainop", {}) == (MainOp, None)


def test_defer_allocates_ids():
    p = planner(make())
    ids = p.defer("storage.write_file", path_under="out", path="out")
    assert ids == {}
    ids = p.defer("storage.keep", name="a", allocate=("id",))
    first, second = p.finish().deferred
    assert first.path_under == "out" and dict(first.ids) == {}
    assert set(ids) == {"id"} and dict(second.ids) == dict(ids)
    assert second.call.params["id"] == ids["id"]  # the grant names the call with its id
    assert second.call.module == "fake"


def test_grants_that_can_never_match_refused():
    for p in (planner(make()), planner(make(), dry_run=True)):
        for verb in (p.ask, p.defer):  # a runtime operation is only ever a child
            with pytest.raises(DeboxError) as ei:
                verb("fake.query")
            assert ei.value.code == "NOT_A_MAIN_OPERATION"
            assert "child" in ei.value.hint
        with pytest.raises(DeboxError) as ei:  # a folder grant only allows storage.write_file
            p.defer("storage.path", path_under="out")
        assert ei.value.code == "PATH_UNDER_NOT_SUPPORTED"
        assert "storage.write_file" in ei.value.hint
        assert p.finish().deferred == () and p.finish().answers == ()


def test_dispatch_for_refused_outside_executor_module():
    d = make()
    res = d.dispatch("fake.refuse")
    assert res.errors[0].code == "NOT_EXECUTOR"
    assert res.errors[0].hint
    assert d.dispatch("exec.act").status.value == "success"
    assert ("storage.path", "fake") in SEEN


def test_second_executor_refused():
    d = make()
    with pytest.raises(DeboxError) as ei:
        d.register(ModuleSpec("other", ModuleConfig, (), executor=lambda ctx: None))
    assert ei.value.code == "EXECUTOR_EXISTS"
    assert "exec" in ei.value.hint


def test_ticket_fills_fields_and_hides_secret():
    d = make()
    plan = planner(d, temp_scope="t1").plan(Query, QueryParams(conn="prod"))
    t = plan.ticket(operation="fake.query", params={"sql": "x"}, configs={}, value_in=None)
    assert (t.tenant, t.environment, t.run_id, t.temp) == ("acme", "dev", "R1", "t1")
    assert t.features == plan.features and t.ticket_id
    assert t.plugin_versions == {} and t.runtime is None
    assert SECRET not in repr(planner(d)) and SECRET not in repr(plan)


def test_ticket_names_mains_plugin_versions():
    """The worker compares them with its own (RUNTIME_STALE), so a plugin changed in main
    since the runtime was built is caught, not only debox itself."""
    from importlib import metadata

    d = make()
    plan = planner(d, temp_scope="t1").plan(Outer, QueryParams())  # a child in module fake
    t = plan.ticket(operation="echo.say", params={}, configs={}, value_in=None)
    assert t.children and t.plugin_versions == {"echo": metadata.version("debox-echo")}
    # a module with no debox-<name> distribution (a managing module, a test's) is not named


def test_plan_type_is_exported():
    assert Plan


# -- fix round 1 ----------------------------------------------------------------------


class _Loop(Handler):
    """Children itself."""

    name = "cyc.loop"
    module = "cyc"
    safety_tier = "S0"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.child("cyc.loop")

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class _Ping(Handler):
    """Children pong."""

    name = "cyc.ping"
    module = "cyc"
    safety_tier = "S0"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.child("cyc.pong")

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class _Pong(_Ping):
    """Children ping."""

    name = "cyc.pong"

    @classmethod
    def plan(cls, params, planner):
        planner.child("cyc.ping")


class _Twice(Handler):
    """Children the same leaf twice."""

    name = "cyc.twice"
    module = "cyc"
    safety_tier = "S0"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.child("cyc.left")
        planner.child("cyc.right")

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class _Left(_Twice):
    """Left."""

    name = "cyc.left"

    @classmethod
    def plan(cls, params, planner):
        planner.child("cyc.leaf")


class _Right(_Left):
    """Right."""

    name = "cyc.right"


class _Leaf(_Twice):
    """No profile fields, no plan hook."""

    name = "cyc.leaf"
    plan = Handler.plan


def make_extra() -> Dispatcher:
    d = make()
    d.register(ModuleSpec("cyc", ModuleConfig, (_Loop, _Ping, _Pong, _Twice, _Left, _Right, _Leaf)))
    return d


def test_unowned_platform_refused_before_secret():
    d = make()

    class R(Resolve):
        name = "vault.resolve"

        def on_handle(self, request):
            SEEN.append((self.name, request.caller))
            return Outcome(report={"platform": "mystery"})

    d2 = Dispatcher(d.tenant, {}, NullRunStore())
    for spec in (FAKE, ModuleSpec("vault", ModuleConfig, (R, Secret)), STORAGE):
        d2.register(spec)
    with pytest.raises(DeboxError) as ei:
        planner(d2).profile("prod")
    assert ei.value.code == "PROFILE_PLATFORM_UNOWNED"
    assert "prod" in ei.value.message and "mystery" in ei.value.message
    assert "oracle" in ei.value.hint
    assert ("vault.secret", "fake") not in SEEN


def test_plan_cycle_self_and_two_step():
    d = make_extra()
    p = Planner(d._context_for("cyc"), run_id="R", temp_scope=None)
    with pytest.raises(DeboxError) as e1:
        p.plan(_Loop, Params())
    assert e1.value.code == "PLAN_CYCLE"
    assert "cyc.loop" in e1.value.hint
    with pytest.raises(DeboxError) as e2:
        Planner(d._context_for("cyc"), run_id="R", temp_scope=None).plan(_Ping, Params())
    assert e2.value.code == "PLAN_CYCLE"
    assert "cyc.ping" in e2.value.hint and "cyc.pong" in e2.value.hint


def test_same_child_twice_by_siblings_is_not_a_cycle():
    d = make_extra()
    plan = Planner(d._context_for("cyc"), run_id="R", temp_scope=None).plan(_Twice, Params())
    assert [c.operation for c in plan.children].count("cyc.leaf") == 1


def test_profile_twice_fetches_secret_once():
    p = planner(make())
    p.profile("prod")
    p.profile("prod")
    assert [o for o, _ in SEEN].count("vault.secret") == 1


def test_context_for_unknown_module_is_a_deboxerror():
    with pytest.raises(DeboxError) as ei:
        make()._context_for("nope")
    assert ei.value.code == "UNKNOWN_MODULE" and ei.value.hint


def test_not_executor_hint_without_any_executor():
    d2 = Dispatcher(make().tenant, {}, NullRunStore())
    d2.register(ModuleSpec("fake", ModuleConfig, (Refuser,)))
    d2.register(STORAGE)
    res = d2.dispatch("fake.refuse")
    assert res.errors[0].code == "NOT_EXECUTOR"
    assert res.errors[0].hint and "executor is" not in res.errors[0].hint


# -- final fix wave ---------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["..", "a/../b", "/abs", "a\\b", "C:/x", "C:\\x", "../x"])
def test_defer_path_under_refuses_a_folder_no_grant_can_match(bad):
    for p in (planner(make()), planner(make(), dry_run=True)):
        with pytest.raises(DeboxError) as ei:
            p.defer("storage.write_file", path_under=bad, path="out")
        assert ei.value.code == "INVALID_PARAMS" and "path_under" in ei.value.message
        assert ei.value.hint and "orders/2026" in ei.value.hint
        assert p.finish().deferred == ()
    p = planner(make())
    with pytest.raises(DeboxError) as ei:  # a folder name Windows refuses, the same rule
        p.defer("storage.write_file", path_under="out/con", path="out")
    assert ei.value.code == "INVALID_NAME" and ei.value.hint


def test_ask_refuses_an_operation_that_may_write():
    d = make()
    explain = Planner.for_explain(HandlerContext(d.tenant, ModuleConfig(), "fake", d))
    for p in (planner(d), planner(d, dry_run=True), explain):
        with pytest.raises(DeboxError) as ei:
            p.ask("storage.write_file", path="x")
        assert ei.value.code == "ASK_NOT_READ_ONLY" and "S1" in ei.value.message
        assert "planner.defer('storage.write_file'" in ei.value.hint
        assert p.finish().answers == ()
    assert ("storage.write_file", "fake") not in SEEN  # it never ran
    assert planner(d).ask("storage.path")["path"] == "/x"  # an S0 read still runs


def test_profile_still_fetches_a_secret_that_is_not_s0():
    p = planner(make())
    p.profile("prod")  # vault.secret is S2 here: the planner fetches it, a plugin's ask can't
    assert ("vault.secret", "fake") in SEEN
    with pytest.raises(DeboxError) as ei:
        planner(make()).ask("vault.secret", name="prod")
    assert ei.value.code == "ASK_NOT_READ_ONLY"


def test_defer_refuses_an_allocate_name_that_is_not_a_free_param():
    for p in (planner(make()), planner(make(), dry_run=True)):
        with pytest.raises(DeboxError) as ei:
            p.defer("storage.keep", name="a", allocate=("idd",))
        assert ei.value.code == "INVALID_ALLOCATE" and "`idd`" in ei.value.message
        assert "Did you mean `id`?" in ei.value.hint and "name, id" in ei.value.hint
        with pytest.raises(DeboxError) as ei:  # a param it allocates is main's to fill
            p.defer("storage.keep", name="a", id="mine", allocate=("id",))
        assert ei.value.code == "INVALID_ALLOCATE" and ei.value.hint
        assert p.finish().deferred == ()


def test_plan_time_fixed_once_and_carried_by_the_ticket(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from debox.dispatch import planner as planner_module

    zone = timezone(timedelta(hours=-5))
    start = datetime(2020, 1, 1, 23, 59, 58, tzinfo=zone)
    clock = (start + timedelta(seconds=i) for i in range(100))  # it ticks past midnight
    monkeypatch.setattr(planner_module, "_local_now", lambda: next(clock))
    d = make()
    p = planner(d, temp_scope="t1")
    assert p.planned_at == datetime(2020, 1, 1, 23, 59, 58, tzinfo=zone)
    plan = p.plan(Outer, QueryParams())  # its child is planned at the same time
    assert plan.planned_at == p.planned_at
    t = plan.ticket(operation="fake.outer", params={}, configs={}, value_in=None)
    assert t.planned_at == "2020-01-01T23:59:58-05:00"  # main's offset, not UTC
    assert t.planned_time() == p.planned_at
    assert Planner.for_explain(HandlerContext(d.tenant, ModuleConfig(), "fake", d)).planned_at


class Changes(Handler):
    """Changes something, in a runtime."""

    name = "chg.change"
    module = "chg"
    params_cls = QueryParams
    safety_tier = "S1"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


def test_an_archived_tenant_plans_no_child_or_deferred_write():
    """A top-level read (S0) runs on an archived tenant, but what it plans carries its own
    tier: a child or a deferred write that is not S0 is TENANT_ARCHIVED while planning, with
    the dispatcher's own message and hint, so nothing reaches a runtime."""
    t = TenantContext("acme", Path("/nowhere/acme"), "dev", True)
    d = Dispatcher(t, {}, NullRunStore())
    for spec in (FAKE, VAULT, STORAGE, EXEC, ModuleSpec("chg", ModuleConfig, (Changes,))):
        d.register(spec)
    p = planner(d)
    for plan in (
        lambda: p.child("chg.change"),
        lambda: p.defer("storage.write_file", path="out"),
    ):
        with pytest.raises(DeboxError) as e:
            plan()
        assert e.value.code == "TENANT_ARCHIVED" and e.value.category is ErrorCategory.PERMISSION
        assert e.value.hint == "debox tenant unarchive acme"
        assert e.value.message.startswith("tenant 'acme' is archived;")
    p.child("fake.query")  # an S0 child is still planned
    assert [c.operation for c in p._state.children.values()] == ["fake.query"]
