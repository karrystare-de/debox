"""Parquet files into Arrow, a batch at a time (pyarrow.parquet, imported where it is used)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING

from debox.core.config import Config
from debox_files.configs import FilesConfig
from debox_files.reading import Tagged, Warn, same_columns, same_type, unreadable
from debox_files.sources import Input

if TYPE_CHECKING:
    import pyarrow as pa

CODE = "PARQUET_UNREADABLE"


def read(
    inputs: Sequence[Input], options: Config | None, config: FilesConfig, warn: Warn
) -> Tagged:
    """Each file's rows in order, `fetch_size` at most per batch, with the first file's columns in
    its order, every column nullable (files written by different tools differ there). A
    later file with other columns or types is SCHEMA_MISMATCH. Parquet has no options."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    target: pa.Schema | None = None
    any_rows = False
    for index, item in enumerate(inputs):
        try:
            file = pq.ParquetFile(item.path)
        except (pa.ArrowException, OSError) as exc:
            raise unreadable(CODE, item.label, exc) from None
        with file:
            if target is None:
                target = pa.schema([f.with_nullable(True) for f in file.schema_arrow])
            else:
                _match(file.schema_arrow, target, inputs[0], item)
            batches = file.iter_batches(batch_size=config.fetch_size)
            while (batch := _next(batches, item)) is not None:
                any_rows = True
                columns = batch.select(target.names).columns  # in the first file's order
                yield index, pa.RecordBatch.from_arrays(columns, schema=target)
    if not any_rows and target is not None:  # no rows at all: the columns still
        yield 0, pa.RecordBatch.from_pylist([], schema=target)


def _next(batches: Iterator[pa.RecordBatch], item: Input) -> pa.RecordBatch | None:
    import pyarrow as pa

    try:
        return next(batches, None)
    except (pa.ArrowException, OSError) as exc:  # a damaged page
        raise unreadable(CODE, item.label, exc) from None


def _match(schema: pa.Schema, target: pa.Schema, first: Input, item: Input) -> None:
    same_columns(first, item, target.names, schema.names)
    for field in target:
        same_type(first, item, field.name, field.type, schema.field(field.name).type)
