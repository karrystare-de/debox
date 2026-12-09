"""Handler base class and lifecycle.

State machine::

    CREATED --init()--> READY --shutdown()--> STOPPED
             \\--on_init raises--> FAILED --shutdown()--> STOPPED

Subclasses implement ``on_handle`` and optionally ``on_init`` / ``on_shutdown``; the
Dispatcher calls ``init`` / ``handle`` / ``shutdown``, which enforce the transitions.
``on_shutdown`` runs for every handler whose ``on_init`` ran, even if it failed, so it must
tolerate a partial init.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from debox.contracts import DispatchResult, Issue, Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.core.tenant import TenantContext

if TYPE_CHECKING:
    from debox.dispatch.dispatcher import Dispatcher
    from debox.dispatch.planner import Planner

HandlerError = DeboxError
SafetyTier = Literal["S0", "S1", "S2"]
RunsIn = Literal["main", "runtime"]


class HandlerState(StrEnum):
    CREATED = "created"
    READY = "ready"
    FAILED = "failed"
    STOPPED = "stopped"


class HandlerStateError(RuntimeError):
    """A lifecycle method was called in a state that does not allow it."""


@dataclass(frozen=True)
class Planned:
    """How main planned a runtime call: the run it planned it as (the top-level call's, which
    a child's own `run_id` is not) and when, with main's UTC offset. A runtime fills
    `{run_id}`, `{date}` and `{time}` with these, as the plan did (`files.planned_dir`)."""

    run_id: str
    at: datetime


@dataclass(frozen=True)
class Request:
    run_id: str
    operation: str
    params: Params
    # In-process data (e.g. an Arrow table): never persisted, logged or serialized.
    value: Any = field(default=None, compare=False, repr=False)
    caller: str | None = None  # module of the handler that child-dispatched this run
    parent_run_id: str | None = None
    planned: Planned | None = None  # set inside a runtime, from the ticket: how main planned it


@dataclass(frozen=True)
class Outcome:
    """What ``on_handle`` returns; the Dispatcher wraps it into a DispatchResult."""

    status: Status = Status.SUCCESS
    report: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    warnings: tuple[Issue, ...] = ()
    errors: tuple[Issue, ...] = ()
    metrics: Mapping[str, int | float] = field(default_factory=lambda: MappingProxyType({}))
    value: Any = field(default=None, compare=False, repr=False)
    classification: str | None = None
    artifacts: tuple[str, ...] = ()
    # set by an executor only: the id of the cursor this call left open (fetch_many). The
    # Dispatcher finishes the call's run when the cursor closes, not when the call returns.
    cursor: str | None = None
    # set by an executor only: how it ran the call, under `EXECUTOR_HISTORY_KEYS` (the runtime,
    # what was installed for it, its ticket's id). The Dispatcher adds these to the report
    # under keys the handler's report does not use, and run history keeps them.
    execution: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class HandlerContext:
    """What a handler gets at init: its tenant (None for tenant commands), its module
    config and child dispatch."""

    tenant: TenantContext | None
    config: ModuleConfig
    module: str
    dispatcher: Dispatcher = field(repr=False)

    def dispatch(
        self, operation: str, /, value: Any = None, check: bool = True, **params: Any
    ) -> DispatchResult:
        """Run another operation as a child of the current run (`caller` = this module).

        A failed child raises its error as a DeboxError unless `check=False`.
        """
        res = self.dispatcher._child(self.module, operation, value, params)
        return _checked(res, check)

    def dispatch_for(
        self, module: str, operation: str, /, value: Any = None, check: bool = True, **params: Any
    ) -> DispatchResult:
        """Like `dispatch`, but with `caller=module`: the executor's module acts for a plugin.

        Only the module that provides the executor may call it.
        """
        holder = self.dispatcher.executor_module()
        if holder != self.module:
            raise DeboxError(
                ErrorCategory.PERMISSION,
                "NOT_EXECUTOR",
                f"module {self.module!r} cannot dispatch on behalf of {module!r}",
                "Only the module that provides the executor may do this; "
                "call `dispatch` to act as your own module."
                + (f" The executor is `{holder}`." if holder else ""),
            )
        return _checked(self.dispatcher._child(module, operation, value, params), check)


def _checked(res: DispatchResult, check: bool) -> DispatchResult:
    if not check:
        return res
    try:
        return res.raise_for_error()
    except DeboxError as exc:
        exc.child_run_id = res.run_id
        exc.hint = f"{exc.hint or ''} (child run {res.run_id})".lstrip()
        raise


class Handler(ABC):
    """Base class for every operation. The docstring's first line is its one-line help."""

    name: ClassVar[str]  # "<module>.<operation>"
    module: ClassVar[str]
    params_cls: ClassVar[type[Params]] = Params
    safety_tier: ClassVar[SafetyTier]
    # "main": needs only main's own dependencies; "runtime": touches a driver or a remote
    # system, so the Dispatcher hands it to an executor (routing arrives with the runtimes module)
    runs_in: ClassVar[RunsIn] = "main"
    needs_tenant: ClassVar[bool] = True  # False only for tenant commands
    hidden: ClassVar[bool] = False  # module-only: left out of the CLI, completion and facades
    # True: only a child dispatch (or the session itself) runs it; top level gets CHILD_ONLY
    child_only: ClassVar[bool] = False
    takes_value: ClassVar[bool] = False  # facades add `value=None` (in-process data)
    # set when the value is required: the hint a top-level call without one gets. Main
    # refuses it before planning (VALUE_REQUIRED): the CLI never has a value to give. A
    # child call is not refused (its caller hands the value over when it runs).
    value_required: ClassVar[str | None] = None
    # True: `Session.run` returns the in-process value (an Arrow table, a Cursor), not Rows/Item
    returns_value: ClassVar[bool] = False
    # True: the value is a small table that goes with the report (files.show's preview); the
    # CLI prints it after the report and --json adds its rows, as it does a fetch's
    previews: ClassVar[bool] = False
    # True: a call leaves a cursor open (a module's fetch_many); its run ends when it closes
    opens_cursor: ClassVar[bool] = False
    recorded: ClassVar[bool] = True  # False: kept out of run history (reads of the history)
    # report keys kept in run history, scalars only; the rest of a report is never stored
    history_keys: ClassVar[tuple[str, ...]] = ()

    def __init__(self) -> None:
        self.state = HandlerState.CREATED
        self._context: HandlerContext | None = None

    @property
    def context(self) -> HandlerContext:
        if self._context is None:
            raise HandlerStateError(f"{self.name}: context is only available after init()")
        return self._context

    def init(self, context: HandlerContext) -> None:
        if self.state is not HandlerState.CREATED:
            raise HandlerStateError(f"{self.name}: cannot init while {self.state.value}")
        self._context = context
        try:
            self.on_init(context)
        except BaseException:
            self.state = HandlerState.FAILED
            raise
        self.state = HandlerState.READY

    def handle(self, request: Request) -> Outcome:
        if self.state is not HandlerState.READY:
            raise HandlerStateError(f"{self.name}: cannot handle while {self.state.value}")
        return self.on_handle(request)

    def shutdown(self) -> None:
        """Idempotent; runs on_shutdown once if on_init ran (even if it failed)."""
        if self.state in (HandlerState.STOPPED, HandlerState.CREATED):
            self.state = HandlerState.STOPPED
            return
        self.state = HandlerState.STOPPED
        self.on_shutdown()

    @classmethod  # noqa: B027 - optional hook
    def plan(cls, params: Params, planner: Planner) -> None:
        """Optional (runtime operations): tell main's planner what a call needs, see Planner."""

    def on_init(self, context: HandlerContext) -> None:  # noqa: B027 - optional hook
        """Optional: check config and drivers, open long-lived resources."""

    @abstractmethod
    def on_handle(self, request: Request) -> Outcome:
        """Do the work for one request."""

    def on_shutdown(self) -> None:  # noqa: B027 - optional hook
        """Optional: close resources. Must tolerate a partial init."""
