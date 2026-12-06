"""Tenant commands as plain functions; handlers (Task 6) wrap these."""

from __future__ import annotations

import difflib
import os
import sqlite3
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
    return TenantCatalog(home / "tenants.sqlite", TenantCatalog.MIGRATIONS)


def _existing(home: Path) -> TenantCatalog | None:
    return _catalog(home) if (home / "tenants.sqlite").exists() else None


def _not_found(name: str, names: list[str]) -> DeboxError:
    close = difflib.get_close_matches(name.lower(), names, n=1)
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "TENANT_NOT_FOUND",
        f"tenant {name!r} does not exist",
        (f"Did you mean {close[0]!r}?" if close else "debox tenant list")
        + " (or set DEBOX_TENANT=NAME)",
    )


def _get(cat: TenantCatalog, name: str) -> dict[str, Any]:
    row = cat.one(f"SELECT {_COLS} FROM tenants WHERE name = ?", (name,))
    if row is None:
        raise _not_found(name, [r["name"] for r in cat.rows("SELECT name FROM tenants")])
    return row


def create(home: Path, name: str, display_name: str | None = None) -> dict[str, Any]:
    check_name(name)
    if not home.exists():
        _mkdir(home)
    exists = DeboxError(
        ErrorCategory.CONFLICT,
        "TENANT_EXISTS",
        f"tenant {name!r} already exists",
        f"debox tenant show {name}, or pick another name",
    )
    with _catalog(home) as cat:
        os.chmod(home / "tenants.sqlite", 0o600)
        with cat.transaction():
            if cat.one("SELECT 1 FROM tenants WHERE name = ?", (name,)):
                raise exists
            root = home / "tenants" / name
            for d in (home / "tenants", root, *(root / s for s in ("catalogs", "files", "temp"))):
                _mkdir(d)
            now = datetime.now(UTC).isoformat(timespec="seconds")
            try:
                cat.execute(
                    "INSERT INTO tenants (name, display_name, status, created_at) "
                    "VALUES (?, ?, 'active', ?)",
                    (name, display_name, now),
                )
            except sqlite3.IntegrityError:
                raise exists from None
        return {**_get(cat, name), "root": str(root)}


def list_tenants(home: Path) -> list[dict[str, Any]]:
    cat = _existing(home)
    if cat is None:
        return []
    with cat:
        rows = cat.rows(f"SELECT {_COLS} FROM tenants ORDER BY name")
    env = os.environ.get("DEBOX_TENANT") or (rows[0]["name"] if len(rows) == 1 else None)
    return [{**r, "current": r["name"] == env} for r in rows]


def show(home: Path, name: str) -> dict[str, Any]:
    cat = _existing(home)
    if cat is None:
        raise _not_found(name, [])
    with cat:
        return _get(cat, name)


def _set_status(home: Path, name: str, archived: bool) -> dict[str, Any]:
    cat = _existing(home)
    if cat is None:
        raise _not_found(name, [])
    with cat, cat.transaction():
        row = _get(cat, name)
        if (row["status"] == "archived") == archived:
            return {**row, "already": True}
        cat.execute(
            "UPDATE tenants SET status = ?, archived_at = ? WHERE name = ?",
            (
                "archived" if archived else "active",
                datetime.now(UTC).isoformat(timespec="seconds") if archived else None,
                name,
            ),
        )
        return {**_get(cat, name), "already": False}


def archive(home: Path, name: str) -> dict[str, Any]:
    return _set_status(home, name, True)


def unarchive(home: Path, name: str) -> dict[str, Any]:
    return _set_status(home, name, False)
