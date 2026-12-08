"""Lake tables by name: `alias.table`, or `alias.table@N` for version N (light: no driver).

A lake is a storage scope of kind `lake`; its alias names it. Each folder in the lake that
holds a `_delta_log` is a table. The handlers find a table with the same calls in main (while
planning, `planner.ask`) and in the runtime (`context.dispatch`, answered from the ticket), so
`locate` takes either as `ask`.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.names import is_reserved

ARTIFACT_TYPE = "lake_table"
DELTA_LOG = "_delta_log"
# A table with a contract takes one write at a time: the writer holds an OS lock on this file
# in the table's folder from the schema check to the commit (types/delta/tables.write_lock).
# Delta never reads it, and the doctor knows it: on Windows a lock file someone had open when
# it was released can stay.
WRITE_LOCK = "_debox_write.lock"
# a table is a folder name, and SQL views use it: the lake alias rule (storage's ALIAS)
TABLE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
MAX_VERSION = 2**63 - 1  # a Delta version is a signed 64-bit integer
_LIST_LAKES = "debox storage list --kind lake"

# `planner.ask` in main, or a runtime's child dispatch returning the report
Ask = Callable[..., Mapping[str, Any]]


@dataclass(frozen=True)
class TableRef:
    alias: str
    table: str
    version: int | None = None  # None: the latest

    @property
    def name(self) -> str:
        """`alias.table`, without a version: the artifact's name and the report's `table`."""
        return f"{self.alias}.{self.table}"


@dataclass(frozen=True)
class Located:
    """Where a table is: its lake's scope and effective level, the table's folder, and the
    lake's scope id. `(lake_id, path.name)` keys the table's note and contract: an alias
    change or a scope rename keeps both."""

    ref: TableRef
    scope: str
    level: Classification
    path: Path
    lake_id: str

    @property
    def lake_root(self) -> Path:
        return self.path.parent


@dataclass(frozen=True)
class Lake:
    """An active lake an SQL query can see: its alias (the views' schema), scope, effective
    level, folder and scope id."""

    alias: str
    scope: str
    level: Classification
    root: Path
    lake_id: str


def visible_lakes(ask: Ask) -> list[Lake]:
    """Every lake but the archived ones: one `storage.list(kind="lake")` and one read
    `storage.path` per lake. The plan and the runtime make the same calls."""
    rows = ask("storage.list", kind="lake")["scopes"]
    return [
        Lake(
            alias=str(row["alias"]),
            scope=str(row["name"]),
            level=row["level"],
            root=Path(ask("storage.path", scope=row["name"])["path"]),
            lake_id=str(row["id"]),
        )
        for row in rows
        if row.get("status") != "archived"
    ]


def parse_table(text: str) -> TableRef:
    """`alias.table` or `alias.table@N`; INVALID_NAME or TABLE_VERSION_INVALID otherwise."""
    name, at, version = text.partition("@")
    alias, dot, table = name.partition(".")
    if not (alias and dot and table):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"{text!r} is not a lake table",
            "Name a table as alias.table, e.g. sales.orders: the lake's alias, a dot, the "
            f"table. See the lakes and their aliases with: {_LIST_LAKES}",
        )
    if not is_table_name(table):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"{table!r} is not a table name",
            "Table names are 1-100 characters of a-z, 0-9, '_' or '-', start with a letter "
            "or digit, and are not a name Windows reserves (con, nul, com1, ...).",
        )
    if not at:
        return TableRef(alias, table)
    hint = (
        f"Name a version as {alias}.{table}@3, or leave out @ for the latest. See the "
        f"versions with: debox dataset history {alias}.{table}"
    )
    if not (version.isascii() and version.isdigit()):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "TABLE_VERSION_INVALID",
            f"the version after @ in {text!r} is not a whole number",
            hint,
        )
    digits = version.lstrip("0") or "0"  # int() refuses a string of over 4300 digits
    if len(digits) > len(str(MAX_VERSION)) or int(digits) > MAX_VERSION:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "TABLE_VERSION_INVALID",
            f"the version after @ in {alias}.{table} is above {MAX_VERSION}, the largest a "
            "Delta table can have",
            hint,
        )
    return TableRef(alias, table, int(digits))


def is_table_name(name: str) -> bool:
    """Whether `name` may name a table: `TABLE_NAME`, and not a name Windows reserves."""
    return bool(TABLE_NAME.match(name)) and not is_reserved(name)


def no_version(ref: TableRef, why: str) -> None:
    """Refuse `@N` where it means nothing (a write makes the next version itself)."""
    if ref.version is not None:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "TABLE_VERSION_INVALID",
            f"{ref.name}@{ref.version}: {why}",
            f"Name the table as {ref.name}: leave out @{ref.version}.",
        )


def find_lake(rows: Sequence[Mapping[str, Any]], alias: str) -> Mapping[str, Any]:
    """The lake whose alias is `alias`, from `storage.list(kind="lake")`'s rows."""
    for row in rows:
        if row.get("alias") == alias:
            return row
    aliases = sorted(str(row["alias"]) for row in rows if row.get("alias"))
    near = difflib.get_close_matches(alias, aliases, n=1)
    if aliases:
        where = f"See the lakes and their aliases with: {_LIST_LAKES}"
    else:
        where = "This tenant has no lake yet; make one with: debox storage create NAME --kind lake"
    raise DeboxError(
        ErrorCategory.NOT_FOUND,
        "LAKE_NOT_FOUND",
        f"no lake has the alias {alias!r}",
        (f"Did you mean `{near[0]}`? " if near else "") + where,
    )


def table_names(lake_root: Path) -> list[str]:
    """The lake's tables: its folders that hold a Delta log."""
    if not lake_root.is_dir():
        return []
    return sorted(p.name for p in lake_root.iterdir() if (p / DELTA_LOG).is_dir())


def table_not_found(ref: TableRef, lake_root: Path) -> DeboxError:
    """TABLE_NOT_FOUND, with the closest table names in the lake."""
    names = table_names(lake_root)
    near = difflib.get_close_matches(ref.table, names, n=1)
    if names:
        shown = ", ".join(names[:10]) + (", ..." if len(names) > 10 else "")
        where = f"Lake {ref.alias!r} holds: {shown}."
    else:
        where = f"Lake {ref.alias!r} has no tables yet: dataset.write makes one."
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "TABLE_NOT_FOUND",
        f"lake {ref.alias!r} has no table {ref.table!r}",
        (f"Did you mean `{ref.alias}.{near[0]}`? " if near else "") + where,
    )


def locate(ask: Ask, ref: TableRef, *, write: bool = False) -> Located:
    """Find the table's lake (storage.list: its scope and id), its level (storage.show) and
    its folder (storage.path; `write`: the owner's write path)."""
    lake = find_lake(ask("storage.list", kind="lake")["scopes"], ref.alias)
    scope = str(lake["name"])
    level = ask("storage.show", scope=scope)["level"]
    path = ask("storage.path", scope=scope, relative=ref.table, write=write)["path"]
    return Located(ref, scope, level, Path(path), str(lake["id"]))


def require_table(found: Located) -> None:
    """TABLE_NOT_FOUND unless the folder holds a Delta table (checked while planning, so
    a wrong name fails before a runtime starts)."""
    if not (found.path / DELTA_LOG).is_dir():
        raise table_not_found(found.ref, found.lake_root)


LAKE_TAG = "lake-"  # with the lake's scope id: what lake_tag gives


def lake_tag(lake_id: str) -> str:
    """The tag a table's artifact gets when it is registered: its lake's scope id, which an
    alias change keeps (the name, alias.table, it does not), so dataset.doctor can tell
    which lake an artifact left behind by `storage mark --alias` is of. One word, well
    within the 50 characters a tag may have."""
    return f"{LAKE_TAG}{lake_id}"


def artifact_id(ask: Ask, ref: TableRef) -> str | None:
    """The table's active `lake_table` artifact; None for a new table. `exact`: a plain
    `find` matches part of a name and keeps the newest 100, so newer names that contain
    this one could hide it. (`artifacts.get` would fail for a new table, and a failed ask
    is no answer the runtime could get again.)"""
    found = ask("artifacts.find", type=ARTIFACT_TYPE, name=ref.name, exact=True)["artifacts"]
    return next((str(a["id"]) for a in found if a["name"] == ref.name), None)  # a guard
