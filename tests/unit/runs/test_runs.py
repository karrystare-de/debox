from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import debox
from debox.cli import main
from debox.core import catalog as core_catalog
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params
from debox.dispatch import BufferedRunStore, Dispatcher, Handler, ModuleSpec, Outcome, Request
from debox.runs.catalog import RunCatalog, RunHistory, iso, pid_alive

MARKER = "SECRET-MARKER-7Q"


@dataclass(frozen=True, kw_only=True)
class OkParams(Params):
    text: str = field(default="hi", metadata={"positional": True})
    token: str | None = field(default=None, metadata={"secret": True})
    binds: dict = field(default_factory=dict)


class _Probe(Handler):
    module = "probe"
    safety_tier = "S0"


class Ok(_Probe):
    """Succeed."""

    name = "probe.ok"
    params_cls = OkParams
    history_keys = ("text",)

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        return Outcome(report={"text": p.text, "lines": [MARKER]}, artifacts=("A1",))


class Fail(_Probe):
    """Fail with a value in the message."""

    name = "probe.fail"

    def on_handle(self, request: Request) -> Outcome:
        raise DeboxError(ErrorCategory.INVALID_INPUT, "PROBE_BAD", f"bad {MARKER}", f"fix {MARKER}")


class Parent(_Probe):
    """Run two children, one of them nested."""

    name = "probe.parent"

    def on_handle(self, request: Request) -> Outcome:
        self.context.dispatch("probe.ok", text="child")
        self.context.dispatch("probe.nest")
        return Outcome()


class Nest(_Probe):
    """A child with its own child."""

    name = "probe.nest"

    def on_handle(self, request: Request) -> Outcome:
        self.context.dispatch("probe.ok", text="grandchild")
        return Outcome()


class Big(_Probe):
    """A huge report."""

    name = "probe.big"
    history_keys = ("blob", "n", "nested", "flag")

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"blob": "x" * 200_000, "n": 3, "nested": {"a": 1}, "flag": True})


PROBE = ModuleSpec("probe", ModuleConfig, (Ok, Fail, Parent, Nest, Big))


@pytest.fixture
def s(monkeypatch):
    from debox import modules

    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, PROBE))
    with debox.session() as t:
        t.tenant.create(name="acme")
    with debox.session("acme") as session:
        yield session


def runs(s, **kw):
    res = s.dispatch("runs.list", **kw)
    assert res.ok, res.errors
    return res.report["runs"]


def show(s, run_id):
    res = s.dispatch("runs.show", run_id=run_id)
    assert res.ok, res.errors
    return res.report


def catalog_bytes(s) -> bytes:
    folder = s.context.catalog_path("runs").parent
    return b"".join(p.read_bytes() for p in folder.glob("runs.sqlite*"))


def test_every_dispatch_recorded(s):
    a = s.dispatch("probe.ok", text="one")
    b = s.dispatch("storage.list")
    listed = runs(s)
    assert [r["run_id"] for r in listed] == [b.run_id, a.run_id]  # newest first
    assert listed[1]["operation"] == "probe.ok" and listed[1]["status"] == "success"
    assert listed[1]["duration"].endswith("s") and listed[1]["started"]
    # reading the history is not itself recorded
    assert not any(r["operation"].startswith("runs.") for r in runs(s))
    one = show(s, a.run_id)
    assert one["module"] == "probe" and one["caller"] is None and one["finished_at"]
    # only the handler's scalar history_keys are kept, never the rest of the report
    assert one["artifacts"] == ["A1"] and one["result"]["summary"] == {"text": "one"}
    assert one["params"]["text"] == "one"


def test_child_runs_linked(s):
    top = s.dispatch("probe.parent")
    assert top.ok
    report = show(s, top.run_id)
    kids = report["children"]
    (row,) = runs(s)  # top-level runs only, with a count of direct children
    assert row["run_id"] == top.run_id and row["children"] == 2
    assert len(runs(s, all=True)) == 4  # parent, ok, nest, nested ok
    assert [k["operation"] for k in kids] == ["probe.ok", "probe.nest", "  probe.ok"]
    child = show(s, kids[0]["run_id"])
    assert child["parent_run_id"] == top.run_id and child["caller"] == "probe"
    assert show(s, kids[2]["run_id"])["parent_run_id"] == kids[1]["run_id"]


def test_imported_runs_hang_under_the_call(s):
    top = s.dispatch("probe.ok", text="top")
    buffered = BufferedRunStore()  # what a runtime sends back
    with Dispatcher(s.context, {}, buffered) as d:
        d.register(PROBE)
        assert d.dispatch("probe.parent").ok
        assert d.dispatch("probe.ok", token=MARKER).ok
    records = list(buffered.records())
    records[0] = {**records[0], "parent_run_id": records[-1]["run_id"]}  # a later run: no loop
    RunHistory(s.context).imported(records, top.run_id)
    kids = [k["operation"] for k in show(s, top.run_id)["children"]]
    assert kids == ["probe.parent", "  probe.ok", "  probe.nest", "    probe.ok", "probe.ok"]
    nested = show(s, records[1]["run_id"])
    assert (nested["status"], nested["caller"]) == ("success", "probe")
    assert nested["result"]["summary"] == {"text": "child"}
    assert MARKER.encode() not in catalog_bytes(s)

    # a damaged record: none of the batch is recorded
    good = {**records[1], "run_id": new_id()}
    with pytest.raises(DeboxError) as ei:
        RunHistory(s.context).imported([good, {**good, "run_id": new_id(), "status": "odd"}], "X")
    assert ei.value.code == "INVALID_CONTRACT" and ei.value.hint
    for key in ("started_at", "finished_at"):  # times must read back as ISO 8601
        with pytest.raises(DeboxError) as ei:
            RunHistory(s.context).imported([{**good, key: "yesterday"}], "X")
        assert ei.value.code == "INVALID_CONTRACT" and key in ei.value.message, key
        assert ei.value.hint
    assert len(runs(s, all=True)) == 6


def test_params_sanitized_no_bind_values(s):
    res = s.dispatch("probe.ok", text="x", token=MARKER, binds={"id": MARKER})
    assert res.ok
    params = show(s, res.run_id)["params"]
    assert params["token"] == "<redacted>" and params["binds"] == "<redacted>"
    s.close()
    assert MARKER.encode() not in catalog_bytes(s)


def test_failed_run_records_error_code_only(s):
    res = s.dispatch("probe.fail")
    assert not res.ok
    one = show(s, res.run_id)
    assert one["status"] == "failed"
    assert one["result"]["errors"] == [{"code": "PROBE_BAD", "category": "INVALID_INPUT"}]
    s.close()
    assert MARKER.encode() not in catalog_bytes(s)


def test_at_last_run(s, capsys):
    res = s.dispatch("runs.show", run_id="@last-run")
    assert res.errors[0].code == "NO_RUNS" and res.errors[0].hint
    top = s.dispatch("probe.parent")  # its children are newer; @last-run is the top run
    assert show(s, "@last-run")["run_id"] == top.run_id
    # the CLI resolves it too, and Tab offers recent run ids
    assert main(["runs", "show", "@last-run"]) == 0
    assert f"run_id: {top.run_id}" in capsys.readouterr().out
    assert main(["_complete", "runs", "show", ""]) == 0
    words = capsys.readouterr().out.split()
    assert top.run_id in words and "@last-run" in words and "@last" not in words


def test_show_by_prefix_and_not_found_hint(s):
    res = s.dispatch("probe.ok")
    assert show(s, res.run_id[:20].lower())["run_id"] == res.run_id
    bad = s.dispatch("runs.show", run_id="ZZZZ")
    assert bad.errors[0].code == "RUN_NOT_FOUND" and "debox runs list" in bad.errors[0].hint


def test_list_filters(s):
    s.dispatch("probe.ok")
    s.dispatch("probe.fail")
    s.dispatch("storage.list")
    assert {r["operation"] for r in runs(s, operation="probe")} == {"probe.ok", "probe.fail"}
    assert [r["operation"] for r in runs(s, status="failed")] == ["probe.fail"]
    assert [r["operation"] for r in runs(s, failed=True)] == ["probe.fail"]
    assert len(runs(s, since="1h")) == 3 and runs(s, since="2999-01-01") == []
    assert len(runs(s, limit=2)) == 2
    bad = s.dispatch("runs.list", since="yesterday")
    assert bad.errors[0].code == "INVALID_PARAMS" and "1h" in bad.errors[0].hint
    assert s.dispatch("runs.list", limit=0).errors[0].code == "INVALID_PARAMS"


def test_list_filters_on_a_history_key(s):
    """`--where KEY=VALUE`: only runs whose history recorded that value under that key (a
    handler's `history_keys`, or how an executor ran it: `runtime=default`)."""
    one = s.dispatch("probe.ok", text="one")
    s.dispatch("probe.ok", text="two")
    big = s.dispatch("probe.big")  # n=3, flag=True
    s.dispatch("probe.fail")  # records no keys
    top = s.dispatch("probe.parent")  # its child probe.ok records text=child
    more = [s.dispatch("probe.ok", text="one") for _ in range(2)]
    assert [r["run_id"] for r in runs(s, where="text=one")] == [
        more[1].run_id,
        more[0].run_id,
        one.run_id,
    ]
    assert [r["run_id"] for r in runs(s, where="text=one", limit=2)] == [
        more[1].run_id,
        more[0].run_id,
    ]
    assert [r["run_id"] for r in runs(s, where="n=3")] == [big.run_id]  # compared as text
    # a yes/no value: true or false, in any case
    for said in ("flag=true", "flag=True", "flag=TRUE"):
        assert [r["run_id"] for r in runs(s, where=said)] == [big.run_id]
    assert runs(s, where="flag=false") == [] and runs(s, where="flag=1") == []
    assert runs(s, where="text=nope") == [] and runs(s, where="runtime=default") == []
    # child runs only with --all, as for every other filter
    assert runs(s, where="text=child") == []
    (child,) = runs(s, where="text=child", all=True)
    assert child["parent"] == top.run_id
    assert [r["operation"] for r in runs(s, operation="probe.ok", where="text=two")] == ["probe.ok"]
    for bad in ("text", "=one", "bad key=1", "text.x=1"):
        e = s.dispatch("runs.list", where=bad).errors[0]
        assert e.code == "INVALID_PARAMS" and "KEY=VALUE" in e.hint and "runtime=" in e.hint


def test_crashed_run_shows_interrupted(s):
    res = s.dispatch("probe.ok")
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)  # fmt: skip
    with RunCatalog.for_tenant(s.context) as cat:
        cat.execute(
            "UPDATE runs SET status = 'running', finished_at = NULL, pid = ? WHERE id = ?",
            (int(dead.stdout), res.run_id),
        )
    assert runs(s)[0]["status"] == "interrupted"
    assert [r["run_id"] for r in runs(s, status="interrupted")] == [res.run_id]
    assert runs(s, status="running") == []


def test_pid_alive_is_portable():
    assert pid_alive(os.getpid())
    done = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)  # fmt: skip
    assert not pid_alive(int(done.stdout)) and not pid_alive(0)


def test_busy_catalog_still_runs_with_note(s, monkeypatch):
    s.dispatch("probe.ok")  # creates the catalog
    monkeypatch.setattr(core_catalog, "BUSY_TIMEOUT_MS", 50)
    hold = sqlite3.connect(s.context.catalog_path("runs"), autocommit=True)
    try:
        hold.execute("BEGIN IMMEDIATE")
        res = s.dispatch("probe.ok", text="still")
    finally:
        hold.close()
    assert res.ok and res.report["text"] == "still"
    assert [w.code for w in res.warnings] == ["RUN_NOT_RECORDED"]
    assert "another debox process" in res.warnings[0].hint.lower()


def test_only_scalar_history_keys_are_kept(s):
    res = s.dispatch("probe.big")
    assert res.ok and len(res.report["blob"]) == 200_000  # the caller still gets it all
    result = show(s, res.run_id)["result"]
    assert result["summary"] == {"n": 3, "flag": True} and result["status"] == "success"
    s.close()
    assert len(catalog_bytes(s)) < 200_000


def test_search_results_stay_out_of_history(s):
    secret = "hunter2-SEARCH-SECRET"
    folder = s.dispatch("storage.create", scope="work").report["path"]
    (Path(folder) / ".env").write_text(f"PASSWORD={secret}\n", encoding="utf-8")
    res = s.dispatch("storage.search", text="password")
    assert res.ok and secret in str(res.report["matches"])
    s.close()
    assert secret.encode() not in catalog_bytes(s)


def test_gc_removes_old_runs_with_their_children(s):
    a = s.dispatch("probe.parent")
    s.dispatch("probe.ok")
    with RunCatalog.for_tenant(s.context) as cat:
        cat.execute(
            "UPDATE runs SET started_at = '2000-01-01T00:00:00.000+00:00' WHERE id = ?", (a.run_id,)
        )  # fmt: skip (its children keep their newer start)
    dry = s.dispatch("runs.gc", older_than="30d", dry_run=True)
    assert dry.ok and dry.report["would_remove"] == 4 and len(runs(s, all=True)) == 6
    assert dry.report["oldest"].startswith("2000-01-01") and a.run_id in dry.report["ids"]
    done = s.dispatch("runs.gc", older_than="30d")
    assert done.report["removed"] == 4
    left = runs(s, all=True)
    # probe.ok and both gc runs (gc is recorded) are left
    assert len(left) == 3 and a.run_id not in {r["run_id"] for r in left}


def test_long_running_row_stays_running_and_gc_still_removes_it(s):
    res = s.dispatch("probe.ok")
    with RunCatalog.for_tenant(s.context) as cat:  # our own pid: alive, but 2 days old
        cat.execute(
            "UPDATE runs SET status = 'running', finished_at = NULL, pid = ?, "
            "started_at = ? WHERE id = ?",
            (os.getpid(), iso(datetime.now(UTC) - timedelta(days=2)), res.run_id),
        )
    assert runs(s)[0]["status"] == "running"  # its process is alive: e.g. notebook --wait
    doc = s.dispatch("runs.doctor")
    assert doc.report["running_over_24h"] == [res.run_id]
    (w,) = doc.warnings
    assert w.code == "RUNS_LONG_RUNNING" and res.run_id in w.message and w.hint
    # nothing is kept forever: gc removes it past its cutoff even while running
    assert s.dispatch("runs.gc", older_than="1d").report["removed"] == 1


def test_doctor_reports_interrupted_runs(s, capsys):
    res = s.dispatch("probe.ok")
    with RunCatalog.for_tenant(s.context) as cat:
        cat.execute("UPDATE runs SET status = 'running', pid = 0 WHERE id = ?", (res.run_id,))
    doc = s.dispatch("runs.doctor")
    assert doc.ok and doc.report["interrupted"] == 1 and doc.report["bytes"] > 0
    (w,) = doc.warnings
    assert w.code == "RUNS_INTERRUPTED" and "debox runs gc" in w.hint and "--all" not in w.hint
    main(["doctor"])
    assert "runs.doctor" in capsys.readouterr().out


def test_show_failed_run_says_details_are_not_kept(s):
    res = s.dispatch("probe.fail")
    assert "re-run" in show(s, res.run_id)["note"]
    assert "note" not in show(s, s.dispatch("probe.ok").run_id)


def test_empty_run_id_refused(s):
    bad = s.dispatch("runs.show", run_id="  ")
    assert bad.errors[0].code == "INVALID_PARAMS" and bad.errors[0].hint


def test_cli_list_is_a_table(s, capsys):
    s.dispatch("probe.ok")
    assert main(["runs", "list"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].split()[:5] == ["run_id", "operation", "status", "started",
                                               "duration"]  # fmt: skip
    assert "probe.ok" in out


def test_no_tenant_session_records_nothing():
    with debox.session() as t:
        assert t.dispatch("tenant.list").ok  # no tenant: nowhere to record, no warning
        assert not t.dispatch("tenant.list").warnings
