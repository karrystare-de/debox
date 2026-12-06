from __future__ import annotations

import dataclasses
import types
import typing
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Self

from debox.core.errors import DeboxError, ErrorCategory


def _name(annotation: Any) -> str:
    return getattr(annotation, "__name__", None) or str(annotation).replace("typing.", "")


def check_type(value: Any, annotation: Any) -> bool:
    """True if value matches annotation. A bool is not an int."""
    if annotation is Any:
        return True
    if annotation is None or annotation is type(None):
        return value is None
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is Literal:
        return any(value == a and type(value) is type(a) for a in args)
    if origin in (typing.Union, types.UnionType):
        return any(check_type(value, a) for a in args)
    if origin is not None and isinstance(origin, type):
        if issubclass(origin, Mapping):
            return isinstance(value, Mapping) and all(
                check_type(k, args[0]) and check_type(v, args[1]) for k, v in value.items()
            )
        if issubclass(origin, Sequence) or origin in (set, frozenset):
            if isinstance(value, str | bytes) or not isinstance(value, origin):
                return False
            if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
                return all(check_type(v, args[0]) for v in value)
            if origin is tuple and args:
                return len(value) == len(args) and all(map(check_type, value, args))
            return all(check_type(v, args[0]) for v in value) if args else True
        return isinstance(value, origin)
    if annotation is int or annotation is float:
        if isinstance(value, bool):
            return False
        return isinstance(value, int | float) if annotation is float else isinstance(value, int)
    if isinstance(annotation, type):
        return isinstance(value, annotation)
    return False


@dataclass(frozen=True, kw_only=True)
class Config:
    """Frozen config base; every field is checked against its annotation."""

    def __post_init__(self) -> None:
        hints = typing.get_type_hints(type(self))
        for f in dataclasses.fields(self):
            value = getattr(self, f.name)
            if not check_type(value, hints[f.name]):
                cls = type(self).__name__
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_CONFIG",
                    f"{cls}.{f.name}: expected {_name(hints[f.name])}, got {type(value).__name__}",
                    hint=f"Set `{f.name}` to a value of type {_name(hints[f.name])}.",
                )

    def replace(self, **changes: Any) -> Self:
        return dataclasses.replace(self, **changes)  # re-runs __post_init__

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True, kw_only=True)
class ModuleConfig(Config):
    scope: str | None = None
    catalog: str | None = None


@dataclass(frozen=True, kw_only=True)
class ConnectorConfig(Config):
    """Base for engine configs."""
