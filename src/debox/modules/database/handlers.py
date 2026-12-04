"""Engine-neutral database handlers: ``db.connection_test``, ``db.permissions`` and
``db.catalog``.

Every call runs through the Dispatcher (see CLAUDE.md). Handlers receive the
``AdapterRegistry`` by constructor injection and pick the adapter named by the
request's ``platform`` param, so adding an engine means registering an adapter,
not writing new handlers.

Request params: ``platform`` (required) plus the adapter's connection params
(for Oracle: ``dsn``, ``host``, ``port``, ``service_name``, ``user``,
``password_env``, ``timeout``, ``profile``). ``db.permissions`` also takes
``tables``, ``routines`` and ``required_privileges`` (lists of strings).
``db.catalog`` takes ``schemas`` (list of strings; default every visible user
schema) and ``output`` (snapshot directory; default
``$DEBOX_HOME/artifacts/catalog/<run_id>``, with ``DEBOX_HOME`` defaulting to
``~/.debox``).

Passwords are never params: adapters read them from an environment variable or a
terminal prompt.
"""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from debox.contracts import Artifact, ErrorCategory, Issue, Status
from debox.contracts.catalog import COLLECTED, DENIED, SNAPSHOT_FILENAME, UNSUPPORTED
from debox.runtime import Handler, HandlerContext, HandlerError, Outcome, Request
from debox.state.guard import ensure_outside_worktree

from .adapter import CATALOG, CONNECTION_TEST, PERMISSIONS, AdapterRegistry, DatabaseAdapter
from .catalog import OutputExistsError, SnapshotWriter
from .reports import FAILED, PASSED, SKIPPED

if TYPE_CHECKING:
    from debox.runtime import Dispatcher


def register(dispatcher: Dispatcher, adapters: AdapterRegistry) -> None:
    for cls in (ConnectionTestHandler, PermissionsHandler, CatalogHandler):
        dispatcher.register(cls.name, lambda cls=cls: cls(adapters), safety_tier=cls.safety_tier)


class DatabaseHandler(Handler):
    """Shared lifecycle for database handlers.

    State tracked across the lifecycle: the injected adapters and every connection
    this handler has open. Connections are closed at the end of each request and,
    if a request was interrupted, by ``on_shutdown``.
    """

    capability: ClassVar[str]
    extra_params: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, adapters: AdapterRegistry) -> None:
        super().__init__()
        self._adapters = adapters
        self._connections: list[Any] = []
        self._connections_lock = threading.Lock()

    @property
    def open_connections(self) -> int:
        return len(self._connections)

    def on_init(self, context: HandlerContext) -> None:
        if not any(a.capability(self.capability) for a in self._adapters):
            raise HandlerError(
                ErrorCategory.UNSUPPORTED,
                "NO_ADAPTER",
                f"No registered database adapter supports {self.name}.",
            )

    def on_shutdown(self) -> None:
        with self._connections_lock:
            connections, self._connections = self._connections, []
        for connection in connections:
            with contextlib.suppress(Exception):
                connection.close()

    # -- helpers for subclasses -------------------------------------------------------

    def _adapter(self, params: Mapping[str, Any]) -> tuple[DatabaseAdapter, Any]:
        """Resolve the adapter and its capability component, then check the driver."""
        platform = params.get("platform")
        if platform is not None and not isinstance(platform, str):
            raise HandlerError(
                ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", "platform must be a string"
            )
        adapter = self._adapters.get(platform)
        component = adapter.capability(self.capability)
        if component is None:
            raise HandlerError(
                ErrorCategory.UNSUPPORTED,
                "UNSUPPORTED_OPERATION",
                f"{self.name} is not supported for platform {adapter.platform!r}.",
            )
        unknown = set(params) - {"platform"} - adapter.connection_params - self.extra_params
        if unknown:
            raise HandlerError(
                ErrorCategory.INVALID_INPUT,
                "UNKNOWN_PARAMS",
                f"{self.name} does not accept: {', '.join(sorted(unknown))}",
            )
        adapter.check_driver()
        return adapter, component

    def _settings(self, adapter: DatabaseAdapter, params: Mapping[str, Any]) -> Any:
        connection_params = {k: v for k, v in params.items() if k in adapter.connection_params}
        return adapter.resolve_settings(connection_params)

    def _connect(self, adapter: DatabaseAdapter, settings: Any) -> Any:
        connection = adapter.connect(settings)
        with self._connections_lock:
            self._connections.append(connection)
        return connection

    def _release(self, connection: Any) -> None:
        with self._connections_lock:
            if connection in self._connections:
                self._connections.remove(connection)
        with contextlib.suppress(Exception):
            connection.close()


class ConnectionTestHandler(DatabaseHandler):
    name = "db.connection_test"
    safety_tier = "S1"  # metadata reads only
    capability = CONNECTION_TEST

    def on_handle(self, request: Request) -> Outcome:
        adapter, probe = self._adapter(request.params)
        settings = self._settings(adapter, request.params)
        report = probe.run(settings)

        metrics: dict[str, int | float] = {
            f"stages_{state}": sum(s.status == state for s in report.stages)
            for state in (PASSED, FAILED, SKIPPED)
        }
        for name in ("login", "round_trip"):
            stage = report.find(name)
            if stage is not None and stage.status == PASSED:
                metrics[f"{name}_ms"] = round(stage.duration_ms, 2)

        errs: tuple[Issue, ...] = ()
        failure = report.failure
        if failure is not None and failure.error is not None:
            errs = (
                failure.error.to_issue(
                    f"{failure.name.upper()}_FAILED", prefix=f"{failure.name} stage failed: "
                ),
            )
        return Outcome(
            status=Status.SUCCESS if report.ok else Status.FAILED,
            target=settings.result_target(),
            metrics=metrics,
            warnings=tuple(report.warnings),
            errors=errs,
            report={
                "connection": settings.target(),
                "stages": [s.as_dict() for s in report.stages],
            },
        )


class PermissionsHandler(DatabaseHandler):
    name = "db.permissions"
    safety_tier = "S1"  # metadata reads only
    capability = PERMISSIONS
    extra_params = frozenset({"tables", "routines", "required_privileges"})

    def on_handle(self, request: Request) -> Outcome:
        params = request.params
        adapter, inspector = self._adapter(params)
        try:
            requirements = inspector.parse_requirements(
                _strings(params, "tables"),
                _strings(params, "routines"),
                _strings(params, "required_privileges"),
            )
        except ValueError as exc:
            raise HandlerError(
                ErrorCategory.INVALID_INPUT, "INVALID_REQUIREMENT", str(exc)
            ) from exc
        settings = self._settings(adapter, params)
        target = settings.result_target()

        try:
            connection = self._connect(adapter, settings)
        except Exception as exc:  # noqa: BLE001 - classified by the adapter
            diagnosis = adapter.diagnose(exc, settings)
            return Outcome(
                status=Status.FAILED,
                target=target,
                errors=(diagnosis.to_issue("LOGIN_FAILED", prefix="login failed: "),),
            )
        try:
            report = inspector.collect(connection, requirements)
        except Exception as exc:  # noqa: BLE001
            diagnosis = adapter.diagnose(exc, settings)
            return Outcome(
                status=Status.FAILED,
                target=target,
                errors=(diagnosis.to_issue("COLLECTION_FAILED"),),
            )
        finally:
            self._release(connection)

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
        ) + tuple(report.warnings)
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


class CatalogHandler(DatabaseHandler):
    """Collect a normalized catalog snapshot.

    Besides connections, it tracks the snapshot being written: an interrupted run's
    staging directory is removed on shutdown, so no partial snapshot is left behind.
    """

    name = "db.catalog"
    safety_tier = "S1"  # metadata reads only
    capability = CATALOG
    extra_params = frozenset({"schemas", "output"})

    def __init__(self, adapters: AdapterRegistry) -> None:
        super().__init__(adapters)
        self._writer: SnapshotWriter | None = None

    def on_shutdown(self) -> None:
        super().on_shutdown()
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.discard()

    def on_handle(self, request: Request) -> Outcome:
        params = request.params
        adapter, collector = self._adapter(params)
        try:
            schemas = collector.parse_schemas(_strings(params, "schemas"))
        except ValueError as exc:
            raise HandlerError(ErrorCategory.INVALID_INPUT, "INVALID_SCHEMA", str(exc)) from exc
        destination = self._destination(params.get("output"), request.run_id)
        writer = SnapshotWriter(destination)
        try:
            writer.check_destination()
        except OutputExistsError as exc:
            raise HandlerError(ErrorCategory.INVALID_INPUT, "OUTPUT_EXISTS", str(exc)) from exc
        settings = self._settings(adapter, params)
        target = settings.result_target()
        collected_at = datetime.now(UTC)

        try:
            connection = self._connect(adapter, settings)
        except Exception as exc:  # noqa: BLE001 - classified by the adapter
            diagnosis = adapter.diagnose(exc, settings)
            return Outcome(
                status=Status.FAILED,
                target=target,
                errors=(diagnosis.to_issue("LOGIN_FAILED", prefix="login failed: "),),
            )
        try:
            collection = collector.collect(connection, schemas)
        except Exception as exc:  # noqa: BLE001
            diagnosis = adapter.diagnose(exc, settings)
            return Outcome(
                status=Status.FAILED,
                target=target,
                errors=(diagnosis.to_issue("COLLECTION_FAILED"),),
            )
        finally:
            self._release(connection)

        self._writer = writer
        try:
            snapshot = writer.write(
                collection,
                run_id=request.run_id,
                tool=self.name,
                tool_version=self.version,
                target=target,
                collected_at=collected_at,
            )
        except OSError as exc:
            writer.discard()
            raise HandlerError(
                ErrorCategory.EXECUTION,
                "OUTPUT_FAILED",
                f"Could not write the snapshot: {type(exc).__name__}",
            ) from exc
        finally:
            self._writer = None

        metrics: dict[str, int | float] = {f"{d.name}_rows": d.rows for d in snapshot.datasets}
        metrics["schemas"] = len(collection.scope.get("schemas", []))
        metrics["collection_errors"] = len(collection.collection_errors)
        warnings = tuple(
            Issue("COLLECTION_ERROR", f"{e['dataset']}: {e['source']}: {e['message']}")
            for e in collection.collection_errors
        ) + tuple(collection.warnings)

        objects = snapshot.coverage_of("objects")
        if objects is None or objects.status == DENIED:
            status = Status.FAILED
            errs: tuple[Issue, ...] = (
                Issue(
                    "CATALOG_UNAVAILABLE",
                    "The object inventory could not be read; see collection errors.",
                    ErrorCategory.PERMISSION,
                ),
            )
        else:
            errs = ()
            incomplete = any(
                c.status != COLLECTED for c in snapshot.coverage if c.status != UNSUPPORTED
            )
            status = Status.PARTIAL if incomplete else Status.SUCCESS

        artifacts = (Artifact("catalog_snapshot", "json", SNAPSHOT_FILENAME),) + tuple(
            Artifact("catalog_dataset", snapshot.format, d.file.path) for d in snapshot.datasets
        )
        return Outcome(
            status=status,
            target=target,
            metrics=metrics,
            warnings=warnings,
            errors=errs,
            artifacts=artifacts,
            report={
                "connection": settings.target(),
                "output": str(destination),
                "snapshot_id": snapshot.snapshot_id,
                "scope": snapshot.scope,
                "system": snapshot.system,
                "datasets": {d.name: d.rows for d in snapshot.datasets},
                "coverage": [c.to_dict() for c in snapshot.coverage],
                "collection_errors": list(snapshot.collection_errors),
            },
        )

    def _destination(self, output: Any, run_id: str) -> Path:
        if output is not None:
            if not isinstance(output, str | os.PathLike) or not str(output):
                raise HandlerError(
                    ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", "output must be a path"
                )
            return ensure_outside_worktree(Path(output).expanduser().resolve())
        home = self.context.settings.get("home") or os.environ.get("DEBOX_HOME") or "~/.debox"
        return (Path(home).expanduser() / "artifacts" / "catalog" / run_id).resolve()


def _strings(params: Mapping[str, Any], key: str) -> list[str]:
    value = params.get(key) or []
    if isinstance(value, str) or not all(isinstance(v, str) for v in value):
        raise HandlerError(
            ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", f"{key} must be a list of strings"
        )
    return list(value)
