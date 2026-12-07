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
    # The runtime, store and temp kinds. SQLite cannot widen a CHECK, so scopes (and
    # project_state, which points at it) are rebuilt. `made_for` (the module a temp scope
    # serves) and `session_id` (the session that made it) are for temp scopes.
    """
    CREATE TABLE scopes_new (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL CHECK (
            kind IN ('folder', 'project', 'lake', 'module', 'runtime', 'store', 'temp')
        ),
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'archived')),
        alias TEXT UNIQUE,
        classification TEXT
            CHECK (classification IN ('public', 'internal', 'confidential', 'restricted')),
        purpose TEXT,
        owner TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        made_for TEXT,
        session_id TEXT
    );
    INSERT INTO scopes_new (id, name, kind, status, alias, classification, purpose, owner,
                            created_at, updated_at)
        SELECT id, name, kind, status, alias, classification, purpose, owner,
               created_at, updated_at FROM scopes;
    CREATE TABLE project_state_new (
        scope TEXT PRIMARY KEY REFERENCES scopes_new (name)
            ON UPDATE CASCADE ON DELETE CASCADE,
        scaffold_commit TEXT,
        approved_secrets TEXT NOT NULL DEFAULT '{}',
        last_snapshot TEXT
    );
    INSERT INTO project_state_new SELECT scope, scaffold_commit, approved_secrets, last_snapshot
        FROM project_state;
    DROP TABLE project_state;
    DROP TABLE scopes;
    ALTER TABLE scopes_new RENAME TO scopes;
    ALTER TABLE project_state_new RENAME TO project_state
    """,
    # When a temp scope's folder last failed to go (a file still open on Windows): the row
    # stays for the next sweep, and storage.doctor lists it.
    """
    ALTER TABLE scopes ADD COLUMN discard_failed TEXT
    """,
    # Why it failed (TEMP_BUSY, TEMP_ACCESS_DENIED, TEMP_BAD_NAME, ...): the doctor's fix.
    """
    ALTER TABLE scopes ADD COLUMN discard_problem TEXT
    """,
)


class StorageCatalog(Catalog):
    NAME = "storage"
    MIGRATIONS = MIGRATIONS
