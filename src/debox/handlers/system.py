"""Introspection handlers: let a caller discover supported operations (docs/architecture.md)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from debox.runtime import Handler, Outcome, Request

if TYPE_CHECKING:
    from debox.runtime import Dispatcher


class ListOperations(Handler):
    name = "system.operations"

    def __init__(self, dispatcher: Dispatcher) -> None:
        super().__init__()
        self._dispatcher = dispatcher

    def on_handle(self, request: Request) -> Outcome:
        operations = self._dispatcher.operations()
        return Outcome(
            metrics={"operations": len(operations)},
            report={
                "operations": operations,
                "handlers": {h.name: h.state.value for h in self._dispatcher.handlers()},
            },
        )
