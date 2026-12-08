"""Choosing a runtime and making it ready (Task 15a): `select`, then `ensure_runtime`, which
adds what a call needs, creates `default` or an `auto-*` runtime, rebuilds what expired or
drifted, and hands the call a use lock. Every change goes through the fake storage."""

from __future__ import annotations

import dataclasses
import hashlib
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from tests.unit.cli.test_cli import cli_params
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    checkout_fixture,
    d_fixture,
    err,
    free,
    make_d_fixture,
    ok,
    storage_fixture,
)
from tests.unit.runtimes.test_locks import kill, start_holder

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch.planner import debox_version
from debox.runtimes import locks
from debox.runtimes.catalog import RuntimeCatalog, RuntimeRow
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.ensure import Foreseen, Ready, ensure_runtime, foresee
from debox.runtimes.select import Choice, auto_name, select

DEFAULT = "runtimes/default"
NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
PAST = "2026-01-31T00:00:00+00:00"


def rt(name: str, *features: str, **fields) -> RuntimeRow:
    base = {
        "status": "ready",
        "made_by": "manual",
        "debox_version": debox_version(),
        "created_at": "2026-12-01T00:00:00+00:00",
    }
    return RuntimeRow(name=name, scope=f"runtimes/{name}", features=features, **{**base, **fields})


def tenant():
    return resolve_tenant(debox_home(), "acme")


def row(name: str) -> RuntimeRow | None:
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        return cat.get(name)


def update(name: str, **changes) -> None:
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        cat.update(name, **changes)


def ensure(d, *features: str, hold: bool = False, **plan) -> Ready:
    """Make a runtime ready for a call that needs `features`, as the executor does; the use
    lock is released at once unless `hold` (the call is still running)."""
    ready = ensure_runtime(d._context_for("runtimes"), features, **plan)
    if not hold:
        ready.lock.release()
    return ready


def refused(call, code: str) -> DeboxError:
    with pytest.raises(DeboxError) as caught:
        call()
    assert caught.value.code == code and caught.value.hint, caught.value
    return caught.value


def progress(capsys) -> list[str]:
    return capsys.readouterr().err.splitlines()


def adds(storage) -> list[tuple[str, list[str]]]:
    return [(c["scope"], c["features"]) for op, _, c in storage.calls if op == "storage.env_add"]


def command(hint: str, before: str) -> tuple[str, dict]:
    """The debox command at the end of `hint` (after `before`), read by the real CLI parser:
    the operation and its params, ready to dispatch."""
    words = shlex.split(hint.rsplit(before, 1)[1])
    assert words[0] == "debox"
    op, p = cli_params(*words[1:])
    return op, {f.name: getattr(p, f.name) for f in dataclasses.fields(p)}


# -- select -------------------------------------------------------------------------------------


def test_select_prefers_default_then_fewest_then_recent():
    def pick(features, rows, default="default"):
        return select(frozenset(features), rows, default=default, now=NOW)

    rows = [rt("default", "dataset", "db[oracle]"), rt("erp", "db"), rt("big", "dataset", "db")]
    assert pick({"db"}, rows) == Choice("default", (), False)  # default, though it holds more
    # default lacks it: the runtime with the fewest extra features (db[oracle] has one extra)
    rows = [rt("default"), rt("erp", "db[oracle]"), rt("big", "dataset", "db", "echo")]
    assert pick({"db"}, rows) == Choice("erp", (), False)
    # as few: the most recently used, one never used last
    rows = [
        rt("a", "db", last_used_at="2026-12-01T00:00:00+00:00"),
        rt("b", "db", last_used_at="2026-12-05T00:00:00+00:00"),
        rt("c", "db"),
    ]
    assert pick({"db"}, rows) == Choice("b", (), False)
    # none has it: install what default lacks, creating default when there is none
    rows = [rt("default", "db"), rt("erp", "dataset")]
    assert pick({"db[oracle]", "echo"}, rows) == Choice("default", ("db[oracle]", "echo"), False)
    assert pick({"db[oracle]"}, [rt("erp", "dataset")]) == Choice("default", ("db[oracle]",), True)
    assert pick({"db"}, [], default="main") == Choice("main", ("db",), True)
    # a feature's extras: db[oracle] has db; db[oracle,postgres] needs both extras
    assert pick({"db"}, [rt("x", "db[oracle]")]) == Choice("x", (), False)
    rows = [rt("default", "db[oracle]")]
    assert pick({"DB[oracle,postgres,run]"}, rows) == Choice("default", ("db[postgres]",), False)
    # nothing needed but debox: any ready runtime does
    assert pick(set(), [rt("erp", "dataset")]) == Choice("erp", (), False)


def test_select_skips_expired_stale_and_pipeline_runtimes():
    rows = [
        rt("default", "dataset", expires_at=PAST),  # past its expiry: rebuilt, not chosen
        rt("old", "dataset", debox_version="0.0.0-old"),  # built for another debox
        rt("pipeline-sales", "dataset", made_by="pipeline"),  # its pipeline's alone
        rt("gone", "dataset", status="expired"),
        rt("half", "dataset", status="broken"),
        rt("busy", "dataset", status="building"),
    ]
    assert select(frozenset({"dataset"}), rows, default="default", now=NOW) == Choice(
        "default", (), False
    )
    assert select(frozenset({"dataset"}), rows[1:], default="default", now=NOW) == Choice(
        "default", ("dataset",), True
    )
    later = rt("later", "dataset", expires_at="2027-01-01T00:00:00+00:00")
    assert select(frozenset({"dataset"}), [*rows, later], default="default", now=NOW) == Choice(
        "later", (), False
    )


# -- ensure -------------------------------------------------------------------------------------


def test_missing_features_added_to_default(d, storage, capsys):
    ready = ensure(d, "db[oracle]")
    assert ready.row.name == "default" and ready.row.status == "ready"
    assert ready.installed == ("db[oracle]",) and ready.row.made_by == "auto"
    # made with debox alone, then what the call needs added
    assert adds(storage) == [(DEFAULT, []), (DEFAULT, ["db[oracle]"])]
    assert progress(capsys) == [
        "runtime default: creating it with debox only (first runtime call)",
        "runtime default: installing db[oracle] (first use)",
    ]
    assert ok(d.dispatch("artifacts.get", type="runtime", name="default"))["module"] == "runtimes"
    # what it lacks is added; what it has is not installed again
    ready = ensure(d, "DB", "dataset")
    assert ready.installed == ("dataset",) and adds(storage)[-1] == (DEFAULT, ["dataset"])
    assert progress(capsys) == ["runtime default: installing dataset (first use)"]
    calls = len(storage.calls)
    ready = ensure(d, "dataset", "db[oracle]")
    assert ready.installed == () and progress(capsys) == []
    assert storage.ops()[calls:] == ["storage.env_status"]  # only looked at
    assert row("default").features == ("dataset", "db[oracle]")
    assert row("default").last_used_at is not None
    free("default")  # nothing is left holding it


def test_conflict_creates_auto_runtime_named_by_hash(d, storage, capsys):
    ensure(d, "db[oracle]")
    progress(capsys)

    def conflict():
        params = storage.calls[-1][2]
        if params["scope"] == DEFAULT and "db[postgres]" in params["features"]:
            raise DeboxError(
                ErrorCategory.CONFLICT, "ENV_CONFLICT", "db[postgres] clashes", "fix ENV_CONFLICT"
            )

    storage.hooks["storage.env_add"] = conflict
    ready = ensure(d, "db[postgres]", "dataset")
    name = "auto-" + hashlib.sha256(b"dataset\ndb[postgres]").hexdigest()[:8]
    assert auto_name({"db[postgres]", "dataset"}) == name == ready.row.name
    r = row(name)
    assert (r.made_by, r.status, r.features) == ("auto", "ready", ("dataset", "db[postgres]"))
    assert ready.installed == ("dataset", "db[postgres]")
    assert progress(capsys) == [
        "runtime default: installing dataset, db[postgres] (first use)",  # tried first
        f"runtime {name}: creating it for dataset, db[postgres], which runtime default can't "
        "take (ENV_CONFLICT)",
    ]
    # made with exactly these features, in one build
    made = [a for a in adds(storage) if a[0] == f"runtimes/{name}"]
    assert made == [(f"runtimes/{name}", ["dataset", "db[postgres]"])]
    # default refused before it changed anything: still ready, as it was
    r = row("default")
    assert (r.status, r.features, r.last_error_code) == ("ready", ("db[oracle]",), "ENV_CONFLICT")
    # the next call that needs them finds the auto runtime
    calls = len(storage.calls)
    assert ensure(d, "dataset", "db[postgres]").row.name == name
    assert "storage.env_add" not in storage.ops()[calls:]
    free("default")
    free(name)


def test_a_clash_inside_an_auto_runtime_is_tried_again_not_rebuilt(d, storage, capsys):
    """Features that clash with default and with each other: their auto runtime is kept
    broken, never built. The next such call tries the same install again (one env_add),
    with no rebuild that would leave it ready and empty."""
    ensure(d, "db[oracle]")

    def conflict():
        if "db[postgres]" in storage.calls[-1][2]["features"]:
            raise DeboxError(ErrorCategory.CONFLICT, "ENV_CONFLICT", "clash", "fix ENV_CONFLICT")

    storage.hooks["storage.env_add"] = conflict
    refused(lambda: ensure(d, "db[postgres]", "dataset"), "ENV_CONFLICT")
    name = auto_name({"db[postgres]", "dataset"})
    r = row(name)
    assert (r.status, r.last_error_code, r.built_at, r.features) == (
        "broken",
        "ENV_CONFLICT",
        None,
        (),
    )
    progress(capsys)
    calls = len(storage.calls)
    refused(lambda: ensure(d, "db[postgres]", "dataset"), "ENV_CONFLICT")
    assert "storage.env_reset" not in storage.ops()[calls:]
    assert [a for a in adds(storage)[-2:]] == [
        (DEFAULT, ["dataset", "db[postgres]"]),
        (f"runtimes/{name}", ["dataset", "db[postgres]"]),
    ]
    assert progress(capsys) == [
        "runtime default: installing dataset, db[postgres] (first use)",
        f"runtime {name}: installing dataset, db[postgres] (first use)",
    ]
    r = row(name)
    assert (r.status, r.last_error_code, r.features) == ("broken", "ENV_CONFLICT", ())


def test_a_refused_first_build_is_built_again_before_use(d, storage, capsys):
    """default's first build refused before it changed anything (the store was empty while
    offline): the next call builds it (env_add), not a rebuild, and only then uses it."""
    storage.fail["storage.env_add"] = DeboxError(
        ErrorCategory.EXTERNAL, "PACKAGES_UNAVAILABLE", "offline", "debox runtimes fetch"
    )
    refused(lambda: ensure(d), "PACKAGES_UNAVAILABLE")
    assert (row("default").status, row("default").built_at) == ("broken", None)
    del storage.fail["storage.env_add"]
    progress(capsys)
    ready = ensure(d)
    assert progress(capsys) == [
        "runtime default: building it, as its first build was refused (PACKAGES_UNAVAILABLE)"
    ]
    assert adds(storage)[-1] == (DEFAULT, []) and "storage.env_reset" not in storage.ops()
    assert (ready.row.status, row("default").status) == ("ready", "ready")


def test_packages_unavailable_fails_without_new_runtime(d, storage):
    ensure(d)
    storage.fail["storage.env_add"] = DeboxError(
        ErrorCategory.EXTERNAL,
        "PACKAGES_UNAVAILABLE",
        "db[oracle] could not be found",
        "Fill the store while online: debox runtimes fetch db[oracle]",
    )
    e = refused(lambda: ensure(d, "db[oracle]"), "PACKAGES_UNAVAILABLE")
    assert "debox runtimes fetch" in e.hint  # storage's own fix
    assert [s for s in storage.scopes if s.startswith("runtimes/auto-")] == []
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        assert [r.name for r in cat.all()] == ["default"]
    assert row("default").status == "ready"  # refused before anything changed
    free("default")


def test_auto_install_off_feature_missing_hint(make_d, storage):
    d = make_d(runtimes=RuntimesConfig(auto_install=False))
    # auto_create is on: the first call makes default, with debox alone, and installs nothing
    e = refused(lambda: ensure(d, "db[oracle]", "dataset"), "FEATURE_MISSING")
    assert "auto_install" in e.hint
    r = row("default")
    assert (r.status, r.features) == ("ready", ()) and adds(storage) == [(DEFAULT, [])]
    op, params = command(e.hint, ": ")
    assert op == "runtimes.install" and params["name"] == "default"
    assert params["features"] == ("dataset", "db[oracle]")
    ok(d.dispatch(op, **params))  # the hint's own command makes the call work: default exists
    assert ensure(d, "db[oracle]", "dataset").installed == ()
    calls = len(storage.calls)
    e = refused(lambda: ensure(d, "echo"), "FEATURE_MISSING")  # nor into one that exists
    assert [op for op in storage.ops()[calls:] if op != "storage.env_status"] == []
    assert command(e.hint, ": ")[1]["features"] == ("echo",)

    # with auto_create off, a runtime that does not exist is not made
    d = make_d(runtimes=RuntimesConfig(auto_create=False, default="main"))
    e = refused(lambda: ensure(d, "db", "echo"), "FEATURE_MISSING")
    assert "auto_create" in e.hint and row("main") is None
    op, params = command(e.hint, ": ")
    assert op == "runtimes.create" and params["name"] == "main"
    assert params["features"] == ("db", "echo")
    ok(d.dispatch(op, **params))
    assert ensure(d, "db", "echo").row.name == "main"

    # a pipeline's own runtime is made and filled on its run, whatever the flags say
    d = make_d(runtimes=RuntimesConfig(auto_create=False, auto_install=False, default="main"))
    plan = {"runtime": "pipeline-sales", "made_for": "pipeline:sales"}
    ready = ensure(d, "dataset", **plan)
    assert (ready.row.made_by, ready.installed) == ("pipeline", ("dataset",))
    assert ensure(d, "dataset", "db", **plan).installed == ("db",)  # a revision needs more

    # nor is an auto runtime, when the features can't share default
    def conflict():
        if storage.calls[-1][2]["scope"] == "runtimes/main":
            raise DeboxError(ErrorCategory.CONFLICT, "ENV_CONFLICT", "clash", "fix")

    storage.hooks["storage.env_add"] = conflict
    d = make_d(runtimes=RuntimesConfig(auto_create=False, default="main"))
    e = refused(lambda: ensure(d, "db[postgres]"), "FEATURE_MISSING")  # no runtime has it
    assert "ENV_CONFLICT" in e.message
    op, params = command(e.hint, ": ")
    assert op == "runtimes.create" and params["name"] == auto_name({"db[postgres]"})
    assert params["features"] == ("db[postgres]",)


def test_expired_default_rebuilt_with_progress(d, storage, capsys):
    ensure(d, "db")
    # built long ago, to expire 30 days later
    storage.defs[DEFAULT].expires_after_days = 30
    storage.defs[DEFAULT].built_at = "2026-01-01T00:00:00+00:00"
    update("default", built_at="2026-01-01T00:00:00+00:00", expires_at=PAST)
    progress(capsys)
    ready = ensure(d, "db")
    assert progress(capsys) == ["runtime default: rebuilding it, as it expired on 2026-01-31"]
    assert storage.last("storage.env_reset") == {"scope": DEFAULT, "dry_run": False}
    r = row("default")
    assert (r.status, ready.row.name) == ("ready", "default")
    assert datetime.fromisoformat(r.expires_at) > datetime.now(UTC) + timedelta(days=29)

    # another runtime past its expiry is never chosen: marked expired, as if it didn't exist
    ok(d.dispatch("runtimes.create", name="erp", features=["dataset"]))
    update("erp", expires_at=PAST)
    assert ensure(d, "dataset").row.name == "default"
    assert row("erp").status == "expired"
    assert [c["scope"] for op, _, c in storage.calls if op == "storage.env_reset"] == [DEFAULT]


def test_a_runtime_rebuilt_meanwhile_is_not_marked_expired(d):
    """A call marks a ready runtime past its expiry `expired` only as it saw it: one that
    another process rebuilt meanwhile (a new expiry) stays ready."""
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        cat.add(rt("erp", "dataset", expires_at="2027-06-01T00:00:00+00:00"))  # rebuilt
        cat.mark_expired("erp", PAST)  # the expiry the call saw before the rebuild
        assert cat.get("erp").status == "ready"
        cat.mark_expired("erp", "2027-06-01T00:00:00+00:00")
        assert cat.get("erp").status == "expired"


def test_dedicated_runtime_created_with_plan_features_only(d, storage, capsys):
    ensure(d, "db")
    progress(capsys)
    plan = {"runtime": "pipeline-sales", "made_for": "pipeline:sales"}
    ready = ensure(d, "db", "dataset", **plan)
    r = row("pipeline-sales")
    assert (ready.row.name, r.made_by, r.made_for) == (
        "pipeline-sales",
        "pipeline",
        "pipeline:sales",
    )
    assert r.features == ("dataset", "db") and row("default").features == ("db",)
    assert ready.installed == ("dataset", "db")
    assert progress(capsys) == ["runtime pipeline-sales: creating it for pipeline:sales"]
    made = [a for a in adds(storage) if a[0] == "runtimes/pipeline-sales"]
    assert made == [("runtimes/pipeline-sales", ["dataset", "db"])]  # one build, its features
    # selection never uses it: a call that needs dataset gets it in default
    assert ensure(d, "dataset").row.name == "default"
    # a revision that needs one more feature adds it
    ensure(d, "db", "dataset", "echo", **plan)
    assert adds(storage)[-1] == ("runtimes/pipeline-sales", ["echo"])

    # a runtime named without made_for must already have every feature
    ok(d.dispatch("runtimes.create", name="erp", features=["db"]))
    assert ensure(d, "db", runtime="erp").row.name == "erp"
    calls = len(storage.calls)
    e = refused(lambda: ensure(d, "db", "dataset", runtime="erp"), "FEATURE_MISSING")
    assert [op for op in storage.ops()[calls:] if op != "storage.env_status"] == []
    op, params = command(e.hint, ": ")
    assert (op, params["name"], params["features"]) == ("runtimes.install", "erp", ("dataset",))
    e = refused(lambda: ensure(d, "db", runtime="erq"), "RUNTIME_NOT_FOUND")
    assert "Did you mean erp?" in e.hint
    assert not locks.folder(tenant(), "erq").path.exists()  # a typo leaves no lock folder
    refused(lambda: ensure(d, "db", runtime="Bad Name"), "INVALID_NAME")


def test_concurrent_first_calls_build_default_once(make_d, storage):
    """Two sessions make their first runtime call at the same moment: default is built once,
    the second waits for the build, then runs in it too (Review Focus 1)."""
    sessions = [make_d(), make_d()]

    def slow():
        time.sleep(0.3)  # a build takes a while: the other call arrives meanwhile

    storage.hooks["storage.env_add"] = slow

    def both(*features: str) -> list[Ready]:
        start = threading.Barrier(2)

        def call(disp):
            start.wait()
            return ensure_runtime(disp._context_for("runtimes"), features)

        with ThreadPoolExecutor(2) as pool:
            got = [f.result(timeout=60) for f in [pool.submit(call, s) for s in sessions]]
        assert [g.row.name for g in got] == ["default", "default"]
        assert all(g.lock.held for g in got)  # both calls run in it at once
        for g in got:
            g.lock.release()
        return got

    both()
    assert adds(storage) == [(DEFAULT, [])]  # one env_add
    creates = [c["scope"] for op, _, c in storage.calls if op == "storage.create"]
    assert creates.count(DEFAULT) == 1
    got = both("db")  # both need what default lacks: installed once
    assert adds(storage) == [(DEFAULT, []), (DEFAULT, ["db"])]
    assert sorted(g.installed for g in got) == [(), ("db",)]
    assert row("default").status == "ready"


def test_calls_with_no_drift_look_at_the_runtime_side_by_side(make_d, storage):
    """The drift check runs before the change lock, so calls that find nothing to change
    never queue on it just to look: both are inside env_status at once here, and neither
    looks again under the lock (the Task 15a review, carry 10)."""
    sessions = [make_d(), make_d()]
    ensure(sessions[0], "db")  # default exists with db: nothing left to change
    calls = len(storage.calls)
    inside = threading.Barrier(2, timeout=5)  # broken unless both look at the same time
    storage.hooks["storage.env_status"] = inside.wait
    start = threading.Barrier(2)

    def call(disp):
        start.wait()
        return ensure(disp, "db")

    with ThreadPoolExecutor(2) as pool:
        got = [f.result(timeout=60) for f in [pool.submit(call, s) for s in sessions]]
    assert [g.row.name for g in got] == ["default", "default"]
    assert storage.ops()[calls:] == ["storage.env_status", "storage.env_status"]


def test_drift_found_before_the_lock_is_looked_at_again_under_it(d, storage, capsys):
    """A look before the lock that finds drift is only a hint: under the lock the runtime
    is looked at again (another call may have synced it meanwhile), then synced."""
    ensure(d, "db")
    storage.stale[DEFAULT] = {"plugins/db/pyproject.toml": {"runtime": "a" * 12, "main": "b" * 12}}
    progress(capsys)
    calls = len(storage.calls)
    ensure(d, "db")
    assert storage.ops()[calls:] == [
        "storage.env_status",  # before the lock: drift
        "storage.env_status",  # under it: still there
        "storage.env_sync",
        "storage.env_status",  # read back into the row after the change
    ]
    assert progress(capsys) == ["runtime default: syncing it, as plugins/db/pyproject.toml changed"]


def test_interrupted_build_recovered(make_d, storage, capsys):
    """A change stopped by a crash leaves its row building with nobody holding the lock: the
    next call rebuilds it, and never waits on it forever (Review Focus 2)."""
    d = make_d(runtimes=RuntimesConfig(busy_wait_s=0.3))
    ensure(d, "db")
    update("default", status="building")  # what a process killed mid-install leaves
    progress(capsys)
    ready = ensure(d, "db")
    assert progress(capsys) == [
        "runtime default: rebuilding it, as an earlier change of it was interrupted"
    ]
    assert storage.last("storage.env_reset") == {"scope": DEFAULT, "dry_run": False}
    r = row("default")
    assert (r.status, r.last_error_code, ready.row.status) == ("ready", None, "ready")

    # a build still running (its builder holds the lock) is waited for, never taken over
    update("default", status="building")
    calls = len(storage.calls)
    with locks.for_change(locks.folder(tenant(), "default"), wait_s=1):
        e = refused(lambda: ensure(d, "db"), "RUNTIME_BUSY")
    assert "being changed" in e.message and storage.calls[calls:] == []
    assert row("default").status == "building"
    ensure(d, "db")
    assert row("default").status == "ready"

    # a change that failed leaves it broken: the next call rebuilds it first
    storage.fail["storage.env_add"] = DeboxError(ErrorCategory.EXTERNAL, "UV_FAILED", "m", "h")
    refused(lambda: ensure(d, "dataset"), "UV_FAILED")
    assert (row("default").status, row("default").last_error_code) == ("broken", "UV_FAILED")
    del storage.fail["storage.env_add"]
    progress(capsys)
    ensure(d, "dataset")
    assert progress(capsys) == [
        "runtime default: rebuilding it, as its last change failed (UV_FAILED)",
        "runtime default: installing dataset (first use)",
    ]
    assert row("default").status == "ready"


def test_busy_runtime_change_times_out(make_d, storage, capsys):
    d = make_d(runtimes=RuntimesConfig(busy_wait_s=0.3, default="dev"))
    ok(d.dispatch("runtimes.create", name="dev"))
    call = ensure(d, hold=True)  # a call (or an open cursor) runs in dev, the default
    assert call.row.name == "dev"
    calls = len(storage.calls)
    start = time.monotonic()
    e = err(d.dispatch("runtimes.install", name="dev", features=["db"]), "RUNTIME_BUSY")
    assert 0.3 <= time.monotonic() - start < 10  # it waited busy_wait_s, not forever
    assert "in use (1 call or open cursor)" in e.message
    assert "a notebook or another debox command using runtime dev" in e.hint
    assert progress(capsys) == [
        "runtime dev: waiting for 1 call or open cursor using it to end (up to 0.3 s)"
    ]
    err(d.dispatch("runtimes.uninstall", name="dev", features=["db"]), "RUNTIME_BUSY")
    # another call that needs what dev lacks waits the same way: never installed under a call
    refused(lambda: ensure(d, "db"), "RUNTIME_BUSY")
    assert [op for op in storage.ops()[calls:] if op != "storage.env_status"] == []
    r = row("dev")
    assert (r.status, r.last_error_code, r.features) == ("ready", None, ())
    # calls that need nothing new still share it
    ensure(d)
    call.lock.release()
    got = ok(d.dispatch("runtimes.install", name="dev", features=["db"]))
    assert got["features"] == ["db"]


def test_waits_are_said_before_the_change(make_d, storage, capsys):
    d = make_d(runtimes=RuntimesConfig(busy_wait_s=10))
    call = ensure(d, hold=True)  # a call runs in default
    progress(capsys)
    threading.Timer(0.3, call.lock.release).start()  # ...and ends a moment later
    ensure(d, "db")
    assert progress(capsys) == [
        "runtime default: waiting for 1 call or open cursor using it to end (up to 10 s)",
        "runtime default: installing db (first use)",  # said once it can install
    ]
    gate = locks.for_change(locks.folder(tenant(), "default"), wait_s=1)  # another command
    threading.Timer(0.3, gate.release).start()
    ensure(d, "dataset")
    assert progress(capsys) == [
        "runtime default: waiting for another command changing it (up to 10 s)",
        "runtime default: installing dataset (first use)",
    ]
    use = locks.for_use(locks.folder(tenant(), "default"), wait_s=1)
    update("default", status="broken", last_error_code="UV_FAILED")
    threading.Timer(0.3, use.release).start()
    ensure(d, "dataset")
    assert progress(capsys) == [
        "runtime default: waiting for 1 call or open cursor using it to end (up to 10 s)",
        "runtime default: rebuilding it, as its last change failed (UV_FAILED)",
    ]


def test_a_killed_builder_is_recovered(make_d, storage, capsys, tmp_path):
    """A process killed while it changed default (its row still building): once the OS has
    freed its lock, the next call takes over without waiting out busy_wait_s and rebuilds it
    (Review Focus 2)."""
    d = make_d(runtimes=RuntimesConfig(busy_wait_s=10))
    ensure(d, "db")
    where = locks.folder(tenant(), "default")
    builder = start_holder(where, "change", tmp_path / "ready")
    update("default", status="building")  # what it was doing when it was killed
    kill(builder)
    # Windows frees a dead process's lock after a delay that grows with the machine's load;
    # wait for that (as test_a_killed_holder_frees_the_runtime does), so the call below
    # meets a free lock and a row still building.
    locks.for_change(where, wait_s=5).release()
    progress(capsys)
    start = time.monotonic()
    ready = ensure(d, "db")
    assert time.monotonic() - start < 5  # it did not wait out busy_wait_s
    assert progress(capsys) == [
        "runtime default: rebuilding it, as an earlier change of it was interrupted"
    ]
    assert (ready.row.status, ready.row.name) == ("ready", "default")


def test_plugin_pyproject_change_triggers_sync(d, storage, capsys):
    ensure(d, "db")
    storage.stale[DEFAULT] = {"plugins/db/pyproject.toml": {"runtime": "a" * 12, "main": "b" * 12}}
    progress(capsys)
    ensure(d, "db")
    assert progress(capsys) == ["runtime default: syncing it, as plugins/db/pyproject.toml changed"]
    assert storage.last("storage.env_sync") == {"scope": DEFAULT}
    # built for another debox version: synced too
    update("default", debox_version="0.0.0-old")
    ensure(d, "db")
    assert progress(capsys) == [
        "runtime default: syncing it, as it was built for debox 0.0.0-old "
        f"(main: {debox_version()})"
    ]
    assert row("default").debox_version == debox_version()
    # built from another checkout: rebuilt from runtime.toml
    storage.stale[DEFAULT] = {"source": {"runtime": "/old/debox", "main": "/src/debox"}}
    ensure(d, "db")
    assert progress(capsys) == [
        "runtime default: rebuilding it, as it was built from another checkout"
    ]
    assert [op for op in storage.ops() if op in ("storage.env_sync", "storage.env_reset")] == [
        "storage.env_sync",
        "storage.env_sync",
        "storage.env_reset",
    ]
    # nothing differs any more: nothing runs but the look
    calls = len(storage.calls)
    ensure(d, "db")
    assert storage.ops()[calls:] == ["storage.env_status"] and progress(capsys) == []


def test_expiry_set_after_a_failed_create(d, storage):
    storage.fail["storage.env_add"] = DeboxError(ErrorCategory.EXTERNAL, "UV_FAILED", "m", "h")
    e = err(
        d.dispatch("runtimes.create", name="erp", features=["db[oracle]"], expires_after=5),
        "UV_FAILED",
    )
    assert "expiry (5 days) was not set" in e.hint
    op, params = command(e.hint, "finish it with: ")
    assert (op, params["name"], params["features"]) == ("runtimes.install", "erp", ("db[oracle]",))
    assert params["expires_after"] == 5
    del storage.fail["storage.env_add"]
    ok(d.dispatch(op, **params))
    assert storage.last("storage.env_add")["expires_after_days"] == 5
    built = datetime.fromisoformat(row("erp").built_at)
    assert row("erp").status == "ready"
    assert row("erp").expires_at == (built + timedelta(days=5)).isoformat()
    # a later install changes it; one without --expires-after keeps it; 0 clears it
    ok(d.dispatch("runtimes.install", name="erp", expires_after=9))
    ok(d.dispatch("runtimes.install", name="erp", features=["dataset"]))
    assert storage.last("storage.env_add")["expires_after_days"] is None
    assert row("erp").expires_at == (built + timedelta(days=9)).isoformat()
    got = ok(d.dispatch("runtimes.install", name="erp", expires_after=0))
    assert storage.last("storage.env_add")["expires_after_days"] == 0
    assert row("erp").expires_at is None and got["expires_at"] is None
    calls = len(storage.calls)
    e = err(d.dispatch("runtimes.install", name="erp", expires_after=-1), "INVALID_PARAMS")
    assert "0" in e.hint and len(storage.calls) == calls


# -- foresee (runtimes explain) decides as ensure_runtime does ---------------------------------

VERB = {"rebuild": "rebuilding it", "sync": "syncing it", "build": "building it"}


def foreseen_lines(seen: Foreseen) -> list[str]:
    """The progress lines `ensure_runtime` prints for what `foresee` says it would do."""
    said = [f"creating it {seen.create}"] if seen.create else []
    if seen.first is not None:
        verb, why = seen.first
        said.append(f"{VERB[verb]}, as {why}")
    if seen.install:
        said.append(f"installing {', '.join(seen.install)} (first use)")
    return [f"runtime {seen.runtime}: {line}" for line in said]


def _create(name: str, *features: str, **changes):
    def setup(d, storage):
        ok(d.dispatch("runtimes.create", name=name, features=list(features)))
        if changes:
            update(name, **changes)

    return setup


def _stale(d, storage):
    _create("default", "db[oracle]")(d, storage)
    storage.stale[DEFAULT] = {"plugins/db/pyproject.toml": {"runtime": "a" * 12, "main": "b" * 12}}


def _conflict(d, storage):
    _create("default", "db[oracle]")(d, storage)

    def clash():
        params = storage.calls[-1][2]
        if params["scope"] == DEFAULT and "db[postgres]" in params["features"]:
            raise DeboxError(ErrorCategory.CONFLICT, "ENV_CONFLICT", "clash", "fix ENV_CONFLICT")

    storage.hooks["storage.env_add"] = clash


def _nothing(d, storage):
    pass


# name: (config, setup, features the call needs, the plan's runtime, what the call does)
SAME = {
    "an existing fit": ({}, _create("dev", "db[postgres]", "dataset"), ("dataset",), {}, "use"),
    "no runtime yet": ({}, _nothing, ("db[oracle]",), {}, "create"),
    "features missing from default": (
        {},
        _create("default", "dataset"),
        ("db[oracle]",),
        {},
        "install",
    ),
    "a conflict gives auto-*": ({}, _conflict, ("db[postgres]", "dataset"), {}, "auto-*"),
    "an expired default": (
        {},
        _create("default", "db[oracle]", built_at="2026-01-01T00:00:00+00:00", expires_at=PAST),
        ("db[oracle]",),
        {},
        "rebuild",
    ),
    "a stale runtime": ({}, _stale, ("db[oracle]",), {}, "sync"),
    "being removed": (
        {},
        _create("default", "db[oracle]", status="broken", last_error_code="REMOVING"),
        ("db[oracle]",),
        {},
        "RUNTIME_BEING_REMOVED",
    ),
    "auto_install off": (
        {"auto_install": False},
        _create("default"),
        ("db[oracle]",),
        {},
        "FEATURE_MISSING",
    ),
    "auto_create off": ({"auto_create": False}, _nothing, ("db[oracle]",), {}, "FEATURE_MISSING"),
    "a named runtime that is missing": (
        {},
        _nothing,
        ("db",),
        {"runtime": "nope"},
        "RUNTIME_NOT_FOUND",
    ),
    "a pipeline's own runtime": (
        {},
        _nothing,
        ("db",),
        {"runtime": "p1", "made_for": "jobs/p1"},
        "create",
    ),
}


def what(seen: Foreseen) -> str:
    if seen.refused is not None:
        return seen.refused.code
    if seen.first is not None:
        return seen.first[0]
    return "create" if seen.create else "install" if seen.install else "use"


@pytest.mark.parametrize("case", list(SAME))
def test_foresee_decides_as_ensure_runtime_does(make_d, storage, capsys, case):
    config, setup, needs, plan, does = SAME[case]
    d = make_d(runtimes=RuntimesConfig(**config))
    setup(d, storage)
    progress(capsys)
    seen = foresee(d._context_for("runtimes"), needs, **plan)
    assert progress(capsys) == []  # it says nothing, as it does nothing
    try:
        ready = ensure(d, *needs, **plan)
    except DeboxError as exc:  # the call stops where foresee said it would
        assert (what(seen), exc.code) == (does, does)
        return
    lines, expected = progress(capsys), foreseen_lines(seen)
    if ready.row.name == seen.conflict:  # default could not take them: the auto-* runtime
        assert (what(seen), does) == ("install", "auto-*")
        assert lines[:-1] == expected and ready.installed == tuple(sorted(needs))
        assert lines[-1].startswith(f"runtime {seen.conflict}: creating it for ")
        return
    assert what(seen) == does
    assert (ready.row.name, lines) == (seen.runtime, expected)
    assert ready.installed == (*seen.create_with, *seen.install)


def test_a_fix_command_with_a_bracketed_feature_is_one_shell_word(make_d, storage):
    # zsh reads `db[oracle]` as a glob ("no matches found"): it is printed quoted
    d = make_d(runtimes=RuntimesConfig(auto_install=False))
    e = refused(lambda: ensure(d, "db[oracle]", "dataset"), "FEATURE_MISSING")
    assert 'debox runtimes install default dataset "db[oracle]"' in e.hint
    assert shlex.split(e.hint.rsplit(": ", 1)[1])[4:] == ["dataset", "db[oracle]"]


def test_a_make_it_command_with_a_bracketed_feature_is_one_shell_word(make_d, storage):
    d = make_d(runtimes=RuntimesConfig(auto_create=False))
    e = refused(lambda: ensure(d, "db[oracle]"), "FEATURE_MISSING")
    assert shlex.split(e.hint.rsplit("Make it: ", 1)[1])[-2:] == ["--features", "db[oracle]"]


def test_a_failed_look_leaves_the_check_to_the_one_under_the_lock(make_d, storage):
    d = make_d()
    ensure(d, "db")
    free("default")
    seen = []

    def once() -> None:  # the first env_status (the look) fails, the next (under the lock) works
        seen.append(1)
        if len(seen) > 1:
            storage.fail.pop("storage.env_status", None)

    storage.hooks["storage.env_status"] = once
    storage.fail["storage.env_status"] = DeboxError(
        ErrorCategory.EXTERNAL, "ENV_BUSY", "storage is busy for a moment"
    )
    assert ensure(d, "db").installed == ()
    assert len(seen) >= 2
    free("default")
