"""Keep debox state out of Git worktrees.

Git holds fresh source only (CLAUDE.md). Anything debox writes, such as snapshots,
datasets, exports, backups or the state directory itself, must live outside every
Git worktree, so it can never be committed by accident.
"""

from __future__ import annotations

from pathlib import Path

from debox.contracts import ErrorCategory
from debox.runtime import HandlerError


def worktree_root(path: Path) -> Path | None:
    """The enclosing Git worktree of ``path`` (``.git`` dir or file), if any."""
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def ensure_outside_worktree(path: Path) -> Path:
    """Return the resolved ``path``, or refuse it if it lies inside a Git worktree."""
    resolved = path.expanduser().resolve()
    root = worktree_root(resolved)
    if root is not None:
        raise HandlerError(
            ErrorCategory.INVALID_INPUT,
            "PATH_IN_SOURCE_TREE",
            f"{resolved} is inside the Git worktree at {root}; debox state and outputs "
            "must live outside source control.",
        )
    return resolved
