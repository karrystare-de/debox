"""Temp scopes: one folder per runtime call, `temp/scopes/<id>/`, made and removed by
storage's child-only operations for the executor (the runtimes spec, "Temp scopes").

Each temp scope belongs to the session that made it. A session holds an OS lock on
`temp/sessions/<session>.lock` from its first temp operation until storage shuts down with
the session, and the OS drops it when the process dies. A sweep discards the temp scopes of
every session whose lock nobody holds (it ended or crashed), and the sweeping session's own
when it closes. A folder that cannot be removed (on Windows, a file still open in it) keeps
its row, marked `discard_failed` with the problem, for the next sweep; storage.doctor lists
it with the fix. The sweep also removes what no row owns: a folder in `temp/scopes/` without
a row (rows come first, so nothing will claim it) and the old `temp/inline/` folder.
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from debox.contracts import Issue
from debox.core.errors import ErrorCategory
from debox.core.ids import new_id
from debox.core.tenant import TenantContext
from debox.storage.fsutil import remove_tree
from debox.storage.scopes import (
    Cat,
    _check_text,
    _err,
    _mkdirs,
    _now,
    not_this_session,
    temp_root,
    try_lock,
    unlock,
)

SESSION = re.compile(r"^[0-9A-Za-z]{1,64}$")  # a session id is a name, never a path
NAME = re.compile(r"^[0-9A-Z]{26}$")  # a temp scope is named by its id
LOCK_WAIT = 2.0  # seconds `hold` retries a lock a sweep is testing or a session releasing
FIX = "Close the session that holds it; the next debox command sweeps it."
# the fix for each reason a temp scope stayed (the code its discard gave)
FIXES = {
    "TEMP_BUSY": FIX,
    "TEMP_ACCESS_DENIED": "Check that you may delete it (the folder's permissions, or a "
    "program that keeps a file in it open); the next debox command tries again.",
    "TEMP_BAD_NAME": "debox never names a temp scope like this, so it deletes nothing for it: "
    "remove its row from the scopes table in the tenant's catalogs/storage.sqlite.",
    "TEMP_DISCARD_FAILED": "Check the folder's permissions and free disk space; the next "
    "debox command tries again, or delete the folder.",
}

_held: dict[Path, list[Any]] = {}  # this process's session locks: path -> [handle, holders]
# Re-entrant: gc can run a finalizer (a dropped session releasing its lock) on a thread that
# is inside the guard. Nothing waits while holding it: a slow take holds its path's gate.
_guard = threading.RLock()
# one taker per lock path, the others wait for it (a small lock per session id held here)
_gates: dict[Path, threading.Lock] = {}


def check_session(session: str) -> str:
    if not SESSION.fullmatch(session):
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "`session` must be a session id (letters and digits), not a path",
            "Pass the calling Dispatcher's session_id.",
        )
    return session


def check_use(row: dict[str, Any], caller: str | None, session: str, fix: str) -> None:
    """Refuse a temp scope used by anyone but the module it was made for, in its session
    (temp_discard, env_spawn). `fix` is the hint for a scope that is not a temp scope."""
    if row["kind"] != "temp":
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "NOT_A_TEMP_SCOPE",
            f"{row['name']} is a {row['kind']}, not a temp scope",
            fix,
        )
    if row["made_for"] != caller:
        raise _err(
            ErrorCategory.PERMISSION,
            "SCOPE_OWNED",
            f"temp scope {row['name']} was made for the {row['made_for']} module",
            "Only the module a temp scope was made for uses or discards it; the session's "
            "sweep removes the rest.",
        )
    if row["session_id"] != session:
        raise not_this_session(f"temp scope {row['name']} belongs to another session")


def lock_path(tenant: TenantContext, session: str) -> Path:
    return tenant.temp / "sessions" / f"{check_session(session)}.lock"


# -- the session locks ------------------------------------------------------------------


def hold(tenant: TenantContext, session: str) -> Path:
    """Hold `session`'s lock in this process (counted: each holder releases once). Taking
    it can wait up to LOCK_WAIT; meanwhile other sessions' locks come and go freely."""
    path = lock_path(tenant, session)
    with _guard:
        if _count_in(path):
            return path
        gate = _gates.setdefault(path, threading.Lock())
    with gate:  # a second holder waits here for the first one's take
        with _guard:
            if _count_in(path):
                return path
        fh = _take(path, session)
        with _guard:
            _held[path] = [fh, 1]
    return path


def _count_in(path: Path) -> bool:
    """One more holder of a lock this process holds already (call it inside the guard)."""
    held = _held.get(path)
    if held is None:
        return False
    held[1] += 1
    return True


def release(path: Path) -> None:
    """One holder lets go; the last one releases the lock and removes its file."""
    with _guard:
        held = _held.get(path)
        if held is None:
            return
        held[1] -= 1
        if held[1] > 0:
            return
        del _held[path]
    _drop(held[0], path)


def _take(path: Path, session: str) -> Any:
    deadline = time.monotonic() + LOCK_WAIT
    while (fh := _lock(path)) is None:
        if time.monotonic() >= deadline:
            raise _err(
                ErrorCategory.CONFLICT,
                "SESSION_IN_USE",
                f"the lock of session {session} is held by another debox process",
                "Each session sweeps with its own id (its Dispatcher's session_id); open a "
                "new session if this one was copied from another process.",
            )
        time.sleep(0.05)
    return fh


def _lock(path: Path) -> Any:
    """The lock on `path`, or None when someone holds it. The file is checked to still be
    the one at `path` (a sweep may have removed it meanwhile), else it counts as held."""
    try:
        _ensure_dir(path.parent.parent)  # a user may have deleted the tenant's temp/ folder
        _mkdirs(path.parent.parent, path.parent)
        fh = try_lock(path)
    except OSError as exc:
        raise _err(
            ErrorCategory.RESOURCE,
            "TEMP_LOCK_FAILED",
            f"the session lock could not be opened ({type(exc).__name__})",
            f"Check free disk space and the permissions of {path.parent}, then run the "
            "command again.",
        ) from None
    if fh is None:
        return None
    try:
        same = os.path.samestat(os.fstat(fh.fileno()), os.stat(path))
    except OSError:
        same = False
    if not same:
        unlock(fh)
        return None
    return fh


def _ensure_dir(path: Path) -> None:
    """The tenant's temp/ folder, made again (0700) when it was deleted: `_mkdirs` only
    makes what is below an existing root."""
    if not path.is_dir():
        path.mkdir(mode=0o700, exist_ok=True)
        path.chmod(0o700)  # mkdir's mode is masked by umask


def _drop(fh: Any, path: Path) -> None:
    """Release a lock and remove its file. POSIX removes it while still holding the lock,
    so no one locks a file that is about to go; Windows cannot remove an open file, so it
    unlocks first (a file someone opened meanwhile stays, and the next sweep removes it)."""
    if os.name != "nt":
        with contextlib.suppress(OSError):
            path.unlink()
    unlock(fh)
    if os.name == "nt":
        with contextlib.suppress(OSError):
            path.unlink()


def _held_here(path: Path) -> bool:
    with _guard:
        return path in _held


# -- temp scopes ------------------------------------------------------------------------


def create(cat: Cat, tenant: TenantContext, purpose: str, session: str, caller: str) -> dict:
    """A new temp scope for `caller`: its row first, so a crash leaves a row to sweep, not
    a folder nobody knows about."""
    _check_text(purpose, "purpose")
    name, now = new_id(), _now()
    cat.execute(
        "INSERT INTO scopes (id, name, kind, purpose, made_for, session_id, created_at, "
        "updated_at) VALUES (?, ?, 'temp', ?, ?, ?, ?, ?)",
        (name, name, purpose, caller, session, now, now),
    )
    path = temp_root(tenant) / name
    try:
        _ensure_dir(tenant.temp)
        _mkdirs(tenant.temp, path)
    except OSError as exc:
        cat.execute("DELETE FROM scopes WHERE name = ?", (name,))
        raise _err(
            ErrorCategory.RESOURCE,
            "TEMP_NOT_CREATED",
            f"the call's temp scope was not created ({type(exc).__name__})",
            f"Check free disk space and the permissions of {temp_root(tenant)}, then run "
            "the call again.",
        ) from None
    return {"scope": name, "path": str(path)}


def discard(cat: Cat, tenant: TenantContext, row: dict[str, Any]) -> Issue | None:
    """Remove a temp scope's folder, then its row. A folder that stays keeps the row,
    marked `discard_failed` with the problem, and gives a warning."""
    name = row["name"]
    if not NAME.fullmatch(name):  # never a path: only debox names temp scopes
        _failed_with(cat, name, "TEMP_BAD_NAME")
        return Issue(
            "TEMP_BAD_NAME",
            f"temp scope {name!r} has a name debox never gives one, so it was left alone",
            FIXES["TEMP_BAD_NAME"],
        )
    path = temp_root(tenant) / name
    try:
        remove_tree(path, strict=True)
    except OSError as exc:
        issue = _not_removed(name, path, exc)
        _failed_with(cat, name, issue.code)
        return issue
    cat.execute("DELETE FROM scopes WHERE name = ?", (name,))
    return None


def _not_removed(name: str, path: Path, exc: OSError) -> Issue:
    """Why `path` stayed, as a warning with its fix (never the OS message: it can quote
    paths outside debox)."""
    winerror = getattr(exc, "winerror", None)
    if winerror == 32:  # a sharing violation: a file in it is still open
        return Issue(
            "TEMP_BUSY",
            f"temp scope {name} was not removed: a file in it is still open",
            f"{path} holds a file in use (a table read from it, in a session). {FIX}",
        )
    if winerror == 5 or isinstance(exc, PermissionError):
        return Issue(
            "TEMP_ACCESS_DENIED",
            f"temp scope {name} was not removed: debox may not delete a file in it",
            f"{path}: {FIXES['TEMP_ACCESS_DENIED']}",
        )
    return Issue(
        "TEMP_DISCARD_FAILED",
        f"temp scope {name} was not removed ({type(exc).__name__})",
        f"{path}: {FIXES['TEMP_DISCARD_FAILED']}",
    )


def _failed_with(cat: Cat, name: str, problem: str) -> None:
    now = _now()
    cat.execute(
        "UPDATE scopes SET discard_failed = ?, discard_problem = ?, updated_at = ? WHERE name = ?",
        (now, problem, now, name),
    )


def sweep(
    cat: Cat, tenant: TenantContext, session: str, closing: bool
) -> tuple[dict[str, Any], list[Issue]]:
    """Discard the temp scopes of sessions that are gone, and `session`'s own when it is
    closing. A session is gone when nobody holds its lock: this process skips its own open
    sessions, and a lock another process holds fails to take."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in cat.rows("SELECT * FROM scopes WHERE kind = 'temp' ORDER BY name"):
        groups.setdefault(row["session_id"] or "", []).append(row)
    discarded: list[str] = []
    left: list[str] = []
    problems: list[Issue] = []
    gone = 0

    def drop_all(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            problem = discard(cat, tenant, row)
            if problem is None:
                discarded.append(row["name"])
            else:
                left.append(row["name"])
                problems.append(problem)

    for owner, rows in groups.items():
        if owner == session:
            if closing:
                drop_all(rows)
            continue
        if not SESSION.fullmatch(owner):  # no session can hold it: nobody will come back
            drop_all(rows)
            continue
        path = lock_path(tenant, owner)
        if _held_here(path):
            continue
        fh = _lock(path)
        if fh is None:  # open in another process
            continue
        gone += 1
        try:
            drop_all(rows)
        finally:
            _drop(fh, path)
    _remove_stale_locks(tenant, {*groups, session})
    problems += _remove_leftovers(cat, tenant)
    report = {"discarded": discarded, "left": left, "sessions_gone": gone}
    return report, problems


def _remove_leftovers(cat: Cat, tenant: TenantContext) -> list[Issue]:
    """What no row owns: a folder in temp/scopes without a row (a row is written before its
    folder and deleted after it, so a folder listed first and then found without a row is
    nobody's) and the old temp/inline folder, from before temp scopes."""
    root = temp_root(tenant)
    listed = sorted(p for p in root.iterdir() if NAME.fullmatch(p.name)) if root.is_dir() else []
    orphans = [p for p in listed if not cat.one("SELECT 1 FROM scopes WHERE name = ?", (p.name,))]
    legacy = tenant.temp / "inline"
    problems = []
    for path in [*orphans, *([legacy] if os.path.lexists(legacy) else [])]:
        try:
            _remove_entry(path)
        except OSError as exc:
            problems.append(_not_removed(path.name, path, exc))
    return problems


def _remove_entry(path: Path) -> None:
    """Remove `path`: a link or a file as itself (never what a link points at), else the
    folder tree."""
    if path.is_symlink() or path.is_junction() or path.is_file():
        path.unlink()  # on Windows this removes a folder link or junction itself, too
    else:
        remove_tree(path, strict=True)


def _remove_stale_locks(tenant: TenantContext, known: set[str]) -> None:
    """Lock files of sessions that ended with no temp scope left: removed when free."""
    folder = tenant.temp / "sessions"
    for path in sorted(folder.glob("*.lock")) if folder.is_dir() else []:
        if path.stem in known or not SESSION.fullmatch(path.stem) or _held_here(path):
            continue
        fh = _lock(path)
        if fh is not None:
            _drop(fh, path)


def failed(cat: Cat, tenant: TenantContext) -> list[dict[str, Any]]:
    """Temp scopes whose discard failed, with the problem and its fix, for storage.doctor."""
    rows = cat.rows(
        "SELECT name, made_for, session_id, discard_failed, discard_problem FROM scopes "
        "WHERE kind = 'temp' AND discard_failed IS NOT NULL ORDER BY name"
    )
    return [
        {
            "scope": r["name"],
            # a name debox never gives is not joined to a path: it could point anywhere
            "path": str(temp_root(tenant) / r["name"]) if NAME.fullmatch(r["name"]) else None,
            "made_for": r["made_for"],
            "session_id": r["session_id"],
            "failed_at": r["discard_failed"],
            "problem": r["discard_problem"] or "TEMP_BUSY",  # marked before problems were kept
            "fix": FIXES.get(r["discard_problem"] or "TEMP_BUSY", FIX),
        }
        for r in rows
    ]
