"""Tenant commands as plain functions; handlers (Task 6) wrap these."""

from __future__ import annotations

import difflib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import check_name
from debox.tenants.catalog import TenantCatalog

_COLS = "name, display_name, status, created_at, archived_at"


def _mkdir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)  # mkdir's mode is masked by umask


def _catalog(home: Path) -> TenantCatalog:
    if not home.exists():
        _mkdir(home)
    return TenantCatalog(home / "tenants.sqlite", TenantCatalog.MIGRATIONS)


def _get(cat: TenantCatalog, name: str) -> dict[str, Any]:
    row = cat.one(f"SELECT {_COLS} FROM tenants WHERE name = ?", (name,))
    if row is None:
        names = [r["name"] for r in cat.rows("SELECT name FROM tenants ORDER BY name")]
        close = difflib.get_close_matches(name, names, n=1)
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "TENANT_NOT_FOUND",
            f"tenant {name!r} does not exist",
            f"Did you mean {close[0]!r}?" if close else "debox tenant list",
        )
    return row


def create(home: Path, name: str, display_name: str | None = None) -> dict[str, Any]:
    check_name(name)
    with _catalog(home) as cat:
        if cat.one("SELECT 1 FROM tenants WHERE name = ?", (name,)):
            raise DeboxError(
                ErrorCategory.CONFLICT,
                "TENANT_EXISTS",
                f"tenant {name!r} already exists",
                f"debox tenant show {name}, or pick another name",
            )
        root = home / "tenants" / name
        for d in (home / "tenants", root, *(root / s for s in ("catalogs", "files", "temp"))):
            _mkdir(d)
        os.chmod(home / "tenants.sqlite", 0o600)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        cat.execute(
            "INSERT INTO tenants (name, display_name, status, created_at) "
            "VALUES (?, ?, 'active', ?)",
            (name, display_name, now),
        )
        return _get(cat, name)


def list_tenants(home: Path) -> list[dict[str, Any]]:
    if not (home / "tenants.sqlite").exists():
        return []
    with TenantCatalog(home / "tenants.sqlite", TenantCatalog.MIGRATIONS) as cat:
        return cat.rows(f"SELECT {_COLS} FROM tenants ORDER BY name")


def show(home: Path, name: str) -> dict[str, Any]:
    with _catalog(home) as cat:
        return _get(cat, name)


def _set_status(home: Path, name: str, archived: bool) -> dict[str, Any]:
    with _catalog(home) as cat:
        _get(cat, name)
        cat.execute(
            "UPDATE tenants SET status = ?, archived_at = ? WHERE name = ?",
            (
                "archived" if archived else "active",
                datetime.now(UTC).isoformat(timespec="seconds") if archived else None,
                name,
            ),
        )
        return _get(cat, name)


def archive(home: Path, name: str) -> dict[str, Any]:
    return _set_status(home, name, True)


def unarchive(home: Path, name: str) -> dict[str, Any]:
    return _set_status(home, name, False)
