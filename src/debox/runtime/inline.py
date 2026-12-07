"""The inline executor: a runtime call through the whole ticket path, in this process.

It plans the call, builds its ticket, runs `TicketRun` here (stand-ins, grants, effects) and
applies the result, with no process and no uv. Plugin tests use it through
`debox.testing.inline_session`. The ticket, the result and every value go through their wire
format on the way, as with a real runtime: the input value, the output value and each cursor
batch are Arrow IPC files in the call's temp scope (`write_value`, then `read_value`), so a
call that works inline also travels to a real runtime (`VALUE_NOT_ARROW` shows here too).

Each call gets a temp scope from storage (`storage.temp_create`) and gives it back
(`storage.temp_discard`) when the fetch is done: when the call's value is released (the
table read from its file), when its cursor closes, or when the call ends without a value. A
value released while a call runs (the GC can free it anywhere, even inside a catalog
transaction) waits for the executor's next step. A scope that cannot be removed is a
TEMP_NOT_REMOVED warning; storage keeps it for the session's sweep.

A cursor's effects are applied when it closes, through `close_cursor`; `close()` only
abandons what main's Dispatcher left open, and the session's closing sweep takes the temp
scopes left.
"""

from __future__ import annotations

import dataclasses
import logging
import queue
import threading
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from debox.contracts import BatchMessage, BatchRequest, Issue, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.runtime.apply import apply_result
from debox.runtime.dispatcher import in_call
from debox.runtime.executor import RuntimeCall, cursor_not_found
from debox.runtime.fetch import opens_cursor
from debox.runtime.handler import HandlerContext, Outcome
from debox.runtime.module import ModuleSpec
from debox.runtime.planner import Plan, Planner, ticket_params
from debox.runtime.ticketrun import TicketRun, fail_result
from debox.runtime.values import read_value, read_value_in, value_path, write_value
from debox.runtime.wire import fields_to_json

log = logging.getLogger("debox.inline")


@dataclass(eq=False)
class _Temp:
    """A call's temp scope and how many still need it: the call itself (until it ends, or
    its cursor closes) and the value read from it (until it is released)."""

    scope: str
    path: Path
    holds: int = 1


@dataclass(frozen=True)
class _OpenCursor:
    ticket: Ticket
    run: TicketRun
    temp: _Temp  # kept while the cursor is open


class InlineExecutor:
    """Runs runtime calls in this process. `context` is the executor module's context;
    `modules` are the specs the "runtime" registers (stand-ins for their main handlers)."""

    def __init__(self, context: HandlerContext, modules: Sequence[ModuleSpec]) -> None:
        self.context = context
        self.modules = tuple(modules)
        self._cursors: dict[str, _OpenCursor] = {}
        self._lock = threading.Lock()  # holds: a finalizer may run on any thread
        # temp scopes whose last table was released inside a call: discarded at the next step
        self._waiting: queue.SimpleQueue[_Temp] = queue.SimpleQueue()
        self._closed = False

    def __repr__(self) -> str:
        return f"InlineExecutor(modules={[m.name for m in self.modules]!r})"

    def execute(self, call: RuntimeCall) -> Outcome:
        self._drain()
        temp = self._make_temp(call)
        try:
            outcome = self._run(call, temp)
        except DeboxError as exc:  # failed: still report a temp scope left behind
            outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
        except BaseException:  # a bug or Ctrl-C: a temp scope left behind is logged
            _logged(self._let_go(temp))
            raise
        if outcome.cursor is not None:  # an open cursor keeps its temp scope
            return outcome
        return _with(outcome, self._let_go(temp))

    def next_batch(self, cursor_id: str, size: int | None) -> Outcome:
        return self._serve(cursor_id, BatchRequest(size=size))

    def close_cursor(self, cursor_id: str) -> Outcome:
        return self._serve(cursor_id, BatchRequest(close=True))

    def close(self) -> None:
        """Abandon the cursors still open: close their sources, without their effects (main's
        Dispatcher closes its cursors before this). Main's Dispatcher is closed by now, so
        temp scopes still here are left to the session's closing sweep."""
        self._closed = True
        for cursor_id in list(self._cursors):
            self._abandon(cursor_id)

    # -- one call ----------------------------------------------------------------------

    def _make_temp(self, call: RuntimeCall) -> _Temp:
        request = call.request
        made = self.context.dispatch(
            "storage.temp_create",
            purpose=f"{request.operation} run {request.run_id}",
            session=self.context.dispatcher.session_id,
        ).report
        return _Temp(made["scope"], Path(made["path"]))

    def _run(self, call: RuntimeCall, temp: _Temp) -> Outcome:
        request = call.request
        dispatcher = self.context.dispatcher
        # planned as the plugin, so its questions and grants carry the plugin's name
        planner = Planner(
            dispatcher._context_for(call.handler.module),
            run_id=request.run_id,
            temp_scope=temp.scope,  # `planner.stage` copies into it by name
            dry_run=getattr(request.params, "dry_run", False) is True,
        )
        plan = dataclasses.replace(planner.plan(call.handler, request.params), temp=str(temp.path))
        # main writes the input value into the temp scope; the runtime reads it from there
        value_in = None if request.value is None else write_value(request.value, temp.path)
        ticket = plan.ticket(
            operation=request.operation,
            params=ticket_params(request.params, request.caller),
            configs=self._configs(call, plan),
            value_in=value_in,
            caller=request.caller,
        )
        ticket = Ticket.from_bytes(_wire("ticket", ticket.to_bytes))  # what a worker would read
        run = TicketRun(ticket, self.modules, read_value_in(ticket))
        if opens_cursor(call.handler):
            return self._open(request.run_id, ticket, run, temp)
        sent = run.result()
        if run.value is not None:  # the worker writes its output value, as a file
            try:
                sent = dataclasses.replace(sent, value_file=write_value(run.value, temp.path))
            except DeboxError as exc:  # the call ran: its effects and child runs still apply
                sent = fail_result(sent, Issue.from_error(exc))
        result = RuntimeResult.from_bytes(_wire("result", sent.to_bytes))  # what it sends back
        outcome = apply_result(self.context, ticket, result)
        return dataclasses.replace(outcome, value=self._keep(_read(temp, result.value_file), temp))

    def _keep(self, table: Any, temp: _Temp) -> Any:
        """The call's value holds its temp scope until it is released."""
        if table is None:
            return None
        with self._lock:
            temp.holds += 1
        weakref.finalize(table, _released, weakref.ref(self), temp).atexit = False
        return table

    # -- giving the temp scope back ----------------------------------------------------

    def _let_go(self, temp: _Temp) -> Issue | None:
        """One holder is done; the last one discards the scope. Once closed, the session's
        sweep does that instead (main's Dispatcher is closed)."""
        with self._lock:
            temp.holds -= 1
            if temp.holds > 0 or self._closed:
                return None
        return self._discard(temp)

    def _on_release(self, temp: _Temp) -> None:
        """The value read from `temp` was released (from its finalizer)."""
        if self._closed:
            return
        if in_call():  # not in the middle of a call: wait for the executor's next step
            self._waiting.put(temp)
            return
        _logged(self._let_go(temp))

    def _drain(self) -> None:
        while True:
            try:
                temp = self._waiting.get_nowait()
            except queue.Empty:
                return
            _logged(self._let_go(temp))

    def _discard(self, temp: _Temp) -> Issue | None:
        res = self.context.dispatch("storage.temp_discard", scope=temp.scope, check=False)
        problem = next(iter((*res.errors, *res.warnings)), None)
        if problem is None:
            return None
        return Issue(
            "TEMP_NOT_REMOVED",
            f"the call's temp scope {temp.scope} was not removed ({problem.code})",
            f"Close what still holds files in {temp.path} (a table read from it); the next "
            "debox command sweeps it, or delete the folder.",
        )

    # -- cursors -----------------------------------------------------------------------

    def _serve(self, cursor_id: str, request: BatchRequest) -> Outcome:
        """One request to an open cursor, read as a worker reads it from its stdin."""
        self._drain()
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

    def _open(self, cursor_id: str, ticket: Ticket, run: TicketRun, temp: _Temp) -> Outcome:
        """Run a cursor's call up to its first batch; keep it open unless that was all."""
        try:
            message, table = self._batch(run, temp, None)
        except DeboxError as exc:
            return self._finish(ticket, run, Issue.from_error(exc))
        if message.done:
            return dataclasses.replace(self._finish(ticket, run), value=table)
        self._cursors[cursor_id] = _OpenCursor(ticket, run, temp)
        return Outcome(value=table, cursor=cursor_id)

    def _batch(self, run: TicketRun, temp: _Temp, size: int | None) -> tuple[BatchMessage, Any]:
        """The next batch as a worker sends it (its rows an Arrow file in the temp scope,
        named in the message) and the table main reads back from that file. Batches do not
        hold the temp scope: it goes when the cursor closes."""
        message = run.batch(size)
        name = None if run.value is None else write_value(run.value, temp.path)
        message = _message(dataclasses.replace(message, value_file=name))
        return message, _read(temp, message.value_file)

    def _close(self, cursor_id: str, failure: Issue | None = None) -> Outcome:
        cursor = self._cursors.pop(cursor_id, None)
        if cursor is None:  # closed meanwhile (it ran out, or another close took it)
            raise cursor_not_found(cursor_id)
        try:
            outcome = self._finish(cursor.ticket, cursor.run, failure)
        finally:
            problem = self._let_go(cursor.temp)
        return _with(outcome, problem)

    def _finish(self, ticket: Ticket, run: TicketRun, failure: Issue | None = None) -> Outcome:
        """Close the cursor in its "runtime" and apply its final envelope here (failed by
        `failure`, a batch that could not be sent)."""
        try:
            sent = run.close()
            if failure is not None:
                sent = fail_result(sent, failure)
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
        _logged(self._let_go(cursor.temp))

    def _configs(self, call: RuntimeCall, plan: Plan) -> dict[str, Mapping[str, Any]]:
        """The configs of the modules whose handlers run in the runtime, nothing more."""
        dispatcher = self.context.dispatcher
        running = {call.handler.module}
        running |= {dispatcher.handler_for(c.operation).module for c in plan.children}
        return {m: fields_to_json(c) for m, c in call.configs.items() if m in running}


def _read(temp: _Temp, name: str | None) -> Any:
    """The table in value file `name` of the temp scope, as main reads it (memory-mapped)."""
    return None if name is None else read_value(value_path(temp.path, name))


def _released(executor: weakref.ref[InlineExecutor], temp: _Temp) -> None:
    """A table's finalizer: tell its executor, if it is still there. A finalizer is a
    boundary: nothing may escape into the GC, so a failure is logged by type."""
    owner = executor()
    if owner is None:
        return
    try:
        owner._on_release(temp)
    except Exception as exc:
        log.warning("temp scope %s not given back: %s", temp.scope, type(exc).__name__)


def _logged(problem: Issue | None) -> None:
    """A problem with no call to report it to (a release, an abandoned cursor)."""
    if problem is not None:
        log.warning("%s: %s", problem.code, problem.message)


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
