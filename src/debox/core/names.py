"""Shared name rules: a scope segment, and so a runtime's name, follows them."""

from __future__ import annotations

import re

SEGMENT_RULE = "^[a-z0-9][a-z0-9_.-]{0,99}$"
SEGMENT = re.compile(SEGMENT_RULE)

# Device names Windows refuses as file or folder names, in any case and with any extension
# (the one list: dispatch's safe_name uses it too). COM and LPT take 0-9 and the
# superscripts 1-3 (Windows reads those as digits).
_PORTS = (*"0123456789", "¹", "²", "³")
WINDOWS_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        "conin$",
        "conout$",
        "clock$",
        *(f"com{i}" for i in _PORTS),
        *(f"lpt{i}" for i in _PORTS),
    }
)
# what a hint says the list is
RESERVED_TEXT = "con, prn, aux, nul, com0-9, com¹-³, lpt0-9, lpt¹-³, conin$, conout$ and clock$"


def is_reserved(segment: str) -> bool:
    """Whether Windows refuses `segment` as a name: a device name before its first dot
    (spaces before the dot are dropped, so `con .txt` is `con`), in any case."""
    return segment.split(".", 1)[0].rstrip().lower() in WINDOWS_RESERVED


def slug(segment: str) -> str:
    """The closest segment to `segment` that follows the rule, or "" when nothing is left."""
    s = re.sub(r"[^a-z0-9_.-]", "", re.sub(r"\s+", "-", segment.strip().lower()))
    s = s.lstrip("_.-")[:100]
    if s and is_reserved(s):  # con -> con-1, con.txt -> con-1.txt
        head, dot, rest = s.partition(".")
        s = f"{head}-1{dot}{rest}"[:100]
    return s
