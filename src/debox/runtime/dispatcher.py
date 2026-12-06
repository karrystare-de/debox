"""The Dispatcher: the single entry point that runs handlers for one tenant.

- Modules register their handlers through a ModuleSpec; handlers start lazily, once.
- Params are parsed into the handler's `params_cls` before `on_handle`.
- Refusals before a handler runs (unknown operation, bad params, archived tenant, ...) come
  back as a failed result and are not recorded: nothing ran.
- Runs are recorded through the injected RunStore; a failing store never fails the run.
- Unexpected exceptions become INTERNAL with the exception type only: driver messages can
  carry DSNs or bound values.
- `close()` shuts down every handler whose init ran, newest first.
"""

from __future__ import annotations

import difflib
import logging
import threading
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

from debox.contracts import DispatchResult, Issue, Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params, parse
from debox.core.tenant import HINT_ENV, TenantContext
from debox.runtime.handler import Handler, HandlerContext, Outcome, Request, SafetyTier
from debox.runtime.module import ModuleSpec

log = logging.getLogger("debox.dispatcher")

MAX_DEPTH = 8  # child dispatch nesting; deeper means a cycle
SAFETY_TIERS = ("S0", "S1", "S2")


class RunStore(Protocol):
    """Run history (implemented by the `runs` module). `request.value` is never persisted;
    sanitize params with `debox.core.params.sanitize` before storing."""

    def started(self, request: Request, *, module: str, safety_tier: str) -> None: ...

    def finished(self, result: DispatchResult) -> None: ...

    def cancelled(self, run_id: str, reason: str) -> None: ...


class NullRunStore:
    """Records nothing (tests, tenant commands)."""

    def started(self, request: Request, *, module: str, safety_tier: str) -> None:
        pass

    def finished(self, result: DispatchResult) -> None:
        pass

    def cancelled(self, run_id: str, reason: str) -> None:
        pass


@dataclass(frozen=True)
class OperationInfo:
    name: str
    module: str
    safety_tier: SafetyTier
    help: str
    params_cls: type[Params]
    needs_tenant: bool


def _err(category: ErrorCategory, code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(category, code, message, hint)


class Dispatcher:
    def __init__(
        self,
        tenant: TenantContext | None,
        configs: Mapping[str, ModuleConfig],
        run_store: RunStore,
    ) -> None:
        self.tenant = tenant
        self._configs = dict(configs)
        self._store = run_store
        self._lock = threading.RLock()
        self._specs: dict[str, ModuleSpec] = {}
        self._ops: dict[str, type[Handler]] = {}
        self._ready: dict[str, Handler] = {}
        self._started: list[Handler] = []  # every handler whose init ran, in start order
        self._runs: ContextVar[tuple[str, ...]] = ContextVar(f"debox-runs-{id(self)}", default=())
        self._closed = False

    # -- registry ---------------------------------------------------------------------

    def register(self, spec: ModuleSpec) -> None:
        with self._lock:
            if spec.name in self._specs:
                raise _err(
                    ErrorCategory.INTERNAL,
                    "MODULE_EXISTS",
                    f"module {spec.name!r} is already registered",
                    "Register each module once per dispatcher.",
                )
            cfg = self._configs.get(spec.name)
            if cfg is not None and not isinstance(cfg, spec.config_cls):
                raise _err(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_CONFIG",
                    f"config for module {spec.name!r} is a {type(cfg).__name__}",
                    f"Pass a {spec.config_cls.__name__} for module `{spec.name}`.",
                )
            names = set()
            for h in spec.handlers:
                if getattr(h, "module", None) != spec.name:
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "HANDLER_MODULE_MISMATCH",
                        f"handler {h.__name__} has module {getattr(h, 'module', None)!r}",
                        f"Set `module = {spec.name!r}` on {h.__name__}.",
                    )
                if getattr(h, "safety_tier", None) not in SAFETY_TIERS:
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "INVALID_SAFETY_TIER",
                        f"handler {h.__name__} has safety_tier {getattr(h, 'safety_tier', None)!r}",
                        f"Set `safety_tier` to one of: {', '.join(SAFETY_TIERS)}.",
                    )
                if h.name in self._ops or h.name in names:
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "OPERATION_EXISTS",
                        f"operation {h.name!r} is already registered",
                        "Give each handler a unique `<module>.<operation>` name.",
                    )
                names.add(h.name)
            self._specs[spec.name] = spec
            self._ops.update({h.name: h for h in spec.handlers})

    def operations(self) -> list[OperationInfo]:
        """Every registered operation with its one-line help (for the CLI and completion)."""
        with self._lock:
            return [
                OperationInfo(
                    h.name,
                    h.module,
                    h.safety_tier,
                    next(iter((h.__doc__ or "").strip().splitlines()), ""),
                    h.params_cls,
                    h.needs_tenant,
                )
                for _, h in sorted(self._ops.items())
            ]

    # -- dispatch ---------------------------------------------------------------------

    def dispatch(
        self,
        operation: str,
        /,
        value: Any = None,
        *,
        caller: str | None = None,
        parent_run_id: str | None = None,
        from_cli: bool = False,
        **raw: Any,
    ) -> DispatchResult:
        """Run `operation` with keyword params. `value` is in-process input (e.g. an Arrow
        table) that is never recorded. Never raises DeboxError: failures are in the result."""
        run_id = new_id()
        runs = self._runs.get()
        try:
            cls = self._preflight(operation, depth=len(runs))
            params = parse(cls.params_cls, raw, from_cli=from_cli, caller=caller)
        except DeboxError as exc:
            return DispatchResult(run_id, operation, Status.FAILED, errors=(Issue.from_error(exc),))
        request = Request(run_id, operation, params, value, caller, parent_run_id)
        self._record("started", request, module=cls.module, safety_tier=cls.safety_tier)
        token = self._runs.set((*runs, run_id))
        try:
            try:
                outcome = self._acquire(cls).handle(request)
                if not isinstance(outcome, Outcome):
                    raise TypeError("on_handle must return an Outcome")
            except DeboxError as exc:
                outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
            except Exception as exc:  # a bug in a handler: report the type only
                outcome = Outcome(
                    Status.FAILED,
                    errors=(
                        Issue(
                            "UNEXPECTED_ERROR",
                            f"{type(exc).__name__} in {operation}",
                            f"This is a bug in debox; report it with run id {run_id}.",
                            ErrorCategory.INTERNAL,
                        ),
                    ),
                )
            result = _result(run_id, operation, outcome)
            self._record("finished", result)
            return result
        except BaseException as exc:  # Ctrl-C, SIGTERM: the run did not finish
            self._record("cancelled", run_id, type(exc).__name__)
            raise
        finally:
            self._runs.reset(token)

    def _child(
        self, module: str, operation: str, value: Any, params: dict[str, Any]
    ) -> DispatchResult:
        runs = self._runs.get()
        parent = runs[-1] if runs else None
        return self.dispatch(operation, value, caller=module, parent_run_id=parent, **params)

    def _preflight(self, operation: str, depth: int) -> type[Handler]:
        if self._closed:
            raise _err(
                ErrorCategory.INTERNAL,
                "DISPATCHER_CLOSED",
                "this dispatcher has been closed",
                "Open a new session.",
            )
        cls = self._ops.get(operation)
        if cls is None:
            raise self._unknown(operation)
        if cls.needs_tenant and self.tenant is None:
            raise _err(
                ErrorCategory.INVALID_INPUT,
                "TENANT_REQUIRED",
                f"{operation} runs inside a tenant and none is open",
                "Pass --tenant NAME, or create one: debox tenant create NAME" + HINT_ENV,
            )
        if cls.needs_tenant and self.tenant.archived and cls.safety_tier != "S0":
            raise _err(
                ErrorCategory.PERMISSION,
                "TENANT_ARCHIVED",
                f"tenant {self.tenant.name!r} is archived; {operation} would change it",
                f"debox tenant unarchive {self.tenant.name}",
            )
        if depth > MAX_DEPTH:
            raise _err(
                ErrorCategory.INTERNAL,
                "DISPATCH_TOO_DEEP",
                f"{operation}: child dispatch nested deeper than {MAX_DEPTH}",
                "An operation probably calls itself in a cycle; check its child dispatches.",
            )
        return cls

    def _unknown(self, operation: str) -> DeboxError:
        mod = operation.split(".")[0]
        mods = sorted({n.split(".")[0] for n in self._ops})
        if mod not in mods:
            near = difflib.get_close_matches(mod, mods, n=1)
            return _err(
                ErrorCategory.NOT_FOUND,
                "UNKNOWN_MODULE",
                f"unknown module {mod!r}",
                (f"Did you mean `{near[0]}`? " if near else "")
                + f"Modules: {', '.join(mods) or '(none registered)'}.",
            )
        ops = sorted(n for n in self._ops if n.split(".")[0] == mod)
        near = difflib.get_close_matches(operation, ops, n=1)
        return _err(
            ErrorCategory.NOT_FOUND,
            "UNKNOWN_OPERATION",
            f"unknown operation {operation!r}",
            (f"Did you mean `{near[0]}`? " if near else "")
            + f"Operations in `{mod}`: {', '.join(ops)}.",
        )

    def _acquire(self, cls: type[Handler]) -> Handler:
        """The handler for `cls`, initialized on first use. A failed init is retried on the
        next dispatch with a fresh instance; the failed one is still shut down at close()."""
        with self._lock:
            handler = self._ready.get(cls.name)
            if handler is not None:
                return handler
            config = self._configs.get(cls.module)
            if config is None:
                config = self._specs[cls.module].config_cls()
            handler = cls()
            self._started.append(handler)
            try:
                handler.init(HandlerContext(self.tenant, config, cls.module, self))
            except DeboxError:
                raise
            except Exception as exc:
                raise _err(
                    ErrorCategory.INTERNAL,
                    "HANDLER_INIT_FAILED",
                    f"{type(exc).__name__} while starting {cls.name}",
                    "Check the module's config and drivers (debox doctor), then retry.",
                ) from exc
            self._ready[cls.name] = handler
            return handler

    def _record(self, event: str, *args: Any, **kwargs: Any) -> None:
        try:
            getattr(self._store, event)(*args, **kwargs)
        except Exception as exc:  # history must never break the run itself
            log.warning("run history: %s failed (%s)", event, type(exc).__name__)

    # -- shutdown ---------------------------------------------------------------------

    def close(self) -> list[Issue]:
        """Shut down every started handler, newest first. Idempotent; returns problems."""
        with self._lock:
            self._closed = True
            handlers, self._started = self._started[::-1], []
            self._ready.clear()
        problems = []
        for h in handlers:
            try:
                h.shutdown()
            except Exception as exc:
                problems.append(
                    Issue(
                        "SHUTDOWN_FAILED",
                        f"{h.name}: {type(exc).__name__} during shutdown",
                        "Resources may still be open; restart the process if files stay locked.",
                        ErrorCategory.INTERNAL,
                    )
                )
        return problems

    def __enter__(self) -> Dispatcher:
        return self

    def __exit__(self, *exc_info: object) -> None:
        for issue in self.close():
            log.warning("%s", issue.message)


def _result(run_id: str, operation: str, o: Outcome) -> DispatchResult:
    errors = o.errors
    if o.status is Status.FAILED and not errors:
        errors = (
            Issue(
                "FAILED_WITHOUT_ERROR",
                f"{operation} failed without saying why",
                f"This is a bug in debox; report it with run id {run_id}.",
                ErrorCategory.INTERNAL,
            ),
        )
    return DispatchResult(
        run_id,
        operation,
        o.status,
        report=o.report,
        warnings=o.warnings,
        errors=errors,
        metrics=o.metrics,
        value=o.value,
        classification=o.classification,
        artifacts=o.artifacts,
    )
