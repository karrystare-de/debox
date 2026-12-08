"""Storage module: scopes (folders, lakes, projects) under the tenant's files/."""

from debox.dispatch import ModuleSpec
from debox.storage.configs import StorageConfig
from debox.storage.handlers import HANDLERS

MODULE = ModuleSpec(
    "storage",
    StorageConfig,
    HANDLERS,
    owns_scope=False,
    artifact_types=("scope", "project", "lake"),
)
