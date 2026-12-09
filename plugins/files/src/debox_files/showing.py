"""files.show's work: what kind of file it is, and a short look at what it holds (light:
pyarrow and the readers are imported when a file needs them).

`look` names the file's kind by its extension, or by its first bytes when the extension
names none (`text`: UTF-8 with no NUL; else `binary`), and looks inside by kind: the first
20 rows of CSV, JSON and JSON Lines through the readers (with their default options), with
their columns; Parquet's columns and row count from its footer, and its first 20 rows; a
text file's first 20 lines; a zip or tar archive's members. Excel and XML files are not
opened (A9: main never needs openpyxl). A file another program holds open, or one the user
may not read, fails as a read does; one whose content the look cannot read gives a warning
instead of a preview, as its kind and size are still known.
"""

from __future__ import annotations

import codecs
import lzma
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import CsvOptions, JsonOptions
from debox.dispatch.files import format_of
from debox_files.configs import FilesConfig
from debox_files.reading import Tagged, Warn, unreadable
from debox_files.sources import Input

if TYPE_CHECKING:
    import pyarrow as pa

PREVIEW_ROWS = 20  # rows, or a text file's lines
MEMBERS_SHOWN = 1_000  # an archive's members listed; `members_total` counts them all
PEEK_BYTES = 64 * 1024  # what tells text from binary, and holds a text file's first lines
TARS = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz", ".tar.xz", ".txz")
UNOPENED = ("xlsx", "xml")
OPTIONS = {"csv": CsvOptions, "json": JsonOptions, "jsonl": JsonOptions}
BROKEN_HINT = (
    "Check that the file is complete and in the format its name says (a copy that stopped "
    "part way is broken)."
)
# a reader's own fix names options (csv={...}), which show does not take: where they go
WITH_OPTIONS = "show reads with the default options: pass the ones it needs to {fetch}."

Reader = Callable[[tuple[Input, ...], Any, FilesConfig, Warn], Tagged]
# what a broken archive raises: a bad header or end, a stream cut short, bad compression
ARCHIVE_ERRORS = (
    OSError,
    EOFError,
    zipfile.BadZipFile,
    tarfile.TarError,
    zlib.error,
    lzma.LZMAError,
)


@dataclass(frozen=True)
class Look:
    """What show found: the file's kind, the report's keys for that kind, the preview (a
    table, or None), and what it met on the way."""

    kind: str
    report: dict[str, Any] = field(default_factory=dict)
    preview: pa.Table | None = None
    warnings: tuple[Issue, ...] = ()


def kind_by_name(name: str) -> str | None:
    """The kind a file's extension names: a read's format, `zip` or `tar`; else None."""
    lower = name.lower()
    if lower.endswith(TARS):
        return "tar"
    if lower.endswith(".zip"):
        return "zip"
    return format_of(name)


def look(item: Input, *, scope: str, reader: Callable[[str], Reader], config: FilesConfig) -> Look:
    """A look at `item` (a file in `scope`); `reader(fmt)` gives a format's reader."""
    kind = kind_by_name(item.label)
    fetch = f"debox files fetch-many {scope} {item.label}"
    if kind in UNOPENED:
        shut = f"{item.label}: show does not open {kind} files"
        return Look(kind, warnings=(Issue("NO_PREVIEW", shut, f"Read it with {fetch}"),))
    try:
        if kind is None:
            return _sniffed(item)
        if kind == "parquet":
            return _parquet(item)
        if kind in ("zip", "tar"):
            return _archive(item, kind)
        return _rows(item, kind, reader(kind), config, fetch)
    except DeboxError as exc:
        if exc.category is not ErrorCategory.INVALID_INPUT:
            raise  # held open, or not readable to the user: as a read says it
        # a sniffed file that can't be read is not known to be text: binary, as the sniff says
        return Look(kind or "binary", warnings=(Issue(exc.code, exc.message, exc.hint),))


def _first(batches: Iterable[pa.RecordBatch], rows: int) -> list[pa.RecordBatch]:
    """The batches holding the first `rows` rows (at least one batch, if any was given)."""
    taken: list[pa.RecordBatch] = []
    left = rows
    for batch in batches:
        taken.append(batch.slice(0, left))
        left -= taken[-1].num_rows
        if left <= 0:
            break
    return taken


def _columns(schema: pa.Schema) -> list[dict[str, str]]:
    return [{"name": f.name, "type": str(f.type)} for f in schema]


def _rows(item: Input, kind: str, read: Reader, config: FilesConfig, fetch: str) -> Look:
    """The first rows of a CSV, JSON or JSON Lines file, read as a fetch reads them."""
    import pyarrow as pa

    met: list[Issue] = []
    tagged = read((item,), OPTIONS[kind](), config, met.append)
    with closing(tagged):
        try:
            batches = _first((batch for _, batch in tagged), PREVIEW_ROWS)
        except DeboxError as exc:
            if exc.category is not ErrorCategory.INVALID_INPUT:
                raise
            hint = f"{exc.hint} {WITH_OPTIONS.format(fetch=fetch)}".lstrip()
            raise DeboxError(exc.category, exc.code, exc.message, hint) from None
    preview = pa.Table.from_batches(batches)
    report = {"columns": _columns(preview.schema), "preview_rows": preview.num_rows}
    return Look(kind, report, preview, tuple(met))


def _parquet(item: Input) -> Look:
    """Parquet's columns and row count from its footer, and its first rows."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    try:
        file = pq.ParquetFile(item.path)
        with file:
            schema, rows = file.schema_arrow, file.metadata.num_rows
            batches = _first(file.iter_batches(batch_size=PREVIEW_ROWS), PREVIEW_ROWS)
    except (pa.ArrowException, OSError) as exc:
        raise unreadable("PARQUET_UNREADABLE", item.label, exc, BROKEN_HINT) from None
    preview = pa.Table.from_batches(batches, schema=schema)
    report = {"columns": _columns(schema), "rows": rows, "preview_rows": preview.num_rows}
    return Look("parquet", report, preview)


def _archive(item: Input, kind: str) -> Look:
    """An archive's members (folders left out): the first `MEMBERS_SHOWN`, and how many (the
    rest are counted, not kept)."""
    shown: list[dict[str, Any]] = []
    total = 0
    try:
        with item.path.open("rb") as file:
            for member in _zip_members(file) if kind == "zip" else _tar_members(file):
                total += 1
                if len(shown) < MEMBERS_SHOWN:
                    shown.append(member)
    except ARCHIVE_ERRORS as exc:
        raise unreadable("ARCHIVE_UNREADABLE", item.label, exc, BROKEN_HINT) from None
    return Look(kind, {"members": shown, "members_total": total})


def _zip_members(file: IO[bytes]) -> Iterator[dict[str, Any]]:
    with zipfile.ZipFile(file) as archive:
        for info in archive.infolist():
            if not info.is_dir():
                yield {"name": info.filename, "bytes": info.file_size}


def _tar_members(file: IO[bytes]) -> Iterator[dict[str, Any]]:
    with tarfile.open(fileobj=file, mode="r:*") as archive:  # any compression tarfile reads
        for info in archive:
            if not info.isdir():
                yield {"name": info.name, "bytes": info.size}


def _sniffed(item: Input) -> Look:
    """A file whose extension names no kind: text (UTF-8, a BOM allowed, and no NUL) with
    its first lines, else binary."""
    import pyarrow as pa

    try:
        with item.path.open("rb") as file:
            head = file.read(PEEK_BYTES)
    except OSError as exc:
        raise unreadable("FILE_UNREADABLE", item.label, exc, BROKEN_HINT) from None
    whole = item.bytes <= len(head)
    try:
        text = codecs.getincrementaldecoder("utf-8-sig")().decode(head, final=whole)
    except UnicodeDecodeError:
        return Look("binary")
    if "\x00" in text:
        return Look("binary")
    lines = text.splitlines()
    if not whole and len(lines) > 1:
        lines = lines[:-1]  # the peek may end inside the last line
    preview = pa.table({"line": pa.array(lines[:PREVIEW_ROWS], pa.string())})
    return Look("text", {"preview_rows": preview.num_rows}, preview)
