"""Helpers for tests of debox and its plugins.

`inline_session` is how a plugin's unit tests run its operations: through the Dispatcher and
the whole ticket path (planner, ticket, stand-ins, grants, effects, run history), in this
process, with no runtime to build. See plugins/README.md, "Tests".

Its vault keeps secrets in a `MemorySecrets`, never the OS keyring; `add_profile` adds a
connection profile through `vault.add`, as a person would.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from debox import modules as registry
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import check_name, debox_home, resolve_tenant, tenant_statuses
from debox.dispatch import HandlerContext, InlineExecutor, ModuleSpec
from debox.dispatch.explain import Explain
from debox.session import Session

EXECUTOR_MODULE = "runtimes"
VAULT_MODULE = "vault"


class Secrets(Protocol):
    """Where the vault keeps secrets: `debox.vault.store.SecretStore`, restated because
    debox.testing (a root) reaches the vault only through its MODULE."""

    def get(self, service: str, key: str) -> str | None: ...

    def set(self, service: str, key: str, value: str) -> None: ...

    def delete(self, service: str, key: str) -> None: ...

    def unusable(self) -> str | None: ...


class MemorySecrets:
    """A vault `SecretStore` in memory: `entries` maps (service, key) to the secret, for a
    test to look at. Share one between sessions to keep their secrets."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}

    def __repr__(self) -> str:  # never a value
        return f"MemorySecrets({len(self.entries)} entries)"

    def get(self, service: str, key: str) -> str | None:
        return self.entries.get((service, key))

    def set(self, service: str, key: str, value: str) -> None:
        self.entries[(service, key)] = value

    def delete(self, service: str, key: str) -> None:
        self.entries.pop((service, key), None)

    def unusable(self) -> str | None:
        return None  # memory always keeps


class InlineExplain(Explain):
    """Show what a call would do, without running it: the grants it would get, by name.

    The stand-in for `runtimes explain`: calls run inline here, so it names no runtime and
    nothing to install. Never values; nothing is made or fetched."""

    name = f"{EXECUTOR_MODULE}.explain"
    module = EXECUTOR_MODULE


def inline_session(
    tenant: str = "t",
    *,
    modules: Sequence[ModuleSpec] = (),
    environment: str | None = None,
    secrets: Secrets | None = None,
    **configs: ModuleConfig,
) -> Session:
    """A session for `tenant` (created in DEBOX_HOME if missing) with every module
    `debox.modules` lists, `modules`, and a stand-in `runtimes` module whose executor runs
    every runtime call inline (its `runtimes.explain` plans a call as `debox runtimes
    explain` does, without the runtime part). A module in both (a first-party plugin's MODULE) is
    registered once; another module with a listed name is MODULE_EXISTS.
    `environment` is the session's, as `debox.session(environment=...)`. The vault
    keeps secrets in `secrets` (a `SecretStore`; default a new `MemorySecrets`) unless its
    config in `configs` names a store. `configs` are per-module configs, as for
    `debox.session()`.

        with inline_session(modules=(debox_echo.MODULE,)) as s:
            assert s.echo.say(text="hi")["text"] == "hi"
    """
    if environment is not None:
        check_name(environment, "environment")
    # the stand-in replaces the real runtimes module, which is never registered here
    managing = tuple(m for m in registry.MODULES if m.name != EXECUTOR_MODULE)
    specs = _with_modules(managing, modules)  # before the tenant: a refusal leaves none
    home = debox_home()
    if tenant not in tenant_statuses(home):
        with Session(None, record=False, _modules=managing) as admin:
            admin.dispatch("tenant.create", name=tenant).raise_for_error()

    def executor(context: HandlerContext) -> InlineExecutor:
        return InlineExecutor(context, specs)

    runtimes = ModuleSpec(EXECUTOR_MODULE, ModuleConfig, (InlineExplain,), executor=executor)
    context = resolve_tenant(home, tenant)
    if environment is not None:
        context = dataclasses.replace(context, environment=environment)
    configs = _with_secrets(dict(configs), specs, secrets)
    return Session(context, configs, _modules=(*specs, runtimes))


def _with_modules(
    listed: Sequence[ModuleSpec], modules: Sequence[ModuleSpec]
) -> tuple[ModuleSpec, ...]:
    """`listed`, then each of `modules` not in it yet. The same spec again is skipped (a
    plugin's tests pass its MODULE, which debox.modules lists too); a different spec with a
    name already taken would replace a real module, so it is refused."""
    specs = list(listed)
    for spec in modules:
        taken = next((s for s in specs if s.name == spec.name), None)
        if taken is None:
            specs.append(spec)
        elif taken is not spec:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "MODULE_EXISTS",
                f"inline_session already has a module {spec.name!r}, and this is another one",
                f"debox.modules lists {spec.name!r}: pass its own MODULE or leave it out, "
                f"and set its config with inline_session({spec.name}=...). A test module "
                "needs a name of its own.",
            )
    return tuple(specs)


def _with_secrets(
    configs: dict[str, ModuleConfig], specs: Sequence[ModuleSpec], secrets: Secrets | None
) -> dict[str, ModuleConfig]:
    """`configs`, with the vault's store set to `secrets` (or a new MemorySecrets) when its
    config names none."""
    vault = next((s for s in specs if s.name == VAULT_MODULE), None)
    if vault is None:
        return configs
    config = configs.get(VAULT_MODULE) or vault.config_cls()
    if getattr(config, "secret_store", None) is not None:
        if secrets is not None:
            raise TypeError("give the vault's store once: `secrets=` or its config's")
        return configs
    store = MemorySecrets() if secrets is None else secrets
    configs[VAULT_MODULE] = dataclasses.replace(config, secret_store=store)
    return configs


def add_profile(
    session: Session,
    name: str,
    platform: str,
    *,
    secret: str | None = None,
    settings: Mapping[str, Any] | None = None,
    connector: Mapping[str, Any] | None = None,
    tag: str | None = None,
    **params: Any,
) -> Mapping[str, Any]:
    """Add connection profile `name` on `platform` through `vault.add`; its report (never the
    secret). A platform is owned by a registered module (`ModuleSpec.connector_configs`)."""
    return (
        session.dispatch(
            "vault.add",
            name=name,
            platform=platform,
            secret=secret,
            settings=dict(settings or {}),
            connector=dict(connector or {}),
            tag=tag,
            **params,
        )
        .raise_for_error()
        .report
    )
