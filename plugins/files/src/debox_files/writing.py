"""files.write's work: the call's value (Arrow) as a Parquet or CSV file (light: pyarrow is
imported where it is used; it is a base dependency of debox, so main writes the file itself
and a notebook's table never travels to a runtime).

`file_name` and `options` check the call before anything is read; `arrow_stream` takes the
value as a stream without reading it; `check_columns` refuses a column the format cannot hold;
`write` streams it into one file and counts its rows. Messages name columns and options, never
a value.
"""

from __future__ import annotations

import codecs
import difflib
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import CsvOptions, ParquetOptions, fill_name_template, safe_name
from debox.dispatch.files import format_of
from debox_files.params import WriteParams

if TYPE_CHECKING:
    import pyarrow as pa

EXTENSIONS = {"parquet": ".parquet", "csv": ".csv"}
CODECS = ("none", "snappy", "gzip", "brotli", "lz4", "lz4_raw", "zstd")  # what pyarrow writes
BOM = codecs.BOM_UTF8  # utf-8-sig: Excel reads the file as UTF-8 with it
WRITE_FROM_PYTHON = (
    "files.write takes an Arrow table from Python: "
    "s.files.write(table, to_scope='work', to_name='orders.parquet')."
)
ARROW_VALUES = (
    "Pass a pyarrow Table or RecordBatchReader, or any Arrow stream (a polars DataFrame): "
    "s.files.write(table, to_scope='work', to_name='orders.parquet')."
)


def _invalid(message: str, hint: str, code: str = "INVALID_PARAMS") -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, code, message, hint)


# -- the call ------------------------------------------------------------------------------


def file_name(p: WriteParams, *, run_id: str, now: datetime) -> str:
    """`to_name` with `{date}`, `{time}` and `{run_id}` filled in: a plain file name, never
    rewritten (`safe_name` would change it: INVALID_NAME), whose extension, when it names a
    format, names `format`'s (A4: `format` decides)."""
    filled = fill_name_template(p.to_name, source_name=None, run_id=run_id, now=now)
    if "/" in filled or "\\" in filled:
        raise _invalid(
            f"`to_name` {p.to_name!r} holds a folder",
            "Put the folder in to_dir= and keep to_name a file name, e.g. to_dir='out/2026', "
            "to_name='orders.parquet'.",
        )
    name = safe_name(filled)  # INVALID_NAME: empty, reserved, too long
    if name != filled:
        raise _invalid(
            f"the file name {filled!r} has characters or an ending Windows does not allow",
            'Rename it: no < > : " | ? * or control characters, and no dot or space at the end.',
            "INVALID_NAME",
        )
    said = format_of(name)
    if said is not None and said != p.format:
        right = PurePosixPath(name).stem + EXTENSIONS[p.format]
        other = f", or pass format='{said}'" if said in EXTENSIONS else ""
        raise _invalid(
            f"`to_name` {name!r} names a {said} file, and format is {p.format}",
            f"Name it {right}{other}.",
        )
    return name


def _given(block: Any, cls: type) -> bool:
    return bool(block) if isinstance(block, Mapping) else block != cls()


def options(p: WriteParams) -> CsvOptions | ParquetOptions:
    """The options of `format`, checked for writing; options of the other format refused."""
    other = "parquet" if p.format == "csv" else "csv"
    if _given(getattr(p, other), ParquetOptions if other == "parquet" else CsvOptions):
        raise _invalid(
            f"`{other}` options do not apply to a {p.format} file",
            f"Remove {other}, or pass format='{other}'.",
        )
    if p.format == "csv":
        csv = p.csv if isinstance(p.csv, CsvOptions) else CsvOptions.from_dict(p.csv)
        return _csv_options(csv)
    parquet = p.parquet
    if not isinstance(parquet, ParquetOptions):
        parquet = ParquetOptions.from_dict(parquet)
    return ParquetOptions(compression=_codec(parquet.compression))


def _csv_options(csv: CsvOptions) -> CsvOptions:
    """CSV options that mean something for writing (G19): `delimiter`, `header`, the first
    of `null_values` (written for a null) and `encoding` UTF-8, with a BOM as `utf-8-sig`.
    pyarrow quotes with `"` only, and `skip_rows` and `types` are for reading."""
    if csv.quote != '"':
        raise _invalid(
            f'csv quote {csv.quote!r}: files.write quotes values with " only',
            'Drop quote: a file written with " reads back with the default quote.',
        )
    if csv.skip_rows:
        raise _invalid(
            "csv skip_rows is for reading: a file is written from its first line",
            "Drop skip_rows.",
        )
    if csv.types:
        raise _invalid(
            "csv types is for reading: a file is written with the table's own types",
            "Drop types, and cast the table's columns before writing (table.cast(schema)).",
        )
    if codecs.lookup(csv.encoding).name not in ("utf-8", "utf-8-sig"):
        raise _invalid(
            f"csv encoding {csv.encoding!r}: files.write writes UTF-8 only",
            "Use encoding 'utf-8', or 'utf-8-sig' to start the file with a BOM (Excel then "
            "reads it as UTF-8).",
        )
    if csv.delimiter in '"\r\n':
        raise _invalid(
            f"csv delimiter {csv.delimiter!r} would break the file's rows",
            "Pick another delimiter, e.g. ',' ';' '\\t' or '|'.",
        )
    null = csv.null_values[0] if csv.null_values else ""
    if any(c in null for c in ('"', "\r", "\n", csv.delimiter)):
        raise _invalid(
            "the first of csv null_values, written for a null, holds a quote, a line end "
            "or the delimiter",
            "Make the first null value plain text, e.g. null_values=['NA'] or [''] (the default).",
        )
    return csv


def _codec(name: str) -> str:
    """`name` as a codec pyarrow writes, any case; INVALID_PARAMS with the close name."""
    import pyarrow as pa

    known = [c for c in CODECS if c == "none" or pa.Codec.is_available(c)]
    if name.lower() in known:
        return name.lower()
    near = difflib.get_close_matches(name.lower(), known, n=1)
    raise _invalid(
        f"parquet compression {name!r} is not a codec pyarrow writes",
        (f"Did you mean `{near[0]}`? " if near else "") + f"Codecs: {', '.join(known)}.",
    )


# -- the value ------------------------------------------------------------------------------


def arrow_stream(value: Any) -> pa.RecordBatchReader:
    """The value as a stream of batches, nothing read yet: a Table, a RecordBatch, a
    RecordBatchReader (as it is: a producer's own error type survives) or any Arrow stream
    (a polars DataFrame)."""
    import pyarrow as pa

    if not hasattr(value, "__arrow_c_stream__"):
        kind = "no value" if value is None else f"a {type(value).__name__}"
        raise _invalid(f"files.write needs an Arrow table or stream, and got {kind}", ARROW_VALUES)
    if isinstance(value, pa.Table):
        return value.to_reader()
    if isinstance(value, pa.RecordBatchReader):
        return value
    return pa.RecordBatchReader.from_stream(value)


def check_columns(schema: pa.Schema, opts: CsvOptions | ParquetOptions) -> None:
    """TYPE_NOT_WRITABLE, naming each column `fmt` cannot hold (CSV: a list, a struct, a map;
    Parquet: a union), before a row is read or a file made."""
    import io

    import pyarrow as pa

    fmt = _format(opts)

    def opens(fields: list[pa.Field]) -> bool:
        try:
            _writer(io.BytesIO(), pa.schema(fields), opts).close()
        except (pa.ArrowNotImplementedError, pa.ArrowInvalid, pa.ArrowTypeError):
            return False
        return True

    if opens(list(schema)):
        return
    bad = [f for f in schema if not opens([f])]
    named = ", ".join(f"`{f.name}` ({f.type})" for f in bad) or "a column"
    hint = (
        "Write Parquet instead (format='parquet'), or cast those columns to text first."
        if fmt == "csv"
        else "Cast those columns to a type Parquet holds before writing."
    )
    raise _invalid(f"a {fmt} file cannot hold {named}", hint, "TYPE_NOT_WRITABLE")


def _format(opts: CsvOptions | ParquetOptions) -> str:
    return "csv" if isinstance(opts, CsvOptions) else "parquet"


def _writer(sink: Any, schema: pa.Schema, opts: CsvOptions | ParquetOptions) -> Any:
    import pyarrow.csv as pacsv
    import pyarrow.parquet as pq

    if isinstance(opts, ParquetOptions):
        return pq.ParquetWriter(sink, schema, compression=opts.compression)
    write_options = pacsv.WriteOptions(
        include_header=opts.header,
        delimiter=opts.delimiter,
        null_string=opts.null_values[0] if opts.null_values else "",
    )
    return pacsv.CSVWriter(sink, schema, write_options=write_options)


def write(stream: pa.RecordBatchReader, path: Path, opts: CsvOptions | ParquetOptions) -> int:
    """Stream the value into the file at `path`; its rows. A value that fails while it is
    read is VALUE_STREAM_FAILED, naming the error's type only (its text may hold data)."""
    with open(path, "wb") as fh:
        if isinstance(opts, CsvOptions) and codecs.lookup(opts.encoding).name == "utf-8-sig":
            fh.write(BOM)
        with _writer(fh, stream.schema, opts) as writer:
            return _stream(stream, writer.write_batch)


def _stream(stream: pa.RecordBatchReader, put: Callable[[Any], None]) -> int:
    rows = 0
    batches = iter(stream)
    while True:
        try:
            batch = next(batches)
        except StopIteration:
            return rows
        except Exception as exc:  # the producer's error, reported by type: its text may hold data
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "VALUE_STREAM_FAILED",
                f"reading the value failed ({type(exc).__name__})",
                "The value's data source failed while reading; fix or re-run what produced "
                "it, then retry.",
            ) from None
        put(batch)
        rows += batch.num_rows
