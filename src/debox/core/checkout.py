"""The source checkout main runs from, and how a runtime's features are named (the runtimes
spec, "Where debox comes from"). Storage builds runtimes from the checkout, and the runtimes
module reads its plugin catalog from it; both use these, since a module may not import
another one."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from pathlib import Path

from debox.core.errors import DeboxError, ErrorCategory

PYPROJECT = "pyproject.toml"
# a plugin's name, with its extras in brackets: echo, db[oracle], db[oracle,postgres]
FEATURE = re.compile(r"^([a-z][a-z0-9_-]*)(?:\[([a-z0-9][a-z0-9_,-]*)\])?$")


def checkout(start: Path | None = None) -> Path:
    """The source checkout main runs from (`src/debox/core/checkout.py` lies in it):
    runtimes install debox and its plugins from it, as editable path installs."""
    here = (start or Path(__file__)).resolve()
    root = here.parents[3] if len(here.parents) > 3 else here.parent
    try:
        name = tomllib.loads((root / PYPROJECT).read_text(encoding="utf-8"))["project"]["name"]
    except (OSError, ValueError, KeyError, TypeError):
        name = None
    if name != "debox" or not (root / "uv.lock").is_file() or not (root / "src").is_dir():
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NOT_A_CHECKOUT",
            f"debox runs from {here.parents[1]}, which is not in a source checkout",
            "Runtimes install debox and its plugins from the checkout main runs from: clone "
            "the repository, run uv sync in it, and start debox from that checkout "
            "(run.sh / run.bat).",
        )
    return root


def split_feature(text: str) -> tuple[str, frozenset[str]]:
    """`db[oracle,mssql]` -> ("db", {"oracle", "mssql"}); `run` is implied."""
    m = FEATURE.fullmatch(text.strip().lower())
    if m is None:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{text!r} is not a feature",
            "A feature is a plugin's name, with its extras in brackets: echo, db[oracle].",
        )
    return m[1], frozenset(x for x in (m[2] or "").split(",") if x and x != "run")


def feature_text(plugin: str, extras: Iterable[str]) -> str:
    extras = sorted(extras)
    return plugin + (f"[{','.join(extras)}]" if extras else "")
