"""The inline executor: a runtime call through the whole ticket path, in this process.

It plans the call, builds its ticket, runs `TicketRun` here (stand-ins, grants, effects) and
applies the result, with no process and no uv. Plugin tests use it through
`debox.testing.inline_session`. The ticket and the result go through their wire format
(bytes) on the way, so a call that works inline also travels to a real runtime.

A cursor (fetch_many) keeps its `TicketRun` and its temp folder until it closes: when it runs
out of rows, on `close_cursor`, or when the executor closes. Its effects are applied when it
closes, through `close_cursor`; `close()` only abandons what main's Dispatcher left open.
"""

from __future__ import annotations

import dataclasses
import logging
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from debox.contracts import BatchMessage, BatchRequest, Issue, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.runtime.apply import apply_result
from debox.runtime.executor import RuntimeCall, cursor_not_found
from debox.runtime.fetch import opens_cursor
from debox.runtime.handler import HandlerContext, Outcome
from debox.runtime.module import ModuleSpec
from debox.runtime.planner import Plan, Planner, ticket_params
from debox.runtime.ticketrun import TicketRun
from debox.runtime.wire import fields_to_json

log = logging.getLogger("debox.inline")


@dataclass(frozen=True)
class _OpenCursor:
    ticket: Ticket
    run: TicketRun
    temp: Path  # kept while the cursor is open


class InlineExecutor:
    """Runs runtime calls in this process. `context` is the executor module's context;
    `modules` are the specs the "runtime" registers (stand-ins for their main handlers)."""

    def __init__(self, context: HandlerContext, modules: Sequence[ModuleSpec]) -> None:
        self.context = context
        self.modules = tuple(modules)
        self._cursors: dict[str, _OpenCursor] = {}

    def __repr__(self) -> str:
        return f"InlineExecutor(modules={[m.name for m in self.modules]!r})"

    def execute(self, call: RuntimeCall) -> Outcome:
        temp = self._make_temp()
        try:
            outcome = self._run(call, temp)
        except DeboxError as exc:  # failed: still report a temp folder left behind
            outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
        except BaseException:  # a bug or Ctrl-C: the folder left behind is logged
            _discard(temp)
            raise
        if outcome.cursor is not None:  # an open cursor keeps its temp folder
            return outcome
        return _with(outcome, _discard(temp))

    def next_batch(self, cursor_id: str, size: int | None) -> Outcome:
        return self._serve(cursor_id, BatchRequest(size=size))

    def close_cursor(self, cursor_id: str) -> Outcome:
        return self._serve(cursor_id, BatchRequest(close=True))

    def close(self) -> None:
        """Abandon the cursors still open: close their sources and remove their temp folders,
        without their effects (main's Dispatcher closes its cursors before this)."""
        for cursor_id in list(self._cursors):
            self._abandon(cursor_id)

    # -- one call ----------------------------------------------------------------------

    def _make_temp(self) -> Path:
        # shortcut: Task 11 switches this to a storage temp scope (storage.temp_create)
        temp = self.context.tenant.temp / "inline" / new_id()
        temp.mkdir(mode=0o700, parents=True)
        return temp

    def _run(self, call: RuntimeCall, temp: Path) -> Outcome:
        request = call.request
        dispatcher = self.context.dispatcher
        # planned as the plugin, so its questions and grants carry the plugin's name
        planner = Planner(
            dispatcher._context_for(call.handler.module),
            run_id=request.run_id,
            temp_scope=str(temp),
            dry_run=getattr(request.params, "dry_run", False) is True,
        )
        plan = planner.plan(call.handler, request.params)
        ticket = plan.ticket(
            operation=request.operation,
            params=ticket_params(request.params, request.caller),
            configs=self._configs(call, plan),
            value_in=None,
            caller=request.caller,
        )
        ticket = Ticket.from_bytes(_wire("ticket", ticket.to_bytes))  # what a worker would read
        run = TicketRun(ticket, self.modules, request.value)
        if opens_cursor(call.handler):
            return self._open(request.run_id, ticket, run, temp)
        sent = run.result()
        result = RuntimeResult.from_bytes(_wire("result", sent.to_bytes))  # what it sends back
        outcome = apply_result(self.context, ticket, result)
        return dataclasses.replace(outcome, value=run.value)

    # -- cursors -----------------------------------------------------------------------

    def _serve(self, cursor_id: str, request: BatchRequest) -> Outcome:
        """One request to an open cursor, read as a worker reads it from its stdin."""
        cursor = self._cursors.get(cursor_id)
        if cursor is None:
            raise cursor_not_found(cursor_id)
        request = _request(request)
        if request.close:
            return self._close(cursor_id)
        try:
            message = _message(cursor.run.batch(request.size))
        except BaseException:  # Ctrl-C or a bug: the cursor is abandoned, its effects too
            self._abandon(cursor_id)
            raise
        table = cursor.run.value
        if not message.done:
            return Outcome(value=table, cursor=cursor_id)
        return dataclasses.replace(self._close(cursor_id), value=table)

    def _open(self, cursor_id: str, ticket: Ticket, run: TicketRun, temp: Path) -> Outcome:
        """Run a cursor's call up to its first batch; keep it open unless that was all."""
        message = _message(run.batch())
        table = run.value
        if message.done:
            return dataclasses.replace(self._finish(ticket, run), value=table)
        self._cursors[cursor_id] = _OpenCursor(ticket, run, temp)
        return Outcome(value=table, cursor=cursor_id)

    def _close(self, cursor_id: str) -> Outcome:
        cursor = self._cursors.pop(cursor_id, None)
        if cursor is None:  # closed meanwhile (it ran out, or another close took it)
            raise cursor_not_found(cursor_id)
        try:
            outcome = self._finish(cursor.ticket, cursor.run)
        finally:
            problem = _discard(cursor.temp)
        return _with(outcome, problem)

    def _finish(self, ticket: Ticket, run: TicketRun) -> Outcome:
        """Close the cursor in its "runtime" and apply its final envelope here."""
        try:
            sent = run.close()
            result = RuntimeResult.from_bytes(_wire("result", sent.to_bytes))
            return apply_result(self.context, ticket, result)
        except DeboxError as exc:
            return Outcome(Status.FAILED, errors=(Issue.from_error(exc),))

    def _abandon(self, cursor_id: str) -> None:
        """Close a cursor without applying its effects (interrupted, or main is gone)."""
        cursor = self._cursors.pop(cursor_id, None)
        if cursor is None:
            return
        try:
            cursor.run.close()
        except Exception as exc:  # a boundary: closing is best effort here, the type is logged
            log.warning("abandoned cursor %s not closed: %s", cursor_id, type(exc).__name__)
        _discard(cursor.temp)

    def _configs(self, call: RuntimeCall, plan: Plan) -> dict[str, Mapping[str, Any]]:
        """The configs of the modules whose handlers run in the runtime, nothing more."""
        dispatcher = self.context.dispatcher
        running = {call.handler.module}
        running |= {dispatcher.handler_for(c.operation).module for c in plan.children}
        return {m: fields_to_json(c) for m, c in call.configs.items() if m in running}


def _wire(what: str, encode: Callable[[], bytes]) -> bytes:
    """`encode()`, or a hinted error when a report holds a value JSON cannot carry (the
    message names the type only: the value may be sensitive)."""
    try:
        return encode()
    except (TypeError, ValueError) as exc:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "NOT_JSON",
            f"the call's {what} holds a value a runtime cannot send ({type(exc).__name__})",
            "Reports that cross to or from a runtime hold JSON values only: text, numbers, "
            "booleans, None, lists and dicts. Convert dates, decimals and bytes to text.",
        ) from None


def _discard(temp: Path) -> Issue | None:
    try:
        shutil.rmtree(temp)
    except FileNotFoundError:
        return None
    except OSError as exc:  # Windows: a file still open; the folder is left behind
        log.warning("inline temp folder %s not removed: %s", temp, type(exc).__name__)
        return Issue(
            "TEMP_NOT_REMOVED",
            f"the call's temp folder was not removed ({type(exc).__name__})",
            f"Close what still holds files in {temp}, then delete the folder.",
        )
    return None


def _request(request: BatchRequest) -> BatchRequest:
    """A batch request as a worker would read it (through its wire format)."""
    return BatchRequest.from_bytes(_wire("batch request", request.to_bytes))


def _message(message: BatchMessage) -> BatchMessage:
    """A batch message as main would read it (through its wire format)."""
    return BatchMessage.from_bytes(_wire("batch message", message.to_bytes))


def _with(outcome: Outcome, problem: Issue | None) -> Outcome:
    if problem is None:
        return outcome
    return dataclasses.replace(outcome, warnings=(*outcome.warnings, problem))
