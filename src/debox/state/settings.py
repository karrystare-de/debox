"""``settings.toml``: validated against the pristine example, so typos are reported."""

from __future__ import annotations

import tomllib
from importlib.resources import files
from pathlib import Path
from typing import Any

from debox.contracts import ErrorCategory
from debox.runtime import HandlerError

EXAMPLE = "settings.example.toml"


def example_text() -> str:
    return files("debox.templates").joinpath(EXAMPLE).read_text(encoding="utf-8")


def load(path: Path) -> dict[str, Any]:
    """Parse and validate a settings file; ``BAD_SETTING`` lists every problem."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise HandlerError(
            ErrorCategory.INVALID_INPUT, "BAD_SETTING", f"{path.name} is not valid TOML: {exc}"
        ) from exc
    problems = _check(data, tomllib.loads(example_text()), "")
    if problems:
        raise HandlerError(
            ErrorCategory.INVALID_INPUT, "BAD_SETTING", f"{path.name}: " + "; ".join(problems)
        )
    return data


# Tables whose keys are the user's own (environment names); values keep the example's type.
OPEN_TABLES = frozenset({"classification.by_environment"})


def _check(data: dict, example: dict, where: str) -> list[str]:
    problems = []
    for key, value in data.items():
        name = f"{where}{key}"
        if key not in example:
            problems.append(f"unknown setting {name}")
            continue
        expected = example[key]
        if isinstance(expected, dict) and not isinstance(value, dict):
            problems.append(f"{name} must be a table")
        elif name in OPEN_TABLES:
            kind = type(next(iter(expected.values())))
            problems += [
                f"{name}.{k} must be {kind.__name__}"
                for k, v in value.items()
                if not isinstance(v, kind)
            ]
        elif isinstance(expected, dict):
            problems += _check(value, expected, f"{name}.")
        elif type(value) is not type(expected):
            problems.append(f"{name} must be {type(expected).__name__}")
    return problems
