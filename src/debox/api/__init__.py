"""Notebook facades: one namespace per command group, with real signatures and docstrings."""

from __future__ import annotations

import difflib
import inspect
from collections.abc import Callable
from typing import Any

from debox.api.rows import Item, Rows
from debox.contracts import DispatchResult
from debox.core.errors import DeboxError
from debox.core.params import describe
from debox.runtime import ModuleSpec

__all__ = ["Facade", "Item", "OperationError", "Rows", "facade_for", "wrap"]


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


def wrap(result: DispatchResult) -> Item | Rows:
    """A report holding just one list of records becomes Rows; anything else an Item."""
    report = dict(result.report)
    if len(report) == 1:
        (only,) = report.values()
        if isinstance(only, list) and all(isinstance(r, dict) for r in only):
            return Rows(only, result)
    return Item(report, result)


class Facade:
    """The operations of one command group (`session.tenant`, `session.storage`, ...)."""

    def __init__(self, group: str, methods: dict[str, Callable[..., Any]]) -> None:
        self._group = group
        self.__dict__.update(methods)
        self._names = sorted(methods)

    def __repr__(self) -> str:
        lines = [f"{self._group}:"]
        for n in self._names:
            doc = (getattr(self, n).__doc__ or "").splitlines()
            lines.append(f"  {n}{inspect.signature(getattr(self, n))}  {doc[0] if doc else ''}")
        return "\n".join(lines)

    def __getattr__(self, name: str) -> Any:
        near = difflib.get_close_matches(name, self.__dict__.get("_names", []), n=1)
        raise AttributeError(
            f"{self._group} has no operation {name!r}"
            + (f"; did you mean {near[0]!r}?" if near else "")
        )


def _method(operation: str, handler: type, run: Callable[..., Any]) -> Callable[..., Any]:
    fields = describe(handler.params_cls)

    def method(**params: Any) -> Item | Rows:
        return run(operation, **params)

    method.__name__ = method.__qualname__ = operation.split(".", 1)[1]
    method.__signature__ = inspect.Signature(
        [
            inspect.Parameter(
                f.name,
                inspect.Parameter.KEYWORD_ONLY,
                default=inspect.Parameter.empty if f.required else f.default,
                annotation=f.type,
            )
            for f in fields
        ]
        + (
            [inspect.Parameter("value", inspect.Parameter.KEYWORD_ONLY, default=None)]
            if handler.takes_value
            else []
        ),
        return_annotation=Item | Rows,
    )
    head = (handler.__doc__ or operation).strip()
    args = [
        f"    {f.name}: {f.help or '-'}" + ("" if f.required else f" (default: {f.default!r})")
        for f in fields
    ] + (["    value: the data to write (in-process only)"] if handler.takes_value else [])
    method.__doc__ = head + ("\n\nParameters:\n" + "\n".join(args) if args else "")
    return method


def facade_for(spec: ModuleSpec, run: Callable[..., Any]) -> dict[str, Facade]:
    """`{group: Facade}` for a module; `run(operation, **params)` executes a call."""
    groups: dict[str, dict[str, Callable[..., Any]]] = {}
    for h in (h for h in spec.handlers if not h.hidden):
        group, _, op = h.name.partition(".")
        groups.setdefault(group, {})[op] = _method(h.name, h, run)
    return {g: Facade(g, m) for g, m in groups.items()}
