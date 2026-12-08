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
from debox.core.tenant import debox_home, tenant_statuses
from debox.dispatch import (
    Grants,
    Handler,
    ModuleSpec,
    Outcome,
    Planner,
    Request,
    TicketRun,
    apply_result,
    call_of,
    connector_schema_handler,
)
from debox.dispatch.wire import fields_to_json
from debox.runs.catalog import RunCatalog
from debox.storage.handlers import WriteFileParams
from debox.testing import add_profile, inline_session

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


class Stamp(Handler):
    """Put an item and run a child, then report a value JSON cannot carry."""

    name = "sink.stamp"
    module = "sink"
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.defer("sink.put", item="stamped")
        planner.child("sink.who", tag="stamp")

    def on_handle(self, request: Request) -> Outcome:
        self.context.dispatch("sink.put", item="stamped")
        self.context.dispatch("sink.who", tag="stamp")
        return Outcome(report={"at": datetime(2026, 12, 7, tzinfo=UTC)})


@dataclass(frozen=True, kw_only=True)
class PeekParams(Params):
    dry_run: bool = False


class Peek(Handler):
    """Ask for a write while planning (which `ask` refuses)."""

    name = "sink.peek"
    module = "sink"
    params_cls = PeekParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.ask("sink.put", item="while planning")

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class Twice(Handler):
    """Plan one put, then try it twice."""

    name = "sink.twice"
    module = "sink"
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.defer("sink.put", item="once")

    def on_handle(self, request: Request) -> Outcome:
        tries = [self.context.dispatch("sink.put", check=False, item="once") for _ in range(2)]
        return Outcome(report={"tries": [[e.code for e in t.errors] for t in tries]})


@dataclass(frozen=True, kw_only=True)
class KeepParams(Params):
    name: str
    id: str | None = field(default=None, metadata={"internal": True})  # main allocates it


class Keep(Handler):
    """Keep a name under the id it was given (a main-side write)."""

    name = "sink.keep"
    module = "sink"
    params_cls = KeepParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        LOG.append(f"keep {request.params.name} {request.params.id}")
        return Outcome(report={"name": request.params.name, "id": request.params.id})


@dataclass(frozen=True, kw_only=True)
class LabelParams(Params):
    name: str


class Label(Handler):
    """Keep a name under an id main allocates while planning."""

    name = "sink.label"
    module = "sink"
    params_cls = LabelParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.defer("sink.keep", name=params.name, allocate=("id",))

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(
            report=dict(self.context.dispatch("sink.keep", name=request.params.name).report)
        )


SINK = ModuleSpec(
    "sink", ModuleConfig, (Put, Fill, Push, When, Who, Stamp, Peek, Twice, Keep, Label)
)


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
    "fakedb",
    ModuleConfig,
    (Leak, Inner, Outer, connector_schema_handler("fakedb")),
    connector_configs={"fakeplat": FakeConnection},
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
    plan = Planner(s.dispatcher._context_for("dl"), run_id=new_id(), temp_scope=str(temp)).plan(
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
    ctx = s.dispatcher._context_for("runtimes")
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
        {"text": "hi", "shout": False},
    )


def test_no_secret_in_result_runs_or_errors():
    with inline_session(modules=(debox_echo.MODULE, FAKEDB)) as s:  # the real vault
        add_profile(s, "prod", "fakeplat", secret=SECRET, settings={"host": "h"})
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
            Planner(s.dispatcher._context_for("fakedb"), run_id=new_id(), temp_scope=str(temp))
            .plan(outer, params)
            .ticket(
                operation="fakedb.outer", params=fields_to_json(params), configs={}, value_in=None
            )
        )
        sent = TicketRun(ticket, (*modules.MODULES, FAKEDB)).result()
        assert sent.outcome["status"] == "success"
        assert {r["operation"] for r in sent.child_runs} == {"fakedb.inner", "fakedb.leak"}
        assert SECRET not in sent.to_bytes().decode("utf-8")
        assert SECRET not in repr(sent)
        files = [p for p in temp.rglob("*") if p.is_file()]
        assert [p.name for p in files] == ["rows.csv"]  # so the check below reads something
        assert all(SECRET.encode() not in p.read_bytes() for p in files)

        planner = Planner(s.dispatcher._context_for("echo"), run_id="R", temp_scope="tmp")
        handler = s.dispatcher.handler_for("echo.secret")
        plan = planner.plan(handler, handler.params_cls(profile="prod"))
        ticket = plan.ticket(operation="echo.secret", params={}, configs={}, value_in=None)
        assert SECRET in ticket.to_bytes().decode()  # the ticket carries it to the runtime
        grants = Grants.from_ticket(ticket)
        for text in (repr(plan), str(plan), repr(ticket), str(ticket), repr(planner), repr(grants)):
            assert SECRET not in text


# -- final fix wave ---------------------------------------------------------------------


def test_a_report_json_cannot_carry_keeps_the_effects_and_child_runs(s):
    res = s.dispatch("sink.stamp")
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert e.code == "NOT_JSON" and "dates" in e.hint
    assert "the report of sink.stamp" in e.message and "datetime" in e.message
    assert "2026" not in e.message  # the type only, never the value
    assert LOG == ["put stamped"]  # the write it was told was deferred is still applied
    assert [r["item"] for r in res.report["effects"]] == ["stamped"]
    assert "at" not in res.report
    shown = s.dispatch("runs.show", run_id=res.run_id).raise_for_error().report
    assert shown["status"] == "failed"
    assert sorted(c["operation"].strip() for c in shown["children"]) == ["sink.put", "sink.who"]


def test_ask_of_a_write_is_refused_and_never_runs(s):
    for dry_run in (True, False):
        res = s.dispatch("sink.peek", dry_run=dry_run)
        assert res.status is Status.FAILED
        (e,) = res.errors
        assert e.code == "ASK_NOT_READ_ONLY" and "defer" in e.hint
    assert LOG == []


def test_allocated_id_is_in_the_grant_and_the_applied_effect(s):
    res = s.dispatch("sink.label", name="first")
    assert res.status is Status.SUCCESS, res.errors
    allocated = res.report["id"]  # the runtime got it back from the deferred write
    assert res.report["deferred"] is True and allocated
    (applied,) = res.report["effects"]
    assert applied == {"name": "first", "id": allocated}
    (kept,) = LOG
    assert kept == f"keep first {allocated}"  # main applied it with the planned id

    # step by step: the grant names the id, and the effect the runtime sends carries it
    temp = s.context.temp / new_id()
    temp.mkdir(parents=True)
    params = LabelParams(name="by-hand")
    plan = Planner(s.dispatcher._context_for("sink"), run_id=new_id(), temp_scope=str(temp)).plan(
        Label, params
    )
    (grant,) = plan.deferred
    assert grant.call.params["id"] == grant.ids["id"]
    ticket = plan.ticket(
        operation="sink.label", params=fields_to_json(params), configs={}, value_in=None
    )
    sent = TicketRun(ticket, (*modules.MODULES, SINK)).result()
    (effect,) = sent.effects
    assert effect.params["id"] == grant.ids["id"] == sent.outcome["report"]["id"]


def test_a_deferred_grant_allows_one_write(s):
    res = s.dispatch("sink.twice")
    assert res.status is Status.SUCCESS, res.errors
    first, second = res.report["tries"]
    assert first == [] and second == ["NOT_GRANTED"]
    assert LOG == ["put once"]
    # two identical defers allow two identical writes: one grant each
    res = s.dispatch("sink.fill", items=("a", "a"))
    assert res.status is Status.SUCCESS, res.errors
    assert LOG == ["put once", "handled", "put a", "put a"]


def test_files_written_through_storage_are_listed_in_the_report(s):
    import hashlib

    s.dispatch("storage.create", scope="in").raise_for_error()
    res = s.dispatch("dl.get", names=("a.csv", "b.csv"))
    assert res.status is Status.SUCCESS, res.errors
    rows = res.report["files"]
    assert [(r["to_scope"], r["to_dir"], r["to_name"], r["size"], r["action"]) for r in rows] == [
        ("in", "out", "a.csv", 5, "written"),
        ("in", "out", "b.csv", 5, "written"),
    ]
    assert rows[1]["sha256"] == hashlib.sha256(b"b.csv").hexdigest()
    other = s.dispatch("sink.fill", items=("a",))  # effects, but no file: no `files`
    assert other.status is Status.SUCCESS and "files" not in other.report


# -- temp scopes and values (Task 11) ----------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class SourceParams(Params):
    source: str


class Staged(Handler):
    """Stage an outside file while planning, then read it in the runtime."""

    name = "box.staged"
    module = "box"
    params_cls = SourceParams
    safety_tier = "S0"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.stage(params.source)

    def on_handle(self, request: Request) -> Outcome:
        staged = self.context.tenant.temp / Path(request.params.source).name
        return Outcome(report={"text": staged.read_text(encoding="utf-8")})


@dataclass(frozen=True, kw_only=True)
class BounceParams(Params):
    raw: bool = False  # answer bytes, which a runtime cannot send back


class Bounce(Handler):
    """Return the value it was given (or bytes, when asked)."""

    name = "box.bounce"
    module = "box"
    params_cls = BounceParams
    safety_tier = "S0"
    runs_in = "runtime"
    takes_value = True
    returns_value = True

    def on_handle(self, request: Request) -> Outcome:
        if request.params.raw:
            return Outcome(value=b"not arrow")
        rows = None if request.value is None else request.value.num_rows
        return Outcome(report={"rows": rows}, value=request.value)


BOX = ModuleSpec("box", ModuleConfig, (Staged, Bounce))


def temp_scopes(s) -> list:
    return s.dispatch("storage.list", kind="temp").raise_for_error().report["scopes"]


def test_stage_copies_into_the_calls_temp_scope(tmp_path):
    outside = tmp_path / "in.csv"
    outside.write_text("a,b\n1,2\n", encoding="utf-8")
    with inline_session(modules=(BOX,)) as s:
        res = s.dispatch("box.staged", source=str(outside))
        assert res.status is Status.SUCCESS, res.errors
        assert res.report["text"] == "a,b\n1,2\n"  # copied in by main, read by the runtime
        assert temp_scopes(s) == []  # and the temp scope went with the call


def test_values_travel_as_arrow_files_inline():
    import gc

    import pyarrow as pa

    table = pa.table({"a": [1, 2, 3]})
    with inline_session(modules=(BOX,)) as s:
        res = s.dispatch("box.bounce", value=table)
        assert res.status is Status.SUCCESS, res.errors
        assert res.report["rows"] == 3 and res.value.equals(table)
        assert res.value is not table  # it came back through a file, as from a runtime
        (kept,) = temp_scopes(s)  # the value's file keeps its temp scope
        out = s.dispatch("box.bounce", raw=True)
        assert out.status is Status.FAILED and [e.code for e in out.errors] == ["VALUE_NOT_ARROW"]
        assert out.errors[0].hint
        given = s.dispatch("box.bounce", value=b"bytes")  # main writes the input as a file too
        assert given.status is Status.FAILED
        assert [e.code for e in given.errors] == ["VALUE_NOT_ARROW"]
        assert [x["name"] for x in temp_scopes(s)] == [kept["name"]]
        del res
        gc.collect()
        assert temp_scopes(s) == []


def test_a_top_level_value_that_is_not_a_table_says_how_to_pass_one():
    """Main sends a call's value to the runtime, so a value it cannot send is the caller's
    to fix: a RecordBatchReader from a notebook is told to read its rows into a table, not
    that a runtime cannot send it back."""
    import pyarrow as pa

    table = pa.table({"a": [1, 2]})
    reader = pa.RecordBatchReader.from_batches(table.schema, table.to_batches())
    with inline_session(modules=(BOX,)) as s:
        for value, kind in ((reader, "RecordBatchReader"), (b"bytes", "bytes")):
            res = s.dispatch("box.bounce", value=value)
            assert res.status is Status.FAILED
            (e,) = res.errors
            assert (e.code, e.category) == ("VALUE_NOT_ARROW", ErrorCategory.INVALID_INPUT)
            assert e.message == (
                f"the call's value is a {kind}; main sends it to the runtime as a table"
            )
            assert e.hint == (
                "Pass the rows as value=: a pyarrow.Table (or RecordBatch). Read a "
                "pyarrow.RecordBatchReader into one first: value=reader.read_all()."
            )
        out = s.dispatch("box.bounce", raw=True)  # the other way keeps its own words
        assert "runtime operation returns its data" in out.errors[0].hint
        assert temp_scopes(s) == []


def test_inline_session_registers_a_module_it_already_has_once():
    """A module debox.modules lists (a first-party plugin's MODULE, a managing module) is
    the same module when a test passes it too: registered once, and the call works."""
    with inline_session(modules=(modules.STORAGE, debox_echo.MODULE, debox_echo.MODULE)) as s:
        names = [m.name for m in s.dispatcher.modules()]
        assert names.count("storage") == 1 and names.count("echo") == 1
        assert s.echo.say(text="hi")["text"] == "hi"


def test_inline_session_refuses_another_module_with_a_registered_name():
    other = ModuleSpec("storage", ModuleConfig, ())
    with pytest.raises(DeboxError) as e:
        inline_session("refused", modules=(other,))
    assert e.value.code == "MODULE_EXISTS" and "'storage'" in e.value.message
    assert "debox.modules" in e.value.hint and "storage=" in e.value.hint
    assert "refused" not in tenant_statuses(debox_home())  # refused before it made a tenant


def test_inline_session_explains_a_call_without_running_it(s):
    def explain(operation: str, **params):
        return s.dispatch("runtimes.explain", operation=operation, params=params)

    got = dict(explain("echo.register", name="planned").raise_for_error().report)
    assert (got["operation"], got["runs_in"], got["features"]) == (
        "echo.register",
        "runtime",
        ["echo"],
    )
    assert (got["writes"], got["children"], got["reads"]) == (["artifacts.register"], [], [])
    assert "nothing was made" in got["note"] and "runtime" not in got  # no runtime inline
    assert s.dispatch("artifacts.find", type="echo").report["artifacts"] == []  # nothing ran
    main = explain("storage.list").raise_for_error().report
    assert main["runs_in"] == "main" and "storage.list runs in main" in main["note"]
    e = explain("echo.registr").errors[0]
    assert e.code == "UNKNOWN_OPERATION" and "echo.register" in e.hint
