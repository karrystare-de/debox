"""How a facade call reports its result: `OperationError` on failure, warnings otherwise."""

from __future__ import annotations

import warnings

from debox.contracts import DispatchResult
from debox.core.errors import DeboxError


class OperationError(DeboxError):
    """A failed operation; `result` is the full DispatchResult."""

    def __init__(self, category, code, message, hint=None, result: DispatchResult | None = None):
        super().__init__(category, code, message, hint)
        self.result = result

    @classmethod
    def from_result(cls, result: DispatchResult) -> OperationError:
        try:
            result.raise_for_error()
        except DeboxError as e:
            return cls(e.category, e.code, e.message, e.hint, result)
        raise ValueError("the result did not fail")

    def __str__(self) -> str:  # tracebacks in notebooks show the fix too
        return super().__str__() + (f"\nhint: {self.hint}" if self.hint else "")


def checked(result: DispatchResult, stacklevel: int) -> DispatchResult:
    """`result`, after raising OperationError if it failed and warning about each warning.
    `stacklevel` counts from the caller of `checked`, as for `warnings.warn`."""
    if not result.ok:
        raise OperationError.from_result(result)
    for w in result.warnings:
        warnings.warn(
            f"{w.code}: {w.message}" + (f" (hint: {w.hint})" if w.hint else ""),
            stacklevel=stacklevel + 1,
        )
    return result
