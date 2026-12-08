"""Excel workbooks (.xlsx, .xlsm) into Arrow, with openpyxl in read-only, data-only mode
(ported from main's old reader; openpyxl and defusedxml are imported where they are used).

Macros never run: an `.xlsm` is read as data, and an Excel 97-2003 file, known by its first
bytes, is XLS_NOT_SUPPORTED. A workbook is XML from outside: openpyxl parses it with
defusedxml (installed with it), and so does this reader's own pass over the sheet, so an
entity or an outside reference is XML_UNSAFE, never expanded.

Options: `sheet` (a name, any case, or a position from 0; the first by default), `header_row`
(from 1) or `range` (`B2:F100`, its first row the header), and `skip_rows` (rows below the
header). The header's cells, up to its last one that is not empty, name the columns
(`column_3` for an empty one, `a_2` for a second `a`: COLUMNS_RENAMED); cells right of them
are left out with an EXCEL_CELLS_IGNORED warning. Blank rows are skipped. Rows are named by
their number in the sheet.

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

import difflib
import itertools
import re
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import ExcelOptions
from debox.dispatch.files import cell_range, column_number
from debox_files.reading import (
    Tagged,
    Warn,
    chunks,
    column_names,
    same_columns,
    unreadable,
    unsafe_xml,
)
from debox_files.sources import Input, xls_refused

if TYPE_CHECKING:
    import pyarrow as pa

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
SAMPLE = 10_000  # the data rows the column types are taken from
OLE2 = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # how an Excel 97-2003 (.xls) file starts
INT64 = (-(2**63), 2**63 - 1)
EXACT = 2**53  # the whole numbers a double holds exactly
CODE = "EXCEL_UNREADABLE"
RESAVE = "Open the workbook in Excel or LibreOffice and save it again, then read the new file."
_CELL = re.compile(r"^\$?([A-Za-z]{1,3})\$?\d+$")
_MISFIT = object()  # a value the column's type cannot hold


@dataclass(frozen=True)
class _Row:
    index: int  # the input it came from
    number: int  # its row in the sheet, from 1
    values: tuple[Any, ...]  # in the first workbook's column order


def read(inputs: Sequence[Input], options: ExcelOptions, size: int, warn: Warn) -> Tagged:
    """The data rows of one sheet of each workbook, in order, in the first one's columns."""
    import pyarrow as pa

    table = _Table(inputs, options, warn)
    rows = table.rows()
    try:
        sample = list(itertools.islice(rows, SAMPLE))
        schema = table.schema(sample)
        empty = True
        for chunk in chunks(itertools.chain(sample, rows), size):
            empty = False
            yield chunk[0].index, table.batch(chunk, schema)
        if empty:
            yield 0, pa.RecordBatch.from_pylist([], schema=schema)
    finally:
        rows.close()  # closes the open workbook when the caller stops early


class _Table:
    """One read: the first workbook's columns, and each workbook's sheet in turn."""

    def __init__(self, inputs: Sequence[Input], options: ExcelOptions, warn: Warn) -> None:
        self.inputs, self.options, self.warn = inputs, options, warn
        self.names: list[str] = []
        self.sheets: list[str] = []  # the title of the sheet read in each workbook

    def rows(self) -> Iterator[_Row]:
        first = self.inputs[0]
        for index, item in enumerate(self.inputs):
            with _Sheet(item, self.options) as sheet:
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

    def _ignored(self, sheet: _Sheet) -> None:
        row, column = sheet.first_ignored or (0, 0)
        many = sheet.ignored > 1
        self.warn(
            Issue(
                "EXCEL_CELLS_IGNORED",
                f"{sheet.where}: {sheet.ignored} cell{'s' if many else ''} right of the "
                f"header's last column {'were' if many else 'was'} not read (the first in "
                f"row {row}, column {_letters(column)})",
                f"Give the column a header in row {sheet.header_row} to read it, or set "
                "excel={'range': ...} to the cells of the table (e.g. 'A1:F100').",
            )
        )

    def schema(self, sample: Sequence[_Row]) -> pa.Schema:
        import pyarrow as pa

        return pa.schema(
            [(n, self._type(n, [r.values[i] for r in sample])) for i, n in enumerate(self.names)]
        )

    def _type(self, name: str, values: list[Any]) -> pa.DataType:
        import pyarrow as pa

        present = [v for v in values if v is not None]
        kinds = {_kind(v) for v in present}
        if not kinds:
            return pa.string()
        if kinds == {"bool"}:
            return pa.bool_()
        if kinds == {"int"}:
            if all(INT64[0] <= v <= INT64[1] for v in present):
                return pa.int64()
            return self._widened(name, "whole numbers past int64")
        if kinds <= {"int", "float"}:
            if any(isinstance(v, int) and abs(v) > EXACT for v in present):
                return self._widened(name, "decimals, and whole numbers too long for a double")
            return pa.float64()
        if kinds <= {"date", "datetime"}:
            if all(not isinstance(v, datetime) or v.time() == time(0) for v in present):
                return pa.date32()
            return pa.timestamp("us")
        if kinds == {"time"}:
            return pa.time64("us")
        if kinds == {"duration"}:
            return pa.duration("us")
        if kinds != {"str"}:
            return self._widened(name, f"mixed {', '.join(sorted(kinds))}")
        return pa.string()

    def _widened(self, name: str, what: str) -> pa.DataType:
        import pyarrow as pa

        self.warn(
            Issue(
                "EXCEL_TYPE_WIDENED",
                f"`{name}`: {what}; read as text",
                "To read it as another type, make every value in the column that kind in the "
                "workbook.",
            )
        )
        return pa.string()

    def batch(self, rows: list[_Row], schema: pa.Schema) -> pa.RecordBatch:
        """The rows, all from one workbook, as a batch of `schema`."""
        import pyarrow as pa

        arrays = []
        for i, field in enumerate(schema):
            values = []
            for row in rows:
                value = _convert(row.values[i], field.type)
                if value is _MISFIT:
                    raise self._drift(row, field)
                values.append(value)
            arrays.append(pa.array(values, type=field.type))
        return pa.RecordBatch.from_arrays(arrays, schema=schema)

    def _drift(self, row: _Row, field: pa.Field) -> DeboxError:
        label = self.inputs[row.index].label
        return DeboxError(
            ErrorCategory.INVALID_INPUT,
            "SCHEMA_DRIFT",
            f"{label}, sheet {self.sheets[row.index]}, row {row.number}: `{field.name}` does "
            f"not fit {field.type}, the type taken from the first {SAMPLE:_} rows",
            "Make the column hold one kind of value in the workbook (format its cells as Text "
            "to read them all as text), then read it again.",
        )


class _Sheet:
    """The sheet read in one workbook, open: its header read, its data rows to come."""

    def __init__(self, item: Input, options: ExcelOptions) -> None:
        self.item, self.options = item, options
        bounds = options.bounds()
        self.first_col = bounds[0] if bounds else 1
        self.header_row = bounds[1] if bounds else options.header_row
        self.last_col = bounds[2] if bounds else None
        self.last_row = bounds[3] if bounds else None
        self.title = ""
        self.names: list[str] = []
        self.renamed: list[str] = []
        self.merges = _Merges((), self.first_col, self.last_col, self.header_row, self.last_row)
        self.ignored = 0  # cells right of the header that hold a value
        self.first_ignored: tuple[int, int] | None = None  # (row, column) of the first
        self._book: Any = None
        self._stream: Any = None

    @property
    def where(self) -> str:
        return f"{self.item.label}, sheet {self.title}"

    def __enter__(self) -> _Sheet:
        self._file = self.item.path.open("rb")
        try:
            self._open()
        except BaseException:
            self._close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self._close()

    def _close(self) -> None:
        if self._stream is not None:
            self._stream.close()
        if self._book is not None:
            self._book.close()
        self._file.close()

    def _open(self) -> None:
        import openpyxl

        if self._file.read(len(OLE2)) == OLE2:
            raise xls_refused(self.item.label)
        self._file.seek(0)
        try:  # a file object: openpyxl would refuse a path whose extension it does not know
            self._book = openpyxl.load_workbook(
                self._file, read_only=True, data_only=True, keep_vba=False, keep_links=False
            )
        except _failures() as exc:
            raise self._failure(exc) from None
        sheet = self._pick(self._book.worksheets)
        self.title = sheet.title
        uncached, merged = self._scan(sheet._worksheet_path)
        self.merges = _Merges(merged, self.first_col, self.last_col, self.header_row, self.last_row)
        sheet.reset_dimensions()  # a sheet's stated size can be wrong; read every cell it has
        self._stream = sheet.iter_rows(
            min_row=self.header_row,
            max_row=self.last_row,
            min_col=self.first_col,
            max_col=self.last_col,
            values_only=True,
        )
        self._header()
        width = len(self.names)
        bad = [(r, c) for r, c in uncached if self.first_col <= c < self.first_col + width]
        if bad:
            cells = ", ".join(f"{_letters(c)}{r}" for r, c in bad[:3])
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
        through defusedxml, forgetting each row once it is read."""
        from defusedxml.ElementTree import iterparse

        uncached: list[tuple[int, int]] = []
        merged: list[str] = []
        number = 0
        data = None
        try:
            with zipfile.ZipFile(self.item.path) as z, z.open(member) as fh:
                for event, el in iterparse(fh, events=("start", "end")):
                    if event == "start":
                        if el.tag == NS + "sheetData":
                            data = el
                    elif el.tag == NS + "row":
                        number = _number(el.get("r"), number + 1)
                        if self._read(number):
                            uncached.extend((number, c) for c in _uncached(el))
                        if data is not None:
                            data.clear()
                    elif el.tag == NS + "mergeCell":
                        merged.append(el.get("ref") or "")
        except _failures() as exc:
            raise self._failure(exc) from None
        return uncached, merged

    def _read(self, number: int) -> bool:
        """Whether row `number` is the header or below it, inside `range`."""
        return number >= self.header_row and (self.last_row is None or number <= self.last_row)

    def _header(self) -> None:
        header = self._next()
        cells = self.merges.fill(self.header_row, list(header or ()))
        texts = [None if v is None else _text(v).strip() or None for v in cells]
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
            raw = self._next()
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

    def _next(self) -> tuple[Any, ...] | None:
        try:
            return next(self._stream, None)
        except _failures() as exc:
            raise self._failure(exc) from None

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


class _Merges:
    """The merged areas over the cells read. In read-only mode openpyxl gives an area's value
    to its top-left cell only; every other cell of the area takes it here, row by row, with
    only the areas over the current row held."""

    def __init__(
        self,
        refs: Iterable[str],
        first_col: int,
        last_col: int | None,
        first_row: int,
        last_row: int | None,
    ) -> None:
        self.first_col = first_col
        areas = [a for a in map(cell_range, refs) if a is not None]
        self.areas = sorted(
            (
                a
                for a in areas
                if a[2] >= first_col
                and (last_col is None or a[0] <= last_col)
                and a[3] >= first_row
                and (last_row is None or a[1] <= last_row)
            ),
            key=lambda a: a[1],
        )
        self.last_col = last_col
        self.any = bool(self.areas)
        self._next = 0
        self._open: list[tuple[tuple[int, int, int, int], list[Any]]] = []  # area, its value

    def fill(self, number: int, values: list[Any]) -> list[Any]:
        """Row `number`'s `values` (from the first column read) with its merged cells filled."""
        while self._next < len(self.areas) and self.areas[self._next][1] <= number:
            self._open.append((self.areas[self._next], [None]))
            self._next += 1
        self._open = [(a, v) for a, v in self._open if a[3] >= number]
        for (c1, r1, c2, _), value in self._open:
            if number == r1:
                at = c1 - self.first_col
                value[0] = values[at] if 0 <= at < len(values) else None
            last = c2 if self.last_col is None else min(c2, self.last_col)
            for column in range(max(c1, self.first_col), last + 1):
                if (number, column) == (r1, c1):
                    continue
                at = column - self.first_col
                if at >= len(values):
                    values.extend([None] * (at + 1 - len(values)))
                values[at] = value[0]
        return values


def _failures() -> tuple[type[BaseException], ...]:
    """What openpyxl and the XML parser raise on a damaged or unsafe workbook."""
    from defusedxml.ElementTree import ParseError
    from openpyxl.utils.exceptions import InvalidFileException

    return (OSError, ValueError, KeyError, zipfile.BadZipFile, InvalidFileException, ParseError)


def _uncached(row: Any) -> Iterator[int]:
    """The columns of the formula cells in `row` (an XML element) with no saved value. A text
    formula's saved value may be empty (`t="str"`, `<v></v>`): that is a value, ""."""
    column = 0
    for cell in row.findall(NS + "c"):
        column = _column(cell.get("r"), column + 1)
        if cell.find(NS + "f") is None:
            continue
        saved = cell.find(NS + "v")
        if saved is None or (not (saved.text or "").strip() and cell.get("t") != "str"):
            yield column


def _number(text: str | None, default: int) -> int:
    return int(text) if text and text.isdigit() else default


def _column(ref: str | None, default: int) -> int:
    match = _CELL.match(ref or "")
    return column_number(match[1]) if match else default


def _letters(column: int) -> str:
    from openpyxl.utils.cell import get_column_letter

    return get_column_letter(column) if column >= 1 else "?"


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, time):
        return "time"
    if isinstance(value, timedelta):
        return "duration"
    return "str"


def _text(value: Any) -> str:
    """A cell's value as text: TRUE/FALSE, ISO dates and times, 2 for a whole 2.0."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _convert(value: Any, type_: pa.DataType) -> Any:
    """`value` as a value of `type_`, or _MISFIT when the type cannot hold it exactly: text is
    never read as a number, nor a date with a time of day as a day."""
    import pyarrow as pa

    if value is None:
        return None
    if pa.types.is_string(type_):
        return value if isinstance(value, str) else _text(value)
    kind = _kind(value)
    if pa.types.is_boolean(type_):
        return value if kind == "bool" else _MISFIT
    if pa.types.is_integer(type_):
        return value if kind == "int" and INT64[0] <= value <= INT64[1] else _MISFIT
    if pa.types.is_floating(type_):
        if kind == "float" or (kind == "int" and abs(value) <= EXACT):
            return float(value)
        return _MISFIT
    if pa.types.is_date32(type_):
        if kind == "datetime" and value.time() == time(0):
            return value.date()
        return value if kind == "date" else _MISFIT
    if pa.types.is_timestamp(type_):
        if kind == "date":
            return datetime.combine(value, time(0))
        return value if kind == "datetime" else _MISFIT
    if pa.types.is_time(type_):
        return value if kind == "time" else _MISFIT
    if pa.types.is_duration(type_):
        return value if kind == "duration" else _MISFIT
    return _MISFIT
