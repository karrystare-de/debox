"""Main's side of a runtime call, shared by every executor (the inline one and the runtimes
module's): the call's temp scope and who still holds it, its plan and ticket, and the check
that what crosses to a runtime is JSON. `explain_plan` plans a call without running it
(`runtimes explain`).

A call's temp scope (`storage.temp_create`) is held by the call itself until it ends (or its
cursor closes) and by the value main read from it until that value is released: an Arrow
IPC file read memory-mapped keeps its file, so the scope goes (`storage.temp_discard`) only
when the last holder lets go. A value released while a call runs (the GC can free it
anywhere, even inside a catalog transaction) waits for the executor's next step
(`TempScopes.drain`). A scope that cannot be removed is a TEMP_NOT_REMOVED warning; storage
keeps it for the session's sweep.

A cursor's batches (`TempScopes.batch`) do not hold the scope: it goes when the cursor
closes, even under a batch table still in use (on Windows a mapped file may refuse that: the
scope is then left for the sweep, TEMP_NOT_REMOVED, never an error). Once a batch's table
is released its file is removed at the executor's next step, so a long cursor does not fill
the disk; the finalizer only queues it.
"""

from __future__ import annotations

import dataclasses
import logging
import queue
import threading
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from debox.contracts import Issue, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import parse
from debox.dispatch.dispatcher import in_call
from debox.dispatch.executor import RuntimeCall
from debox.dispatch.handler import Handler, HandlerContext, Outcome, Request
from debox.dispatch.planner import Plan, Planner, ticket_params
from debox.dispatch.values import read_value, value_path, write_value_in
from debox.dispatch.wire import fields_to_json

log = logging.getLogger("debox.calls")


@dataclass(eq=False)
class Temp:
    """A call's temp scope and how many still need it: the call itself (until it ends, or
    its cursor closes) and the value read from it (until it is released)."""

    scope: str
    path: Path
    holds: int = 1


class TempScopes:
    """The temp scopes of one executor's calls, given back when their last holder lets go.
    `context` is the executor module's context: it dispatches storage's temp operations."""

    def __init__(self, context: HandlerContext) -> None:
        self.context = context
        self._lock = threading.Lock()  # holds: a finalizer may run on any thread
        # what waits for the next step: scopes whose value was released inside a call (let
        # go), and the files of released batches (removed)
        self._waiting: queue.SimpleQueue[Temp | Path] = queue.SimpleQueue()
        self._closed = False

    def make(self, request: Request) -> Temp:
        """A new temp scope for the call `request`, held by the call. One storage cannot
        make is storage's own hinted error (`dispatch` raises a failed child's error)."""
        made = self.context.dispatch(
            "storage.temp_create",
            purpose=f"{request.operation} run {request.run_id}",
            session=self.context.dispatcher.session_id,
        ).report
        return Temp(made["scope"], Path(made["path"]))

    def read(self, temp: Temp, name: str | None) -> Any:
        """The table in value file `name` of the scope, as main reads it (memory-mapped). The
        name comes from the runtime: `value_path` keeps it a plain name inside the scope."""
        return None if name is None else read_value(value_path(temp.path, name))

    def batch(self, temp: Temp, name: str | None) -> Any:
        """A cursor's batch, the table in file `name` of the scope (read as `read` does). It
        does not hold the scope; once it is released, its file is removed at the next step."""
        if name is None:
            return None
        path = value_path(temp.path, name)
        table = read_value(path)
        weakref.finalize(table, _batch_released, weakref.ref(self), path).atexit = False
        return table

    def value_of(self, outcome: Outcome, temp: Temp, name: str | None) -> Outcome:
        """`outcome`, applied already, with the call's value read from file `name` of the
        scope and held until it is released. A value that cannot be read fails the call but
        keeps what was applied: the report (its effects and files), warnings and artifacts."""
        try:
            table = self.read(temp, name)
        except DeboxError as exc:
            errors = (*outcome.errors, Issue.from_error(exc))
            return dataclasses.replace(outcome, status=Status.FAILED, errors=errors)
        return dataclasses.replace(outcome, value=self.keep(table, temp))

    def keep(self, table: Any, temp: Temp) -> Any:
        """`table` holds the scope until it is released."""
        if table is None:
            return None
        with self._lock:
            temp.holds += 1
        weakref.finalize(table, _released, weakref.ref(self), temp).atexit = False
        return table

    def let_go(self, temp: Temp) -> Issue | None:
        """One holder is done; the last one discards the scope. Once closed, the session's
        sweep does that instead (main's Dispatcher is closed)."""
        with self._lock:
            temp.holds -= 1
            if temp.holds > 0 or self._closed:
                return None
        return self._discard(temp)

    def drain(self) -> None:
        """At a safe point (the executor's next step): let go of the scopes whose value was
        released inside a call, and remove the files of released batches."""
        while True:
            try:
                waiting = self._waiting.get_nowait()
            except queue.Empty:
                return
            if isinstance(waiting, Path):
                _remove(waiting)
            else:
                logged(self.let_go(waiting))

    def close(self) -> None:
        """Stop giving scopes back: the session's closing sweep takes what is left."""
        self._closed = True

    def _on_release(self, temp: Temp) -> None:
        """The value read from `temp` was released (from its finalizer)."""
        if self._closed:
            return
        if in_call():  # not in the middle of a call: wait for the executor's next step
            self._waiting.put(temp)
            return
        logged(self.let_go(temp))

    def _discard(self, temp: Temp) -> Issue | None:
        res = self.context.dispatch("storage.temp_discard", scope=temp.scope, check=False)
        problem = next(iter((*res.errors, *res.warnings)), None)
        if problem is None:
            return None
        return Issue(  # storage's hint says why it stayed and how it goes
            "TEMP_NOT_REMOVED",
            f"the call's temp scope {temp.scope} was not removed ({problem.code})",
            problem.hint or f"The session's sweep tries {temp.path} again when it closes.",
        )


def _released(scopes: weakref.ref[TempScopes], temp: Temp) -> None:
    """A table's finalizer: tell its executor's scopes, if they are still there. A finalizer
    is a boundary: nothing may escape into the GC, so a failure is logged by type."""
    owner = scopes()
    if owner is None:
        return
    try:
        owner._on_release(temp)
    except Exception as exc:
        log.warning("temp scope %s not given back: %s", temp.scope, type(exc).__name__)


def _batch_released(scopes: weakref.ref[TempScopes], path: Path) -> None:
    """A batch table's finalizer: queue its file for the next step (it can run anywhere, so
    it touches no file here)."""
    owner = scopes()
    if owner is not None:
        owner._waiting.put(path)


def _remove(path: Path) -> None:
    """A released batch's file. One that stays (a mapped file on Windows) goes with its scope,
    when the cursor closes or at the sweep: logged, never raised."""
    try:
        path.unlink(missing_ok=True)  # the scope may be gone already, the file with it
    except OSError as exc:
        log.warning("batch file %s not removed yet: %s", path.name, type(exc).__name__)


def plan_call(context: HandlerContext, call: RuntimeCall, temp: Temp) -> Plan:
    """The call's plan, made as the plugin (its questions and grants carry the plugin's
    name), with the temp folder the runtime works in."""
    request = call.request
    planner = Planner(
        context.dispatcher._context_for(call.handler.module),
        run_id=request.run_id,
        temp_scope=temp.scope,  # `planner.stage` copies into it by name
        dry_run=getattr(request.params, "dry_run", False) is True,
    )
    return dataclasses.replace(planner.plan(call.handler, request.params), temp=str(temp.path))


def explain_plan(
    context: HandlerContext, operation: str, params: Mapping[str, Any]
) -> tuple[type[Handler], Plan | None]:
    """The handler of `operation`, and the plan a top-level call of it with `params` would
    get, made in explain mode (`Planner.for_explain`): as its own module, with no secret
    fetched and nothing granted (`Plan.would_ask` and `Plan.would_defer` name what would
    be; a call that is a dry run itself would be granted no write, so it names none). No
    plan for an operation that runs in main: it never gets one. Raises what the call
    would: UNKNOWN_OPERATION (with a close name), its own INVALID_PARAMS, a planner error.
    Only the executor's module may: planning asks main's questions as the plugin."""
    dispatcher = context.dispatcher
    holder = dispatcher.executor_module()
    if holder != context.module:
        raise DeboxError(
            ErrorCategory.PERMISSION,
            "NOT_EXECUTOR",
            f"module {context.module!r} cannot plan a call on behalf of a plugin",
            "Only the module that provides the executor plans calls; see what a call would "
            "do with: debox runtimes explain OPERATION"
            + (f" (the executor is `{holder}`)." if holder else "."),
        )
    cls = dispatcher.handler_for(operation)
    parsed = parse(cls.params_cls, params)  # as a top-level call: its internal fields refused
    if cls.runs_in != "runtime":
        return cls, None
    planner = Planner.for_explain(
        dispatcher._context_for(cls.module),
        dry_run=getattr(parsed, "dry_run", False) is True,  # its writes would not be granted
    )
    return cls, planner.plan(cls, parsed)


def ticket_for(context: HandlerContext, call: RuntimeCall, plan: Plan, temp: Temp) -> Ticket:
    """The call's ticket, as a worker reads it: main writes the input value into the temp
    scope first (the runtime reads it from there). NOT_JSON when it holds a value that
    cannot travel."""
    request = call.request
    value_in = None if request.value is None else write_value_in(request.value, temp.path)
    ticket = plan.ticket(
        operation=request.operation,
        params=ticket_params(request.params, request.caller),
        configs=_configs(context, call, plan),
        value_in=value_in,
        caller=request.caller,
    )
    return Ticket.from_bytes(wire("ticket", ticket.to_bytes))


def _configs(context: HandlerContext, call: RuntimeCall, plan: Plan) -> dict[str, Any]:
    """The configs of the modules whose handlers run in the runtime, nothing more."""
    dispatcher = context.dispatcher
    running = {call.handler.module}
    running |= {dispatcher.handler_for(c.operation).module for c in plan.children}
    configs: Mapping[str, Any] = call.configs
    return {m: fields_to_json(c) for m, c in configs.items() if m in running}


def wire(what: str, encode: Callable[[], bytes]) -> bytes:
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


def with_issue(outcome: Outcome, problem: Issue | None) -> Outcome:
    """`outcome` with `problem` added to its warnings, if there is one."""
    if problem is None:
        return outcome
    return dataclasses.replace(outcome, warnings=(*outcome.warnings, problem))


def logged(problem: Issue | None) -> None:
    """A problem with no call to report it to (a release, an abandoned cursor)."""
    if problem is not None:
        log.warning("%s: %s", problem.code, problem.message)
