"""``state/registry.sqlite``: one SQLite file shared by the registry areas.

Migrations are appended in the order tasks land (lookups first). Never edit a shipped
migration; add a new one.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from debox.state.inventory import PRIMARY, REBUILDABLE, StateItem
from debox.state.sqlite import open_db

REGISTRY_FILE = "state/registry.sqlite"

STATE_ITEMS = (
    StateItem(REGISTRY_FILE, PRIMARY, "file", "lookups, and later runs and datasets"),
    StateItem(REGISTRY_FILE + "-wal", REBUILDABLE, "file", "SQLite journal of the registry"),
    StateItem(REGISTRY_FILE + "-shm", REBUILDABLE, "file", "SQLite journal of the registry"),
)

MIGRATIONS = (
    # 1: lookups (task 2.6). The FTS table stores its own content so rows can be deleted.
    """
    CREATE TABLE lookups (namespace TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,
      tags_json TEXT NOT NULL DEFAULT '[]', description TEXT, updated_at TEXT NOT NULL,
      PRIMARY KEY (namespace, key));
    CREATE TABLE lookup_history (namespace TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT,
      changed_at TEXT NOT NULL, op TEXT NOT NULL);
    CREATE INDEX lookup_history_key ON lookup_history (namespace, key, changed_at);
    CREATE VIRTUAL TABLE lookups_fts USING fts5(namespace, key, description, tags, value);
    """,
)


def open_registry(home: Path) -> sqlite3.Connection:
    return open_db(home / REGISTRY_FILE, MIGRATIONS)
