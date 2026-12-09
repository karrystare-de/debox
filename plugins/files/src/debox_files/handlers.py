"""The files module's operations: `files.fetch_one`, `fetch_many` and `fetch_all` over files
(light: each format's reader is imported when a call reads it), and `files.write` and
`files.show`, which run in main.

Main plans a read: it checks the params, finds the file (the scope's level and kind come
with `storage.path`) and refuses a lake's files or a missing file before a runtime starts.
The runtime finds the same file from the ticket's answers and reads it.
"""

from __future__ import annotations

import dataclasses
import importlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.checkout import feature_text
from debox.core.classification import DEFAULT_LEVEL
from debox.core.config import Classification, Config
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import FetchHandler, Handler, HandlerContext, Outcome, Request
from debox.dispatch.files import check_folder, check_outside, fill_dir_template
from debox.dispatch.wire import to_json
from debox_files import reading, showing, sources, writing
from debox_files.params import ShowParams, SourceParams, WriteParams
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
            fmt = params.source_format()  # before anything is copied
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


class Write(Handler):
    """Write the call's value, an Arrow table or stream, to a Parquet or CSV file in a scope.

    From Python only: `s.files.write(table, to_scope="work", to_name="orders.parquet")`. The
    value is a pyarrow Table or RecordBatchReader, or any Arrow stream (a polars DataFrame);
    `format="csv"` writes CSV (`csv={"delimiter": ";", "encoding": "utf-8-sig"}`). `to_name`
    may use {date}, {time} and {run_id}, as `to_dir` may; its extension, when it names a
    format, must be `format`'s. Storage checks the target first (the scope, its level, and
    `if_exists`), before a row is read: a refused write reads nothing, and a skipped one
    neither. The file is made in a temp scope, then moved into place by
    `storage.write_file`. The value counts as internal: `allow_classification` lets it into
    a laxer scope, once. `dry_run=True` runs the checks and writes nothing.
    """

    name = "files.write"
    module = "files"
    params_cls = WriteParams
    safety_tier = "S1"
    takes_value = True
    value_required = writing.WRITE_FROM_PYTHON
    history_keys = (
        "scope",
        "path",
        "format",
        "rows",
        "bytes",
        "sha256",
        "action",
        "classification",
        "dry_run",
    )

    def on_handle(self, request: Request) -> Outcome:
        p: WriteParams = request.params
        now = datetime.now().astimezone()
        name = writing.file_name(p, run_id=request.run_id, now=now)
        folder = fill_dir_template(p.to_dir, run_id=request.run_id, now=now)
        check_folder(folder, "to_dir")
        opts = writing.options(p)
        stream = writing.arrow_stream(request.value)
        writing.check_columns(stream.schema, opts)
        target = {
            "scope": p.to_scope,
            "path": f"{folder}/{name}" if folder else name,
            "if_exists": p.if_exists,
            "allow_classification": p.allow_classification,
        }
        # storage's own checks first: a refused write reads no row of the value
        checked = self.context.dispatch("storage.write_file", dry_run=True, **target).report
        if p.dry_run:
            return Outcome(report=_written(p, checked, None))
        if checked["action"] == "would_skip":  # what is there stays: nothing to make
            return Outcome(report=_written(p, {**checked, "action": "skipped"}, None))
        temp = self.context.dispatch(
            "storage.temp_create",
            purpose=f"{request.operation} run {request.run_id}",
            session=self.context.dispatcher.session_id,
        ).report
        try:
            staged = Path(temp["path"]) / name
            rows = writing.write(stream, staged, opts)
            done = self.context.dispatch("storage.write_file", staged=str(staged), **target)
        finally:
            left = self._discard(temp["scope"])
        return Outcome(report=_written(p, done.report, rows), warnings=left)

    def _discard(self, scope: str) -> tuple[Issue, ...]:
        """Remove the call's temp scope; one storage cannot remove (a file in it still open,
        on Windows) is a warning, and the session's sweep removes it later."""
        res = self.context.dispatch("storage.temp_discard", scope=scope, check=False)
        problem = next(iter((*res.errors, *res.warnings)), None)
        if problem is None:
            return ()
        return (
            Issue(
                "TEMP_NOT_REMOVED",
                f"the call's temp scope {scope} was not removed ({problem.code})",
                problem.hint or "The session's sweep removes it when it closes.",
            ),
        )


def _written(p: WriteParams, done: Mapping[str, Any], rows: int | None) -> dict[str, Any]:
    """files.write's report from storage.write_file's: where (`scope`, `path` in it), what
    (`format`, `rows`), the file (`bytes`, `sha256`; a skip's are what is there, a dry run's
    none unless it would skip), `action`, and the value's level with any override."""
    report: dict[str, Any] = {"scope": done["scope"], "path": done["rel_path"], "format": p.format}
    if rows is not None and done["action"] in ("written", "overwritten"):
        report["rows"] = rows
    if "size" in done:
        report["bytes"] = done["size"]
    if "sha256" in done:
        report["sha256"] = done["sha256"]
    report["action"] = done["action"]
    report["classification"] = DEFAULT_LEVEL  # a value from Python is the user's own
    if "classification_override" in done:
        report["classification_override"] = done["classification_override"]
    if p.dry_run:
        report["dry_run"] = True
    return report


class Show(Handler):
    """Look at a file in a scope: its kind, size and level, and a preview of what it holds.

    `debox files show raw 2026/orders.csv`. CSV, JSON and JSON Lines show their columns and
    first 20 rows (read as a fetch reads them, with the default options); Parquet its
    columns and row count from its footer, and its first 20 rows; a text file its first 20
    lines; a zip or tar archive its members (the first 1,000, and how many). Excel and XML
    files show their kind and size only: read them with fetch-many. The preview is the
    call's value (a table; a notebook shows it after the report, and `.to_arrow()` gives
    it), never kept in run history, and the result is as strict as the file's place. A
    lake's files are refused.
    """

    name = "files.show"
    module = "files"
    params_cls = ShowParams
    safety_tier = "S0"
    previews = True
    history_keys = ("scope", "path", "kind", "bytes", "level", "rows", "members_total")

    def on_handle(self, request: Request) -> Outcome:
        p: ShowParams = request.params
        source = SourceParams(scope=p.scope, dir=p.dir, name=p.name)
        source.check()  # a name holding a folder; an empty one
        if sources.is_pattern(source):
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                f"`name` {p.name!r} is a pattern, and show looks at one file",
                f"Name one file; to list the files it matches: debox storage search --scope "
                f"{p.scope} --name '{p.name}'",
            )
        item, level = sources.one_file(source, asker(self.context))
        look = showing.look(item, scope=p.scope, reader=reader, config=self.context.config)
        report = {
            "scope": p.scope,
            "path": item.label,
            "kind": look.kind,
            "bytes": item.bytes,
            "level": level,
            **look.report,
        }
        return Outcome(
            report=report, warnings=look.warnings, value=look.preview, classification=level
        )


HANDLERS = (*Read.verbs(), Write, Show)
