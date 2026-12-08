"""What a call would do, planned without running it: the `explain` handler every executor
module shares (the runtimes module's, and the stand-in in `debox.testing.inline_session`).

It plans the call as the executor would (`explain_plan`, the planner in explain mode) and
reports, by name, what the call would be granted. An executor module adds what it knows of
runtimes (`Explain.runtime_of`). It changes nothing: no runtime is made, installed or
locked, no secret is fetched and no write is granted. It reports names only, never a value:
the operation's params and the answers main read for it stay out of its result and its run
history."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from debox.contracts import Call, Issue
from debox.core.params import Params
from debox.dispatch.calls import explain_plan
from debox.dispatch.dispatcher import Dispatcher
from debox.dispatch.handler import Handler, Outcome, Request
from debox.dispatch.planner import Plan


@dataclass(frozen=True, kw_only=True)
class ExplainParams(Params):
    operation: str = field(
        metadata={
            "help": "The operation to explain, e.g. echo.register.",
            "positional": True,
            "complete": "operation",
        }
    )
    # the call's params can hold values (binds, a query's text): kept out of the run history
    params: dict[str, Any] = field(
        default_factory=dict,
        metadata={
            "help": "Its params as one JSON value, the fallback for its own flags after "
            "OPERATION (in Python: a dict). Explain checks them as the call would; it never "
            "shows them.",
            "secret": True,
            "params_of": "operation",  # the CLI: OPERATION's own flags follow it
        },
    )


MAIN_NOTE = "{operation} runs in main, in this process: it uses no runtime, so nothing is planned."
NOTE = (
    "Planned only: nothing was made, installed, locked or fetched. Names only, never values. "
    "What it would do can change before it runs (another call can install or make a runtime)."
)


class Explain(Handler):
    """The shared `explain` handler: an executor module subclasses it with its own `name`
    and `module`, and may report the runtime a call would use (`runtime_of`)."""

    params_cls = ExplainParams
    safety_tier = "S0"
    history_keys = ("operation", "runs_in")

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        handler, plan = explain_plan(self.context, p.operation, p.params)
        if plan is None:
            note = MAIN_NOTE.format(operation=handler.name)
            return Outcome(report={"operation": handler.name, "runs_in": "main", "note": note})
        report: dict[str, Any] = {
            "operation": handler.name,
            "runs_in": "runtime",
            "features": list(plan.features),
        }
        runtime, warnings = self.runtime_of(plan)
        report.update(runtime)
        report.update(granted(self.context.dispatcher, plan), note=NOTE)
        return Outcome(report=report, warnings=warnings)

    def runtime_of(self, plan: Plan) -> tuple[Mapping[str, Any], tuple[Issue, ...]]:
        """What the executor knows of the runtime the call would use, for the report, and
        any warnings. None by default: an inline executor uses no runtime."""
        return {}, ()


def granted(dispatcher: Dispatcher, plan: Plan) -> dict[str, list[str]]:
    """What the call would be granted, by name: the profiles and scopes its grants name, the
    reads main answers (or would, for a secret), its children and its writes."""
    asked = [a.call for a in plan.answers] + list(plan.would_ask)
    children = list(plan.children)
    writes = [g.call for g in plan.would_defer]
    return {
        "profiles": list(plan.profiles),
        "scopes": sorted(scopes(dispatcher, [*asked, *children, *writes])),
        "reads": _names(asked),
        "children": _names(children),
        "writes": _names(writes),
    }


def scopes(dispatcher: Dispatcher, calls: Iterable[Call]) -> set[str]:
    """The scope names the calls' params give (each param its operation completes as a
    scope)."""
    found: set[str] = set()
    for call in calls:
        params_cls = dispatcher.handler_for(call.operation).params_cls
        for f in dataclasses.fields(params_cls):
            value = call.params.get(f.name)
            if f.metadata.get("complete") == "scope" and isinstance(value, str):
                found.add(value)
    return found


def _names(calls: Iterable[Call]) -> list[str]:
    return sorted({c.operation for c in calls})
