"""Notebook facades: one namespace per command group, with real signatures and docstrings."""

from __future__ import annotations

import difflib
import inspect
import keyword
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from debox.api.cursor import Cursor
from debox.api.errors import OperationError, checked
from debox.api.rows import Item, Previewed, Rows, shape_of
from debox.contracts import DispatchResult
from debox.core.params import describe
from debox.dispatch import ModuleSpec, moved_hint, opens_cursor

__all__ = [
    "Cursor",
    "Facade",
    "Item",
    "OperationError",
    "Previewed",
    "Rows",
    "checked",
    "facade_for",
    "facade_groups",
    "wrap",
]


def wrap(result: DispatchResult, *, previews: bool = False) -> Item | Rows:
    """A report holding just one list of records becomes Rows; anything else an Item. The
    keys an executor added to say how it ran the call (`result.executor_keys`) do not
    count: they stay in `rows.result.report`. An operation that `previews` (files.show)
    gives a `Previewed`: its report, then its value's table (`to_arrow()`)."""
    report = dict(result.report)
    if previews:
        table = result.value if hasattr(result.value, "to_pylist") else None
        return Previewed(report, result, table)
    shape = shape_of(report, result.executor_keys)
    if len(shape) == 1:
        (only,) = shape.values()
        if isinstance(only, list) and all(isinstance(r, dict) for r in only):
            return Rows(only, result)
    return Item(report, result)


class Facade:
    """The operations of one command group (`session.tenant`, `session.storage`, ...)."""

    def __init__(self, group: str, methods: dict[str, Callable[..., Any]]) -> None:
        self._group = group
        self.__dict__.update(methods)
        self._names = sorted(methods)

    def as_rows(self, records: Sequence[Mapping[str, Any]], result: Any = None) -> Rows:
        """`records` as `Rows` with `result` set, for a module's own facade that shapes a
        report itself (a plugin may not import debox.api, so it asks its Facade)."""
        return Rows(records, result)

    def __dir__(self) -> list[str]:
        return self._names  # operations only: `as_rows` is for module facades

    def __repr__(self) -> str:
        lines = [f"{self._group}:"]
        for n in self._names:
            doc = (getattr(self, n).__doc__ or "").splitlines()
            lines.append(f"  {n}{inspect.signature(getattr(self, n))}  {doc[0] if doc else ''}")
        return "\n".join(lines)

    def __getattr__(self, name: str) -> Any:
        moved = moved_hint(f"{self.__dict__.get('_group')}.{name}")
        if moved is not None:  # where it went, not a close name
            raise AttributeError(moved)
        near = difflib.get_close_matches(name, self.__dict__.get("_names", []), n=1)
        raise AttributeError(
            f"{self._group} has no operation {name!r}"
            + (f"; did you mean {near[0]!r}?" if near else "")
        )


def _returns(handler: type) -> Any:
    """What a facade method returns: a fetch gives its value, anything else a report (with
    its preview table, for an operation that previews)."""
    if handler.previews:
        return Previewed
    if not handler.returns_value:
        return Item | Rows
    return Cursor if opens_cursor(handler) else "pyarrow.Table"


def method_name(operation: str) -> str:
    """The facade method of `operation`: its suffix, with a trailing underscore when that is
    a Python keyword (`vault.import` is `s.vault.import_`). The CLI keeps the op's name."""
    suffix = operation.split(".", 1)[1]
    return suffix + "_" if keyword.iskeyword(suffix) else suffix


def _method(operation: str, handler: type, run: Callable[..., Any]) -> Callable[..., Any]:
    fields = describe(handler.params_cls)

    def method(**params: Any) -> Any:
        return run(operation, **params)

    method.__name__ = method.__qualname__ = method_name(operation)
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
        return_annotation=_returns(handler),
    )
    head = (handler.__doc__ or operation).strip()
    args = [
        f"    {f.name}: {f.help or '-'}" + ("" if f.required else f" (default: {f.default!r})")
        for f in fields
    ] + (["    value: the data to write (in-process only)"] if handler.takes_value else [])
    method.__doc__ = head + ("\n\nParameters:\n" + "\n".join(args) if args else "")
    return method


def facade_groups(spec: ModuleSpec) -> list[str]:
    """The command groups a module's facades have (`facade_for` keys), without building them."""
    return sorted({h.name.partition(".")[0] for h in spec.handlers if not h.hidden})


def facade_for(spec: ModuleSpec, run: Callable[..., Any]) -> dict[str, Any]:
    """`{group: Facade}` for a module; `run(operation, **params)` executes a call. The
    module's own group goes through its `facade` hook when it has one."""
    groups: dict[str, dict[str, Callable[..., Any]]] = {}
    for h in (h for h in spec.handlers if not h.hidden):
        group = h.name.partition(".")[0]
        groups.setdefault(group, {})[method_name(h.name)] = _method(h.name, h, run)
    facades: dict[str, Any] = {g: Facade(g, m) for g, m in groups.items()}
    if spec.facade is not None and spec.name in facades:
        facades[spec.name] = spec.facade(facades[spec.name])
    return facades
