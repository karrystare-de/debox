"""Vault module: connection profiles per tenant, their secrets in the OS keyring, and the
answers the planner and storage rely on (`vault.resolve`, `vault.secret`, `vault.secret_env`).

Its light part (everything outside `types/`) imports with only `debox` installed: every runtime
loads this module (its handlers become stand-ins there), and `keyring` loads only when a
handler starts in main."""

from __future__ import annotations

from debox.dispatch import ModuleSpec
from debox.vault.configs import VaultConfig
from debox.vault.doctor import HANDLERS as DOCTOR
from debox.vault.exports import HANDLERS as EXPORTS
from debox.vault.handlers import ARTIFACT_TYPE, HANDLERS

MODULE = ModuleSpec(
    "vault", VaultConfig, HANDLERS + EXPORTS + DOCTOR, artifact_types=(ARTIFACT_TYPE,)
)
