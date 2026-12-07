"""Runtime locks (the runtimes spec, "Choosing a runtime": a runtime is never changed while a
call runs in it). Calls and open cursors share a runtime; a change has it alone.

They are built from exclusive OS locks (`debox.core.locks`), which the OS drops when a
process dies, in the runtime's lock folder, `tenants/<t>/temp/runtimes/<name>/`:
- `change.lock` is the gate. A change holds it from start to end. Taking a use lock takes it
  for a moment too, so no call starts while a change waits or runs.
- `use-<id>.lock` is one call's or one open cursor's hold: each holder locks its own file. A
  change that holds the gate waits until no `use-*` file is locked by anyone (`drain`), and
  removes the files nobody holds (their process ended).

Both wait up to `busy_wait_s`, then raise RUNTIME_BUSY. The locks hold between threads of one
process as well as between processes: two handles on one file conflict on Windows and POSIX
alike. The folder is the module's own, in the tenant's temp folder (like storage's session
locks, `temp/sessions/`), never inside a runtime's scope: storage alone writes there."""

from __future__ import annotations

import time
import weakref
from pathlib import Path
from typing import Any, Self

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.locks import drop, try_lock, unlock
from debox.core.names import SEGMENT, is_reserved
from debox.core.tenant import TenantContext

FOLDER = "runtimes"  # tenants/<t>/temp/runtimes/<name>/
GATE = "change.lock"
USES = "use-*.lock"
POLL_S = 0.05


def folder(tenant: TenantContext, name: str) -> Path:
    """Runtime `name`'s lock folder. `name` is a runtime's checked name, never a path."""
    if not SEGMENT.fullmatch(name) or is_reserved(name):
        raise ValueError(f"{name!r} is not a runtime name")
    return tenant.temp / FOLDER / name


class UseLock:
    """One call's or one open cursor's hold on a runtime: no change runs while it is held.
    Release it once, with `release()` or at the end of a `with` block; a second release does
    nothing, and one dropped without a release is released when it is garbage-collected. So
    the call that took it can hand it to the cursor it opens."""

    def __init__(self, name: str, path: Path, fh: Any) -> None:
        self.name = name
        self.path = path
        self._release = weakref.finalize(self, drop, fh, path)

    @property
    def held(self) -> bool:
        return self._release.alive

    def release(self) -> None:
        self._release()  # runs at most once, whichever thread or finalizer calls it first

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    def __repr__(self) -> str:
        return f"UseLock({self.name!r}, held={self.held})"


class ChangeLock:
    """The gate of runtime `name`: no other change, and no new call, until it is released.
    Before it changes the runtime, a change calls `drain()`, which waits for the calls and
    cursors using it to end. `downgrade()` turns it into a use lock for the call that made the
    runtime ready, without letting a change in between."""

    def __init__(self, where: Path, fh: Any, deadline: float, wait_s: float) -> None:
        self.name = where.name
        self.where = where
        self._deadline = deadline
        self._wait_s = wait_s
        self._drained = False
        self._release = weakref.finalize(self, unlock, fh)

    @property
    def held(self) -> bool:
        return self._release.alive

    def drain(self) -> None:
        """Wait until no call or cursor uses the runtime (RUNTIME_BUSY when the change's wait
        runs out). Use files nobody holds are removed on the way."""
        while not self._drained:
            held = [p for p in sorted(self.where.glob(USES)) if not _free(p)]
            if not held:
                self._drained = True
            elif time.monotonic() >= self._deadline:
                raise _in_use(self.name, len(held), self._wait_s)
            else:
                time.sleep(POLL_S)

    def downgrade(self) -> UseLock:
        """A use lock for the caller, then the gate released."""
        try:
            return _use(self.where)
        finally:
            self.release()

    def release(self) -> None:
        self._release()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    def __repr__(self) -> str:
        return f"ChangeLock({self.name!r}, held={self.held})"


def for_change(where: Path, *, wait_s: float) -> ChangeLock:
    """The gate of the runtime whose lock folder is `where`, waiting up to `wait_s` seconds
    for another change to end (RUNTIME_BUSY then)."""
    deadline = time.monotonic() + wait_s
    path = where / GATE
    while (fh := _lock(where, path)) is None:
        if time.monotonic() >= deadline:
            raise _being_changed(where.name, wait_s)
        time.sleep(POLL_S)
    return ChangeLock(where, fh, deadline, wait_s)


def for_use(where: Path, *, wait_s: float) -> UseLock:
    """A use lock on the runtime whose lock folder is `where`, waiting up to `wait_s` seconds
    for a change to end (RUNTIME_BUSY then)."""
    return for_change(where, wait_s=wait_s).downgrade()


def _use(where: Path) -> UseLock:
    path = where / f"use-{new_id()}.lock"
    fh = _lock(where, path)
    if fh is None:  # a new file nobody else knows of: only a broken file system refuses it
        raise _lock_failed(where, "it is locked already")
    return UseLock(where.name, path, fh)


def _lock(where: Path, path: Path) -> Any:
    try:
        _make(where)
        return try_lock(path)
    except OSError as exc:
        raise _lock_failed(where, type(exc).__name__) from None


def _make(where: Path) -> None:
    """The lock folder, and any missing parent (the tenant's temp folder, if someone deleted
    it), at 0700 like every tenant folder."""
    missing = []
    while not where.exists() and where != where.parent:
        missing.append(where)
        where = where.parent
    for folder_ in reversed(missing):
        folder_.mkdir(mode=0o700, exist_ok=True)  # another process may make it meanwhile
        folder_.chmod(0o700)  # mkdir's mode is masked by umask


def _free(path: Path) -> bool:
    """Whether nobody holds use lock `path`; a free one is removed. One that can't be opened
    now (its holder is removing it) counts as held until the next look."""
    try:
        fh = try_lock(path)
    except OSError:
        return False
    if fh is None:
        return False
    drop(fh, path)
    return True


def _being_changed(name: str, wait_s: float) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        "RUNTIME_BUSY",
        f"runtime {name} is being changed by another debox command (waited {wait_s:g} s)",
        f"Another debox command is installing into or rebuilding runtime {name}: wait for it "
        "to finish, then run this again. To wait longer, raise the runtimes busy_wait_s config.",
    )


def _in_use(name: str, holders: int, wait_s: float) -> DeboxError:
    held = "1 call or open cursor" if holders == 1 else f"{holders} calls or open cursors"
    return DeboxError(
        ErrorCategory.RESOURCE,
        "RUNTIME_BUSY",
        f"runtime {name} is in use ({held}), so it can't be changed (waited {wait_s:g} s)",
        f"It is held by a notebook or another debox command using runtime {name}: close its "
        "open cursors (or the notebook), or wait for its calls to end, then run this again. To "
        "wait longer, raise the runtimes busy_wait_s config.",
    )


def _lock_failed(where: Path, why: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        "RUNTIME_LOCK_FAILED",
        f"runtime {where.name}'s lock could not be taken ({why})",
        f"Check free disk space and the permissions of {where} (the runtime's lock folder; "
        "nothing else is kept there), then run this again.",
    )
