"""``StorageProvider``: how handlers get a scope to write into.

Injected by ``build_dispatcher(storage=...)`` like adapters and profiles, so tests can
root it anywhere. ``home`` defaults to the dispatcher's ``DEBOX_HOME``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox.state import paths

from .scope import Scope, open_scope


class StorageProvider:
    def __init__(self, home: Path | None = None) -> None:
        self._home = home

    def home(self, settings: Mapping[str, Any] | None = None) -> Path:
        return Path(self._home) if self._home is not None else paths.home(settings)

    def scope(
        self, settings: Mapping[str, Any] | None, name: str, *, create: bool = False, **record
    ) -> Scope:
        return open_scope(self.home(settings), name, create=create, **record)

    def for_run(
        self,
        settings: Mapping[str, Any] | None,
        operation: str,
        run_id: str,
        scope: str | None = None,
    ) -> Scope:
        """The named scope, or a fresh ``<area>/<yyyy-mm-dd>/<run_id[:8]>`` one."""
        name = scope or "/".join(
            (operation.split(".")[0], datetime.now(UTC).strftime("%Y-%m-%d"), run_id[:8].lower())
        )
        return self.scope(
            settings, name, create=True, purpose=operation, created_by=f"{operation} {run_id}"
        )
