"""Deleting folder trees that may hold a git repo: git writes its object files read-only,
and on Windows a read-only file can't be deleted until it is made writable."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _writable_retry(func: Callable[..., Any], path: str, exc: BaseException) -> None:
    if not isinstance(exc, PermissionError):
        raise exc
    try:
        mode = os.lstat(path).st_mode  # the entry itself, never a link's target
    except FileNotFoundError:
        return  # gone meanwhile
    if not stat.S_ISLNK(mode):  # a link is retried as is: chmod would change its target
        os.chmod(path, stat.S_IMODE(mode) | stat.S_IWRITE | stat.S_IREAD
                 | (stat.S_IEXEC if stat.S_ISDIR(mode) else 0))  # fmt: skip
    func(path)  # a second failure propagates


def remove_tree(path: Path, *, strict: bool = False) -> bool:
    """Remove `path` and everything under it; a missing path is fine. Read-only entries
    are made writable and retried. Returns False when something stayed, or raises the
    error with `strict=True`."""
    try:
        shutil.rmtree(path, onexc=_writable_retry)
    except FileNotFoundError:
        pass
    except OSError:
        if strict:
            raise
        return False
    return True
