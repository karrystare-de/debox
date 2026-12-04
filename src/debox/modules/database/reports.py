"""Engine-neutral report models produced by adapter capabilities.

Adapters fill these in; the generic handlers in ``debox.modules.database.handlers`` turn
them into metrics, warnings, errors and the operation report. Fields named
``warnings`` hold adapter-specific notes for the execution result and are not part
of the report payload.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from debox.contracts import Issue

from .diagnostics import Diagnosis

# Connection test stage outcomes.
PASSED = "passed"
FAILED = "failed"
SKIPPED = "skipped"

# Capability observation statuses (docs/toolbox-and-connectors.md).
SUPPORTED = "supported"
DENIED = "denied"
UNVERIFIED = "unverified"
UNSUPPORTED = "unsupported"


@dataclass
class Stage:
    name: str
    status: str
    duration_ms: float = 0.0
    details: dict = field(default_factory=dict)
    error: Diagnosis | None = None
    reason: str | None = None

    def as_dict(self) -> dict:
        out = {"name": self.name, "status": self.status, "duration_ms": round(self.duration_ms, 2)}
        if self.details:
            out["details"] = self.details
        if self.reason:
            out["reason"] = self.reason
        if self.error:
            out["error"] = self.error.as_dict()
        return out


@dataclass
class ConnectionReport:
    """Ordered stages. By convention ``login`` and ``round_trip`` stages report timings."""

    stages: list[Stage]
    warnings: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(s.status != FAILED for s in self.stages)

    @property
    def failure(self) -> Stage | None:
        return next((s for s in self.stages if s.status == FAILED), None)

    def stage(self, name: str) -> Stage:
        return next(s for s in self.stages if s.name == name)

    def find(self, name: str) -> Stage | None:
        return next((s for s in self.stages if s.name == name), None)


@dataclass
class Observation:
    capability: str
    status: str
    target: str | None = None
    method: str = "probe"
    evidence: str | None = None
    error: Diagnosis | None = None

    def as_dict(self) -> dict:
        out = {"capability": self.capability, "status": self.status, "method": self.method}
        if self.target:
            out["target"] = self.target
        if self.evidence:
            out["evidence"] = self.evidence
        if self.error:
            out["error"] = self.error.as_dict()
        return out


@dataclass
class PermissionsReport:
    identity: dict
    roles: list[dict]
    session_roles: list[str]
    system_privileges: list[dict]
    session_privileges: list[str]
    object_privileges: list[dict]
    observations: list[Observation]
    missing: list[dict] = field(default_factory=list)
    proposed_grants: list[str] = field(default_factory=list)
    collection_errors: list[dict] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)

    def counts(self) -> dict:
        totals = {SUPPORTED: 0, DENIED: 0, UNVERIFIED: 0, UNSUPPORTED: 0}
        for obs in self.observations:
            totals[obs.status] += 1
        return totals

    def as_dict(self) -> dict:
        return {
            "identity": self.identity,
            "roles": self.roles,
            "session_roles": self.session_roles,
            "system_privileges": self.system_privileges,
            "session_privileges": self.session_privileges,
            "object_privileges": self.object_privileges,
            "capabilities": [o.as_dict() for o in self.observations],
            "summary": self.counts(),
            "missing": self.missing,
            "proposed_grants": self.proposed_grants,
            "collection_errors": self.collection_errors,
        }


@dataclass(frozen=True)
class PermissionRequirements:
    """What the caller needs: engine-specific object names, already validated."""

    tables: tuple = ()
    routines: tuple = ()
    privileges: tuple[str, ...] = ()
