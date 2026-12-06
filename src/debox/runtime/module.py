"""ModuleSpec: what every module exports as `MODULE`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from debox.core.config import ConnectorConfig, ModuleConfig
from debox.runtime.handler import Handler


@dataclass(frozen=True)
class ModuleSpec:
    name: str
    config_cls: type[ModuleConfig]
    handlers: tuple[type[Handler], ...]
    owns_scope: bool = False
    scope: str | None = None  # its scope's top-level name when owns_scope (default: name)
    artifact_types: tuple[str, ...] = ()
    connector_configs: Mapping[str, type[ConnectorConfig]] = MappingProxyType({})
    # the module keeping run history: tenant -> its RunStore (the session injects it)
    run_store: Callable[[Any], Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "connector_configs", MappingProxyType(dict(self.connector_configs))
        )
