"""Runtimes module: the environments runtime operations run in, made through storage, and
the executor that runs every runtime call in one of them (`RuntimeExecutor`)."""

from debox.dispatch import ModuleSpec
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.doctor import HANDLERS as DOCTOR
from debox.runtimes.executor import RuntimeExecutor
from debox.runtimes.explain import HANDLERS as EXPLAIN
from debox.runtimes.handlers import HANDLERS
from debox.runtimes.maintenance import HANDLERS as MAINTENANCE

MODULE = ModuleSpec(
    "runtimes",
    RuntimesConfig,
    HANDLERS + MAINTENANCE + EXPLAIN + DOCTOR,
    owns_scope=True,
    artifact_types=("runtime",),
    executor=RuntimeExecutor,
)
