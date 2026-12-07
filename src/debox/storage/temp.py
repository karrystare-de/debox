"""Temp scopes: one folder per runtime call, `temp/scopes/<id>/`, made and removed by
storage's child-only operations for the executor (the runtimes spec, "Temp scopes").

Each temp scope belongs to the session that made it. A session holds an OS lock on
`temp/sessions/<session>.lock` from its first temp operation until storage shuts down with
the session, and the OS drops it when the process dies. A sweep discards the temp scopes of
every session whose lock nobody holds (it ended or crashed), and the sweeping session's own
when it closes. A folder that cannot be removed (on Windows, a file still open in it) keeps
its row, marked `discard_failed`, for the next sweep; storage.doctor lists it.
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
from debox.storage.scopes import Cat, _check_text, _err, _mkdirs, _now, temp_root, try_lock, unlock

SESSION = re.compile(r"^[0-9A-Za-z]{1,64}$")  # a session id is a name, never a path
NAME = re.compile(r"^[0-9A-Z]{26}$")  # a temp scope is named by its id
LOCK_WAIT = 2.0  # seconds `hold` retries a lock a sweep is testing or a session releasing
FIX = "Close the session that holds it; the next debox command sweeps it."

_held: dict[Path, list[Any]] = {}  # this process's session locks: path -> [handle, holders]
_guard = threading.Lock()


def check_session(session: str) -> str:
    if not SESSION.fullmatch(session):
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "`session` must be a session id (letters and digits), not a path",
            "Pass the calling Dispatcher's session_id.",
        )
    return session


def lock_path(tenant: TenantContext, session: str) -> Path:
    return tenant.temp / "sessions" / f"{check_session(session)}.lock"


# -- the session locks ------------------------------------------------------------------


def hold(tenant: TenantContext, session: str) -> Path:
    """Hold `session`'s lock in this process (counted: each holder releases once)."""
    path = lock_path(tenant, session)
    with _guard:
        held = _held.get(path)
        if held is not None:
            held[1] += 1
            return path
        _held[path] = [_take(path, session), 1]
    return path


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
    _mkdirs(path.parent.parent, path.parent)
    fh = try_lock(path)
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
    marked `discard_failed`, and gives a warning."""
    name = row["name"]
    if not NAME.fullmatch(name):  # never a path: only debox names temp scopes
        return Issue(
            "TEMP_DISCARD_FAILED",
            f"temp scope {name!r} has a name debox never gives one, so it was left alone",
            "Remove its row by hand from the tenant's storage catalog (catalogs/storage.sqlite).",
        )
    path = temp_root(tenant) / name
    try:
        remove_tree(path, strict=True)
    except OSError as exc:
        now = _now()
        cat.execute(
            "UPDATE scopes SET discard_failed = ?, updated_at = ? WHERE name = ?",
            (now, now, name),
        )
        if getattr(exc, "winerror", None) in (5, 32):
            return Issue(
                "TEMP_BUSY",
                f"temp scope {name} was not removed: a file in it is still open",
                f"{path} holds a file in use (a table read from it, in a session). {FIX}",
            )
        return Issue(
            "TEMP_DISCARD_FAILED",
            f"temp scope {name} was not removed ({type(exc).__name__})",
            f"Check the permissions of {path}; the next debox command sweeps it again.",
        )
    cat.execute("DELETE FROM scopes WHERE name = ?", (name,))
    return None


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
    report = {"discarded": discarded, "left": left, "sessions_gone": gone}
    return report, problems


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
    """Temp scopes whose discard failed, for storage.doctor."""
    rows = cat.rows(
        "SELECT name, made_for, session_id, discard_failed FROM scopes "
        "WHERE kind = 'temp' AND discard_failed IS NOT NULL ORDER BY name"
    )
    return [
        {
            "scope": r["name"],
            "path": str(temp_root(tenant) / r["name"]),
            "made_for": r["made_for"],
            "session_id": r["session_id"],
            "failed_at": r["discard_failed"],
        }
        for r in rows
    ]
