"""Issue: one warning or error in a result."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory


def _bad(where: str, what: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "INVALID_CONTRACT",
        f"{where}: {what}",
        "The document is damaged or was not written by debox; regenerate it.",
    )


def field_of(data: Any, key: str, kind: type | tuple[type, ...], where: str, default=...) -> Any:
    if not isinstance(data, dict):
        raise _bad(where, "expected an object")
    if key not in data:
        if default is ...:
            raise _bad(where, f"missing `{key}`")
        return default
    value = data[key]
    if not isinstance(value, kind) or (isinstance(value, bool) and bool not in _tuple(kind)):
        raise _bad(where, f"`{key}` has the wrong type")
    return value


def _tuple(kind: type | tuple[type, ...]) -> tuple[type, ...]:
    return kind if isinstance(kind, tuple) else (kind,)


@dataclass(frozen=True)
class Issue:
    """A warning or error. Errors always carry a category and a hint."""

    code: str
    message: str
    hint: str | None = None
    category: ErrorCategory | None = None

    @classmethod
    def from_error(cls, exc: DeboxError) -> Issue:
        return cls(exc.code, exc.message, exc.hint, exc.category)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint is not None:
            out["hint"] = self.hint
        if self.category is not None:
            out["category"] = self.category.value
        return out

    @classmethod
    def from_dict(cls, data: Any, where: str = "issue") -> Issue:
        raw = field_of(data, "category", (str, type(None)), where, None)
        try:
            category = ErrorCategory(raw) if raw is not None else None
        except ValueError:
            raise _bad(where, f"unknown category {raw!r}") from None
        return cls(
            code=field_of(data, "code", str, where),
            message=field_of(data, "message", str, where),
            hint=field_of(data, "hint", (str, type(None)), where, None),
            category=category,
        )
