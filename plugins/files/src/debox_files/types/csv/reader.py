"""CSV files into Arrow (pyarrow.csv and pyarrow.compute, imported where they are used),
keeping what is in them.

Every column is read as text, then cast by a plan made from all of its values, in every file
a pattern reads (the old DuckDB reader's decisions, without a silent double):

- a column of numbers with a leading zero (`001`) stays text: codes and ids keep their zeros;
- whole numbers are int64 (decimal128(38, 0) past it); numbers with a decimal point are
  decimal128(38, the widest scale); numbers no exact type holds (more than 38 digits, an
  exponent, NaN, infinity) stay text with a CSV_KEPT_AS_TEXT warning;
- true/false, t/f and yes/no (any case) are bool; ISO dates are date32, ISO timestamps
  timestamp (in UTC when every value has an offset), times of day time64; a value that is
  no real date (2026-02-30) keeps its column text;
- `csv={'types': {column: type}}` sets a column's type instead.

Values are trimmed before they are cast. The bytes are decoded strictly first: one that is
not `encoding` fails with its offset (ENCODING_MISMATCH), never a guess; and a quote that
opens a value and never closes (a file cut short) fails with its row (CSV_UNTERMINATED_QUOTE)
instead of reading the rest of the file into one value. Rows count from 1
with the header and the skipped rows; blank lines are not rows. Messages name the file, the
column and the row, never a value.
"""

from __future__ import annotations

import codecs
import difflib
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import CsvOptions
from debox.dispatch.files import TYPE_NAMES, arrow_type
from debox_files.reading import Tagged, Warn, same_columns, unreadable
from debox_files.sources import Input

if TYPE_CHECKING:
    import pyarrow as pa

CHUNK = 1 << 20  # bytes decoded at a time while checking the encoding
BLOCK = 1 << 20  # bytes pyarrow parses at a time
BLANK = " \t\r\n﻿"  # what an empty file may still hold
TRUE = ("true", "t", "yes", "1")
FALSE = ("false", "f", "no", "0")
DELIMITERS = (",", ";", "\t", "|")
# what every (trimmed) value of a column of each kind looks like, any case
_STAMP = r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?"
PATTERNS = {
    "bool": r"^(true|false|t|f|yes|no)$",
    "int": r"^-?\d+$",
    "decimal": r"^-?(\d+\.?\d*|\.\d+)$",
    "number": r"^-?((\d+\.?\d*|\.\d+)(e[+-]?\d+)?|nan|inf|infinity)$",
    "date": r"^\d{4}-\d{2}-\d{2}$",
    "timestamp": f"^{_STAMP}$",
    "timestamptz": f"^{_STAMP}(z|[+-]\\d{{2}}(:?\\d{{2}})?)$",
    "time": r"^\d{2}:\d{2}:\d{2}(\.\d{1,9})?$",
}


def read(inputs: Sequence[Input], options: CsvOptions, size: int, warn: Warn) -> Tagged:
    """Each file's rows in order, cast by one plan made from every file's values, with the
    first file's columns in its order (SCHEMA_MISMATCH when a file has others)."""
    import pyarrow as pa

    files = [_File(item, options) for item in inputs]
    first = files[0]
    for other in files[1:]:
        same_columns(first.item, other.item, first.names, other.names)
    _warn_about_names(first, options, warn)
    schema = pa.schema(_plan(files, options, warn).items())
    any_rows = False
    for index, file in enumerate(files):
        for row, batch in file.batches():
            any_rows = True
            yield index, _cast(file.item, row, batch.select(first.names), schema)
    if not any_rows:  # a header and nothing else: the columns, as text
        yield 0, pa.RecordBatch.from_pylist([], schema=schema)


class _File:
    """One CSV file: its bytes checked, its header read; its rows given as text."""

    def __init__(self, item: Input, options: CsvOptions) -> None:
        self.item, self.options = item, options
        unclosed = _check_decoding(item, options)
        name = codecs.lookup(options.encoding).name
        # pyarrow reads UTF-8 itself (a BOM included); other encodings through Python's codec
        self.encoding = "utf8" if name in ("utf-8", "utf-8-sig") else options.encoding
        self.count = self._count()
        if unclosed:
            raise self._unclosed()
        self.header = self._header() if options.header else None
        self.names, self.renamed = column_names(self.header, self.count)

    def batches(self) -> Iterator[tuple[int, pa.RecordBatch]]:
        """The data rows as text (null where `null_values` says), named, each batch with the
        CSV row number of its first row. A row with too many or too few fields fails."""
        import pyarrow as pa

        row = self.options.skip_rows + 1
        skip_header = self.options.header
        for batch in self._text():
            if skip_header:
                batch, row, skip_header = batch.slice(1), row + 1, False
            if batch.num_rows:
                columns = [self._nulls(c) for c in batch.columns]
                yield row, pa.RecordBatch.from_arrays(columns, names=self.names)
                row += batch.num_rows

    def _text(self) -> Iterator[pa.RecordBatch]:
        import pyarrow as pa

        bad: list[Any] = []

        def skip(row: Any) -> str:  # pyarrow ignores what a handler raises: note it, then fail
            bad.append(row)
            return "skip"

        reader = self._open({f"f{i}": pa.string() for i in range(self.count)}, skip)
        try:
            while True:
                try:
                    batch = reader.read_next_batch()
                except StopIteration:
                    break
                except pa.ArrowException as exc:
                    raise unreadable("CSV_UNREADABLE", self.item.label, exc) from None
                if bad:
                    raise self._bad_row(bad[0])
                yield batch
        finally:
            reader.close()

    def _count(self) -> int:
        """How many columns the first row has (pyarrow's own guess at the types is dropped)."""
        reader = self._open({}, lambda row: "skip")
        try:
            return len(reader.schema)
        finally:
            reader.close()

    def _header(self) -> list[str | None]:
        texts = self._text()
        try:
            first = next(texts, None)
        finally:
            texts.close()
        return [] if first is None else [c[0].as_py() for c in first.slice(0, 1).columns]

    def _open(self, types: dict[str, Any], on_bad: Any) -> Any:
        import pyarrow as pa
        from pyarrow import csv

        o = self.options
        try:
            return csv.open_csv(
                self.item.path,
                read_options=csv.ReadOptions(
                    encoding=self.encoding,
                    skip_rows=o.skip_rows,
                    autogenerate_column_names=True,  # the header is read as a row, then named
                    use_threads=False,  # rows numbered in order, for the messages
                    block_size=BLOCK,
                ),
                parse_options=csv.ParseOptions(
                    delimiter=o.delimiter,
                    quote_char=o.quote,
                    newlines_in_values=True,
                    invalid_row_handler=on_bad,
                ),
                convert_options=csv.ConvertOptions(
                    column_types=types,
                    strings_can_be_null=False,  # `null_values` are applied here, as given
                    quoted_strings_can_be_null=False,
                    null_values=[],
                ),
            )
        except pa.ArrowException as exc:
            raise self._unopened(exc) from None
        except OSError as exc:
            raise unreadable("CSV_UNREADABLE", self.item.label, exc) from None

    def _nulls(self, column: pa.Array) -> pa.Array:
        import pyarrow as pa
        import pyarrow.compute as pc

        if not self.options.null_values:
            return column
        null = pc.is_in(column, value_set=pa.array(self.options.null_values, pa.string()))
        return pc.if_else(null, pa.scalar(None, pa.string()), column)

    def _unopened(self, exc: BaseException) -> DeboxError:
        text = str(exc)  # only pyarrow's fixed texts are matched; none is shown
        skipped = self.options.skip_rows
        if skipped and text.startswith("Could not skip"):
            return _empty(
                f"{self.item.label} has no rows after the {skipped} skipped",
                "Lower skip_rows (csv={'skip_rows': N}): it skips the lines before the header.",
            )
        if text.startswith("Empty CSV file"):
            return _empty(f"{self.item.label} is empty")
        return unreadable("CSV_UNREADABLE", self.item.label, exc)

    def _unclosed(self) -> DeboxError:
        """CSV_UNTERMINATED_QUOTE naming the row the quote opened on: pyarrow reads the rest
        of the file into that value, so it is the last row pyarrow reads."""
        import pyarrow as pa

        rows = 0

        def count(row: Any) -> str:
            nonlocal rows
            rows += 1
            return "skip"

        reader = self._open({f"f{i}": pa.string() for i in range(self.count)}, count)
        try:
            while True:
                try:
                    rows += reader.read_next_batch().num_rows
                except StopIteration:
                    break
                except pa.ArrowException as exc:
                    raise unreadable("CSV_UNREADABLE", self.item.label, exc) from None
        finally:
            reader.close()
        return DeboxError(
            ErrorCategory.INVALID_INPUT,
            "CSV_UNTERMINATED_QUOTE",
            f"{self.item.label}, row {self.options.skip_rows + rows}: a quoted value opens "
            "there and never closes",
            "The file may be cut short: copy it again. If its values are quoted with another "
            "character, say which: csv={'quote': \"'\"} (a quote inside a quoted value is "
            "written twice).",
        )

    def _bad_row(self, row: Any) -> DeboxError:
        where = "the header has" if self.options.header else "the first row has"
        at = f", row {row.number}" if row.number is not None else ""
        return DeboxError(
            ErrorCategory.INVALID_INPUT,
            "CSV_BAD_ROW",
            f"{self.item.label}{at}: {row.actual_columns} fields, where {where} "
            f"{row.expected_columns}",
            f"Check the delimiter (now {self.options.delimiter!r}; e.g. csv={{'delimiter': "
            "';'}) and the quotes: a value holding the delimiter or a line break must be "
            "quoted.",
        )


def column_names(header: Sequence[str | None] | None, count: int) -> tuple[list[str], list[str]]:
    """The columns' names: the header's; `column_N` for a column without one (every column,
    with no header); `a_2` for a second `a`. And the names that differ from the header."""
    names: list[str] = []
    renamed: list[str] = []
    for i in range(count):
        given = header[i] if header is not None and i < len(header) else None
        base = given if given and given.strip() else f"column_{i + 1}"
        name, n = base, 2
        while name in names:
            name, n = f"{base}_{n}", n + 1
        names.append(name)
        if header is not None and name != given:
            renamed.append(name)
    return names, renamed


def _warn_about_names(first: _File, options: CsvOptions, warn: Warn) -> None:
    label = first.item.label
    if first.renamed:
        warn(
            Issue(
                "COLUMNS_RENAMED",
                f"{label}: header names that were empty or repeated were given names: "
                + ", ".join(f"`{n}`" for n in first.renamed),
                "Use these names in columns= and csv={'types': ...}; to change them, fix the "
                "file's header.",
            )
        )
    if first.count == 1 and first.header is not None:
        given = first.header[0] or ""
        other = next((d for d in DELIMITERS if d != options.delimiter and d in given), None)
        if other is not None:
            warn(
                Issue(
                    "CSV_ONE_COLUMN",
                    f"{label} has one column, and its header holds {other!r}, which may be "
                    "the delimiter",
                    f"Pass the delimiter: csv={{'delimiter': {other!r}}}.",
                )
            )


@dataclass
class _Stats:
    """What the values of one column, in every file read, allow it to be."""

    kinds: set[str] = field(default_factory=lambda: set(PATTERNS))
    seen: bool = False  # a value that is not null
    leading_zero: bool = False  # a number written 0N...
    fits_int64: bool = True
    digits: int = 0  # the widest integer part, leading zeros left out
    scale: int = 0  # the widest fraction
    nanos: bool = False  # a time with more than 6 digits of fraction

    def add(self, column: pa.Array) -> None:
        import pyarrow as pa
        import pyarrow.compute as pc

        values = pc.utf8_trim_whitespace(column.drop_null())
        if len(values) == 0:
            return
        self.seen = True
        self.kinds = {k for k in self.kinds if _all(values, PATTERNS[k])}
        if self.kinds & {"int", "decimal"}:
            self.leading_zero = self.leading_zero or _any(values, r"^0\d")
            self.digits = max(self.digits, _widest(values, r"^-?0*(\d*).*$", r"\1"))
            self.scale = max(self.scale, _widest(values, r"^[^.]*\.?", ""))
        if "int" in self.kinds and self.fits_int64:
            self.fits_int64 = _casts(values, pa.int64())
        if self.kinds & {"timestamp", "timestamptz", "time"}:
            self.nanos = self.nanos or _any(values, r"\.\d{7}")
        for kind, type_ in self._checked().items():  # the values must be real dates and times
            if kind in self.kinds and not _casts(values, type_):
                self.kinds.discard(kind)

    def _checked(self) -> dict[str, pa.DataType]:
        import pyarrow as pa

        unit = "ns" if self.nanos else "us"
        return {
            "date": pa.date32(),
            "timestamp": pa.timestamp(unit),
            "timestamptz": pa.timestamp(unit, "UTC"),
            "time": pa.time64(unit),
        }

    def decide(self) -> tuple[pa.DataType, bool]:
        """The column's type, and whether it is text only because no exact type holds it."""
        import pyarrow as pa

        kinds = self.kinds
        if not self.seen:
            return pa.string(), False
        if "bool" in kinds:
            return pa.bool_(), False
        if kinds & {"int", "decimal"} and self.leading_zero:
            return pa.string(), False  # codes and ids: 007 stays 007
        if "int" in kinds and self.fits_int64:
            return pa.int64(), False
        if "decimal" in kinds:  # whole numbers past int64 too
            if self.digits + self.scale <= 38:
                return pa.decimal128(38, self.scale), False
            return pa.string(), True
        if "number" in kinds:
            return pa.string(), True
        return next((t for k, t in self._checked().items() if k in kinds), pa.string()), False


def _plan(files: Sequence[_File], options: CsvOptions, warn: Warn) -> dict[str, pa.DataType]:
    """Each column's type: from `types` when given, else from every file's values."""
    names = files[0].names
    for name in options.types:
        if name not in names:
            near = difflib.get_close_matches(name, names, n=1)
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "COLUMN_NOT_FOUND",
                f"{files[0].item.label} has no column `{name}`, which csv types names",
                (f"Did you mean `{near[0]}`? " if near else "")
                + f"Its columns: {', '.join(names)}.",
            )
    stats = {n: _Stats() for n in names if n not in options.types}
    if stats:
        for file in files:
            for _, batch in file.batches():
                for name, column in stats.items():
                    column.add(batch.column(name))
    plan: dict[str, pa.DataType] = {}
    kept: list[str] = []
    for name in names:
        if name in options.types:
            plan[name] = arrow_type(options.types[name])
            continue
        plan[name], as_text = stats[name].decide()
        if as_text:
            kept.append(name)
    if kept:
        warn(
            Issue(
                "CSV_KEPT_AS_TEXT",
                ", ".join(f"`{n}`" for n in kept) + " kept as text: no exact type holds their "
                "numbers (more than 38 digits, an exponent, NaN or infinity)",
                f"To read them as numbers, pass csv={{'types': {{{kept[0]!r}: 'double'}}}} "
                "(approximate), or a decimal128(P, S) that holds them.",
            )
        )
    return plan


def _cast(item: Input, row: int, batch: pa.RecordBatch, schema: pa.Schema) -> pa.RecordBatch:
    """The text batch as `schema`; CSV_CAST_FAILED names the column and the row."""
    import pyarrow as pa
    import pyarrow.compute as pc

    arrays = []
    for target, column in zip(schema, batch.columns, strict=True):
        if pa.types.is_string(target.type):
            arrays.append(column)
            continue
        values = column if _textual(target.type) else pc.utf8_trim_whitespace(column)
        try:
            arrays.append(convert(values, target.type))
        except pa.ArrowNotImplementedError:
            raise _cast_failed(item, target, "text cannot be read as that type") from None
        except pa.ArrowException:
            at = row + _first_bad(values, target.type)
            raise _cast_failed(item, target, f"row {at} holds a value that is not one") from None
    return pa.RecordBatch.from_arrays(arrays, schema=schema)


def convert(values: pa.Array, type_: pa.DataType) -> pa.Array:
    """Text `values` as `type_`: pyarrow's cast, with this reader's booleans and times of day.
    Raises an ArrowException when a value does not fit."""
    import pyarrow as pa
    import pyarrow.compute as pc

    if pa.types.is_boolean(type_):
        lower = pc.utf8_lower(values)
        true = pc.is_in(lower, value_set=pa.array(TRUE))
        false = pc.is_in(lower, value_set=pa.array(FALSE))
        if pc.any(pc.and_(pc.is_valid(values), pc.invert(pc.or_(true, false)))).as_py():
            raise pa.ArrowInvalid("a value is not a boolean")
        return pc.if_else(true, True, pc.if_else(false, False, pa.scalar(None, pa.bool_())))
    if pa.types.is_time(type_):  # pyarrow casts no text to a time: read it as one on 1970-01-01
        stamps = pc.binary_join_element_wise("1970-01-01T", values, "")
        return pc.cast(pc.cast(stamps, pa.timestamp(type_.unit)), type_)
    return pc.cast(values, type_)


def _first_bad(values: pa.Array, type_: pa.DataType) -> int:
    """The index of the first value that does not cast (the whole array does not)."""
    good, bad = 0, len(values)  # values[:good] casts, values[:bad] does not
    while bad - good > 1:
        middle = (good + bad) // 2
        if _casts(values.slice(0, middle), type_):
            good = middle
        else:
            bad = middle
    return bad - 1


def _casts(values: pa.Array, type_: pa.DataType) -> bool:
    import pyarrow as pa

    try:
        convert(values, type_)
    except pa.ArrowException:
        return False
    return True


def _textual(type_: pa.DataType) -> bool:
    import pyarrow as pa

    t = pa.types
    return t.is_large_string(type_) or t.is_binary(type_) or t.is_large_binary(type_)


def _all(values: pa.Array, pattern: str) -> bool:
    import pyarrow.compute as pc

    return bool(pc.all(pc.match_substring_regex(values, pattern, ignore_case=True)).as_py())


def _any(values: pa.Array, pattern: str) -> bool:
    import pyarrow.compute as pc

    return bool(pc.any(pc.match_substring_regex(values, pattern)).as_py())


def _widest(values: pa.Array, pattern: str, replacement: str) -> int:
    import pyarrow.compute as pc

    kept = pc.replace_substring_regex(values, pattern, replacement)
    return pc.max(pc.utf8_length(kept)).as_py() or 0


class _Quotes:
    """Whether a CSV text ends inside a quoted value, read as pyarrow reads it: a quote opens
    a value only where the value starts (after a delimiter or a line end), "" inside one is a
    quote, and the next quote closes it; any other quote is a character. The first `skip`
    lines are passed over unread, as pyarrow skips them. The text comes in pieces (`feed`);
    one regex takes each stretch of whole values, so the scan runs at the regex engine's
    speed, never a Python loop per character."""

    def __init__(self, quote: str, delimiter: str, skip: int) -> None:
        q, starts = re.escape(quote), f"[{re.escape(delimiter)}\\r\\n]"
        # plain text, a quoted value that closes, or a quote that opens nothing
        self._whole = re.compile(
            f"(?:[^{q}]++|(?<={starts}){q}(?:[^{q}]++|{q}{q})*+{q}|(?<!{starts}){q})*+"
        )
        self._rest = re.compile(f"(?:[^{q}]++|{q}{q})*+{q}")  # the rest of an open value
        self._line = re.compile(r"\r\n?|\n")
        self.quote, self.skip = quote, skip
        self.open = False  # inside a quoted value
        self._before = "\n"  # the character before the text held: the file starts a value
        self._held = ""  # what the next piece decides: trailing quotes, a CR while skipping
        self._started = False

    def feed(self, piece: str, final: bool) -> None:
        if piece and not self._started:
            piece, self._started = piece.removeprefix("\ufeff"), True  # pyarrow drops a BOM
        text, self._held = self._held + piece, ""
        pos = 0
        while self.skip and pos < len(text):
            line = self._line.search(text, pos)
            if line is None:
                return
            if line.group() == "\r" and line.end() == len(text) and not final:
                self._held = "\r"  # a CR LF may be cut between the pieces
                return
            self.skip, pos = self.skip - 1, line.end()
        if self.skip:
            return
        self._scan(self._before + text[pos:], final)

    def _scan(self, text: str, final: bool) -> None:
        # a quote at the end may be the first of "" or close a value: the next piece says
        end = len(text) if final else max(len(text.rstrip(self.quote)), 1)
        pos = 1
        while pos < end:
            if self.open:
                closed = self._rest.match(text, pos, end)
                if closed is None:
                    break
                self.open, pos = False, closed.end()
            else:
                pos = self._whole.match(text, pos, end).end()  # type: ignore[union-attr]
                if pos < end:  # stopped at a quote whose value does not close here
                    self.open, pos = True, pos + 1
        self._before, self._held = text[end - 1], text[end:]


def _check_decoding(item: Input, options: CsvOptions) -> bool:
    """Every byte decodes as the encoding (ENCODING_MISMATCH with the offset of the first that
    does not), and the file holds more than blanks (CSV_EMPTY). Returns whether the text
    ends inside a quoted value."""
    encoding = options.encoding
    decoder = codecs.getincrementaldecoder(encoding)()
    quotes = _Quotes(options.quote, options.delimiter, options.skip_rows)
    offset, text = 0, False
    try:
        with item.path.open("rb") as file:
            while True:
                chunk = file.read(CHUNK)
                pending = len(decoder.getstate()[0])  # bytes held from the chunk before
                try:
                    decoded = decoder.decode(chunk, final=not chunk)
                except UnicodeDecodeError as exc:
                    raise _mismatch(item, encoding, offset - pending + exc.start) from None
                text = text or bool(decoded.strip(BLANK))
                quotes.feed(decoded, final=not chunk)
                if not chunk:
                    break
                offset += len(chunk)
    except OSError as exc:
        raise unreadable("CSV_UNREADABLE", item.label, exc) from None
    if not text:
        raise _empty(f"{item.label} is empty")
    return quotes.open


def _mismatch(item: Input, encoding: str, offset: int) -> DeboxError:
    other = _suggest(item, encoding)
    why = (
        "it decodes any byte: check that the text reads right"
        if other == "latin-1"
        else "the whole file decodes as it"
    )
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "ENCODING_MISMATCH",
        f"{item.label} is not {encoding} text: byte {offset} (from 0) does not decode",
        f"Pass the file's encoding: csv={{'encoding': {other!r}}} ({why}).",
    )


def _suggest(item: Input, encoding: str) -> str:
    """The first of utf-8 and cp1252 (other than `encoding`) the whole file decodes as; else
    latin-1, which decodes any byte."""
    for candidate in ("utf-8", "cp1252"):
        if candidate == codecs.lookup(encoding).name:
            continue
        decoder = codecs.getincrementaldecoder(candidate)()
        try:
            with item.path.open("rb") as file:
                while chunk := file.read(CHUNK):
                    decoder.decode(chunk)
                decoder.decode(b"", final=True)
        except (UnicodeDecodeError, OSError):
            continue
        return candidate
    return "latin-1"


def _empty(message: str, hint: str = "") -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "CSV_EMPTY",
        message,
        hint or "Check that the file was written completely: a CSV file starts with its header.",
    )


def _cast_failed(item: Input, target: pa.Field, what: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "CSV_CAST_FAILED",
        f"{item.label}, column `{target.name}` as {target.type}: {what}",
        f"Read the column as text: csv={{'types': {{{target.name!r}: 'string'}}}}, or fix the "
        f"file. Types text can become: {', '.join(TYPE_NAMES)}.",
    )
