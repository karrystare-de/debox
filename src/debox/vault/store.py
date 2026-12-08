"""Where profile secrets are kept: the `SecretStore` protocol, and how the vault names an entry.

The vault's catalog never holds a secret. A profile with a secret has one entry in the store:
service `debox/<tenant>`, key the profile's id: a name added again after an archive is a new
profile with a new id, so an old entry never answers for it. Archive deletes the entry (nothing
reads an archived profile's secret). The default store is the OS keyring
(`types/keyring/store.py`, main's extra), imported only when a handler starts; a runtime never
imports it.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

SERVICE = "debox"


@runtime_checkable
class SecretStore(Protocol):
    """Keeps secrets by (service, key). Implementations never log or echo a value, and turn
    their own failures into a DeboxError that names the store, never the value."""

    def get(self, service: str, key: str) -> str | None:
        """The secret, or None when there is no entry."""
        ...

    def set(self, service: str, key: str, value: str) -> None:
        """Keep `value`, replacing an entry there is."""
        ...

    def delete(self, service: str, key: str) -> None:
        """Forget the entry; no entry is no error."""
        ...

    def unusable(self) -> str | None:
        """Why the store can keep no secret (for `vault doctor`; never a value), or None when
        it can."""
        ...


def service_for(tenant: str) -> str:
    """The store service of a tenant's profile secrets: `debox/<tenant>`."""
    return f"{SERVICE}/{tenant}"


def default_store() -> SecretStore:
    """The OS keyring. Its module (and `keyring`, lazily inside it) loads only here."""
    from debox.vault.types.keyring.store import KeyringStore

    return KeyringStore()
