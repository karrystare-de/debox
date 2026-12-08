"""The dataset operations that run in main: list the lakes' tables, drop one to the trash,
restore it. They move folders and change artifacts, and never open a table, so they need no
driver and no runtime. Storage does the moving: a lake's tables go to the trash and back
only as the dataset module's (`storage.trash(lake_table=True)`, `storage.restore`); the
`lake_table` artifact is archived with its table and made active again with it."""

from __future__ import annotations

import difflib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.runtime import Handler, HandlerContext, Outcome, Request
from debox_dataset import refs
from debox_dataset.params import DropParams, RestoreParams, TablesParams

_TRASH_LIST = "debox storage trash_list"


def _ask(context: HandlerContext) -> refs.Ask:
    return lambda operation, **params: context.dispatch(operation, **params).report


class _Main(Handler):
    module = "dataset"
    runs_in = "main"


class Tables(_Main):
    """List the lakes' tables: each folder that holds a Delta log, its level and artifact.

    `registered` is false for a table folder with no active lake_table artifact (made by
    hand, or its artifact was archived); its next write registers it."""

    name = "dataset.tables"
    params_cls = TablesParams
    safety_tier = "S0"
    history_keys = ("lake",)

    def on_handle(self, request: Request) -> Outcome:
        p: TablesParams = request.params
        ask = _ask(self.context)
        lakes: Sequence[Mapping[str, Any]] = ask("storage.list", kind="lake")["scopes"]
        if p.lake is not None:
            lakes = [refs.find_lake(lakes, p.lake)]
        rows = []
        for lake in sorted(lakes, key=lambda row: str(row["alias"])):
            root = Path(ask("storage.path", scope=lake["name"])["path"])
            for name in refs.table_names(root):
                ref = refs.TableRef(str(lake["alias"]), name)
                artifact = refs.artifact_id(ask, ref)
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


class Drop(_Main):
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
        warnings = () if artifact is None else self._archive(ref, artifact)
        return Outcome(report=report, warnings=warnings, artifacts=_ids(artifact))

    def _archive(self, ref: refs.TableRef, artifact: str) -> tuple[Issue, ...]:
        """Archive the dropped table's artifact; ARTIFACT_MISSING if that fails (the table is
        in the trash already, which is the drop)."""
        res = self.context.dispatch(
            "artifacts.set_status", check=False, id=artifact, status="archived"
        )
        if res.ok:
            return ()
        return (
            Issue(
                "ARTIFACT_MISSING",
                f"{ref.name} is in the trash, but its artifact was not archived "
                f"({res.errors[0].code})",
                f"Archive it: debox artifacts set_status {artifact} archived",
            ),
        )


class Restore(_Main):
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
        artifact, how, warnings = self._artifact(ask, ref)
        report: dict[str, Any] = {
            "trash_id": p.trash_id,
            "table": ref.name,
            "scope": back["scope"],
            "artifact_id": artifact,
            "artifact": how,
        }
        if "classification_override" in back:
            report["classification_override"] = back["classification_override"]
        return Outcome(report=report, warnings=warnings, artifacts=_ids(artifact))

    def _artifact(
        self, ask: refs.Ask, ref: refs.TableRef
    ) -> tuple[str | None, str, tuple[Issue, ...]]:
        """The restored table's artifact, how it came back (active already, reactivated or
        registered), and ARTIFACT_MISSING if that failed (the table is back either way)."""
        active = refs.artifact_id(ask, ref)
        if active is not None:
            return active, "active", ()
        archived = ask(
            "artifacts.find", type=refs.ARTIFACT_TYPE, name=ref.name, exact=True, status="archived"
        )["artifacts"]
        if archived:  # the newest change first: the one its drop archived
            artifact = str(archived[0]["id"])
            res = self.context.dispatch(
                "artifacts.set_status", check=False, id=artifact, status="active"
            )
            fix = f"Make it active: debox artifacts set_status {artifact} active"
            how = "reactivated"
        else:
            res = self.context.dispatch(
                "artifacts.register", check=False, type=refs.ARTIFACT_TYPE, name=ref.name
            )
            artifact = str(res.report["id"]) if res.ok else None
            fix = "The table's next write registers it (dataset.write, or fetch_all with to=)."
            how = "registered"
        if res.ok:
            return artifact, how, ()
        problem = Issue(
            "ARTIFACT_MISSING",
            f"{ref.name} is back, but its artifact was not {how} ({res.errors[0].code})",
            fix,
        )
        return None, "missing", (problem,)


def _ids(artifact: str | None) -> tuple[str, ...]:
    return () if artifact is None else (artifact,)


def _dropped(
    items: Sequence[Mapping[str, Any]], tid: str, lakes: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any]:
    """The trash item `tid`, which must be a dropped lake table: TRASH_NOT_FOUND (with the
    closest dropped table's id) or NOT_A_LAKE_TABLE otherwise. A stranded item (moved, never
    recorded) from a lake counts: only the dataset module trashes inside a lake."""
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
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "NOT_A_LAKE_TABLE",
        f"trash item {tid} is a {item['kind']} from {item['scope']}, not a dropped lake table",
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


HANDLERS = (Tables, Drop, Restore)
