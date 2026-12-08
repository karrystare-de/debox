"""Running one ticket the way a runtime does, in this process.

`TicketRun` builds a worker-mode Dispatcher for the ticket's tenant (no catalogs, no files:
`TenantContext.for_runtime`). The runtime handlers of the given modules are registered as
themselves; every main-side handler is replaced by a **stand-in** with the same name and
params, which never runs the real handler:
- a call the ticket answered gets the stored report;
- a write the ticket deferred is recorded as an `Effect` (its allocated params filled with
  main's ids) and returns `{"deferred": true, **ids}` at once; each grant allows one write;
- anything else is refused (NOT_GRANTED) by the Dispatcher before it runs.

Stand-ins are not recorded in run history: main records the real calls, the questions when
it planned and the effects when it applies them. Child runs of runtime operations are kept
in a `BufferedRunStore` and sent back in the result.

A plain call runs with `result()`. A call that opens a cursor (fetch_many) is served with
`batch(size)`, whose first call runs it up to its first batch, and `close()`, which cancels
the source and returns the final envelope. Either way the runtime's Dispatcher stays open only
as long as the call or the cursor does.
"""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar

from debox.contracts import (
    BatchMessage,
    DispatchResult,
    Effect,
    Issue,
    RuntimeResult,
    Status,
    Ticket,
)
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import TenantContext
from debox.dispatch.dispatcher import Dispatcher, unexpected
from debox.dispatch.fetch import SourceCursor, opens_cursor
from debox.dispatch.grants import BufferedRunStore, Grants, not_granted
from debox.dispatch.handler import Handler, Outcome, Request
from debox.dispatch.module import ModuleSpec
from debox.dispatch.planner import call_of
from debox.dispatch.wire import fields_from_json, to_json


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
        # a cursor's state between batches: the open Dispatcher, the opening call's result,
        # its source, a failure while reading it, and the final envelope once closed
        self._worker: Dispatcher | None = None
        self._opened: DispatchResult | None = None
        self._cursor: SourceCursor | None = None
        self._failure: Issue | None = None
        self._final: RuntimeResult | None = None

    def __repr__(self) -> str:
        return f"TicketRun({self.ticket!r})"

    def result(self) -> RuntimeResult:
        """Run the ticket's call, close the runtime's Dispatcher, and return the envelope."""
        self._use()
        dispatcher = self._dispatcher()
        try:
            res = self._run(dispatcher, cursor=False)
        finally:
            problems = dispatcher.close()
        self.value = res.value
        return self._envelope(res.to_dict(), problems)

    # -- a cursor ----------------------------------------------------------------------

    def batch(self, size: int | None = None) -> BatchMessage:
        """The cursor's next batch, up to `size` rows (default: the call's own size), in
        `value`. The first call runs the ticket's call (fetch_many) up to its first batch,
        of the call's own size. Once `done`, serve no more: call `close()`."""
        if self._opened is None:
            return self._open()
        if self._final is not None:
            raise _closed(self.ticket)
        cursor = self._cursor
        if cursor is None or cursor.done or self._failure is not None:
            self.value = cursor.empty() if cursor is not None else None
            return BatchMessage(0, None, True)
        try:
            table = cursor.take(size)
        except DeboxError as exc:  # the source failed: the cursor is done, the call FAILED
            self._failure = Issue.from_error(exc)
        except Exception as exc:  # a bug in the module: report the type only
            self._failure = unexpected(exc, self.ticket.operation, self.ticket.run_id)
        if self._failure is not None:
            self.value = cursor.empty()
            return BatchMessage(0, None, True)
        self.value = table
        return BatchMessage(table.num_rows, None, cursor.done)

    def close(self) -> RuntimeResult:
        """Close the cursor: cancel its source if rows are left, close the runtime's
        Dispatcher, and return the final envelope (effects, child runs, and the cursor's
        `rows` and `batches`). A second call returns the same envelope."""
        if self._final is not None:
            return self._final
        opened, dispatcher = self._opened, self._worker
        if opened is None or dispatcher is None:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "CURSOR_NOT_OPEN",
                f"ticket {self.ticket.ticket_id} has no open cursor to close",
                "Call batch() first: it runs the call and opens the cursor.",
            )
        outcome = opened.to_dict()
        try:
            if self._cursor is not None:
                final = self._cursor.close()
                outcome["report"] = {**outcome["report"], **final.report}
                outcome["metrics"] = {**outcome["metrics"], **final.metrics}
                outcome["warnings"] += [w.to_dict() for w in final.warnings]
        except DeboxError as exc:  # its report failed: still send the effects back
            self._failure = self._failure or Issue.from_error(exc)
        except Exception as exc:  # a bug in the module: report the type only
            self._failure = self._failure or unexpected(
                exc, self.ticket.operation, self.ticket.run_id
            )
        finally:
            problems = dispatcher.close()
        if self._failure is not None:
            outcome["status"] = Status.FAILED.value
            outcome["errors"].append(self._failure.to_dict())
        self.value = None
        self._final = self._envelope(outcome, problems)
        return self._final

    def _open(self) -> BatchMessage:
        self._use()
        dispatcher = self._dispatcher()
        try:
            res = self._run(dispatcher, cursor=True)
        except BaseException:
            dispatcher.close()
            raise
        self._worker, self._opened = dispatcher, res
        if isinstance(res.value, SourceCursor):
            self._cursor = res.value
            self.value = res.value.first
            return BatchMessage(self.value.num_rows, None, res.value.done)
        self.value = None  # it failed before the source opened
        return BatchMessage(0, None, True)

    def _use(self) -> None:
        if self._used:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "TICKET_USED",
                f"ticket {self.ticket.ticket_id} has already run",
                "A ticket runs once: plan the call again for a new one.",
            )
        self._used = True

    def _envelope(self, outcome: dict[str, Any], problems: Sequence[Issue]) -> RuntimeResult:
        """The result main gets. An outcome JSON cannot carry (a date or a Decimal in the
        report) fails the call with NOT_JSON, but the effects the runtime already accepted
        and its child runs still go back: main applies and records them as usual."""
        outcome["warnings"] += [p.to_dict() for p in problems]
        operation = self.ticket.operation
        try:
            outcome["report"] = to_json(outcome["report"], f"the report of {operation}")
            sent = to_json(outcome, f"the result of {operation}")
        except DeboxError as exc:  # NOT_JSON: the type is named, never the value
            failed = {
                **outcome,
                "status": Status.FAILED.value,
                "report": {},
                "metrics": {},
                "errors": [*outcome["errors"], Issue.from_error(exc).to_dict()],
            }
            sent = to_json(failed)
        return RuntimeResult(
            ticket_id=self.ticket.ticket_id,
            outcome=sent,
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
                "its path as `staged` (or `from_file`) instead of a value.",
            )
        grant = self._grants.use(call.module, call.operation, call.params)
        params = {**call.params, **grant.ids}  # allocated params carry main's ids
        self._effects.append(Effect(call.module, call.operation, params))
        return Outcome(report={"deferred": True, **grant.ids})

    def _run(self, dispatcher: Dispatcher, cursor: bool) -> DispatchResult:
        t = self.ticket
        try:
            cls = dispatcher.handler_for(t.operation)
            if opens_cursor(cls) != cursor:
                raise DeboxError(
                    ErrorCategory.INTERNAL,
                    "WRONG_TICKET_MODE",
                    f"{t.operation} {'opens no' if cursor else 'opens a'} cursor",
                    "Serve a cursor with batch() and close(), any other call with result().",
                )
            params = fields_from_json(cls.params_cls, t.params)
        except DeboxError as exc:
            return DispatchResult(
                t.run_id, t.operation, Status.FAILED, errors=(Issue.from_error(exc),)
            )
        return dispatcher.dispatch(t.operation, self._value_in, **params)


def fail_result(result: RuntimeResult, issue: Issue) -> RuntimeResult:
    """The envelope with its call failed by `issue` (its value could not be sent back); its
    effects and child runs still go back, so main applies and records them."""
    outcome = dict(result.outcome)
    outcome["status"] = Status.FAILED.value
    outcome["errors"] = [*outcome["errors"], issue.to_dict()]
    return dataclasses.replace(result, outcome=outcome)


def _closed(ticket: Ticket) -> DeboxError:
    return DeboxError(
        ErrorCategory.INTERNAL,
        "BATCH_AFTER_CLOSE",
        f"the cursor of ticket {ticket.ticket_id} is closed",
        "A closed cursor serves no more batches; open a new one with <module>.fetch_many.",
    )
