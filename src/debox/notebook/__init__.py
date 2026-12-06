"""Notebook module: the main workspace, JupyterLab with debox, in the `notebook` scope."""

from debox.core.config import ModuleConfig
from debox.notebook.handlers import HANDLERS
from debox.runtime import ModuleSpec

MODULE = ModuleSpec("notebook", ModuleConfig, HANDLERS, owns_scope=True, scope="notebooks")
