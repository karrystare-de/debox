"""Run history: one row per recorded dispatch in the tenant's `catalogs/runs.sqlite`.

A row is written as `running` when the run starts and updated when it ends. A process that
dies mid-run leaves `running` behind; readers show such a row as `interrupted` once its
process (`pid`) is gone. Failed runs keep error codes and categories only: messages and
hints can quote values, and only the handler's scalar `history_keys` of a report arrive
(as `summary`). Params arrive sanitized from the Dispatcher. Runs that ran inside a runtime
arrive in one batch after the call (`imported`), sanitized there, and hang under its run."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from debox.contracts import DispatchResult, Issue
from debox.contracts.issue import field_of
from debox.core.catalog import Catalog
from debox.core.errors import DeboxError, ErrorCategory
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
STATUSES = ("running", "success", "partial", "failed", "cancelled")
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


def _body(result: DispatchResult) -> dict[str, Any]:
    """What history keeps of a finished run: codes, never messages."""
    return {
        "status": result.status.value,
        "summary": dict(result.report),  # the Dispatcher kept short scalars only
        "warnings": _codes(result.warnings),
        "errors": _codes(result.errors),
        "metrics": dict(result.metrics),
        "classification": result.classification,
    }


def _imported_row(record: Mapping[str, Any], parent: str, earlier: set[str]) -> tuple[Any, ...]:
    """One runtime run as a `runs` row. A runtime is another process: check every field.
    Its parent must be a run imported before it (runs start after their parent), else the
    call's run `parent`: so every imported run hangs under the call, and none in a loop."""
    r, w = dict(record), "imported run"

    def text(key: str) -> str:
        return field_of(r, key, str, w)

    def maybe(key: str) -> str | None:
        return field_of(r, key, (str, type(None)), w, None)

    def stamp(value: str | None, key: str) -> str | None:  # readers parse it back
        try:
            if value is not None:
                datetime.fromisoformat(value)
        except ValueError:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_CONTRACT",
                f"{w}: {key} is not an ISO 8601 time",
                "The runtime sent damaged run history; run the call again, and if it "
                "repeats, check the runtime: debox runtimes check NAME.",
            ) from None
        return value

    status = text("status")
    if status not in STATUSES:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_CONTRACT",
            f"{w}: unknown status",
            f"Use one of: {', '.join(STATUSES)}.",
        )
    raw = field_of(r, "result", (dict, type(None)), w, None)
    result = DispatchResult.from_dict(raw) if raw is not None else None
    if result is not None:
        body: dict[str, Any] | None = _body(result)
    elif status == "cancelled":
        body = {"status": "cancelled", "reason": maybe("reason")}
    else:
        body = None
    run_parent = maybe("parent_run_id")
    return (
        text("run_id"),
        text("operation"),
        text("module"),
        text("safety_tier"),
        maybe("environment"),
        run_parent if run_parent in earlier else parent,
        maybe("caller"),
        status,
        stamp(text("started_at"), "started_at"),
        stamp(maybe("finished_at"), "finished_at"),
        json.dumps(_fit(field_of(r, "params", dict, w)), default=str),
        json.dumps(body, default=str) if body is not None else None,
        json.dumps(list(result.artifacts) if result else []),
    )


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
        body = _body(result)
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

    def imported(self, records: Sequence[Mapping[str, Any]], parent_run_id: str) -> None:
        """Runs that ran inside a runtime (records of `BufferedRunStore`), all or none,
        under `parent_run_id`. They keep no process id: one left `running` reads as
        interrupted."""
        earlier: set[str] = set()
        rows = []
        for record in records:  # in the order they started
            rows.append(_imported_row(record, parent_run_id, earlier))
            earlier.add(rows[-1][0])
        if not rows:
            return
        with RunCatalog.for_tenant(self.tenant) as cat, cat.transaction():
            for row in rows:
                cat.execute(
                    "INSERT INTO runs (id, operation, module, safety_tier, environment, "
                    "parent_run_id, caller, status, pid, started_at, finished_at, params_json, "
                    "result_json, artifacts_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)",
                    row,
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
