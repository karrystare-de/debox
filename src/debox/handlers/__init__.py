"""Built-in handlers and the registry used by the CLI.

Dependencies are injected here: database handlers receive an ``AdapterRegistry``
and a ``ProfileResolver``, so tests and embedders can pass their own adapters (or fakes) to
``build_dispatcher(adapters=...)``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from debox.handlers.system import ListOperations
from debox.modules.database import AdapterRegistry
from debox.modules.database import handlers as database_handlers
from debox.registry import handlers as registry_handlers
from debox.runtime import Dispatcher
from debox.state import init as state_init
from debox.vault import handlers as vault_handlers
from debox.vault.profiles import VaultResolver


def default_adapters() -> AdapterRegistry:
    """Every built-in database adapter. Drivers are only imported when used."""
    from debox.modules.database.types.oracle.adapter import OracleAdapter

    return AdapterRegistry([OracleAdapter()])


def build_dispatcher(
    settings: Mapping[str, Any] | None = None,
    *,
    adapters: AdapterRegistry | None = None,
    profiles: database_handlers.ProfileResolver | None = None,
) -> Dispatcher:
    """``profiles`` resolves ``profile=`` for ``db.*``; the default reads the vault."""
    registry = adapters if adapters is not None else default_adapters()
    dispatcher = Dispatcher(settings)
    dispatcher.register(ListOperations.name, lambda: ListOperations(dispatcher, registry))
    database_handlers.register(
        dispatcher, registry, profiles if profiles is not None else VaultResolver()
    )
    state_init.register(dispatcher)
    vault_handlers.register(dispatcher, registry)
    registry_handlers.register(dispatcher)
    return dispatcher


__all__ = ["build_dispatcher", "default_adapters"]
