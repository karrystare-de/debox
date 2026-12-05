"""Storage scopes: persistent, searchable folders that keep tool files inside debox."""

from .provider import StorageProvider
from .scope import Scope, open_scope

__all__ = ["Scope", "StorageProvider", "open_scope"]
