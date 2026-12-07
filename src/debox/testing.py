"""Helpers for tests of debox and its plugins.

`inline_session` is how a plugin's unit tests run its operations: through the Dispatcher and
the whole ticket path (planner, ticket, stand-ins, grants, effects, run history), in this
process, with no runtime to build. See plugins/README.md, "Tests".
"""

from __future__ import annotations

from collections.abc import Sequence

from debox import modules as registry
from debox.core.config import ModuleConfig
from debox.core.tenant import debox_home, resolve_tenant, tenant_statuses
from debox.runtime import HandlerContext, InlineExecutor, ModuleSpec
from debox.session import Session

EXECUTOR_MODULE = "runtimes"


def inline_session(
    tenant: str = "t", *, modules: Sequence[ModuleSpec] = (), **configs: ModuleConfig
) -> Session:
    """A session for `tenant` (created in DEBOX_HOME if missing) with the managing modules,
    `modules`, and a stand-in `runtimes` module whose executor runs every runtime call
    inline. `configs` are per-module configs, as for `debox.session()`.

        with inline_session(modules=(debox_echo.MODULE,)) as s:
            assert s.echo.say(text="hi")["text"] == "hi"
    """
    # the stand-in replaces the real runtimes module, which is never registered here
    managing = tuple(m for m in registry.MODULES if m.name != EXECUTOR_MODULE)
    home = debox_home()
    if tenant not in tenant_statuses(home):
        with Session(None, record=False, _modules=managing) as admin:
            admin.dispatch("tenant.create", name=tenant).raise_for_error()
    specs = (*managing, *modules)

    def executor(context: HandlerContext) -> InlineExecutor:
        return InlineExecutor(context, specs)

    runtimes = ModuleSpec(EXECUTOR_MODULE, ModuleConfig, (), executor=executor)
    return Session(resolve_tenant(home, tenant), configs, _modules=(*specs, runtimes))
