"""`runtimes doctor`: what is wrong with the tenant's runtimes, each with the command that fixes
it, for `debox doctor`. It changes nothing: it reads the runtimes catalog, each ready runtime's
`storage.env_status` and the package store's size (`storage.show`), and takes no lock.

The temp scopes a call could not discard are storage's to report (`storage.doctor`)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from debox.contracts import Issue
from debox.core.errors import DeboxError
from debox.core.params import Params
from debox.runtime import Outcome
from debox.runtimes.catalog import RuntimeCatalog, RuntimeRow
from debox.runtimes.common import REMOVING, STORE, human_size
from debox.runtimes.ensure import behind
from debox.runtimes.handlers import Runtimes
from debox.runtimes.maintenance import GcRules
from debox.runtimes.select import expired

# past this the package store is a finding: gc frees the wheels no runtime uses
STORE_LARGE_BYTES = 2 * 1024**3
GC = "See what it removes: debox runtimes gc --dry-run; then: debox runtimes gc"


@dataclass(frozen=True)
class Finding:
    runtime: str
    code: str
    why: str
    fix: str

    def issue(self) -> Issue:
        return Issue(self.code, f"runtime {self.runtime}: {self.why}", self.fix)


class Doctor(GcRules, Runtimes):
    """Check the runtimes and the package store, each finding with the command that fixes it.

    Stale, broken, expired, unused or half-removed runtimes, packages no lock pins, and the
    store's size. It changes nothing."""

    name = "runtimes.doctor"
    params_cls = Params
    safety_tier = "S0"
    history_keys = ("runtimes", "found")

    def run(self, cat: RuntimeCatalog, p: Any) -> Outcome:
        now = datetime.now(UTC)
        found: list[Finding] = []
        warnings: list[Issue] = []
        every = cat.all()
        for row in every:
            try:
                found += self.findings(row, now)
            except DeboxError as exc:  # storage or artifacts could not say: kept, unjudged
                message = f"runtime {row.name} could not be checked: {exc.message}"
                warnings.append(Issue(exc.code, message, exc.hint))
        size, store = self.store()
        report: dict[str, Any] = {
            "runtimes": len(every),
            "findings": [asdict(f) for f in found],
            "store_bytes": size,
            "store_size": None if size is None else human_size(size),
        }
        warnings = [f.issue() for f in found] + warnings + store
        report["found"] = len(warnings)
        return Outcome(report=report, warnings=tuple(warnings))

    def findings(self, row: RuntimeRow, now: datetime) -> list[Finding]:
        """What is wrong with runtime `row`: its first problem, as a call or gc meets it."""
        name = row.name
        if row.last_error_code == REMOVING:  # calls refuse it until a remove finishes it
            why = "a remove stopped part-way, so calls refuse it"
            fix = f"Finish it: debox runtimes remove {name} (or: debox runtimes gc)"
            return [Finding(name, "RUNTIME_HALF_REMOVED", why, fix)]
        gone = self.why(row, now)  # gc's reason to remove it
        if expired(row, now):
            when = f" on {row.expires_at[:10]}" if row.expires_at else ""
            if gone is None:  # default and pipeline runtimes: rebuilt before their next use
                why = f"it expired{when}; its next use rebuilds it first"
                fix = f"Rebuild it now: debox runtimes reset {name}"
            else:
                why = f"it expired{when}, so no call picks it"
                fix = f"{GC}. To keep it, rebuild it: debox runtimes reset {name}"
            return [Finding(name, "RUNTIME_EXPIRED", why, fix)]
        if gone is not None:
            return [Finding(name, "RUNTIME_UNUSED", gone, GC)]
        if row.status == "broken":
            why = f"its last change failed ({row.last_error_code or 'UNEXPECTED_ERROR'})"
            fix = f"Rebuild it from its runtime.toml: debox runtimes reset {name} "
            fix += f"(see it first: debox runtimes show {name})"
            return [Finding(name, "RUNTIME_BROKEN", why, fix)]
        if row.status != "ready":  # building: a change runs, or a call finishes it
            return []
        return self.checked(row)

    def checked(self, row: RuntimeRow) -> list[Finding]:
        """A ready runtime, against its files: stale, or packages no lock pins."""
        name, out = row.name, []
        status = self.context.dispatch("storage.env_status", scope=row.scope).report
        rebuild, sync = behind(row, status)
        if rebuild or sync:
            then = "rebuilds" if rebuild else "syncs"
            fix = f"Rebuild it: debox runtimes reset {name} (its next use {then} it first anyway)"
            out.append(Finding(name, "RUNTIME_STALE", rebuild or sync, fix))
        if loose := list(status["not_pinned"]):
            pins = [status.get("pin_now", {}).get(s) for s in loose]
            it = "it" if len(loose) == 1 else "them"
            why = f"{', '.join(loose)}: no lock pins {it}, so a rebuild can install another version"
            install = f"debox runtimes install {name}"
            if all(pins):
                said = " ".join(f"--package '{p}'" for p in pins)
                fix = f"Pin {it} at the version installed now: {install} {said}"
            else:  # not built yet: the version it would have is unknown
                fix = f"Pin each at one version: {install} --package 'NAME==VERSION'"
            out.append(Finding(name, "RUNTIME_UNPINNED", why, fix))
        return out

    def store(self) -> tuple[int | None, list[Issue]]:
        """The package store's size (None: no runtime was ever made), and a finding when it
        is past STORE_LARGE_BYTES."""
        seen = self.context.dispatch("storage.show", check=False, scope=STORE, size=True)
        if not seen.ok:
            if seen.errors[0].code == "SCOPE_NOT_FOUND":
                return None, []
            why = seen.errors[0]
            message = f"the package store's size is unknown: {why.message}"
            return None, [Issue(why.code, message, why.hint)]
        size = int(seen.report["bytes"])
        if size <= STORE_LARGE_BYTES:
            return size, []
        limit = human_size(STORE_LARGE_BYTES)
        message = f"the package store takes {human_size(size)} (over {limit})"
        return size, [Issue("STORE_LARGE", message, f"{GC} (it frees the wheels no runtime uses)")]


HANDLERS = (Doctor,)
