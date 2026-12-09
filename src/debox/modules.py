"""Every module the session and CLI register; it grows each phase.

`MANAGING` holds debox's own modules. `MODULES` adds the first-party plugins, which main
installs through its `main` extra. A runtime installs debox with no extras and only the
plugins its call uses, so the worker reads `MANAGING` and loads a plugin by its name: reading
`MANAGING` imports no plugin, because `MODULES` is built when it is first read.
"""

from __future__ import annotations

import importlib
from typing import Any

from debox.artifacts import MODULE as ARTIFACTS
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import ModuleSpec
from debox.notebook import MODULE as NOTEBOOK
from debox.runs import MODULE as RUNS
from debox.runtimes import MODULE as RUNTIMES
from debox.storage import MODULE as STORAGE
from debox.tenants import MODULE as TENANTS
from debox.vault import MODULE as VAULT

MANAGING: tuple[ModuleSpec, ...] = (TENANTS, STORAGE, NOTEBOOK, RUNS, ARTIFACTS, VAULT, RUNTIMES)
# the plugins main installs with its `main` extra, by module name (package debox_<name>)
FIRST_PARTY: tuple[str, ...] = ("dataset", "files")


def __getattr__(name: str) -> Any:
    """`MODULES`: `MANAGING` and the first-party plugins, imported on the first read."""
    if name != "MODULES":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    modules = (*MANAGING, *(_plugin(p) for p in FIRST_PARTY))
    globals()["MODULES"] = modules  # later reads find it here, without this hook
    return modules


def _plugin(name: str) -> ModuleSpec:
    """The MODULE of first-party plugin `name` (package `debox_<name>`); NOT_INSTALLED, with
    how to install it, when main was installed without it."""
    package = f"debox_{name}"
    try:
        return importlib.import_module(package).MODULE
    except ModuleNotFoundError as exc:
        if exc.name != package:  # the plugin is there; something it imports is not
            raise
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NOT_INSTALLED",
            f"the {name} plugin (debox-{name}) is not installed",
            "Main installs its first-party plugins with the `main` extra: uv sync --extra main "
            "(in a checkout: uv sync --all-packages --all-extras)",
        ) from None
