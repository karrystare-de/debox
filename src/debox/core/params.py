from __future__ import annotations

import dataclasses
import difflib
import json
import math
import re
import types
import typing
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from debox.core.config import (
    Config,
    _hint,
    _hints,
    _name,
    check_type,
    list_as_tuple,
    mismatch,
)
from debox.core.errors import DeboxError, ErrorCategory

_TRUE = {"true", "yes", "1"}
_FALSE = {"false", "no", "0"}
_REDACTED = "<redacted>"
# A key that names a secret. Run history redacts its value in a mapping param, and the vault
# refuses it in a profile's settings (SECRET_IN_SETTINGS): secrets go to the vault's store.
SECRET_KEY = re.compile(
    r"^(password|passwd|pwd|passphrase|secret.*|(.*_)?token|api_?key|private_?key|credentials?)$",
    re.IGNORECASE,
)

# The CLI's global flags (--json, --tenant, ...). A public field may share one of these names
# only if it is an option block: the CLI spells it --<name>-opts (FileSource.json).
GLOBAL_FLAG_NAMES = ("json", "tenant", "environment", "help", "version")


@dataclass(frozen=True, kw_only=True)
class Params:
    """Frozen base for operation params. Field metadata keys: help, secret, complete,
    internal (child dispatch only), positional, params_of (the field holds the params of the
    operation another field names: the CLI parses the words after it with that operation's
    own parser), ask (the CLI asks for the optional field in a terminal when it is not
    given, hidden when it is secret; Enter leaves it out), confirm (a terminal asks for the
    value twice and compares, as for a passphrase whose typo can't be undone), unrecorded
    (run history keeps how many items the field holds, never the items: a batch's names)."""


@dataclass(frozen=True)
class FieldInfo:
    name: str
    type: Any
    required: bool
    default: Any
    help: str
    choices: tuple | None
    secret: bool
    complete: str | None
    positional: bool = False
    params_of: str | None = None
    ask: bool = False  # asked for in a terminal even though it is optional
    confirm: bool = False  # typed twice in a terminal, and the two must match


def _required(f: dataclasses.Field) -> bool:
    return f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING


def describe(cls: type[Params]) -> list[FieldInfo]:
    """Public fields in declaration order (internal fields are hidden)."""
    hints = _hints(cls)
    out = []
    for f in dataclasses.fields(cls):
        if f.metadata.get("internal"):
            continue
        ann = hints[f.name]
        default = None if f.default is dataclasses.MISSING else f.default
        if f.default_factory is not dataclasses.MISSING:
            default = f.default_factory()
        out.append(
            FieldInfo(
                name=f.name,
                type=ann,
                required=_required(f),
                default=default,
                help=f.metadata.get("help", ""),
                choices=_choices(ann),
                secret=bool(f.metadata.get("secret")),
                complete=f.metadata.get("complete"),
                positional=bool(f.metadata.get("positional")),
                params_of=f.metadata.get("params_of"),
                ask=bool(f.metadata.get("ask")),
                confirm=bool(f.metadata.get("confirm")),
            )
        )
    return out


def _choices(annotation: Any) -> tuple | None:
    """A Literal's values, also when it is optional (`Literal[...] | None`), so the CLI lists
    and completes them; None for any other type."""
    kept = [a for a in _candidates(annotation) if a is not type(None)]
    if len(kept) == 1 and typing.get_origin(kept[0]) is Literal:
        return typing.get_args(kept[0])
    return None


def is_option_block(annotation: Any) -> bool:
    """Whether a field holds an option block: a Config, maybe in a union (`CsvOptions | dict`)."""
    return any(isinstance(a, type) and issubclass(a, Config) for a in _candidates(annotation))


def global_flag_clashes(cls: type[Params]) -> list[str]:
    """Public fields the CLI could not tell from a global flag: named like one (`tenant`, or
    `version_`, which is --version too) without being an option block."""
    return [
        f.name
        for f in describe(cls)
        if f.name.rstrip("_") in GLOBAL_FLAG_NAMES and not is_option_block(f.type)
    ]


def _candidates(annotation: Any) -> list[Any]:
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return list(typing.get_args(annotation))
    return [annotation]


def _coerce(value: str, annotation: Any) -> Any:
    """Best-effort CLI string -> annotated type; returns value unchanged if nothing fits."""
    if check_type(value, annotation):  # so `str | None` keeps the word "none" as a string
        return value
    for a in _candidates(annotation):
        if a is type(None) and value.lower() in ("none", "null"):
            return None
        if typing.get_origin(a) is Literal:
            for lit in typing.get_args(a):
                if str(lit) == value:
                    return lit
        origin = typing.get_origin(a) or a
        try:
            if a is bool and value.lower() in _TRUE | _FALSE:
                return value.lower() in _TRUE
            if a is int:
                return int(value)
            if a is float:
                f = float(value)
                if math.isfinite(f):  # nan/inf stay a str and fail the type check
                    return f
                continue
            if isinstance(origin, type) and issubclass(
                origin, Mapping | Sequence | set | frozenset
            ):
                parsed = json.loads(value)
                if origin in (tuple, set, frozenset) and isinstance(parsed, list):
                    parsed = origin(parsed)
                return parsed
        except (ValueError, RecursionError):  # RecursionError: JSON nested too deep to read
            continue
    return value


def list_type(annotation: Any) -> Any | None:
    """The list, tuple or set type a field takes several values as (`tuple[int, ...]`), or
    None. The CLI takes such a field as a repeated flag, or as several positional words."""
    for a in _candidates(annotation):
        origin = typing.get_origin(a) or a
        if (
            isinstance(origin, type)
            and origin not in (str, bytes)
            and issubclass(origin, Sequence | set | frozenset)
        ):
            return a
    return None


def pairs_type(annotation: Any) -> Any | None:
    """The mapping type a field takes as KEY=VALUE words (`Mapping[str, int]`), or None: a
    mapping with text keys, in a field that is no option block (that one takes JSON)."""
    if is_option_block(annotation):
        return None
    for a in _candidates(annotation):
        origin, args = typing.get_origin(a) or a, typing.get_args(a)
        mapping = isinstance(origin, type) and issubclass(origin, Mapping)
        if mapping and (not args or args[0] in (str, Any)):
            return a
    return None


class _Changed(ValueError):
    """A number JSON would write back differently (3.10 -> 3.1): the VALUE stays text."""


def _same_int(literal: str) -> int:
    value = int(literal)
    if str(value) != literal:  # -0
        raise _Changed(literal)
    return value


def _same_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value) or json.dumps(value) != literal:  # 3.10, 1e3, 1e400
        raise _Changed(literal)
    return value


def _no_constant(literal: str) -> Any:
    raise _Changed(literal)  # NaN, Infinity: no setting is a number that isn't one


def _json_word(text: str) -> Any:
    """A KEY=VALUE word's VALUE: JSON when it is JSON and every number in it reads back the
    same (1521, 2.5, true, null, "01", [1, 2]), else the text itself: `3.10` (a version),
    `1e3`, `-0`, `01` and `True` stay as typed, never silently changed."""
    try:
        return json.loads(
            text, parse_int=_same_int, parse_float=_same_float, parse_constant=_no_constant
        )
    except (ValueError, RecursionError):  # not JSON, _Changed, or nested too deep to read
        return text


def _pairs(words: list[str]) -> dict[str, Any] | None:
    """KEY=VALUE words as a mapping (the last of a repeated key wins), or None when a word
    is not KEY=VALUE with a key."""
    out: dict[str, Any] = {}
    for word in words:
        key, eq, text = word.partition("=")
        if not eq or not key.strip():
            return None
        out[key.strip()] = _json_word(text)
    return out


def _mapping(value: str | list[str], annotation: Any) -> Any:
    """CLI words -> a mapping: one JSON object (or `none`), else KEY=VALUE words; anything
    else as it is, for the type check to report."""
    words = [value] if isinstance(value, str) else list(value)
    if len(words) == 1 and check_type(one := _coerce(words[0], annotation), annotation):
        return one
    pairs = _pairs(words)
    if pairs is not None:
        return pairs
    return words[0] if len(words) == 1 else words


def _item_type(many: Any) -> Any | None:
    """What each value of list type `many` is (`tuple[int, ...]` -> int); None: anything."""
    origin, args = typing.get_origin(many) or many, typing.get_args(many)
    if not args or (origin is tuple and not (len(args) == 2 and args[1] is Ellipsis)):
        return None
    return args[0]


def cli_value(value: str | list[str], annotation: Any) -> Any:
    """CLI words -> the annotated type. A list field gets one word per value (a repeated
    flag, several positional words), each read as its item type. One word is first read as
    before (a JSON list, `none`, or the text a `str | list` field parses itself), and else
    taken as the one item. A mapping field (`pairs_type`) takes KEY=VALUE words, or one JSON
    object."""
    many = list_type(annotation)
    if many is None:
        if pairs_type(annotation) is not None:
            return _mapping(value, annotation)
        return _coerce(value, annotation) if isinstance(value, str) else value
    words = [value] if isinstance(value, str) else list(value)
    if len(words) == 1 and check_type(one := _coerce(words[0], annotation), annotation):
        return one
    origin, item = typing.get_origin(many) or many, _item_type(many)
    items = [w if item is None else _coerce(w, item) for w in words]
    return origin(items) if origin in (tuple, set, frozenset) else items


def check_cli(text: str, annotation: Any) -> str | None:
    """None if CLI text converts to `annotation`, else what was expected ('expected int')."""
    return (
        None
        if check_type(cli_value(text, annotation), annotation)
        else f"expected {_name(annotation)}"
    )


def _cli_hint(key: str, annotation: Any) -> str:
    cands = _candidates(annotation)
    if (many := list_type(annotation)) is not None:
        item = _item_type(many)
        each = f" (each {_name(item)})" if item is not None else ""
        return f"Give `{key}` once per value{each}: repeat the flag, or list the words."
    if pairs_type(annotation) is not None:
        flag = "--" + key.replace("_", "-")
        return (
            f"Give `{key}` once per key: {flag} KEY=VALUE (repeat the flag), e.g. {flag} "
            f'host=db1; or as one JSON object, e.g. {flag} \'{{"host": "db1"}}\'.'
        )
    if any(
        isinstance(typing.get_origin(a) or a, type)
        and issubclass(typing.get_origin(a) or a, Mapping)
        for a in cands
    ):
        return f"Pass `{key}` as JSON, e.g. --{key} '{{\"k\": 1}}'."
    if bool in cands:
        return f"Set `{key}` to one of: true/false/yes/no/1/0."
    if float in cands:
        return f"Set `{key}` to a finite number (not nan or inf)."
    return ""


def parse[P: Params](
    cls: type[P],
    raw: Mapping[str, Any],
    *,
    from_cli: bool = False,
    caller: str | None = None,
) -> P:
    """Build Params from raw input; report every problem at once, never echoing values."""
    hints = _hints(cls)
    fields = {f.name: f for f in dataclasses.fields(cls)}
    allowed = [n for n, f in fields.items() if caller is not None or not f.metadata.get("internal")]
    problems: list[str] = []
    fixes: list[str] = []
    values: dict[str, Any] = {}

    for key, value in raw.items():
        if key not in fields:
            near = difflib.get_close_matches(str(key), allowed, n=1)
            problems.append(f"unknown parameter `{key}`")
            fixes.append(f"Did you mean `{near[0]}`?" if near else f"Remove `{key}`.")
        elif key not in allowed:
            problems.append(f"`{key}` is internal and cannot be set directly")
            fixes.append(f"Remove `{key}`.")
        else:
            if from_cli and isinstance(value, str | list):
                value = cli_value(value, hints[key])
            value = list_as_tuple(value, hints[key])
            if check_type(value, hints[key]):
                values[key] = value
            else:
                problems.append(f"`{key}`: {mismatch(value, hints[key])}")
                fixes.append(_cli_hint(key, hints[key]) if from_cli else "")
                fixes[-1] = fixes[-1] or _hint(value, hints[key], key)
    for name in allowed:
        if name not in raw and _required(fields[name]):
            problems.append(f"missing required parameter `{name}`")
            fixes.append(f"Pass `{name}` ({_name(hints[name])}).")
    if problems:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{cls.__name__}: " + "; ".join(problems),
            hint=" ".join(fixes) + f" Valid parameters: {', '.join(allowed)}.",
        )
    return cls(**values)


def sanitize(params: Params) -> dict[str, Any]:
    """Dict of params with secret fields and `binds`/`values` replaced by '<redacted>', an
    `unrecorded` field by how many items it holds, and the value of each key that names a
    secret (`SECRET_KEY`) in a mapping param, at any depth of its mappings, lists and tuples."""
    return {f.name: _sanitized(f, getattr(params, f.name)) for f in dataclasses.fields(params)}


def _sanitized(f: dataclasses.Field[Any], value: Any) -> Any:
    if f.metadata.get("secret") or f.name in ("binds", "values"):
        return _REDACTED
    if f.metadata.get("unrecorded") and value is not None:
        return f"<{len(value)} not recorded>"
    return _without_secret_keys(value)


def _without_secret_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            k: _REDACTED
            if isinstance(k, str) and SECRET_KEY.fullmatch(k)
            else _without_secret_keys(v)
            for k, v in value.items()
        }
    if isinstance(value, tuple):  # a plain tuple: a NamedTuple's own class takes no iterable
        return tuple(_without_secret_keys(v) for v in value)
    if isinstance(value, list):
        return [_without_secret_keys(v) for v in value]
    return value
