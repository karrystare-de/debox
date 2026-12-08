"""The lakes' health: `dataset.doctor`, in main, and `dataset.inspect_tables`, which opens a
lake's tables in a runtime when the doctor is asked to (`deep=True`).

The doctor makes every check that needs no driver in main, so `debox doctor`, which runs it
with no params, stays offline and starts nothing:
- a lake's folder: an entry that is not a Delta table (STRAY_ENTRY), a Delta table whose name
  is no table name (BAD_TABLE_NAME), a lake whose folder is missing (LAKE_FOLDER_MISSING) or
  cannot be read (LAKE_UNREADABLE: the doctor goes on with the other lakes); until either is
  put right, nothing of that lake is repaired. `lake.toml` (storage's, which checks it), what
  file browsers leave, and a table's write lock are known. Folders are never repaired.
- the dataset catalog: a note or contract whose table is gone (CONTRACT_ORPHAN), a dropped
  table's note or contract whose trash item is gone (ENTRY_TRASH_GONE), a contract whose
  relationship rule names a table that is not there (CONTRACT_TARGET_GONE), a contract that
  cannot be read (CONTRACT_UNREADABLE). Contracts are never repaired: the user sets them.
- lake_table artifacts: an archived one whose trash item is gone (ARTIFACT_TRASH_GONE), an
  active one named after an alias no lake has (ALIAS_ORPHAN, or ALIAS_ORPHAN_AMBIGUOUS when
  two lakes could be its own: never repaired).
A lake that is no longer listed is in the trash while its scope artifact (id: the scope's) is
there, archived, and gone once the trash is emptied: nothing of a lake in the trash is
repaired, as its restore brings its tables back.
`deep=True` opens each table with deltalake in a runtime (BAD_TABLE); a runtime that cannot
start is INSPECT_SKIPPED for the lakes left, any other failure that lake's INSPECT_FAILED.
Every finding is a warning; the plain run lists what `repair=True` would do, and the repair
says what it did.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from debox.contracts import DispatchResult, Issue
from debox.core import rules as core_rules
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import is_id
from debox.core.paths import LAKE_TOML, OS_LITTER
from debox.core.tenant import tenant_archived
from debox.dispatch import HandlerContext, Outcome, Request
from debox_dataset import manage, refs
from debox_dataset.catalog import DatasetCatalog, Stored, unreadable_hint
from debox_dataset.handlers import DatasetHandler, asker, delta_engine, relationship_targets
from debox_dataset.manage import InMain
from debox_dataset.params import DoctorParams, InspectParams

if TYPE_CHECKING:
    from debox.dispatch import Planner

REPAIR = "debox dataset doctor --repair"
_GONE_FOR_GOOD = "Its lake is gone for good (not in the trash):"
_KNOWN = frozenset({LAKE_TOML, *OS_LITTER})
# a lake's folder findings that hold back its repairs, and what their hints say to do first
_FOLDER_HELD = {
    "LAKE_FOLDER_MISSING": "is missing (LAKE_FOLDER_MISSING): put it back first.",
    "LAKE_UNREADABLE": "cannot be read (LAKE_UNREADABLE): let debox read it first.",
}
_LOCK_LEFT = frozenset({refs.WRITE_LOCK, *OS_LITTER})
# a runtime call that failed with one of these never ran its worker: no worker could start
# in the runtime (storage.env_spawn's and the runtimes executor's codes)
_NO_WORKER = frozenset({"SPAWN_FAILED", "RUNTIME_NOT_BUILT", "PATH_TOO_LONG"})


@dataclass(frozen=True)
class _Lake:
    alias: str
    scope: str
    lake_id: str
    root: Path

    def holds(self, folder: str) -> bool:
        """Whether the lake holds a table (a folder with a Delta log) named `folder`. In a
        folder debox cannot look into it finds none: LAKE_UNREADABLE says so, and holds back
        that lake's repairs."""
        try:
            return (self.root / folder / refs.DELTA_LOG).is_dir()
        except OSError:
            return False


@dataclass(frozen=True)
class _Trashed:
    """A lake in the trash: its scope id, its scope's name when it was trashed, and the trash
    item that holds it (None when the trash list cannot say which)."""

    lake_id: str
    scope: str
    trash_id: str | None

    def why(self) -> str:
        """What its findings' hints say: how the lake comes back, or when it is gone."""
        restore = (
            f"debox storage restore {self.trash_id}"
            if self.trash_id is not None
            else "debox storage restore TRASH_ID; debox storage trash_list shows it"
        )
        return (
            f"Its lake {self.scope} (scope id {self.lake_id}) is in the trash: restore it "
            f"({restore}), or wait until the trash is emptied (debox storage gc); then run the "
            "doctor again."
        )


class _Trash:
    """The trash as the doctor reads it once (`storage.trash_list`): its items' ids, and,
    asked per lake that is no longer listed, whether that lake is in it. A lake's scope
    artifact (`artifacts.get`, by the scope id) is archived while the lake is in the trash
    and gone once the trash is emptied; each lake is asked once."""

    def __init__(self, context: HandlerContext, items: Sequence[Mapping[str, Any]]) -> None:
        self._context = context
        self._items = items
        self._ids = {str(item["trash_id"]) for item in items}
        self._lakes: dict[str, _Trashed | None] = {}

    def __contains__(self, trash_id: object) -> bool:
        return trash_id in self._ids

    def lake(self, lake_id: str) -> _Trashed | None:
        """The lake `lake_id` when it is in the trash; None when it is gone for good."""
        if lake_id not in self._lakes:
            self._lakes[lake_id] = self._look(lake_id)
        return self._lakes[lake_id]

    def _look(self, lake_id: str) -> _Trashed | None:
        res = self._context.dispatch("artifacts.get", check=False, id=lake_id)
        if not res.ok:
            if res.errors and res.errors[0].code == "ARTIFACT_NOT_FOUND":
                return None  # the trash was emptied: the lake is gone
            res.raise_for_error()  # the artifacts cannot be read: the doctor cannot tell
        scope = str(res.report["name"])
        # the item of the lake's scope, or of one it was in; a guess is never named
        held = [
            str(item["trash_id"])
            for item in self._items
            if item.get("path") is None and _within(scope, str(item.get("scope") or ""))
        ]
        return _Trashed(lake_id, scope, held[0] if len(held) == 1 else None)


@dataclass(frozen=True)
class _Finding:
    """A warning, the lakes it is of (their scope ids; None: the run's, whatever lake was
    named), and what `repair=True` does about it: `fix` changes it and says what it did."""

    issue: Issue
    lakes: frozenset[str] | None
    what: str = ""
    fix: Callable[[], str] | None = None


class Doctor(InMain):
    """Check the lakes: their folders, notes and contracts, and lake_table artifacts.

    It finds what in a lake's folder is not a table, notes and contracts whose table is gone,
    and lake_table artifacts a drop or an alias change left behind. It runs in main and opens
    no table; `deep=True` also opens each table with deltalake, in a runtime. The plain run
    lists what `repair=True` would do: remove orphaned notes and contracts and artifacts whose
    trash is gone, rename or archive artifacts an alias change left behind. It never changes
    a folder or a contract: their findings say what to do."""

    name = "dataset.doctor"
    params_cls = DoctorParams
    safety_tier = "S0"
    # no history_keys: the report names lakes and tables; history keeps the params and the
    # counts (metrics)

    def on_handle(self, request: Request) -> Outcome:
        p: DoctorParams = request.params
        tenant = self.context.tenant
        if p.repair and tenant.archived:
            raise tenant_archived(tenant.name, "repair")
        ask = asker(self.context)
        rows = ask("storage.list", kind="lake")["scopes"]
        named = None if p.lake is None else str(refs.find_lake(rows, p.lake)["id"])
        lakes = [_lake(ask, row) for row in sorted(rows, key=lambda row: str(row["alias"]))]
        checked = [lake for lake in lakes if named in (None, lake.lake_id)]
        tables: dict[str, list[str]] = {}
        found: list[_Finding] = []
        for lake in lakes:  # every lake's folder: a finding of two lakes waits for both
            tables[lake.lake_id], in_folder = _folder(lake)
            found += in_folder
        opened: dict[str, int] = {}
        if p.deep:
            opened, deep = self._inspect([lake for lake in checked if tables[lake.lake_id]])
            found += deep
        trash = _Trash(self.context, ask("storage.trash_list")["trash"])
        found += self._catalog(ask, lakes, trash)
        found += self._artifacts(ask, lakes, trash)
        held = _held(lakes, found, trash)
        found = [_blocked(f, held) for f in found]
        found = [f for f in found if named is None or f.lakes is None or named in f.lakes]
        return self._outcome(p, checked, tables, opened, found)

    def _outcome(
        self,
        p: DoctorParams,
        checked: Sequence[_Lake],
        tables: Mapping[str, list[str]],
        opened: Mapping[str, int],
        found: Sequence[_Finding],
    ) -> Outcome:
        """The report: each lake checked, what the repair did; the findings as warnings
        (after a repair, those it did not fix)."""
        rows = [
            {
                "lake": lake.alias,
                "scope": lake.scope,
                "tables": len(tables[lake.lake_id]),
                "opened": opened.get(lake.lake_id, 0),
                "issues": sum(1 for f in found if f.lakes is not None and lake.lake_id in f.lakes),
            }
            for lake in checked
        ]
        total = sum(row["tables"] for row in rows)
        not_opened = total - sum(row["opened"] for row in rows)
        report: dict[str, Any] = {"lakes": rows, "repaired": [], "not_opened": not_opened}
        if not p.deep and not_opened:
            report["note"] = (
                f"{not_opened} table(s) not opened: debox dataset doctor --deep opens each with "
                "deltalake, in a runtime"
            )
        warnings = [f.issue for f in found]
        metrics = {"lakes": len(rows), "tables": total, "issues": len(found)}
        if p.repair:
            warnings = []
            for f in found:
                done = _repaired(f)
                if isinstance(done, Issue):
                    warnings.append(done)
                else:
                    report["repaired"].append(done)
            metrics["repaired"] = len(report["repaired"])
        return Outcome(report=report, warnings=tuple(warnings), metrics=metrics)

    # -- deep --------------------------------------------------------------------------

    def _inspect(self, lakes: Sequence[_Lake]) -> tuple[dict[str, int], list[_Finding]]:
        """Each lake's tables opened in a runtime (`dataset.inspect_tables`), and what it
        found. A call that failed in its runtime is that lake's INSPECT_FAILED, and the
        next lake is still opened. A runtime that cannot start ends it: the lakes left are
        INSPECT_SKIPPED with that call's code and hint, and none tries again."""
        opened: dict[str, int] = {}
        found: list[_Finding] = []
        for n, lake in enumerate(lakes):
            res = self.context.dispatch("dataset.inspect_tables", check=False, lake=lake.alias)
            if res.ok:
                opened[lake.lake_id] = int(res.report["opened"])
                found += [_Finding(w, frozenset({lake.lake_id})) for w in res.warnings]
            elif _no_runtime(res):
                found.append(_Finding(_skipped(lakes[n:], res.errors[0]), None))
                break
            else:
                failed = _inspect_failed(lake, res.errors[0].code, res.errors[0].hint)
                found.append(_Finding(failed, frozenset({lake.lake_id})))
        return opened, found

    # -- the dataset catalog -----------------------------------------------------------

    def _catalog(self, ask: refs.Ask, lakes: Sequence[_Lake], trash: _Trash) -> list[_Finding]:
        """The catalog's rows against the lakes and the trash: a dropped table's row is
        fine while its trash item is there, a live one while its table is."""
        by_id = {lake.lake_id: lake for lake in lakes}
        with DatasetCatalog.for_tenant(self.context.tenant) as cat:
            rows = cat.entries()
        found: list[_Finding] = []
        for row in rows:
            lake = by_id.get(row.key.lake_id)
            here = lake is not None and lake.holds(row.key.folder)
            if row.trash_id is not None:
                if row.trash_id not in trash:
                    found.append(self._trash_gone(row, lake))
            elif not here:
                found.append(self._orphan(row, lake, trash))
            elif lake is not None and row.entry is None:
                found.append(_unreadable(lake, row, str(row.unreadable)))
            elif lake is not None and row.entry is not None and row.entry.rules:
                found += _targets(ask, row, row.entry.rules, lake)
        return found

    def _orphan(self, row: Stored, lake: _Lake | None, trash: _Trash) -> _Finding:
        """CONTRACT_ORPHAN: a live row whose table is gone (its folder, or its lake). A lake
        in the trash may come back with the table: never repaired."""
        what = _label(row, lake)
        mine = frozenset({row.key.lake_id})
        away = None if lake is not None else trash.lake(row.key.lake_id)
        if away is not None:
            message = (
                f"table {row.key.folder} of lake {away.scope} (scope id {away.lake_id}), which "
                "is in the trash, has a note or contract"
            )
            return _Finding(Issue("CONTRACT_ORPHAN", message, _leaves(away.why())), mine)
        if lake is None:
            message = (
                f"table {row.key.folder} of a lake that is gone (scope id {row.key.lake_id}) "
                "has a note or contract"
            )
            hint = f"{_GONE_FOR_GOOD} {REPAIR} removes them."
        else:
            message = f"{what} has a note or contract, but its folder is gone"
            hint = f"{REPAIR} removes them."
        return _Finding(
            Issue("CONTRACT_ORPHAN", message, hint), mine, what, partial(self._remove, row)
        )

    def _trash_gone(self, row: Stored, lake: _Lake | None) -> _Finding:
        """ENTRY_TRASH_GONE: a dropped table's row whose trash item is gone, so the table
        cannot come back. The row goes, even when a table of the name is there: after the
        trash is emptied that is a new table, which must not get the old note and contract
        (a restore whose catalog change failed sets them again by hand)."""
        tid, what = str(row.trash_id), _label(row, lake)
        hint = f"{REPAIR} removes them."
        if lake is not None:
            hint += (
                f" If the table was restored, set them again: debox dataset annotate {what} "
                f"NOTE, and debox dataset contract {what} --rules-scope SCOPE --rules-file FILE."
            )
        message = (
            f"{what} keeps the note or contract of a dropped table whose trash item {tid} is gone"
        )
        return _Finding(
            Issue("ENTRY_TRASH_GONE", message, hint),
            frozenset({row.key.lake_id}),
            what,
            partial(self._remove, row),
        )

    def _remove(self, row: Stored) -> str:
        with DatasetCatalog.for_tenant(self.context.tenant) as cat:
            gone = cat.remove(row.key, row.trash_id)
        return "removed" if gone else "already changed: left as it is"

    # -- artifacts ---------------------------------------------------------------------

    def _artifacts(self, ask: refs.Ask, lakes: Sequence[_Lake], trash: _Trash) -> list[_Finding]:
        """The lake_table artifacts, each list read once (`manage.FIND_LIMIT`, newest change
        first; DOCTOR_LIST_CUT when it is cut): archived ones whose trash is gone, active
        ones named after an alias no lake has."""
        limit = manage.FIND_LIMIT
        found: list[_Finding] = []
        listed: dict[str, list[Mapping[str, Any]]] = {}
        for status in ("active", "archived"):
            rows = ask("artifacts.find", type=refs.ARTIFACT_TYPE, status=status, limit=limit)
            listed[status] = rows["artifacts"]
            if len(listed[status]) >= limit:
                found.append(_Finding(_cut(status, limit), None))
        for row in listed["archived"]:
            found += self._dropped(row, lakes, trash)
        claimed: dict[str, str] = {}  # a new name, by the artifact that takes it
        for row in listed["active"]:  # newest first: the newest left behind takes the name
            found += self._alias_orphan(ask, row, lakes, claimed, trash)
        return found

    def _dropped(
        self, row: Mapping[str, Any], lakes: Sequence[_Lake], trash: _Trash
    ) -> list[_Finding]:
        """ARTIFACT_TRASH_GONE: an archived artifact a drop tagged, none of whose drops'
        trash items is left (two tags: its restore could not untag the first)."""
        tids = _tagged(row, manage.TRASH_TAG)
        if not tids or any(tid in trash for tid in tids):
            return []
        aid, what = str(row["id"]), f"{row['id']} ({row['name']})"
        message = (
            f"artifact {what} of a dropped table is archived, but its trash item "
            f"{', '.join(tids)} is gone"
        )
        hint = f"The table cannot come back: {REPAIR} removes the artifact."
        return [
            _Finding(
                Issue("ARTIFACT_TRASH_GONE", message, hint),
                _lakes_of(row, lakes),
                what,
                partial(self._artifact_op, "artifacts.remove", "removed", id=aid),
            )
        ]

    def _alias_orphan(
        self,
        ask: refs.Ask,
        row: Mapping[str, Any],
        lakes: Sequence[_Lake],
        claimed: dict[str, str],
        trash: _Trash,
    ) -> list[_Finding]:
        """ALIAS_ORPHAN: an active artifact named alias.table whose alias no lake has (after
        `storage mark --alias`). Its lake is the one its `lake-<id>` tag names; an older
        artifact has none, and its lake is the one that holds a table of its folder name:
        when two do, ALIAS_ORPHAN_AMBIGUOUS, never repaired. It is renamed only to a table
        that is there; with none, it is archived, unless its lake is in the trash."""
        name = str(row["name"])
        alias, _, folder = name.partition(".")
        if not folder or any(lake.alias == alias for lake in lakes):
            return []
        aid, what = str(row["id"]), f"{row['id']} ({name})"
        tagged = set(_tagged(row, refs.LAKE_TAG))
        own = [lake for lake in lakes if lake.lake_id in tagged] if tagged else lakes
        homes = [lake for lake in own if lake.holds(folder)]
        ids = frozenset(tagged) | {lake.lake_id for lake in homes}
        head = f"artifact {aid} is named {name}, but no lake has the alias {alias}"
        if len(homes) > 1:
            shown = ", ".join(lake.alias for lake in homes)
            hint = (
                "The doctor cannot tell which lake it is of, so it leaves it. Archive it "
                f"(debox artifacts set_status {aid} archived): its table's next write "
                "registers it under its name."
            )
            message = f"{head}, and lakes {shown} each hold a table {folder}"
            return [_Finding(Issue("ALIAS_ORPHAN_AMBIGUOUS", message, hint), ids)]
        archive = partial(
            self._artifact_op, "artifacts.set_status", "archived", id=aid, status="archived"
        )
        if not homes:
            away = None if own else next(filter(None, map(trash.lake, sorted(tagged))), None)
            if away is not None:  # its lake may come back, with the alias
                message = f"{head}, and its lake {away.scope} (scope id {away.lake_id}) is in "
                message += "the trash"
                return [_Finding(Issue("ALIAS_ORPHAN", message, _leaves(away.why())), ids)]
            if tagged and own:  # its lake is there, its table is not
                message = f"{head}, and its lake {own[0].alias} holds no table {folder}"
                hint = f"{REPAIR} archives it."
            elif tagged:
                message = f"{head}, and its lake (scope id {', '.join(sorted(tagged))}) is gone"
                hint = f"{_GONE_FOR_GOOD} {REPAIR} archives it."
            else:  # an older artifact names no lake: the doctor cannot tell where it was
                message = f"{head}, and no lake holds a table {folder}"
                hint = (
                    "If its lake is in the trash and you will restore it (debox storage "
                    f"trash_list), restore it first; otherwise {REPAIR} archives it."
                )
            return [_Finding(Issue("ALIAS_ORPHAN", message, hint), ids, what, archive)]
        new = f"{homes[0].alias}.{folder}"
        message = f"{head}: its table is {new}"
        if new in claimed:
            hint = f"{new} goes to {claimed[new]}, left behind later: {REPAIR} archives this one."
            fix = archive
        elif refs.artifact_id(ask, refs.TableRef(homes[0].alias, folder)) is not None:
            hint = f"{new} has an active artifact already: {REPAIR} archives this one."
            fix = archive
        else:
            claimed[new] = aid
            hint = f"{REPAIR} renames it to {new}."
            fix = partial(
                self._artifact_op, "artifacts.rename", f"renamed to {new}", id=aid, name=new
            )
        return [_Finding(Issue("ALIAS_ORPHAN", message, hint), ids, what, fix)]

    def _artifact_op(self, operation: str, done: str, **params: Any) -> str:
        """A repair through the artifacts module, as the owner (a failure raises)."""
        self.context.dispatch(operation, **params)
        return done


class InspectTables(DatasetHandler):
    """Open each table of a lake with deltalake, for dataset.doctor --deep.

    A table it cannot open is BAD_TABLE, named with the error's type only."""

    name = "dataset.inspect_tables"
    params_cls = InspectParams
    hidden = True
    history_keys = ("lake", "tables", "opened")

    @classmethod
    def plan(cls, params: InspectParams, planner: Planner) -> None:
        _lake_root(planner.ask, params.lake)  # the lake's read path, from the ticket

    def on_handle(self, request: Request) -> Outcome:
        lake, root = _lake_root(asker(self.context), request.params.lake)
        alias, scope = str(lake["alias"]), str(lake["name"])
        try:
            names = [name for name in refs.table_names(root) if refs.is_table_name(name)]
        except OSError as exc:  # this lake's folder cannot be listed: its finding, by type
            failed = _inspect_failed(_Lake(alias, scope, str(lake["id"]), root), type(exc).__name__)
            return Outcome(
                report={"lake": alias, "tables": 0, "opened": 0},
                warnings=(failed,),
                metrics={"tables": 0, "opened": 0},
            )
        bad = []
        for name in names:
            failed = delta_engine().unopened(root / name)
            if failed is not None:
                bad.append(_bad_table(alias, scope, name, failed))
        opened = len(names) - len(bad)
        return Outcome(
            report={"lake": alias, "tables": len(names), "opened": opened},
            warnings=tuple(bad),
            metrics={"tables": len(names), "opened": opened},
        )


def _lake(ask: refs.Ask, row: Mapping[str, Any]) -> _Lake:
    root = Path(ask("storage.path", scope=row["name"])["path"])
    return _Lake(str(row["alias"]), str(row["name"]), str(row["id"]), root)


def _lake_root(ask: refs.Ask, alias: str) -> tuple[Mapping[str, Any], Path]:
    """The lake `alias` (LAKE_NOT_FOUND otherwise) and its folder: the plan's and the
    runtime's same two questions."""
    lake = refs.find_lake(ask("storage.list", kind="lake")["scopes"], alias)
    return lake, Path(ask("storage.path", scope=lake["name"])["path"])


def _folder(lake: _Lake) -> tuple[list[str], list[_Finding]]:
    """The lake's tables (well-named folders that hold a Delta log), and what else is in
    its folder: STRAY_ENTRY, BAD_TABLE_NAME. A lake whose folder is missing, or cannot be
    read (listed, or looked into), holds nothing the doctor can tell: LAKE_FOLDER_MISSING,
    LAKE_UNREADABLE (by the error's type only)."""
    mine = frozenset({lake.lake_id})
    tables: list[str] = []
    found: list[_Finding] = []
    try:
        if not lake.root.is_dir():
            return [], [_Finding(_folder_missing(lake), mine)]
        for entry in sorted(lake.root.iterdir(), key=lambda entry: entry.name):
            # quoted: a name in the folder is whatever its maker typed (a newline, a space)
            name, where = entry.name, repr(f"{lake.scope}/{entry.name}")
            if name in _KNOWN:
                continue
            if (entry / refs.DELTA_LOG).is_dir():  # a table: its files are never listed
                if refs.is_table_name(name):
                    tables.append(name)
                else:
                    found.append(_Finding(_bad_name(where), mine))
            elif not _lock_left(entry):
                found.append(_Finding(_stray(where, lake.scope), mine))
    except OSError as exc:  # this lake's only: the doctor goes on with the others
        return [], [_Finding(_folder_unreadable(lake, type(exc).__name__), mine)]
    return tables, found


def _lock_left(entry: Path) -> bool:
    """A folder that holds only a table's write lock (and litter): what a write to a table
    removed by hand leaves when Windows kept the lock file open. Known, never stray. It
    stops at the first name that is neither."""
    if not entry.is_dir():
        return False
    lock = False
    for child in entry.iterdir():
        if child.name not in _LOCK_LEFT:
            return False
        lock = lock or child.name == refs.WRITE_LOCK
    return lock


def _targets(ask: refs.Ask, row: Stored, rules: Any, lake: _Lake) -> list[_Finding]:
    """CONTRACT_TARGET_GONE: a relationship rule of the contract names a table that is not
    there, so every write to the table is refused. The same lookup a write plans
    (`relationship_targets`), with its message and hint; never repaired. The rules are
    checked first, as a contract checks them when it is set: rules no write would store
    (or any other refusal but a missing table) are CONTRACT_UNREADABLE, on this row only."""
    table = f"{lake.alias}.{row.key.folder}"
    try:
        checked = core_rules.load_rules(rules)
        relationship_targets(ask, checked, own=table, contract_of=table)
    except DeboxError as exc:
        if exc.category is not ErrorCategory.NOT_FOUND:
            return [_unreadable(lake, row, exc.code)]
        issue = Issue("CONTRACT_TARGET_GONE", exc.message, exc.hint)
        return [_Finding(issue, frozenset({lake.lake_id}))]
    return []


def _unreadable(lake: _Lake, row: Stored, why: str) -> _Finding:
    """CONTRACT_UNREADABLE: the table's contract cannot be read (damaged), named by the
    error's code or type only (the rules can hold anything). Never repaired: every write to
    the table is refused until it is set again."""
    table = f"{lake.alias}.{row.key.folder}"
    issue = Issue(
        "CONTRACT_UNREADABLE", f"{table}'s contract cannot be read ({why})", unreadable_hint(table)
    )
    return _Finding(issue, frozenset({lake.lake_id}))


def _held(lakes: Sequence[_Lake], found: Sequence[_Finding], trash: _Trash) -> dict[str, str]:
    """The lakes whose findings are not repaired, by scope id, each with why: a folder that
    is missing (moved away, it may come back with its tables) or cannot be read (what is in
    it is not known), or a lake in the trash (its restore brings them back)."""
    alias = {lake.lake_id: lake.alias for lake in lakes}
    held = {
        lake_id: f"The folder of lake {alias[lake_id]} {_FOLDER_HELD[f.issue.code]}"
        for f in found
        if f.issue.code in _FOLDER_HELD
        for lake_id in f.lakes or ()
    }
    listed = set(alias)
    for lake_id in sorted({i for f in found if f.fix is not None for i in f.lakes or ()}):
        away = None if lake_id in listed else trash.lake(lake_id)
        if away is not None:
            held[lake_id] = away.why()
    return held


def _blocked(f: _Finding, held: Mapping[str, str]) -> _Finding:
    """The finding without its repair when it is of a lake `_held` holds: nothing of that
    lake is changed until it is back."""
    why = [held[i] for i in sorted(f.lakes or ()) if i in held]
    if f.fix is None or not why:
        return f
    return _Finding(Issue(f.issue.code, f.issue.message, _leaves(" ".join(why))), f.lakes, f.what)


def _leaves(why: str) -> str:
    return f"{why} Until then the repair leaves this."


def _within(scope: str, trashed: str) -> bool:
    """Whether trashing the scope `trashed` took the scope `scope` (itself or a parent)."""
    return bool(trashed) and (scope == trashed or scope.startswith(f"{trashed}/"))


def _label(row: Stored, lake: _Lake | None) -> str:
    """A catalog row's table as a finding names it: alias.table, or, when its lake is gone,
    the folder and the lake's scope id."""
    if lake is None:
        return f"{row.key.folder} (scope id {row.key.lake_id})"
    return f"{lake.alias}.{row.key.folder}"


def _repaired(f: _Finding) -> dict[str, str] | Issue:
    """What the repair did, or the finding again when it has none (a folder, a contract),
    or REPAIR_FAILED (its code or type only) when it failed."""
    if f.fix is None:
        return f.issue
    try:
        done = f.fix()
    except (DeboxError, sqlite3.Error) as exc:
        why = exc.code if isinstance(exc, DeboxError) else type(exc).__name__
        hint = exc.hint if isinstance(exc, DeboxError) and exc.hint else f.issue.hint
        return Issue("REPAIR_FAILED", f"{f.issue.code} of {f.what} was not repaired ({why})", hint)
    return {"code": f.issue.code, "what": f.what, "done": done}


def _tagged(row: Mapping[str, Any], prefix: str) -> list[str]:
    """The ids that follow `prefix` in an artifacts.find row's tags (given joined with ", ":
    a tag has no comma): the trash ids of `trash-<id>`, the lake ids of `lake-<id>`. A user's
    tag of that shape with no id after the dash (`trash-later`) is not debox's."""
    tags = str(row.get("tags") or "").split(", ")
    ids = (tag.removeprefix(prefix) for tag in tags if tag.startswith(prefix))
    return [i for i in ids if is_id(i)]


def _lakes_of(row: Mapping[str, Any], lakes: Sequence[_Lake]) -> frozenset[str]:
    """The lake an artifact is of: its `lake-<id>` tag, else its name's alias, if a lake
    has it (none: a run that names a lake leaves it out)."""
    tagged = _tagged(row, refs.LAKE_TAG)
    if tagged:
        return frozenset(tagged)
    alias = str(row["name"]).partition(".")[0]
    return frozenset(lake.lake_id for lake in lakes if lake.alias == alias)


def _stray(where: str, scope: str) -> Issue:
    return Issue(
        "STRAY_ENTRY",
        f"{where} is not a Delta table: a lake holds only tables",
        f"Move it out of the lake's folder by hand (debox storage show {scope} shows where "
        "the folder is): debox never removes what it did not write.",
    )


def _folder_unreadable(lake: _Lake, why: str) -> Issue:
    return Issue(
        "LAKE_UNREADABLE",
        f"the folder of lake {lake.alias} ({lake.scope}) cannot be read ({why})",
        f"Check that debox can list the lake's folder and what is in it (debox storage show "
        f"{lake.scope} shows where): its permissions, or a disk that is not there. Until then "
        "the doctor repairs none of its notes, contracts or artifacts.",
    )


def _folder_missing(lake: _Lake) -> Issue:
    return Issue(
        "LAKE_FOLDER_MISSING",
        f"the folder of lake {lake.alias} ({lake.scope}) is missing",
        f"Put it back where it was (debox storage show {lake.scope} shows where), or, if the "
        f"lake is gone for good, trash it: debox storage trash {lake.scope}. Until then the "
        "doctor repairs none of its notes, contracts or artifacts.",
    )


def _bad_name(where: str) -> Issue:
    return Issue(
        "BAD_TABLE_NAME",
        f"{where} holds a Delta table, but its name is no table name",
        "Rename the folder by hand to 1-100 characters of a-z, 0-9, '_' or '-', starting "
        "with a letter or digit (and not a name Windows reserves): a table is named "
        "alias.table.",
    )


def _bad_table(alias: str, scope: str, name: str, failed: str) -> Issue:
    return Issue(
        "BAD_TABLE",
        f"{alias}.{name} cannot be opened ({failed})",
        f"Its Delta log or files in {scope}/{name} are damaged: put the folder back from a "
        f"backup, or drop the table to the trash: debox dataset drop {alias}.{name}",
    )


def _no_runtime(res: DispatchResult) -> bool:
    """Whether a failed inspect never ran its worker, as every lake's would fail: the runtime
    could not be made ready (planning, creating or installing it failed, so the result
    names no runtime) or no worker could start in it."""
    return "runtime" not in res.executor_keys or res.errors[0].code in _NO_WORKER


def _skipped(lakes: Sequence[_Lake], error: Issue) -> Issue:
    """The lakes whose tables were not opened, with the failed call's code and hint (the
    dispatcher gives every failed call an error)."""
    shown = ", ".join(lake.alias for lake in lakes)
    hint = error.hint or "The runtime call failed."
    return Issue(
        "INSPECT_SKIPPED",
        f"the tables of lake(s) {shown} were not opened ({error.code})",
        f"{hint} The other checks ran; once it is fixed, run: debox dataset doctor --deep",
    )


def _inspect_failed(lake: _Lake, why: str, hint: str | None = None) -> Issue:
    """One lake's tables not opened, by the error's code or type only; the other lakes'
    were."""
    first = hint or (
        f"Check that debox can read the lake's folder (debox storage show {lake.scope} shows "
        "where)."
    )
    return Issue(
        "INSPECT_FAILED",
        f"the tables of lake {lake.alias} were not opened ({why})",
        f"{first} Then run: debox dataset doctor --deep --lake {lake.alias}",
    )


def _cut(status: str, limit: int) -> Issue:
    return Issue(
        "DOCTOR_LIST_CUT",
        f"only the {limit} newest {status} lake_table artifacts were checked",
        "Older ones were not. Archive or remove the ones you no longer need (debox artifacts "
        f"find --type lake_table --status {status}), then run the doctor again.",
    )


HANDLERS = (Doctor, InspectTables)
