"""Runtime locks (`debox.runtimes.locks`): calls and open cursors share a runtime, a change
has it alone. They hold between threads of one process and between processes."""

from __future__ import annotations

import gc
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from debox.core.errors import DeboxError
from debox.core.tenant import TenantContext
from debox.runtimes import locks


def busy(call) -> DeboxError:
    with pytest.raises(DeboxError) as caught:
        call()
    assert caught.value.code == "RUNTIME_BUSY" and caught.value.hint
    return caught.value


def test_uses_share_and_a_change_waits_for_them(tmp_path):
    where = tmp_path / "default"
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
    assert sorted(p.name for p in where.iterdir()) == ["change.lock"]  # use files went too


def test_a_change_waits_for_a_call_on_another_thread_to_end(tmp_path):
    where = tmp_path / "default"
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
    where = tmp_path / "default"
    got = []
    with locks.for_change(where, wait_s=1):
        other = threading.Thread(target=lambda: got.append(_try(where)))
        other.start()
        other.join()
    assert got == ["RUNTIME_BUSY"]


def _try(where: Path) -> str:
    try:
        locks.for_change(where, wait_s=0.1).release()
    except DeboxError as exc:
        return exc.code
    return "taken"


def test_a_use_lock_is_released_once_even_when_dropped(tmp_path):
    where = tmp_path / "default"
    use = locks.for_use(where, wait_s=1)
    path = use.path
    assert path.is_file() and path.name.startswith("use-")
    del use  # a cursor dropped without close: the lock goes with it
    gc.collect()
    assert not path.exists()
    with locks.for_change(where, wait_s=0.2) as gate:
        gate.drain()


def test_a_use_left_by_a_process_that_died_is_cleaned_up(tmp_path):
    where = tmp_path / "default"
    where.mkdir()
    (where / "use-01JDEAD.lock").write_bytes(b"")  # its holder is gone: nobody locks it
    with locks.for_change(where, wait_s=0.2) as gate:
        gate.drain()
    assert not (where / "use-01JDEAD.lock").exists()


def test_downgrade_keeps_the_runtime_held_for_the_call(tmp_path):
    where = tmp_path / "default"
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
    assert where == tmp_path / "acme" / "temp" / "runtimes" / "default"
    with pytest.raises(ValueError):
        locks.folder(tenant, "../x")
    (tmp_path / "acme").mkdir()
    locks.for_use(where, wait_s=1).release()  # made with its missing parents...
    if os.name != "nt":  # ...private, like every tenant folder (temp/ was deleted here)
        for made in (tenant.temp, where.parent, where):
            assert stat.S_IMODE(made.stat().st_mode) == 0o700


def test_a_lock_that_cannot_be_opened_says_why(tmp_path):
    where = tmp_path / "default"
    where.write_bytes(b"")  # a file where the lock folder goes
    with pytest.raises(DeboxError) as caught:
        locks.for_use(where, wait_s=0.1)
    assert caught.value.code == "RUNTIME_LOCK_FAILED" and str(where) in caught.value.hint


# -- across processes ---------------------------------------------------------------------------

HOLDER = """
import sys
from pathlib import Path
from debox.runtimes import locks
where, kind, ready = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
held = locks.for_use(where, wait_s=5) if kind == "use" else locks.for_change(where, wait_s=5)
ready.write_text("held", encoding="utf-8")
sys.stdin.read()
held.release()
"""


@contextmanager
def held_by_another_process(where: Path, kind: str, ready: Path) -> Iterator[None]:
    """Another process holds a `kind` lock on the runtime at `where` until the block ends."""
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(where), kind, str(ready)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while not ready.exists():
            assert proc.poll() is None, "the lock holder died"
            assert time.monotonic() < deadline, "the lock holder did not start"
            time.sleep(0.05)
        yield
    finally:
        proc.stdin.close()
        proc.wait(timeout=60)
    assert proc.returncode == 0


def test_locks_hold_across_processes(tmp_path):
    where = tmp_path / "default"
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
