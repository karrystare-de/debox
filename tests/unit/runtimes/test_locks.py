"""Runtime locks (`debox.runtimes.locks`): calls and open cursors share a runtime, a change
has it alone. They hold between threads of one process and between processes."""

from __future__ import annotations

import errno
import gc
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import TenantContext
from debox.runtimes import locks


def busy(call) -> DeboxError:
    with pytest.raises(DeboxError) as caught:
        call()
    assert caught.value.code == "RUNTIME_BUSY" and caught.value.hint
    return caught.value


def test_uses_share_and_a_change_waits_for_them(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    first = locks.for_use(where, wait_s=1)
    second = locks.for_use(where, wait_s=1)  # two calls at once share the runtime
    gate = locks.for_change(where, wait_s=0.2)  # no new call starts while a change waits
    e = busy(lambda: locks.for_use(where, wait_s=0.2))
    assert "being changed" in e.message and "busy_wait_s" in e.hint
    e = busy(gate.drain)
    assert "in use (2 calls or open cursors)" in e.message
    assert "a notebook or another debox command using runtime default" in e.hint
    gate.release()
    first.release()
    first.release()  # a second release does nothing
    assert not first.held and second.held
    with locks.for_change(where, wait_s=0.2) as gate:
        busy(gate.drain)
    second.release()
    with locks.for_change(where, wait_s=0.2) as gate:
        gate.drain()
    assert sorted(p.name for p in where.path.iterdir()) == ["change.lock"]  # use files went too


def test_a_change_waits_for_a_call_on_another_thread_to_end(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    held = threading.Event()

    def call():
        with locks.for_use(where, wait_s=1):
            held.set()
            time.sleep(0.3)

    worker = threading.Thread(target=call)
    worker.start()
    assert held.wait(10)
    start = time.monotonic()
    with locks.for_change(where, wait_s=10) as gate:
        gate.drain()  # waits for the call, then has the runtime alone
        assert time.monotonic() - start >= 0.1
        busy(lambda: locks.for_use(where, wait_s=0.1))  # no call starts meanwhile
    worker.join()


def test_a_change_is_exclusive_across_threads(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    got = []
    with locks.for_change(where, wait_s=1):
        other = threading.Thread(target=lambda: got.append(_try(where)))
        other.start()
        other.join()
    assert got == ["RUNTIME_BUSY"]


def _try(where: locks.LockFolder) -> str:
    try:
        locks.for_change(where, wait_s=0.1).release()
    except DeboxError as exc:
        return exc.code
    return "taken"


def test_a_use_lock_is_released_once_even_when_dropped(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    use = locks.for_use(where, wait_s=1)
    path = use.path
    assert path.is_file() and path.name.startswith("use-")
    del use  # a cursor dropped without close: the lock goes with it
    gc.collect()
    assert not path.exists()
    with locks.for_change(where, wait_s=0.2) as gate:
        gate.drain()


def test_a_use_left_by_a_process_that_died_is_cleaned_up(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    where.path.mkdir(parents=True)
    (where.path / "use-01JDEAD.lock").write_bytes(b"")  # its holder is gone: nobody locks it
    with locks.for_change(where, wait_s=0.2) as gate:
        gate.drain()
    assert not (where.path / "use-01JDEAD.lock").exists()


def test_downgrade_keeps_the_runtime_held_for_the_call(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    gate = locks.for_change(where, wait_s=0.2)
    gate.drain()
    use = gate.downgrade()  # built it; now the call runs in it
    assert not gate.held and use.held
    other = locks.for_change(where, wait_s=0.2)  # a second change may wait its turn...
    busy(other.drain)  # ...but never changes it while the call runs
    other.release()
    use.release()


def test_lock_folder_is_the_runtimes_folder_in_the_tenants_temp(tmp_path):
    tenant = TenantContext("acme", tmp_path / "acme", None, False)
    where = locks.folder(tenant, "default")
    assert where == locks.LockFolder(tenant.temp, "default")
    assert where.path == tmp_path / "acme" / "temp" / "runtimes" / "default"
    for bad in ("../x", "com0"):  # never a path; a device name, as every runtime name check
        with pytest.raises(DeboxError) as refused:
            locks.folder(tenant, bad)
        assert refused.value.code == "INVALID_NAME"
        assert refused.value.category == ErrorCategory.INVALID_INPUT
    # no tenant folder: nothing is made above the tenant's temp folder
    with pytest.raises(DeboxError) as caught:
        locks.for_use(where, wait_s=0.1)
    assert caught.value.code == "RUNTIME_LOCK_FAILED" and not (tmp_path / "acme").exists()
    (tmp_path / "acme").mkdir()
    locks.for_use(where, wait_s=1).release()  # temp/ made again (someone deleted it)...
    if os.name != "nt":  # ...private, like every tenant folder
        for made in (tenant.temp, where.path.parent, where.path):
            assert stat.S_IMODE(made.stat().st_mode) == 0o700


def test_a_lock_that_cannot_be_opened_says_why(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    where.path.parent.mkdir(parents=True)
    where.path.write_bytes(b"")  # a file where the lock folder goes
    with pytest.raises(DeboxError) as caught:
        locks.for_use(where, wait_s=0.1)
    assert caught.value.code == "RUNTIME_LOCK_FAILED" and str(where.path) in caught.value.hint


def _win(code: int) -> OSError:
    """A Windows error `code`, on any system."""
    return type("WinError", (FileNotFoundError,), {"winerror": code})(errno.ENOENT, "not found")


def test_a_lock_path_too_long_says_path_too_long(tmp_path, monkeypatch):
    def too_long(path):
        raise OSError(errno.ENAMETOOLONG, "File name too long")

    monkeypatch.setattr(locks, "try_lock", too_long)
    with pytest.raises(DeboxError) as caught:
        locks.for_use(locks.LockFolder(tmp_path, "default"), wait_s=0.1)
    assert caught.value.code == "PATH_TOO_LONG" and "DEBOX_HOME" in caught.value.hint

    def not_found(where):  # what Windows says making a deep folder while long paths are off
        raise _win(3)

    monkeypatch.setattr(locks, "_make", not_found)
    deep = locks.LockFolder(tmp_path.joinpath(*["y" * 50] * 6), "default")  # past 260 chars
    with pytest.raises(DeboxError) as caught:
        locks.for_change(deep, wait_s=0.1)
    assert caught.value.code == "PATH_TOO_LONG" and "LongPathsEnabled" in caught.value.hint
    short = locks.LockFolder(tmp_path, "default")  # a short path really missing: not that
    with pytest.raises(DeboxError) as caught:
        locks.for_change(short, wait_s=0.1)
    assert caught.value.code == "RUNTIME_LOCK_FAILED"


def test_waits_say_what_they_wait_for(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    said: list[str] = []
    use = locks.for_use(where, wait_s=1, say=said.append)
    assert said == []  # nothing held it: no wait, nothing said
    gate = locks.for_change(where, wait_s=0.2, say=said.append)
    busy(gate.drain)
    busy(gate.drain)  # said once per wait, not once per look
    assert said == ["waiting for 1 call or open cursor using it to end (up to 0.2 s)"]
    said.clear()
    busy(lambda: locks.for_use(where, wait_s=0.2, say=said.append))
    assert said == ["waiting for another command changing it (up to 0.2 s)"]
    gate.release()
    use.release()


def test_remove_deletes_the_lock_folder_of_a_runtime_nobody_holds(tmp_path):
    where = locks.LockFolder(tmp_path, "dev")
    assert locks.remove(where) is None  # never made: nothing to do
    locks.for_use(where, wait_s=1).release()
    (where.path / "use-01JDEAD.lock").write_bytes(b"")  # left by a process that died
    assert locks.remove(where) is None
    assert not where.path.exists() and where.path.parent.is_dir()  # temp/runtimes/ stays
    locks.for_use(where, wait_s=1).release()  # a runtime made again with that name


def test_remove_leaves_a_lock_folder_someone_holds(tmp_path):
    """`runtimes remove` deletes the folder once it released the change lock; one that a
    process holds again by then (a runtime made anew with that name) stays, and says why."""
    where = locks.LockFolder(tmp_path, "dev")
    with locks.for_change(where, wait_s=1):
        why = locks.remove(where)
    assert "holds its change lock" in why and (where.path / "change.lock").is_file()
    use = locks.for_use(where, wait_s=1)
    why = locks.remove(where)
    assert use.path.name in why and use.path.is_file()
    assert locks.for_change(where, wait_s=0.1)  # the change lock was let go again
    use.release()
    assert locks.remove(where) is None and not where.path.exists()


def test_remove_lets_the_change_lock_go_when_its_use_locks_cannot_be_looked_at(
    tmp_path, monkeypatch
):
    """An OSError looking at the use locks, after remove took the change lock, says why the
    folder stays and lets the change lock go: the next change or remove can take it."""
    where = locks.LockFolder(tmp_path, "dev")
    locks.for_use(where, wait_s=1).release()

    def unreadable(path):
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(locks, "_free", unreadable)
    (where.path / "use-01JDEAD.lock").write_bytes(b"")
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", ResourceWarning)
        why = locks.remove(where)
        gc.collect()  # a handle left open warns as it is collected
    assert "can't be looked at" in why and "PermissionError" in why
    assert [str(w.message) for w in seen if issubclass(w.category, ResourceWarning)] == []
    monkeypatch.undo()
    with locks.for_change(where, wait_s=0.1):  # free at once: it was let go
        pass
    assert locks.remove(where) is None and not where.path.exists()


def test_a_lock_whose_folder_is_removed_meanwhile_makes_it_again(tmp_path, monkeypatch):
    """A runtime's remove may delete its lock folder between a lock making it and opening
    its file there: the lock makes it again instead of failing."""
    where = locks.LockFolder(tmp_path, "dev")
    real = locks.try_lock
    gone = []

    def removed_first(path):
        if not gone:
            gone.append(path)
            shutil.rmtree(where.path)  # another process's remove, just then
        return real(path)

    monkeypatch.setattr(locks, "try_lock", removed_first)
    with locks.for_change(where, wait_s=1) as gate:
        gate.drain()
    assert gone and (where.path / "change.lock").is_file()


def test_runtime_locks_wait_with_the_core_poll():
    from debox.core import locks as core

    assert locks.wait_for is core.wait_for and locks.try_lock is core.try_lock


# -- across processes ---------------------------------------------------------------------------

HOLDER = """
import sys
from pathlib import Path
from debox.runtimes import locks
where = locks.LockFolder(Path(sys.argv[1]), sys.argv[2])
kind, ready = sys.argv[3], Path(sys.argv[4])
held = locks.for_use(where, wait_s=5) if kind == "use" else locks.for_change(where, wait_s=5)
ready.write_text("held", encoding="utf-8")
sys.stdin.read()
held.release()
"""


def start_holder(where: locks.LockFolder, kind: str, ready: Path) -> subprocess.Popen:
    """Another process that holds a `kind` lock on the runtime at `where` until its stdin
    closes (or it is killed); returned once it holds it."""
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(where.temp), where.name, kind, str(ready)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 60
    while not ready.exists():
        if proc.poll() is not None or time.monotonic() >= deadline:
            proc.kill()
            proc.wait(timeout=60)
            raise AssertionError("the lock holder did not start")
        time.sleep(0.05)
    return proc


def kill(proc: subprocess.Popen) -> None:
    """The holder dies at once, without releasing anything (a crash, a killed kernel)."""
    proc.kill()
    proc.wait(timeout=60)
    proc.stdin.close()


@contextmanager
def held_by_another_process(where: locks.LockFolder, kind: str, ready: Path) -> Iterator[None]:
    """Another process holds a `kind` lock on the runtime at `where` until the block ends."""
    proc = start_holder(where, kind, ready)
    try:
        yield
    finally:
        proc.stdin.close()
        proc.wait(timeout=60)
    assert proc.returncode == 0


def test_locks_hold_across_processes(tmp_path):
    where = locks.LockFolder(tmp_path, "default")
    with held_by_another_process(where, "use", tmp_path / "a"):  # a notebook runs a call
        with locks.for_change(where, wait_s=0.3) as gate:
            busy(gate.drain)
        locks.for_use(where, wait_s=1).release()  # calls share it across processes too
    with locks.for_change(where, wait_s=1) as gate:  # that call ended
        gate.drain()
    with held_by_another_process(where, "change", tmp_path / "b"):  # another process changes it
        busy(lambda: locks.for_use(where, wait_s=0.3))
        busy(lambda: locks.for_change(where, wait_s=0.3))
    locks.for_use(where, wait_s=1).release()


def test_a_killed_holder_frees_the_runtime(tmp_path):
    """The OS drops a killed process's locks: its change no longer blocks anyone, and the use
    file it leaves is cleaned up by the next change."""
    where = locks.LockFolder(tmp_path, "default")
    builder = start_holder(where, "change", tmp_path / "a")
    busy(lambda: locks.for_use(where, wait_s=0.2))
    kill(builder)
    locks.for_use(where, wait_s=5).release()  # free again, without waiting out busy_wait_s
    call = start_holder(where, "use", tmp_path / "b")
    kill(call)
    with locks.for_change(where, wait_s=5) as gate:
        gate.drain()
    assert sorted(p.name for p in where.path.iterdir()) == ["change.lock"]
