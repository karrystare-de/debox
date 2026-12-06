"""The inline executor: a runtime call through the whole ticket path, in this process.

It plans the call, builds its ticket, runs `TicketRun` here (stand-ins, grants, effects) and
applies the result, with no process and no uv. Plugin tests use it through
`debox.testing.inline_session`. The ticket and the result go through their wire format
(bytes) on the way, so a call that works inline also travels to a real runtime.
"""

from __future__ import annotations

import dataclasses
import logging
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from debox.contracts import Issue, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.runtime.apply import apply_result
from debox.runtime.executor import RuntimeCall
from debox.runtime.handler import HandlerContext, Outcome
from debox.runtime.module import ModuleSpec
from debox.runtime.planner import Plan, Planner, fields_to_json, ticket_params
from debox.runtime.ticketrun import TicketRun

log = logging.getLogger("debox.inline")


class InlineExecutor:
    """Runs runtime calls in this process. `context` is the executor module's context;
    `modules` are the specs the "runtime" registers (stand-ins for their main handlers)."""

    def __init__(self, context: HandlerContext, modules: Sequence[ModuleSpec]) -> None:
        self.context = context
        self.modules = tuple(modules)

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
        problem = _discard(temp)
        if problem is None:
            return outcome
        return dataclasses.replace(outcome, warnings=(*outcome.warnings, problem))

    def next_batch(self, cursor_id: str, size: int | None) -> Outcome:
        raise _no_cursor(cursor_id)

    def close_cursor(self, cursor_id: str) -> Outcome:
        raise _no_cursor(cursor_id)

    def close(self) -> None:
        """Nothing stays open between calls: each call removes its own temp folder."""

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
            dispatcher.context_for(call.handler.module),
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
        sent = run.result()
        result = RuntimeResult.from_bytes(_wire("result", sent.to_bytes))  # what it sends back
        outcome = apply_result(self.context, ticket, result)
        return dataclasses.replace(outcome, value=run.value)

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


def _no_cursor(cursor_id: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "CURSOR_NOT_FOUND",
        f"no open cursor {cursor_id!r}",
        "Open one with <module>.fetch_many; a cursor closes when it is empty or closed.",
    )
