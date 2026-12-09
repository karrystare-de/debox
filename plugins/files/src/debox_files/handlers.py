"""The files module's operations: `files.fetch_one`, `fetch_many` and `fetch_all` over files
(light: each format's reader is imported when a call reads it).

Main plans a read: it checks the params, finds the file (the scope's level and kind come
with `storage.path`) and refuses a lake's files or a missing file before a runtime starts.
The runtime finds the same file from the ticket's answers and reads it.
"""

from __future__ import annotations

import dataclasses
import importlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.checkout import feature_text
from debox.core.config import Classification, Config
from debox.dispatch import FetchHandler, HandlerContext
from debox.dispatch.files import check_outside
from debox.dispatch.wire import to_json
from debox_files import reading, sources
from debox_files.params import SourceParams
from debox_files.sources import Ask, Found

if TYPE_CHECKING:
    import pyarrow as pa

    from debox.dispatch.planner import Planner

# each format's reader: the module under types/ and its function
READERS = {
    "csv": ("csv", "read"),
    "json": ("json", "read"),
    "jsonl": ("json", "read_lines"),
    "parquet": ("parquet", "read"),
    "xlsx": ("excel", "read"),
    "xml": ("xml", "read"),
}


def asker(context: HandlerContext) -> Ask:
    """A runtime's `ask`: the same calls as `plan()`'s, answered from the ticket."""
    return lambda operation, **params: context.dispatch(operation, **params).report


def reader(fmt: str) -> Callable[..., reading.Tagged]:
    """The reader of format `fmt`, imported now: only a runtime reading one needs it."""
    package, function = READERS[fmt]
    return getattr(importlib.import_module(f"debox_files.types.{package}.reader"), function)


class Read(FetchHandler):
    """Rows of a file in a storage scope, of every file a pattern matches in one folder
    (orders_*.csv, read in name order as one table), or of one file outside debox (outside=,
    copied into the call's temp scope first). CSV, JSON, JSON Lines, Parquet, Excel or XML,
    by the extension or `format`. The rows are as strict as the files' place: a file's scope,
    a pattern's the scope holding its folder (it never reads a child scope's files); an
    outside file's are internal. A lake's files are refused: read its tables with dataset."""

    module = "files"
    source_cls = SourceParams
    history_keys = ("format", "input_count")  # scalars: history drops a list (`inputs`)

    def __init__(self) -> None:
        super().__init__()
        self._found: Found | None = None  # what the call reads, once found
        self._options: Config | None = None
        self._warnings: list[Issue] = []  # what the reader met without stopping

    @classmethod
    def plan(cls, params: SourceParams, planner: Planner) -> None:
        sources.check(params)
        if params.outside is not None:
            check_outside(planner.context.tenant, params.outside)  # where, then what
            fmt = sources.readable(params.source_format())  # before anything is copied
            sources.options(params, fmt)
        else:
            fmt = sources.in_scope(params, planner.ask).format
            sources.options(params, fmt)
        extra = sources.FEATURES.get(fmt)
        if extra is not None:  # the packages that read it, which main never installs
            planner.feature(feature_text(cls.module, [extra]))
        super().plan(params, planner)

    @classmethod
    def stage_source(cls, params: SourceParams, planner: Planner) -> None:
        """An outside file is copied into the call's temp scope, once the call's checks (its
        `to=` write's too) have passed: a refused call asks nothing and copies nothing."""
        if params.outside is not None:
            planner.stage(params.outside)

    def batches(self, params: SourceParams, context: HandlerContext) -> Iterator[pa.RecordBatch]:
        self._found, self._warnings = None, []
        if params.outside is not None:
            found = sources.staged(params, context.tenant.temp)
        else:
            found = sources.in_scope(params, asker(context))
        self._found, self._options = found, sources.options(params, found.format)
        self._warnings.extend(found.warnings)
        tagged = reader(found.format)(
            found.inputs, self._options, context.config, self._warnings.append
        )
        yield from reading.rows(tagged, found.inputs, params.columns, params.add_file_column)

    def source_report(self) -> Mapping[str, Any]:
        if self._found is None:
            return {}
        report: dict[str, Any] = {
            "inputs": [item.report() for item in self._found.inputs],
            "input_count": len(self._found.inputs),
            "format": self._found.format,
        }
        changed = _changed(self._options)
        if changed:
            report["options"] = changed
        return report

    def source_warnings(self) -> Sequence[Issue]:
        return tuple(self._warnings)

    def source_label(self, params: SourceParams) -> str:
        """The file read (its path in the scope, or the outside file's name), or every file
        a pattern matches."""
        if self._found is None:
            return super().source_label(params)
        if sources.is_pattern(params):
            return f"every file {sources.relative(params)} matches"
        return self._found.inputs[0].label

    def source_classification(self, params: SourceParams) -> Classification | None:
        return None if self._found is None else self._found.level

    @classmethod
    def planned_classification(cls, params: SourceParams, ask: Ask) -> Classification:
        return sources.level(params, ask)

    @classmethod
    def classification_origin(cls, params: SourceParams, ask: Ask) -> str:
        return sources.origin(params, ask)


def _changed(options: Config | None) -> dict[str, Any]:
    """The options given that differ from their defaults, as JSON; one without a default
    (XML's `records`) always."""
    if options is None:
        return {}
    return {
        f.name: to_json(getattr(options, f.name))
        for f in dataclasses.fields(options)
        if getattr(options, f.name) != _default(f)
    }


def _default(f: dataclasses.Field[Any]) -> Any:
    if f.default is not dataclasses.MISSING:
        return f.default
    if f.default_factory is not dataclasses.MISSING:
        return f.default_factory()
    return dataclasses.MISSING  # required: never equal to a value given


HANDLERS = (*Read.verbs(),)
