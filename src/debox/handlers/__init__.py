"""Built-in handlers and the registry used by the CLI.

Dependencies are injected here: database handlers receive an ``AdapterRegistry``,
so tests and embedders can pass their own adapters (or fakes) to
``build_dispatcher(adapters=...)``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from debox.databases import AdapterRegistry
from debox.databases import handlers as databases
from debox.handlers.system import ListOperations
from debox.runtime import Dispatcher


def default_adapters() -> AdapterRegistry:
    """Every built-in database adapter. Drivers are only imported when used."""
    from debox.oracle.adapter import OracleAdapter

    return AdapterRegistry([OracleAdapter()])


def build_dispatcher(
    settings: Mapping[str, Any] | None = None,
    *,
    adapters: AdapterRegistry | None = None,
) -> Dispatcher:
    registry = adapters if adapters is not None else default_adapters()
    dispatcher = Dispatcher(settings)
    dispatcher.register(ListOperations.name, lambda: ListOperations(dispatcher, registry))
    databases.register(dispatcher, registry)
    return dispatcher


__all__ = ["build_dispatcher", "default_adapters"]
