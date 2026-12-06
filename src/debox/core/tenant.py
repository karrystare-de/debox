"""Tenant context, resolution and the tenant-name rule. Imports nothing outside core."""

from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from debox.core.catalog import Catalog
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.names import is_reserved

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
NAME_RULE = "^[a-z0-9][a-z0-9_-]{0,99}$"

TENANT_MIGRATIONS: tuple[str, ...] = (
    """CREATE TABLE tenants (
        name TEXT PRIMARY KEY,
        display_name TEXT,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
        created_at TEXT NOT NULL,
        archived_at TEXT
    )""",
)


HINT_ENV = " (or set DEBOX_TENANT=NAME)"


def debox_home() -> Path:
    return Path(os.environ.get("DEBOX_HOME") or Path.home() / ".debox")


def check_name(name: str, what: str = "tenant") -> str:
    reserved = isinstance(name, str) and is_reserved(name)
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or reserved:
        slug = re.sub(r"[^a-z0-9_-]", "", re.sub(r"\s+", "-", str(name).strip().lower()))
        slug = slug.lstrip("_-")[:100]
        if is_reserved(slug):
            slug += "-1"
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"{what} name {name!r} is not allowed",
            f"names match {NAME_RULE}" + (f"; try {slug!r}" if slug else ""),
        )
    return name


@dataclass(frozen=True)
class TenantContext:
    name: str
    root: Path
    environment: str | None
    archived: bool

    def catalog_path(self, module: str) -> Path:
        return self.root / "catalogs" / f"{module}.sqlite"

    @property
    def files_root(self) -> Path:
        return self.root / "files"

    @property
    def temp(self) -> Path:
        return self.root / "temp"


def tenant_statuses(home: Path) -> dict[str, str]:
    """name -> status from the global list; never creates the catalog."""
    db = home / "tenants.sqlite"
    if not db.exists():
        return {}
    with Catalog(db, TENANT_MIGRATIONS) as cat:
        return {r["name"]: r["status"] for r in cat.rows("SELECT name, status FROM tenants")}


def tenant_required(names: list[str]) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "TENANT_REQUIRED",
        "no tenant chosen",
        f"pass a tenant; existing: {', '.join(names)}{HINT_ENV}"
        if names
        else "Run: debox tenant create NAME",
    )


def not_found_hint(name: str, names: list[str]) -> str:
    """'Did you mean ...? Tenants: ...' or, with no tenants, how to create one."""
    if not names:
        return "Run: debox tenant create NAME"
    close = difflib.get_close_matches(name.lower(), names, n=1)
    return (f"Did you mean {close[0]!r}? " if close else "") + f"Tenants: {', '.join(names)}."


def resolve_tenant(home: Path, requested: str | None) -> TenantContext:
    env = os.environ.get("DEBOX_TENANT") or None
    if requested and env and requested != env:
        raise DeboxError(
            ErrorCategory.PERMISSION,
            "TENANT_LOCKED",
            f"this process is locked to tenant {env!r}, not {requested!r}",
            "unset DEBOX_TENANT or start a new process",
        )
    rows = tenant_statuses(home)
    names = sorted(rows)
    name = requested or env
    if name is None:
        if len(names) == 1:
            name = names[0]
        else:
            raise tenant_required(names)
    if name not in rows:
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "TENANT_NOT_FOUND",
            f"tenant {name!r} does not exist",
            not_found_hint(name, names) + (HINT_ENV if names else ""),
        )
    return TenantContext(name, home / "tenants" / name, None, rows[name] == "archived")


def _names_equal(a: str, b: str, insensitive: bool) -> bool:
    return a.casefold() == b.casefold() if insensitive else a == b


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def case_insensitive(folder: Path) -> bool:
    """Whether the volume holding `folder` (existing, with letters in its name) ignores case."""
    swapped = folder.parent / folder.name.swapcase()
    return swapped.exists() and _same(swapped, folder)


def path_in_other_tenant(home: Path, ctx: TenantContext, path: Path) -> bool:
    tenants = home / "tenants"
    insensitive = case_insensitive(tenants)
    resolved = Path(path).resolve()
    # Walk up to the existing ancestor, remembering the missing tail (outermost first).
    tail: list[str] = []
    cur = resolved
    while not cur.exists() and cur != cur.parent:
        tail.insert(0, cur.name)
        cur = cur.parent
    # Compare by file identity, never by spelling, so Tenants/ or TENANTS/ cannot slip by.
    for anc in (cur, *cur.parents):
        if _same(anc, tenants):
            child = tail[0] if tail else None
            if child is None:
                return False
            return not _names_equal(child, ctx.name, insensitive)
        if anc.parent.exists() and _same(anc.parent, tenants):
            own = tenants / ctx.name
            return not (
                _same(anc, own) if own.exists() else _names_equal(anc.name, ctx.name, insensitive)
            )
    return False
