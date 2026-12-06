"""debox-echo: a test plugin that proves runtime routing; never installed for users."""

from __future__ import annotations

from debox.core.config import ModuleConfig
from debox.runtime import ModuleSpec
from debox_echo.handlers import HANDLERS

MODULE = ModuleSpec("echo", ModuleConfig, HANDLERS, artifact_types=("echo",))

__all__ = ["MODULE"]
