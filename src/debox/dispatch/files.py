"""How every processor names the files it reads and writes.

`FileSource` says where to read from (a storage scope, or a path outside debox) and how to
parse it; `FileTarget` says where `download` writes in a storage scope. Both are mixed into a
plugin's own params. The format option classes are frozen configs passed per call. Names from
outside are made safe with `safe_name`, and `to_dir` / `to_name` may use `{date}`-style
placeholders (`fill_dir_template`, `fill_name_template`).

The planner helpers (`Planner.fetch_targets`, `download_targets`, `stage`) are written here
and reached through the Planner; `download_report` builds the `files` list main adds to a
call's report when it applies `storage.write_file` effects (`apply_result`). Storage-relative
paths are `PurePosixPath`s: storage uses `/` on every system.

In the runtime, `planned_dir`, `planned_name` and `planned_path` fill `to_dir` and `to_name`
exactly as main planned them: with the plan's run id and time (`Request.planned`), never the
runtime's clock.
"""

from __future__ import annotations

import codecs
import difflib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, Protocol, get_args

from debox.core.config import Classification, Config
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.names import RESERVED_TEXT, is_reserved
from debox.core.params import Params
from debox.core.paths import tenant_area
from debox.dispatch.wire import folder_grantable

if TYPE_CHECKING:
    from debox.core.tenant import TenantContext
    from debox.dispatch.handler import Outcome, Planned, Request
    from debox.dispatch.planner import Planner

FileFormat = Literal["csv", "json", "jsonl", "parquet", "xlsx", "xml"]
IfExists = Literal["fail", "overwrite", "skip"]

_EXTENSIONS: dict[str, FileFormat] = {
    ".csv": "csv",
    ".json": "json",
    ".jsonl": "jsonl",
    ".ndjson": "jsonl",
    ".parquet": "parquet",
    ".xlsx": "xlsx",
    ".xlsm": "xlsx",  # a workbook with macros: read as data, its macros never run
    ".xml": "xml",
}
_BLOCK_FORMATS: dict[str, tuple[str, ...]] = {  # option block -> formats it applies to
    "csv": ("csv",),
    "excel": ("xlsx",),
    "json": ("json", "jsonl"),
    "xml": ("xml",),
}
_BLOCK_OF = {f: block for block, formats in _BLOCK_FORMATS.items() for f in formats}
_DIR_PLACEHOLDERS = ("date", "time", "run_id")
_NAME_PLACEHOLDERS = (*_DIR_PLACEHOLDERS, "name", "stem", "ext")
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f\x7f]')
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
MAX_NAME = 255
# Windows' rule for a file or folder name, in the one wording every hint gives it (storage's
# writes, `check_folder`, files' to_name, unpack's members): `safe_name` and storage's
# `check_names` refuse, or would change, any name that breaks it
WINDOWS_NAME_RULE = (
    'no \\ < > : " | ? * or control characters, no dot or space at the end, none of '
    f"{RESERVED_TEXT} (in any case, with any extension), and at most {MAX_NAME} bytes"
)


def _invalid(message: str, hint: str, code: str = "INVALID_PARAMS") -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, code, message, hint)


# -- format options ----------------------------------------------------------------------

# the type names a hint suggests: the common ones, in the form `arrow_type` reads
TYPE_NAMES = (
    "string",
    "int64",
    "int32",
    "double",
    "float",
    "bool",
    "date32",
    "time64[us]",
    "timestamp[us]",
    "timestamp[us, tz=UTC]",
    "decimal128(38, 2)",
    "binary",
)
_DECIMAL = re.compile(r"^decimal128\((\d+),\s*(\d+)\)$")
_TIMESTAMP = re.compile(r"^timestamp\[(s|ms|us|ns)(?:,\s*tz=([\w/+:-]+))?\]$")
_OFFSET = re.compile(r"^[+-]\d{2}:\d{2}$")


def arrow_type(text: str) -> Any:
    """The `pyarrow.DataType` a type name stands for: an alias (`string`, `int64`, `double`,
    `bool`, `date32`, `time64[us]`), `decimal128(p, s)`, or `timestamp[unit]` with an optional
    `, tz=ZONE` (`UTC`, `+02:00` or an IANA name). INVALID_PARAMS, with close names, for any
    other text. pyarrow is imported here, when a type is read: main's CLI starts without it."""
    import pyarrow as pa

    name = text.strip()
    if match := _DECIMAL.match(name):
        precision, scale = int(match[1]), int(match[2])
        if 1 <= precision <= 38 and scale <= precision:
            return pa.decimal128(precision, scale)
        raise _bad_type(text, "decimal128(38, 2)", "precision is 1 to 38, and scale at most it")
    if match := _TIMESTAMP.match(name):
        zone = match[2]
        if zone is not None and not _known_zone(zone):
            raise _bad_type(text, "timestamp[us, tz=UTC]", f"{zone!r} is not a time zone")
        return pa.timestamp(match[1], tz=zone)
    try:
        return pa.type_for_alias(name)
    except (ValueError, KeyError):
        raise _bad_type(text) from None


def _known_zone(zone: str) -> bool:
    import zoneinfo

    if zone == "UTC" or _OFFSET.match(zone):
        return True
    try:
        zoneinfo.ZoneInfo(zone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return False
    return True


def _bad_type(text: str, near: str | None = None, why: str = "") -> DeboxError:
    if near is None:
        found = difflib.get_close_matches(text.strip(), TYPE_NAMES, n=1)
        near = found[0] if found else "string"
    return _invalid(
        f"{text!r} is not an Arrow type" + (f": {why}" if why else ""),
        f"Did you mean `{near}`? Type names: {', '.join(TYPE_NAMES)}.",
    )


def _check_types(owner: str, types: Mapping[str, str]) -> None:
    """Every column of a `types` option names a type `arrow_type` reads."""
    for column, text in types.items():
        if not column:
            raise _invalid(
                f"{owner}.types names an empty column",
                "Name each column as the file's header has it, e.g. types={'amount': 'string'}.",
            )
        try:
            arrow_type(text)
        except DeboxError as exc:
            raise _invalid(
                f"{owner}.types, column `{column}`: {exc.message}", exc.hint or ""
            ) from None


@dataclass(frozen=True, kw_only=True)
class CsvOptions(Config):
    delimiter: str = ","
    quote: str = '"'
    header: bool = True
    encoding: str = "utf-8"
    skip_rows: int = 0
    null_values: tuple[str, ...] = ("",)
    # column -> Arrow type name (`arrow_type`), over what the reader would pick
    types: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("delimiter", "quote"):
            if len(getattr(self, name)) != 1:
                raise _invalid(
                    f"CsvOptions.{name} must be one character",
                    f"Set `{name}` to a single character (defaults: delimiter ',' and quote '\"').",
                    "INVALID_CONFIG",
                )
        if self.skip_rows < 0:
            raise _invalid(
                "CsvOptions.skip_rows must be 0 or more",
                "Set `skip_rows` to the number of lines to skip before the header (0 for none).",
                "INVALID_CONFIG",
            )
        try:
            codecs.lookup(self.encoding)
        except LookupError:
            raise _invalid(
                f"CsvOptions.encoding: {self.encoding!r} is not an encoding Python knows",
                "Use a Python codec name, e.g. utf-8, utf-8-sig (UTF-8 with a BOM), cp1252 or "
                "latin-1.",
                "INVALID_CONFIG",
            ) from None
        _check_types("CsvOptions", self.types)


_CELL_RANGE = re.compile(r"^\$?([A-Z]{1,3})\$?(\d+):\$?([A-Z]{1,3})\$?(\d+)$", re.IGNORECASE)
MAX_COLUMN, MAX_ROW = 16_384, 1_048_576  # XFD, the last of a worksheet's columns; its rows


def cell_range(text: str) -> tuple[int, int, int, int] | None:
    """`B2:F100` as (first column, first row, last column, last row), counted from 1, with
    either corner first (`$` and any case allowed); None when it names no cells of a sheet."""
    match = _CELL_RANGE.match(text.strip())
    if match is None:
        return None
    cols = sorted((column_number(match[1]), column_number(match[3])))
    rows = sorted((int(match[2]), int(match[4])))
    if rows[0] < 1 or cols[1] > MAX_COLUMN or rows[1] > MAX_ROW:
        return None
    return cols[0], rows[0], cols[1], rows[1]


def column_number(letters: str) -> int:
    """A column's letters as its number from 1: A is 1, Z 26, AA 27."""
    number = 0
    for letter in letters.upper():
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


@dataclass(frozen=True, kw_only=True)
class ExcelOptions(Config):
    """Excel workbooks. `sheet`: a name, or a position counted from 0 (None: the first);
    `range` (`B2:F100`) reads those cells only, its first row the header; `types`, as
    CsvOptions.types, reads a column's cells as text cast to the type named."""

    sheet: str | int | None = None
    header_row: int = 1
    range: str | None = None
    skip_rows: int = 0  # rows after the header to skip before the data
    types: Mapping[str, str] = field(default_factory=dict)  # as CsvOptions.types

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.sheet == "" or (isinstance(self.sheet, int) and self.sheet < 0):
            raise _invalid(
                f"ExcelOptions.sheet: {self.sheet!r} names no sheet",
                "Set `sheet` to a sheet's name, or its position counted from 0 (0 is the "
                "first); leave it out to read the first sheet.",
                "INVALID_CONFIG",
            )
        if self.range is not None and cell_range(self.range) is None:
            raise _invalid(
                f"ExcelOptions.range: {self.range!r} is not a range of cells",
                "Name the cells by their corners, e.g. range='B2:F100' (columns A to XFD, rows "
                "1 to 1048576); its first row is the header.",
                "INVALID_CONFIG",
            )
        if self.range is not None and self.header_row != 1:
            raise _invalid(
                "ExcelOptions: both `range` and `header_row` say where the header is",
                "A range's first row is its header: start the range on the header's row "
                "(range='A3:F100' for a header in row 3), and drop header_row.",
                "INVALID_CONFIG",
            )
        if self.header_row < 1:
            raise _invalid(
                "ExcelOptions.header_row must be 1 or more",
                "Rows count from 1: set `header_row` to the row that holds the column names.",
                "INVALID_CONFIG",
            )
        if self.skip_rows < 0:
            raise _invalid(
                "ExcelOptions.skip_rows must be 0 or more",
                "Set `skip_rows` to the number of rows to skip below the header (0 for none).",
                "INVALID_CONFIG",
            )
        _check_types("ExcelOptions", self.types)

    def bounds(self) -> tuple[int, int, int, int] | None:
        """`range` as (first column, first row, last column, last row); None without one."""
        return None if self.range is None else cell_range(self.range)


@dataclass(frozen=True, kw_only=True)
class JsonOptions(Config):
    """JSON and JSON Lines. `flatten`: nested objects become `a.b` columns (`dotted`, arrays
    as JSON text), Arrow structs (`struct`), or one `json` text column (`none`)."""

    records: str | None = None  # the path to the list of records inside the document
    flatten: Literal["dotted", "struct", "none"] = "dotted"
    types: Mapping[str, str] = field(default_factory=dict)  # as CsvOptions.types
    sample_rows: int = 10_000  # the records the types are inferred from

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.records is not None and not self.records.strip("."):
            raise _invalid(
                "JsonOptions.records is empty",
                "Set `records` to the dotted path of the list, e.g. records='data.items', or "
                "leave it out when the document is the list.",
                "INVALID_CONFIG",
            )
        if self.sample_rows < 1:
            raise _invalid(
                "JsonOptions.sample_rows must be 1 or more",
                "Set `sample_rows` to how many records the types are inferred from "
                "(default: 10_000).",
                "INVALID_CONFIG",
            )
        _check_types("JsonOptions", self.types)


_XML_NAME = re.compile(r"(?:[^\W\d][\w.-]*:)?([^\W\d][\w.-]*)")  # a prefix is left out
_XML_PATH_HINT = (
    "Use a path of element names: orders/order (from the root) or //order (at any depth); "
    "a record's attributes are read as its @name columns."
)


@dataclass(frozen=True, kw_only=True)
class XmlOptions(Config):
    """XML. `records`: the element that repeats, one row each, as a path of element names
    from the root (`orders/order`) or at any depth (`//order`), namespaces left out (an XPath
    with only names and slashes). `types` sets a column's type; otherwise values are text."""

    records: str
    types: Mapping[str, str] = field(default_factory=dict)  # as CsvOptions.types

    def __post_init__(self) -> None:
        super().__post_init__()
        self.steps()
        _check_types("XmlOptions", self.types)

    def steps(self) -> tuple[tuple[bool, str], ...]:
        """`records` as steps: (whether any depth may come before the step, its local name).
        XML_RECORDS_UNSUPPORTED for what is not a path of element names."""
        any_depth = self.records.strip().startswith("//")
        body = self.records.strip().removeprefix("//" if any_depth else "/")
        steps: list[tuple[bool, str]] = []
        for part in body.split("/"):
            if part == "" and not any_depth:  # `a//b`: any depth before b
                any_depth = True
                continue
            match = _XML_NAME.fullmatch(part.strip())
            if match is None:
                raise _records_unsupported(self.records, part)
            steps.append((any_depth, match[1]))
            any_depth = False
        if any_depth or not steps:
            raise _records_unsupported(self.records, "")
        return tuple(steps)


def _records_unsupported(records: str, part: str) -> DeboxError:
    reasons = (
        ("[", "a predicate ([...]) is not read"),
        ("@", "an attribute is not a record"),
        ("*", "a wildcard is not read"),
        ("::", "an axis is not read"),
        ("(", "a function is not read"),
    )
    if part == "":
        why = "it ends with / (or has /// in it)"
    elif part.strip() in (".", ".."):
        why = f"`{part.strip()}`: a relative step is not read"
    else:
        found = next((why for mark, why in reasons if mark in part), "not an element name")
        why = f"`{part.strip()}`: {found}"
    return DeboxError(
        ErrorCategory.UNSUPPORTED,
        "XML_RECORDS_UNSUPPORTED",
        f"XmlOptions.records {records!r}: {why}",
        _XML_PATH_HINT,
    )


@dataclass(frozen=True, kw_only=True)
class ParquetOptions(Config):
    compression: str = "zstd"


_BLOCK_CLASSES: dict[str, type[Config]] = {
    "csv": CsvOptions,
    "excel": ExcelOptions,
    "json": JsonOptions,
    "xml": XmlOptions,
}


# -- FileSource and FileTarget -----------------------------------------------------------


def format_of(name: str) -> str | None:
    """The format a file name's extension says (`a.CSV`, `orders_*.ndjson`), or None."""
    return _EXTENSIONS.get(PurePosixPath(name.replace("\\", "/")).suffix.lower())


@dataclass(frozen=True, kw_only=True)
class FileSource(Params):
    """Where a file is read from and how it is parsed. `check()` validates the combination."""

    scope: str | None = field(
        default=None,
        metadata={
            "help": "The storage scope (or give outside=).",
            "positional": True,
            "complete": "scope",
        },
    )
    dir: str = field(
        default="", metadata={"help": "The folder inside the scope.", "complete": "scope_path"}
    )
    name: str | None = field(
        default=None,
        metadata={
            "help": "The file name, a pattern (orders_*.csv), or DIR/NAME.",
            "positional": True,
            "complete": "scope_path",
        },
    )
    outside: str | None = field(
        default=None, metadata={"help": "A path outside debox, instead of scope and name."}
    )
    format: FileFormat | None = field(
        default=None, metadata={"help": "The format (default: from the extension)."}
    )
    columns: tuple[str, ...] | None = field(
        default=None, metadata={"help": "The columns to read (default: all)."}
    )
    csv: CsvOptions | dict[str, Any] = field(
        default_factory=dict, metadata={"help": "CSV options (JSON on the CLI)."}
    )
    excel: ExcelOptions | dict[str, Any] = field(
        default_factory=dict, metadata={"help": "Excel options (JSON on the CLI)."}
    )
    json: JsonOptions | dict[str, Any] = field(
        default_factory=dict, metadata={"help": "JSON options (JSON on the CLI)."}
    )
    xml: XmlOptions | dict[str, Any] = field(
        default_factory=dict, metadata={"help": "XML options (JSON on the CLI)."}
    )
    add_file_column: str | None = field(
        default=None, metadata={"help": "A column that records the file each row came from."}
    )

    def source_format(self) -> str:
        """The format: `format`, or else the file name's extension (FORMAT_REQUIRED without
        one; the CLI asks for it in a terminal)."""
        found = self._format()
        if found is None:
            raise _invalid(
                "cannot tell the file's format",
                f"Pass format= one of: {', '.join(get_args(FileFormat))} (e.g. format='csv').",
                "FORMAT_REQUIRED",
            )
        return found

    def options(self, fmt: str | None = None) -> Config | None:
        """The option block for format `fmt` (default: this file's format), defaults if none
        was given; None for a format without options. A pattern's format can come from the
        files it matches, so the reader passes it."""
        block = _BLOCK_OF.get(fmt or self.source_format())
        return None if block is None else self._block(block)

    def check(self) -> None:
        """Refuse a source that names no file, names two, or carries options for another
        format."""
        for field_name in ("outside", "scope", "name"):
            if getattr(self, field_name) == "":
                raise _invalid(
                    f"`{field_name}` is empty",
                    f"Give `{field_name}` a value, or leave it out.",
                )
        outside = self.outside is not None
        if outside and (self.scope is not None or self.name is not None or self.dir):
            raise _invalid(
                "`outside` and `scope`/`dir`/`name` both name the file",
                "Give either scope and name (a file in storage) or outside (a path outside "
                "debox), not both.",
            )
        if not outside and (self.scope is None or self.name is None):
            raise _invalid(
                "no file is named",
                "Give scope and name (a file in storage), or outside (a path outside debox).",
            )
        if self.name is not None and ("/" in self.name or "\\" in self.name):
            raise _invalid(
                f"`name` {self.name!r} holds a folder",
                "Put the folder in dir= and keep name= a file name or pattern "
                "(on the CLI, DIR/NAME is split for you).",
            )
        given = [b for b in _BLOCK_CLASSES if self._block_given(b)]
        for block in given:
            self._block(block)  # reports unknown keys and bad values
        if not given:
            return
        found = self._format()
        if found is None:
            raise _invalid(
                f"`{given[0]}` options are given but the file's format is unknown",
                "Pass format= so the options can be matched to it.",
            )
        for block in given:
            if found not in _BLOCK_FORMATS[block]:
                raise _invalid(
                    f"`{block}` options do not apply to a {found} file",
                    f"Remove `{block}`"
                    + (
                        f", or pass {_options_of(found)}."
                        if _options_of(found)
                        else f": {found} has no options."
                    ),
                )
        if found == "jsonl" and self._block("json").records is not None:
            raise _invalid(
                "`records` names a list inside one JSON document, and JSON Lines has none",
                "JSON Lines has one record per line; drop records (or pass format='json' for "
                "one document).",
            )

    def _format(self) -> str | None:
        if self.format is not None:
            return self.format
        named = self.name if self.name is not None else self.outside
        return format_of(named) if named else None

    def _block_given(self, block: str) -> bool:
        value = getattr(self, block)
        return bool(value) if isinstance(value, Mapping) else not _is_default(value)

    def _block(self, block: str) -> Config:
        value = getattr(self, block)
        cls = _BLOCK_CLASSES[block]
        return value if isinstance(value, cls) else cls.from_dict(value)


def _is_default(value: Config) -> bool:
    try:
        return value == type(value)()
    except TypeError:  # a required field (XmlOptions.records): never the default
        return False


def _options_of(found: str) -> str:
    return next((f"{b}={{...}}" for b, formats in _BLOCK_FORMATS.items() if found in formats), "")


@dataclass(frozen=True, kw_only=True)
class FileTarget(Params):
    """Where `download` writes, in a storage scope."""

    to_scope: str = field(
        metadata={"help": "The storage scope to write into.", "complete": "scope"}
    )
    to_dir: str = field(
        default="",
        metadata={"help": "The folder inside the scope; may use {date}, {time}, {run_id}."},
    )
    to_name: str | None = field(
        default=None, metadata={"help": "The file name (default: the source's own name)."}
    )
    if_exists: IfExists = field(
        default="fail", metadata={"help": "fail, overwrite or skip a file that already exists."}
    )
    dry_run: bool = field(
        default=False, metadata={"help": "List what would be written; write nothing."}
    )


# -- names and templates -----------------------------------------------------------------


def safe_name(raw: str) -> str:
    """A file name that is safe to create anywhere: the last path segment, with characters
    Windows forbids replaced by `_` and trailing dots and spaces dropped (Windows ignores
    them). Raises INVALID_NAME for a name that is empty, reserved or too long."""
    name = re.split(r"[\\/]", raw)[-1]
    name = _BAD_CHARS.sub("_", name).rstrip(" .")
    if not name:
        raise _invalid(
            f"{raw[:40]!r} has no usable file name",
            "Give a plain file name, e.g. to_name='orders.csv'.",
            "INVALID_NAME",
        )
    if is_reserved(name):
        raise _invalid(
            f"{name!r} is a reserved name on Windows",
            f"Pick another name: {RESERVED_TEXT} are refused in any case and with any extension.",
            "INVALID_NAME",
        )
    size = len(name.encode("utf-8"))  # file systems limit bytes, not characters
    if size > MAX_NAME:
        raise _invalid(
            f"the file name is {size} bytes long; the limit is {MAX_NAME} bytes",
            "Pass a shorter to_name.",
            "INVALID_NAME",
        )
    return name


def _fill(template: str, values: Mapping[str, str], what: str) -> str:
    def one(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            valid = ", ".join("{" + k + "}" for k in values)
            raise _invalid(
                f"{what} uses {{{key}}}, which is not a known placeholder",
                f"Valid placeholders here: {valid}.",
            )
        return values[key]

    return _PLACEHOLDER.sub(one, template)


def _when(now: datetime, run_id: str) -> dict[str, str]:
    return {"date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H%M%S"), "run_id": run_id}


def fill_dir_template(to_dir: str, *, run_id: str, now: datetime) -> str:
    """`to_dir` with `{date}` (YYYY-MM-DD), `{time}` (HHMMSS) and `{run_id}` filled in."""
    return _fill(to_dir, _when(now, run_id), "to_dir")


def fill_name_template(to_name: str, *, source_name: str | None, run_id: str, now: datetime) -> str:
    """`to_name` with the folder placeholders and the source's `{name}`, `{stem}` and `{ext}`
    (with its dot) filled in; a file with no source (`files.write` writes a value) has only
    the folder ones. The result still goes through `safe_name`."""
    values = _when(now, run_id)
    if source_name is not None:
        source = PurePosixPath(source_name)
        values |= {"name": source.name, "stem": source.stem, "ext": source.suffix}
    return _fill(to_name, values, "to_name")


def planned_dir(params: FileTarget, request: Request) -> str:
    """The folder `Planner.download_targets` granted this call: `to_dir` filled with the
    plan's run id and time, exactly as main filled it. Write every file under it."""
    planned = _planned(request)
    return fill_dir_template(params.to_dir, run_id=planned.run_id, now=planned.at)


def planned_name(params: FileTarget, request: Request, source_name: str) -> str:
    """The name to write the file `source_name` as: `to_name` filled like `planned_dir`
    fills the folder (default: the source's own name), made safe with `safe_name`."""
    planned = _planned(request)
    if params.to_name is None:
        return safe_name(source_name)
    filled = fill_name_template(
        params.to_name, source_name=source_name, run_id=planned.run_id, now=planned.at
    )
    return safe_name(filled)


def planned_path(params: FileTarget, request: Request, source_name: str) -> str:
    """The `storage.write_file` path for the file `source_name`: `planned_dir` and
    `planned_name` joined with `/`, and just the name when the folder is empty (the scope's
    root; a leading `/` would be refused as absolute). Stage the file under `planned_name` too:
    a name from outside is untrusted."""
    folder = planned_dir(params, request)
    name = planned_name(params, request, source_name)
    return f"{folder}/{name}" if folder else name


def _planned(request: Request) -> Planned:
    if request.planned is None:
        raise DeboxError(
            ErrorCategory.INTERNAL,
            "NOT_PLANNED",
            f"{request.operation} was not planned by main, so its target cannot be filled "
            "as planned",
            "Run the call through the Dispatcher: main plans it, and the ticket carries the "
            "plan's run id and time (in tests, use debox.testing.inline_session).",
        )
    return request.planned


# -- planner helpers ---------------------------------------------------------------------


class LakeTarget(Protocol):
    """What `Planner.fetch_targets` reads: fetch_all's `to`, `mode`, `keys` and
    `allow_classification`."""

    @property
    def to(self) -> str | None: ...

    @property
    def mode(self) -> str: ...

    @property
    def keys(self) -> tuple[str, ...]: ...

    @property
    def allow_classification(self) -> Classification | None: ...


def plan_fetch_targets(
    planner: Planner,
    params: LakeTarget,
    *,
    classification: Classification | None = None,
    level_from: str | None = None,
) -> None:
    """A fetch with `to=` lets the runtime run `dataset.write` with the rows' level
    (`classification`, None for internal) and what set it (`level_from`, for a refusal's
    hint), whose own plan checks the table; refused when the dataset plugin is not
    registered."""
    if params.to is None:
        return
    if not any(o.name == "dataset.write" for o in planner.context.dispatcher.operations()):
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NEEDS_DATASET",
            "`to` writes the rows to a lake table, which needs the dataset plugin",
            "Main gets the dataset plugin with its `main` extra (uv sync --extra main); or "
            "call fetch_all without `to` (and `mode`, `keys`) to get the table.",
        )
    planner.child(
        "dataset.write",
        table=params.to,
        mode=params.mode,
        keys=params.keys,
        allow_classification=params.allow_classification,
        classification=classification,
        level_from=level_from,
    )


def check_folder(folder: str, what: str) -> None:
    """Refuse, at plan time, a folder grant (`path_under`) that could never match a file, or
    whose names `safe_name` would change or refuse (reserved names, forbidden characters,
    trailing dots): folder names are never rewritten silently. `what` names the param."""
    if not folder_grantable(folder):
        raise _invalid(
            f"{what} {folder!r} is not a folder inside a scope",
            "Use a relative folder with `/` between names: no `..`, no backslash, no "
            f"drive or leading `/`, e.g. {what}='orders/2026'.",
        )
    for segment in filter(None, folder.split("/")):
        why = _folder_name_problem(segment)
        if why is not None:
            raise _invalid(
                f"the folder name {segment!r} in {what} {why}",
                f"Rename the folder: {WINDOWS_NAME_RULE}; e.g. {what}='orders/2026'.",
                "INVALID_NAME",
            )


def _folder_name_problem(segment: str) -> str | None:
    """Why `safe_name` would change or refuse a folder's name, in folder words; its own
    messages and hints speak of a file and `to_name`."""
    try:
        fixed = safe_name(segment)
    except DeboxError:
        if is_reserved(segment.rstrip(" .")):
            return "is a reserved name on Windows"
        if len(segment.encode("utf-8")) > MAX_NAME:
            return f"is longer than {MAX_NAME} bytes"
        return "names no folder"
    if fixed != segment:
        return "has characters or an ending Windows does not allow"
    return None


def plan_download_targets(
    planner: Planner, params: FileTarget, *, classification: Classification, now: datetime
) -> str:
    """Check the target scope exists, then allow the runtime to write files of the source's
    `classification` anywhere under the filled `to_dir`. Returns that folder. The write is
    deferred with that level, so storage's own gate checks it against the scope in main."""
    to_dir = fill_dir_template(params.to_dir, run_id=planner.run_id, now=now)
    if params.to_name is not None:  # only the placeholder names: the source is unknown yet
        fill_name_template(params.to_name, source_name="x.y", run_id=planner.run_id, now=now)
    check_folder(to_dir, "to_dir")
    try:
        planner.ask("storage.show", scope=params.to_scope)
    except DeboxError as exc:
        if exc.code != "SCOPE_NOT_FOUND":
            raise
        raise DeboxError(
            exc.category,
            exc.code,
            exc.message,
            f"{exc.hint or ''} To make it: debox storage create {params.to_scope}".strip(),
        ) from exc
    # a dry run grants no write; explaining one that would run names the write it would get
    if not params.dry_run and (planner.explain or not planner.dry_run):
        planner.defer(
            "storage.write_file",
            scope=params.to_scope,
            path=to_dir,
            path_under=to_dir,
            if_exists=params.if_exists,
            classification=classification,
            allow_classification=getattr(params, "allow_classification", None),
        )
    return to_dir


# copy_in's SCOPE:PATH form (raw:2026/a.csv); a drive (C:/, C:\) is not one
_SCOPE_FORM = re.compile(r"^[a-z0-9][a-z0-9_./-]*:")
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def _absolute(path: str) -> Path:
    return Path(os.path.abspath(Path(path).expanduser()))


def staged_name(path: str) -> str:
    """The name an outside file has in the call's temp scope: its own name once the path is
    made absolute (`data/in.csv/.` is `in.csv`), as `storage.copy_in` names it. The runtime
    reads `context.tenant.temp / staged_name(path)`."""
    return _absolute(path).name


def plan_stage(planner: Planner, path: str) -> str:
    """Copy an outside file into the call's temp scope, as the executor's module (which made
    that scope). Returns its path inside the scope. A path in debox's own folders or a folder
    is refused first, on explain and dry run too (where the path is, not whether it exists);
    explain and dry run copy nothing. copy_in is handed the absolute path, so a path that
    reads like its SCOPE:PATH form (raw:a.csv) is never taken for a scope's file."""
    full = _absolute(path)
    check_outside(planner.context.tenant, path)
    inside = full.name
    if planner.dry_run:
        return inside
    if not planner.temp_scope:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "STAGE_WITHOUT_TEMP",
            f"cannot stage {inside!r}: this call has no temp scope",
            "A file outside debox can only be read where runtimes provide a temp scope; "
            "copy it into a storage scope first (debox storage copy-in), or run through "
            "the runtimes module.",
        )
    dispatcher = planner.context.dispatcher
    holder = dispatcher.executor_module()
    if holder is None:
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NO_EXECUTOR",
            "no module provides an executor, so there is nothing to stage the file into",
            "Install the runtimes module, or use `debox.testing.inline_session` in tests.",
        )
    if not full.exists():
        raise _outside_not_found(path)
    report = (
        dispatcher._context_for(holder)
        .dispatch("storage.copy_in", scope=planner.temp_scope, source=str(full))
        .report
    )
    return str(report["path"])


def _outside_not_found(path: str) -> DeboxError:
    """FILE_NOT_FOUND for an outside file; one written like SCOPE:PATH is a scope's file,
    which outside= never reads."""
    if _SCOPE_FORM.match(path) and not _DRIVE.match(path):
        hint = "To read a file in a scope, use scope= and name= (debox files fetch-all SCOPE PATH)."
    else:
        hint = "Give the path of a file outside debox, e.g. C:/data/a.csv or /data/a.csv."
    return DeboxError(ErrorCategory.NOT_FOUND, "FILE_NOT_FOUND", f"no file {path}", hint)


def check_outside(tenant: TenantContext, path: str) -> None:
    """Refuse what `outside=` may not name: another tenant's folder, this tenant's scopes
    (they are read by scope and name, at their level) or state, DEBOX_HOME, and a folder.
    `plan_stage` checks it; a reader checks it first itself to refuse a bad place before a
    bad format."""
    full = _absolute(path)
    area, _ = tenant_area(tenant.root.parent.parent, tenant.name, full, path)
    if area == "files":
        raise _invalid(
            f"{path} is in this tenant's scopes",
            "Name a scope's file by its scope and name (scope=, dir=, name=), so it is read "
            "at its scope's level; outside= is for files outside debox.",
        )
    if area == "state":
        raise DeboxError(
            ErrorCategory.PERMISSION,
            "DEBOX_STATE_PATH",
            f"{path} is (or holds) debox's own state: catalogs, temp, trash or tenants",
            "Name a scope's file by its scope and name, or a file outside DEBOX_HOME.",
        )
    if full.is_dir():
        raise _invalid(
            f"{path} is a folder",
            "Copy the folder in first: debox storage copy-in SCOPE FOLDER, then read its "
            "files with a pattern (name='*.csv').",
            "OUTSIDE_NOT_A_FILE",
        )


# -- the download report -----------------------------------------------------------------


def download_report(outcome: Outcome) -> list[dict[str, Any]]:
    """One row per file a download wrote: `source`, `to_scope`, `to_dir`, `to_name`, `size`,
    `sha256` and `action` (written, overwritten or skipped). Built, in order, from the
    `storage.write_file` effect reports in `outcome.report["effects"]`; other effects are
    not files and are left out. `apply_result` calls it for every call that wrote a file."""
    rows = []
    for effect in outcome.report.get("effects", ()):
        if not isinstance(effect, Mapping) or "rel_path" not in effect:
            continue
        missing = [k for k in ("scope", "size", "sha256", "action") if k not in effect]
        if missing:
            raise DeboxError(
                ErrorCategory.INTERNAL,
                "BAD_EFFECT_REPORT",
                f"a storage.write_file effect report lacks {', '.join(missing)}",
                "This is a debox bug: the report of storage.write_file must carry scope, "
                "rel_path, size, sha256 and action. Report it with the run id.",
            )
        rel = PurePosixPath(effect["rel_path"])
        rows.append(
            {
                "source": effect.get("source"),
                "to_scope": effect["scope"],
                "to_dir": "" if rel.parent == PurePosixPath(".") else rel.parent.as_posix(),
                "to_name": rel.name,
                "size": effect["size"],
                "sha256": effect["sha256"],
                "action": effect["action"],
            }
        )
    return rows


def split_dir_name(name: str) -> tuple[str, str]:
    """`DIR/NAME` split at the last `/`; a bare name has no folder."""
    folder, _, leaf = name.rpartition("/")
    return folder, leaf


__all__ = [
    "CsvOptions",
    "ExcelOptions",
    "FileFormat",
    "FileSource",
    "FileTarget",
    "JsonOptions",
    "ParquetOptions",
    "XmlOptions",
    "arrow_type",
    "check_outside",
    "download_report",
    "fill_dir_template",
    "fill_name_template",
    "format_of",
    "planned_dir",
    "planned_name",
    "planned_path",
    "safe_name",
    "staged_name",
]
