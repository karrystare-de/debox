"""The runtimes module's config (the runtimes spec, "The `runtimes` module")."""

from __future__ import annotations

from dataclasses import dataclass

from debox.core.config import ModuleConfig


@dataclass(frozen=True, kw_only=True)
class RuntimesConfig(ModuleConfig):
    # the runtime a call uses when none of its own fits
    default: str = "default"
    # a call whose runtime lacks a feature installs it / makes a runtime for it (else the
    # call fails with FEATURE_MISSING, naming the runtimes install command)
    auto_install: bool = True
    auto_create: bool = True
    busy_wait_s: float = 60  # how long a call waits for a runtime another process changes
    cursor_idle_s: float = 600  # an open cursor's runtime process stops after this idle time
    keep_unused_days: int = 30  # runtimes gc removes auto-* runtimes unused this long
    # days from a runtime's last build to its expiry; None: runtimes never expire
    expire_after_days: int | None = None
