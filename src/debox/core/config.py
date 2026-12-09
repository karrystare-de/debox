from __future__ import annotations

import dataclasses
import difflib
import functools
import types
import typing
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from typing import Any, Literal, Self

from debox.core.errors import DeboxError, ErrorCategory

# The levels data is classified at, laxest first (storage scopes, lakes, fetched values).
Classification = Literal["public", "internal", "confidential", "restricted"]


def _name(annotation: Any) -> str:
    if typing.get_origin(annotation) is Literal:
        return "one of " + "|".join(str(a) for a in typing.get_args(annotation))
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
            return isinstance(value, Mapping) and (
                not args
                or all(check_type(k, args[0]) and check_type(v, args[1]) for k, v in value.items())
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
        if issubclass(annotation, Sequence) and isinstance(value, str | bytes):
            return annotation in (str, bytes) and isinstance(value, annotation)
        return isinstance(value, annotation)
    return False


@functools.cache
def _hints(cls: type) -> dict[str, Any]:
    try:
        return typing.get_type_hints(cls)
    except Exception as exc:
        raise DeboxError(
            ErrorCategory.INTERNAL,
            "CONFIG_TYPES_UNRESOLVED",
            f"{cls.__name__}: cannot resolve field annotations ({type(exc).__name__})",
            hint="Import every annotated type at module level in the config's module.",
        ) from exc


def _hint(value: Any, annotation: Any, field: str) -> str:
    if typing.get_origin(annotation) is Literal:
        choices = [str(a) for a in typing.get_args(annotation)]
        hint = f"Set `{field}` to one of: {', '.join(choices)}."
        if isinstance(value, str):
            near = difflib.get_close_matches(value, choices, n=1)
            if near:
                hint += f" Did you mean `{near[0]}`?"
        return hint
    if (shown := _list_form(annotation, field)) is not None:
        return shown
    return f"Set `{field}` to a value of type {_name(annotation)}."


def mismatch(value: Any, annotation: Any) -> str:
    """`expected tuple[int, ...], got list of str`: the field's whole type, and the type of
    what was given with its items' types, so a wrong item is told from a wrong container.
    Never the values themselves."""
    got = type(value).__name__
    if isinstance(value, list | tuple | set | frozenset) and value:
        got += " of " + ", ".join(sorted({type(v).__name__ for v in value}))
    return f"expected {_type_text(annotation)}, got {got}"


def _list_form(annotation: Any, field: str) -> str | None:
    """The hint for a field that takes several values (`Sequence[str]`, `tuple[int, ...]`):
    what holds them, what each one is, and an example, as a bare value or a wrong item is
    the usual mistake."""
    union = typing.get_origin(annotation) in (typing.Union, types.UnionType)
    for candidate in typing.get_args(annotation) if union else (annotation,):
        origin = typing.get_origin(candidate) or candidate
        if (
            isinstance(origin, type)
            and origin not in (str, bytes)
            and issubclass(origin, Sequence | Set)
        ):
            return _several(field, origin, typing.get_args(candidate))
    return None


# What a field of each type takes: a list stands for a tuple (`list_as_tuple`).
_HOLDERS: dict[type, str] = {list: "a list", tuple: "a list or tuple", Sequence: "a list or tuple"}


def _several(field: str, origin: type, args: tuple[Any, ...]) -> str:
    if origin is tuple and args and args[-1] is not Ellipsis:  # tuple[str, int]: one of each
        items = f"{len(args)} values ({', '.join(_type_text(a) for a in args)})"
        examples = [_example(a) for a in args]
    else:
        item = args[0] if args else Any
        items = "values" if item is Any else _type_text(item)
        examples = [_example(item)]
    holder = _HOLDERS.get(origin)
    if holder is None:  # a set: a list is not taken for it, so no list example
        return f"Set `{field}` to a {origin.__name__} of {items}."
    if None in examples:
        return f"Set `{field}` to {holder} of {items}."
    return f"Set `{field}` to {holder} of {items}, e.g. `{field}=[{', '.join(examples)}]`."


def _example(element: Any) -> str | None:
    """One value of type `element` as Python writes it; None where no example would be
    right."""
    scalar = {str: '"id"', int: "1", float: "1.0"}.get(element)
    if scalar is not None:
        return scalar
    origin = typing.get_origin(element) or element
    if isinstance(origin, type) and issubclass(origin, Mapping):
        return '{"key": "value"}'
    return None


def list_as_tuple(value: Any, annotation: Any) -> Any:
    """A list as a tuple where the field takes that tuple and not the list (`ids=[1, 2]` for
    `tuple[int, ...]`): Python callers and JSON pass lists, and a frozen dataclass stays
    hashable only with the tuple. Anything else as it is, for the type check to report."""
    if not isinstance(value, list) or check_type(value, annotation):
        return value
    as_tuple = tuple(value)
    return as_tuple if check_type(as_tuple, annotation) else value


def _check_keys(cls: type, keys: Any) -> None:
    valid = [f.name for f in dataclasses.fields(cls)]
    for key in keys:
        if key not in valid:
            near = difflib.get_close_matches(str(key), valid, n=1)
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_CONFIG",
                f"{cls.__name__}: unknown field `{key}`",
                hint=(f"Did you mean `{near[0]}`? " if near else "")
                + f"Valid fields: {', '.join(valid)}.",
            )


def fields_without_default(cls: type) -> list[str]:
    """The fields of dataclass `cls` that have no default (or default factory)."""
    return [f.name for f in dataclasses.fields(cls) if _no_default(f)]


def _check_required(cls: type, data: Mapping[str, Any], hints: dict[str, Any]) -> None:
    missing = [name for name in fields_without_default(cls) if name not in data]
    if missing:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_CONFIG",
            f"{cls.__name__}: missing " + ", ".join(f"`{m}`" for m in missing),
            hint=" ".join(f"Set `{m}` ({_name(hints[m])})." for m in missing),
        )


def _no_default(f: dataclasses.Field) -> bool:
    return f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING


def describe_config(cls: type[Config]) -> list[dict[str, Any]]:
    """Each field of a config class: its name, type, default (None when it has none) and
    help (the field's `help` metadata), in declaration order."""
    hints = _hints(cls)
    out = []
    for f in dataclasses.fields(cls):
        default = None if f.default is dataclasses.MISSING else f.default
        if f.default_factory is not dataclasses.MISSING:
            default = f.default_factory()
        if dataclasses.is_dataclass(default):  # a nested config: its fields
            default = dataclasses.asdict(default)
        out.append(
            {
                "name": f.name,
                "type": _type_text(hints[f.name]),
                "default": default,
                "help": f.metadata.get("help", ""),
            }
        )
    return out


def _type_text(annotation: Any) -> str:
    """A field's type as people read it: `int`, `tuple[str, ...]`, `one of a|b`."""
    origin = typing.get_origin(annotation)
    if origin is None or origin is Literal:
        return _name(annotation)
    return str(annotation).replace("typing.", "").replace("collections.abc.", "")


@dataclass(frozen=True, kw_only=True)
class Config:
    """Frozen config base; every field is checked against its annotation.

    Use `from_dict` (friendly errors for unknown keys); direct construction with a
    typo'd keyword raises a plain TypeError.
    """

    def __post_init__(self) -> None:
        hints = _hints(type(self))
        for f in dataclasses.fields(self):
            value = list_as_tuple(getattr(self, f.name), hints[f.name])
            object.__setattr__(self, f.name, value)  # frozen: the tuple a list stood for
            if not check_type(value, hints[f.name]):
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_CONFIG",
                    f"{type(self).__name__}.{f.name}: {mismatch(value, hints[f.name])}",
                    hint=_hint(value, hints[f.name], f.name),
                )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Build from a mapping, such as parsed JSON: a list is taken for a tuple field,
        since JSON has no tuples (`{"null_values": ["", "NA"]}`)."""
        _check_keys(cls, data)
        _check_required(cls, data, _hints(cls))
        return cls(**data)

    def replace(self, **changes: Any) -> Self:
        _check_keys(type(self), changes)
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
