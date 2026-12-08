"""The vault catalog (`catalogs/vault.sqlite`): one row per connection profile, never a secret.

A name is unique among active profiles only: an archived profile keeps its row (its secret
entry, keyed by its id, is deleted), and the name can be added again as a new profile with a
new id.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from typing import Any

from debox.core.catalog import Catalog
from debox.core.config import Classification

MIGRATIONS = (
    """
    CREATE TABLE profiles (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        platform TEXT NOT NULL,
        environment TEXT,
        settings TEXT NOT NULL DEFAULT '{}',
        connector TEXT NOT NULL DEFAULT '{}',
        classification TEXT NOT NULL
            CHECK (classification IN ('public', 'internal', 'confidential', 'restricted')),
        has_secret INTEGER NOT NULL DEFAULT 0 CHECK (has_secret IN (0, 1)),
        artifact_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        archived_at TEXT
    );
    CREATE UNIQUE INDEX profiles_active_name ON profiles (name) WHERE archived_at IS NULL
    """,
)

_JSON = ("settings", "connector")  # stored as JSON objects


@dataclass(frozen=True, kw_only=True)
class ProfileRow:
    id: str
    name: str
    platform: str
    environment: str | None = None  # the tag: the one session environment it resolves in
    settings: dict[str, Any]
    connector: dict[str, Any]
    classification: Classification
    has_secret: bool = False
    artifact_id: str | None = None
    created_at: str
    updated_at: str
    archived_at: str | None = None

    @classmethod
    def from_db(cls, row: dict[str, Any]) -> ProfileRow:
        decoded = {k: json.loads(row[k]) for k in _JSON}
        return cls(**{**row, **decoded, "has_secret": bool(row["has_secret"])})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _db_value(key: str, value: Any) -> Any:
    if key in _JSON:
        return json.dumps(value, sort_keys=True)
    return int(value) if key == "has_secret" else value


class VaultCatalog(Catalog):
    NAME = "vault"
    MIGRATIONS = MIGRATIONS

    def active(self, name: str) -> ProfileRow | None:
        row = self.one("SELECT * FROM profiles WHERE name = ? AND archived_at IS NULL", (name,))
        return ProfileRow.from_db(row) if row else None

    def archived(self, name: str) -> ProfileRow | None:
        """The newest archived profile named `name`."""
        row = self.one(
            "SELECT * FROM profiles WHERE name = ? AND archived_at IS NOT NULL"
            " ORDER BY archived_at DESC, id DESC LIMIT 1",
            (name,),
        )
        return ProfileRow.from_db(row) if row else None

    def all(self, tag: str | None = None) -> list[ProfileRow]:
        """Active profiles by name; with `tag`, only those tagged so."""
        rows = self.rows(
            "SELECT * FROM profiles WHERE archived_at IS NULL"
            " AND (? IS NULL OR environment = ?) ORDER BY name",
            (tag, tag),
        )
        return [ProfileRow.from_db(r) for r in rows]

    def names(self) -> list[str]:
        return [r.name for r in self.all()]

    def add(self, row: ProfileRow) -> None:
        names = [f.name for f in fields(ProfileRow)]
        self.execute(
            f"INSERT INTO profiles ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            [_db_value(n, getattr(row, n)) for n in names],
        )

    def update(self, profile_id: str, **changes: Any) -> None:
        """Set `changes` (column -> value) on profile `profile_id`."""
        known = {f.name for f in fields(ProfileRow)} - {"id"}
        unknown = set(changes) - known
        if unknown:  # a bug in this module, never user input
            raise ValueError(f"no profiles column {sorted(unknown)[0]!r}")
        sets = ", ".join(f"{k} = ?" for k in changes)
        self.execute(
            f"UPDATE profiles SET {sets} WHERE id = ?",
            [*(_db_value(k, v) for k, v in changes.items()), profile_id],
        )

    def delete(self, profile_id: str) -> None:
        """Forget a profile (a failed `vault.add` undoing its row)."""
        self.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
