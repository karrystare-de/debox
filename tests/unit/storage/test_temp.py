"""Temp scopes, the session sweep and storage.doctor (Task 11)."""

from __future__ import annotations

import gc
import logging
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from tests.unit.storage.storage_helpers import (  # noqa: F401 (pytest fixture)
    CallParams,
    err,
    files,
    make_d_fixture,
    ok,
)

import debox_echo
from debox import modules
from debox.contracts import Status
from debox.core.config import ModuleConfig
from debox.core.ids import new_id
from debox.core.locks import try_lock
from debox.core.params import Params
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Request
from debox.session import NAMES, Session, _report, operations
from debox.storage import temp
from debox.storage.catalog import StorageCatalog
from debox.testing import inline_session


def maker(name: str) -> ModuleSpec:
    """A module whose `<name>.call` child-dispatches a storage op and passes its whole
    result on (warnings and errors too), so `caller` is real."""

    class Call(Handler):
        module = name
        params_cls = CallParams
        safety_tier = "S1"

        def on_handle(self, request: Request) -> Outcome:
            p = request.params
            res = self.context.dispatch(p.op, value=request.value, check=False, **p.args)
            return Outcome(res.status, res.report, res.warnings, res.errors)

    Call.name = f"{name}.call"
    return ModuleSpec(name, ModuleConfig, (Call,))


def by(d, who, op, **args):
    return d.dispatch(f"{who}.call", op=op, args=args)


def acme() -> Path:
    return debox_home() / "tenants" / "acme"


def lock_of(session: str) -> Path:
    return acme() / "temp" / "sessions" / f"{session}.lock"


def make(d, who: str = "runtimes", session: str | None = None) -> dict:
    sid = session or d.session_id
    return ok(by(d, who, "storage.temp_create", purpose="echo.say run R1", session=sid))


def sweep(d, closing: bool = False):
    """The session's own sweep, as the Session runs it."""
    return d.session_call("storage.temp_sweep", session=d.session_id, closing=closing)


def temp_rows(d) -> list[str]:
    return [r["name"] for r in ok(d.dispatch("storage.list", kind="temp"))["scopes"]]


REMOVE_TREE = "debox.storage.temp.remove_tree"  # how temp scopes are deleted


def busy(path, **kw):
    """What Windows says when a file in the folder is still open (memory-mapped)."""
    exc = PermissionError(13, "The process cannot access the file")
    exc.winerror = 32
    raise exc


@pytest.fixture(name="d")
def d_fixture(make_d):
    disp = make_d()
    disp.register(maker("runtimes"))
    disp.register(maker("probe"))
    return disp


class Store:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def started(self, **run):
        self.events.append(("started", run["operation"]))

    def finished(self, result):
        self.events.append(("finished", result.operation))

    def cancelled(self, run_id, reason):
        self.events.append(("cancelled", run_id))

    def imported(self, records, parent_run_id):
        pass


# -- create ---------------------------------------------------------------------------------


def test_temp_create_layout_and_row(d):
    made = make(d)
    path = Path(made["path"])
    assert path == acme() / "temp" / "scopes" / made["scope"] and path.is_dir()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert not (files() / made["scope"]).exists()  # never under files/
    shown = ok(d.dispatch("storage.show", scope=made["scope"]))
    assert (shown["kind"], shown["made_for"], shown["session_id"]) == (
        "temp",
        "runtimes",
        d.session_id,
    )
    assert shown["purpose"] == "echo.say run R1" and shown["path"] == str(path)
    assert shown["discard_failed"] is None and shown["owner"] is None
    assert temp_rows(d) == [made["scope"]]
    got = ok(d.dispatch("storage.path", scope=made["scope"], relative="a.csv"))
    assert got["path"] == str(path / "a.csv")
    # a temp scope has no level of its own: what a read there holds is internal
    assert (got["scope"], got["kind"], got["level"]) == (made["scope"], "temp", "internal")
    assert got["scope_level"] == "internal"
    # the session's lock is held while the session is open
    assert lock_of(d.session_id).is_file() and try_lock(lock_of(d.session_id)) is None
    # its maker discards it: folder and row go
    gone = ok(by(d, "runtimes", "storage.temp_discard", scope=made["scope"]))
    assert gone == {"scope": made["scope"], "discarded": True}
    assert not path.exists() and temp_rows(d) == []
    again = ok(by(d, "runtimes", "storage.temp_discard", scope=made["scope"]))
    assert again["discarded"] is False and again["note"]  # gone already: nothing to do
    # a session id is a plain name, never a path
    bad = by(d, "runtimes", "storage.temp_create", purpose="x", session="../x")
    assert "session" in err(bad, "INVALID_PARAMS").message
    d.close()
    assert not lock_of(d.session_id).exists()  # released and removed when storage shut down


def test_temp_create_refused_top_level(tmp_path):
    from debox.storage import MODULE
    from debox.tenants import service

    service.create(debox_home(), "acme")
    store = Store()
    with Dispatcher(resolve_tenant(debox_home(), "acme"), {}, store) as d:
        d.register(MODULE)
        d.register(maker("runtimes"))
        calls = {
            "storage.temp_create": {"purpose": "x", "session": d.session_id},
            "storage.temp_discard": {"scope": "X"},
            "storage.temp_sweep": {"session": d.session_id},
        }
        for op, args in calls.items():
            e = err(d.dispatch(op, **args), "CHILD_ONLY")
            assert op in e.message and "debox storage --help" in e.hint
        assert store.events == []  # refused before anything ran: not recorded
        assert not (acme() / "temp" / "scopes").exists()
        assert not (acme() / "temp" / "sessions").exists()
        # as a child they run, and are kept out of run history
        made = ok(by(d, "runtimes", "storage.temp_create", purpose="x", session=d.session_id))
        ok(by(d, "runtimes", "storage.temp_discard", scope=made["scope"]))
        assert store.events == [("started", "runtimes.call"), ("finished", "runtimes.call")] * 2
    # hidden: not on the CLI; storage.doctor is
    names = {o.name for o in operations()}
    assert not names & set(calls) and "storage.doctor" in names


def test_temp_scope_is_look_only(d, tmp_path):
    made = make(d)
    scope, path = made["scope"], Path(made["path"])
    outside = tmp_path / "in.csv"
    outside.write_text("a,b\n1,2\n", encoding="utf-8")
    refused = [
        d.dispatch("storage.write_file", value=b"x", scope=scope, path="a.txt"),
        d.dispatch("storage.mkdir", scope=scope, path="sub"),
        d.dispatch("storage.path", scope=scope, relative="a.txt", write=True),
        d.dispatch("storage.mark", scope=scope, status="done"),
        d.dispatch("storage.rename", scope=scope, new="mine"),
        d.dispatch("storage.move", scope=scope, under="work"),
        d.dispatch("storage.trash", scope=scope),
        d.dispatch("storage.copy_in", scope=scope, source=str(outside)),  # the user
        by(d, "probe", "storage.copy_in", scope=scope, source=str(outside)),  # not its maker
        by(d, "probe", "storage.temp_discard", scope=scope),  # not its maker
    ]
    codes = [r.errors[0].code if r.errors else "ran" for r in refused]
    assert codes == ["TEMP_MANAGED"] * 9 + ["SCOPE_OWNED"], codes
    assert all(r.errors[0].hint for r in refused)
    assert "debox storage list --kind temp" in refused[0].errors[0].hint
    assert sorted(p.name for p in path.iterdir()) == []
    assert not (files() / scope).exists() and temp_rows(d) == [scope]
    # trash restored into a temp scope: refused too
    ok(d.dispatch("storage.create", scope="raw"))
    ok(d.dispatch("storage.write_file", value=b"1", scope="raw", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="raw", path="a.txt"))["trash_id"]
    err(d.dispatch("storage.restore", trash_id=tid, to=scope), "TEMP_MANAGED")
    # temp_discard never deletes anything but a temp scope
    e = err(by(d, "runtimes", "storage.temp_discard", scope="raw"), "NOT_A_TEMP_SCOPE")
    assert "raw" in e.message and (files() / "raw").is_dir()


def test_copy_in_into_temp_scope_by_its_maker(d, tmp_path):
    made = make(d)
    outside = tmp_path / "in.csv"
    outside.write_text("a,b\n1,2\n", encoding="utf-8")
    copied = ok(by(d, "runtimes", "storage.copy_in", scope=made["scope"], source=str(outside)))
    assert copied["path"] == "in.csv" and copied["classification"] == "internal"
    assert (Path(made["path"]) / "in.csv").read_text(encoding="utf-8") == "a,b\n1,2\n"
    folder = tmp_path / "many"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "x.txt").write_text("x", encoding="utf-8")
    ok(by(d, "runtimes", "storage.copy_in", scope=made["scope"], source=str(folder)))
    assert (Path(made["path"]) / "many" / "sub" / "x.txt").is_file()
    assert not (files() / made["scope"]).exists()


# -- discard and the doctor -----------------------------------------------------------------


def test_discard_busy_file_left_for_sweep(d, monkeypatch):
    """Review Focus 4: a file still open in a temp scope (Windows) leaves it for the next
    sweep; nothing raises, and storage.doctor names the fix."""
    made = make(d)
    path = Path(made["path"])
    (path / "value.arrow").write_bytes(b"ARROW1")
    with monkeypatch.context() as m:  # until the block ends, the file is still open
        m.setattr(REMOVE_TREE, busy)
        res = by(d, "runtimes", "storage.temp_discard", scope=made["scope"])
        assert res.status is Status.SUCCESS and res.report["discarded"] is False
        (w,) = res.warnings
        assert w.code == "TEMP_BUSY" and str(path) in w.hint
        hint = w.hint.lower()
        assert "close the session that holds it; the next debox command sweeps it" in hint
        shown = ok(d.dispatch("storage.show", scope=made["scope"]))
        assert shown["discard_failed"] and path.is_dir()  # both kept, the row marked
        # the sweep tries it again: still busy, still kept, still no exception
        closing = sweep(d, closing=True)
        assert closing.status is Status.SUCCESS and closing.report["left"] == [made["scope"]]
        assert [w.code for w in closing.warnings] == ["TEMP_BUSY"]
        d.close()  # the session ends; its lock is released
    later = Dispatcher(resolve_tenant(debox_home(), "acme"), {}, NullRunStore())
    with later:
        later.register(modules.STORAGE)
        swept = ok(sweep(later))
        assert swept["discarded"] == [made["scope"]] and not path.exists()
        assert temp_rows(later) == []


def test_doctor_lists_failed_discards(d, monkeypatch):
    clean = d.dispatch("storage.doctor")
    assert clean.status is Status.SUCCESS and not clean.warnings
    assert clean.report["temp_discard_failed"] == []
    made, fine = make(d), make(d)
    with monkeypatch.context() as m:
        m.setattr(REMOVE_TREE, busy)
        by(d, "runtimes", "storage.temp_discard", scope=made["scope"])
    ok(by(d, "runtimes", "storage.temp_discard", scope=fine["scope"]))
    doc = d.dispatch("storage.doctor")
    assert doc.status is Status.SUCCESS
    (w,) = doc.warnings
    assert w.code == "TEMP_DISCARD_FAILED" and made["scope"] in w.message
    assert w.hint == "Close the session that holds it; the next debox command sweeps it."
    (row,) = doc.report["temp_discard_failed"]
    assert (row["scope"], row["path"], row["made_for"]) == (
        made["scope"],
        made["path"],
        "runtimes",
    )
    assert row["session_id"] == d.session_id and row["failed_at"]
    assert (row["problem"], row["fix"]) == ("TEMP_BUSY", w.hint)


# -- the sweep --------------------------------------------------------------------------------

HOLDER = """
import os, sys
from pathlib import Path
from debox.core.locks import try_lock, unlock
fh = try_lock(Path(sys.argv[1]))
Path(sys.argv[2]).write_text("locked" if fh else "busy", encoding="utf-8")
sys.stdin.read()
if fh:
    unlock(fh)
"""


@contextmanager
def held_by_another_process(lock: Path, ready: Path) -> Iterator[None]:
    """Another process holds `lock` (as an open session there would) until the block ends."""
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(lock), str(ready)], stdin=subprocess.PIPE
    )
    try:
        deadline = time.monotonic() + 60
        while not ready.exists():
            assert proc.poll() is None, "the lock holder died"
            assert time.monotonic() < deadline, "the lock holder did not start"
            time.sleep(0.05)
        assert ready.read_text(encoding="utf-8") == "locked"
        yield
    finally:
        proc.stdin.close()
        proc.wait(timeout=60)
    assert proc.returncode == 0


def test_sweep_discards_gone_session_keeps_open_one(make_d, tmp_path):
    gone_d, open_d, me = make_d(), make_d(), make_d()
    for disp in (gone_d, open_d, me):
        disp.register(maker("runtimes"))
    gone, kept, mine = make(gone_d), make(open_d), make(me)
    gone_d.close()
    open_d.close()  # its lock is free here; another process takes it below
    with held_by_another_process(lock_of(open_d.session_id), tmp_path / "ready"):
        swept = ok(sweep(me))
        assert swept["discarded"] == [gone["scope"]] and swept["sessions_gone"] == 1
        assert not Path(gone["path"]).exists() and not lock_of(gone_d.session_id).exists()
        assert Path(kept["path"]).is_dir()  # its session is open in the other process
        assert Path(mine["path"]).is_dir()  # the sweeping session's own stay while it is open
        assert sorted(temp_rows(me)) == sorted([kept["scope"], mine["scope"]])
    # the other process ended: that session is gone too
    swept = ok(sweep(me, closing=True))
    assert sorted(swept["discarded"]) == sorted([kept["scope"], mine["scope"]])
    assert not Path(kept["path"]).exists() and not Path(mine["path"]).exists()
    assert temp_rows(me) == [] and not lock_of(open_d.session_id).exists()


def test_sweep_refuses_a_session_held_elsewhere(d, tmp_path, monkeypatch):
    """A session id another process holds (a session copied there) is refused."""
    monkeypatch.setattr("debox.storage.temp.LOCK_WAIT", 0.3)  # how long it retries before giving up
    lock = lock_of(d.session_id)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with held_by_another_process(lock, tmp_path / "ready"):
        res = sweep(d)
    e = err(res, "SESSION_IN_USE")
    assert d.session_id in e.message


# -- the session ------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class TableParams(Params):
    n: int = field(default=3)


def session_with_probe() -> Session:
    return Session(
        resolve_tenant(debox_home(), "acme"), _modules=(*modules.MODULES, maker("probe"))
    )


def test_session_sweeps_on_open_and_close(make_d):
    old = make_d()  # a session that ended (or crashed) left a temp scope behind
    old.register(maker("runtimes"))
    left = make(old)
    old.close()
    s = session_with_probe()
    with s:
        assert not Path(left["path"]).exists()  # swept when it opened
        lock = lock_of(s.dispatcher.session_id)
        assert lock.is_file() and try_lock(lock) is None  # held while it is open
        mine = make(s, "probe", s.dispatcher.session_id)
        assert Path(mine["path"]).is_dir()
    assert not Path(mine["path"]).exists()  # swept when it closed
    assert not lock.exists()
    # a session dropped without close(): its lock goes with it, the next session sweeps
    dropped = session_with_probe()
    kept = make(dropped, "probe", dropped.dispatcher.session_id)
    del dropped
    gc.collect()
    assert Path(kept["path"]).is_dir()
    with session_with_probe() as again:
        assert not Path(kept["path"]).exists()
        assert temp_rows(again) == []


# -- the inline executor: values in temp scopes ------------------------------------------------


def test_discard_on_value_release():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        table = s.echo.fetch_all(n=5)
        assert table.num_rows == 5
        (name,) = temp_rows(s)
        folder = Path(ok(s.dispatch("storage.show", scope=name))["path"])
        assert [p.suffix for p in folder.iterdir()] == [".arrow"]  # it came back as a file
        del table
        gc.collect()
        assert not folder.exists() and temp_rows(s) == []
        said = s.dispatch("echo.say", text="hi")  # no value: its temp scope goes at once
        assert said.status is Status.SUCCESS and not said.warnings and temp_rows(s) == []


def test_value_released_inside_a_call_waits_for_the_next_step():
    box: list = []

    class Drop(Handler):
        """Drop what the box holds and collect garbage, inside a call."""

        name = "box.drop"
        module = "box"
        params_cls = Params
        safety_tier = "S0"

        def on_handle(self, request: Request) -> Outcome:
            box.clear()
            gc.collect()
            return Outcome()

    with inline_session(modules=(debox_echo.MODULE, ModuleSpec("box", ModuleConfig, (Drop,)))) as s:
        box.append(s.echo.fetch_all(n=2))
        (name,) = temp_rows(s)
        folder = Path(ok(s.dispatch("storage.show", scope=name))["path"])
        assert s.dispatch("box.drop").status is Status.SUCCESS
        assert folder.is_dir()  # released inside a call: not discarded in the middle of it
        assert s.dispatch("echo.say", text="hi").status is Status.SUCCESS
        assert not folder.exists() and temp_rows(s) == []  # the executor's next step


def test_discard_busy_value_left_for_sweep(monkeypatch):
    """Review Focus 4 through a session: the table's release finds its file still open."""
    hooked: list = []
    monkeypatch.setattr(sys, "unraisablehook", hooked.append)
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        table = s.echo.fetch_all(n=4)
        (name,) = temp_rows(s)
        folder = Path(ok(s.dispatch("storage.show", scope=name))["path"])
        with monkeypatch.context() as m:  # until the block ends, the file is still open
            m.setattr(REMOVE_TREE, busy)
            del table
            gc.collect()  # no exception reaches the caller
            assert folder.is_dir()
            assert ok(s.dispatch("storage.show", scope=name))["discard_failed"]
            doc = s.dispatch("storage.doctor")
            assert [w.code for w in doc.warnings] == ["TEMP_DISCARD_FAILED"]
            s.close()
        assert folder.is_dir()  # the closing sweep found it busy too
    with inline_session(modules=(debox_echo.MODULE,)) as again:  # the next session sweeps it
        assert not folder.exists() and temp_rows(again) == []
    assert hooked == []


def test_failed_discard_at_call_end_is_a_warning(monkeypatch):
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        with monkeypatch.context() as m:
            m.setattr(REMOVE_TREE, busy)
            res = s.dispatch("echo.say", text="hi")
        assert res.status is Status.SUCCESS
        (w,) = res.warnings
        assert w.code == "TEMP_NOT_REMOVED" and "TEMP_BUSY" in w.message
        assert str(s.context.temp / "scopes") in w.hint
        assert w.hint.endswith(temp.FIX)  # storage's wording: closing the session frees it


# -- review fix round 1 -----------------------------------------------------------------------


def test_temp_ops_only_for_their_own_session(make_d):
    """A session makes, discards and sweeps its own temp scopes only, even in one process."""
    a, b = make_d(), make_d()
    for disp in (a, b):
        disp.register(maker("runtimes"))
    mine = make(a)
    ok(sweep(a))
    refused = [
        by(b, "runtimes", "storage.temp_create", purpose="x", session=a.session_id),
        by(b, "runtimes", "storage.temp_discard", scope=mine["scope"]),
        b.session_call("storage.temp_sweep", session=a.session_id, closing=True),
    ]
    for res in refused:
        e = err(res, "SESSION_MISMATCH")
        assert "session_id" in e.hint
    assert Path(mine["path"]).is_dir() and temp_rows(a) == [mine["scope"]]
    # a module never sweeps, not even for its own session: the session does
    e = err(by(a, "runtimes", "storage.temp_sweep", session=a.session_id), "SESSION_ONLY")
    assert "debox doctor" in e.hint and Path(mine["path"]).is_dir()
    a.close()
    assert not lock_of(a.session_id).exists()  # b never held a's lock
    assert ok(sweep(b))["discarded"] == [mine["scope"]]  # so a is gone for b's own sweep
    b.close()


def test_release_is_not_blocked_by_a_slow_lock(d, monkeypatch):
    """Taking a session's lock may wait up to LOCK_WAIT; another thread's release (a
    session closing, or a finalizer) goes on meanwhile."""
    entered, go = threading.Event(), threading.Event()
    real = temp._lock

    def slow(path):
        if path.stem == "SLOW":
            entered.set()
            go.wait(20)
        return real(path)

    monkeypatch.setattr(temp, "_lock", slow)
    fast = temp.hold(d.tenant, "FAST")
    taker = threading.Thread(target=temp.hold, args=(d.tenant, "SLOW"), daemon=True)
    taker.start()
    try:
        assert entered.wait(20)
        releaser = threading.Thread(target=temp.release, args=(fast,), daemon=True)
        releaser.start()
        releaser.join(5)
        assert not releaser.is_alive()  # it did not wait for the slow take
        assert not fast.exists()
    finally:
        go.set()
        taker.join(20)
    slow_lock = temp.lock_path(d.tenant, "SLOW")
    assert slow_lock.is_file()
    temp.release(slow_lock)
    assert not slow_lock.exists()


def test_two_threads_hold_one_session_at_once(d, monkeypatch):
    """The second holder waits for the first's lock instead of taking it again (which
    would find it held and give up after LOCK_WAIT)."""
    monkeypatch.setattr(temp, "LOCK_WAIT", 0.3)
    entered, go = threading.Event(), threading.Event()
    real = temp._lock
    calls: list[str] = []

    def slow(path):
        calls.append(path.stem)
        if len(calls) == 1:
            entered.set()
            go.wait(20)
        return real(path)

    monkeypatch.setattr(temp, "_lock", slow)
    errors: list[BaseException] = []

    def hold() -> None:
        try:
            temp.hold(d.tenant, "SAME")
        except Exception as exc:  # the test's own boundary: what the thread raised
            errors.append(exc)

    first = threading.Thread(target=hold, daemon=True)
    first.start()
    assert entered.wait(20)
    second = threading.Thread(target=hold, daemon=True)
    second.start()
    time.sleep(0.6)  # longer than LOCK_WAIT: a second take would have given up by now
    go.set()
    first.join(20)
    second.join(20)
    assert errors == [] and calls == ["SAME"]
    path = temp.lock_path(d.tenant, "SAME")
    temp.release(path)
    assert path.is_file()  # one holder left
    temp.release(path)
    assert not path.exists()


def test_release_from_a_finalizer_inside_the_guard(d):
    """gc can run a finalizer (a dropped session closing) while this thread is inside the
    registry's guard: its release must not wait for itself."""
    path = temp.hold(d.tenant, "INNER")

    def nested() -> None:
        with temp._guard:
            temp.release(path)

    t = threading.Thread(target=nested, daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive()
    assert not path.exists()


CHILD = """
import debox_echo
import debox.storage.temp as temp
from debox.testing import inline_session

def refuse(path, **kw):
    raise PermissionError(13, "in use")

temp.remove_tree = refuse  # every temp folder stays: a leftover for every sweep
with inline_session(modules=(debox_echo.MODULE,)) as s:
    assert s.dispatch("echo.say", text="hi").warnings
with inline_session(modules=(debox_echo.MODULE,)):
    pass
"""


def test_session_is_quiet_about_leftovers():
    """A leftover is the doctor's to report, not every command's: opening and closing
    sessions print nothing about it (a CLI run has no logging set up, so a warning would
    reach stderr)."""
    env = {**os.environ, "DEBOX_HOME": str(debox_home())}
    proc = subprocess.run(
        [sys.executable, "-c", CHILD], capture_output=True, text=True, env=env, timeout=120
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    with Dispatcher(resolve_tenant(debox_home(), "t"), {}, NullRunStore()) as d:
        d.register(modules.STORAGE)  # no session: nothing sweeps here
        doc = d.dispatch("storage.doctor")
        assert [w.code for w in doc.warnings] == ["TEMP_DISCARD_FAILED"]
        (row,) = doc.report["temp_discard_failed"]
        assert row["problem"] == "TEMP_ACCESS_DENIED"


def test_failing_sweep_leaves_the_session_working(make_d, monkeypatch, caplog):
    make_d()  # the tenant

    def broken(self, context):
        raise RuntimeError("storage is broken")

    monkeypatch.setattr("debox.storage.handlers._Temp.on_init", broken)
    with caplog.at_level(logging.DEBUG, logger="debox.session"):
        s = session_with_probe()  # its sweep fails: it opens all the same
        with s:
            assert s.dispatch("storage.list").status is Status.SUCCESS
    assert err(s.dispatch("storage.list"), "DISPATCHER_CLOSED")  # and it closed
    swept = [r for r in caplog.records if r.name == "debox.session"]
    assert len(swept) == 2  # the sweeps on open and on close, for a debug log only
    assert all(r.levelno == logging.DEBUG for r in swept)
    assert all("HANDLER_INIT_FAILED" in r.getMessage() for r in swept)


def denied(path, **kw):
    """What Windows says when debox may not delete a file (its permissions)."""
    exc = PermissionError(13, "Access is denied")
    exc.winerror = 5
    raise exc


def test_access_denied_has_its_own_fix(d, monkeypatch):
    refused, held = make(d), make(d)
    with monkeypatch.context() as m:
        m.setattr(REMOVE_TREE, denied)
        res = by(d, "runtimes", "storage.temp_discard", scope=refused["scope"])
        m.setattr(REMOVE_TREE, busy)
        by(d, "runtimes", "storage.temp_discard", scope=held["scope"])
    (w,) = res.warnings
    assert w.code == "TEMP_ACCESS_DENIED" and refused["path"] in w.hint
    assert "permission" in w.hint.lower() and "close the session" not in w.hint.lower()
    doc = d.dispatch("storage.doctor")
    rows = {r["scope"]: r for r in doc.report["temp_discard_failed"]}
    assert rows[refused["scope"]]["problem"] == "TEMP_ACCESS_DENIED"
    assert rows[held["scope"]]["problem"] == "TEMP_BUSY"
    fixes = {w.hint for w in doc.warnings}
    assert fixes == {rows[refused["scope"]]["fix"], temp.FIX}  # one warning per kind of fix
    assert "permission" in rows[refused["scope"]]["fix"].lower()


def insert_temp_row(name: str, session: str | None) -> None:
    """A temp row as a crash or an old version could leave it."""
    now = "2026-12-07T00:00:00+00:00"
    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        cat.execute(
            "INSERT INTO scopes (id, name, kind, made_for, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'temp', 'runtimes', ?, ?, ?)",
            (new_id(), name, session, now, now),
        )


def test_bad_name_row_is_marked_for_the_doctor(d):
    insert_temp_row("../outside", None)
    outside = acme() / "temp" / "outside"  # where the name points: never touched
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_text("x", encoding="utf-8")
    swept = sweep(d)
    assert swept.report["left"] == ["../outside"]
    assert [w.code for w in swept.warnings] == ["TEMP_BAD_NAME"]
    assert (outside / "keep.txt").is_file()
    doc = d.dispatch("storage.doctor")
    (row,) = doc.report["temp_discard_failed"]
    assert (row["scope"], row["problem"], row["path"]) == ("../outside", "TEMP_BAD_NAME", None)
    (w,) = doc.warnings
    assert w.hint == row["fix"] and "storage.sqlite" in w.hint


def test_sweep_takes_rows_no_session_can_hold(d):
    """Rows whose session id no session can have (NULL, or not a session's name): nobody
    comes back for them, so the next sweep removes them, folder and row."""
    names = []
    for session in (None, "", "not a session", "../x"):
        name = new_id()
        insert_temp_row(name, session)
        (acme() / "temp" / "scopes" / name).mkdir(parents=True)
        names.append(name)
    swept = ok(sweep(d))
    assert sorted(swept["discarded"]) == sorted(names)
    assert temp_rows(d) == []
    assert not any((acme() / "temp" / "scopes" / n).exists() for n in names)


def test_sweep_removes_free_locks_of_ended_sessions(d, tmp_path):
    sessions = acme() / "temp" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    ended = sessions / "01ENDED.lock"  # a session that ended with nothing left
    ended.write_text("", encoding="utf-8")
    odd = sessions / "not-a-session.lock"  # no session has this name: left alone
    odd.write_text("", encoding="utf-8")
    held = sessions / "01HELDELSEWHERE.lock"  # open in another process
    with held_by_another_process(held, tmp_path / "ready"):
        ok(sweep(d))
        assert not ended.exists() and held.is_file() and odd.is_file()
        assert lock_of(d.session_id).is_file()  # its own, held while it is open


def link_dir(link: Path, target: Path) -> None:
    """A link to a folder: a symlink, else (Windows without the privilege) a junction."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


def test_sweep_removes_leftover_folders(d, tmp_path):
    """A folder in temp/scopes without a row (rows come first, so nothing owns it) and the
    old temp/inline folder go; a link goes as a link, never followed."""
    root = acme() / "temp"
    kept = make(d)  # a row: kept while its session is open
    orphan = root / "scopes" / new_id()
    (orphan / "sub").mkdir(parents=True)
    (orphan / "sub" / "value.arrow").write_bytes(b"ARROW1")
    stray = root / "scopes" / "notes"  # not a name debox gives: left alone
    stray.mkdir()
    legacy = root / "inline" / "01OLDCALL"  # where the inline executor wrote before
    legacy.mkdir(parents=True)
    (legacy / "value.arrow").write_bytes(b"ARROW1")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("x", encoding="utf-8")
    link = root / "scopes" / new_id()
    link_dir(link, outside)
    swept = sweep(d)
    assert swept.status is Status.SUCCESS and not swept.warnings, swept.warnings
    assert not orphan.exists() and not (root / "inline").exists()
    assert not os.path.lexists(link) and (outside / "keep.txt").is_file()
    assert stray.is_dir() and Path(kept["path"]).is_dir() and temp_rows(d) == [kept["scope"]]


# -- a tenant's temp folder that is gone -------------------------------------------------------


def test_deleted_temp_folder_is_made_again_by_a_session_and_a_runtime_call():
    """A user frees space by deleting the tenant's temp/ folder: the next session opens and
    the next runtime call works. (Windows cannot delete it while a session holds a lock.)"""
    with inline_session("acme", modules=(debox_echo.MODULE,)):
        pass
    shutil.rmtree(acme() / "temp")
    with inline_session("acme", modules=(debox_echo.MODULE,)) as s:
        assert s.dispatch("echo.say", text="hi").raise_for_error().report["text"] == "hi"
        assert (acme() / "temp").is_dir()


def test_temp_create_makes_a_missing_temp_folder(d):
    shutil.rmtree(acme() / "temp")
    made = make(d)
    assert Path(made["path"]).is_dir()


def test_lock_that_cannot_be_opened_is_hinted(d, monkeypatch):
    def denied(path):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as m:
        m.setattr(temp, "try_lock", denied)
        res = by(d, "runtimes", "storage.temp_create", purpose="p", session=d.session_id)
        e = err(res, "TEMP_LOCK_FAILED")
        assert "PermissionError" in e.message and str(acme()) not in e.message


def test_show_has_temp_fields_for_temp_scopes_only(d):
    ok(d.dispatch("storage.create", scope="work"))
    folder = ok(d.dispatch("storage.show", scope="work"))
    temp_only = {"made_for", "session_id", "discard_failed", "discard_problem"}
    assert not temp_only & set(folder)
    listed = ok(d.dispatch("storage.list"))["scopes"]
    assert not any(temp_only & set(r) for r in listed)
    made = make(d)
    shown = ok(d.dispatch("storage.show", scope=made["scope"]))
    assert temp_only <= set(shown)


def test_completion_does_not_sweep(make_d):
    old = make_d()  # a session that ended left a temp scope behind
    old.register(maker("runtimes"))
    left = make(old)
    old.close()
    listed = _report("storage.list", {}, kind="temp")  # what a Tab runs
    assert [r["name"] for r in listed["scopes"]] == [left["scope"]]
    assert Path(left["path"]).is_dir()
    with session_with_probe() as real:  # the next real command sweeps it
        assert not Path(left["path"]).exists()
        assert temp_rows(real) == []


def test_temp_ids_are_not_completed_or_suggested(d):
    ok(d.dispatch("storage.create", scope="work"))
    made = make(d)
    other = Path(make(d)["scope"])
    typo = made["scope"][:-1] + ("0" if made["scope"][-1] != "0" else "1")
    assert made["scope"] in temp_rows(d)
    # completion offers real scopes only
    assert NAMES["scope"]({}, "") == ["work"]
    # a near miss of a real name or of a temp id never suggests a temp id
    near_temp = d.dispatch("storage.show", scope=typo)
    assert near_temp.errors[0].code == "SCOPE_NOT_FOUND"
    assert (
        made["scope"] not in near_temp.errors[0].hint and str(other) not in near_temp.errors[0].hint
    )
    only_temp = d.dispatch("storage.show", scope="wrk")
    assert "Did you mean `work`?" in only_temp.errors[0].hint
