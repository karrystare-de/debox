"""Tenants module: the global tenant list and its commands."""

from debox.core.config import ModuleConfig
from debox.dispatch import ModuleSpec
from debox.tenants.handlers import HANDLERS

MODULE = ModuleSpec("tenants", ModuleConfig, HANDLERS)
