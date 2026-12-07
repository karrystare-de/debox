"""The runtimes catalog (`catalogs/runtimes.sqlite`): one row per runtime, what it was made
for and what it holds. The runtime's folder and its `runtime.toml` belong to storage; this
row is the module's own record of it, kept in step after every environment operation."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from typing import Any, Literal

from debox.core.catalog import Catalog

RuntimeStatus = Literal["building", "ready", "broken", "expired"]
MadeBy = Literal["auto", "manual", "pipeline"]

MIGRATIONS = (
    """
    CREATE TABLE runtimes (
        name TEXT PRIMARY KEY,
        scope TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK (status IN ('building', 'ready', 'broken', 'expired')),
        made_by TEXT NOT NULL CHECK (made_by IN ('auto', 'manual', 'pipeline')),
        made_for TEXT,
        features TEXT NOT NULL DEFAULT '[]',
        packages TEXT NOT NULL DEFAULT '[]',
        debox_version TEXT NOT NULL,
        built_at TEXT,
        expires_at TEXT,
        created_at TEXT NOT NULL,
        last_used_at TEXT,
        last_error_code TEXT
    )
    """,
)

_LISTS = ("features", "packages")  # stored as JSON lists


@dataclass(frozen=True, kw_only=True)
class RuntimeRow:
    name: str
    scope: str
    status: RuntimeStatus
    made_by: MadeBy
    made_for: str | None = None  # pipeline:<name> for a pipeline's runtime
    features: tuple[str, ...] = ()
    packages: tuple[str, ...] = ()
    debox_version: str
    built_at: str | None = None
    expires_at: str | None = None
    created_at: str
    last_used_at: str | None = None
    last_error_code: str | None = None

    @classmethod
    def from_db(cls, row: dict[str, Any]) -> RuntimeRow:
        lists = {k: tuple(json.loads(row[k] or "[]")) for k in _LISTS}
        return cls(**{**row, **lists})

    def to_dict(self) -> dict[str, Any]:
        """Plain values for a report (lists, not tuples)."""
        return {k: list(v) if k in _LISTS else v for k, v in asdict(self).items()}


def _db_value(key: str, value: Any) -> Any:
    return json.dumps(list(value)) if key in _LISTS else value


class RuntimeCatalog(Catalog):
    NAME = "runtimes"
    MIGRATIONS = MIGRATIONS

    def get(self, name: str) -> RuntimeRow | None:
        row = self.one("SELECT * FROM runtimes WHERE name = ?", (name,))
        return RuntimeRow.from_db(row) if row else None

    def all(self) -> list[RuntimeRow]:
        return [RuntimeRow.from_db(r) for r in self.rows("SELECT * FROM runtimes ORDER BY name")]

    def add(self, row: RuntimeRow) -> None:
        names = [f.name for f in fields(RuntimeRow)]
        self.execute(
            f"INSERT INTO runtimes ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            [_db_value(n, getattr(row, n)) for n in names],
        )

    def mark_expired(self, name: str, expires_at: str) -> None:
        """Mark ready runtime `name` expired, if its expiry is still `expires_at` (the one the
        caller saw): one being changed, or rebuilt meanwhile, keeps its status."""
        self.execute(
            "UPDATE runtimes SET status = 'expired'"
            " WHERE name = ? AND status = 'ready' AND expires_at = ?",
            (name, expires_at),
        )

    def delete(self, name: str) -> None:
        """Forget runtime `name` (runtimes remove, once its scope and artifact are gone)."""
        self.execute("DELETE FROM runtimes WHERE name = ?", (name,))

    def update(self, name: str, **changes: Any) -> None:
        """Set `changes` (column -> value) on runtime `name`."""
        known = {f.name for f in fields(RuntimeRow)} - {"name"}
        unknown = set(changes) - known
        if unknown:  # a bug in this module, never user input
            raise ValueError(f"no runtimes column {sorted(unknown)[0]!r}")
        sets = ", ".join(f"{k} = ?" for k in changes)
        self.execute(
            f"UPDATE runtimes SET {sets} WHERE name = ?",
            [*(_db_value(k, v) for k, v in changes.items()), name],
        )
