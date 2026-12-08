"""The dataset operations that run in main: list the lakes' tables, drop one to the trash,
restore it. They move folders and change artifacts, and never open a table, so they need no
driver and no runtime. Storage does the moving: a lake's tables go to the trash and back
only as the dataset module's (`storage.trash(lake_table=True)`, `storage.restore`); the
`lake_table` artifact is archived with its table, tagged with the trash id
(`trash-<trash_id>`), and that tag finds it again when the table is restored. The table's
note and contract (`DatasetCatalog`) are marked with the trash id the same way: hidden
while it is dropped, back when it is restored."""

from __future__ import annotations

import difflib
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from debox.contracts import Issue
from debox.core import locks
from debox.core import rules as core_rules
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import Handler, HandlerContext, Outcome, Request
from debox_dataset import refs
from debox_dataset.catalog import DatasetCatalog, key_of
from debox_dataset.params import DropParams, ReadRulesParams, RestoreParams, TablesParams

_TRASH_LIST = "debox storage trash_list"
# the active lake_table artifacts `tables` reads in one ask; past it, it asks the tables the
# list missed one by one, so a cut list never makes a table look unregistered
FIND_LIMIT = 10_000
MAX_RULES_BYTES = 1024 * 1024  # a rules file is a few lines; more is a mistake, not a rule set
DROP_LOCK_WAIT_S = 5.0  # how long a drop waits for a running write's lock: then TABLE_BUSY


def _ask(context: HandlerContext) -> refs.Ask:
    return lambda operation, **params: context.dispatch(operation, **params).report


class InMain(Handler):
    """A dataset operation that runs in main: it never opens a table."""

    module = "dataset"
    runs_in = "main"


class Tables(InMain):
    """List the lakes' tables: each folder that holds a Delta log, its level and artifact.

    `registered` is false for a table folder with no active lake_table artifact (made by
    hand, or its artifact was archived); its next write registers it."""

    name = "dataset.tables"
    params_cls = TablesParams
    safety_tier = "S0"
    # no history_keys: the report is the list, never stored; history keeps the params (the
    # lake) and the count (the `tables` metric)

    def on_handle(self, request: Request) -> Outcome:
        p: TablesParams = request.params
        ask = _ask(self.context)
        lakes: Sequence[Mapping[str, Any]] = ask("storage.list", kind="lake")["scopes"]
        if p.lake is not None:
            lakes = [refs.find_lake(lakes, p.lake)]
        artifacts = _active_artifacts(ask)
        rows = []
        for lake in sorted(lakes, key=lambda row: str(row["alias"])):
            root = Path(ask("storage.path", scope=lake["name"])["path"])
            for name in refs.table_names(root):
                ref = refs.TableRef(str(lake["alias"]), name)
                artifact = artifacts(ref)
                rows.append(
                    {
                        "lake": ref.alias,
                        "table": ref.name,
                        "artifact_id": artifact,
                        "level": lake["level"],
                        "registered": artifact is not None,
                    }
                )
        return Outcome(report={"tables": rows}, metrics={"tables": len(rows)})


class Drop(InMain):
    """Drop a lake table: move its folder, every version, to the trash and archive its artifact.

    `debox dataset restore TRASH_ID` brings both back, until the trash is emptied
    (`debox storage gc`). `dry_run=True` shows what would go and changes nothing."""

    name = "dataset.drop"
    params_cls = DropParams
    safety_tier = "S1"
    history_keys = ("table", "trash_id", "bytes", "artifact_id", "dry_run")

    def on_handle(self, request: Request) -> Outcome:
        p: DropParams = request.params
        ref = refs.parse_table(p.table)
        refs.no_version(ref, "a drop takes every version of the table")
        ask = _ask(self.context)
        found = refs.locate(ask, ref)
        refs.require_table(found)
        artifact = refs.artifact_id(ask, ref)
        if not p.dry_run:
            _no_write_running(found)
        # the folder first: a failed move (a file held open) leaves the artifact as it was
        trashed = self.context.dispatch(
            "storage.trash", scope=found.scope, path=ref.table, lake_table=True, dry_run=p.dry_run
        ).report
        report: dict[str, Any] = {
            "table": ref.name,
            "scope": found.scope,
            "bytes": trashed["bytes"],
            "artifact_id": artifact,
            "dry_run": p.dry_run,
        }
        if p.dry_run:
            return Outcome(report=report)
        tid = trashed["trash_id"]
        report.update(trash_id=tid, restore=f"debox dataset restore {tid}")
        warnings = self._mark(found, tid)
        if artifact is not None:
            warnings += self._archive(ref, artifact, tid)
        return Outcome(report=report, warnings=warnings, artifacts=touched(artifact))

    def _mark(self, found: refs.Located, tid: str) -> tuple[Issue, ...]:
        """Hide the table's note and contract with its trash id. Marked after the move: the
        table is in the trash already, which is the drop, so a mark that fails is
        ENTRY_NOT_MARKED, a warning. The entry stays live (fail-closed): a new table of the
        name is checked against it, and a restore finds it where it was."""
        try:
            with DatasetCatalog.for_tenant(self.context.tenant) as cat:
                cat.mark(key_of(found), tid)
        except (DeboxError, sqlite3.Error) as exc:
            why = exc.code if isinstance(exc, DeboxError) else type(exc).__name__
            return (
                Issue(
                    "ENTRY_NOT_MARKED",
                    f"{found.ref.name} is in the trash, but its note and contract stayed live "
                    f"({why}): a new table of the name is checked against them",
                    f"debox dataset restore {tid} brings the table back to them; to clear "
                    "them while it is dropped, run debox dataset doctor --repair, which finds "
                    f"the entry trash item {tid} left live.",
                ),
            )
        return ()

    def _archive(self, ref: refs.TableRef, artifact: str, tid: str) -> tuple[Issue, ...]:
        """Tag the dropped table's artifact with its trash id, so restore finds this one and
        not a later table's of the same name, then archive it. ARTIFACT_MISSING if either
        fails (the table is in the trash already, which is the drop), naming what is left."""
        tag = trash_tag(tid)
        steps = (
            ("artifacts.tag", {"tags": [tag]}, f"debox artifacts tag {artifact} {tag}"),
            (
                "artifacts.set_status",
                {"status": "archived"},
                f"debox artifacts set_status {artifact} archived",
            ),
        )
        for done, (operation, params, _) in enumerate(steps):
            res = self.context.dispatch(operation, check=False, id=artifact, **params)
            if not res.ok:
                left = "; ".join(fix for _, _, fix in steps[done:])
                return (
                    Issue(
                        "ARTIFACT_MISSING",
                        f"{ref.name} is in the trash, but its artifact was not archived "
                        f"({res.errors[0].code})",
                        f"Archive it: {left}",
                    ),
                )
        return ()


def _no_write_running(found: refs.Located) -> None:
    """TABLE_BUSY while a write holds the table's write lock (`refs.WRITE_LOCK`), after a
    short wait: on POSIX the drop would move the folder from under it, and it would make a
    new table, without the contract. The lock is released before the move (Windows cannot
    move a folder holding an open file); a write that takes it after this finds the table
    gone before it commits (TABLE_GONE)."""
    path = found.path / refs.WRITE_LOCK
    try:
        fh = locks.wait_for(lambda: locks.try_lock(path), wait_s=DROP_LOCK_WAIT_S)
    except OSError as exc:
        raise DeboxError(
            ErrorCategory.RESOURCE,
            "TABLE_LOCK_FAILED",
            f"the write lock of {found.ref.name} could not be taken ({type(exc).__name__})",
            "Check the permissions of the lake's folder (debox storage show "
            f"{found.scope}), then drop the table again.",
        ) from None
    if fh is None:
        raise DeboxError(
            ErrorCategory.CONFLICT,
            "TABLE_BUSY",
            f"{found.ref.name} is being written by another call, which holds its write lock",
            f"A write is running (this drop waited {DROP_LOCK_WAIT_S:g} s): drop the table "
            "again when it ends.",
        )
    locks.drop(fh, path)


class Restore(InMain):
    """Put a dropped lake table back from the trash, every version, and its artifact with it.

    The archived lake_table artifact is made active again; a table that has none left is
    registered anew."""

    name = "dataset.restore"
    params_cls = RestoreParams
    safety_tier = "S1"
    history_keys = ("trash_id", "table", "artifact_id", "artifact")

    def on_handle(self, request: Request) -> Outcome:
        p: RestoreParams = request.params
        ask = _ask(self.context)
        lakes = ask("storage.list", kind="lake")["scopes"]
        item = _dropped(ask("storage.trash_list")["trash"], p.trash_id, lakes)
        aliases = {row["name"]: str(row["alias"]) for row in lakes}
        ids = {row["name"]: str(row["id"]) for row in lakes}
        # the note and contract come back with the folder or not at all: a refused restore
        # rolls the unmark back
        with DatasetCatalog.for_tenant(self.context.tenant) as cat, cat.transaction():
            cat.unmark(p.trash_id)
            res = self.context.dispatch(
                "storage.restore",
                check=False,
                trash_id=p.trash_id,
                allow_classification=p.allow_classification,
            )
            if not res.ok:  # its lake is there for a conflict: only a table in a lake clashes
                table = f"{aliases.get(item['scope'], item['scope'])}.{item['path']}"
                raise _refused(res.errors[0], p.trash_id, table)
        back = res.report
        ref = refs.TableRef(aliases[back["scope"]], str(back["path"]))
        artifact, how, warnings = self._artifact(ask, ref, ids[back["scope"]], p.trash_id)
        report: dict[str, Any] = {
            "trash_id": p.trash_id,
            "table": ref.name,
            "scope": back["scope"],
            "artifact_id": artifact,
            "artifact": how,
        }
        if "classification_override" in back:
            report["classification_override"] = back["classification_override"]
        return Outcome(report=report, warnings=warnings, artifacts=touched(artifact))

    def _artifact(
        self, ask: refs.Ask, ref: refs.TableRef, lake_id: str, tid: str
    ) -> tuple[str | None, str, tuple[Issue, ...]]:
        """The restored table's artifact, how it came back, and ARTIFACT_MISSING if that
        failed (the table is back either way). The one its drop tagged with this trash id
        comes back (`reactivated`; `active` if it was never archived) and loses the tag.
        Without one (the drop's archive failed, or the table had none): an active artifact
        of the name (`active`), else a new one (`registered`, tagged with its lake's id as a
        write tags one)."""
        tag = trash_tag(tid)
        found = ask("artifacts.find", type=refs.ARTIFACT_TYPE, tags=[tag], status="all", limit=1)
        tagged = found["artifacts"]
        if tagged:
            return self._reactivate(ref, str(tagged[0]["id"]), tagged[0]["status"], tag)
        active = refs.artifact_id(ask, ref)
        if active is not None:
            return active, "active", ()
        res = self.context.dispatch(
            "artifacts.register",
            check=False,
            type=refs.ARTIFACT_TYPE,
            name=ref.name,
            tags=[refs.lake_tag(lake_id)],
        )
        if res.ok:
            return str(res.report["id"]), "registered", ()
        fix = "The table's next write registers it (dataset.write, or fetch_all with to=)."
        return None, "missing", (_missing(ref, "registered", res.errors[0].code, fix),)

    def _reactivate(
        self, ref: refs.TableRef, artifact: str, status: str, tag: str
    ) -> tuple[str | None, str, tuple[Issue, ...]]:
        """Make the tagged artifact active again, then take its tag off."""
        how = "active"
        if status != "active":
            res = self.context.dispatch(
                "artifacts.set_status", check=False, id=artifact, status="active"
            )
            if not res.ok:
                fix = (
                    f"Make it active: debox artifacts set_status {artifact} active; then "
                    f"debox artifacts untag {artifact} {tag}"
                )
                return None, "missing", (_missing(ref, "reactivated", res.errors[0].code, fix),)
            how = "reactivated"
        res = self.context.dispatch("artifacts.untag", check=False, id=artifact, tags=[tag])
        if res.ok:
            return artifact, how, ()
        left = Issue(
            "ARTIFACT_TAG_LEFT",
            f"{ref.name}'s artifact is back, but keeps the tag {tag} ({res.errors[0].code})",
            f"Remove it: debox artifacts untag {artifact} {tag}",
        )
        return artifact, how, (left,)


class ReadRules(InMain):
    """Read and check a TOML rules file in a scope, for `dataset.check` to plan.

    Main reads the file, so the runtime never does: its ticket carries the parsed rules."""

    name = "dataset.read_rules"
    params_cls = ReadRulesParams
    safety_tier = "S0"
    hidden = True
    child_only = True

    def on_handle(self, request: Request) -> Outcome:
        p: ReadRulesParams = request.params
        rules = rules_in_file(self.context, p.scope, p.path)
        return Outcome(report={"rules": rules}, metrics={"rules": len(rules)})


def rules_in_file(context: HandlerContext, scope: str, path: str) -> list[dict[str, Any]]:
    """The validated rules of the TOML file `path` in `scope`, read in main: what
    `dataset.read_rules` answers, and what `dataset.contract` stores."""
    if not PurePosixPath(path.strip().replace("\\", "/")).parts:  # "", "." and the like
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "the rules file path is empty: it must name a file inside the scope",
            "Pass the file's path inside the scope, as in: debox dataset check "
            "sales.orders --rules-scope work --rules-file rules/orders.toml",
        )
    shown = f"{scope}:{path}"  # what messages say: never the host path
    # storage refuses `..`, links and a scope that is not there
    where = Path(context.dispatch("storage.path", scope=scope, relative=path).report["path"])
    text = _rules_text(where, shown)
    return core_rules.load_rules(core_rules.parse_rules_toml(text, source=shown))


def _rules_text(path: Path, shown: str) -> str:
    """The file's text: RULES_TOO_LARGE past 1 MiB (the size is checked before reading, and
    the read is capped in case the file grows), RULES_UNREADABLE for what cannot be read."""
    try:
        size = path.stat().st_size if path.is_file() else None
        if size is None:
            raise FileNotFoundError(shown)
        if size > MAX_RULES_BYTES:
            raise _too_large(shown)
        with path.open("rb") as handle:
            raw = handle.read(MAX_RULES_BYTES + 1)
        if len(raw) > MAX_RULES_BYTES:
            raise _too_large(shown)
        return raw.decode("utf-8-sig")  # a BOM (Windows editors add one) is not TOML
    except DeboxError:
        raise
    except UnicodeDecodeError:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "RULES_UNREADABLE",
            f"the rules file {shown} is not UTF-8 text",
            "Save the file as UTF-8 text (TOML files are).",
        ) from None
    except OSError as exc:
        missing = isinstance(exc, FileNotFoundError)
        raise DeboxError(
            ErrorCategory.NOT_FOUND if missing else ErrorCategory.EXTERNAL,
            "RULES_UNREADABLE",
            f"the rules file {shown} cannot be read",
            _near_files(path)
            + "Check the scope and the path (debox storage show SCOPE), and that it is a file.",
        ) from None


def _near_files(path: Path) -> str:
    """`Did you mean `name`? ` from the files beside `path`: names only, never a path."""
    try:
        names = sorted(p.name for p in path.parent.iterdir() if p.is_file())
    except OSError:
        return ""
    near = difflib.get_close_matches(path.name, names, n=1)
    return f"Did you mean `{near[0]}`? " if near else ""


def _too_large(shown: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "RULES_TOO_LARGE",
        f"the rules file {shown} is over 1 MiB",
        "A rules file is a list of [[rules]] tables; split a large one into several files.",
    )


TRASH_TAG = "trash-"  # with the trash id: what trash_tag gives


def trash_tag(tid: str) -> str:
    """The tag that ties a dropped table's archived artifact to its trash item: one word,
    well within the 50 characters a tag may have."""
    return f"{TRASH_TAG}{tid}"


def _missing(ref: refs.TableRef, how: str, code: str, fix: str) -> Issue:
    return Issue(
        "ARTIFACT_MISSING", f"{ref.name} is back, but its artifact was not {how} ({code})", fix
    )


def _active_artifacts(ask: refs.Ask) -> Callable[[refs.TableRef], str | None]:
    """Every active lake_table artifact, read once, as a lookup by table (the newest of a
    name, as `refs.artifact_id` picks). A list cut at FIND_LIMIT may miss some: a table not in
    it is then asked on its own."""
    found = ask("artifacts.find", type=refs.ARTIFACT_TYPE, limit=FIND_LIMIT)["artifacts"]
    by_name: dict[str, str] = {}
    for row in found:  # newest change first
        by_name.setdefault(str(row["name"]), str(row["id"]))
    cut = len(found) >= FIND_LIMIT

    def artifact(ref: refs.TableRef) -> str | None:
        known = by_name.get(ref.name)
        return refs.artifact_id(ask, ref) if known is None and cut else known

    return artifact


def touched(artifact: str | None) -> tuple[str, ...]:
    """The artifacts a call touched (`@last`): the table's, when it has one."""
    return () if artifact is None else (artifact,)


def _dropped(
    items: Sequence[Mapping[str, Any]], tid: str, lakes: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any]:
    """The trash item `tid`, which must be a dropped lake table: TRASH_NOT_FOUND (with the
    closest dropped table's id) or NOT_A_LAKE_TABLE otherwise. A stranded item (moved, never
    recorded) from a lake counts: only the dataset module trashes inside a lake. The
    `dropped_table` completion (debox.session) offers the same items."""
    item = next((i for i in items if i["trash_id"] == tid), None)
    if item is None:
        dropped = [str(i["trash_id"]) for i in items if i["kind"] == "table"]
        near = difflib.get_close_matches(tid.upper(), dropped, n=1)
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "TRASH_NOT_FOUND",
            f"no trash item {tid}",
            (f"Did you mean `{near[0]}`? " if near else "")
            + f"Dropped tables are the trash items of kind table: {_TRASH_LIST}",
        )
    in_lake = item["scope"] in {lake["name"] for lake in lakes} and item.get("path")
    if item["kind"] == "table" or (item["kind"] == "stranded" and in_lake):
        return item
    what = "stranded item" if item["kind"] == "stranded" else item["kind"]
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "NOT_A_LAKE_TABLE",
        f"trash item {tid} is a {what} from {item['scope']}, not a dropped lake table",
        f"Restore it with: debox storage restore {tid}",
    )


def _refused(problem: Issue, tid: str, table: str) -> DeboxError:
    """Storage's refusal of the restore, with a hint a dataset user can follow: storage's
    own names `debox storage restore --as/--to`, which a lake table cannot take."""
    hint = problem.hint
    if problem.code == "LAKE_NOT_FOUND":
        hint = (
            f"Restore the lake first (find it with: {_TRASH_LIST}; then debox storage "
            f"restore ID), then run: debox dataset restore {tid}"
        )
    elif problem.code == "RESTORE_CONFLICT":
        hint = (
            "A table of that name was made since the drop. Drop it first (it goes to the "
            f"trash too): debox dataset drop {table}; then run: debox dataset restore {tid}"
        )
    return DeboxError(problem.category, problem.code, problem.message, hint)


HANDLERS = (Tables, Drop, Restore, ReadRules)
