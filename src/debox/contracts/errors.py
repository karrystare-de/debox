"""Failure categories and process exit codes.

docs/architecture.md: commands distinguish invalid input, permission failure,
unsupported operation, execution failure and quality-rule failure.
"""

from enum import IntEnum, StrEnum


class ContractError(ValueError):
    """A document does not satisfy a contract (wrong type, missing field, unknown version)."""


class ErrorCategory(StrEnum):
    INVALID_INPUT = "invalid_input"
    PERMISSION = "permission"
    UNSUPPORTED = "unsupported"
    EXECUTION = "execution"
    QUALITY = "quality"


class ExitCode(IntEnum):
    OK = 0
    EXECUTION = 1
    INVALID_INPUT = 2
    PERMISSION = 3
    UNSUPPORTED = 4
    QUALITY = 5

    @classmethod
    def for_category(cls, category: ErrorCategory) -> "ExitCode":
        return cls[category.name]
