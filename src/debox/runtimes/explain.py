"""`runtimes explain`: what a call would do, planned without running it.

The shared handler (`debox.dispatch.explain`) plans the call as the executor would and names
what it would be granted; this one adds the runtime the call would use, worked out by
`ensure_runtime`'s rules (`foresee`). It changes nothing: no runtime is made, installed or
locked, no secret is fetched and no write is granted. It reports names only, never a value:
the operation's params and the answers main read for it stay out of its result and its run
history."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from debox.contracts import Issue
from debox.dispatch.explain import Explain as _Explain
from debox.dispatch.planner import Plan
from debox.runtimes.common import MODULE_NAME
from debox.runtimes.ensure import Foreseen, foresee


class Explain(_Explain):
    """Show what a call would do, without running it: its runtime, installs and grants.

    Names the features, the runtime it would use, what it would install, and the profiles,
    scopes and operations it would be granted. Never values; nothing is made or fetched."""

    name = "runtimes.explain"
    module = MODULE_NAME

    def runtime_of(self, plan: Plan) -> tuple[Mapping[str, Any], tuple[Issue, ...]]:
        seen = foresee(self.context, plan.features, runtime=plan.runtime, made_for=plan.made_for)
        report: dict[str, Any] = {
            "runtime": seen.runtime,
            "would": would(seen),
            "install": [*seen.create_with, *seen.install],
        }
        if seen.conflict is not None:  # what an ENV_CONFLICT in default would make instead
            report["on_conflict"] = seen.conflict
        warnings = (Issue.from_error(seen.refused),) if seen.refused is not None else ()
        return report, warnings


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
