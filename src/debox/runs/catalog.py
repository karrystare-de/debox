"""Run history: one row per recorded dispatch in the tenant's `catalogs/runs.sqlite`.

A row is written as `running` when the run starts and updated when it ends. A process that
dies mid-run leaves `running` behind; readers show such a row as `interrupted` once its
process (`pid`) is gone. Failed runs keep error codes and categories only: messages and
hints can quote values, and only the handler's scalar `history_keys` of a report arrive
(as `summary`). Params arrive sanitized from the Dispatcher."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from debox.contracts import DispatchResult, Issue
from debox.core.catalog import Catalog
from debox.core.tenant import TenantContext

MIGRATIONS = (
    """
    CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        operation TEXT NOT NULL,
        module TEXT NOT NULL,
        safety_tier TEXT NOT NULL,
        environment TEXT,
        parent_run_id TEXT,
        caller TEXT,
        status TEXT NOT NULL
            CHECK (status IN ('running', 'success', 'partial', 'failed', 'cancelled')),
        pid INTEGER,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        params_json TEXT NOT NULL,
        result_json TEXT,
        artifacts_json TEXT NOT NULL DEFAULT '[]'
    );
    CREATE INDEX runs_started_at ON runs (started_at);
    CREATE INDEX runs_parent ON runs (parent_run_id)
    """,
)
MAX_JSON_BYTES = 64 * 1024  # stored params larger than this keep a marker only
LONG = timedelta(hours=24)  # doctor flags live runs older than this (stuck, or long work)


class RunCatalog(Catalog):
    NAME = "runs"
    MIGRATIONS = MIGRATIONS


def now() -> str:
    return iso(datetime.now(UTC))


def iso(t: datetime) -> str:
    """UTC with milliseconds: one fixed format, so stored times compare as text."""
    return t.astimezone(UTC).isoformat(timespec="milliseconds")


def _fit(value: Any) -> Any:
    size = len(json.dumps(value, default=str).encode("utf-8"))
    return value if size <= MAX_JSON_BYTES else {"truncated": True, "bytes": size}


def _codes(issues: Sequence[Issue]) -> list[dict[str, Any]]:
    return [{"code": i.code, "category": i.category and i.category.value} for i in issues]


class RunHistory:
    """The RunStore a tenant session injects. Each event opens the catalog briefly, so the
    store works from any thread and holds no lock between runs."""

    def __init__(self, tenant: TenantContext) -> None:
        self.tenant = tenant

    def _write(self, sql: str, args: Sequence[Any]) -> None:
        with RunCatalog.for_tenant(self.tenant) as cat:
            cat.execute(sql, args)

    def started(
        self,
        *,
        run_id: str,
        operation: str,
        module: str,
        safety_tier: str,
        caller: str | None,
        parent_run_id: str | None,
        environment: str | None,
        params: dict[str, Any],
    ) -> None:
        self._write(
            "INSERT INTO runs (id, operation, module, safety_tier, environment, parent_run_id, "
            "caller, status, pid, started_at, params_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)",
            (
                run_id,
                operation,
                module,
                safety_tier,
                environment,
                parent_run_id,
                caller,
                os.getpid(),
                now(),
                json.dumps(_fit(params), default=str),
            ),
        )

    def finished(self, result: DispatchResult) -> None:
        body = {
            "status": result.status.value,
            "summary": dict(result.report),  # the Dispatcher kept short scalars only
            "warnings": _codes(result.warnings),
            "errors": _codes(result.errors),
            "metrics": dict(result.metrics),
            "classification": result.classification,
        }
        self._write(
            "UPDATE runs SET status = ?, finished_at = ?, result_json = ?, artifacts_json = ? "
            "WHERE id = ?",
            (
                result.status.value,
                now(),
                json.dumps(body, default=str),
                json.dumps(list(result.artifacts)),
                result.run_id,
            ),
        )

    def cancelled(self, run_id: str, reason: str) -> None:
        self._write(
            "UPDATE runs SET status = 'cancelled', finished_at = ?, result_json = ? WHERE id = ?",
            (now(), json.dumps({"status": "cancelled", "reason": reason}), run_id),
        )


def status_of(row: Mapping[str, Any]) -> str:
    """The stored status, or `interrupted` for a `running` row whose process is gone. A live
    process keeps its run `running` however long it takes (runs.doctor flags old ones)."""
    if row["status"] == "running" and not pid_alive(row["pid"] or 0):
        return "interrupted"
    return row["status"]


def running_long(row: Mapping[str, Any]) -> bool:
    started = datetime.fromisoformat(row["started_at"])
    return status_of(row) == "running" and started < datetime.now(UTC) - LONG


def pid_alive(pid: int) -> bool:
    """Whether a process with this id exists. os.kill(pid, 0) would kill it on Windows."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = wintypes.DWORD()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # another user's process
        return True
    return True
