from __future__ import annotations

from debox.core.catalog import Catalog

# Scope names are `/`-separated paths relative to the tenant's files/ folder.
MIGRATIONS = (
    """
    CREATE TABLE scopes (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL CHECK (kind IN ('folder', 'project', 'lake', 'module')),
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'archived')),
        alias TEXT UNIQUE,
        classification TEXT
            CHECK (classification IN ('public', 'internal', 'confidential', 'restricted')),
        purpose TEXT,
        owner TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE trash (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        relative_path TEXT,
        kind TEXT NOT NULL,
        lake_table INTEGER NOT NULL DEFAULT 0,
        deleted_at TEXT NOT NULL
    );
    CREATE TABLE project_state (
        scope TEXT PRIMARY KEY REFERENCES scopes (name) ON UPDATE CASCADE ON DELETE CASCADE,
        scaffold_commit TEXT,
        approved_secrets TEXT NOT NULL DEFAULT '{}',
        last_snapshot TEXT
    )
    """,
    # Trash: its size for gc, the effective classification it had (restore checks it), and
    # the scope rows a whole-scope trash removed (JSON) so restore can re-create them.
    # Items live in temp/trash/<id>/data.
    """
    ALTER TABLE trash ADD COLUMN bytes INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE trash ADD COLUMN level TEXT;
    ALTER TABLE trash ADD COLUMN snapshot TEXT
    """,
)


class StorageCatalog(Catalog):
    NAME = "storage"
    MIGRATIONS = MIGRATIONS
