"""The files module's Python face: `s.files` (light: no reader).

The generic facade (one method per operation, with its real signature), except that `write`
takes the table first, as a notebook writes it:

    s.files.write(table, to_scope="work", to_name="orders.parquet")
    s.files.write(table, to_scope="work", to_name="orders.csv", format="csv")
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any


class FilesFacade:
    """`s.files`: the files operations; `write(table, ...)` takes the table first."""

    def __init__(self, facade: Any) -> None:
        self._facade = facade  # the debox.api.Facade of the files operations
        self.write = _value_first(facade.write)

    def __getattr__(self, name: str) -> Any:
        facade = self.__dict__.get("_facade")
        if facade is None or name.startswith("__"):  # not made yet, or copy and pickle asking
            raise AttributeError(name)
        return getattr(facade, name)

    def __dir__(self) -> list[str]:
        return dir(self._facade)  # operations only, as the generic facade

    def __repr__(self) -> str:
        lines = ["files:"]
        for name in dir(self):
            method = getattr(self, name)
            doc = (method.__doc__ or "").splitlines()
            lines.append(f"  {name}{inspect.signature(method)}  {doc[0] if doc else ''}")
        return "\n".join(lines)


def _value_first(generic: Callable[..., Any]) -> Callable[..., Any]:
    """`generic` (its params keyword-only, then `value=None`) with `value` first, so it can
    be given by position. One left out still reaches the operation, which says what to pass
    (VALUE_REQUIRED)."""

    def write(value: Any = None, **params: Any) -> Any:
        return generic(value=value, **params)

    signature = inspect.signature(generic)
    params = list(signature.parameters.values())
    value = next(p for p in params if p.name == "value")
    first = value.replace(kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, default=value.empty)
    write.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=[first, *(p for p in params if p.name != "value")]
    )
    write.__name__ = write.__qualname__ = generic.__name__
    write.__doc__ = generic.__doc__
    return write
