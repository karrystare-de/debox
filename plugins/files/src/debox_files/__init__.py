"""debox-files: files into Arrow and back. CSV, JSON, JSON Lines, Parquet, Excel and XML files
read from a storage scope or from outside debox, through the fetch verbs; an Arrow table
written to a scope as Parquet or CSV (`files.write`)."""

from __future__ import annotations

from debox.dispatch import ModuleSpec
from debox_files import handlers
from debox_files.configs import FilesConfig
from debox_files.facade import FilesFacade

# owns_scope=False: files reads and writes the scopes a person names, through storage, and
# keeps nothing
MODULE = ModuleSpec("files", FilesConfig, handlers.HANDLERS, facade=FilesFacade)

__all__ = ["MODULE"]
