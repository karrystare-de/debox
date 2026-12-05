"""Expected failures, each with a stable code and an exit code."""

from __future__ import annotations


class KitError(Exception):
    """An expected failure. ``message`` never contains credentials."""

    exit_code: int = 1

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class InvalidInput(KitError):
    """Bad arguments, an unknown tool or a tool folder that breaks the rules."""

    exit_code = 2


class ExecutionFailed(KitError):
    """Something failed while doing the work, for example a download."""

    exit_code = 1
