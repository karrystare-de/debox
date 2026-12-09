"""The files module's operations: `files.fetch_one`, `fetch_many` and `fetch_all` over files
(light: each format's reader is imported when a call reads it), and `files.write`,
`files.show`, `files.unpack` and `files.pack`, which run in main.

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

from debox.contracts import Issue, Status
from debox.core.checkout import feature_text
from debox.core.classification import DEFAULT_LEVEL, LEVELS, strictest
from debox.core.config import Classification, Config
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import FetchHandler, Handler, HandlerContext, Outcome, Request
from debox.dispatch.files import check_folder, check_outside, fill_dir_template
from debox.dispatch.wire import to_json
from debox_files import archives, packing, reading, showing, sources, writing
from debox_files.archives import Member
from debox_files.params import PackParams, ShowParams, SourceParams, UnpackParams, WriteParams
from debox_files.sources import Ask, Found, Input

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


class _Staging(Handler):
    """An operation that makes its file (or files) in a temp scope of its own, then has
    `storage.write_file` move each into place: the temp scope goes on every path."""

    def _temp(self, request: Request) -> Mapping[str, Any]:
        return self.context.dispatch(
            "storage.temp_create",
            purpose=f"{request.operation} run {request.run_id}",
            session=self.context.dispatcher.session_id,
        ).report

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


class Write(_Staging):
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
        temp = self._temp(request)
        try:
            staged = Path(temp["path"]) / name
            rows = writing.write(stream, staged, opts)
            done = self.context.dispatch("storage.write_file", staged=str(staged), **target)
        finally:
            left = self._discard(temp["scope"])
        return Outcome(report=_written(p, done.report, rows), warnings=left)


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
        source = _one_file(p.scope, p.dir, p.name, "show looks at")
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


def _one_file(scope: str, folder: str, name: str, op: str) -> SourceParams:
    """The one file a call in main names (show's, unpack's), checked as a read checks it:
    a name holding a folder or none is INVALID_PARAMS, and so is a pattern."""
    source = SourceParams(scope=scope, dir=folder, name=name)
    source.check()  # a name holding a folder; an empty one
    if sources.is_pattern(source):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"`name` {name!r} is a pattern, and {op} one file",
            f"Name one file; to list the files it matches: debox storage search --scope "
            f"{scope} --name '{name}'",
        )
    return source


class Unpack(_Staging):
    """Unpack a zip or tar archive into a scope; refuses links, unsafe paths, bombs and lakes.

    `debox files unpack raw in/batch.zip --to-scope work --to-dir 2026`. A `.zip`, `.tar`,
    `.tgz`, `.tar.gz`, `.tar.bz2` or `.tar.xz` file; each member keeps its path under
    `to_dir`. Archives come from outside debox, so everything that can fail does before the
    first write: the listing (no link, device or FIFO; no path that is absolute, names a
    drive, holds `..` or a backslash; no name Windows refuses; no two members that are one
    file where case does not matter; at most 10,000 members; no bomb; at most
    `FilesConfig.max_unpack_bytes` declared), then every member copied into the call's temp
    scope (its bytes counted against its header), then storage's check of every target (the
    scope and its level, `if_exists`). Then each member is moved into place by
    `storage.write_file`; a failure there is PARTIAL, listing what was `written`. A lake is
    refused, as the source and as the target. Empty folders are not made, and an archive
    inside is written as it is. The members take the archive's level: `allow_classification`
    lets them into a laxer scope, once. `dry_run=True` lists what would be written or
    skipped, and writes nothing.
    """

    name = "files.unpack"
    module = "files"
    params_cls = UnpackParams
    safety_tier = "S1"
    history_keys = ("scope", "path", "to_scope", "members", "bytes", "classification", "dry_run")

    def on_handle(self, request: Request) -> Outcome:
        p: UnpackParams = request.params
        source = _one_file(p.scope, p.dir, p.name, "unpack reads")
        if archives.kind_of(p.name) is None:
            raise archives.not_an_archive(sources.relative(source))
        now = datetime.now().astimezone()
        folder = fill_dir_template(p.to_dir, run_id=request.run_id, now=now)
        check_folder(folder, "to_dir")
        # the plan, before the archive is read: the target, then the source
        ask = asker(self.context)
        _refuse_lake_target(ask("storage.path", scope=p.to_scope, relative=folder))
        item, level = sources.one_file(source, ask)
        temp: Mapping[str, Any] | None = None
        try:
            with archives.opened(item.path, item.label) as archive:
                members = archive.members(self.context.config.max_unpack_bytes)
                paths = [f"{folder}/{m.path}" if folder else m.path for m in members]
                if p.dry_run:
                    plan = self._check(p, members, paths, level)
                    return self._outcome(p, item, members, plan, level)
                temp = self._temp(request)
                staged = archive.extract(members, Path(temp["path"]))
            # closed first: a member may replace the archive itself (if_exists="overwrite")
            plan = self._check(p, members, paths, level)
            outcome = self._write(p, item, members, plan, staged, level)
        finally:
            left = self._discard(temp["scope"]) if temp is not None else ()
        return dataclasses.replace(outcome, warnings=(*outcome.warnings, *left))

    def _target(self, p: UnpackParams, path: str, level: Classification) -> dict[str, Any]:
        return {
            "scope": p.to_scope,
            "path": path,
            "if_exists": p.if_exists,
            "allow_classification": p.allow_classification,
            "classification": level,
        }

    def _check(
        self, p: UnpackParams, members: list[Member], paths: list[str], level: Classification
    ) -> _Plan:
        """storage's dry run of every member's target, before the first write: the scope and
        its level, `if_exists` (FILE_EXISTS, a skip), a file on the way (NOT_A_FOLDER)."""
        plan = _Plan()
        for i, path in enumerate(paths):
            checked = self.context.dispatch(
                "storage.write_file", dry_run=True, **self._target(p, path, level)
            ).report
            plan.note(checked)
            if checked["action"] == "would_skip":
                plan.skipped.append(checked["rel_path"])
            else:
                plan.writes.append((i, path))
                plan.written.append(checked["rel_path"])
                plan.bytes += members[i].size
        return plan

    def _write(
        self,
        p: UnpackParams,
        item: Input,
        members: list[Member],
        plan: _Plan,
        staged: list[Path],
        level: Classification,
    ) -> Outcome:
        """Each member storage would write, moved into place. A failure once one is written
        is PARTIAL: what was written stays, listed, for the person to keep or trash (A8)."""
        done = _Plan(skipped=list(plan.skipped), override=plan.override)
        for i, path in plan.writes:
            target = self._target(p, path, level)
            try:
                wrote = self.context.dispatch(
                    "storage.write_file", staged=str(staged[i]), **target
                ).report
            except DeboxError as exc:
                if not done.written:
                    raise
                return Outcome(
                    Status.PARTIAL,
                    report=self._report(p, item, members, done, level),
                    errors=(_partial(exc, p.to_scope),),
                    classification=level,
                )
            done.note(wrote)
            if wrote["action"] == "skipped":  # a file came meanwhile: if_exists="skip" keeps it
                done.skipped.append(wrote["rel_path"])
            else:
                done.written.append(wrote["rel_path"])
                done.bytes += members[i].size
        return self._outcome(p, item, members, done, level)

    def _outcome(
        self,
        p: UnpackParams,
        item: Input,
        members: list[Member],
        plan: _Plan,
        level: Classification,
    ) -> Outcome:
        return Outcome(report=self._report(p, item, members, plan, level), classification=level)

    def _report(
        self,
        p: UnpackParams,
        item: Input,
        members: list[Member],
        plan: _Plan,
        level: Classification,
    ) -> dict[str, Any]:
        """Where the archive is (`scope`, `path`) and went (`to_scope`), how many files it
        holds (`members`), the paths `written` and `skipped` in `to_scope` (or that would
        be, in a dry run), the bytes written, and the members' level with any override."""
        report: dict[str, Any] = {
            "scope": p.scope,
            "path": item.label,
            "to_scope": p.to_scope,
            "members": len(members),
            "written": plan.written,
            "skipped": plan.skipped,
            "bytes": plan.bytes,
            "classification": level,
        }
        if plan.override is not None:
            report["classification_override"] = plan.override
        if p.dry_run:
            report["dry_run"] = True
        return report


@dataclasses.dataclass
class _Plan:
    """What an unpack writes and skips (paths in the target scope), the members it writes
    (their index, and the path given to storage), their bytes, and the override storage
    recorded for the laxest target."""

    writes: list[tuple[int, str]] = dataclasses.field(default_factory=list)
    written: list[str] = dataclasses.field(default_factory=list)
    skipped: list[str] = dataclasses.field(default_factory=list)
    bytes: int = 0
    override: dict[str, str] | None = None

    def note(self, report: Mapping[str, Any]) -> None:
        """Keep the override of a write_file `report` if its scope's level is the laxest
        yet: every member has the archive's level, so the laxest target says the most."""
        got = report.get("classification_override")
        if got is not None and (
            self.override is None
            or LEVELS.index(got["scope"]) < LEVELS.index(self.override["scope"])
        ):
            self.override = dict(got)


def _refuse_lake_target(answer: Mapping[str, Any]) -> None:
    """LAKE_FILES_REFUSED for a target folder in a lake: its files are its tables' versions,
    which only the dataset plugin writes."""
    if answer["kind"] == "lake":
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "LAKE_FILES_REFUSED",
            f"{answer['scope']} is a lake: its files are the versions of its tables, which only "
            "dataset writes",
            "Unpack into a folder scope, then load a file into a table: debox files fetch-all "
            "SCOPE PATH --to ALIAS.TABLE.",
        )


def _partial(exc: DeboxError, scope: str) -> Issue:
    """The error that stopped an unpack once members were written, with what to do about
    them (A8: nothing is deleted on its own)."""
    return Issue(
        exc.code,
        f"{exc.message}; the members before it were written",
        f"Trash them with debox storage trash {scope} PATH (each path in `written`), or keep "
        "them and unpack again with --if-exists skip (if_exists='skip') once the cause is "
        f"fixed. {exc.hint}".rstrip(),
        exc.category,
    )


class Pack(_Staging):
    """Pack files and folders of a scope into a zip in a scope; skips links, refuses lakes.

    `debox files pack raw in a.csv 2026 --to-scope work` makes work/in.zip of in/a.csv and
    the folder in/2026, each member at its path under `dir` (`.` is the scope's top folder).
    `names` are files, folders (with everything in them) or patterns (`*.csv`, leaving out
    dotfiles and `*.part`) in `dir`. `to_name` ends in .zip, and is by default the name of
    `dir`'s last folder (or the scope's) with .zip. A link, or a special file, is left out
    and named in a LINK_SKIPPED warning; a lake, or one inside a folder named, is refused;
    an archive replaced (if_exists="overwrite") is never packed into itself. The zip takes
    the strictest level of what it holds: `allow_classification` lets it into a laxer
    scope, once. Storage checks the target (the scope, its level, `if_exists`) before a
    file is read; the zip is made in a temp scope, then moved into place by
    `storage.write_file`. `dry_run=True` lists the members and their size, and writes
    nothing.
    """

    name = "files.pack"
    module = "files"
    params_cls = PackParams
    safety_tier = "S1"
    history_keys = (
        "scope",
        "to_scope",
        "path",
        "member_count",
        "member_bytes",
        "bytes",
        "sha256",
        "action",
        "classification",
        "dry_run",
    )

    def on_handle(self, request: Request) -> Outcome:
        p: PackParams = request.params
        names = packing.check_names(p.names)
        folder = packing.source_dir(p.dir)
        now = datetime.now().astimezone()
        to_name = p.to_name or packing.default_name(p.scope, folder)
        name = writing.plain_name(to_name, run_id=request.run_id, now=now, example="orders.zip")
        packing.check_zip(name)
        to_dir = fill_dir_template(p.to_dir, run_id=request.run_id, now=now)
        check_folder(to_dir, "to_dir")
        got, level = self._gather(p, folder, names)
        target = {
            "scope": p.to_scope,
            "path": f"{to_dir}/{name}" if to_dir else name,
            "if_exists": p.if_exists,
            "allow_classification": p.allow_classification,
            "classification": level,
        }
        # storage's own checks first: a refused pack reads no file
        checked = self.context.dispatch("storage.write_file", dry_run=True, **target).report
        files = packing.without(got.files, Path(checked["path"]))
        if not files:
            raise packing.nothing_to_pack(p.scope, folder, names)
        warnings = (packing.skipped(got.skipped),) if got.skipped else ()
        if p.dry_run or checked["action"] == "would_skip":
            done = checked if p.dry_run else {**checked, "action": "skipped"}
            return Outcome(
                report=_packed(p, done, files, level), warnings=warnings, classification=level
            )
        temp = self._temp(request)
        try:
            staged = Path(temp["path"]) / name
            packing.build(files, staged, folder=folder)
            done = self.context.dispatch("storage.write_file", staged=str(staged), **target)
        finally:
            left = self._discard(temp["scope"])
        return Outcome(
            report=_packed(p, done.report, files, level),
            warnings=(*warnings, *left),
            classification=level,
        )

    def _gather(
        self, p: PackParams, folder: str, names: tuple[str, ...]
    ) -> tuple[packing.Gathered, Classification]:
        """The files `names` take in `folder` (a lake refused, as the folder or inside a
        folder named), and the zip's level: a file's is its folder's scope's, a folder's the
        strictest of every scope inside it."""
        ask = asker(self.context)
        answer = ask("storage.path", scope=p.scope, relative=folder)
        sources.refuse_lake(answer)
        lakes = self._lakes(answer["scope"])
        got = packing.gather(Path(answer["path"]), names, scope=p.scope, folder=folder, lakes=lakes)
        inside = (
            ask("storage.path", scope=p.scope, relative=packing.join(folder, f))["level"]
            for f in got.folders
        )
        return got, strictest(answer["scope_level"], *inside)

    def _lakes(self, scope: str) -> dict[str, str]:
        """Every lake in `scope` (and its children), by its folder's real path: a folder
        packed must not hold one."""
        found = self.context.dispatch("storage.list", kind="lake", under=scope).report
        lakes: dict[str, str] = {}
        for row in found["scopes"]:
            path = self.context.dispatch("storage.path", scope=row["name"]).report["path"]
            lakes[packing.real(path)] = row["name"]
        return lakes


def _packed(
    p: PackParams, done: Mapping[str, Any], files: list[packing.Packed], level: Classification
) -> dict[str, Any]:
    """files.pack's report: where the files are (`scope`) and the zip went (`to_scope`,
    `path` in it), its `members` (their paths under `dir`; none when it is skipped), their
    size (`member_bytes`), the zip's (`bytes`, `sha256`: a skip's are what is there, a dry
    run's none), `action`, and the zip's level with any override."""
    skip = done["action"] in ("skipped", "would_skip")
    members = [] if skip else [f.name for f in files]
    report: dict[str, Any] = {
        "scope": p.scope,
        "to_scope": done["scope"],
        "path": done["rel_path"],
        "members": members,
        "member_count": len(members),
        "member_bytes": 0 if skip else sum(f.size for f in files),
    }
    if "size" in done:
        report["bytes"] = done["size"]
    if "sha256" in done:
        report["sha256"] = done["sha256"]
    report["action"] = done["action"]
    report["classification"] = level
    if "classification_override" in done:
        report["classification_override"] = done["classification_override"]
    if p.dry_run:
        report["dry_run"] = True
    return report


HANDLERS = (*Read.verbs(), Write, Show, Unpack, Pack)
