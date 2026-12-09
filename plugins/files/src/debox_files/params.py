"""Params of the files operations (light: no reader)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from debox.core.config import Classification
from debox.core.params import Params
from debox.dispatch import CsvOptions, FileSource, FileTarget, ParquetOptions
from debox.dispatch.files import IfExists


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


@dataclass(frozen=True, kw_only=True)
class WriteParams(FileTarget):
    """Where files.write puts the call's value, and as what: a Parquet or CSV file."""

    to_name: str = field(  # required: a value has no name of its own to take
        metadata={"help": "The file's name, e.g. orders.parquet; may use {date}, {time}, {run_id}."}
    )
    format: Literal["parquet", "csv"] = field(
        default="parquet", metadata={"help": "parquet or csv; to_name's extension must agree."}
    )
    csv: CsvOptions | dict[str, Any] = field(
        default_factory=dict,
        metadata={
            "help": "CSV options: delimiter, header, null_values (the first is written for a "
            "null) and encoding (utf-8, or utf-8-sig for a BOM) (JSON on the CLI)."
        },
    )
    parquet: ParquetOptions | dict[str, Any] = field(
        default_factory=dict,
        metadata={"help": "Parquet options: compression (default zstd) (JSON on the CLI)."},
    )
    allow_classification: Classification | None = field(
        default=None, metadata={"help": "Write data up to this level into a laxer scope, once."}
    )


@dataclass(frozen=True, kw_only=True)
class ShowParams(Params):
    """The one file files.show looks at; on the CLI `SCOPE DIR/NAME` (split for you)."""

    scope: str = field(
        metadata={"help": "The storage scope.", "positional": True, "complete": "scope"}
    )
    dir: str = field(
        default="", metadata={"help": "The folder inside the scope.", "complete": "scope_path"}
    )
    name: str = field(
        metadata={
            "help": "The file's name, or DIR/NAME.",
            "positional": True,
            "complete": "scope_path",
        }
    )


@dataclass(frozen=True, kw_only=True)
class UnpackParams(Params):
    """The archive files.unpack reads (on the CLI `SCOPE DIR/NAME`, split for you) and where
    its members go: `FileTarget` without `to_name`, as each member keeps its own."""

    scope: str = field(
        metadata={
            "help": "The storage scope holding the archive.",
            "positional": True,
            "complete": "scope",
        }
    )
    dir: str = field(
        default="", metadata={"help": "The folder inside the scope.", "complete": "scope_path"}
    )
    name: str = field(
        metadata={
            "help": "The archive (.zip, .tar, .tgz, .tar.gz, .tbz, .tbz2, .tar.bz2, .txz or "
            ".tar.xz), or DIR/NAME.",
            "positional": True,
            "complete": "scope_path",
        }
    )
    to_scope: str = field(
        metadata={"help": "The storage scope to unpack into.", "complete": "scope"}
    )
    to_dir: str = field(
        default="",
        metadata={"help": "The folder inside it; may use {date}, {time}, {run_id}."},
    )
    if_exists: IfExists = field(
        default="fail",
        metadata={"help": "fail, overwrite or skip a member whose file already exists."},
    )
    dry_run: bool = field(
        default=False, metadata={"help": "List what would be written or skipped; write nothing."}
    )
    allow_classification: Classification | None = field(
        default=None,
        metadata={"help": "Write the members up to this level into a laxer scope, once."},
    )


@dataclass(frozen=True, kw_only=True)
class PackParams(FileTarget):
    """What files.pack puts in its zip (on the CLI `SCOPE DIR NAME...`) and where the zip
    goes: `FileTarget`, whose `to_name` is the archive's."""

    scope: str = field(
        metadata={
            "help": "The storage scope holding the files.",
            "positional": True,
            "complete": "scope",
        }
    )
    dir: str = field(
        default="",
        metadata={
            "help": "The folder inside the scope that holds them; it comes before the names, "
            "and . is the scope's top folder (debox files pack raw . a.csv).",
            "positional": True,
            "complete": "scope_path",
        },
    )
    names: tuple[str, ...] | list[str] = field(
        metadata={
            "help": "Files, folders (packed with everything in them) or patterns (*.csv) in "
            "the folder.",
            "positional": True,
            "complete": "dir_entry",
        }
    )
    to_name: str | None = field(
        default=None,
        metadata={
            "help": "The zip's name, ending in .zip; may use {date}, {time}, {run_id} "
            "(default: the folder's name, or the scope's, with .zip)."
        },
    )
    allow_classification: Classification | None = field(
        default=None,
        metadata={"help": "Write the zip up to this level into a laxer scope, once."},
    )
