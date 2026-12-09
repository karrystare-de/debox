"""A sheet's cells for the Excel reader: their kinds and Arrow values, references (`B12`), the
formula cells with no saved value, and merged areas filled in (openpyxl, where it is used)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from debox.dispatch.files import cell_range, column_number
from debox_files.reading import INT64

if TYPE_CHECKING:
    import pyarrow as pa

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
EXACT = 2**53  # the whole numbers a double holds exactly
MISFIT = object()  # a value the column's type cannot hold
_CELL = re.compile(r"^\$?([A-Za-z]{1,3})\$?\d+$")


class Merges:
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


def uncached(row: Any) -> Iterator[int]:
    """The columns of the formula cells in `row` (an XML element) with no saved value. A text
    formula's saved value may be empty (`t="str"`, `<v></v>`): that is a value, ""."""
    column = 0
    for cell in row.findall(NS + "c"):
        column = column_of(cell.get("r"), column + 1)
        if cell.find(NS + "f") is None:
            continue
        saved = cell.find(NS + "v")
        if saved is None or (not (saved.text or "").strip() and cell.get("t") != "str"):
            yield column


def row_number(text: str | None, default: int) -> int:
    """A row's `r` attribute, or `default` (the row after the last) when it has none."""
    return int(text) if text and text.isdigit() else default


def column_of(ref: str | None, default: int) -> int:
    """The column of a cell reference (`B12` is 2), or `default` when it has none."""
    match = _CELL.match(ref or "")
    return column_number(match[1]) if match else default


def letters(column: int) -> str:
    from openpyxl.utils.cell import get_column_letter

    return get_column_letter(column) if column >= 1 else "?"


def kind(value: Any) -> str:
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


def text(value: Any) -> str:
    """A cell's value as text: TRUE/FALSE, ISO dates and times, 2 for a whole 2.0."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def column_type(values: list[Any]) -> tuple[pa.DataType, str | None]:
    """The type of a column holding `values` (a sample), and why it is text when the values
    are of kinds no one type holds (None otherwise)."""
    import pyarrow as pa

    present = [v for v in values if v is not None]
    kinds = {kind(v) for v in present}
    if not kinds or kinds == {"str"}:
        return pa.string(), None
    if kinds == {"bool"}:
        return pa.bool_(), None
    if kinds == {"int"}:
        if all(INT64[0] <= v <= INT64[1] for v in present):
            return pa.int64(), None
        return pa.string(), "whole numbers past int64"
    if kinds <= {"int", "float"}:
        if any(isinstance(v, int) and abs(v) > EXACT for v in present):
            return pa.string(), "decimals, and whole numbers too long for a double"
        return pa.float64(), None
    if kinds <= {"date", "datetime"}:
        if all(not isinstance(v, datetime) or v.time() == time(0) for v in present):
            return pa.date32(), None
        return pa.timestamp("us"), None
    if kinds == {"time"}:
        return pa.time64("us"), None
    if kinds == {"duration"}:
        return pa.duration("us"), None
    return pa.string(), f"mixed {', '.join(sorted(kinds))}"


def convert(value: Any, type_: pa.DataType) -> Any:
    """`value` as a value of `type_`, or MISFIT when the type cannot hold it exactly: text is
    never read as a number, nor a date with a time of day as a day."""
    import pyarrow as pa

    if value is None:
        return None
    if pa.types.is_string(type_):
        return value if isinstance(value, str) else text(value)
    found = kind(value)
    if pa.types.is_boolean(type_):
        return value if found == "bool" else MISFIT
    if pa.types.is_integer(type_):
        return value if found == "int" and INT64[0] <= value <= INT64[1] else MISFIT
    if pa.types.is_floating(type_):
        if found == "float" or (found == "int" and abs(value) <= EXACT):
            return float(value)
        return MISFIT
    if pa.types.is_date32(type_):
        if found == "datetime" and value.time() == time(0):
            return value.date()
        return value if found == "date" else MISFIT
    if pa.types.is_timestamp(type_):
        if found == "date":
            return datetime.combine(value, time(0))
        return value if found == "datetime" else MISFIT
    if pa.types.is_time(type_):
        return value if found == "time" else MISFIT
    if pa.types.is_duration(type_):
        return value if found == "duration" else MISFIT
    return MISFIT
