"""The echo test plugin's connector config (light: no driver)."""

from __future__ import annotations

from dataclasses import dataclass, field

from debox.core.config import ConnectorConfig


@dataclass(frozen=True, kw_only=True)
class EchoConnector(ConnectorConfig):
    """The `echo` platform: a profile on it gives tests a real owner and real checks."""

    greeting: str = field(default="hi", metadata={"help": "A word the platform carries."})
    retries: int = field(default=0, metadata={"help": "A number, for the type checks."})
