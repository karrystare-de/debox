"""Runs module: the per-tenant run history every dispatch is recorded in."""

from debox.core.config import ModuleConfig
from debox.runs.catalog import RunHistory
from debox.runs.handlers import HANDLERS
from debox.runtime import ModuleSpec

MODULE = ModuleSpec("runs", ModuleConfig, HANDLERS, run_store=RunHistory)
