"""The inline executor: a runtime call through the whole ticket path, in this process.

It plans the call, builds its ticket, runs `TicketRun` here (stand-ins, grants, effects) and
applies the result, with no process and no uv. Plugin tests use it through
`debox.testing.inline_session`. The ticket, the result and every value go through their wire
format on the way, as with a real runtime: the input value, the output value and each cursor
batch are Arrow IPC files in the call's temp scope (`write_value`, then `read_value`), so a
call that works inline also travels to a real runtime (`VALUE_NOT_ARROW` shows here too).

Each call gets a temp scope from storage and gives it back when the fetch is done: when the
call's value is released (the table read from its file), when its cursor closes, or when the
call ends without a value. Holding and giving back is `debox.dispatch.calls.TempScopes`,
shared with the runtimes module's executor.

A cursor's effects are applied when it closes, through `close_cursor`; `close()` only
abandons what main's Dispatcher left open, and the session's closing sweep takes the temp
scopes left.

Unlike the runtimes module's executor it sets no `Outcome.execution` (`runtime`, `installed`,
`ticket_id`): there is no runtime to name, and a plugin's tests compare its reports whole
(a ticket id differs on every call). `wrap` and `plain` give a report the same shape either way.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from debox.contracts import BatchMessage, BatchRequest, Issue, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError
from debox.dispatch.apply import apply_result
from debox.dispatch.calls import Temp, TempScopes, logged, plan_call, ticket_for, wire, with_issue
from debox.dispatch.executor import RuntimeCall, cursor_not_found
from debox.dispatch.fetch import opens_cursor
from debox.dispatch.handler import HandlerContext, Outcome
from debox.dispatch.module import ModuleSpec
from debox.dispatch.ticketrun import TicketRun, fail_result
from debox.dispatch.values import read_value_in, write_value

log = logging.getLogger("debox.inline")


@dataclass(frozen=True)
class _OpenCursor:
    ticket: Ticket
    run: TicketRun
    temp: Temp  # kept while the cursor is open


class InlineExecutor:
    """Runs runtime calls in this process. `context` is the executor module's context;
    `modules` are the specs the "runtime" registers (stand-ins for their main handlers)."""

    def __init__(self, context: HandlerContext, modules: Sequence[ModuleSpec]) -> None:
        self.context = context
        self.modules = tuple(modules)
        self._cursors: dict[str, _OpenCursor] = {}
        self._temps = TempScopes(context)

    def __repr__(self) -> str:
        return f"InlineExecutor(modules={[m.name for m in self.modules]!r})"

    def execute(self, call: RuntimeCall) -> Outcome:
        self._temps.drain()
        temp = self._temps.make(call.request)
        try:
            outcome = self._run(call, temp)
        except DeboxError as exc:  # failed: still report a temp scope left behind
            outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
        except BaseException:  # a bug or Ctrl-C: a temp scope left behind is logged
            logged(self._temps.let_go(temp))
            raise
        if outcome.cursor is not None:  # an open cursor keeps its temp scope
            return outcome
        return with_issue(outcome, self._temps.let_go(temp))

    def next_batch(self, cursor_id: str, size: int | None) -> Outcome:
        return self._serve(cursor_id, BatchRequest(size=size))

    def close_cursor(self, cursor_id: str) -> Outcome:
        return self._serve(cursor_id, BatchRequest(close=True))

    def close(self) -> None:
        """Abandon the cursors still open: close their sources, without their effects (main's
        Dispatcher closes its cursors before this). Main's Dispatcher is closed by now, so
        temp scopes still here are left to the session's closing sweep."""
        self._temps.close()
        for cursor_id in list(self._cursors):
            self._abandon(cursor_id)

    # -- one call ----------------------------------------------------------------------

    def _run(self, call: RuntimeCall, temp: Temp) -> Outcome:
        request = call.request
        ticket = ticket_for(self.context, call, plan_call(self.context, call, temp), temp)
        run = TicketRun(ticket, self.modules, read_value_in(ticket))
        if opens_cursor(call.handler):
            return self._open(request.run_id, ticket, run, temp)
        sent = run.result()
        if run.value is not None:  # the worker writes its output value, as a file
            try:
                sent = dataclasses.replace(sent, value_file=write_value(run.value, temp.path))
            except DeboxError as exc:  # the call ran: its effects and child runs still apply
                sent = fail_result(sent, Issue.from_error(exc))
        result = RuntimeResult.from_bytes(wire("result", sent.to_bytes))  # what it sends back
        outcome = apply_result(self.context, ticket, result)
        return self._temps.value_of(outcome, temp, result.value_file)

    # -- cursors -----------------------------------------------------------------------

    def _serve(self, cursor_id: str, request: BatchRequest) -> Outcome:
        """One request to an open cursor, read as a worker reads it from its stdin."""
        self._temps.drain()
        cursor = self._cursors.get(cursor_id)
        if cursor is None:
            raise cursor_not_found(cursor_id)
        request = _request(request)
        if request.close:
            return self._close(cursor_id)
        try:
            message, table = self._batch(cursor.run, cursor.temp, request.size)
        except DeboxError as exc:  # its batch could not be sent: the cursor ends, failed
            return self._close(cursor_id, Issue.from_error(exc))
        except BaseException:  # Ctrl-C or a bug: the cursor is abandoned, its effects too
            self._abandon(cursor_id)
            raise
        if not message.done:
            return Outcome(value=table, cursor=cursor_id)
        return dataclasses.replace(self._close(cursor_id), value=table)

    def _open(self, cursor_id: str, ticket: Ticket, run: TicketRun, temp: Temp) -> Outcome:
        """Run a cursor's call up to its first batch; keep it open unless that was all."""
        try:
            message, table = self._batch(run, temp, None)
        except DeboxError as exc:
            return self._finish(ticket, run, Issue.from_error(exc))
        if message.done:
            return dataclasses.replace(self._finish(ticket, run), value=table)
        self._cursors[cursor_id] = _OpenCursor(ticket, run, temp)
        return Outcome(value=table, cursor=cursor_id)

    def _batch(self, run: TicketRun, temp: Temp, size: int | None) -> tuple[BatchMessage, Any]:
        """The next batch as a worker sends it (its rows an Arrow file in the temp scope,
        named in the message) and the table main reads back from that file. Batches do not
        hold the temp scope: it goes when the cursor closes; a batch's file goes once its
        table is released (`TempScopes.batch`)."""
        message = run.batch(size)
        name = None if run.value is None else write_value(run.value, temp.path)
        message = _message(dataclasses.replace(message, value_file=name))
        return message, self._temps.batch(temp, message.value_file)

    def _close(self, cursor_id: str, failure: Issue | None = None) -> Outcome:
        cursor = self._cursors.pop(cursor_id, None)
        if cursor is None:  # closed meanwhile (it ran out, or another close took it)
            raise cursor_not_found(cursor_id)
        try:
            outcome = self._finish(cursor.ticket, cursor.run, failure)
        finally:
            problem = self._temps.let_go(cursor.temp)
        return with_issue(outcome, problem)

    def _finish(self, ticket: Ticket, run: TicketRun, failure: Issue | None = None) -> Outcome:
        """Close the cursor in its "runtime" and apply its final envelope here (failed by
        `failure`, a batch that could not be sent)."""
        try:
            sent = run.close()
            if failure is not None:
                sent = fail_result(sent, failure)
            result = RuntimeResult.from_bytes(wire("result", sent.to_bytes))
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
        logged(self._temps.let_go(cursor.temp))


def _request(request: BatchRequest) -> BatchRequest:
    """A batch request as a worker would read it (through its wire format)."""
    return BatchRequest.from_bytes(wire("batch request", request.to_bytes))


def _message(message: BatchMessage) -> BatchMessage:
    """A batch message as main would read it (through its wire format)."""
    return BatchMessage.from_bytes(wire("batch message", message.to_bytes))
