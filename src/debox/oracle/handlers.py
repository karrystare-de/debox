"""Oracle handlers: ``oracle.connection_test`` and ``oracle.permissions``.

Every call runs through the Dispatcher (see CLAUDE.md). A handler is initialized
once per dispatcher and can serve several requests, so connection settings come
with each request, not with init.

Request params (all optional except where the environment supplies them):

``dsn``, ``host``, ``port``, ``service_name``, ``user``, ``password_env``,
``timeout``, ``profile``. ``oracle.permissions`` also takes ``tables``,
``routines`` and ``required_privileges`` (lists of strings).

Passwords are never params: they come from the environment variable named by
``password_env`` (default ``DEBOX_ORACLE_PASSWORD``) or a terminal prompt.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from debox.contracts import ErrorCategory, Issue, Status, Target
from debox.runtime import Handler, HandlerContext, HandlerError, Outcome, Request

from . import errors
from .settings import DEFAULT_PASSWORD_ENV, OracleSettings, SettingsError, resolve_settings

if TYPE_CHECKING:
    from debox.runtime import Dispatcher

# Finer driver categories map onto the shared contract categories.
_CONTRACT_CATEGORY = {
    errors.AUTHENTICATION: ErrorCategory.PERMISSION,
    errors.PERMISSION: ErrorCategory.PERMISSION,
    errors.CONFIGURATION: ErrorCategory.INVALID_INPUT,
    errors.UNSUPPORTED: ErrorCategory.UNSUPPORTED,
    errors.NETWORK: ErrorCategory.EXECUTION,
    errors.EXECUTION: ErrorCategory.EXECUTION,
}

_CONNECTION_PARAMS = frozenset(
    {"dsn", "host", "port", "service_name", "user", "password_env", "timeout", "profile"}
)


def register(dispatcher: Dispatcher) -> None:
    dispatcher.register_handler(ConnectionTestHandler)
    dispatcher.register_handler(PermissionsHandler)


class _OracleHandler(Handler):
    """Shared init and settings handling for Oracle handlers."""

    extra_params: frozenset[str] = frozenset()

    def on_init(self, context: HandlerContext) -> None:
        try:
            import oracledb  # noqa: F401
        except ImportError as exc:
            raise HandlerError(
                ErrorCategory.UNSUPPORTED,
                "DRIVER_MISSING",
                "python-oracledb is not installed. Install it with `uv sync --extra oracle`.",
            ) from exc

    def _settings(self, params: Mapping[str, Any]) -> OracleSettings:
        unknown = set(params) - _CONNECTION_PARAMS - self.extra_params
        if unknown:
            raise HandlerError(
                ErrorCategory.INVALID_INPUT,
                "UNKNOWN_PARAMS",
                f"{self.name} does not accept: {', '.join(sorted(unknown))}",
            )
        try:
            port = params.get("port")
            return resolve_settings(
                dsn=params.get("dsn"),
                host=params.get("host"),
                port=int(port) if port is not None else None,
                service_name=params.get("service_name"),
                user=params.get("user"),
                password_env=params.get("password_env") or DEFAULT_PASSWORD_ENV,
                connect_timeout=float(params.get("timeout", 10.0)),
                profile=params.get("profile"),
            )
        except (SettingsError, ValueError, TypeError) as exc:
            raise HandlerError(ErrorCategory.INVALID_INPUT, "INVALID_SETTINGS", str(exc)) from exc


def _target(settings: OracleSettings) -> Target:
    endpoint = settings.endpoint
    return Target(
        platform="oracle",
        profile=settings.profile,
        catalog=endpoint.service_name if endpoint else None,
        schema=settings.user.upper(),
    )


def _issue(diagnosis: errors.Diagnosis, fallback_code: str, prefix: str = "") -> Issue:
    message = prefix + diagnosis.message
    if diagnosis.hint:
        message += f" ({diagnosis.hint})"
    return Issue(diagnosis.code or fallback_code, message, _CONTRACT_CATEGORY[diagnosis.category])


class ConnectionTestHandler(_OracleHandler):
    name = "oracle.connection_test"

    def on_handle(self, request: Request) -> Outcome:
        from .connection_test import FAILED, PASSED, SKIPPED, run_connection_test

        settings = self._settings(request.params)
        report = run_connection_test(settings)

        metrics: dict[str, int | float] = {
            f"stages_{state}": sum(s.status == state for s in report.stages)
            for state in (PASSED, FAILED, SKIPPED)
        }
        for name in ("login", "round_trip"):
            stage = report.stage(name)
            if stage.status == PASSED:
                metrics[f"{name}_ms"] = round(stage.duration_ms, 2)

        errs: tuple[Issue, ...] = ()
        failure = report.failure
        if failure is not None and failure.error is not None:
            errs = (
                _issue(
                    failure.error,
                    f"{failure.name.upper()}_FAILED",
                    prefix=f"{failure.name} stage failed: ",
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

        return Outcome(
            status=Status.SUCCESS if report.ok else Status.FAILED,
            target=_target(settings),
            metrics=metrics,
            warnings=tuple(warnings),
            errors=errs,
            report={
                "connection": settings.target(),
                "stages": [s.as_dict() for s in report.stages],
            },
        )


class PermissionsHandler(_OracleHandler):
    name = "oracle.permissions"
    extra_params = frozenset({"tables", "routines", "required_privileges"})

    def __init__(self) -> None:
        super().__init__()
        self._connection = None

    def on_handle(self, request: Request) -> Outcome:
        import oracledb

        from .permissions import (
            DENIED,
            ObjectRef,
            RequirementError,
            collect_permissions,
            normalize_privilege,
        )

        params = request.params
        try:
            tables = [ObjectRef.parse(t) for t in _strings(params, "tables")]
            routines = [ObjectRef.parse(r) for r in _strings(params, "routines")]
            privileges = [normalize_privilege(p) for p in _strings(params, "required_privileges")]
        except RequirementError as exc:
            raise HandlerError(
                ErrorCategory.INVALID_INPUT, "INVALID_REQUIREMENT", str(exc)
            ) from exc
        settings = self._settings(params)
        target = _target(settings)

        try:
            self._connection = oracledb.connect(**settings.connect_params())
        except Exception as exc:  # noqa: BLE001 - classified below
            diagnosis = errors.diagnose(exc, password=settings.password)
            return Outcome(
                status=Status.FAILED,
                target=target,
                errors=(_issue(diagnosis, "LOGIN_FAILED", prefix="login failed: "),),
            )
        try:
            report = collect_permissions(
                self._connection, tables=tables, routines=routines, required_privileges=privileges
            )
        except Exception as exc:  # noqa: BLE001
            diagnosis = errors.diagnose(exc, password=settings.password)
            return Outcome(
                status=Status.FAILED,
                target=target,
                errors=(_issue(diagnosis, "COLLECTION_FAILED"),),
            )
        finally:
            self._close()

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
        return Outcome(
            status=status,
            target=target,
            metrics=metrics,
            warnings=warnings,
            errors=errs,
            report={"connection": settings.target(), **report.as_dict()},
        )

    def on_shutdown(self) -> None:
        # Normally closed at the end of each request; this covers an interrupted one.
        self._close()

    def _close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            with contextlib.suppress(Exception):
                connection.close()


def _strings(params: Mapping[str, Any], key: str) -> list[str]:
    value = params.get(key) or []
    if isinstance(value, str) or not all(isinstance(v, str) for v in value):
        raise HandlerError(
            ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", f"{key} must be a list of strings"
        )
    return list(value)
