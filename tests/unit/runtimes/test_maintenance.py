"""Runtime maintenance (Task 16a): reset, check, test, fetch, remove and gc, the size column of
`runtimes list`, the recent runs of `runtimes show`, and runtime-name completion. Storage is
the fake one of `runtimes_helpers`, which records every operation."""

from __future__ import annotations

import dataclasses
import errno
import json
import logging
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    checkout_fixture,
    d_fixture,
    err,
    fake_storage,
    make_d_fixture,
    ok,
    storage_fixture,
)
from tests.unit.runtimes.test_manual import files_of
from tests.unit.runtimes.test_select import ensure, refused
from tests.unit.storage.storage_helpers import as_, fake_module

from debox.artifacts import MODULE as ARTIFACTS
from debox.artifacts import handlers as artifacts_handlers
from debox.cli.complete import candidates
from debox.cli.render import plain
from debox.contracts import Status
from debox.core import locks as core_locks
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params, describe
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Request
from debox.runs import MODULE as RUNS
from debox.runtimes import MODULE as RUNTIMES
from debox.runtimes import locks
from debox.runtimes.catalog import RuntimeCatalog
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.select import auto_name
from debox.session import NAMES, Session, operations
from debox.storage import MODULE as STORAGE
from debox.storage import wheels
from debox.tenants import service

STORE = "runtimes/store"
DEV = "runtimes/dev"
GC_NOTE = "debox storage gc"


def tenant():
    return resolve_tenant(debox_home(), "acme")


def row(name: str):
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        return cat.get(name)


def set_row(name: str, **changes) -> None:
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        cat.update(name, **changes)


def lock_folder(name: str):
    return locks.folder(tenant(), name)


def hold(name: str) -> locks.UseLock:
    """A call or an open cursor using runtime `name`."""
    return locks.for_use(lock_folder(name), wait_s=1)


def artifact(d, name: str, type_: str = "runtime") -> dict | None:
    got = d.dispatch("artifacts.get", type=type_, name=name)
    return got.report if got.ok else None


def ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


def failure(code: str, category: ErrorCategory = ErrorCategory.EXTERNAL) -> DeboxError:
    return DeboxError(category, code, f"storage says {code}", f"fix {code}")


# -- the brief's tests ----------------------------------------------------------------------


def test_reset_restarts_expiry(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db"], expires_after=1))
    storage.defs[DEV].built_at = ago(10)
    set_row("dev", status="expired", built_at=ago(10), expires_at=ago(9))
    dry = ok(d.dispatch("runtimes.reset", name="dev", dry_run=True))
    assert dry["dry_run"] is True and dry["would_delete"] == [".venv"]
    assert dry["features"] == ["db"] and row("dev").status == "expired"
    assert storage.last("storage.env_reset")["dry_run"] is True
    before = datetime.now(UTC).replace(microsecond=0)
    got = ok(d.dispatch("runtimes.reset", name="dev"))
    assert got["status"] == "ready" and got["deleted"] == [".venv"] and got["dry_run"] is False
    now = row("dev")
    assert now.status == "ready" and datetime.fromisoformat(now.built_at) >= before
    assert datetime.fromisoformat(now.expires_at) > datetime.now(UTC) + timedelta(hours=23)
    assert storage.ops()[-2:] == ["storage.env_reset", "storage.env_status"]
    assert storage.last("storage.env_reset") == {"scope": DEV, "dry_run": False}


def test_default_cannot_be_removed(make_d, storage):
    d = make_d()
    ok(d.dispatch("runtimes.create", name="default"))
    for dry in (False, True):
        e = err(d.dispatch("runtimes.remove", name="default", dry_run=dry), "DEFAULT_RESET_ONLY")
        assert "debox runtimes reset default" in e.hint
    assert "storage.trash" not in storage.ops() and row("default") is not None
    # refused before anything: default is never marked (REMOVING), so gc never removes it
    assert (row("default").status, row("default").last_error_code) == ("ready", None)
    # the config names the default runtime
    other = make_d(runtimes=RuntimesConfig(default="main"))
    ok(other.dispatch("runtimes.create", name="main"))
    err(other.dispatch("runtimes.remove", name="main"), "DEFAULT_RESET_ONLY")
    ok(other.dispatch("runtimes.remove", name="default"))


def test_gc_dry_run_lists_expired_auto_and_orphaned_pipeline_runtimes(d, storage):
    d.register(dataclasses.replace(fake_module("pipeline"), artifact_types=("pipeline",)))
    ok(as_(d, "pipeline", "artifacts.register", type="pipeline", name="kept"))
    for name in ("default", "old", "auto-1a2b", "auto-fresh", "pipeline-sales"):
        ok(d.dispatch("runtimes.create", name=name))
    for name in ("pipeline-kept", "pipeline-due", "dev"):
        ok(d.dispatch("runtimes.create", name=name))
    set_row("default", status="expired", expires_at=ago(1))  # rebuilt, never removed
    set_row("old", status="expired", expires_at=ago(2))
    set_row("dev", expires_at=ago(0.5))  # past it, not marked yet
    set_row("auto-1a2b", made_by="auto", last_used_at=ago(40))
    set_row("auto-fresh", made_by="auto", last_used_at=ago(1))
    set_row("pipeline-sales", made_by="pipeline", made_for="pipeline:sales")
    set_row("pipeline-kept", made_by="pipeline", made_for="pipeline:kept")
    set_row("pipeline-due", made_by="pipeline", made_for="pipeline:kept", expires_at=ago(1))
    storage.sizes = {"runtimes/old": 1000, "runtimes/auto-1a2b": 2000}
    storage.wheels = {
        "requests-2.32.3-py3-none-any.whl": (300, ("runtimes/old",), 40),
        "pyarrow-26.0.1-py3-none-any.whl": (500, ("runtimes/default", "runtimes/old"), 40),
    }
    res = d.dispatch("runtimes.gc", dry_run=True)
    got = ok(res)
    assert got["dry_run"] is True
    items = {(i["kind"], i["name"]): i for i in got["items"]}
    assert sorted(items) == [
        ("runtime", "auto-1a2b"),
        ("runtime", "dev"),
        ("runtime", "old"),
        ("runtime", "pipeline-sales"),
        ("wheel", "requests-2.32.3-py3-none-any.whl"),
    ]
    assert "expired" in items[("runtime", "old")]["reason"]
    assert "expired" in items[("runtime", "dev")]["reason"]
    assert "unused for 40 days" in items[("runtime", "auto-1a2b")]["reason"]
    assert "keep_unused_days 30" in items[("runtime", "auto-1a2b")]["reason"]
    assert "pipeline sales is gone" in items[("runtime", "pipeline-sales")]["reason"]
    wheel = items[("wheel", "requests-2.32.3-py3-none-any.whl")]
    assert wheel["reason"] == "no runtime uses it, fetched 40 days ago"
    assert items[("runtime", "old")]["bytes"] == 1000 and got["bytes"] == 1000 + 2000 + 300
    # the store's dry run counts the runtimes gc would remove as gone already
    gone = storage.last("storage.env_gc_store")
    assert gone["dry_run"] is True
    assert sorted(gone["gone"]) == [
        f"runtimes/{n}" for n in ("auto-1a2b", "dev", "old", "pipeline-sales")
    ]
    # nothing changed
    assert storage.trashed == [] and len(storage.wheels) == 2
    assert all(row(n) is not None for n in ("old", "auto-1a2b", "pipeline-sales"))
    assert artifact(d, "old") is not None
    assert json.loads(res.to_json())["report"]["items"] == got["items"]  # --json
    assert "reason" in plain(got)


def test_runtime_names_complete(storage, checkout):
    service.create(debox_home(), "acme")
    specs = (fake_storage(storage), RUNS, ARTIFACTS, RUNTIMES)
    with Session(tenant(), sweep=False, _modules=specs) as s:
        ok(s.dispatch("runtimes.create", name="erp"))
        ok(s.dispatch("runtimes.create", name="dev"))
        assert NAMES["runtime"]({}, "") == ["dev", "erp"]
        assert NAMES["runtime"]({"--tenant": "acme"}, "") == ["dev", "erp"]
        # every operation that takes a runtime's name completes it, and offers @last
        named = {
            o.name: f.complete
            for o in operations()
            if o.name.startswith("runtimes.")
            for f in describe(o.params_cls)
            if f.name == "name"
        }
        assert set(named) >= {"runtimes.reset", "runtimes.check", "runtimes.test"}
        assert set(named) >= {"runtimes.remove", "runtimes.show", "runtimes.install"}
        assert {op for op, kind in named.items() if kind != "runtime"} == {"runtimes.create"}
        for verb in ("reset", "check", "test", "remove", "show"):
            words = candidates(["runtimes", verb, ""], operations())
            assert {"dev", "erp", "@last"} <= set(words), verb
        # @last is the runtime last made or changed
        assert ok(s.dispatch("runtimes.check", name="@last"))["name"] == "dev"
        ok(s.dispatch("runtimes.reset", name="erp"))
        assert ok(s.dispatch("runtimes.remove", name="@last", dry_run=True))["name"] == "erp"
        ok(s.dispatch("runtimes.remove", name="erp"))
        assert NAMES["runtime"]({}, "") == ["dev"]


def test_list_shows_each_runtime_size_from_storage(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))
    ok(d.dispatch("runtimes.create", name="erp"))
    storage.sizes = {DEV: 1288490189, "runtimes/erp": 512}
    before = len(storage.calls)
    rows = {r["name"]: r for r in ok(d.dispatch("runtimes.list"))["runtimes"]}
    assert (rows["dev"]["size"], rows["dev"]["bytes"]) == ("1.2 GiB", 1288490189)
    assert (rows["erp"]["size"], rows["erp"]["bytes"]) == ("512 B", 512)
    # one storage.show --size per runtime: storage measures, the runtimes module never does
    shown = [c for c in storage.calls[before:] if c[0] == "storage.show"]
    assert [(c[2]["scope"], c[2]["size"]) for c in shown] == [(DEV, True), ("runtimes/erp", True)]
    assert {c[0] for c in storage.calls[before:]} == {"storage.show"}
    # a runtime storage can't measure says so, and the list goes on
    storage.fail["storage.show"] = failure("SCOPE_NOT_FOUND", ErrorCategory.NOT_FOUND)
    res = d.dispatch("runtimes.list")
    assert res.status is Status.SUCCESS
    assert {r["name"]: r["bytes"] for r in res.report["runtimes"]} == {"dev": None, "erp": None}
    assert [w.code for w in res.warnings] == ["SIZE_UNKNOWN", "SIZE_UNKNOWN"]
    assert "dev" in res.warnings[0].message and res.warnings[0].hint


@dataclass(frozen=True, kw_only=True)
class RanParams(Params):
    runtime: str | None = field(default=None, metadata={"help": "The runtime it ran in."})


class Ran(Handler):
    """A call that ran in a runtime: history keeps `runtime`, as the executor's calls do."""

    name = "probe.ran"
    module = "probe"
    params_cls = RanParams
    safety_tier = "S0"
    history_keys = ("runtime",)

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        return Outcome(report={"runtime": p.runtime} if p.runtime else {"done": True})


PROBE = ModuleSpec("probe", ModuleConfig, (Ran,))


def test_show_lists_recent_runs_of_that_runtime_only(storage, checkout):
    service.create(debox_home(), "acme")
    specs = (fake_storage(storage), RUNS, ARTIFACTS, RUNTIMES, PROBE)
    with Session(tenant(), sweep=False, _modules=specs) as s:
        ok(s.dispatch("runtimes.create", name="dev"))
        assert ok(s.dispatch("runtimes.show", name="dev"))["recent_runs"] == []
        mine = [s.dispatch("probe.ran", runtime="dev").run_id for _ in range(12)]
        s.dispatch("probe.ran", runtime="erp")
        s.dispatch("probe.ran", runtime="dev-x")
        s.dispatch("probe.ran")
        got = ok(s.dispatch("runtimes.show", name="dev"))
    recent = got["recent_runs"]
    assert [r["run_id"] for r in recent] == mine[::-1][:10]  # the last 10, newest first
    assert {r["operation"] for r in recent} == {"probe.ran"}
    assert {r["status"] for r in recent} == {"success"}
    assert all(r["started"] for r in recent)
    assert set(recent[0]) == {"run_id", "operation", "status", "started"}


def test_maintenance_goes_through_storage_only(d, storage, checkout, monkeypatch):
    """Like every runtimes operation, these change nothing themselves: storage does, as a
    child run of the runtimes module, and no process starts in main."""

    def no_process(*args, **kwargs):
        raise AssertionError("the runtimes module started a process")

    for name in ("Popen", "run"):
        monkeypatch.setattr(subprocess, name, no_process)
    ok(d.dispatch("runtimes.create", name="dev", features=["dataset"]))
    ok(d.dispatch("runtimes.create", name="old"))
    set_row("old", status="expired", expires_at=ago(1))
    home_before, checkout_before = files_of(debox_home()), files_of(checkout)
    start = len(storage.calls)
    ok(d.dispatch("runtimes.reset", name="dev", dry_run=True))
    ok(d.dispatch("runtimes.reset", name="dev"))
    ok(d.dispatch("runtimes.check", name="dev"))
    ok(d.dispatch("runtimes.test", name="dev", plugin="dataset"))
    ok(d.dispatch("runtimes.fetch", features=["db"]))
    ok(d.dispatch("runtimes.remove", name="dev", dry_run=True))
    ok(d.dispatch("runtimes.gc", dry_run=True))
    ok(d.dispatch("runtimes.remove", name="dev"))
    ok(d.dispatch("runtimes.gc"))
    assert [op for op, _, _ in storage.calls[start:]] == [
        "storage.env_reset",  # dry run
        "storage.env_reset",
        "storage.env_status",
        "storage.env_check",
        "storage.env_test",
        "storage.ensure_module_scope",  # fetch: the store is there already
        "storage.show",
        "storage.env_fetch",
        "storage.trash",  # remove --dry-run
        "storage.trash",  # gc --dry-run: what removing old frees
        "storage.env_gc_store",
        "storage.trash",  # remove dev
        "storage.trash",  # gc: old
        "storage.env_gc_store",
    ]
    assert {caller for _, caller, _ in storage.calls} == {"runtimes"}
    # beyond its catalog and the artifact registry, it only deleted its own lock folders
    home_after = files_of(debox_home())
    every = home_before.keys() | home_after.keys()
    changed = {k for k in every if home_before.get(k) != home_after.get(k)}
    catalogs, lock_folder = "tenants/acme/catalogs/", "tenants/acme/temp/runtimes/"
    own = (catalogs + "runtimes.sqlite", catalogs + "artifacts.sqlite")
    assert all(k.startswith(own) for k in changed if k not in home_before), sorted(changed)
    assert sorted(k for k in home_before if k not in home_after) == [
        lock_folder + "dev/change.lock",
        lock_folder + "old/change.lock",
    ]
    assert files_of(checkout) == checkout_before


# -- reset, check, test and fetch -----------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("runtimes.reset", {}),
        ("runtimes.check", {}),
        ("runtimes.test", {"plugin": "echo"}),
        ("runtimes.remove", {}),
        ("runtimes.remove", {"dry_run": True}),
    ],
)
def test_an_unknown_runtime_gets_close_names(d, storage, op, args):
    ok(d.dispatch("runtimes.create", name="dev"))
    before = storage.ops()
    e = err(d.dispatch(op, name="dve", **args), "RUNTIME_NOT_FOUND")
    assert "Did you mean dev?" in e.hint
    assert storage.ops() == before
    assert not lock_folder("dve").path.exists()  # a typo leaves no lock folder


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("runtimes.reset", {}),
        ("runtimes.check", {}),
        ("runtimes.remove", {}),
    ],
)
def test_a_runtime_named_before_a_name_was_reserved_is_invalid_name(d, storage, op, args):
    """A runtime made before Windows' list of device names grew (`com0`): its name is
    refused as any runtime name is (INVALID_NAME), never let through, and never an
    unexpected error; nothing is changed and no lock folder made."""
    ok(d.dispatch("runtimes.create", name="dev"))
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        cat.execute("UPDATE runtimes SET name = 'com0' WHERE name = 'dev'")
    before = storage.ops()
    e = err(d.dispatch(op, name="com0", **args), "INVALID_NAME")
    assert e.message == "'com0' can't name a runtime: it is a Windows device name"
    assert storage.ops() == before and row("com0") is not None
    assert not (tenant().temp / locks.FOLDER / "com0").exists()


def test_a_failed_reset_marks_the_runtime_as_a_change_does(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))
    storage.fail["storage.env_reset"] = failure("PACKAGES_UNAVAILABLE")  # refused: kept
    e = err(d.dispatch("runtimes.reset", name="dev"), "PACKAGES_UNAVAILABLE")
    assert "fix PACKAGES_UNAVAILABLE" in e.hint
    assert row("dev").status == "ready"
    storage.fail["storage.env_reset"] = failure("RESET_FAILED")  # half-deleted: broken
    err(d.dispatch("runtimes.reset", name="dev"), "RESET_FAILED")
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "RESET_FAILED")


def test_reset_waits_for_the_calls_using_the_runtime(make_d, storage):
    d = make_d(runtimes=RuntimesConfig(busy_wait_s=0.2))
    ok(d.dispatch("runtimes.create", name="dev"))
    with hold("dev"):
        e = err(d.dispatch("runtimes.reset", name="dev"), "RUNTIME_BUSY")
    assert "close its open cursors" in e.hint
    assert "storage.env_reset" not in storage.ops()
    ok(d.dispatch("runtimes.reset", name="dev"))


def test_check_runs_the_self_test_while_holding_the_runtime(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    held = []

    def look():  # a change could not start now: the check uses the runtime
        uses = list(lock_folder("dev").path.glob("use-*.lock"))
        held.extend(fh is None for fh in map(core_locks.try_lock, uses))

    storage.hooks["storage.env_check"] = look
    got = ok(d.dispatch("runtimes.check", name="dev"))
    assert got["name"] == "dev" and got["ok"] is True and got["debox"] == "0.1.0"
    assert held == [True]
    assert storage.last("storage.env_check") == {"scope": DEV}
    assert not list(lock_folder("dev").path.glob("use-*.lock"))  # released after
    # a stale runtime: a partial result, with what to do
    storage.stale[DEV] = {"source": {"was": "/old", "now": "/src/debox"}}
    res = d.dispatch("runtimes.check", name="dev")
    assert res.status is Status.PARTIAL and res.report["ok"] is False
    (w,) = res.warnings
    assert w.code == "CHECK_FAILED" and "debox runtimes reset dev" in w.hint
    # storage's failure carries storage's hint
    storage.fail["storage.env_check"] = failure("SELF_TEST_FAILED")
    e = err(d.dispatch("runtimes.check", name="dev"), "SELF_TEST_FAILED")
    assert "fix SELF_TEST_FAILED" in e.hint


def test_test_runs_a_plugins_tests_in_the_runtime(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    got = ok(d.dispatch("runtimes.test", name="dev", plugin="db"))
    assert got == {"name": "dev", "plugin": "db", "passed": True, "exit_code": 0}
    assert storage.last("storage.env_test") == {"scope": DEV, "plugin": "db"}
    storage.fail["storage.env_test"] = failure("TESTS_FAILED")
    e = err(d.dispatch("runtimes.test", name="dev", plugin="db"), "TESTS_FAILED")
    assert "fix TESTS_FAILED" in e.hint
    assert not list(lock_folder("dev").path.glob("use-*.lock"))


@pytest.mark.parametrize(
    ("op", "args"), [("runtimes.check", {}), ("runtimes.test", {"plugin": "db"})]
)
def test_check_and_test_of_a_runtime_removed_before_its_lock_say_it_is_gone(
    d, storage, monkeypatch, op, args
):
    """A remove between the row's read and the use lock: the row is read again under the
    lock, so the answer is RUNTIME_NOT_FOUND with close names, not storage's; and the lock
    folder the lock made again is deleted."""
    for name in ("dev", "devs"):
        ok(d.dispatch("runtimes.create", name=name))
    real = locks.for_use

    def removed_first(where, **kwargs):
        monkeypatch.setattr(locks, "for_use", real)
        ok(d.dispatch("runtimes.remove", name="dev"))
        assert not where.path.exists()
        return real(where, **kwargs)

    monkeypatch.setattr(locks, "for_use", removed_first)
    calls = len(storage.calls)
    e = err(d.dispatch(op, name="dev", **args), "RUNTIME_NOT_FOUND")
    assert "Did you mean devs?" in e.hint
    assert not [
        c for c in storage.calls[calls:] if c[0] in ("storage.env_check", "storage.env_test")
    ]
    assert not lock_folder("dev").path.exists()


def test_fetch_fills_the_store_ahead_of_time(d, storage):
    got = ok(d.dispatch("runtimes.fetch", features=["DB[oracle]"], kit=["fixedwidth"]))
    # the store is made first when there is none yet
    assert storage.ops() == [
        "storage.ensure_module_scope",
        "storage.show",
        "storage.create",
        "storage.env_fetch",
    ]
    fetch = storage.last("storage.env_fetch")
    assert fetch["store"] == STORE and fetch["runtime"] is None
    assert fetch["features"] == ["db[oracle]", "toolkit[fixedwidth]"] and fetch["packages"] == []
    assert got["features"] == ["db[oracle]", "toolkit[fixedwidth]"] and got["fetched"] == 2
    assert "runtimes gc" in got["note"]
    ok(d.dispatch("runtimes.fetch", package=["requests>=2.31"]))
    assert storage.last("storage.env_fetch")["packages"] == ["requests>=2.31"]
    before = storage.ops()
    e = err(d.dispatch("runtimes.fetch", features=["dtaset"]), "FEATURE_UNKNOWN")
    assert "dataset" in e.hint and storage.ops() == before


# -- remove ---------------------------------------------------------------------------------


def test_remove_trashes_the_runtime_and_says_storage_gc_frees_the_disk(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    aid = artifact(d, "dev")["id"]
    storage.sizes[DEV] = 3 * 1024 * 1024
    dry = ok(d.dispatch("runtimes.remove", name="dev", dry_run=True))
    assert dry["dry_run"] is True and dry["bytes"] == 3 * 1024 * 1024
    assert dry["artifact_id"] == aid and dry["test_logs"] == ["test-dev-echo.log"]
    assert GC_NOTE in dry["note"] and row("dev") is not None and storage.trashed == []
    assert storage.last("storage.trash") == {
        "scope": DEV,
        "path": None,
        "lake_table": False,
        "dry_run": True,
        "force": False,
    }
    got = ok(d.dispatch("runtimes.remove", name="dev"))
    assert got["name"] == "dev" and got["trash_id"] == "T1" and got["dry_run"] is False
    assert got["bytes"] == 3 * 1024 * 1024 and got["artifact_id"] == aid
    assert got["store_wheels"] == 2 and got["test_logs"] == ["test-dev-echo.log"]
    assert GC_NOTE in got["note"] and "3.0 MiB" in got["note"]
    assert GC_NOTE in plain(got)  # what the CLI prints
    # as its owner, through storage: the scope, then the artifact, then the row
    (trash,) = [c for c in storage.calls if c[0] == "storage.trash" and not c[2]["dry_run"]]
    assert trash[1] == "runtimes" and storage.trashed == [DEV]
    assert artifact(d, "dev") is None and row("dev") is None
    assert not lock_folder("dev").path.exists()
    err(d.dispatch("runtimes.remove", name="dev"), "RUNTIME_NOT_FOUND")


def test_a_busy_runtime_is_not_removed(make_d, storage):
    d = make_d(runtimes=RuntimesConfig(busy_wait_s=0.2))
    ok(d.dispatch("runtimes.create", name="dev"))
    use = hold("dev")
    try:
        e = err(d.dispatch("runtimes.remove", name="dev"), "RUNTIME_BUSY")
        assert "close its open cursors" in e.hint and "busy_wait_s" in e.hint
        assert use.held  # nothing was killed or taken from it
    finally:
        use.release()
    assert storage.trashed == [] and row("dev").status == "ready"
    assert artifact(d, "dev") is not None
    ok(d.dispatch("runtimes.remove", name="dev"))
    assert row("dev") is None


def test_a_remove_that_fails_part_way_can_be_run_again(d, storage, monkeypatch):
    ok(d.dispatch("runtimes.create", name="dev"))
    # storage refuses: nothing changed
    storage.fail["storage.trash"] = failure("RESOURCE_BUSY", ErrorCategory.RESOURCE)
    e = err(d.dispatch("runtimes.remove", name="dev"), "RESOURCE_BUSY")
    assert "fix RESOURCE_BUSY" in e.hint
    assert row("dev").status == "ready" and artifact(d, "dev") is not None
    del storage.fail["storage.trash"]
    # the scope went to the trash, then the artifact's removal failed: the row stays marked
    real_run = artifacts_handlers.Remove.run

    def refuse(self, cat, p, r):
        raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "busy", "try again")

    monkeypatch.setattr(artifacts_handlers.Remove, "run", refuse)
    e = err(d.dispatch("runtimes.remove", name="dev"), "CATALOG_BUSY")
    assert "debox runtimes remove dev" in e.hint
    assert storage.trashed == [DEV] and artifact(d, "dev") is not None
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "REMOVING")
    monkeypatch.setattr(artifacts_handlers.Remove, "run", real_run)
    # again: the scope is in the trash already, the rest goes
    got = ok(d.dispatch("runtimes.remove", name="dev"))
    assert got["trash_id"] is None and "already" in got["note"] and GC_NOTE in got["note"]
    assert artifact(d, "dev") is None and row("dev") is None


def test_a_trash_that_failed_unexpectedly_leaves_a_runtime_remove_finishes(d, storage):
    """A bug's error from storage.trash (UNEXPECTED_ERROR: an OSError after the scope moved)
    proves nothing was refused: the runtime stays marked (broken, REMOVING), so no call picks
    it, and the hint says to run the remove again, which finishes it."""
    ok(d.dispatch("runtimes.create", name="dev"))

    def moved_then_failed():
        del storage.scopes[DEV]
        storage.trashed.append(DEV)
        raise PermissionError(errno.EACCES, "store.toml is open")

    storage.hooks["storage.trash"] = moved_then_failed
    e = err(d.dispatch("runtimes.remove", name="dev"), "UNEXPECTED_ERROR")
    assert "debox runtimes remove dev" in e.hint
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "REMOVING")
    assert artifact(d, "dev") is not None
    del storage.hooks["storage.trash"]
    got = ok(d.dispatch("runtimes.remove", name="dev"))
    assert got["trash_id"] is None and "already" in got["note"]
    assert row("dev") is None and artifact(d, "dev") is None


def test_a_runtime_is_marked_before_its_trash_so_a_remove_that_stops_is_finished(
    d, storage, monkeypatch
):
    """The row is broken before its folder goes: a remove killed between the trash and the
    row's delete leaves a runtime no call picks, which the next remove finishes."""
    ok(d.dispatch("runtimes.create", name="dev"))
    seen = []
    storage.hooks["storage.trash"] = lambda: seen.append(
        (row("dev").status, row("dev").last_error_code)
    )
    real_delete = RuntimeCatalog.delete

    def locked(self, name):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(RuntimeCatalog, "delete", locked)
    err(d.dispatch("runtimes.remove", name="dev"), "UNEXPECTED_ERROR")  # a bug's own hint
    assert seen == [("broken", "REMOVING")]  # a process killed from here on leaves this
    assert storage.trashed == [DEV]
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "REMOVING")
    monkeypatch.setattr(RuntimeCatalog, "delete", real_delete)
    del storage.hooks["storage.trash"]
    got = ok(d.dispatch("runtimes.remove", name="dev"))
    assert "already" in got["note"] and row("dev") is None


def test_a_refused_remove_puts_the_runtime_back_as_it_was(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))
    set_row("dev", status="expired", expires_at=ago(1), last_error_code="RUNTIME_UNREAD")
    storage.fail["storage.trash"] = failure("SCOPE_BUSY", ErrorCategory.CONFLICT)
    err(d.dispatch("runtimes.remove", name="dev"), "SCOPE_BUSY")
    assert (row("dev").status, row("dev").last_error_code) == ("expired", "RUNTIME_UNREAD")
    assert storage.trashed == [] and artifact(d, "dev") is not None


def test_a_remove_interrupted_before_the_trash_marks_the_runtime_and_reraises(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))

    def ctrl_c():
        raise KeyboardInterrupt

    storage.hooks["storage.trash"] = ctrl_c
    with pytest.raises(KeyboardInterrupt):
        d.dispatch("runtimes.remove", name="dev")
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "REMOVING")
    del storage.hooks["storage.trash"]
    ok(d.dispatch("runtimes.remove", name="dev"))
    assert row("dev") is None


def stop_a_remove(d, storage, name: str, *, trashed: bool) -> None:
    """A remove of runtime `name` stopped by Ctrl-C, after its folder went to the trash or
    before: it leaves the row a killed remove leaves, broken with REMOVING."""
    scope = f"runtimes/{name}"

    def stopped():
        if trashed:
            del storage.scopes[scope]
            storage.defs.pop(scope, None)
            storage.trashed.append(scope)
        raise KeyboardInterrupt

    storage.hooks["storage.trash"] = stopped
    try:
        with pytest.raises(KeyboardInterrupt):
            d.dispatch("runtimes.remove", name=name)
    finally:
        del storage.hooks["storage.trash"]
    assert (row(name).status, row(name).last_error_code) == ("broken", "REMOVING")


def being_removed(e, name: str) -> None:
    assert (e.code, e.message) == (
        "RUNTIME_BEING_REMOVED",
        f"runtime {name} is being removed, or a remove of it stopped part-way",
    )
    assert f"wait for it; otherwise finish it: debox runtimes remove {name}" in e.hint
    assert (row(name).status, row(name).last_error_code) == ("broken", "REMOVING")


@pytest.mark.parametrize("trashed", [True, False], ids=["after-the-trash", "before-the-trash"])
def test_a_call_never_rebuilds_a_runtime_whose_remove_stopped(d, storage, trashed):
    """Neither the plan's runtime nor a pipeline's own is rebuilt: one whose remove stopped
    after the trash would fail (its folder is gone) and lose the marker, and one stopped
    before would quietly come back. Only remove (or gc) finishes it."""
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    stop_a_remove(d, storage, "dev", trashed=trashed)
    ensure(d, "db", runtime="pipe", made_for="pipeline:sales")
    stop_a_remove(d, storage, "pipe", trashed=trashed)
    calls = len(storage.calls)
    being_removed(refused(lambda: ensure(d, "db", runtime="dev"), "RUNTIME_BEING_REMOVED"), "dev")
    plan = {"runtime": "pipe", "made_for": "pipeline:sales"}
    being_removed(refused(lambda: ensure(d, "db", **plan), "RUNTIME_BEING_REMOVED"), "pipe")
    assert storage.calls[calls:] == []  # nothing was changed, nor looked at
    for name in ("dev", "pipe"):
        got = ok(d.dispatch("runtimes.remove", name=name))
        assert row(name) is None and ("already" in got["note"]) is trashed


def test_an_auto_runtime_whose_remove_stopped_is_refused_after_a_conflict(d, storage):
    ensure(d, "db[oracle]")

    def conflict():
        params = storage.calls[-1][2]
        if params["scope"] == "runtimes/default" and "db[postgres]" in params["features"]:
            raise DeboxError(
                ErrorCategory.CONFLICT, "ENV_CONFLICT", "db[postgres] clashes", "fix ENV_CONFLICT"
            )

    storage.hooks["storage.env_add"] = conflict
    name = ensure(d, "db[postgres]", "dataset").row.name
    assert name == auto_name({"db[postgres]", "dataset"})
    stop_a_remove(d, storage, name, trashed=True)
    e = refused(lambda: ensure(d, "db[postgres]", "dataset"), "RUNTIME_BEING_REMOVED")
    being_removed(e, name)
    assert storage.last("storage.env_add")["scope"] == "runtimes/default"  # tried first
    assert row("default").status == "ready"


def test_check_test_and_changes_by_hand_refuse_a_runtime_whose_remove_stopped(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    stop_a_remove(d, storage, "dev", trashed=False)
    calls = len(storage.calls)
    for op, params in [
        ("runtimes.check", {}),
        ("runtimes.test", {"plugin": "echo"}),
        ("runtimes.reset", {}),
        ("runtimes.reset", {"dry_run": True}),
        ("runtimes.install", {"features": ["dataset"]}),
        ("runtimes.uninstall", {"features": ["db"]}),
        ("runtimes.create", {}),
    ]:
        being_removed(err(d.dispatch(op, name="dev", **params), "RUNTIME_BEING_REMOVED"), "dev")
    assert storage.calls[calls:] == []  # storage was never asked
    ok(d.dispatch("runtimes.remove", name="dev"))
    assert row("dev") is None and storage.trashed == [DEV]


def test_the_remove_report_says_how_to_have_the_runtime_again(d, storage):
    """storage restore refuses a runtime's scope (SCOPE_OWNED: only the runtimes module
    writes there), so the report offers no restore command: it says how to make the runtime
    again, with its features, its expiry and its packages."""
    ok(d.dispatch("runtimes.create", name="dev", features=["db", "dataset"], expires_after=7))
    marked = "idna; python_version >= '3.12'"
    ok(d.dispatch("runtimes.install", name="dev", package=["requests>=2.31", marked]))
    got = ok(d.dispatch("runtimes.remove", name="dev"))
    assert "restore" not in got
    install = f'debox runtimes install dev --package "{marked}" --package "requests>=2.31"'
    assert (
        "debox runtimes create dev --features dataset --features db --expires-after 7; then "
        f"{install} (--expires-after 7: the days it was made with)"
    ) in got["note"]
    # each package one word in a shell: double quotes paste into cmd.exe and PowerShell too
    assert shlex.split(install)[4:] == ["--package", marked, "--package", "requests>=2.31"]
    ok(d.dispatch("runtimes.create", name="bare"))
    note = ok(d.dispatch("runtimes.remove", name="bare"))["note"]
    assert "debox runtimes create bare" in note and "install" not in note
    assert "--expires-after" not in note  # it had none
    # a row that keeps no build time: the days it had left, rounded up
    ok(d.dispatch("runtimes.create", name="left"))
    set_row("left", built_at=None, expires_at=ago(-2.5))
    note = ok(d.dispatch("runtimes.remove", name="left"))["note"]
    assert (
        "debox runtimes create left --expires-after 3 (--expires-after 3: the days it had "
        "left, rounded up)"
    ) in note
    ok(d.dispatch("runtimes.create", name="past"))  # none left: no expiry to give
    set_row("past", built_at=None, expires_at=ago(1))
    assert "--expires-after" not in ok(d.dispatch("runtimes.remove", name="past"))["note"]


def test_remove_leaves_a_lock_folder_someone_holds_and_says_why(d, storage, caplog):
    ok(d.dispatch("runtimes.create", name="dev"))
    held = []
    folder = lock_folder("dev").path
    # another process takes a use lock as the change ends (its row is gone; it will fail)
    storage.hooks["storage.trash"] = lambda: held.append(
        core_locks.try_lock(folder / "use-other.lock")
    )
    with caplog.at_level(logging.INFO, logger="debox.runtimes"):
        got = ok(d.dispatch("runtimes.remove", name="dev"))
    try:
        assert row("dev") is None and got["trash_id"]
        assert folder.is_dir() and (folder / "use-other.lock").exists()
        (said,) = [r for r in caplog.records if "lock folder" in r.getMessage()]
        assert "dev" in said.getMessage() and "use-other.lock" in said.getMessage()
        assert "use-other.lock" in got["note"] and "runtimes gc" in got["note"]
    finally:
        core_locks.unlock(held[0])
    # the next gc deletes it
    ok(d.dispatch("runtimes.gc"))
    assert not folder.exists()


# -- gc -------------------------------------------------------------------------------------


def test_gc_removes_through_remove_and_skips_a_busy_runtime(make_d, storage):
    d = make_d(runtimes=RuntimesConfig(busy_wait_s=0.2))
    for name in ("old", "auto-1a2b", "dev"):
        ok(d.dispatch("runtimes.create", name=name))
    set_row("old", status="expired", expires_at=ago(2))
    set_row("auto-1a2b", made_by="auto", last_used_at=ago(40))
    storage.sizes["runtimes/old"] = 1000
    storage.wheels = {"requests-2.32.3-py3-none-any.whl": (300, ("runtimes/old",), 40)}
    use = hold("auto-1a2b")
    try:
        res = d.dispatch("runtimes.gc")
        assert use.held
    finally:
        use.release()
    assert res.status is Status.PARTIAL
    got = res.report
    assert [(i["kind"], i["name"]) for i in got["items"]] == [
        ("runtime", "old"),
        ("wheel", "requests-2.32.3-py3-none-any.whl"),
    ]
    assert got["removed"] == 2 and got["bytes"] == 1300 and GC_NOTE in got["note"]
    (w,) = res.warnings
    assert w.code == "RUNTIME_BUSY" and "auto-1a2b" in w.message and "close" in w.hint
    assert storage.trashed == ["runtimes/old"] and row("old") is None
    assert artifact(d, "old") is None and storage.wheels == {}
    assert row("auto-1a2b") is not None and row("dev") is not None
    assert storage.last("storage.env_gc_store") == {"dry_run": False, "gone": [], "keep_days": 30}
    # once it is free, the next gc removes it
    got = ok(d.dispatch("runtimes.gc"))
    assert [i["name"] for i in got["items"]] == ["auto-1a2b"] and row("auto-1a2b") is None


def test_gc_keeps_a_runtime_used_after_it_looked(d, storage):
    """gc looks at each runtime again under its change lock: one a call used (or a reset
    rebuilt) since gc listed it stays."""
    for name in ("auto-a", "auto-b"):
        ok(d.dispatch("runtimes.create", name=name))
        set_row(name, made_by="auto", last_used_at=ago(40))
    storage.hooks["storage.trash"] = lambda: set_row("auto-b", last_used_at=ago(0))
    got = ok(d.dispatch("runtimes.gc"))
    assert [i["name"] for i in got["items"]] == ["auto-a"]
    assert row("auto-a") is None and row("auto-b") is not None
    assert storage.trashed == ["runtimes/auto-a"]


def test_gc_keeps_a_runtime_a_call_took_since_it_looked_without_waiting(make_d, storage):
    """A runtime a call took since gc listed it is kept as soon as gc holds its change lock,
    before it would wait for that call (busy_wait_s, then RUNTIME_BUSY)."""
    d = make_d(runtimes=RuntimesConfig(busy_wait_s=5))
    for name in ("auto-a", "auto-b"):
        ok(d.dispatch("runtimes.create", name=name))
        set_row(name, made_by="auto", last_used_at=ago(40))
    taken = []

    def a_call_takes_auto_b():
        taken.append(hold("auto-b"))
        set_row("auto-b", last_used_at=ago(0))

    storage.hooks["storage.trash"] = a_call_takes_auto_b
    start = time.monotonic()
    try:
        res = d.dispatch("runtimes.gc")
    finally:
        for use in taken:
            use.release()
    assert time.monotonic() - start < 2  # no wait for the call
    assert res.status is Status.SUCCESS and res.warnings == ()
    assert [i["name"] for i in res.report["items"]] == ["auto-a"] and row("auto-b") is not None


def test_gc_counts_a_runtime_removed_meanwhile_as_done(d, storage):
    """One that another process removed after gc listed it is gone, as gc wanted: no
    warning, and the result is no partial one."""
    for name in ("auto-a", "auto-b"):
        ok(d.dispatch("runtimes.create", name=name))
        set_row(name, made_by="auto", last_used_at=ago(40))

    def removed_meanwhile():
        with RuntimeCatalog.for_tenant(tenant()) as cat:
            cat.delete("auto-b")

    storage.hooks["storage.trash"] = removed_meanwhile
    res = d.dispatch("runtimes.gc")
    assert res.status is Status.SUCCESS and res.warnings == ()
    assert [i["name"] for i in res.report["items"]] == ["auto-a"]
    assert not lock_folder("auto-b").path.exists()


def test_gc_keeps_the_runtime_of_an_archived_pipeline(d, storage):
    """An archived pipeline can be restored, so its runtime stays: gc removes a pipeline's
    runtime only when artifacts.get finds no pipeline of that name at all."""
    d.register(dataclasses.replace(fake_module("pipeline"), artifact_types=("pipeline",)))
    aid = ok(as_(d, "pipeline", "artifacts.register", type="pipeline", name="old"))["id"]
    ok(as_(d, "pipeline", "artifacts.set_status", id=aid, status="archived"))
    ok(d.dispatch("runtimes.create", name="pipeline-old"))
    set_row("pipeline-old", made_by="pipeline", made_for="pipeline:old")
    assert ok(d.dispatch("runtimes.gc", dry_run=True))["items"] == []
    assert ok(d.dispatch("runtimes.gc"))["items"] == [] and row("pipeline-old") is not None


def test_gc_keeps_a_runtime_whose_pipeline_it_cannot_look_up_and_warns(d, storage, monkeypatch):
    ok(d.dispatch("runtimes.create", name="pipeline-sales"))
    set_row("pipeline-sales", made_by="pipeline", made_for="pipeline:sales")
    real_run = artifacts_handlers.Get.run

    def busy(self, cat, p, r):
        if p.type == "pipeline":
            raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "busy", "try again")
        return real_run(self, cat, p, r)

    monkeypatch.setattr(artifacts_handlers.Get, "run", busy)
    for dry in (True, False):
        res = d.dispatch("runtimes.gc", dry_run=dry)
        assert res.status is Status.PARTIAL and res.report["items"] == []
        (w,) = res.warnings
        assert w.code == "CATALOG_BUSY" and "pipeline-sales" in w.message
        assert "pipeline sales" in w.message and w.hint == "try again"
    assert row("pipeline-sales") is not None and storage.trashed == []


def test_gc_finishes_a_remove_that_stopped(d, storage):
    """A runtime a stopped remove left marked is one someone asked to remove: gc finishes it
    through remove, whether its folder went to the trash or not; the dry run lists it."""
    for name in ("dev", "half", "kept"):
        ok(d.dispatch("runtimes.create", name=name))
    storage.sizes["runtimes/half"] = 500
    stop_a_remove(d, storage, "dev", trashed=True)
    stop_a_remove(d, storage, "half", trashed=False)
    why = "a remove that did not finish"
    listed = [
        {"kind": "runtime", "name": "dev", "reason": why, "bytes": 0},
        {"kind": "runtime", "name": "half", "reason": why, "bytes": 500},
    ]
    dry = ok(d.dispatch("runtimes.gc", dry_run=True))
    assert [i for i in dry["items"] if i["kind"] == "runtime"] == listed
    assert row("dev").last_error_code == row("half").last_error_code == "REMOVING"
    got = ok(d.dispatch("runtimes.gc"))
    assert [i for i in got["items"] if i["kind"] == "runtime"] == listed
    assert row("dev") is None and row("half") is None and row("kept").status == "ready"
    assert storage.trashed == [DEV, "runtimes/half"]
    assert artifact(d, "dev") is None and artifact(d, "half") is None


def test_gc_removes_store_wheels_no_runtime_uses(d, storage):
    assert ok(d.dispatch("runtimes.gc")) == {
        "dry_run": False,
        "items": [],
        "kept": [],
        "bytes": 0,
        "removed": 0,
    }  # no runtime, no store: nothing to do
    ok(d.dispatch("runtimes.create", name="dev"))
    storage.wheels = {
        "pyarrow-26.0.1-py3-none-any.whl": (500, (DEV,), 40),
        "requests-2.32.3-py3-none-any.whl": (300, (), 40),  # fetched ahead, never used
    }
    dry = ok(d.dispatch("runtimes.gc", dry_run=True))
    assert dry["items"] == [
        {
            "kind": "wheel",
            "name": "requests-2.32.3-py3-none-any.whl",
            "reason": "no runtime uses it, fetched 40 days ago",
            "bytes": 300,
        }
    ]
    assert len(storage.wheels) == 2
    got = ok(d.dispatch("runtimes.gc"))
    assert got["removed"] == 1 and got["bytes"] == 300
    assert list(storage.wheels) == ["pyarrow-26.0.1-py3-none-any.whl"]
    assert "note" not in got  # no runtime went to the trash


def test_gc_keeps_the_wheels_fetched_within_keep_unused_days(make_d, storage):
    """A wheel no runtime uses stays until its last fetch is keep_unused_days old, so a fetch
    ahead of time, or the pytest wheels runtimes test fetched, survive a gc soon after."""
    d = make_d(runtimes=RuntimesConfig(keep_unused_days=7))
    ok(d.dispatch("runtimes.create", name="dev"))
    storage.wheels = {
        "pytest-8.3.4-py3-none-any.whl": (200, (), 2),  # runtimes test fetched it lately
        "requests-2.32.3-py3-none-any.whl": (300, (), 9),
    }
    dry = ok(d.dispatch("runtimes.gc", dry_run=True))
    assert storage.last("storage.env_gc_store")["keep_days"] == 7
    (item,) = dry["items"]
    assert item["name"] == "requests-2.32.3-py3-none-any.whl" and "9 days ago" in item["reason"]
    (kept,) = dry["kept"]
    assert (kept["kind"], kept["name"]) == ("wheel", "pytest-8.3.4-py3-none-any.whl")
    assert "2 days ago" in kept["reason"] and "kept 7 days" in kept["reason"]
    assert dry["bytes"] == 300 and "kept" in plain(dry)
    got = ok(d.dispatch("runtimes.gc"))
    assert got["removed"] == 1 and [k["name"] for k in got["kept"]] == [kept["name"]]
    assert list(storage.wheels) == ["pytest-8.3.4-py3-none-any.whl"]


def test_gc_deletes_the_lock_folders_of_runtimes_that_are_gone(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))
    ghost = lock_folder("ghost")
    with locks.for_change(ghost, wait_s=1):
        pass  # made, then let go: a runtime removed while its folder was held
    held = locks.for_change(lock_folder("busy"), wait_s=1)  # one being made right now
    try:
        ok(d.dispatch("runtimes.gc"))
        assert not ghost.path.exists() and lock_folder("busy").path.is_dir()
        assert lock_folder("dev").path.is_dir()  # a runtime that exists keeps its folder
    finally:
        held.release()


def as_runtimes(disp, op: str, **args) -> dict:
    """Storage operation `op`, called by the runtimes module."""
    return dict(ok(as_(disp, "runtimes", f"storage.{op}", **args)))


OLD_WHEEL, YOUNG_WHEEL = "old-1.0-py3-none-any.whl", "young-1.0-py3-none-any.whl"


def fill_the_real_store() -> None:
    """In real storage's folders: two wheels no runtime uses, one fetched 40 days ago (gc
    deletes it) and one today (gc keeps it), and an env_test log of runtime dev."""
    store = tenant().root / "files" / "runtimes" / "store"
    (store / "wheels").mkdir(parents=True, exist_ok=True)
    records = {}
    for name, days in ((OLD_WHEEL, 40), (YOUNG_WHEEL, 0)):
        (store / "wheels" / name).write_bytes(b"12345")
        at = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
        records[name] = wheels.StoreWheel("ab" * 32, 5, fetched_at=at)
    (store / wheels.STORE_TOML).write_text(wheels.store_text(records), encoding="utf-8")
    logs = tenant().temp / "envs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "test-dev-echo.log").write_text("1 failed", encoding="utf-8")


def shape(value):
    """A report's keys and value types, all the way down (a list: its first item's)."""
    if isinstance(value, Mapping):
        return {k: shape(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [shape(v) for v in value[:1]]
    return type(value).__name__


def test_the_fake_trash_and_store_gc_answer_like_the_real_ones(storage):
    """The fake storage's trash and env_gc_store reports have the real ones' keys and value
    types, down to the items of their lists (the wheels gc deletes and keeps, the test logs a
    trash clears), so a change to storage's reports breaks this test, not only the module in
    use."""
    service.create(debox_home(), "acme")
    storage.wheels = {OLD_WHEEL: (5, (), 40), YOUNG_WHEEL: (5, (), 0)}
    reports = []
    for spec in (STORAGE, fake_storage(storage)):
        with Dispatcher(tenant(), {}, NullRunStore()) as disp:
            disp.register(spec)
            disp.register(fake_module("runtimes"))

            as_runtimes(disp, "ensure_module_scope", module="runtimes")
            as_runtimes(disp, "create", scope=STORE, kind="store")
            as_runtimes(disp, "create", scope=DEV, kind="runtime")
            if spec is STORAGE:
                fill_the_real_store()
            reports.append(
                [
                    as_runtimes(disp, "trash", scope=DEV, dry_run=True),
                    as_runtimes(disp, "trash", scope=DEV),
                    as_runtimes(disp, "env_gc_store", dry_run=True, keep_days=30),
                    as_runtimes(disp, "env_gc_store", keep_days=30),
                ]
            )
    real = reports[0]
    assert real[0]["test_logs"] == ["test-dev-echo.log"]  # each list has an item to compare
    assert [w["wheel"] for w in real[2]["wheels"]] == [OLD_WHEEL]
    assert [w["wheel"] for w in real[2]["kept"]] == [YOUNG_WHEEL]
    for real_report, fake_report in zip(*reports, strict=True):
        assert shape(fake_report) == shape(real_report)


def test_the_remove_note_quotes_a_bracketed_feature(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db[oracle]"]))
    note = ok(d.dispatch("runtimes.remove", name="dev"))["note"]
    again = note.split("make it anew: ", 1)[1].split(";")[0]
    assert shlex.split(again)[-2:] == ["--features", "db[oracle]"]
