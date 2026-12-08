"""Params of the dataset operations (light: no driver)."""

from __future__ import annotations

from dataclasses import dataclass, field

from debox.core.config import Classification
from debox.core.params import Params
from debox.runtime.fetch import WriteMode

_TABLE = "A lake table: alias.table (e.g. sales.orders)"


@dataclass(frozen=True, kw_only=True)
class TableParams(Params):
    table: str = field(
        metadata={
            "help": f"{_TABLE}; alias.table@3 reads version 3 (default: the latest).",
            "positional": True,
        }
    )


@dataclass(frozen=True, kw_only=True)
class HistoryParams(Params):
    table: str = field(metadata={"help": f"{_TABLE}.", "positional": True})
    limit: int = field(default=50, metadata={"help": "At most this many versions, newest first."})


@dataclass(frozen=True, kw_only=True)
class WriteParams(Params):
    table: str = field(metadata={"help": f"{_TABLE}; made by the first write.", "positional": True})
    mode: WriteMode = field(
        default="append",
        metadata={
            "help": "append adds the rows; overwrite replaces the table, its columns too "
            "(older versions stay readable); merge is not built yet."
        },
    )
    keys: tuple[str, ...] = field(
        default=(), metadata={"help": "The key columns of a merge (merge only)."}
    )
    dry_run: bool = field(
        default=False,
        metadata={"help": "Check the table and the columns and count the rows; write nothing."},
    )
    allow_classification: Classification | None = field(
        default=None,
        metadata={"help": "Write rows up to this level into a lake whose level is lower."},
    )
    classification: Classification | None = field(
        default=None,
        metadata={
            "help": "The rows' level, from their producer (default: internal).",
            "internal": True,  # set by the calling operation (fetch_all's to=), never a person
        },
    )
