"""The executor: what runs a `runs_in="runtime"` operation for main's Dispatcher.

One module provides it through `ModuleSpec.executor` (the `runtimes` module; tests use
`debox.testing.inline_session`). The Dispatcher builds it once, on the first runtime call,
hands it every runtime call as a `RuntimeCall`, and closes it with the Dispatcher.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from debox.core.config import ModuleConfig
from debox.runtime.handler import Handler, Outcome, Request


@dataclass(frozen=True)
class RuntimeCall:
    """One runtime call: the parsed request, the handler class to plan it with, and the
    module configs main was given (the executor sends those the runtime needs)."""

    request: Request
    handler: type[Handler]
    configs: Mapping[str, ModuleConfig] = field(repr=False)


class Executor(Protocol):
    def execute(self, call: RuntimeCall) -> Outcome:
        """Plan the call, run it with only what its ticket grants, and apply its effects."""
        ...

    def next_batch(self, cursor_id: str, size: int | None) -> Outcome:
        """The next batch of an open cursor (fetch_many)."""
        ...

    def close_cursor(self, cursor_id: str) -> Outcome:
        """Close an open cursor and apply its effects."""
        ...

    def close(self) -> None:
        """Release everything the executor holds (open cursors, workers, temp scopes)."""
        ...
