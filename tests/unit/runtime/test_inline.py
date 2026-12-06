"""The inline executor: plan, ticket, stand-ins and effects in this process, like a runtime."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

import debox_echo
from debox.contracts import Status
from debox.core.config import ConnectorConfig, ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.runs.catalog import RunCatalog
from debox.runtime import Grants, Handler, ModuleSpec, Outcome, Planner, Request
from debox.testing import inline_session

LOG: list[str] = []
SECRET = "S3CRET-MARKER-7f1e"


@dataclass(frozen=True, kw_only=True)
class ItemParams(Params):
    item: str


class Put(Handler):
    """Keep an item (a main-side write)."""

    name = "sink.put"
    module = "sink"
    params_cls = ItemParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        if request.params.item == "bad":
            raise DeboxError(ErrorCategory.INVALID_INPUT, "BAD_ITEM", "a bad item", "Drop it.")
        LOG.append(f"put {request.params.item}")
        return Outcome(report={"item": request.params.item})


@dataclass(frozen=True, kw_only=True)
class ItemsParams(Params):
    items: tuple[str, ...]  # a list in the ticket: the runtime gets a tuple back
    tag: str = field(default="", metadata={"internal": True})  # in the ticket, at its default


class Fill(Handler):
    """Put each item after the call."""

    name = "sink.fill"
    module = "sink"
    params_cls = ItemsParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        for item in params.items:
            planner.defer("sink.put", item=item)

    def on_handle(self, request: Request) -> Outcome:
        answers = [self.context.dispatch("sink.put", item=i).report for i in request.params.items]
        LOG.append("handled")
        return Outcome(report={"deferred": [a["deferred"] for a in answers]})


class Push(Handler):
    """Defer a put, then try to hand it an in-process value."""

    name = "sink.push"
    module = "sink"
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.defer("sink.put", item="x")

    def on_handle(self, request: Request) -> Outcome:
        self.context.dispatch("sink.put", b"data", item="x")
        return Outcome()


class When(Handler):
    """Report a value JSON cannot carry."""

    name = "sink.when"
    module = "sink"
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"at": datetime(2026, 12, 7, tzinfo=UTC)})


SINK = ModuleSpec("sink", ModuleConfig, (Put, Fill, Push, When))


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str


class Resolve(Handler):
    """Resolve a profile (a fake vault)."""

    name = "vault.resolve"
    module = "vault"
    params_cls = NameParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"platform": "fakeplat", "settings": {"host": "h"}})


class VaultSecret(Handler):
    """Return a profile's secret (a fake vault)."""

    name = "vault.secret"
    module = "vault"
    params_cls = NameParams
    safety_tier = "S2"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"secret": SECRET})


VAULT = ModuleSpec("vault", ModuleConfig, (Resolve, VaultSecret))


@dataclass(frozen=True, kw_only=True)
class ProfileParams(Params):
    profile: str = field(metadata={"complete": "profile"})


class Leak(Handler):
    """Reads the secret, then fails with it in the exception."""

    name = "fakedb.leak"
    module = "fakedb"
    params_cls = ProfileParams
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        secret = self.context.dispatch("vault.secret", name=request.params.profile).report
        raise ValueError(secret["secret"])


class FakeConnection(ConnectorConfig):
    pass


FAKEDB = ModuleSpec("fakedb", ModuleConfig, (Leak,), connector_configs={"fakeplat": FakeConnection})


@pytest.fixture
def s():
    LOG.clear()
    with inline_session(modules=(debox_echo.MODULE, SINK)) as session:
        yield session


def test_deferred_write_applied_after_call_in_order(s):
    res = s.dispatch("sink.fill", items=("b", "a", "c"))
    assert res.status is Status.SUCCESS, res.errors
    assert LOG == ["handled", "put b", "put a", "put c"]
    assert res.report["deferred"] == [True, True, True]
    assert [e["item"] for e in res.report["effects"]] == ["b", "a", "c"]

    reg = s.dispatch("echo.register", name="report-1")
    assert reg.status is Status.SUCCESS, reg.errors
    assert reg.report["deferred"] is True
    (applied,) = reg.report["effects"]
    got = s.dispatch("artifacts.get", id=applied["id"]).raise_for_error().report
    assert (got["module"], got["type"], got["name"]) == ("echo", "echo", "report-1")
    assert applied["id"] in reg.artifacts


def test_failed_effect_makes_partial(s):
    assert s.dispatch("echo.register", name="dup").status is Status.SUCCESS
    res = s.dispatch("echo.register", name="dup")
    assert res.status is Status.PARTIAL
    (e,) = res.errors
    assert e.code == "ARTIFACT_EXISTS" and e.hint
    assert res.report["effects"] == []
    shown = s.dispatch("runs.show", run_id=res.run_id).raise_for_error().report
    assert shown["status"] == "partial"

    # effects run in order and stop at the first that fails
    res = s.dispatch("sink.fill", items=("a", "bad", "c"))
    assert res.status is Status.PARTIAL
    assert [e.code for e in res.errors] == ["BAD_ITEM"]
    assert [w.code for w in res.warnings] == ["EFFECTS_SKIPPED"]
    assert res.warnings[0].hint
    assert LOG == ["handled", "put a"]
    assert [e["item"] for e in res.report["effects"]] == ["a"]


def test_deferred_write_cannot_carry_a_value(s):
    res = s.dispatch("sink.push")
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert e.code == "VALUE_NOT_DEFERRABLE" and "from_file" in e.hint
    assert LOG == []  # nothing was deferred, so nothing was applied


def test_report_a_runtime_cannot_send_is_a_clear_error(s):
    res = s.dispatch("sink.when")
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert e.code == "NOT_JSON" and "dates" in e.hint
    assert "2026" not in e.message  # names the type, never the value


def test_child_runs_recorded_under_parent(s):
    res = s.dispatch("echo.nested", text="hi")
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["said"] == "hi"
    shown = s.dispatch("runs.show", run_id=res.run_id).raise_for_error().report
    (say,) = [k for k in shown["children"] if k["operation"].strip() == "echo.say"]
    child = s.dispatch("runs.show", run_id=say["run_id"]).raise_for_error().report
    assert child["parent_run_id"] == res.run_id
    assert (child["caller"], child["status"], child["params"]) == (
        "echo",
        "success",
        {"text": "hi"},
    )


def test_no_secret_in_result_runs_or_errors():
    with inline_session(modules=(debox_echo.MODULE, VAULT, FAKEDB)) as s:
        ok = s.dispatch("echo.secret", profile="prod")
        assert ok.status is Status.SUCCESS, ok.errors
        assert dict(ok.report) == {"length": len(SECRET)}
        bad = s.dispatch("fakedb.leak", profile="prod")
        assert bad.status is Status.FAILED
        assert bad.errors[0].code == "UNEXPECTED_ERROR"
        for res in (ok, bad):
            assert SECRET not in res.to_json()
            assert SECRET not in repr(res)
            assert all(SECRET not in f"{i.message} {i.hint}" for i in (*res.errors, *res.warnings))

        with RunCatalog.for_tenant(s.context) as cat:
            rows = cat.rows("SELECT * FROM runs")
        assert {r["operation"] for r in rows} >= {"echo.secret", "vault.secret", "fakedb.leak"}
        assert SECRET not in json.dumps(rows, default=str)

        planner = Planner(s.dispatcher.context_for("echo"), run_id="R", temp_scope="tmp")
        handler = s.dispatcher.handler_for("echo.secret")
        plan = planner.plan(handler, handler.params_cls(profile="prod"))
        ticket = plan.ticket(operation="echo.secret", params={}, configs={}, value_in=None)
        assert SECRET in ticket.to_bytes().decode()  # the ticket carries it to the runtime
        grants = Grants.from_ticket(ticket)
        for text in (repr(plan), str(plan), repr(ticket), str(ticket), repr(planner), repr(grants)):
            assert SECRET not in text
