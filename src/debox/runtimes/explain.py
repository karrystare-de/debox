"""`runtimes explain`: what a call would do, planned without running it.

It plans the call as the executor would (`explain_plan`, the planner in explain mode), then
works out the runtime the call would use by `ensure_runtime`'s rules (`foresee`). It changes
nothing: no runtime is made, installed or locked, no secret is fetched and no write is
granted. It reports names only, never a value: the operation's params and the answers main
read for it stay out of its result and its run history."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from debox.contracts import Call, Issue
from debox.core.params import Params
from debox.runtime import Handler, Outcome, Request
from debox.runtime.calls import explain_plan
from debox.runtime.planner import Plan
from debox.runtimes.common import MODULE_NAME
from debox.runtimes.ensure import Foreseen, foresee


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
    """Show what a call would do, without running it: its runtime, installs and grants.

    Names the features, the runtime it would use, what it would install, and the profiles,
    scopes and operations it would be granted. Never values; nothing is made or fetched."""

    name = "runtimes.explain"
    module = MODULE_NAME
    params_cls = ExplainParams
    safety_tier = "S0"
    history_keys = ("operation", "runs_in")

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        handler, plan = explain_plan(self.context, p.operation, p.params)
        if plan is None:
            note = MAIN_NOTE.format(operation=handler.name)
            return Outcome(report={"operation": handler.name, "runs_in": "main", "note": note})
        seen = foresee(self.context, plan.features, runtime=plan.runtime, made_for=plan.made_for)
        report: dict[str, Any] = {
            "operation": handler.name,
            "runs_in": "runtime",
            "features": list(plan.features),
            "runtime": seen.runtime,
            "would": would(seen),
            "install": [*seen.create_with, *seen.install],
        }
        if seen.conflict is not None:  # what an ENV_CONFLICT in default would make instead
            report["on_conflict"] = seen.conflict
        report.update(self.granted(plan), note=NOTE)
        warnings = (Issue.from_error(seen.refused),) if seen.refused is not None else ()
        return Outcome(report=report, warnings=warnings)

    def granted(self, plan: Plan) -> dict[str, list[str]]:
        """What the call would be granted, by name: the profiles and scopes its grants name,
        the reads main answers (or would, for a secret), its children and its writes."""
        asked = [a.call for a in plan.answers] + list(plan.would_ask)
        children = list(plan.children)
        writes = [g.call for g in plan.would_defer]
        return {
            "profiles": list(plan.profiles),
            "scopes": sorted(self.scopes([*asked, *children, *writes])),
            "reads": _names(asked),
            "children": _names(children),
            "writes": _names(writes),
        }

    def scopes(self, calls: Iterable[Call]) -> set[str]:
        """The scope names the calls' params give (each param its operation completes as a
        scope)."""
        found: set[str] = set()
        for call in calls:
            params_cls = self.context.dispatcher.handler_for(call.operation).params_cls
            for f in dataclasses.fields(params_cls):
                value = call.params.get(f.name)
                if f.metadata.get("complete") == "scope" and isinstance(value, str):
                    found.add(value)
        return found


def _names(calls: Iterable[Call]) -> list[str]:
    return sorted({c.operation for c in calls})


def would(seen: Foreseen) -> str:
    """What `ensure_runtime` would do, as one sentence: `create runtime default with debox
    only (first runtime call); then install db[oracle] into it`."""
    if seen.refused is not None:
        return f"stop: {seen.refused.code}: {seen.refused.message}"
    steps: list[str] = []
    if seen.create:
        made_with = f" with {', '.join(seen.create_with)}" if seen.create_with else ""
        steps.append(f"create runtime {seen.runtime} {seen.create}{made_with}")
    elif seen.first is not None:
        verb, why = seen.first
        steps.append(f"{verb} runtime {seen.runtime} first, as {why}")
    if seen.install:
        into = "it" if steps else f"runtime {seen.runtime}"
        steps.append(f"install {', '.join(seen.install)} into {into}")
    return "; then ".join(steps) or f"use runtime {seen.runtime}"


HANDLERS = (Explain,)
