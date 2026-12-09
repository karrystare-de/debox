"""Runtime locks (the design, "Choosing a runtime": a runtime is never changed while a
call runs in it). Calls and open cursors share a runtime; a change has it alone.

They are built from exclusive OS locks (`debox.core.locks`), which the OS drops when a
process dies, in the runtime's lock folder, `tenants/<t>/temp/runtimes/<name>/`:
- `change.lock` is the gate. A change holds it from start to end. Taking a use lock takes it
  for a moment too, so no call starts while a change waits or runs.
- `use-<id>.lock` is one call's or one open cursor's hold: each holder locks its own file. A
  change that holds the gate waits until no `use-*` file is locked by anyone (`drain`), and
  removes the files nobody holds (their process ended).

Both wait up to `busy_wait_s`, then raise RUNTIME_BUSY; `say` is told once when a wait
starts. The locks hold between threads of one process as well as between processes: two
handles on one file conflict on Windows and POSIX alike. The folder is the module's own, in
the tenant's temp folder (like storage's session locks, `temp/sessions/`), never inside a
runtime's scope: storage alone writes there."""

from __future__ import annotations

import contextlib
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.locks import POLL_S, drop, try_lock, unlock, wait_for
from debox.core.names import SEGMENT, is_reserved
from debox.core.paths import LONG_PATHS_HINT, path_too_long
from debox.core.tenant import TenantContext
from debox.runtimes.common import check_name

FOLDER = "runtimes"  # tenants/<t>/temp/runtimes/<name>/
GATE = "change.lock"
USES = "use-*.lock"
MAKE_TRIES = 3  # a lock makes its folder again this often when a remove deletes it meanwhile

Say = Callable[[str], None]  # told what a wait waits for, when it starts


@dataclass(frozen=True)
class LockFolder:
    """Runtime `name`'s lock folder, `runtimes/<name>/` in the tenant's temp folder `temp`.
    Taking a lock makes what is missing of it, `temp` too (someone may have deleted it), but
    nothing above `temp`: a tenant that is gone is an error, not a folder to make."""

    temp: Path
    name: str

    @property
    def path(self) -> Path:
        return self.temp / FOLDER / self.name


def folder(tenant: TenantContext, name: str) -> LockFolder:
    """Runtime `name`'s lock folder. `name` is a runtime's name, never a path: one the rule
    refuses is INVALID_NAME (`check_name`), a runtime's row made before a name was reserved
    (`com0`) too."""
    check_name(name)
    return LockFolder(tenant.temp, name)


def folders(tenant: TenantContext) -> list[LockFolder]:
    """The runtime lock folders there are, for runtimes gc to delete those of runtimes that
    are gone. A folder no runtime could be named after is never one."""
    root = tenant.temp / FOLDER
    names = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    named = [n for n in names if SEGMENT.fullmatch(n) and not is_reserved(n)]
    return [LockFolder(tenant.temp, n) for n in named]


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

    def __init__(
        self, where: LockFolder, fh: Any, deadline: float, wait_s: float, say: Say | None
    ) -> None:
        self.name = where.name
        self.where = where
        self._deadline = deadline
        self._wait_s = wait_s
        self._say = say
        self._drained = False
        self._release = weakref.finalize(self, unlock, fh)

    @property
    def held(self) -> bool:
        return self._release.alive

    def drain(self) -> None:
        """Wait until no call or cursor uses the runtime (RUNTIME_BUSY when the change's wait
        runs out). Use files nobody holds are removed on the way."""
        said = False
        while not self._drained:
            held = [p for p in sorted(self.where.path.glob(USES)) if not _free(p)]
            if not held:
                self._drained = True
            elif time.monotonic() >= self._deadline:
                raise _in_use(self.name, len(held), self._wait_s)
            else:
                if not said and self._say is not None:
                    self._say(
                        f"waiting for {_holders(len(held))} using it to end "
                        f"(up to {self._wait_s:g} s)"
                    )
                said = True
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


def for_change(where: LockFolder, *, wait_s: float, say: Say | None = None) -> ChangeLock:
    """The gate of the runtime whose lock folder is `where`, waiting up to `wait_s` seconds
    for another change to end (RUNTIME_BUSY then)."""
    deadline = time.monotonic() + wait_s
    path = where.path / GATE

    def waiting() -> None:
        if say is not None:
            say(f"waiting for another command changing it (up to {wait_s:g} s)")

    fh = wait_for(lambda: _lock(where, path), wait_s=wait_s, waiting=waiting)
    if fh is None:
        raise _being_changed(where.name, wait_s)
    return ChangeLock(where, fh, deadline, wait_s, say)


def for_use(where: LockFolder, *, wait_s: float, say: Say | None = None) -> UseLock:
    """A use lock on the runtime whose lock folder is `where`, waiting up to `wait_s` seconds
    for a change to end (RUNTIME_BUSY then)."""
    return for_change(where, wait_s=wait_s, say=say).downgrade()


def _use(where: LockFolder) -> UseLock:
    path = where.path / f"use-{new_id()}.lock"
    fh = _lock(where, path)
    if fh is None:  # a new file nobody else knows of: only a broken file system refuses it
        raise _lock_failed(where, "it is locked already")
    return UseLock(where.name, path, fh)


def _lock(where: LockFolder, path: Path) -> Any:
    try:
        return _open(where, path)
    except OSError as exc:
        if path_too_long(exc, path):
            raise _too_long(where) from None
        raise _lock_failed(where, type(exc).__name__) from None


def _open(where: LockFolder, path: Path) -> Any:
    """`try_lock(path)`, its folder made first. A runtime's `remove` may delete the folder
    between the two: then both again, up to MAKE_TRIES times (a path too long to open fails
    the same way each time)."""
    for _ in range(MAKE_TRIES - 1):
        _make(where)
        with contextlib.suppress(FileNotFoundError):
            return try_lock(path)
    _make(where)
    return try_lock(path)


def remove(where: LockFolder) -> str | None:
    """Delete the lock folder of a runtime that is gone (`runtimes remove`), after its change
    lock was released: it takes the change lock again, so nobody holds it while its files
    go. Returns why the folder stays (another process holds a lock in it, or a file there
    can't be deleted), else None. It never raises: a folder left is harmless, and the next
    `runtimes gc` tries again."""
    path = where.path
    if not path.is_dir():
        return None
    try:
        gate = try_lock(path / GATE)
    except OSError as exc:
        return f"its locks can't be looked at ({type(exc).__name__})"
    if gate is None:
        return "another debox process holds its change lock"
    try:
        held = [p.name for p in sorted(path.glob(USES)) if not _free(p)]
    except OSError as exc:
        unlock(gate)  # the next change, or the next gc's remove, takes it
        return f"its locks can't be looked at ({type(exc).__name__})"
    if held:
        unlock(gate)
        return f"{held[0]} is held by a call or an open cursor"
    drop(gate, path / GATE)
    try:
        path.rmdir()
    except OSError as exc:  # Windows: a file someone opened meanwhile can't go
        return f"it can't be deleted ({type(exc).__name__}): another process has a file in it open"
    return None


def _make(where: LockFolder) -> None:
    """The lock folder, with what is missing of `temp/runtimes/`, each at 0700 like every
    tenant folder; never anything above the tenant's temp folder."""
    for made in (where.temp, where.temp / FOLDER, where.path):
        if not made.is_dir():
            made.mkdir(mode=0o700, exist_ok=True)  # another process may make it meanwhile
            made.chmod(0o700)  # mkdir's mode is masked by umask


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


def _holders(count: int) -> str:
    return "1 call or open cursor" if count == 1 else f"{count} calls or open cursors"


def _being_changed(name: str, wait_s: float) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        "RUNTIME_BUSY",
        f"runtime {name} is being changed by another debox command (waited {wait_s:g} s)",
        f"Another debox command is installing into or rebuilding runtime {name}: wait for it "
        "to finish, then run this again. To wait longer, raise the runtimes busy_wait_s config.",
    )


def _in_use(name: str, holders: int, wait_s: float) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        "RUNTIME_BUSY",
        f"runtime {name} is in use ({_holders(holders)}), so it can't be changed "
        f"(waited {wait_s:g} s)",
        f"It is held by a notebook or another debox command using runtime {name}: close its "
        "open cursors (or the notebook), or wait for its calls to end, then run this again. To "
        "wait longer, raise the runtimes busy_wait_s config.",
    )


def _lock_failed(where: LockFolder, why: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        "RUNTIME_LOCK_FAILED",
        f"runtime {where.name}'s lock could not be taken ({why})",
        f"Check free disk space and the permissions of {where.path} (the runtime's lock "
        "folder; nothing else is kept there), then run this again.",
    )


def _too_long(where: LockFolder) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        "PATH_TOO_LONG",
        f"runtime {where.name}'s lock folder has a path longer than the system allows",
        LONG_PATHS_HINT,
    )
