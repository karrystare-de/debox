"""Runtimes module: the environments runtime operations run in, made through storage, and
the executor that runs every runtime call in one of them (`RuntimeExecutor`)."""

from debox.runtime import ModuleSpec
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.executor import RuntimeExecutor
from debox.runtimes.handlers import HANDLERS

MODULE = ModuleSpec(
    "runtimes",
    RuntimesConfig,
    HANDLERS,
    owns_scope=True,
    artifact_types=("runtime",),
    executor=RuntimeExecutor,
)
