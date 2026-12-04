"""Built-in handlers and the registry used by the CLI.

Feature areas (e.g. ``debox.oracle.handlers``) expose a ``register(dispatcher)``
function; ``build_dispatcher`` calls each one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from debox.handlers.system import ListOperations
from debox.oracle import handlers as oracle
from debox.runtime import Dispatcher


def build_dispatcher(settings: Mapping[str, Any] | None = None) -> Dispatcher:
    dispatcher = Dispatcher(settings)
    dispatcher.register(ListOperations.name, lambda: ListOperations(dispatcher))
    oracle.register(dispatcher)
    return dispatcher


__all__ = ["build_dispatcher"]
