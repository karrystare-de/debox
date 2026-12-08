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
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch.handler import Handler, Outcome, Request


@dataclass(frozen=True)
class RuntimeCall:
    """One runtime call: the parsed request, the handler class to plan it with, and the
    module configs main was given (the executor sends those the runtime needs)."""

    request: Request
    handler: type[Handler]
    configs: Mapping[str, ModuleConfig] = field(repr=False)


class Executor(Protocol):
    """Cursors: a call that opens one (`fetch.opens_cursor`) returns its first batch with
    `Outcome.cursor` set to the cursor's id, the call's run id, while the cursor stays open.
    Each next step returns its batch the same way; the step that closes the cursor (it ran
    out of rows, or `close_cursor`) returns the final outcome, effects applied, with
    `cursor` None. An unknown id raises CURSOR_NOT_FOUND (`cursor_not_found`).

    A failed step whose `cursor` is still set leaves the cursor open for main's Dispatcher
    to close. An executor that ends a cursor on its own (a runtime's idle watch) never
    applies its effects there: it hands the id, with why, to `Dispatcher.release_cursor`,
    and the Dispatcher closes it through `close_cursor` at its next safe point."""

    def execute(self, call: RuntimeCall) -> Outcome:
        """Plan the call, run it with only what its ticket grants, and apply its effects."""
        ...

    def next_batch(self, cursor_id: str, size: int | None) -> Outcome:
        """The next batch of an open cursor (fetch_many); `size` None: the cursor's own."""
        ...

    def close_cursor(self, cursor_id: str) -> Outcome:
        """Close an open cursor: cancel its source and apply its effects."""
        ...

    def close(self) -> None:
        """Release everything the executor holds (open cursors, workers, temp scopes)."""
        ...


def cursor_not_found(cursor_id: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "CURSOR_NOT_FOUND",
        f"no open cursor {cursor_id!r}",
        "Open one with <module>.fetch_many. A cursor closes when it runs out of rows, when "
        "it is closed, when its session ends, and in a runtime when it gets no request for "
        "cursor_idle_s (the runtimes config, 600 s by default).",
    )
