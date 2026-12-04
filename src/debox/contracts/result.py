"""Structured execution result (docs/integration-workflows-and-contracts.md).

Every tool can emit one of these on request. It preserves status, target reference,
warnings, metrics and artifact paths; a partial result is still useful.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from debox.contracts._codec import (
    as_mapping,
    check,
    check_schema_version,
    format_timestamp,
    optional,
    parse_timestamp,
    require,
)
from debox.contracts.errors import ContractError, ErrorCategory, ExitCode

RESULT_SCHEMA_VERSION = 1

# Execution safety tiers (docs/proposal/design-review-and-open-questions.md): S0 local only,
# S1 metadata read, S2 bounded data read, S3 expensive read, S4 state change, S5 destructive.
SAFETY_TIERS = frozenset({"S0", "S1", "S2", "S3", "S4", "S5"})


class Status(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass(frozen=True)
class Target:
    """What the operation ran against. Holds a profile reference, never credentials."""

    platform: str
    profile: str | None = None
    catalog: str | None = None
    schema: str | None = None
    name: str | None = None
    object_type: str | None = None
    user: str | None = None  # the authorization identity the operation ran as

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}

    @classmethod
    def from_dict(cls, data: Any) -> Target:
        where = "target"
        data = as_mapping(data, where)
        return cls(
            platform=require(data, "platform", str, where),
            **{
                key: optional(data, key, str, where)
                for key in ("profile", "catalog", "schema", "name", "object_type", "user")
            },
        )


@dataclass(frozen=True)
class Issue:
    """A warning or error. Errors carry a category that maps to an exit code."""

    code: str
    message: str
    category: ErrorCategory | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.category is not None:
            out["category"] = self.category.value
        return out

    @classmethod
    def from_dict(cls, data: Any, where: str = "issue") -> Issue:
        data = as_mapping(data, where)
        raw_category = optional(data, "category", str, where)
        try:
            category = ErrorCategory(raw_category) if raw_category is not None else None
        except ValueError as exc:
            raise ContractError(f"{where}.category: unknown value {raw_category!r}") from exc
        return cls(
            code=require(data, "code", str, where),
            message=require(data, "message", str, where),
            category=category,
        )


@dataclass(frozen=True)
class Artifact:
    """A file produced by the run. Paths are relative to the run's artifact directory."""

    type: str
    format: str
    path: str

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "format": self.format, "path": self.path}

    @classmethod
    def from_dict(cls, data: Any, where: str = "artifact") -> Artifact:
        data = as_mapping(data, where)
        path = require(data, "path", str, where)
        if path.startswith("/") or ".." in path.split("/"):
            raise ContractError(f"{where}.path: must be relative and stay inside the run directory")
        return cls(
            type=require(data, "type", str, where),
            format=require(data, "format", str, where),
            path=path,
        )


@dataclass(frozen=True)
class ExecutionResult:
    tool: str
    tool_version: str
    run_id: str
    status: Status
    started_at: datetime
    duration_ms: int
    target: Target | None = None
    metrics: dict[str, int | float] = field(default_factory=dict)
    warnings: tuple[Issue, ...] = ()
    errors: tuple[Issue, ...] = ()
    artifacts: tuple[Artifact, ...] = ()
    safety_tier: str | None = None
    classification: str | None = None
    schema_version: int = RESULT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.safety_tier is not None and self.safety_tier not in SAFETY_TIERS:
            raise ContractError(f"safety_tier must be one of S0..S5, got {self.safety_tier!r}")
        if self.duration_ms < 0:
            raise ContractError("duration_ms must be >= 0")
        if self.status is Status.FAILED and not self.errors:
            raise ContractError("a failed result must include at least one error")
        for issue in self.errors:
            if issue.category is None:
                raise ContractError(f"error {issue.code!r} must have a category")

    @property
    def exit_code(self) -> ExitCode:
        """Process exit status: the first error's category decides; partial results exit 0."""
        if self.status is Status.FAILED:
            category = self.errors[0].category
            assert category is not None  # enforced in __post_init__
            return ExitCode.for_category(category)
        return ExitCode.OK

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "tool": self.tool,
            "tool_version": self.tool_version,
            "run_id": self.run_id,
            "status": self.status.value,
            "started_at": format_timestamp(self.started_at),
            "duration_ms": self.duration_ms,
        }
        if self.target is not None:
            out["target"] = self.target.to_dict()
        # Additive fields: omitted when unset so older readers and fixtures are unaffected.
        if self.safety_tier is not None:
            out["safety_tier"] = self.safety_tier
        if self.classification is not None:
            out["classification"] = self.classification
        out["metrics"] = dict(self.metrics)
        out["warnings"] = [w.to_dict() for w in self.warnings]
        out["errors"] = [e.to_dict() for e in self.errors]
        out["artifacts"] = [a.to_dict() for a in self.artifacts]
        return out

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)

    @classmethod
    def from_dict(cls, data: Any) -> ExecutionResult:
        where = "result"
        data = as_mapping(data, where)
        check_schema_version(data, RESULT_SCHEMA_VERSION, where)
        raw_status = require(data, "status", str, where)
        try:
            status = Status(raw_status)
        except ValueError as exc:
            raise ContractError(f"{where}.status: unknown value {raw_status!r}") from exc
        metrics = optional(data, "metrics", dict, where, default={})
        for key, value in metrics.items():
            check(value, (int, float), f"{where}.metrics.{key}")
        target = data.get("target")
        return cls(
            tool=require(data, "tool", str, where),
            tool_version=require(data, "tool_version", str, where),
            run_id=require(data, "run_id", str, where),
            status=status,
            started_at=parse_timestamp(require(data, "started_at", str, where), where),
            duration_ms=require(data, "duration_ms", int, where),
            target=Target.from_dict(target) if target is not None else None,
            metrics=metrics,
            warnings=tuple(
                Issue.from_dict(w, f"{where}.warnings[{i}]")
                for i, w in enumerate(optional(data, "warnings", list, where, default=[]))
            ),
            errors=tuple(
                Issue.from_dict(e, f"{where}.errors[{i}]")
                for i, e in enumerate(optional(data, "errors", list, where, default=[]))
            ),
            artifacts=tuple(
                Artifact.from_dict(a, f"{where}.artifacts[{i}]")
                for i, a in enumerate(optional(data, "artifacts", list, where, default=[]))
            ),
            safety_tier=optional(data, "safety_tier", str, where),
            classification=optional(data, "classification", str, where),
        )

    @classmethod
    def from_json(cls, text: str) -> ExecutionResult:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ContractError(f"result: invalid JSON: {exc}") from exc
        return cls.from_dict(data)
