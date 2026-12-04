"""Introspection handlers: let a caller discover supported operations (docs/architecture.md)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from debox.modules.database.adapter import CAPABILITIES
from debox.runtime import Handler, Outcome, Request

if TYPE_CHECKING:
    from debox.modules.database import AdapterRegistry
    from debox.runtime import Dispatcher


class ListOperations(Handler):
    name = "system.operations"

    def __init__(self, dispatcher: Dispatcher, adapters: AdapterRegistry | None = None) -> None:
        super().__init__()
        self._dispatcher = dispatcher
        self._adapters = adapters

    def on_handle(self, request: Request) -> Outcome:
        operations = self._dispatcher.operations()
        return Outcome(
            metrics={"operations": len(operations)},
            report={
                "operations": operations,
                "handlers": {h.name: h.state.value for h in self._dispatcher.handlers()},
                "safety_tiers": {op: self._dispatcher.safety_tier(op) for op in operations},
                # Database platforms and the capabilities each adapter provides.
                "platforms": {
                    adapter.platform: [c for c in CAPABILITIES if adapter.capability(c)]
                    for adapter in (self._adapters or ())
                },
            },
        )
