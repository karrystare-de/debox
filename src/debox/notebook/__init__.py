"""Notebook module: the main workspace, JupyterLab with debox, in the `notebooks` scope
(which this module owns)."""

from debox.core.config import ModuleConfig
from debox.notebook.handlers import HANDLERS
from debox.runtime import ModuleSpec

MODULE = ModuleSpec("notebook", ModuleConfig, HANDLERS, owns_scope=True, scope="notebooks")
