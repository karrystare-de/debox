"""debox-files: files into Arrow. CSV, JSON, JSON Lines, Parquet, Excel and XML files read
from a storage scope or from outside debox, through the fetch verbs."""

from __future__ import annotations

from debox.dispatch import ModuleSpec
from debox_files import handlers
from debox_files.configs import FilesConfig

# owns_scope=False: files reads the scopes a person names, through storage, and keeps nothing
MODULE = ModuleSpec("files", FilesConfig, handlers.HANDLERS)

__all__ = ["MODULE"]
