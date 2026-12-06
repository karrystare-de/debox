"""Running one ticket the way a runtime does, in this process.

`TicketRun` builds a worker-mode Dispatcher for the ticket's tenant (no catalogs, no files:
`TenantContext.for_runtime`). The runtime handlers of the given modules are registered as
themselves; every main-side handler is replaced by a **stand-in** with the same name and
params, which never runs the real handler:
- a call the ticket answered gets the stored report;
- a write the ticket deferred is recorded as an `Effect` and returns
  `{"deferred": true, **ids}` at once;
- anything else is refused (NOT_GRANTED) by the Dispatcher before it runs.

Stand-ins are not recorded in run history: main records the real calls, the questions when
it planned and the effects when it applies them. Child runs of runtime operations are kept
in a `BufferedRunStore` and sent back in the result.
"""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar

from debox.contracts import DispatchResult, Effect, Issue, RuntimeResult, Status, Ticket
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import TenantContext
from debox.runtime.dispatcher import Dispatcher
from debox.runtime.grants import BufferedRunStore, Grants, not_granted
from debox.runtime.handler import Handler, Outcome, Request
from debox.runtime.module import ModuleSpec
from debox.runtime.planner import call_of, fields_from_json, to_json


class StandIn(Handler):
    """Base of the stand-ins: answers a main-side operation inside a runtime from the ticket."""

    runs_in = "main"
    recorded = False  # main records the real call: the question when planning, or the effect
    answer: ClassVar[Callable[[Request], Outcome]]

    def on_handle(self, request: Request) -> Outcome:
        return type(self).answer(request)


class TicketRun:
    """One single-use ticket, run in this process with only what it grants."""

    def __init__(self, ticket: Ticket, modules: Sequence[ModuleSpec], value: Any = None) -> None:
        self.ticket = ticket
        self.value: Any = None  # the call's in-process output, once `result()` ran
        self._value_in = value
        self._modules = tuple(modules)
        self._grants = Grants.from_ticket(ticket)
        self._store = BufferedRunStore()
        self._effects: list[Effect] = []
        self._used = False

    def __repr__(self) -> str:
        return f"TicketRun({self.ticket!r})"

    def result(self) -> RuntimeResult:
        """Run the ticket's call, close the runtime's Dispatcher, and return the envelope."""
        if self._used:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "TICKET_USED",
                f"ticket {self.ticket.ticket_id} has already run",
                "A ticket runs once: plan the call again for a new one.",
            )
        self._used = True
        dispatcher = self._dispatcher()
        try:
            res = self._run(dispatcher)
        finally:
            problems = dispatcher.close()
        self.value = res.value
        outcome = res.to_dict()
        outcome["warnings"] += [p.to_dict() for p in problems]
        return RuntimeResult(
            ticket_id=self.ticket.ticket_id,
            outcome=to_json(outcome),
            child_runs=self._store.records(),
            effects=tuple(self._effects),
        )

    # -- the runtime's Dispatcher ------------------------------------------------------

    def _dispatcher(self) -> Dispatcher:
        t = self.ticket
        if not t.temp:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "TICKET_WITHOUT_TEMP",
                f"ticket {t.ticket_id} has no temp scope",
                "Plan runtime calls with a temp scope: Planner(..., temp_scope=<path>).",
            )
        tenant = TenantContext.for_runtime(t.tenant, t.environment or None, Path(t.temp))
        dispatcher = Dispatcher(tenant, self._configs(), self._store, grants=self._grants)
        try:
            for spec in self._modules:
                dispatcher.register(self._worker_spec(spec))
        except BaseException:
            dispatcher.close()
            raise
        return dispatcher

    def _configs(self) -> dict[str, ModuleConfig]:
        sent = self.ticket.configs
        return {
            s.name: s.config_cls.from_dict(fields_from_json(s.config_cls, sent[s.name]))
            for s in self._modules
            if s.name in sent
        }

    def _worker_spec(self, spec: ModuleSpec) -> ModuleSpec:
        handlers = tuple(h if h.runs_in == "runtime" else self._stand_in(h) for h in spec.handlers)
        # no executor and no run store inside a runtime: runtime operations run right here
        return dataclasses.replace(spec, handlers=handlers, executor=None, run_store=None)

    def _stand_in(self, real: type[Handler]) -> type[Handler]:
        attrs = {
            "__doc__": real.__doc__,
            "__module__": __name__,
            "name": real.name,
            "module": real.module,
            "params_cls": real.params_cls,
            "safety_tier": real.safety_tier,
            "needs_tenant": real.needs_tenant,
            "hidden": real.hidden,
            "takes_value": real.takes_value,
            "answer": staticmethod(self._answer),
        }
        return type(f"{real.__name__}StandIn", (StandIn,), attrs)

    def _answer(self, request: Request) -> Outcome:
        caller = request.caller
        if caller is None:  # the Dispatcher refuses this first; never answer a top-level call
            raise not_granted(self._grants.module, request.operation)
        call = call_of(caller, request.operation, request.params)
        kind, grant = self._grants.find(call.module, call.operation, call.params)
        if kind == "answer":
            return Outcome(report=copy.deepcopy(dict(grant.report)))
        if kind != "deferred":
            raise not_granted(caller, request.operation)
        if request.value is not None:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "VALUE_NOT_DEFERRABLE",
                f"{request.operation} was deferred with an in-process value, which main "
                "cannot receive",
                "Write the data into the call's temp folder (context.tenant.temp) and pass "
                "its path as `from_file` instead of a value.",
            )
        self._effects.append(Effect(call.module, call.operation, call.params))
        return Outcome(report={"deferred": True, **grant.ids})

    def _run(self, dispatcher: Dispatcher) -> DispatchResult:
        t = self.ticket
        try:
            cls = dispatcher.handler_for(t.operation)
            params = fields_from_json(cls.params_cls, t.params)
        except DeboxError as exc:
            return DispatchResult(
                t.run_id, t.operation, Status.FAILED, errors=(Issue.from_error(exc),)
            )
        return dispatcher.dispatch(t.operation, self._value_in, **params)
