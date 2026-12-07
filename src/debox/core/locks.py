"""OS file locks: an exclusive lock on a file that the OS drops when its handle closes or its
process dies, so it never goes stale (no pid or heartbeat to judge). Storage (session, store
and work-folder locks) and the runtimes module (runtime locks) both use them, and a module
may not import another one.

Two handles conflict even inside one process, on one thread or two: Windows (`msvcrt`) locks
per handle, and POSIX `flock` per open file description (an `fcntl` record lock would not)."""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

POLL_S = 0.05


def try_lock(path: Path) -> Any:
    """An exclusive OS lock on `path` (created if missing): the open handle, or None when
    someone else holds it. Release it with `unlock` (or `drop`)."""
    fh = open(path, "a+b")  # noqa: SIM115 (the caller keeps it open)
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # flock: also excludes this process
    except OSError:
        fh.close()
        return None
    if os.name != "nt" and not _still_there(fh, path):
        fh.close()  # nobody else checks a lock on a file that is gone: let the caller retry
        return None
    return fh


def _still_there(fh: Any, path: Path) -> bool:
    """Whether `path` is still the file `fh` opened. POSIX lets another process remove it
    (`drop`), and make a new one, between our open and our lock; Windows refuses to remove
    a file that is open. A path that can't be looked at at all (gone, its folder gone, a
    permission) counts as not there: the lock can't be shown to be the one others check."""
    try:
        return os.path.samestat(os.fstat(fh.fileno()), os.stat(path))
    except OSError:
        return False


def unlock(fh: Any) -> None:
    """Release a lock `try_lock` took, now, and close its handle. Windows frees a lock only
    some time after its handle closes, so the byte is unlocked first."""
    try:
        if os.name == "nt":
            import msvcrt

            with contextlib.suppress(OSError):  # not locked (any more): closing is enough
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        fh.close()  # POSIX: closing the descriptor releases the flock at once


def drop(fh: Any, path: Path) -> None:
    """Release a lock and remove its file. POSIX removes it while still holding the lock,
    and a lock someone takes on it afterwards, through a handle opened before, is refused
    (`try_lock` checks the file is still there); Windows cannot remove an open file, so it
    unlocks first (a file someone opened meanwhile stays, for its next taker to remove)."""
    if os.name != "nt":
        with contextlib.suppress(OSError):
            path.unlink()
    unlock(fh)
    if os.name == "nt":
        with contextlib.suppress(OSError):
            path.unlink()


def wait_for[T](
    take: Callable[[], T | None],
    *,
    wait_s: float,
    every_s: float = POLL_S,
    waiting: Callable[[], None] | None = None,
) -> T | None:
    """`take()` again every `every_s` seconds until it gives a lock (anything but None) or
    `wait_s` seconds have passed: the lock, or None, for the caller to say who holds it.
    `waiting` is called once, when the first try fails, to say what it waits for."""
    deadline = time.monotonic() + wait_s
    while (got := take()) is None:
        if time.monotonic() >= deadline:
            return None
        if waiting is not None:
            waiting()
            waiting = None
        time.sleep(every_s)
    return got
