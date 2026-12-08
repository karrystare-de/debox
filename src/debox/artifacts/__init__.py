"""Artifacts module: the registry of things debox made, linked to each other and to runs."""

from debox.artifacts.handlers import HANDLERS
from debox.core.config import ModuleConfig
from debox.dispatch import ModuleSpec

MODULE = ModuleSpec("artifacts", ModuleConfig, HANDLERS)
