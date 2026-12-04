"""`debox oracle ...` commands.

Each command prints a short human summary by default, or the structured
execution result with ``--json``. The result carries the tool-specific detail
under an additive ``report`` field. Diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox import __version__
from debox.contracts import ErrorCategory, ExecutionResult, Issue, Status, Target

from . import errors
from .settings import DEFAULT_PASSWORD_ENV, OracleSettings, SettingsError, resolve_settings

# Finer driver categories map onto the shared contract categories.
_CONTRACT_CATEGORY = {
    errors.AUTHENTICATION: ErrorCategory.PERMISSION,
    errors.PERMISSION: ErrorCategory.PERMISSION,
    errors.CONFIGURATION: ErrorCategory.INVALID_INPUT,
    errors.UNSUPPORTED: ErrorCategory.UNSUPPORTED,
    errors.NETWORK: ErrorCategory.EXECUTION,
    errors.EXECUTION: ErrorCategory.EXECUTION,
}


def register(subparsers: argparse._SubParsersAction) -> None:
    oracle = subparsers.add_parser("oracle", help="Standalone Oracle tools.")
    commands = oracle.add_subparsers(dest="oracle_command", metavar="COMMAND")

    test = commands.add_parser(
        "test-connection",
        allow_abbrev=False,  # so "--password" is never read as "--password-env"
        help="Test DNS, TCP, TLS, login and session setup stage by stage.",
        description="Test an Oracle connection stage by stage. Read-only.",
    )
    _connection_arguments(test)
    test.set_defaults(handler=run_test_connection)

    perms = commands.add_parser(
        "permissions",
        allow_abbrev=False,
        help="Report granted roles and privileges and probe what the account can do.",
        description=(
            "Report the account's roles, system and object privileges, and read-only "
            "capability probes. Proposes grants for anything required but missing; "
            "never runs them."
        ),
    )
    _connection_arguments(perms)
    perms.add_argument(
        "--table",
        action="append",
        default=[],
        metavar="OWNER.NAME",
        help="Table or view that needs SELECT access. Repeatable.",
    )
    perms.add_argument(
        "--routine",
        action="append",
        default=[],
        metavar="OWNER.NAME",
        help="Package, procedure or function that needs EXECUTE access. Repeatable.",
    )
    perms.add_argument(
        "--require-privilege",
        action="append",
        default=[],
        metavar="PRIVILEGE",
        help='System privilege the account needs, e.g. "CREATE TABLE". Repeatable.',
    )
    perms.set_defaults(handler=run_permissions)

    oracle.set_defaults(handler=lambda args: _help(oracle))


def _help(parser: argparse.ArgumentParser) -> int:
    parser.print_help(sys.stderr)
    return 2


def _connection_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("connection")
    group.add_argument("--dsn", help="Easy Connect string, TNS alias or descriptor.")
    group.add_argument("--host", help="Database host (with --service).")
    group.add_argument("--port", type=int, help="Listener port (default 1521).")
    group.add_argument("--service", dest="service_name", help="Service name (with --host).")
    group.add_argument("--user", help="Database user.")
    group.add_argument(
        "--password-env",
        default=DEFAULT_PASSWORD_ENV,
        metavar="VAR",
        help=f"Environment variable holding the password (default {DEFAULT_PASSWORD_ENV}). "
        "Without it, you are prompted on a terminal.",
    )
    group.add_argument(
        "--timeout", type=float, default=10.0, help="Connect timeout in seconds (default 10)."
    )
    group.add_argument("--profile", help="Profile name recorded in the result's target.")
    out = parser.add_argument_group("output")
    out.add_argument("--json", action="store_true", help="Print the structured result as JSON.")
    out.add_argument("--output", type=Path, help="Also write the structured result to this file.")


class _Run:
    """Collects timing and identity for one execution result."""

    def __init__(self, tool: str) -> None:
        self.tool = tool
        self.run_id = str(uuid.uuid4())
        self.started_at = datetime.now(UTC)
        self._start = time.perf_counter()

    def result(self, status: Status, target: Target | None, **fields: Any) -> ExecutionResult:
        return ExecutionResult(
            tool=self.tool,
            tool_version=__version__,
            run_id=self.run_id,
            status=status,
            started_at=self.started_at,
            duration_ms=int((time.perf_counter() - self._start) * 1000),
            target=target,
            **fields,
        )


def _settings(args) -> OracleSettings:
    return resolve_settings(
        dsn=args.dsn,
        host=args.host,
        port=args.port,
        service_name=args.service_name,
        user=args.user,
        password_env=args.password_env,
        connect_timeout=args.timeout,
        profile=args.profile,
    )


def _target(settings: OracleSettings | None, args) -> Target:
    endpoint = settings.endpoint if settings else None
    return Target(
        platform="oracle",
        profile=args.profile,
        catalog=endpoint.service_name if endpoint else None,
        schema=settings.user.upper() if settings else None,
    )


def _issue(code: str, message: str, category: str) -> Issue:
    return Issue(code=code, message=message, category=_CONTRACT_CATEGORY[category])


def _require_driver() -> None:
    try:
        import oracledb  # noqa: F401
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise _Unsupported(
            "python-oracledb is not installed. Install it with `uv sync --extra oracle`."
        ) from exc


class _Unsupported(Exception):
    pass


def _emit(
    args, result: ExecutionResult, report: dict | None, summary: Callable[[], list[str]]
) -> int:
    document = result.to_dict()
    if report is not None:
        document["report"] = report
    text = json.dumps(document, indent=2, ensure_ascii=False, default=str)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    if args.json:
        print(text)
    else:
        for line in summary():
            print(line)
    for issue in (*result.warnings, *result.errors):
        print(f"{issue.code}: {issue.message}", file=sys.stderr)
    return int(result.exit_code)


def _early_failure(args, run: _Run, exc: Exception) -> int:
    if isinstance(exc, SettingsError):
        issue = Issue("INVALID_SETTINGS", str(exc), ErrorCategory.INVALID_INPUT)
    elif isinstance(exc, _Unsupported):
        issue = Issue("DRIVER_MISSING", str(exc), ErrorCategory.UNSUPPORTED)
    else:
        issue = Issue("INVALID_REQUIREMENT", str(exc), ErrorCategory.INVALID_INPUT)
    result = run.result(Status.FAILED, _target(None, args), errors=(issue,))
    return _emit(args, result, None, lambda: [f"FAILED  {issue.message}"])


# --------------------------------------------------------------------------- test-connection


def run_test_connection(args) -> int:
    from .connection_test import FAILED, PASSED, SKIPPED, run_connection_test

    run = _Run("oracle.test_connection")
    try:
        _require_driver()
        settings = _settings(args)
    except (SettingsError, _Unsupported) as exc:
        return _early_failure(args, run, exc)

    report = run_connection_test(settings)
    stages = [s.as_dict() for s in report.stages]
    count = {
        state: sum(s.status == state for s in report.stages) for state in (PASSED, FAILED, SKIPPED)
    }
    metrics: dict[str, int | float] = {f"stages_{k}": v for k, v in count.items()}
    for name in ("login", "round_trip"):
        stage = report.stage(name)
        if stage.status == PASSED:
            metrics[f"{name}_ms"] = round(stage.duration_ms, 2)

    errs: tuple[Issue, ...] = ()
    failure = report.failure
    if failure is not None and failure.error is not None:
        message = f"{failure.name} stage failed: {failure.error.message}"
        if failure.error.hint:
            message += f" ({failure.error.hint})"
        errs = (
            _issue(
                failure.error.code or f"{failure.name.upper()}_FAILED",
                message,
                failure.error.category,
            ),
        )

    warnings: list[Issue] = []
    unicode_stage = report.stage("unicode")
    if unicode_stage.status == PASSED and not unicode_stage.details.get("varchar_round_trip"):
        charset = unicode_stage.details.get("database_character_set")
        warnings.append(
            Issue(
                "VARCHAR_UNICODE_LOSSY",
                f"Database character set {charset} cannot hold the Unicode probe in VARCHAR2.",
            )
        )

    result = run.result(
        Status.SUCCESS if report.ok else Status.FAILED,
        _target(settings, args),
        metrics=metrics,
        warnings=tuple(warnings),
        errors=errs,
    )
    body = {"connection": settings.target(), "stages": stages}

    def summary() -> list[str]:
        lines = [f"Oracle connection test for {settings.user}@{settings.dsn}"]
        for stage in report.stages:
            note = ""
            if stage.status == PASSED:
                note = _stage_note(stage.name, stage.details)
            elif stage.status == SKIPPED:
                note = stage.reason or ""
            elif stage.error:
                note = stage.error.message
            lines.append(
                f"  {stage.status.upper():8} {stage.name:14} "
                f"{stage.duration_ms:8.1f} ms  {note}".rstrip()
            )
        lines.append("Result: " + ("OK" if report.ok else "FAILED"))
        return lines

    return _emit(args, result, body, summary)


def _stage_note(name: str, details: dict) -> str:
    match name:
        case "dns":
            return ", ".join(details.get("addresses", []))
        case "driver":
            return f"python-oracledb {details.get('version')} ({details.get('mode')})"
        case "login":
            return f"server {details.get('server_version')}"
        case "session":
            return (
                f"{details.get('session_user')} on {details.get('container')} "
                f"(schema {details.get('current_schema')})"
            )
        case "timezone":
            return (
                f"db {details.get('database_time_zone')}, "
                f"session {details.get('session_time_zone')}, "
                f"skew {details.get('server_clock_skew_seconds')} s"
            )
        case "unicode":
            return (
                f"{details.get('database_character_set')} / {details.get('national_character_set')}"
            )
        case "round_trip":
            return f"{details.get('min_ms')}-{details.get('max_ms')} ms"
    return ""


# --------------------------------------------------------------------------- permissions


def run_permissions(args) -> int:
    from .permissions import (
        DENIED,
        ObjectRef,
        RequirementError,
        collect_permissions,
        normalize_privilege,
    )

    run = _Run("oracle.permissions")
    try:
        tables = [ObjectRef.parse(t) for t in args.table]
        routines = [ObjectRef.parse(r) for r in args.routine]
        privileges = [normalize_privilege(p) for p in args.require_privilege]
        _require_driver()
        settings = _settings(args)
    except (SettingsError, _Unsupported, RequirementError) as exc:
        return _early_failure(args, run, exc)

    import oracledb

    target = _target(settings, args)
    try:
        connection = oracledb.connect(**settings.connect_params())
    except Exception as exc:  # noqa: BLE001
        diagnosis = errors.diagnose(exc, password=settings.password)
        message = diagnosis.message + (f" ({diagnosis.hint})" if diagnosis.hint else "")
        issue = _issue(diagnosis.code or "LOGIN_FAILED", message, diagnosis.category)
        result = run.result(Status.FAILED, target, errors=(issue,))
        return _emit(args, result, None, lambda: [f"FAILED  login: {message}"])

    try:
        report = collect_permissions(
            connection, tables=tables, routines=routines, required_privileges=privileges
        )
    except Exception as exc:  # noqa: BLE001
        diagnosis = errors.diagnose(exc, password=settings.password)
        issue = _issue(diagnosis.code or "COLLECTION_FAILED", diagnosis.message, diagnosis.category)
        result = run.result(Status.FAILED, target, errors=(issue,))
        return _emit(args, result, None, lambda: [f"FAILED  {diagnosis.message}"])
    finally:
        connection.close()

    counts = report.counts()
    metrics: dict[str, int | float] = {
        "roles": len(report.roles),
        "session_privileges": len(report.session_privileges),
        "object_privileges": len(report.object_privileges),
        **{f"capabilities_{k}": v for k, v in counts.items()},
        "missing": len(report.missing),
    }
    warnings = tuple(
        Issue("COLLECTION_ERROR", f"{e['source']}: {e['message']}")
        for e in report.collection_errors
    )
    if any(
        o.capability == "metadata_view" and o.status == DENIED and o.target.startswith("DBA_")
        for o in report.observations
    ):
        warnings += (
            Issue(
                "LIMITED_CATALOG_VISIBILITY",
                "DBA_* views are not accessible; catalog collection is limited to ALL_* views.",
            ),
        )
    errs = tuple(
        Issue(
            "MISSING_PRIVILEGE",
            f"Missing {m['privilege']}" + (f" on {m['object']}" if "object" in m else ""),
            ErrorCategory.PERMISSION,
        )
        for m in report.missing
    )
    if errs:
        status = Status.FAILED
    elif report.collection_errors:
        status = Status.PARTIAL
    else:
        status = Status.SUCCESS
    result = run.result(status, target, metrics=metrics, warnings=warnings, errors=errs)
    body = {"connection": settings.target(), **report.as_dict()}

    def summary() -> list[str]:
        ident = report.identity
        lines = [
            f"Oracle permissions for {ident.get('session_user')} on {ident.get('container')}",
            "  Roles: " + (", ".join(r["role"] for r in report.roles) or "none"),
            "  Session privileges: " + (", ".join(report.session_privileges) or "none"),
            f"  Object grants: {len(report.object_privileges)}",
            "  Capabilities: " + ", ".join(f"{v} {k}" for k, v in counts.items()),
        ]
        for obs in report.observations:
            label = obs.capability + (f" {obs.target}" if obs.target else "")
            lines.append(f"    {obs.status.upper():11} {label}")
        if report.proposed_grants:
            lines.append("  Proposed grants (review before running; not executed):")
            lines.extend(f"    {g}" for g in report.proposed_grants)
        lines.append(f"Result: {status.value.upper()}")
        return lines

    return _emit(args, result, body, summary)
