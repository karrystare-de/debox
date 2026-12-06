"""The artifact registry: one row per thing debox made, and typed links between them."""

from __future__ import annotations

from debox.core.catalog import Catalog

# Names are unique per type among *active* artifacts only: a trashed (archived) scope keeps
# its name while a new scope of the same name is made.
MIGRATIONS = (
    """
    CREATE TABLE artifacts (
        id TEXT PRIMARY KEY,
        type TEXT NOT NULL,
        module TEXT NOT NULL,
        name TEXT NOT NULL,
        workspace TEXT NOT NULL DEFAULT 'main',
        description TEXT,
        tags TEXT NOT NULL DEFAULT '[]',
        classification TEXT
            CHECK (classification IN ('public', 'internal', 'confidential', 'restricted')),
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'archived', 'superseded')),
        superseded_by TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX artifacts_active_name ON artifacts (type, name) WHERE status = 'active';
    CREATE TABLE links (
        id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        type TEXT NOT NULL,
        target TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (source_id, type, target)
    );
    CREATE INDEX links_target ON links (target)
    """,
)


class ArtifactCatalog(Catalog):
    NAME = "artifacts"
    MIGRATIONS = MIGRATIONS
