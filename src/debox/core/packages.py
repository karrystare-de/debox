"""The rule for a plain package a person names (`--package requests`): a requirement from the
index. Checked by the runtimes params (before the run is recorded) and by storage, so a URL
with a token in it never reaches run history, and a refusal names the position, not the value."""

from __future__ import annotations

import re
from collections.abc import Iterable

from debox.core.errors import DeboxError, ErrorCategory

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
INSTALL_HINT = "debox runtimes install NAME FEATURE"


def normal(name: str) -> str:
    """A project name in its one comparable form (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def check_packages(specs: Iterable[str], *, flag: str = "--package") -> tuple[str, ...]:
    """Plain requirements from the index: no paths, URLs or pip options, and not debox. A
    refused spec is named by its position (`--package #2`), never by its value: it may hold
    a credential (`git+https://user:TOKEN@host/repo`)."""
    out = []
    for i, raw in enumerate(specs, 1):
        spec = " ".join(raw.split())
        name = NAME.match(spec)
        option = any(token.startswith("-") for token in spec.split())
        if name is None or option or any(c in spec for c in "@/\\"):
            raise _invalid(
                f"{flag} #{i} is a URL, a path, an option or not a requirement at all",
                "Name a package from the index, with an optional version: requests, "
                "'requests>=2.31'. Paths, URLs and options are not taken.",
            )
        if normal(name[0]) == "debox" or normal(name[0]).startswith("debox-"):
            raise _invalid(
                f"{flag} #{i} is part of debox, not a plain package",
                f"debox is always installed; a plugin is a feature: {INSTALL_HINT}",
            )
        out.append(spec)
    return tuple(out)


def _invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)
