"""Runtimes module: the environments runtime operations run in, made through storage."""

from debox.runtime import ModuleSpec
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.handlers import HANDLERS

MODULE = ModuleSpec(
    "runtimes", RuntimesConfig, HANDLERS, owns_scope=True, artifact_types=("runtime",)
)
