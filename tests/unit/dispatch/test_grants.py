"""Grants: inside a runtime, a child call runs, is answered or is deferred only as the
ticket allows; anything else is NOT_GRANTED."""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

import debox_echo
from debox import modules
from debox.artifacts.handlers import RegisterParams
from debox.contracts import (
    Answer,
    Call,
    DeferredGrant,
    DispatchResult,
    Effect,
    RuntimeResult,
    Status,
    Ticket,
)
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.tenant import TenantContext
from debox.dispatch import Grants, TicketRun, apply_result, call_of
from debox.runs.catalog import RunCatalog
from debox.storage.handlers import PathParams, WriteFileParams
from debox.testing import inline_session


def make_ticket(operation: str, params: dict, temp: Path, **grants) -> Ticket:
    return Ticket(
        ticket_id=new_id(),
        debox_version="0.0.0",
        plugin_versions={},
        tenant="t",
        environment="",
        run_id=new_id(),
        operation=operation,
        params=params,
        configs={},
        features=(operation.split(".")[0],),
        answers=grants.get("answers", ()),
        children=grants.get("children", ()),
        deferred=grants.get("deferred", ()),
        temp=str(temp),
        value_in=None,
        runtime=None,
        caller=grants.get("caller"),
    )


WORKER_MODULES = (*modules.MODULES, debox_echo.MODULE)


@pytest.fixture
def s():
    with inline_session(modules=(debox_echo.MODULE,)) as session:
        yield session


def test_child_not_in_ticket_not_granted_with_hint(s):
    # a main read, a runtime operation, and an operation no module has (never UNKNOWN_OPERATION)
    for op in ("storage.list", "echo.say", "nope.missing"):
        res = s.dispatch("echo.sneak", operation=op)
        assert res.status is Status.FAILED
        (e,) = res.errors
        assert e.code == "NOT_GRANTED", (op, e)
        assert f"`{op}`" in e.hint and "declare it in `echo`'s plan()" in e.hint
        assert "params must match the planned call" in e.hint
        assert "a param left out matches its default" in e.hint


def test_answer_returned_from_ticket_exactly(s, tmp_path):
    # through the session: the plugin gets what main's storage.path answered while planning
    s.dispatch("storage.create", scope="work").raise_for_error()
    res = s.dispatch("echo.ask_path", scope="work")
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["path"] == s.dispatch("storage.path", scope="work").report["path"]

    # a ticket made by hand: the stored report comes back unchanged
    stored = {"path": "/answered", "nested": {"n": [1, 2]}}
    answer = Answer(call_of("echo", "storage.path", PathParams(scope="work")), stored)
    ticket = make_ticket("echo.ask_path", {"scope": "work"}, tmp_path, answers=(answer,))
    out = TicketRun(ticket, WORKER_MODULES).result().outcome
    assert out["status"] == "success" and out["report"] == stored

    # the same operation with other params is not the planned call
    other = make_ticket("echo.ask_path", {"scope": "elsewhere"}, tmp_path, answers=(answer,))
    out = TicketRun(other, WORKER_MODULES).result().outcome
    assert out["status"] == "failed"
    assert [e["code"] for e in out["errors"]] == ["NOT_GRANTED"]


def test_deferred_path_under_matches_only_inside_folder(tmp_path):
    temp = tmp_path / "temp"
    temp.mkdir()
    staged = temp / "a.csv"
    staged.write_bytes(b"x")
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"x")

    def call(path: str, **kw) -> dict:
        return dict(
            call_of("dl", "storage.write_file", WriteFileParams(scope="in", path=path, **kw)).params
        )

    planned = Call("dl", "storage.write_file", call("out"))
    grant = DeferredGrant(planned, path_under="out")
    grants = Grants.from_ticket(make_ticket("dl.get", {}, temp, deferred=(grant,)))
    for ok in (
        call("out/a.csv"),
        call("out/sub/./b.csv"),
        call("out/a.csv", from_file=str(staged)),
    ):
        assert grants.match("dl", "storage.write_file", ok) == "deferred"
    refused = [
        call("out/../x"),
        call("out/..\\x"),
        call("out\\a.csv"),  # POSIX storage writes `out\a.csv` beside the folder, not in it
        call("out\\sub\\a.csv"),
        call("other/a.csv"),
        call("/out/a.csv"),
        call("C:/out/a.csv"),
        call("out"),  # the folder itself is no file inside it
        call("out/a.csv", if_exists="overwrite"),  # every other param must still match
        call("out/a.csv", from_file=str(outside)),  # only a file staged in the call's temp
        call("out/a.csv", from_file="a.csv"),
        call("out/a.csv", from_file=str(temp / "a\x00.csv")),  # no file can have this name
    ]
    for params in refused:
        with pytest.raises(DeboxError) as ei:
            grants.match("dl", "storage.write_file", params)
        assert ei.value.code == "NOT_GRANTED", params
    with pytest.raises(DeboxError):  # another module's call
        grants.match("other", "storage.write_file", call("out/a.csv"))


def test_runtime_tenant_cannot_open_catalog(tmp_path):
    t = TenantContext.for_runtime("acme", "dev", tmp_path)
    assert (t.name, t.environment, t.temp) == ("acme", "dev", tmp_path)
    with pytest.raises(DeboxError) as e1:
        t.catalog_path("runs")
    assert e1.value.code == "NOT_GRANTED" and "plan()" in e1.value.hint
    with pytest.raises(DeboxError) as e2:
        _ = t.files_root
    assert e2.value.code == "NOT_GRANTED" and e2.value.hint
    with pytest.raises(DeboxError) as e3:
        RunCatalog.for_tenant(t)
    assert e3.value.code == "NOT_GRANTED"
    assert not any(tmp_path.iterdir())  # nothing was created


def test_foreign_result_refused(s, tmp_path):
    params = call_of("echo", "artifacts.register", RegisterParams(type="echo", name="a")).params
    granted = DeferredGrant(Call("echo", "artifacts.register", params))
    ticket = make_ticket("echo.register", {"name": "a"}, tmp_path, deferred=(granted,))
    outcome = DispatchResult(ticket.run_id, "echo.register", Status.SUCCESS).to_dict()
    effect = Effect("echo", "artifacts.register", params)
    ctx = s.dispatcher._context_for("runtimes")

    foreign = RuntimeResult(ticket_id=new_id(), outcome=outcome, effects=(effect,))
    with pytest.raises(DeboxError) as ei:
        apply_result(ctx, ticket, foreign)
    assert ei.value.code == "TICKET_MISMATCH" and ei.value.hint
    assert s.dispatch("artifacts.find", status="all").report["artifacts"] == []

    # the right ticket, but an effect it never granted
    stray = call_of("echo", "artifacts.register", RegisterParams(type="echo", name="b")).params
    out = apply_result(
        ctx,
        ticket,
        RuntimeResult(
            ticket.ticket_id, outcome, effects=(Effect("echo", "artifacts.register", stray),)
        ),
    )
    assert out.status is Status.PARTIAL
    assert [e.code for e in out.errors] == ["NOT_GRANTED"]
    assert s.dispatch("artifacts.find", status="all").report["artifacts"] == []


def test_effect_with_a_value_file_refused_in_main(s, tmp_path):
    params = call_of("echo", "artifacts.register", RegisterParams(type="echo", name="v")).params
    granted = DeferredGrant(Call("echo", "artifacts.register", params))
    ticket = make_ticket("echo.register", {"name": "v"}, tmp_path, deferred=(granted,))
    outcome = DispatchResult(ticket.run_id, "echo.register", Status.SUCCESS).to_dict()
    (tmp_path / "v.arrow").write_bytes(b"x")
    effect = Effect("echo", "artifacts.register", params, value_file=str(tmp_path / "v.arrow"))
    ctx = s.dispatcher._context_for("runtimes")
    out = apply_result(ctx, ticket, RuntimeResult(ticket.ticket_id, outcome, effects=(effect,)))
    assert out.status is Status.PARTIAL
    (e,) = out.errors
    assert e.code == "VALUE_NOT_DEFERRABLE" and "from_file" in e.hint
    assert s.dispatch("artifacts.find", status="all").report["artifacts"] == []


def test_ticket_operation_must_be_a_runtime_operation(tmp_path):
    # a ticket for a main-side operation never reaches its stand-in, whoever called it
    answer = Answer(call_of("echo", "storage.path", PathParams(scope="work")), {"path": "/p"})
    for caller in (None, "echo"):
        ticket = make_ticket(
            "storage.path", {"scope": "work"}, tmp_path, answers=(answer,), caller=caller
        )
        out = TicketRun(ticket, WORKER_MODULES).result().outcome
        assert out["status"] == "failed", caller
        assert [e["code"] for e in out["errors"]] == ["NOT_GRANTED"]


def test_ticket_runs_once_and_needs_a_temp(tmp_path):
    run = TicketRun(make_ticket("echo.say", {"text": "hi"}, tmp_path), WORKER_MODULES)
    assert run.result().outcome["report"] == {"text": "hi"}
    with pytest.raises(DeboxError) as e1:
        run.result()
    assert e1.value.code == "TICKET_USED" and e1.value.hint
    no_temp = make_ticket("echo.say", {"text": "hi"}, tmp_path)
    no_temp = Ticket.from_dict({**no_temp.to_dict(), "temp": ""})
    with pytest.raises(DeboxError) as e2:
        TicketRun(no_temp, WORKER_MODULES).result()
    assert e2.value.code == "TICKET_WITHOUT_TEMP" and e2.value.hint


def test_ticket_run_serves_cursors_and_calls_apart(tmp_path):
    def run(operation: str, params: dict) -> TicketRun:
        return TicketRun(make_ticket(operation, params, tmp_path), WORKER_MODULES)

    # a cursor's ticket is served with batch() and close(), any other with result()
    out = run("echo.fetch_many", {"n": 5, "size": 2}).result().outcome
    assert [e["code"] for e in out["errors"]] == ["WRONG_TICKET_MODE"]
    say = run("echo.say", {"text": "hi"})
    assert say.batch().done
    assert [e["code"] for e in say.close().outcome["errors"]] == ["WRONG_TICKET_MODE"]

    with pytest.raises(DeboxError) as unopened:
        run("echo.fetch_many", {"n": 5}).close()
    assert unopened.value.code == "CURSOR_NOT_OPEN" and unopened.value.hint

    cursor = run("echo.fetch_many", {"n": 5, "size": 2})
    assert cursor.batch().rows == 2
    final = cursor.close()
    assert cursor.close() is final  # a second close returns the same envelope
    with pytest.raises(DeboxError) as closed:
        cursor.batch()
    assert closed.value.code == "BATCH_AFTER_CLOSE" and closed.value.hint
    assert closed.value.category is ErrorCategory.INTERNAL


# -- final fix wave ---------------------------------------------------------------------


def test_each_deferred_grant_allows_one_effect(tmp_path):
    params = call_of("echo", "artifacts.register", RegisterParams(type="echo", name="a")).params
    one = DeferredGrant(Call("echo", "artifacts.register", params))
    grants = Grants.from_ticket(make_ticket("echo.register", {}, tmp_path, deferred=(one,)))
    assert grants.match("echo", "artifacts.register", params) == "deferred"  # a look, no use
    assert grants.use("echo", "artifacts.register", params) is one
    for again in (grants.match, grants.use):
        with pytest.raises(DeboxError) as ei:
            again("echo", "artifacts.register", params)
        assert ei.value.code == "NOT_GRANTED" and "already used" in ei.value.hint
        assert "one defer per write" in ei.value.hint

    twice = Grants.from_ticket(make_ticket("echo.register", {}, tmp_path, deferred=(one, one)))
    twice.use("echo", "artifacts.register", params)
    twice.use("echo", "artifacts.register", params)  # the plan deferred it twice
    with pytest.raises(DeboxError):
        twice.use("echo", "artifacts.register", params)


def test_a_grant_is_used_by_one_thread_only(tmp_path, monkeypatch):
    """Two threads take the one grant at once (a plugin dispatching from threads in a
    runtime): one gets it, the other is refused. Each `use` holds the grants' lock from its
    look to its mark, so no second thread finds the grant free in between."""
    import threading

    params = call_of("echo", "artifacts.register", RegisterParams(type="echo", name="a")).params
    one = DeferredGrant(Call("echo", "artifacts.register", params))
    grants = Grants.from_ticket(make_ticket("echo.register", {}, tmp_path, deferred=(one,)))
    meet = threading.Barrier(2, timeout=0.5)  # without the lock, both looks pass here
    look = Grants._free

    def slow_look(self, *args):
        slot = look(self, *args)
        with contextlib.suppress(threading.BrokenBarrierError):
            meet.wait()
        return slot

    monkeypatch.setattr(Grants, "_free", slow_look)
    got: list[str] = []

    def take() -> None:
        try:
            grants.use("echo", "artifacts.register", params)
            got.append("used")
        except DeboxError as exc:
            got.append(exc.code)

    threads = [threading.Thread(target=take) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(got) == ["NOT_GRANTED", "used"]


def test_a_folder_grant_allows_one_effect_per_file(tmp_path):
    def call(path: str) -> dict:
        return dict(
            call_of("dl", "storage.write_file", WriteFileParams(scope="in", path=path)).params
        )

    folder = DeferredGrant(Call("dl", "storage.write_file", call("out")), path_under="out")
    grants = Grants.from_ticket(make_ticket("dl.get", {}, tmp_path, deferred=(folder,)))
    grants.use("dl", "storage.write_file", call("out/a.csv"))
    grants.use("dl", "storage.write_file", call("out/b.csv"))
    for same in ("out/a.csv", "out/./a.csv", "out//a.csv"):
        with pytest.raises(DeboxError) as ei:
            grants.use("dl", "storage.write_file", call(same))
        assert ei.value.code == "NOT_GRANTED" and "already used" in ei.value.hint, same


def test_a_folder_grant_counts_case_variants_once_where_case_is_ignored(tmp_path):
    import sys

    def call(path: str) -> dict:
        return dict(
            call_of("dl", "storage.write_file", WriteFileParams(scope="in", path=path)).params
        )

    folder = DeferredGrant(Call("dl", "storage.write_file", call("out")), path_under="out")
    grants = Grants.from_ticket(make_ticket("dl.get", {}, tmp_path, deferred=(folder,)))
    grants.use("dl", "storage.write_file", call("out/Report.csv"))
    if sys.platform in ("win32", "darwin"):  # the volume would write one file for both
        with pytest.raises(DeboxError) as ei:
            grants.use("dl", "storage.write_file", call("out/report.CSV"))
        assert ei.value.code == "NOT_GRANTED" and "already used" in ei.value.hint
    else:  # two names on a case-sensitive volume are two files
        grants.use("dl", "storage.write_file", call("out/report.CSV"))


def test_a_folder_grant_takes_a_staged_file_like_from_file(tmp_path):
    temp = tmp_path / "temp"
    temp.mkdir()
    staged = temp / "a.csv"
    staged.write_bytes(b"x")
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"x")

    def call(path: str, **kw) -> dict:
        return dict(
            call_of("dl", "storage.write_file", WriteFileParams(scope="in", path=path, **kw)).params
        )

    folder = DeferredGrant(Call("dl", "storage.write_file", call("out")), path_under="out")
    grants = Grants.from_ticket(make_ticket("dl.get", {}, temp, deferred=(folder,)))
    assert grants.match("dl", "storage.write_file", call("out/a.csv", staged=str(staged))) == (
        "deferred"
    )
    with pytest.raises(DeboxError) as ei:  # only a file staged in the call's own temp scope
        grants.match("dl", "storage.write_file", call("out/a.csv", staged=str(outside)))
    assert ei.value.code == "NOT_GRANTED"


def test_allocated_params_are_mains(tmp_path):
    planned = RegisterParams(type="echo", name="a", id="ID-MAIN")
    grant = DeferredGrant(call_of("echo", "artifacts.register", planned), ids={"id": "ID-MAIN"})
    grants = Grants.from_ticket(make_ticket("echo.register", {}, tmp_path, deferred=(grant,)))
    left_out = call_of("echo", "artifacts.register", RegisterParams(type="echo", name="a"))
    assert grants.use("echo", "artifacts.register", left_out.params) is grant
    with pytest.raises(DeboxError):  # every other param still has to match
        grants.match("echo", "artifacts.register", {**left_out.params, "name": "b"})


def test_main_applies_a_granted_effect_once(s, tmp_path):
    params = call_of("echo", "artifacts.register", RegisterParams(type="echo", name="once")).params
    granted = DeferredGrant(Call("echo", "artifacts.register", params))
    ticket = make_ticket("echo.register", {"name": "once"}, tmp_path, deferred=(granted,))
    outcome = DispatchResult(ticket.run_id, "echo.register", Status.SUCCESS).to_dict()
    effect = Effect("echo", "artifacts.register", params)
    ctx = s.dispatcher._context_for("runtimes")
    out = apply_result(ctx, ticket, RuntimeResult(ticket.ticket_id, outcome, effects=(effect,) * 2))
    assert out.status is Status.PARTIAL
    (e,) = out.errors
    assert e.code == "NOT_GRANTED" and "already used" in e.hint  # not ARTIFACT_EXISTS
    assert len(s.dispatch("artifacts.find", status="all").report["artifacts"]) == 1
