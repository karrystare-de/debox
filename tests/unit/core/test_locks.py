"""OS file locks (`debox.core.locks`), shared by storage and the runtimes module."""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from debox.core import locks


def test_a_second_handle_in_this_process_is_refused(tmp_path):
    """Two handles conflict even in one process, on one thread or two: Windows locks per
    handle, and POSIX `flock` per open file description (an fcntl lock would not)."""
    path = tmp_path / "a.lock"
    first = locks.try_lock(path)
    assert first is not None
    assert locks.try_lock(path) is None
    seen = []
    other = threading.Thread(target=lambda: seen.append(locks.try_lock(path)))
    other.start()
    other.join()
    assert seen == [None]
    locks.unlock(first)
    again = locks.try_lock(path)  # free at once once unlocked
    assert again is not None
    locks.unlock(again)


def test_drop_releases_the_lock_and_removes_its_file(tmp_path):
    path = tmp_path / "a.lock"
    fh = locks.try_lock(path)
    locks.drop(fh, path)
    assert not path.exists()
    fh = locks.try_lock(path)  # a new file, free
    assert fh is not None
    locks.drop(fh, path)


def test_wait_for_retries_until_the_lock_is_free_or_the_wait_ends(tmp_path):
    path = tmp_path / "a.lock"
    first = locks.try_lock(path)
    said: list[str] = []
    start = time.monotonic()
    got = locks.wait_for(lambda: locks.try_lock(path), wait_s=0.2, waiting=lambda: said.append("w"))
    assert got is None and time.monotonic() - start >= 0.2
    assert said == ["w"]  # said once, when it began to wait
    threading.Timer(0.2, locks.unlock, (first,)).start()  # another thread lets go meanwhile
    got = locks.wait_for(lambda: locks.try_lock(path), wait_s=10)
    assert got is not None
    locks.unlock(got)
    said.clear()
    got = locks.wait_for(lambda: locks.try_lock(path), wait_s=0, waiting=lambda: said.append("w"))
    assert got is not None and said == []  # free at once: no wait, nothing said
    locks.unlock(got)


def test_storage_uses_the_core_locks():
    from debox.storage import temp, wheels

    assert temp.try_lock is locks.try_lock and temp.drop is locks.drop
    assert temp.wait_for is locks.wait_for  # one poll loop for every lock wait
    assert wheels.locks is locks


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX: Windows can't remove an open file")
@pytest.mark.parametrize("made_again", [True, False])
def test_a_lock_on_a_file_removed_meanwhile_is_no_lock(tmp_path, monkeypatch, made_again):
    """Between opening a lock file and locking it, another process may remove it (`drop`,
    a runtime's lock folder going) and another make it again: a lock on the old file locks
    nothing anyone else checks, so it is refused and the next try takes the new file."""
    import fcntl

    path = tmp_path / "a.lock"
    real = fcntl.flock

    def racing(fh, op):
        monkeypatch.setattr(fcntl, "flock", real)  # only the first lock races
        path.unlink()
        if made_again:
            path.touch()
        real(fh, op)

    monkeypatch.setattr(fcntl, "flock", racing)
    assert locks.try_lock(path) is None
    fh = locks.try_lock(path)
    assert fh is not None
    assert locks.try_lock(path) is None  # and it is a real lock
    locks.unlock(fh)


def test_a_lock_file_that_cannot_be_looked_at_is_not_trusted(tmp_path, monkeypatch):
    """Any OSError looking at the lock's path (a permission, its folder removed meanwhile),
    not only FileNotFoundError, means the lock can't be shown to be the file at the path: it
    counts as gone, and `try_lock` closes the handle and refuses it."""
    path = tmp_path / "a.lock"
    real = os.stat

    def refused(p, *args, **kwargs):
        if Path(p) == path:
            raise PermissionError(errno.EACCES, "denied")
        return real(p, *args, **kwargs)

    with open(path, "a+b") as fh:
        monkeypatch.setattr(locks.os, "stat", refused)
        assert locks._still_there(fh, path) is False
        monkeypatch.setattr(locks.os, "stat", real)
    if sys.platform != "win32":  # Windows can't remove an open file: it never looks
        monkeypatch.setattr(locks.os, "stat", refused)
        assert locks.try_lock(path) is None
        monkeypatch.setattr(locks.os, "stat", real)
        fh = locks.try_lock(path)  # the refused try held nothing
        assert fh is not None
        locks.unlock(fh)
