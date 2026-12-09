"""Excel workbooks (.xlsx, .xlsm) into Arrow, with openpyxl in read-only, data-only mode
(ported from main's old reader; openpyxl and defusedxml are imported where they are used).

Macros never run: an `.xlsm` is read as data, and an Excel 97-2003 file, known by its first
bytes, is XLS_NOT_SUPPORTED. A workbook is XML from outside: openpyxl parses it with
defusedxml (installed with it), and so does this reader's own pass over the sheet, so an
entity or an outside reference is XML_UNSAFE, never expanded.

Options: `sheet` (a name, any case, or a position from 0; the first by default), `header_row`
(from 1) or `range` (`B2:F100`, its first row the header), `skip_rows` (rows below the
header) and `types` (as CSV's: a column's cells as text, cast; EXCEL_CAST_FAILED names the
row of a cell that does not fit). The header's cells, up to its last one that is not empty,
name the columns (`column_3` for an empty one, `a_2` for a second `a`: COLUMNS_RENAMED);
cells right of them are left out with an EXCEL_CELLS_IGNORED warning. Blank rows are skipped.
Rows are named by their number in the sheet.

Dates use the workbook's own epoch (1900 or 1904), as openpyxl reads them. Text cells stay
text, so `001` keeps its zeros. A merged area takes its top-left value (EXCEL_MERGED_CELLS).
A formula with no saved value (a file saved by a tool that does not calculate) is
FORMULA_NOT_CACHED rather than an empty cell. The types come from the first SAMPLE data rows
(of every workbook read, in order): whole numbers int64; numbers double (Excel keeps every
number as one, so it is the cell's exact value); dates all at midnight date32, other dates
timestamp; times time64; durations duration; booleans bool; text, or a mix, text
(EXCEL_TYPE_WIDENED names the column). A later value the column's type cannot hold exactly
(text in a number column, a time of day in a date column) is SCHEMA_DRIFT naming its row,
never cast. Messages name the file, the sheet, the row and the column, never a value.
"""

from __future__ import annotations

import contextlib
import difflib
import itertools
import re
import warnings
import zipfile
import zlib
from collections.abc import Generator, Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import ExcelOptions
from debox.dispatch.files import MAX_COLUMN, arrow_type
from debox_files.configs import FilesConfig
from debox_files.reading import (
    CastFailed,
    Tagged,
    Warn,
    cast_failed,
    cast_text,
    chunks,
    column_names,
    no_typed_column,
    same_columns,
    unreadable,
    unsafe_xml,
)
from debox_files.sources import Input, xls_refused
from debox_files.types.excel import package
from debox_files.types.excel.cells import (
    MISFIT,
    NS,
    Merges,
    column_type,
    convert,
    letters,
    row_number,
    text,
    uncached,
)

if TYPE_CHECKING:
    import pyarrow as pa

SAMPLE = 10_000  # the data rows the column types are taken from
BLOCK = 256  # the rows taken from openpyxl under one catch of its warnings
# openpyxl's warning for a date serial out of range, which goes on to quote the value
_DATE_SERIAL = re.compile(r"Cell (\$?[A-Z]{1,3}\$?\d+) is marked as a date")
OLE2 = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # how an Excel 97-2003 (.xls) file starts
CODE = "EXCEL_UNREADABLE"
RESAVE = "Open the workbook in Excel or LibreOffice and save it again, then read the new file."


@dataclass(frozen=True)
class _Row:
    index: int  # the input it came from
    number: int  # its row in the sheet, from 1
    values: tuple[Any, ...]  # in the first workbook's column order


def read(inputs: Sequence[Input], options: ExcelOptions, config: FilesConfig, warn: Warn) -> Tagged:
    """The data rows of one sheet of each workbook, in order, in the first one's columns."""
    import pyarrow as pa

    table = _Table(inputs, options, config, warn)
    rows = table.rows()
    try:
        sample = list(itertools.islice(rows, SAMPLE))
        schema = table.schema(sample)
        empty = True
        for chunk in chunks(itertools.chain(sample, rows), config.fetch_size):
            empty = False
            yield chunk[0].index, table.batch(chunk, schema)
        if empty:
            yield 0, pa.RecordBatch.from_pylist([], schema=schema)
    finally:
        rows.close()  # closes the open workbook when the caller stops early


class _Table:
    """One read: the first workbook's columns, and each workbook's sheet in turn."""

    def __init__(
        self, inputs: Sequence[Input], options: ExcelOptions, config: FilesConfig, warn: Warn
    ) -> None:
        self.inputs, self.options, self.config, self.warn = inputs, options, config, warn
        self.names: list[str] = []
        self.sheets: list[str] = []  # the title of the sheet read in each workbook

    def rows(self) -> Iterator[_Row]:
        first = self.inputs[0]
        for index, item in enumerate(self.inputs):
            with _Sheet(item, self.options, self.config) as sheet:
                self.sheets.append(sheet.title)
                if index == 0:
                    self.names = sheet.names
                    self._renamed(sheet)
                else:
                    same_columns(first, item, self.names, sheet.names)
                if sheet.merges.any:
                    self.warn(
                        Issue(
                            "EXCEL_MERGED_CELLS",
                            f"{sheet.where}: merged cells take their top-left value",
                            "Unmerge the cells in the workbook to read each one as it is.",
                        )
                    )
                order = [sheet.names.index(n) for n in self.names]
                for number, values in sheet.rows():
                    yield _Row(index, number, tuple(values[i] for i in order))
                if sheet.ignored:
                    self._ignored(sheet)
                if sheet.bad_dates:
                    self._bad_dates(sheet)

    def _renamed(self, sheet: _Sheet) -> None:
        if sheet.renamed:
            self.warn(
                Issue(
                    "COLUMNS_RENAMED",
                    f"{sheet.where}: header cells that were empty or repeated were given "
                    "names: " + ", ".join(f"`{n}`" for n in sheet.renamed),
                    "Use these names in columns=; to change them, fill in the header cells "
                    "in the workbook.",
                )
            )

    def _bad_dates(self, sheet: _Sheet) -> None:
        many = len(sheet.bad_dates) > 1
        self.warn(
            Issue(
                "EXCEL_DATE_OUT_OF_RANGE",
                f"{sheet.where}: {len(sheet.bad_dates)} cell{'s' if many else ''} formatted as "
                f"a date hold{'' if many else 's'} a number past Excel's dates (the first "
                f"{sheet.bad_dates[0]}), read as the error #VALUE!",
                "Format the cells as numbers in the workbook to read their numbers, or correct "
                "the dates.",
            )
        )

    def _ignored(self, sheet: _Sheet) -> None:
        row, column = sheet.first_ignored or (0, 0)
        many = sheet.ignored > 1
        self.warn(
            Issue(
                "EXCEL_CELLS_IGNORED",
                f"{sheet.where}: {sheet.ignored} cell{'s' if many else ''} right of the "
                f"header's last column {'were' if many else 'was'} not read (the first in "
                f"row {row}, column {letters(column)})",
                f"Give the column a header in row {sheet.header_row} to read it, or set "
                "excel={'range': ...} to the cells of the table (e.g. 'A1:F100').",
            )
        )

    def schema(self, sample: Sequence[_Row]) -> pa.Schema:
        """The columns' types: those `types` names, else taken from the sample. A name
        `types` gives that the sheet has not is COLUMN_NOT_FOUND."""
        import pyarrow as pa

        for name in self.options.types:
            if name not in self.names:
                raise no_typed_column(self.inputs[0].label, name, self.names, "excel")
        typed = {n: arrow_type(t) for n, t in self.options.types.items()}
        return pa.schema(
            [
                (n, typed[n] if n in typed else self._type(n, [r.values[i] for r in sample]))
                for i, n in enumerate(self.names)
            ]
        )

    def _type(self, name: str, values: list[Any]) -> pa.DataType:
        found, widened = column_type(values)
        if widened is not None:
            self.warn(
                Issue(
                    "EXCEL_TYPE_WIDENED",
                    f"`{name}`: {widened}; read as text",
                    f"Set its type with excel={{'types': {{{name!r}: '...'}}}} (e.g. "
                    "'decimal128(18, 2)'), or make every value in the column one kind in the "
                    "workbook.",
                )
            )
        return found

    def batch(self, rows: list[_Row], schema: pa.Schema) -> pa.RecordBatch:
        """The rows, all from one workbook, as a batch of `schema`: a column `types` names
        as its cells' text cast to the type (`cast_text`, as CSV's), any other cell by cell."""
        import pyarrow as pa

        arrays = []
        for i, field in enumerate(schema):
            if field.name in self.options.types:
                arrays.append(self._cast(rows, i, field))
                continue
            values = []
            for row in rows:
                value = convert(row.values[i], field.type)
                if value is MISFIT:
                    raise self._drift(row, field)
                values.append(value)
            arrays.append(pa.array(values, type=field.type))
        return pa.RecordBatch.from_arrays(arrays, schema=schema)

    def _cast(self, rows: list[_Row], i: int, field: pa.Field) -> pa.Array:
        """Column `i` of `rows` as text, then as `field`'s type; EXCEL_CAST_FAILED names the
        sheet and the row of the first cell that does not fit, never its value."""
        import pyarrow as pa

        cells = [None if (v := row.values[i]) is None else text(v) for row in rows]
        try:
            return cast_text(pa.array(cells, pa.string()), field.type)
        except CastFailed as failed:
            first = rows[0 if failed.at is None else failed.at]
            what = (
                "text cannot be read as that type"
                if failed.at is None
                else f"sheet {self.sheets[first.index]}, row {first.number} holds a value that "
                "is not one"
            )
            label = self.inputs[first.index].label
            raise cast_failed("EXCEL_CAST_FAILED", label, field, what, "excel") from None

    def _drift(self, row: _Row, field: pa.Field) -> DeboxError:
        label = self.inputs[row.index].label
        return DeboxError(
            ErrorCategory.INVALID_INPUT,
            "SCHEMA_DRIFT",
            f"{label}, sheet {self.sheets[row.index]}, row {row.number}: `{field.name}` does "
            f"not fit {field.type}, the type taken from the first {SAMPLE:_} rows",
            f"Set its type with excel={{'types': {{{field.name!r}: 'string'}}}} to read every "
            "value as text (or another type they all fit), or make the column hold one kind of "
            "value in the workbook, then read it again.",
        )


class _Sheet:
    """The sheet read in one workbook, open: its header read, its data rows to come."""

    def __init__(self, item: Input, options: ExcelOptions, limits: FilesConfig) -> None:
        self.item, self.options, self.limits = item, options, limits
        bounds = options.bounds()
        self.first_col = bounds[0] if bounds else 1
        self.header_row = bounds[1] if bounds else options.header_row
        self.last_col = bounds[2] if bounds else None
        self.last_row = bounds[3] if bounds else None
        self.title = ""
        self.names: list[str] = []
        self.renamed: list[str] = []
        self.merges = Merges((), self.first_col, self.last_col, self.header_row, self.last_row)
        self.ignored = 0  # cells right of the header that hold a value
        self.first_ignored: tuple[int, int] | None = None  # (row, column) of the first
        self._book: Any = None
        self._stream: Any = None
        self._rows: Generator[tuple[Any, ...]] = (row for row in ())  # openpyxl's, in blocks
        self.bad_dates: list[str] = []  # cells holding a date serial out of range

    @property
    def where(self) -> str:
        return f"{self.item.label}, sheet {self.title}"

    def __enter__(self) -> _Sheet:
        try:
            self._file = self.item.path.open("rb")
        except OSError as exc:
            raise unreadable(CODE, self.item.label, exc) from None
        try:
            self._open()
        except BaseException:
            self._close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self._close()

    def _close(self) -> None:
        self._rows.close()
        if self._stream is not None:
            self._stream.close()
        if self._book is not None:
            self._book.close()
        self._file.close()

    def _open(self) -> None:
        import openpyxl

        if self._file.read(len(OLE2)) == OLE2:
            raise xls_refused(self.item.label)
        try:
            self._file.seek(0)
            package.check(self._file, self.item.label, self.limits)  # before it costs memory
            self._file.seek(0)
            # a file object: openpyxl would refuse a path whose extension it does not know
            with self._quiet():
                self._book = openpyxl.load_workbook(
                    self._file, read_only=True, data_only=True, keep_vba=False, keep_links=False
                )
        except _failures() as exc:
            raise self._failure(exc) from None
        sheet = self._pick(self._book.worksheets)
        self.title = sheet.title
        unsaved, merged = self._scan(sheet._worksheet_path)
        self.merges = Merges(merged, self.first_col, self.last_col, self.header_row, self.last_row)
        sheet.reset_dimensions()  # a sheet's stated size can be wrong; read every cell it has
        self._stream = sheet.iter_rows(
            min_row=self.header_row,
            max_row=self.last_row,
            min_col=self.first_col,
            max_col=self.last_col,
            values_only=True,
        )
        self._rows = self._blocks()
        self._header()
        width = len(self.names)
        bad = [(r, c) for r, c in unsaved if self.first_col <= c < self.first_col + width]
        if bad:
            cells = ", ".join(f"{letters(c)}{r}" for r, c in bad[:3])
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "FORMULA_NOT_CACHED",
                f"{self.where}: {len(bad)} formula cell{'s have' if len(bad) > 1 else ' has'} "
                f"no saved value (e.g. {cells})",
                "Open and save the file in Excel or LibreOffice so its values are calculated, "
                "then read it again.",
            )

    def _pick(self, sheets: Sequence[Any]) -> Any:
        """The sheet `sheet` names: by name (any case, as Excel compares them) or position."""
        titles = [s.title for s in sheets]
        wanted = self.options.sheet
        listing = f"Its sheets: {', '.join(titles[:20])}{', ...' if len(titles) > 20 else ''}."
        if wanted is None and sheets:
            return sheets[0]
        if isinstance(wanted, int) and wanted < len(sheets):
            return sheets[wanted]
        if isinstance(wanted, str):
            folded = [t.casefold() for t in titles]
            if wanted.casefold() in folded:
                return sheets[folded.index(wanted.casefold())]
            near = difflib.get_close_matches(wanted, titles, n=1)
            message = f"{self.item.label} has no sheet {wanted!r}"
            hint = (f"Did you mean `{near[0]}`? " if near else "") + listing
        elif sheets:
            message = f"{self.item.label} has no sheet {wanted}: its sheets are numbered 0 to "
            message += str(len(sheets) - 1)
            hint = listing
        else:
            message, hint = f"{self.item.label} has no worksheet", "Read a workbook with data."
        raise DeboxError(ErrorCategory.INVALID_INPUT, "SHEET_NOT_FOUND", message, hint)

    def _scan(self, member: str) -> tuple[list[tuple[int, int]], list[str]]:
        """The formula cells in the rows read that have no saved value, as (row, column), and
        the merged areas: a read-only sheet gives neither. One pass over the sheet's XML,
        through defusedxml, forgetting each row once it is read. A row of more cells than
        Excel has columns is EXCEL_ROW_TOO_WIDE as its cells start, before it is held."""
        from defusedxml.ElementTree import iterparse

        unsaved: list[tuple[int, int]] = []
        merged: list[str] = []
        number = cells = 0
        data = None
        try:
            with zipfile.ZipFile(self.item.path) as z, z.open(member) as fh:
                for event, el in iterparse(fh, events=("start", "end")):
                    if event == "start":
                        if el.tag == NS + "c":
                            cells += 1
                            if cells > MAX_COLUMN:
                                raise self._too_wide(number)
                        elif el.tag == NS + "row":
                            number, cells = row_number(el.get("r"), number + 1), 0
                        elif el.tag == NS + "sheetData":
                            data = el
                    elif el.tag == NS + "row":
                        if self._read(number):
                            unsaved.extend((number, c) for c in uncached(el))
                        if data is not None:
                            data.clear()
                    elif el.tag == NS + "mergeCell":
                        merged.append(el.get("ref") or "")
        except _failures() as exc:
            raise self._failure(exc) from None
        return unsaved, merged

    def _too_wide(self, number: int) -> DeboxError:
        return DeboxError(
            ErrorCategory.INVALID_INPUT,
            "EXCEL_ROW_TOO_WIDE",
            f"{self.where}, row {number}: more than {MAX_COLUMN:_} cells, past Excel's last "
            "column (XFD)",
            "Excel never writes such a row: open and save the workbook in Excel, or export the "
            "sheet as CSV.",
        )

    def _read(self, number: int) -> bool:
        """Whether row `number` is the header or below it, inside `range`."""
        return number >= self.header_row and (self.last_row is None or number <= self.last_row)

    def _header(self) -> None:
        header = next(self._rows, None)
        cells = self.merges.fill(self.header_row, list(header or ()))
        texts = [None if v is None else text(v).strip() or None for v in cells]
        named = [i for i, t in enumerate(texts) if t is not None]
        if not named:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "EMPTY_SHEET",
                f"{self.where}: row {self.header_row} holds no header",
                "Set header_row to the row with the column names (rows count from 1), or "
                "range to the table's cells (excel={'range': 'B2:F100'}).",
            )
        self.names, self.renamed = column_names(texts, named[-1] + 1)

    def rows(self) -> Iterator[tuple[int, list[Any]]]:
        """The data rows below the header, as (row number, a value per column); blank rows
        and the first `skip_rows` are left out, and cells right of the header counted."""
        width = len(self.names)
        for number in itertools.count(self.header_row + 1):
            raw = next(self._rows, None)
            if raw is None:
                return
            values = self.merges.fill(number, list(raw))
            if number - self.header_row <= self.options.skip_rows:
                continue
            beyond = [i for i in range(width, len(values)) if values[i] is not None]
            if beyond:
                self.ignored += len(beyond)
                self.first_ignored = self.first_ignored or (number, self.first_col + beyond[0])
            row = values[:width] + [None] * (width - len(values))
            if any(v is not None for v in row):
                yield number, row

    def _blocks(self) -> Generator[tuple[Any, ...]]:
        """openpyxl's rows, taken BLOCK at a time under one catch of its warnings."""
        while True:
            with self._quiet():
                try:
                    block = list(itertools.islice(self._stream, BLOCK))
                except _failures() as exc:
                    raise self._failure(exc) from None
            if not block:
                return
            yield from block

    @contextlib.contextmanager
    def _quiet(self) -> Iterator[None]:
        """openpyxl's warnings, caught: some quote a cell's value, and a runtime's stderr
        reaches a notebook. A date serial out of range is kept by its cell, for
        EXCEL_DATE_OUT_OF_RANGE; the others (styles, extensions it drops) say nothing about
        the data read."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            yield
        for warning in caught:
            if found := _DATE_SERIAL.match(str(warning.message)):
                self.bad_dates.append(found[1])

    def _failure(self, exc: BaseException) -> DeboxError:
        """XML_UNSAFE when defusedxml refused a part of the workbook (openpyxl wraps it),
        else EXCEL_UNREADABLE naming the exception's type only."""
        from defusedxml import DefusedXmlException

        seen: BaseException | None = exc
        for _ in range(8):  # the chain of causes, not forever
            if seen is None:
                break
            if isinstance(seen, DefusedXmlException):
                return unsafe_xml(self.item.label, RESAVE)
            seen = seen.__cause__ or seen.__context__
        return unreadable(CODE, self.item.label, exc)


def _failures() -> tuple[type[BaseException], ...]:
    """What zipfile, zlib, openpyxl and the XML parser raise on a damaged or unsafe workbook
    (zlib.error for damaged zipped bytes, EOFError for a stream that ends too soon)."""
    from defusedxml.ElementTree import ParseError
    from openpyxl.utils.exceptions import InvalidFileException

    return (
        OSError,
        ValueError,
        KeyError,
        EOFError,
        zlib.error,
        zipfile.BadZipFile,
        InvalidFileException,
        ParseError,
    )
