"""Where debox keeps its state: ``DEBOX_HOME``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from debox.state.guard import ensure_outside_worktree


def home(settings: Mapping[str, Any] | None = None) -> Path:
    """``settings["home"]``, then ``$DEBOX_HOME``, then ``~/.debox``; never in a worktree."""
    raw = (settings or {}).get("home") or os.environ.get("DEBOX_HOME") or "~/.debox"
    return ensure_outside_worktree(Path(raw))
