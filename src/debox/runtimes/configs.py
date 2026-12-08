"""The runtimes module's config (the design, "The `runtimes` module (main)")."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.runtimes.common import check_name

# the waits a thread can be given (`threading.TIMEOUT_MAX`): above 0, and at most this
WAITS = ("busy_wait_s", "cursor_idle_s")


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

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in WAITS:
            seconds = getattr(self, name)
            if not 0 < seconds <= threading.TIMEOUT_MAX:  # NaN is refused too
                raise _bad_wait(name, seconds)
        if self.keep_unused_days < 0:
            raise _bad_days("keep_unused_days", self.keep_unused_days, "0 or more")
        if self.expire_after_days is not None and self.expire_after_days < 0:
            raise _bad_days("expire_after_days", self.expire_after_days, "0 or more, or None")
        try:
            check_name(self.default)
        except DeboxError as exc:  # the name rule, said as the config's
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_CONFIG",
                f"RuntimesConfig.default: {exc.message}",
                exc.hint,
            ) from None


def _bad_days(name: str, days: int, allowed: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "INVALID_CONFIG",
        f"RuntimesConfig.{name} is {days}, which is not a number of days",
        f"Set {name} to {allowed}.",
    )


def _bad_wait(name: str, seconds: float) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "INVALID_CONFIG",
        f"RuntimesConfig.{name} is {seconds!r} seconds, which no wait can be",
        f"Set {name} to a number of seconds above 0 and at most {threading.TIMEOUT_MAX:g}.",
    )
