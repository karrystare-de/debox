"""Temp scopes, the session sweep and storage.doctor (Task 11)."""

from __future__ import annotations

import gc
import os
import stat
import subprocess
import sys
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
from debox.core.params import Params
from debox.core.tenant import debox_home, resolve_tenant
from debox.runtime import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Request
from debox.session import Session, operations
from debox.storage.scopes import try_lock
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
    assert ok(d.dispatch("storage.path", scope=made["scope"], relative="a.csv"))["path"] == str(
        path / "a.csv"
    )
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
        closing = by(d, "probe", "storage.temp_sweep", session=d.session_id, closing=True)
        assert closing.status is Status.SUCCESS and closing.report["left"] == [made["scope"]]
        assert [w.code for w in closing.warnings] == ["TEMP_BUSY"]
        d.close()  # the session ends; its lock is released
    later = Dispatcher(resolve_tenant(debox_home(), "acme"), {}, NullRunStore())
    with later:
        later.register(modules.STORAGE)
        later.register(maker("probe"))
        swept = ok(by(later, "probe", "storage.temp_sweep", session=later.session_id))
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


# -- the sweep --------------------------------------------------------------------------------

HOLDER = """
import os, sys
from pathlib import Path
from debox.storage.scopes import try_lock, unlock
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
        swept = ok(by(me, "runtimes", "storage.temp_sweep", session=me.session_id))
        assert swept["discarded"] == [gone["scope"]] and swept["sessions_gone"] == 1
        assert not Path(gone["path"]).exists() and not lock_of(gone_d.session_id).exists()
        assert Path(kept["path"]).is_dir()  # its session is open in the other process
        assert Path(mine["path"]).is_dir()  # the sweeping session's own stay while it is open
        assert sorted(temp_rows(me)) == sorted([kept["scope"], mine["scope"]])
    # the other process ended: that session is gone too
    swept = ok(by(me, "runtimes", "storage.temp_sweep", session=me.session_id, closing=True))
    assert sorted(swept["discarded"]) == sorted([kept["scope"], mine["scope"]])
    assert not Path(kept["path"]).exists() and not Path(mine["path"]).exists()
    assert temp_rows(me) == [] and not lock_of(open_d.session_id).exists()


def test_sweep_refuses_a_session_held_elsewhere(d, tmp_path, monkeypatch):
    monkeypatch.setattr("debox.storage.temp.LOCK_WAIT", 0.3)  # how long it retries before giving up
    other = "01OTHERSESSION0000000000000"
    lock = lock_of(other)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with held_by_another_process(lock, tmp_path / "ready"):
        res = by(d, "probe", "storage.temp_sweep", session=other)
    e = err(res, "SESSION_IN_USE")
    assert other in e.message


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
        assert "sweeps it" in w.hint and str(s.context.temp / "scopes") in w.hint
