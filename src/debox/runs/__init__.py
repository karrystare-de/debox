"""Runs module: the per-tenant run history every dispatch is recorded in."""

from debox.core.config import ModuleConfig
from debox.dispatch import ModuleSpec
from debox.runs.catalog import RunHistory
from debox.runs.handlers import HANDLERS

MODULE = ModuleSpec("runs", ModuleConfig, HANDLERS, run_store=RunHistory)
