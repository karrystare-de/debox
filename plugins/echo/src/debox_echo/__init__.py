"""debox-echo: a test plugin that proves runtime routing; never installed for users."""

from __future__ import annotations

from debox.dispatch import FetchConfig, ModuleSpec
from debox_echo.configs import EchoConnector
from debox_echo.handlers import HANDLERS

MODULE = ModuleSpec(
    "echo",
    FetchConfig,
    HANDLERS,
    artifact_types=("echo",),
    connector_configs={"echo": EchoConnector},
)

__all__ = ["MODULE"]
