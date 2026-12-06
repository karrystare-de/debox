from __future__ import annotations

from enum import StrEnum


class ErrorCategory(StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    PERMISSION = "PERMISSION"
    CONFLICT = "CONFLICT"
    UNSUPPORTED = "UNSUPPORTED"
    RESOURCE = "RESOURCE"
    EXTERNAL = "EXTERNAL"
    INTERNAL = "INTERNAL"


class DeboxError(Exception):
    """Typed error; `hint` tells the user how to fix it."""

    def __init__(
        self,
        category: ErrorCategory,
        code: str,
        message: str,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.code = code
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def __repr__(self) -> str:
        return f"DeboxError({self.category.value}, {self.code!r}, {self.message!r})"

    def __reduce__(self):
        return (type(self), (self.category, self.code, self.message, self.hint))
