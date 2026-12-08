"""The dataset catalog: a lake table's note and contract, kept in main (light: no driver).

One row per table, keyed by its lake's scope id and its folder name (`Key`): an alias change
(`storage mark --alias`) or a scope rename keeps both, and a new lake that takes an old alias
starts with none. A dropped table's row is marked with its trash id: hidden from writes,
`check` and `show` until `dataset.restore` clears the mark. A row with neither a note nor a
contract is removed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, NamedTuple

from debox.core import rules as core_rules
from debox.core.catalog import Catalog
from debox.core.errors import DeboxError, ErrorCategory
from debox_dataset.refs import Located

MIGRATIONS = (
    """
    CREATE TABLE entries (
        lake_id TEXT NOT NULL,
        folder TEXT NOT NULL,
        note TEXT,
        rules_json TEXT,
        updated_at TEXT NOT NULL,
        trash_id TEXT,
        PRIMARY KEY (lake_id, folder)
    );
    CREATE INDEX entries_trash ON entries (trash_id) WHERE trash_id IS NOT NULL
    """,
)


class Key(NamedTuple):
    """A table's place: its lake's scope id and its folder in the lake."""

    lake_id: str
    folder: str


def key_of(found: Located) -> Key:
    return Key(found.lake_id, found.ref.table)


@dataclass(frozen=True)
class Entry:
    """A table's live entry: its note and its contract's rules (None when it has none, or
    when its contract cannot be read: then `unreadable` says why, by the error's type or
    code only)."""

    note: str | None
    rules: list[dict[str, Any]] | None
    updated_at: str
    unreadable: str | None = None


@dataclass(frozen=True)
class Stored:
    """A row as it is stored: the table's key, its note and rules (None when its rules
    cannot be read: damaged), and the trash id that hides a dropped table's (None while the
    table is live). What dataset.doctor reads."""

    key: Key
    entry: Entry | None
    trash_id: str | None
    unreadable: str | None = None  # the type or code of the error its rules gave, if damaged


@dataclass(frozen=True)
class Change:
    """What a change found: the table's entry before it, and the trash id of a dropped
    table's entry it replaced (a restore of that table then brings back neither)."""

    old: Entry | None
    replaced_dropped: str | None


class DatasetCatalog(Catalog):
    NAME = "dataset"
    MIGRATIONS = MIGRATIONS

    def entry(self, key: Key, table: str) -> Entry | None:
        """The table's entry, unless it has none or it is a dropped table's (marked). A
        contract that cannot be read is CONTRACT_UNREADABLE (`table`, alias.table, names it):
        a write never goes on without its contract."""
        found = self.shown(key)
        if found is not None and found.unreadable is not None:
            raise contract_unreadable(table)
        return found

    def shown(self, key: Key) -> Entry | None:
        """The table's entry as `show` reports it: a contract that cannot be read is
        `unreadable`, with no rules, and the note is still there."""
        row = self._live(key)
        return None if row is None else _read(row)

    def _live(self, key: Key) -> dict[str, Any] | None:
        return self.one(
            "SELECT note, rules_json, updated_at FROM entries "
            "WHERE lake_id = ? AND folder = ? AND trash_id IS NULL",
            key,
        )

    def entries(self) -> list[Stored]:
        """Every row, live and dropped, by lake and folder; a row whose rules cannot be
        read is still listed, with no entry (the doctor's CONTRACT_UNREADABLE). One SELECT:
        a consistent read that takes no write lock (a transaction here would)."""
        stored = []
        for r in self.rows("SELECT * FROM entries ORDER BY lake_id, folder"):
            key, entry = Key(r["lake_id"], r["folder"]), _read(r)
            if entry.unreadable is not None:
                stored.append(Stored(key, None, r["trash_id"], entry.unreadable))
            else:
                stored.append(Stored(key, entry, r["trash_id"]))
        return stored

    def remove(self, key: Key, trash_id: str | None) -> bool:
        """Remove the table's row if it is still as it was read: live (`trash_id` None) or
        hidden by that trash id. Whether it was there to remove."""
        found = "SELECT 1 FROM entries WHERE lake_id = ? AND folder = ? AND trash_id IS ?"
        with self.transaction():
            if self.one(found, (*key, trash_id)) is None:
                return False
            self.execute(
                "DELETE FROM entries WHERE lake_id = ? AND folder = ? AND trash_id IS ?",
                (*key, trash_id),
            )
        return True

    def set_note(self, key: Key, note: str | None, now: str) -> Change:
        """Set (None: clear) the table's note; its contract stays as it is stored, unread (a
        damaged one too: a note never touches it)."""
        with self.transaction():
            row = self._live(key)
            old = None if row is None else _replaced(row)
            rules_json = None if row is None else row["rules_json"]
            return Change(old, self._put(key, note, rules_json, now))

    def set_rules(self, key: Key, rules: list[dict[str, Any]] | None, now: str) -> Change:
        """Replace (None: remove) the table's contract; its note stays. Damaged rules are
        replaced too (that is how they are put right): the old entry then has no rules to
        show, but `[]`, a contract all the same."""
        with self.transaction():
            row = self._live(key)
            old = None if row is None else _replaced(row)
            rules_json = None if rules is None else json.dumps(rules)
            return Change(old, self._put(key, None if old is None else old.note, rules_json, now))

    def _put(self, key: Key, note: str | None, rules_json: str | None, now: str) -> str | None:
        """Write the table's live entry (none when it would be empty). The key holds one row:
        a dropped table's marked one is replaced, so a new table of the name never inherits
        its note or contract; its trash id is returned, for the caller to say so."""
        if note is None and rules_json is None:
            self.execute(
                "DELETE FROM entries WHERE lake_id = ? AND folder = ? AND trash_id IS NULL", key
            )
            return None
        dropped = self.one(
            "SELECT trash_id FROM entries "
            "WHERE lake_id = ? AND folder = ? AND trash_id IS NOT NULL",
            key,
        )
        self.execute(
            "INSERT OR REPLACE INTO entries "
            "(lake_id, folder, note, rules_json, updated_at, trash_id) "
            "VALUES (?, ?, ?, ?, ?, NULL)",
            (*key, note, rules_json, now),
        )
        return None if dropped is None else str(dropped["trash_id"])

    def mark(self, key: Key, trash_id: str) -> None:
        """Hide the dropped table's entry, tied to its trash item."""
        self.execute(
            "UPDATE entries SET trash_id = ? WHERE lake_id = ? AND folder = ? AND trash_id IS NULL",
            (trash_id, *key),
        )

    def unmark(self, trash_id: str) -> None:
        """Bring back the entry the drop with this trash id hid."""
        self.execute("UPDATE entries SET trash_id = NULL WHERE trash_id = ?", (trash_id,))


def contract_unreadable(table: str) -> DeboxError:
    """CONTRACT_UNREADABLE: the table's contract is stored, but damaged. Every write to the
    table, and a check of its contract, is refused until it is set again or cleared. Nothing
    of the stored text is said: it can hold anything."""
    return DeboxError(
        ErrorCategory.CONFLICT,
        "CONTRACT_UNREADABLE",
        f"{table}'s contract cannot be read",
        unreadable_hint(table),
    )


def unreadable_hint(table: str) -> str:
    """How a damaged contract is put right: what the refusal, `show` and the doctor say."""
    return (
        f"Set it again: debox dataset contract {table} --rules-scope SCOPE --rules-file FILE, "
        f"or remove it: debox dataset contract {table} --clear."
    )


def _replaced(row: dict[str, Any]) -> Entry:
    """The entry a change replaces: damaged rules have none to show, but `[]`, a contract all
    the same (what replaces them needs only the note)."""
    entry = _read(row)
    return entry if entry.unreadable is None else Entry(entry.note, [], entry.updated_at)


def _read(row: dict[str, Any]) -> Entry:
    """The row's entry. Stored rules must be what a contract stores (`load_rules`): any other
    text (not JSON, `null`, rules no contract keeps) is `unreadable`, never no contract."""
    if row["rules_json"] is None:
        return Entry(row["note"], None, row["updated_at"])
    try:
        rules = json.loads(row["rules_json"])
        core_rules.load_rules(rules)
    except ValueError as exc:  # not JSON
        why = type(exc).__name__
    except DeboxError as exc:  # rules no contract stores
        why = exc.code
    else:
        return Entry(row["note"], rules, row["updated_at"])
    return Entry(row["note"], None, row["updated_at"], why)
