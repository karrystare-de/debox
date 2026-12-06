"""Tenant context, resolution and the tenant-name rule. Imports nothing outside core."""

from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from debox.core.catalog import Catalog
from debox.core.errors import DeboxError, ErrorCategory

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


def debox_home() -> Path:
    return Path(os.environ.get("DEBOX_HOME") or Path.home() / ".debox")


def check_name(name: str, what: str = "tenant") -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        slug = re.sub(r"[^a-z0-9_-]", "", re.sub(r"\s+", "-", str(name).strip().lower()))
        slug = slug.lstrip("_-")[:100]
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


def resolve_tenant(home: Path, requested: str | None) -> TenantContext:
    env = os.environ.get("DEBOX_TENANT") or None
    if requested and env and requested != env:
        raise DeboxError(
            ErrorCategory.PERMISSION,
            "TENANT_LOCKED",
            f"this process is locked to tenant {env!r}, not {requested!r}",
            "unset DEBOX_TENANT or start a new process",
        )
    db = home / "tenants.sqlite"
    rows: dict[str, str] = {}
    if db.exists():  # resolving never creates the global catalog
        with Catalog(db, TENANT_MIGRATIONS) as cat:
            rows = {r["name"]: r["status"] for r in cat.rows("SELECT name, status FROM tenants")}
    names = sorted(rows)
    name = requested or env
    if name is None:
        if len(names) == 1:
            name = names[0]
        else:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "TENANT_REQUIRED",
                "no tenant chosen",
                f"pass a tenant; existing: {', '.join(names)}"
                if names
                else "debox tenant create NAME",
            )
    if name not in rows:
        close = difflib.get_close_matches(name, names, n=1)
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "TENANT_NOT_FOUND",
            f"tenant {name!r} does not exist",
            f"Did you mean {close[0]!r}?"
            if close
            else (f"existing: {', '.join(names)}" if names else "debox tenant create NAME"),
        )
    return TenantContext(name, home / "tenants" / name, None, rows[name] == "archived")


def path_in_other_tenant(home: Path, ctx: TenantContext, path: Path) -> bool:
    tenants = (home / "tenants").resolve()
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(tenants) or resolved == tenants:
        return False
    return resolved.relative_to(tenants).parts[0] != ctx.name
