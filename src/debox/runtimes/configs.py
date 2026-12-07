"""The runtimes module's config (the runtimes spec, "The `runtimes` module")."""

from __future__ import annotations

from dataclasses import dataclass

from debox.core.config import ModuleConfig


@dataclass(frozen=True, kw_only=True)
class RuntimesConfig(ModuleConfig):
    # the runtime a call uses when none of its own fits
    default: str = "default"
    # a call installs what `default` lacks / makes `default` or an auto-* runtime; else it
    # fails with FEATURE_MISSING, naming the command that would (a pipeline's own runtime
    # is made and filled either way)
    auto_install: bool = True
    auto_create: bool = True
    # how long a runtime change waits for another change to end, and then for the calls and
    # open cursors using the runtime (in this process too), before RUNTIME_BUSY; a call
    # that needs a change waits the same way
    busy_wait_s: float = 60
    cursor_idle_s: float = 600  # an open cursor's runtime process stops after this idle time
    keep_unused_days: int = 30  # runtimes gc removes auto-* runtimes unused this long
    # days from a runtime's last build to its expiry; None or 0: runtimes never expire
    # (0 as `--expires-after 0` says it on the command line)
    expire_after_days: int | None = None
