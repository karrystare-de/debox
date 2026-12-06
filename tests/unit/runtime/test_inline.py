"""The inline executor: plan, ticket, stand-ins and effects in this process, like a runtime."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

import debox_echo
from debox import modules
from debox.contracts import Effect, RuntimeResult, Status
from debox.core.config import ConnectorConfig, ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params
from debox.runs.catalog import RunCatalog
from debox.runtime import (
    Grants,
    Handler,
    ModuleSpec,
    Outcome,
    Planner,
    Request,
    TicketRun,
    apply_result,
    call_of,
)
from debox.runtime.planner import fields_to_json
from debox.storage.handlers import WriteFileParams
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
    fail: bool = False  # fail after asking for the puts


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
        if request.params.fail:
            raise DeboxError(ErrorCategory.INVALID_INPUT, "FILL_FAILED", "it failed", "Retry.")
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


@dataclass(frozen=True, kw_only=True)
class WhoParams(Params):
    tag: str = field(default="", metadata={"internal": True})  # only a calling module sets it


class Who(Handler):
    """Say who called it, from inside the runtime."""

    name = "sink.who"
    module = "sink"
    params_cls = WhoParams
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"caller": request.caller, "tag": request.params.tag})


SINK = ModuleSpec("sink", ModuleConfig, (Put, Fill, Push, When, Who))


class AskWho(Handler):
    """A main-side handler that runs sink.who as a child."""

    name = "boss.ask"
    module = "boss"
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report=dict(self.context.dispatch("sink.who", tag="from-boss").report))


BOSS = ModuleSpec("boss", ModuleConfig, (AskWho,))


@dataclass(frozen=True, kw_only=True)
class NamesParams(Params):
    names: tuple[str, ...]


class Download(Handler):
    """Stage files in the call's temp folder, then write each under the granted folder."""

    name = "dl.get"
    module = "dl"
    params_cls = NamesParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.defer("storage.write_file", path_under="out", scope="in", path="out")

    def on_handle(self, request: Request) -> Outcome:
        written = []
        for name in request.params.names:
            staged = self.context.tenant.temp / name
            staged.write_bytes(name.encode())
            res = self.context.dispatch(
                "storage.write_file", scope="in", path=f"out/{name}", from_file=str(staged)
            )
            written.append(dict(res.report))
        return Outcome(report={"written": written})


DL = ModuleSpec("dl", ModuleConfig, (Download,))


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


class Inner(Handler):
    """Reads the secret, stages a file without it, and reports its length."""

    name = "fakedb.inner"
    module = "fakedb"
    params_cls = ProfileParams
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        secret = self.context.dispatch("vault.secret", name=request.params.profile).report
        staged = self.context.tenant.temp / "rows.csv"
        staged.write_text(f"length={len(secret['secret'])}\n", encoding="utf-8")
        return Outcome(report={"length": len(secret["secret"])})


class Outer(Handler):
    """Runs fakedb.inner and fakedb.leak inside the runtime."""

    name = "fakedb.outer"
    module = "fakedb"
    params_cls = ProfileParams
    safety_tier = "S0"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.child("fakedb.inner", profile=params.profile)
        planner.child("fakedb.leak", profile=params.profile)

    def on_handle(self, request: Request) -> Outcome:
        inner = self.context.dispatch("fakedb.inner", profile=request.params.profile)
        leak = self.context.dispatch("fakedb.leak", check=False, profile=request.params.profile)
        report = {"length": inner.report["length"], "leak": [e.code for e in leak.errors]}
        return Outcome(report=report)


class FakeConnection(ConnectorConfig):
    pass


FAKEDB = ModuleSpec(
    "fakedb", ModuleConfig, (Leak, Inner, Outer), connector_configs={"fakeplat": FakeConnection}
)


@pytest.fixture
def s():
    LOG.clear()
    with inline_session(modules=(debox_echo.MODULE, SINK, BOSS, DL)) as session:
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


def test_effects_of_a_failed_call_are_still_applied(s):
    # the runtime asked for them before it failed: main applies them, then reports the failure
    res = s.dispatch("sink.fill", items=("a", "b"), fail=True)
    assert res.status is Status.FAILED
    assert [e.code for e in res.errors] == ["FILL_FAILED"]
    assert LOG == ["handled", "put a", "put b"]
    assert [e["item"] for e in res.report["effects"]] == ["a", "b"]


def test_runtime_handler_sees_the_caller_main_saw(s):
    res = s.dispatch("boss.ask")  # boss runs sink.who as a child: it runs in the runtime
    assert res.status is Status.SUCCESS, res.errors
    assert dict(res.report) == {"caller": "boss", "tag": "from-boss"}
    top = s.dispatch("sink.who")  # a top-level call: no caller, internal fields at defaults
    assert top.status is Status.SUCCESS, top.errors
    assert dict(top.report) == {"caller": None, "tag": ""}
    shown = s.dispatch("runs.show", run_id="@last-run").raise_for_error().report
    assert shown["caller"] is None


def test_folder_grant_writes_staged_files_inside_the_folder(s):
    s.dispatch("storage.create", scope="in").raise_for_error()
    folder = Path(s.dispatch("storage.path", scope="in").report["path"]).resolve() / "out"

    # through the session: each write is deferred in the runtime and applied by main
    res = s.dispatch("dl.get", names=("a.csv", "b.csv"))
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["written"] == [{"deferred": True}, {"deferred": True}]
    assert [Path(e["path"]).resolve().parent for e in res.report["effects"]] == [folder, folder]
    assert (folder / "a.csv").read_bytes() == b"a.csv"

    # step by step: the stand-in records the effect, main checks it again and applies it
    temp = s.context.temp / new_id()
    temp.mkdir(parents=True)
    handler = s.dispatcher.handler_for("dl.get")
    params = NamesParams(names=("c.csv",))
    plan = Planner(s.dispatcher.context_for("dl"), run_id=new_id(), temp_scope=str(temp)).plan(
        handler, params
    )
    ticket = plan.ticket(
        operation="dl.get", params=fields_to_json(params), configs={}, value_in=None
    )
    sent = TicketRun(ticket, (*modules.MODULES, DL)).result()
    (effect,) = sent.effects
    assert (effect.module, effect.operation, effect.params["path"]) == (
        "dl",
        "storage.write_file",
        "out/c.csv",
    )
    assert Path(effect.params["from_file"]).parent == temp
    ctx = s.dispatcher.context_for("runtimes")
    assert apply_result(ctx, ticket, sent).status is Status.SUCCESS
    assert (folder / "c.csv").read_bytes() == b"c.csv"

    # a forged effect whose file lies outside the call's temp folder is refused in main
    outside = s.context.temp / "outside.csv"
    outside.write_bytes(b"not staged")
    forged = call_of(
        "dl",
        "storage.write_file",
        WriteFileParams(scope="in", path="out/d.csv", from_file=str(outside)),
    )
    out = apply_result(
        ctx,
        ticket,
        RuntimeResult(
            ticket.ticket_id,
            sent.outcome,
            effects=(Effect(forged.module, forged.operation, forged.params),),
        ),
    )
    assert out.status is Status.PARTIAL
    assert [e.code for e in out.errors] == ["NOT_GRANTED"]
    assert not (folder / "d.csv").exists()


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
        nested = s.dispatch("fakedb.outer", profile="prod")  # children run in the runtime
        assert nested.status is Status.SUCCESS, nested.errors
        assert dict(nested.report) == {"length": len(SECRET), "leak": ["UNEXPECTED_ERROR"]}
        for res in (ok, bad, nested):
            assert SECRET not in res.to_json()
            assert SECRET not in repr(res)
            assert all(SECRET not in f"{i.message} {i.hint}" for i in (*res.errors, *res.warnings))

        with RunCatalog.for_tenant(s.context) as cat:
            rows = cat.rows("SELECT * FROM runs")
        assert {r["operation"] for r in rows} >= {
            "echo.secret",
            "vault.secret",
            "fakedb.leak",
            "fakedb.inner",  # imported from the runtime
        }
        assert SECRET not in json.dumps(rows, default=str)

        # what a runtime sends back, and what it leaves in the call's temp folder
        temp = s.context.temp / new_id()
        temp.mkdir(parents=True)
        outer = s.dispatcher.handler_for("fakedb.outer")
        params = outer.params_cls(profile="prod")
        ticket = (
            Planner(s.dispatcher.context_for("fakedb"), run_id=new_id(), temp_scope=str(temp))
            .plan(outer, params)
            .ticket(
                operation="fakedb.outer", params=fields_to_json(params), configs={}, value_in=None
            )
        )
        sent = TicketRun(ticket, (*modules.MODULES, VAULT, FAKEDB)).result()
        assert sent.outcome["status"] == "success"
        assert {r["operation"] for r in sent.child_runs} == {"fakedb.inner", "fakedb.leak"}
        assert SECRET not in sent.to_bytes().decode("utf-8")
        assert SECRET not in repr(sent)
        files = [p for p in temp.rglob("*") if p.is_file()]
        assert [p.name for p in files] == ["rows.csv"]  # so the check below reads something
        assert all(SECRET.encode() not in p.read_bytes() for p in files)

        planner = Planner(s.dispatcher.context_for("echo"), run_id="R", temp_scope="tmp")
        handler = s.dispatcher.handler_for("echo.secret")
        plan = planner.plan(handler, handler.params_cls(profile="prod"))
        ticket = plan.ticket(operation="echo.secret", params={}, configs={}, value_in=None)
        assert SECRET in ticket.to_bytes().decode()  # the ticket carries it to the runtime
        grants = Grants.from_ticket(ticket)
        for text in (repr(plan), str(plan), repr(ticket), str(ticket), repr(planner), repr(grants)):
            assert SECRET not in text
