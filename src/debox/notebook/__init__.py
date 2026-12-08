"""Notebook module: the main workspace, JupyterLab with debox, in the `notebooks` scope
(which this module owns)."""

from debox.core.config import ModuleConfig
from debox.dispatch import ModuleSpec
from debox.notebook.handlers import HANDLERS

MODULE = ModuleSpec("notebook", ModuleConfig, HANDLERS, owns_scope=True, scope="notebooks")
