"""Run-history operations. Reading the history is not itself recorded (`recorded = False`)."""

from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from debox.core.ages import parse_age
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.runs.catalog import RunCatalog, iso, status_of
from debox.runtime import Handler, Outcome, Request

RunStatus = Literal["running", "interrupted", "success", "partial", "failed", "cancelled"]
LIVE = ("running", "interrupted")  # both stored as `running`; told apart by the pid


def _limit(default: int) -> Any:
    return field(default=default, metadata={"help": f"At most this many (default {default})."})


@dataclass(frozen=True, kw_only=True)
class ListParams(Params):
    operation: str | None = field(
        default=None,
        metadata={"help": "Operation or prefix, e.g. storage.trash.", "positional": True},
    )
    status: RunStatus | None = field(default=None, metadata={"help": "Only this status."})
    since: str | None = field(
        default=None, metadata={"help": "Started within an age (1h, 2d) or after an ISO time."}
    )
    limit: int = _limit(50)


@dataclass(frozen=True, kw_only=True)
class ShowParams(Params):
    run_id: str = field(
        metadata={
            "help": "Run id or its first characters (or @last-run).",
            "positional": True,
            "complete": "run",
        }
    )


@dataclass(frozen=True, kw_only=True)
class RecentParams(Params):
    limit: int = _limit(10)
    top_level: bool = field(default=False, metadata={"help": "Leave out child runs."})


@dataclass(frozen=True, kw_only=True)
class GcParams(Params):
    older_than: str = field(
        default="90d", metadata={"help": "Remove runs started longer ago (default 90d)."}
    )
    dry_run: bool = field(default=False, metadata={"help": "Only count what would go."})


def _invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)


def _check_limit(limit: int) -> None:
    if limit < 1:
        raise _invalid(f"limit {limit} is below 1", "Pass --limit 1 or more.")


def _since(text: str) -> str:
    with suppress(DeboxError):
        return iso(datetime.now(UTC) - parse_age(text, "since"))
    try:
        return iso(datetime.fromisoformat(text))  # no zone: local time
    except ValueError:
        raise _invalid(
            f"since {text!r} is neither an age nor a time",
            "Use an age like 1h or 2d, or an ISO time like 2026-12-01 or 2026-12-01T09:30.",
        ) from None


def _duration(row: dict[str, Any], status: str) -> str | None:
    if status == "interrupted":
        return None
    end = datetime.fromisoformat(row["finished_at"]) if row["finished_at"] else datetime.now(UTC)
    s = (end - datetime.fromisoformat(row["started_at"])).total_seconds()
    if s < 1:
        return f"{s * 1000:.0f}ms"
    if s < 60:
        return f"{s:.2f}s" if s < 10 else f"{s:.0f}s"
    if s < 3600:
        return f"{int(s // 60)}m{int(s % 60):02d}s"
    return f"{int(s // 3600)}h{int(s % 3600 // 60):02d}m"


def _local(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _line(row: dict[str, Any]) -> dict[str, Any]:
    status = status_of(row)
    return {
        "run_id": row["id"],
        "operation": row["operation"],
        "status": status,
        "started": _local(row["started_at"]),
        "duration": _duration(row, status),
        "parent": row["parent_run_id"],
    }


def find(cat: RunCatalog, run_id: str) -> dict[str, Any]:
    """A run by its id or a unique first part of it (ids are upper case)."""
    key = run_id.strip().upper()
    if row := cat.one("SELECT * FROM runs WHERE id = ?", (key,)):
        return row
    rows = cat.rows(
        "SELECT * FROM runs WHERE substr(id, 1, ?) = ? ORDER BY id DESC LIMIT 6", (len(key), key)
    )
    if len(rows) == 1:
        return rows[0]
    if rows:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "RUN_ID_AMBIGUOUS",
            f"several runs start with {run_id!r}",
            f"Type more of the id; it matches {', '.join(r['id'] for r in rows[:5])}.",
        )
    raise DeboxError(
        ErrorCategory.NOT_FOUND,
        "RUN_NOT_FOUND",
        f"no run {run_id!r} in this tenant",
        "List recent runs: debox runs list (or use @last-run).",
    )


class _Runs(Handler):
    module = "runs"
    params_cls = Params
    safety_tier = "S0"
    recorded = False

    def on_handle(self, request: Request) -> Outcome:
        with RunCatalog.for_tenant(self.context.tenant) as cat:
            return Outcome(report=self.run(cat, request.params))

    def run(self, cat: RunCatalog, p: Any) -> dict[str, Any]:
        raise NotImplementedError


class ListRuns(_Runs):
    """List runs, newest first, with status and duration."""

    name = "runs.list"
    params_cls = ListParams

    def run(self, cat, p):
        _check_limit(p.limit)
        where, args = [], []
        if p.operation:
            where.append("substr(operation, 1, ?) = ?")
            args += [len(p.operation), p.operation]
        if p.status:
            where.append("status = ?")
            args.append("running" if p.status in LIVE else p.status)
        if p.since:
            where.append("started_at >= ?")
            args.append(_since(p.since))
        sql = "SELECT * FROM runs" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY id DESC"  # ids are time-ordered
        if p.status not in LIVE:  # live rows are filtered by pid below, so fetch them all
            sql += " LIMIT ?"
            args.append(p.limit)
        lines = [_line(r) for r in cat.rows(sql, args)]
        if p.status:
            lines = [x for x in lines if x["status"] == p.status]
        return {"runs": lines[: p.limit]}


class Show(_Runs):
    """Show one run: params, result codes, artifacts and its child runs as a tree."""

    name = "runs.show"
    params_cls = ShowParams

    def run(self, cat, p):
        row = find(cat, p.run_id)
        status = status_of(row)
        kids = cat.rows(
            "WITH RECURSIVE t(id, depth, path) AS ("
            " SELECT id, 1, id FROM runs WHERE parent_run_id = ?"
            " UNION ALL SELECT r.id, t.depth + 1, t.path || '/' || r.id"
            " FROM runs r JOIN t ON r.parent_run_id = t.id WHERE t.depth < 20)"
            " SELECT runs.*, t.depth FROM t JOIN runs ON runs.id = t.id ORDER BY t.path",
            (row["id"],),
        )  # path sorts depth-first: ids are fixed-width and time-ordered
        children = []
        for k in kids:
            line = _line(k)
            del line["parent"]
            line["operation"] = "  " * (k["depth"] - 1) + line["operation"]  # the tree
            children.append(line)
        return {
            "run_id": row["id"],
            "operation": row["operation"],
            "status": status,
            "module": row["module"],
            "caller": row["caller"],
            "parent_run_id": row["parent_run_id"],
            "environment": row["environment"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration": _duration(row, status),
            "params": json.loads(row["params_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "artifacts": json.loads(row["artifacts_json"]),
            "children": children,
        }


class Recent(_Runs):
    """The latest runs with the artifacts they touched (for @last-run and artifacts)."""

    name = "runs.recent"
    params_cls = RecentParams

    def run(self, cat, p):
        _check_limit(p.limit)
        top = " WHERE parent_run_id IS NULL" if p.top_level else ""
        rows = cat.rows(f"SELECT * FROM runs{top} ORDER BY id DESC LIMIT ?", (p.limit,))
        return {
            "runs": [
                {
                    "run_id": r["id"],
                    "operation": r["operation"],
                    "status": status_of(r),
                    "started_at": r["started_at"],
                    "parent_run_id": r["parent_run_id"],
                    "artifacts": json.loads(r["artifacts_json"]),
                }
                for r in rows
            ]
        }


class Gc(_Runs):
    """Remove old runs from the history (live runs are kept)."""

    name = "runs.gc"
    params_cls = GcParams
    safety_tier = "S1"
    recorded = True

    def run(self, cat, p):
        cutoff = iso(datetime.now(UTC) - parse_age(p.older_than, "older_than"))
        rows = cat.rows("SELECT id, status, pid FROM runs WHERE started_at < ?", (cutoff,))
        ids = [r["id"] for r in rows if status_of(r) != "running"]
        if p.dry_run:
            return {"would_remove": len(ids), "older_than": p.older_than}
        with cat.transaction():
            for run_id in ids:
                cat.execute("DELETE FROM runs WHERE id = ?", (run_id,))
        return {"removed": len(ids), "older_than": p.older_than}


HANDLERS = (ListRuns, Show, Recent, Gc)
