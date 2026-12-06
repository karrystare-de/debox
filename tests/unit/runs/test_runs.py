from __future__ import annotations

import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field

import pytest

import debox
from debox.cli import main
from debox.core import catalog as core_catalog
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.runs.catalog import RunCatalog, pid_alive
from debox.runtime import Handler, ModuleSpec, Outcome, Request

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

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"text": request.params.text}, artifacts=("A1",))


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

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"blob": "x" * 200_000})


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
    assert one["artifacts"] == ["A1"] and one["result"]["report"] == {"text": "one"}
    assert one["params"]["text"] == "one"


def test_child_runs_linked(s):
    top = s.dispatch("probe.parent")
    assert top.ok
    report = show(s, top.run_id)
    kids = report["children"]
    assert [k["operation"] for k in kids] == ["probe.ok", "probe.nest", "  probe.ok"]
    child = show(s, kids[0]["run_id"])
    assert child["parent_run_id"] == top.run_id and child["caller"] == "probe"
    assert show(s, kids[2]["run_id"])["parent_run_id"] == kids[1]["run_id"]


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
    assert len(runs(s, since="1h")) == 3 and runs(s, since="2999-01-01") == []
    assert len(runs(s, limit=2)) == 2
    bad = s.dispatch("runs.list", since="yesterday")
    assert bad.errors[0].code == "INVALID_PARAMS" and "1h" in bad.errors[0].hint
    assert s.dispatch("runs.list", limit=0).errors[0].code == "INVALID_PARAMS"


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
    import os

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
    assert [w.code for w in res.warnings] == ["RUN_NOT_RECORDED"] and res.warnings[0].hint


def test_huge_report_is_capped(s):
    res = s.dispatch("probe.big")
    assert res.ok and len(res.report["blob"]) == 200_000  # the caller still gets it all
    result = show(s, res.run_id)["result"]
    assert result["report"]["truncated"] is True and result["status"] == "success"
    s.close()
    assert len(catalog_bytes(s)) < 200_000


def test_gc_removes_old_runs(s):
    a = s.dispatch("probe.ok")
    s.dispatch("probe.ok")
    with RunCatalog.for_tenant(s.context) as cat:
        cat.execute("UPDATE runs SET started_at = '2000-01-01T00:00:00.000+00:00' WHERE id = ?",
                    (a.run_id,))  # fmt: skip
    dry = s.dispatch("runs.gc", older_than="30d", dry_run=True)
    assert dry.ok and dry.report["would_remove"] == 1 and len(runs(s)) == 3
    done = s.dispatch("runs.gc", older_than="30d")
    assert done.report["removed"] == 1
    assert a.run_id not in {r["run_id"] for r in runs(s)}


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
