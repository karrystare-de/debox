"""What crosses between main and a runtime: JSON values, and the path rule of folder grants.

- `to_json`, `fields_to_json` and `fields_from_json` turn params, configs and reports into
  JSON values and back (tuples, sets, paths and nested dataclasses included), so a call
  planned in main has the same key in the runtime (`planner.call_of`).
- `under` is the one rule a folder grant (`path_under=`) matches a path with, and
  `folder_grantable` asks it whether a folder can match any file at all, so a folder that
  never could is refused when it is planned, not at run time.

The planner, the grants and the file helpers all use this module; it imports none of them.
"""

from __future__ import annotations

import dataclasses
import types
import typing
from collections.abc import Mapping
from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from debox.core.config import check_type
from debox.core.errors import DeboxError, ErrorCategory

FOLDER_WRITE = "storage.write_file"  # the one operation a `path_under` grant can allow


def to_json(value: Any, what: str = "a value") -> Any:
    """`value` with JSON types only: mappings, lists (from tuples and sorted sets), paths as
    text. Any other type than None, bool, int, float and str is refused with NOT_JSON, naming
    the type (never the value, which may be sensitive); `what` says where it was found."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): to_json(v, what) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):  # sorted: the same call always has the same key
        return sorted((to_json(v, what) for v in value), key=repr)
    if isinstance(value, (list, tuple)):
        return [to_json(v, what) for v in value]
    if isinstance(value, PurePath):
        return str(value)
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "NOT_JSON",
        f"{what} holds a {type(value).__name__}, which JSON cannot carry",
        "Reports and params that cross to a runtime hold JSON values only: text, numbers, "
        "booleans, None, lists and dicts (paths become text). Convert dates, decimals and "
        "bytes to text first.",
    )


def fields_to_json(obj: Any) -> dict[str, Any]:
    """Every field of a dataclass instance (Params, a Config), defaults too, as JSON values."""
    return to_json(dataclasses.asdict(obj))


def fields_from_json(cls: type, data: Mapping[str, Any]) -> dict[str, Any]:
    """The inverse of `fields_to_json` for dataclass `cls`: lists back to the tuples and sets
    its fields declare, text back to paths, objects back to nested dataclasses. Unknown keys
    and values that fit nothing pass through, so `parse` reports them."""
    hints = typing.get_type_hints(cls)
    return {k: _revive(v, hints[k]) if k in hints else v for k, v in data.items()}


def _revive(value: Any, annotation: Any) -> Any:
    union = typing.get_origin(annotation) in (typing.Union, types.UnionType)
    arms = typing.get_args(annotation) if union else (annotation,)
    if isinstance(value, dict):  # an instance of a dataclass arm, sent as its fields
        for a in arms:
            if isinstance(a, type) and dataclasses.is_dataclass(a):
                built = _dataclass_of(a, value)
                # only its exact JSON: a dict the field also takes (`csv={"delimiter": ";"}`)
                # stays a dict, so the call's key is the same on both sides
                if built is not None and fields_to_json(built) == value:
                    return built
    if check_type(value, annotation):
        return value
    for a in arms:
        origin, args = typing.get_origin(a) or a, typing.get_args(a)
        if isinstance(value, list) and origin in (tuple, list, set, frozenset):
            if origin is tuple and args and args[-1] is not Ellipsis:
                if len(args) != len(value):
                    continue
                items = [_revive(v, t) for v, t in zip(value, args, strict=True)]
            else:
                items = [_revive(v, args[0]) for v in value] if args else value
            candidate = origin(items)
        elif isinstance(value, dict) and dataclasses.is_dataclass(origin):
            candidate = _dataclass_of(origin, value)
            if candidate is None:  # not this dataclass: try the next type
                continue
        elif isinstance(value, str) and isinstance(origin, type) and issubclass(origin, PurePath):
            candidate = origin(value)
        else:
            continue
        if check_type(candidate, a):
            return candidate
    return value


def _dataclass_of(cls: type, value: Mapping[str, Any]) -> Any:
    """`cls` built from JSON fields, or None when they do not make one."""
    try:
        return cls(**fields_from_json(cls, value))
    except (TypeError, DeboxError):
        return None


def under(path: Any, folder: str) -> bool:
    """`path` names a file strictly inside `folder`: relative, no `..`, no drive. A path with
    a backslash never matches: Windows reads it as a separator, but POSIX storage keeps it in
    one file name beside the folder, so the path would be inside on one system only."""
    if not isinstance(path, str) or "\\" in path or "\\" in folder:
        return False
    if PureWindowsPath(path).drive:
        return False
    p, f = PurePosixPath(path), PurePosixPath(folder)
    if p.is_absolute() or f.is_absolute() or ".." in p.parts or ".." in f.parts:
        return False
    return len(p.parts) > len(f.parts) and p.parts[: len(f.parts)] == f.parts


def folder_grantable(folder: str) -> bool:
    """Whether a folder grant (`path_under=folder`) can match any file at all: the same rule
    `under` applies, so a folder that fails it is refused when planned, not at run time."""
    return under(f"{folder}/x" if folder else "x", folder)
