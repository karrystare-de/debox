"""The vault's module config (the design, "Vault and connectors")."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from debox.core.config import Classification, ModuleConfig
from debox.vault.store import SecretStore


def _by_environment() -> dict[str, Classification]:
    return {"prod": "confidential", "uat": "internal", "dev": "internal"}


@dataclass(frozen=True, kw_only=True)
class VaultConfig(ModuleConfig):
    # A new profile's classification when `vault.add` is given none, by its tag; a tag missing
    # here, and an untagged profile, get `internal`.
    classification_by_environment: Mapping[str, Classification] = field(
        default_factory=_by_environment
    )
    # Where secrets are kept: None is the OS keyring (main's extra). Set from Python only (a
    # test's memory store, debox.testing.MemorySecrets): the CLI can't give an object.
    secret_store: SecretStore | None = field(default=None, compare=False, repr=False)
