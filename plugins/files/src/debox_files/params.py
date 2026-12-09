"""Params of the files operations (light: no reader)."""

from __future__ import annotations

from dataclasses import dataclass, field

from debox.core.config import Classification
from debox.dispatch import FileSource


@dataclass(frozen=True, kw_only=True)
class SourceParams(FileSource):
    """What the fetch verbs read: a file or a pattern (orders_*.csv) in a scope, or one file
    outside debox (outside=), which is copied into the call's temp scope first."""

    classification: Classification | None = field(
        default=None,
        metadata={
            "help": "The rows' level from the calling operation, when it knows a stricter one "
            "than the file's place (a shortcut reading its own download in its temp scope).",
            "internal": True,  # set by the calling operation, never a person
        },
    )
