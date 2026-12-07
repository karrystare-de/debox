"""The wire contracts between main and a runtime: the Ticket main hands over and the
RuntimeResult it gets back. Versioned like the dispatch result: readers ignore unknown
fields and refuse other schema versions (`TICKET_VERSION`, `RESULT_VERSION`).

Mappings are held as read-only copies (top level only; `Ticket.configs` two levels).
Params and answers can hold sensitive values, so no `repr` here prints params or answers.
`RuntimeResult.outcome` and `child_runs` do appear in its repr: outcomes are already safe to
persist. Instances are not hashable (mapping fields), like `DispatchResult`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Self

from debox.contracts.issue import field_of
from debox.core.errors import DeboxError, ErrorCategory

TICKET_SCHEMA_VERSION = 1
RUNTIME_RESULT_SCHEMA_VERSION = 1


def _ro(data: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(data))


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _dump(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _load(raw: bytes, where: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_CONTRACT",
            f"{where}: not valid UTF-8 JSON",
            "The document is damaged or was not written by debox; regenerate it.",
        ) from None


def _check_version(data: Any, expected: int, code: str, where: str) -> None:
    version = field_of(data, "schema_version", int, where)
    if version != expected:
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            code,
            f"{where} schema version {version} is not supported (this debox reads {expected})",
            "The runtime runs a different debox version than main. "
            "Rebuild it with `debox runtimes reset NAME`, then retry.",
        )


def _all_of(values: Any, kind: type, where: str) -> Any:
    """Return `values` after checking every element is a `kind` (no values in the message)."""
    items = values.values() if isinstance(values, dict) else values
    if not all(isinstance(v, kind) for v in items):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_CONTRACT",
            f"{where}: an item has the wrong type",
            "The document is damaged or was not written by debox; regenerate it.",
        )
    return values


def _items(data: Any, key: str, where: str) -> list[Any]:
    return field_of(data, key, list, where, [])


def _checked_time(text: str | None, where: str) -> str | None:
    """`text`, once it reads as a time with a UTC offset (the reader keeps the text)."""
    _planned_time(text, where)
    return text


def _planned_time(text: str | None, where: str) -> datetime | None:
    """`text` as a time with its UTC offset (ISO 8601), or None; INVALID_CONTRACT otherwise."""
    if text is None:
        return None
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        when = None
    if when is None or when.utcoffset() is None:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_CONTRACT",
            f"{where}: `planned_at` is not an ISO 8601 time with a UTC offset",
            "The document is damaged or was not written by debox; regenerate it.",
        )
    return when


@dataclass(frozen=True)
class Call:
    module: str
    operation: str
    params: Mapping[str, Any] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", _ro(self.params))

    def key(self) -> str:
        """Canonical JSON (sorted keys): the same call always gives the same key."""
        return json.dumps(
            [self.module, self.operation, _plain(self.params)],
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"module": self.module, "operation": self.operation, "params": _plain(self.params)}

    @classmethod
    def from_dict(cls, data: Any, where: str = "call") -> Self:
        return cls(
            field_of(data, "module", str, where),
            field_of(data, "operation", str, where),
            field_of(data, "params", dict, where),
        )

    def to_bytes(self) -> bytes:
        return _dump(self.to_dict())

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        return cls.from_dict(_load(data, "call"))


@dataclass(frozen=True)
class Answer:
    """What main already learned from a child call, so the runtime need not repeat it."""

    call: Call
    report: Mapping[str, Any] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "report", _ro(self.report))

    def to_dict(self) -> dict[str, Any]:
        return {"call": self.call.to_dict(), "report": _plain(self.report)}

    @classmethod
    def from_dict(cls, data: Any, where: str = "answer") -> Self:
        return cls(
            Call.from_dict(field_of(data, "call", dict, where), f"{where}.call"),
            field_of(data, "report", dict, where),
        )

    def to_bytes(self) -> bytes:
        return _dump(self.to_dict())

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        return cls.from_dict(_load(data, "answer"))


@dataclass(frozen=True)
class DeferredGrant:
    """Permission for the runtime to run a call main could not plan ahead."""

    call: Call
    path_under: str | None = None
    ids: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "ids", _ro(self.ids))

    def to_dict(self) -> dict[str, Any]:
        return {"call": self.call.to_dict(), "path_under": self.path_under, "ids": dict(self.ids)}

    @classmethod
    def from_dict(cls, data: Any, where: str = "deferred") -> Self:
        return cls(
            Call.from_dict(field_of(data, "call", dict, where), f"{where}.call"),
            field_of(data, "path_under", (str, type(None)), where, None),
            field_of(data, "ids", dict, where, {}),
        )

    def to_bytes(self) -> bytes:
        return _dump(self.to_dict())

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        return cls.from_dict(_load(data, "deferred"))


@dataclass(frozen=True, repr=False)
class Ticket:
    ticket_id: str
    debox_version: str
    plugin_versions: Mapping[str, str]
    tenant: str
    environment: str
    run_id: str
    operation: str
    params: Mapping[str, Any]
    configs: Mapping[str, Mapping[str, Any]]
    features: tuple[str, ...]
    answers: tuple[Answer, ...]
    children: tuple[Call, ...]
    deferred: tuple[DeferredGrant, ...]
    temp: str
    value_in: str | None
    runtime: str | None
    # the module that called the operation in main (None for a top-level call): the runtime
    # parses the params as main did, and the handler sees it as `request.caller`
    caller: str | None = None
    # when main planned the call, ISO 8601 with main's own UTC offset (never converted to
    # UTC): the runtime fills `{date}` and `{time}` with main's local time, as the plan did
    planned_at: str | None = None
    schema_version: int = TICKET_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_versions", _ro(self.plugin_versions))
        object.__setattr__(self, "params", _ro(self.params))
        object.__setattr__(self, "configs", _ro({k: _ro(v) for k, v in self.configs.items()}))

    def __repr__(self) -> str:  # params and answers may be sensitive: show identity only
        return f"Ticket(ticket_id={self.ticket_id!r}, operation={self.operation!r})"

    __str__ = __repr__

    def planned_time(self) -> datetime | None:
        """`planned_at` as a time with main's offset (None when the ticket has none)."""
        return _planned_time(self.planned_at, "ticket")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ticket_id": self.ticket_id,
            "debox_version": self.debox_version,
            "plugin_versions": dict(self.plugin_versions),
            "tenant": self.tenant,
            "environment": self.environment,
            "run_id": self.run_id,
            "operation": self.operation,
            "params": _plain(self.params),
            "configs": _plain(self.configs),
            "features": list(self.features),
            "answers": [a.to_dict() for a in self.answers],
            "children": [c.to_dict() for c in self.children],
            "deferred": [d.to_dict() for d in self.deferred],
            "temp": self.temp,
            "value_in": self.value_in,
            "runtime": self.runtime,
            "caller": self.caller,
            "planned_at": self.planned_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Self:
        w = "ticket"
        _check_version(data, TICKET_SCHEMA_VERSION, "TICKET_VERSION", w)
        return cls(
            ticket_id=field_of(data, "ticket_id", str, w),
            debox_version=field_of(data, "debox_version", str, w),
            plugin_versions=_all_of(
                field_of(data, "plugin_versions", dict, w, {}), str, f"{w}.plugin_versions"
            ),
            tenant=field_of(data, "tenant", str, w),
            environment=field_of(data, "environment", str, w),
            run_id=field_of(data, "run_id", str, w),
            operation=field_of(data, "operation", str, w),
            params=field_of(data, "params", dict, w),
            configs=_all_of(field_of(data, "configs", dict, w, {}), dict, f"{w}.configs"),
            features=tuple(_all_of(field_of(data, "features", list, w, []), str, f"{w}.features")),
            answers=tuple(
                Answer.from_dict(x, f"{w}.answers[{i}]")
                for i, x in enumerate(_items(data, "answers", w))
            ),
            children=tuple(
                Call.from_dict(x, f"{w}.children[{i}]")
                for i, x in enumerate(_items(data, "children", w))
            ),
            deferred=tuple(
                DeferredGrant.from_dict(x, f"{w}.deferred[{i}]")
                for i, x in enumerate(_items(data, "deferred", w))
            ),
            temp=field_of(data, "temp", str, w),
            value_in=field_of(data, "value_in", (str, type(None)), w, None),
            runtime=field_of(data, "runtime", (str, type(None)), w, None),
            caller=field_of(data, "caller", (str, type(None)), w, None),
            planned_at=_checked_time(field_of(data, "planned_at", (str, type(None)), w, None), w),
        )

    def to_bytes(self) -> bytes:
        return _dump(self.to_dict())

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        return cls.from_dict(_load(data, "ticket"))


@dataclass(frozen=True)
class Effect:
    """A call the runtime asks main to perform for it (main owns the catalogs)."""

    module: str
    operation: str
    params: Mapping[str, Any] = field(repr=False)
    value_file: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", _ro(self.params))

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "operation": self.operation,
            "params": _plain(self.params),
            "value_file": self.value_file,
        }

    @classmethod
    def from_dict(cls, data: Any, where: str = "effect") -> Self:
        return cls(
            field_of(data, "module", str, where),
            field_of(data, "operation", str, where),
            field_of(data, "params", dict, where),
            field_of(data, "value_file", (str, type(None)), where, None),
        )

    def to_bytes(self) -> bytes:
        return _dump(self.to_dict())

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        return cls.from_dict(_load(data, "effect"))


@dataclass(frozen=True)
class RuntimeResult:
    ticket_id: str
    outcome: Mapping[str, Any]
    value_file: str | None = None
    child_runs: tuple[Mapping[str, Any], ...] = ()
    effects: tuple[Effect, ...] = ()
    schema_version: int = RUNTIME_RESULT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "outcome", _ro(self.outcome))
        object.__setattr__(self, "child_runs", tuple(_ro(r) for r in self.child_runs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ticket_id": self.ticket_id,
            "outcome": _plain(self.outcome),
            "value_file": self.value_file,
            "child_runs": [_plain(r) for r in self.child_runs],
            "effects": [e.to_dict() for e in self.effects],
        }

    @classmethod
    def from_dict(cls, data: Any) -> Self:
        w = "runtime result"
        _check_version(data, RUNTIME_RESULT_SCHEMA_VERSION, "RESULT_VERSION", w)
        return cls(
            ticket_id=field_of(data, "ticket_id", str, w),
            outcome=field_of(data, "outcome", dict, w),
            value_file=field_of(data, "value_file", (str, type(None)), w, None),
            child_runs=tuple(
                _all_of(field_of(data, "child_runs", list, w, []), dict, f"{w}.child_runs")
            ),
            effects=tuple(
                Effect.from_dict(x, f"{w}.effects[{i}]")
                for i, x in enumerate(_items(data, "effects", w))
            ),
        )

    def to_bytes(self) -> bytes:
        return _dump(self.to_dict())

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        return cls.from_dict(_load(data, "runtime result"))


@dataclass(frozen=True)
class BatchRequest:
    """Main asks a runtime for the next batch of a streamed value (or to close the stream)."""

    size: int | None = None
    close: bool = False

    def to_bytes(self) -> bytes:
        return _dump({"size": self.size, "close": self.close})

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        d = _load(data, "batch request")
        return cls(
            field_of(d, "size", (int, type(None)), "batch request", None),
            field_of(d, "close", bool, "batch request", False),
        )


@dataclass(frozen=True)
class BatchMessage:
    rows: int
    value_file: str | None
    done: bool

    def to_bytes(self) -> bytes:
        return _dump({"rows": self.rows, "value_file": self.value_file, "done": self.done})

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        d = _load(data, "batch message")
        w = "batch message"
        return cls(
            field_of(d, "rows", int, w),
            field_of(d, "value_file", (str, type(None)), w, None),
            field_of(d, "done", bool, w),
        )
