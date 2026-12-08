"""Connector configs: which module owns a platform, and `<module>.connector_schema`.

A module that connects to something lists its `ConnectorConfig` classes in
`ModuleSpec.connector_configs` (platform -> class) and adds `connector_schema_handler(name)` to
its handlers, like `FetchHandler.verbs()`: one core implementation, never a copy per plugin.
The operation checks a profile's connector values where the class lives (`from_dict`, with the
core's close-name hint), so the vault checks them by child dispatch, never by importing a
plugin. `platform_owners` is the one owner lookup: the planner and the vault both use it.
"""

from __future__ import annotations

import difflib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from debox.core.config import ConnectorConfig, describe_config
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.dispatch.handler import Handler, Outcome, Request
from debox.dispatch.module import ModuleSpec
from debox.dispatch.wire import to_json


@dataclass(frozen=True, kw_only=True)
class ConnectorSchemaParams(Params):
    platform: str = field(
        metadata={"help": "The platform, e.g. oracle.", "positional": True, "complete": "platform"}
    )
    values: Mapping[str, Any] | None = field(
        default=None,
        metadata={"help": "Connector values to check (a profile's `connector`); none: only list."},
    )


class ConnectorSchema(Handler):
    """List a platform's connector fields; with `values`, check them (vault.add, vault.edit)."""

    params_cls = ConnectorSchemaParams
    safety_tier = "S0"
    hidden = True  # the vault's child; a person sees the fields in vault errors and docs

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        configs = own_configs(self.context.dispatcher.modules(), self.module)
        cls = configs.get(p.platform)
        if cls is None:
            raise _unknown(self.module, p.platform, sorted(configs))
        if p.values is not None:
            cls.from_dict(p.values)  # INVALID_CONFIG naming the field, with a close name
        fields = to_json(describe_config(cls), f"the fields of {cls.__name__}")
        return Outcome(report={"platform": p.platform, "fields": fields})


def connector_schema_handler(module: str) -> type[Handler]:
    """`<module>.connector_schema`, for a module's `ModuleSpec.handlers`."""
    attrs = {
        "__doc__": ConnectorSchema.__doc__,
        "__module__": __name__,
        "name": f"{module}.connector_schema",
        "module": module,
    }
    return type(f"ConnectorSchema_{module}", (ConnectorSchema,), attrs)


def own_configs(modules: Sequence[ModuleSpec], module: str) -> Mapping[str, type[ConnectorConfig]]:
    """Module `module`'s connector configs (platform -> class)."""
    spec = next((s for s in modules if s.name == module), None)
    return {} if spec is None else spec.connector_configs


def platform_owners(modules: Sequence[ModuleSpec], platform: str, profile: str) -> list[ModuleSpec]:
    """The modules whose connector configs hold `platform`, the platform of profile `profile`;
    PROFILE_PLATFORM_UNOWNED, naming the owned platforms (a close one first), when none does."""
    owners = [s for s in modules if platform in s.connector_configs]
    if owners:
        return owners
    owned = sorted({p for s in modules for p in s.connector_configs})
    near = difflib.get_close_matches(platform, owned, n=1) if isinstance(platform, str) else []
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "PROFILE_PLATFORM_UNOWNED",
        f"profile {profile!r} has platform {platform!r}, which no installed plugin provides",
        (f"Did you mean `{near[0]}`? " if near else "")
        + "Install or enable the plugin that provides this platform, or fix the profile's "
        "platform." + (f" Platforms available: {', '.join(owned)}." if owned else ""),
    )


def _unknown(module: str, platform: str, known: list[str]) -> DeboxError:
    near = difflib.get_close_matches(platform, known, n=1)
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "UNKNOWN_PLATFORM",
        f"module {module!r} has no platform {platform!r}",
        (f"Did you mean `{near[0]}`? " if near else "")
        + f"Platforms of `{module}`: {', '.join(known) or '(none)'}.",
    )
