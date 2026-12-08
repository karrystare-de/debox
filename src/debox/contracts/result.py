"""The result contract every dispatch returns. Versioned: readers ignore unknown fields
and reject other schema versions."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Self

from debox.contracts.issue import Issue, field_of
from debox.core.errors import DeboxError, ErrorCategory

RESULT_SCHEMA_VERSION = 1


class Status(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass(frozen=True)
class DispatchResult:
    run_id: str
    operation: str
    status: Status
    report: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    warnings: tuple[Issue, ...] = ()
    errors: tuple[Issue, ...] = ()
    metrics: Mapping[str, int | float] = field(default_factory=lambda: MappingProxyType({}))
    # In-process data (e.g. an Arrow table): never persisted, logged or serialized.
    value: Any = field(default=None, compare=False, repr=False)
    classification: str | None = None
    artifacts: tuple[str, ...] = ()  # ids of the artifacts the run touched
    schema_version: int = RESULT_SCHEMA_VERSION
    # In-process: the report keys an executor added (how it ran the call), so a report's
    # shape comes from the handler's own keys. Never persisted or serialized.
    executor_keys: tuple[str, ...] = field(default=(), compare=False, repr=False)

    def __post_init__(self) -> None:  # read-only copies: a result never changes after the fact
        object.__setattr__(self, "report", MappingProxyType(dict(self.report)))
        object.__setattr__(self, "metrics", MappingProxyType(dict(self.metrics)))

    @property
    def ok(self) -> bool:
        return self.status is not Status.FAILED

    def raise_for_error(self) -> Self:
        """Raise the first error as a DeboxError if the run failed; else return self."""
        if self.status is Status.FAILED:
            e = self.errors[0] if self.errors else None
            if e is None:
                raise DeboxError(
                    ErrorCategory.INTERNAL,
                    "FAILED",
                    f"{self.operation} failed without saying why",
                    "This is a bug in debox; please report it.",
                )
            raise DeboxError(e.category or ErrorCategory.INTERNAL, e.code, e.message, e.hint)
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "operation": self.operation,
            "status": self.status.value,
            "report": dict(self.report),
            "warnings": [w.to_dict() for w in self.warnings],
            "errors": [e.to_dict() for e in self.errors],
            "metrics": dict(self.metrics),
            "classification": self.classification,
            "artifacts": list(self.artifacts),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)

    @classmethod
    def from_dict(cls, data: Any) -> DispatchResult:
        w = "result"
        version = field_of(data, "schema_version", int, w)
        if version != RESULT_SCHEMA_VERSION:
            raise DeboxError(
                ErrorCategory.UNSUPPORTED,
                "UNSUPPORTED_SCHEMA_VERSION",
                f"result schema version {version} is not supported "
                f"(this debox reads {RESULT_SCHEMA_VERSION})",
                "Upgrade debox to read results written by a newer version.",
            )
        try:
            status = Status(field_of(data, "status", str, w))
        except ValueError:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_CONTRACT",
                f"{w}: unknown status",
                f"Use one of: {', '.join(Status)}.",
            ) from None
        return cls(
            run_id=field_of(data, "run_id", str, w),
            operation=field_of(data, "operation", str, w),
            status=status,
            report=field_of(data, "report", dict, w, {}),
            warnings=tuple(
                Issue.from_dict(x, f"{w}.warnings[{i}]")
                for i, x in enumerate(field_of(data, "warnings", list, w, []))
            ),
            errors=tuple(
                Issue.from_dict(x, f"{w}.errors[{i}]")
                for i, x in enumerate(field_of(data, "errors", list, w, []))
            ),
            metrics=field_of(data, "metrics", dict, w, {}),
            classification=field_of(data, "classification", (str, type(None)), w, None),
            artifacts=tuple(field_of(data, "artifacts", list, w, [])),
        )


ExecutionResult = DispatchResult  # the name the design uses
