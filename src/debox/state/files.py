"""Small file helpers shared by areas that write user-chosen files."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from debox.contracts import ErrorCategory
from debox.runtime import HandlerError
from debox.state.guard import ensure_outside_worktree


def write_new(path: Path, document: Mapping[str, Any]) -> Path:
    """Write JSON to a new file (mode 0600) outside any worktree; never overwrite."""
    path = ensure_outside_worktree(Path(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise HandlerError(
            ErrorCategory.INVALID_INPUT,
            "FILE_EXISTS",
            f"{path.name} already exists; choose a new path.",
        ) from exc
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(document, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return path
