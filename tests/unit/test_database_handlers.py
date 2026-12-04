"""Database handlers with an injected fake adapter: no driver or database needed.

Unit tests may drive handlers directly; everything else goes through the Dispatcher.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from debox.contracts import (
    CatalogSnapshot,
    Coverage,
    ErrorCategory,
    ExitCode,
    Issue,
    Status,
    Target,
)
from debox.handlers import build_dispatcher
from debox.modules.database import (
    AdapterRegistry,
    ConnectionReport,
    DatabaseAdapter,
    Diagnosis,
    Observation,
    PermissionRequirements,
    PermissionsReport,
    Stage,
)
from debox.modules.database.catalog import CatalogCollection, SnapshotWriter
from debox.modules.database.handlers import (
    CatalogHandler,
    ConnectionTestHandler,
    PermissionsHandler,
)
from debox.runtime import HandlerContext, HandlerError, HandlerState, Request


@dataclass
class FakeSettings:
    user: str
    profile: str | None = None
    secret: str = field(default="s3cret", repr=False)

    def target(self) -> dict:
        return {"platform": "fake", "user": self.user}

    def result_target(self) -> Target:
        return Target(platform="fake", schema=self.user)


class FakeConnection:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeProbe:
    def __init__(self, stages, warnings=()):
        self.stages = stages
        self.warnings = list(warnings)

    def run(self, settings):
        return ConnectionReport(list(self.stages), warnings=self.warnings)


class FakeInspector:
    def __init__(self, report=None, error=None):
        self.report = report
        self.error = error
        self.seen = None

    def parse_requirements(self, tables, routines, privileges):
        if any(";" in t for t in tables):
            raise ValueError("bad table name")
        return PermissionRequirements(tuple(tables), tuple(routines), tuple(privileges))

    def collect(self, connection, requirements):
        self.seen = (connection, requirements)
        if self.error:
            raise self.error
        return self.report


class FakeAdapter(DatabaseAdapter):
    platform = "fake"
    connection_params = frozenset({"user", "profile"})

    def __init__(self, *, probe=None, inspector=None, driver=True, login_error=None):
        self.connection_probe = probe
        self.permissions = inspector
        self.driver = driver
        self.login_error = login_error
        self.connections: list[FakeConnection] = []

    def check_driver(self):
        if not self.driver:
            raise HandlerError(ErrorCategory.UNSUPPORTED, "DRIVER_MISSING", "no fake driver")

    def resolve_settings(self, params):
        if not params.get("user"):
            raise HandlerError(ErrorCategory.INVALID_INPUT, "INVALID_SETTINGS", "no user")
        return FakeSettings(user=params["user"], profile=params.get("profile"))

    def connect(self, settings):
        if self.login_error:
            raise self.login_error
        conn = FakeConnection()
        self.connections.append(conn)
        return conn

    def diagnose(self, exc, settings=None):
        message = str(exc)
        if settings is not None:
            message = message.replace(settings.secret, "***")
        return Diagnosis("FAKE-1", "authentication", message, "check the password")


def permissions_report(**overrides):
    values = dict(
        identity={"session_user": "U"},
        roles=[{"role": "R"}],
        session_roles=["R"],
        system_privileges=[],
        session_privileges=["CREATE SESSION"],
        object_privileges=[],
        observations=[Observation("select_table", "supported", target="T")],
    )
    values.update(overrides)
    return PermissionsReport(**values)


def request(operation, **params):
    return Request(operation=operation, run_id="r1", params=params)


def started(handler):
    handler.init(HandlerContext())
    return handler


# -- registry ------------------------------------------------------------------------


def test_registry_rejects_missing_and_unknown_platforms():
    registry = AdapterRegistry([FakeAdapter()])
    with pytest.raises(HandlerError) as missing:
        registry.get(None)
    assert missing.value.category is ErrorCategory.INVALID_INPUT
    with pytest.raises(HandlerError) as unknown:
        registry.get("db2")
    assert unknown.value.category is ErrorCategory.UNSUPPORTED
    assert "fake" in unknown.value.message
    with pytest.raises(ValueError):
        registry.add(FakeAdapter())


def test_init_refuses_when_no_adapter_supports_the_operation():
    handler = ConnectionTestHandler(AdapterRegistry([FakeAdapter()]))
    with pytest.raises(HandlerError) as exc:
        handler.init(HandlerContext())
    assert exc.value.code == "NO_ADAPTER"
    assert handler.state is HandlerState.FAILED


# -- connection test -----------------------------------------------------------------


def test_connection_test_success_builds_metrics_and_passes_adapter_warnings():
    probe = FakeProbe(
        [Stage("login", "passed", 12.345), Stage("round_trip", "passed", 1.0)],
        warnings=[Issue("SOMETHING_ODD", "noted")],
    )
    handler = started(ConnectionTestHandler(AdapterRegistry([FakeAdapter(probe=probe)])))
    outcome = handler.handle(request("db.connection_test", platform="fake", user="u"))
    assert outcome.status is Status.SUCCESS
    assert outcome.metrics == {
        "stages_passed": 2,
        "stages_failed": 0,
        "stages_skipped": 0,
        "login_ms": 12.35,
        "round_trip_ms": 1.0,
    }
    assert outcome.warnings == (Issue("SOMETHING_ODD", "noted"),)
    assert outcome.target == Target(platform="fake", schema="u")
    assert outcome.report["connection"] == {"platform": "fake", "user": "u"}
    handler.shutdown()
    assert handler.state is HandlerState.STOPPED


def test_failed_stage_becomes_a_categorized_error():
    diagnosis = Diagnosis("FAKE-9", "network", "no route", None)
    probe = FakeProbe([Stage("tcp", "failed", error=diagnosis), Stage("login", "skipped")])
    handler = started(ConnectionTestHandler(AdapterRegistry([FakeAdapter(probe=probe)])))
    outcome = handler.handle(request("db.connection_test", platform="fake", user="u"))
    assert outcome.status is Status.FAILED
    assert outcome.errors == (
        Issue("FAKE-9", "tcp stage failed: no route", ErrorCategory.EXECUTION),
    )


def test_missing_driver_is_unsupported_per_request():
    adapter = FakeAdapter(probe=FakeProbe([]), driver=False)
    handler = started(ConnectionTestHandler(AdapterRegistry([adapter])))
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("db.connection_test", platform="fake", user="u"))
    assert exc.value.code == "DRIVER_MISSING"
    assert handler.state is HandlerState.READY


def test_unknown_params_are_rejected_before_settings():
    handler = started(ConnectionTestHandler(AdapterRegistry([FakeAdapter(probe=FakeProbe([]))])))
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("db.connection_test", platform="fake", user="u", password="x"))
    assert exc.value.code == "UNKNOWN_PARAMS"
    assert exc.value.category is ErrorCategory.INVALID_INPUT


def test_capability_missing_for_platform_is_unsupported():
    class Other(FakeAdapter):
        platform = "other"

    registry = AdapterRegistry([FakeAdapter(probe=FakeProbe([])), Other()])
    handler = started(ConnectionTestHandler(registry))
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("db.connection_test", platform="other", user="u"))
    assert exc.value.code == "UNSUPPORTED_OPERATION"
    assert exc.value.category is ErrorCategory.UNSUPPORTED
    handler.shutdown()


# -- permissions ---------------------------------------------------------------------


def test_permissions_success_closes_its_connection():
    inspector = FakeInspector(report=permissions_report())
    adapter = FakeAdapter(inspector=inspector)
    handler = started(PermissionsHandler(AdapterRegistry([adapter])))
    outcome = handler.handle(
        request("db.permissions", platform="fake", user="u", tables=["A.B"], routines=["P"])
    )
    assert outcome.status is Status.SUCCESS
    assert outcome.metrics["capabilities_supported"] == 1
    assert inspector.seen[1] == PermissionRequirements(("A.B",), ("P",), ())
    assert adapter.connections[0].closed
    assert handler.open_connections == 0
    handler.shutdown()


def test_permissions_missing_privilege_fails_with_permission_category():
    report = permissions_report(
        missing=[{"type": "object", "privilege": "SELECT", "object": "A.B"}],
        warnings=[Issue("LIMITED_CATALOG_VISIBILITY", "limited")],
    )
    handler = started(
        PermissionsHandler(AdapterRegistry([FakeAdapter(inspector=FakeInspector(report))]))
    )
    outcome = handler.handle(request("db.permissions", platform="fake", user="u"))
    assert outcome.status is Status.FAILED
    assert outcome.errors[0] == Issue(
        "MISSING_PRIVILEGE", "Missing SELECT on A.B", ErrorCategory.PERMISSION
    )
    assert [w.code for w in outcome.warnings] == ["LIMITED_CATALOG_VISIBILITY"]


def test_permissions_collection_errors_make_a_partial_result():
    report = permissions_report(
        collection_errors=[{"source": "VIEW_X", "message": "denied", "category": "permission"}]
    )
    handler = started(
        PermissionsHandler(AdapterRegistry([FakeAdapter(inspector=FakeInspector(report))]))
    )
    outcome = handler.handle(request("db.permissions", platform="fake", user="u"))
    assert outcome.status is Status.PARTIAL
    assert outcome.warnings[0] == Issue("COLLECTION_ERROR", "VIEW_X: denied")


def test_login_failure_is_diagnosed_by_the_adapter_and_scrubbed():
    adapter = FakeAdapter(
        inspector=FakeInspector(permissions_report()),
        login_error=RuntimeError("login refused for s3cret"),
    )
    handler = started(PermissionsHandler(AdapterRegistry([adapter])))
    outcome = handler.handle(request("db.permissions", platform="fake", user="u"))
    assert outcome.status is Status.FAILED
    assert outcome.errors[0].code == "FAKE-1"
    assert outcome.errors[0].category is ErrorCategory.PERMISSION
    assert "s3cret" not in outcome.errors[0].message
    assert handler.open_connections == 0


def test_collect_failure_still_releases_the_connection():
    adapter = FakeAdapter(inspector=FakeInspector(error=RuntimeError("boom")))
    handler = started(PermissionsHandler(AdapterRegistry([adapter])))
    outcome = handler.handle(request("db.permissions", platform="fake", user="u"))
    assert outcome.status is Status.FAILED
    assert adapter.connections[0].closed
    assert handler.open_connections == 0


def test_shutdown_closes_a_connection_left_open():
    adapter = FakeAdapter(inspector=FakeInspector(permissions_report()))
    handler = started(PermissionsHandler(AdapterRegistry([adapter])))
    connection = handler._connect(adapter, FakeSettings("u"))  # as if interrupted mid-request
    assert handler.open_connections == 1
    handler.shutdown()
    assert connection.closed
    assert handler.state is HandlerState.STOPPED


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"tables": "A.B"}, "INVALID_PARAMS"),
        ({"tables": ["a;b"]}, "INVALID_REQUIREMENT"),
        ({"platform": 3}, "INVALID_PARAMS"),
    ],
)
def test_permissions_rejects_bad_requirements(params, code):
    handler = started(PermissionsHandler(AdapterRegistry([FakeAdapter(inspector=FakeInspector())])))
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("db.permissions", **{"platform": "fake", "user": "u", **params}))
    assert exc.value.code == code


# -- through the dispatcher, with injected adapters ----------------------------------


def test_dispatcher_uses_injected_adapters():
    probe = FakeProbe([Stage("login", "passed", 1.0)])
    adapters = AdapterRegistry([FakeAdapter(probe=probe, inspector=FakeInspector())])
    with build_dispatcher(adapters=adapters) as dispatcher:
        out = dispatcher.dispatch("db.connection_test", {"platform": "fake", "user": "u"})
        unknown = dispatcher.dispatch("db.connection_test", {"platform": "nope", "user": "u"})
        listed = dispatcher.dispatch("system.operations")
    assert out.result.status is Status.SUCCESS
    assert out.result.tool == "db.connection_test"
    assert unknown.result.exit_code is ExitCode.UNSUPPORTED
    assert listed.report["platforms"] == {"fake": ["connection_test", "permissions"]}
    assert "db.catalog" in listed.report["operations"]


# -- catalog -------------------------------------------------------------------------


class FakeCollector:
    def __init__(self, coverage_status="collected", error=None):
        self.coverage_status = coverage_status
        self.error = error

    def parse_schemas(self, schemas):
        if any(not s.isidentifier() for s in schemas):
            raise ValueError("bad schema")
        return tuple(s.upper() for s in schemas)

    def collect(self, connection, schemas):
        if self.error:
            raise self.error
        coverage = [Coverage("objects", self.coverage_status, ("CAT",))]
        errors = []
        if self.coverage_status != "collected":
            errors.append({"dataset": "objects", "source": "CAT", "message": "denied"})
        return CatalogCollection(
            scope={"schemas": list(schemas) or ["APP"]},
            rows={"objects": [{"schema": "APP", "name": "T", "object_type": "table"}]},
            coverage=coverage,
            collection_errors=errors,
            warnings=[Issue("LIMITED_CATALOG_VISIBILITY", "limited")],
        )


def catalog_handler(collector=None, **adapter_kwargs):
    adapter = FakeAdapter(**adapter_kwargs)
    adapter.catalog = collector or FakeCollector()
    return started(CatalogHandler(AdapterRegistry([adapter]))), adapter


def test_catalog_writes_a_snapshot_and_reports_coverage(tmp_path):
    handler, adapter = catalog_handler()
    out = tmp_path / "snap"
    outcome = handler.handle(
        request("db.catalog", platform="fake", user="u", schemas=["app"], output=str(out))
    )
    assert outcome.status is Status.SUCCESS
    assert outcome.metrics["objects_rows"] == 1
    assert outcome.metrics["schemas"] == 1
    assert outcome.report["output"] == str(out.resolve())
    assert outcome.report["scope"] == {"schemas": ["APP"]}
    assert [w.code for w in outcome.warnings] == ["LIMITED_CATALOG_VISIBILITY"]
    assert outcome.artifacts[0].path == "snapshot.json"
    snapshot = CatalogSnapshot.load(out)
    assert snapshot.verify(out) == []
    assert snapshot.snapshot_id == "r1"
    assert adapter.connections[0].closed and handler.open_connections == 0
    handler.shutdown()


def test_catalog_partial_coverage_is_a_partial_result(tmp_path):
    handler, _ = catalog_handler(FakeCollector("partial"))
    outcome = handler.handle(
        request("db.catalog", platform="fake", user="u", output=str(tmp_path / "s"))
    )
    assert outcome.status is Status.PARTIAL
    assert outcome.warnings[0].code == "COLLECTION_ERROR"


def test_catalog_without_an_object_inventory_fails_with_permission(tmp_path):
    handler, _ = catalog_handler(FakeCollector("denied"))
    outcome = handler.handle(
        request("db.catalog", platform="fake", user="u", output=str(tmp_path / "s"))
    )
    assert outcome.status is Status.FAILED
    assert outcome.errors[0].code == "CATALOG_UNAVAILABLE"
    assert outcome.errors[0].category is ErrorCategory.PERMISSION
    # The snapshot is still written, so coverage and errors can be inspected.
    assert (tmp_path / "s" / "snapshot.json").exists()


def test_catalog_refuses_a_non_empty_output_before_connecting(tmp_path):
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "x").write_text("x")
    handler, adapter = catalog_handler()
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("db.catalog", platform="fake", user="u", output=str(tmp_path / "s")))
    assert exc.value.code == "OUTPUT_EXISTS"
    assert adapter.connections == []


def test_catalog_rejects_bad_schema_names(tmp_path):
    handler, _ = catalog_handler()
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("db.catalog", platform="fake", user="u", schemas=["a;b"]))
    assert exc.value.code == "INVALID_SCHEMA"


def test_catalog_default_output_is_under_debox_home(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path))
    handler, _ = catalog_handler()
    outcome = handler.handle(request("db.catalog", platform="fake", user="u"))
    expected = tmp_path / "artifacts" / "catalog" / "r1"
    assert outcome.report["output"] == str(expected.resolve())
    assert (expected / "snapshot.json").exists()


def test_catalog_collect_failure_writes_nothing(tmp_path):
    handler, adapter = catalog_handler(FakeCollector(error=RuntimeError("boom")))
    outcome = handler.handle(
        request("db.catalog", platform="fake", user="u", output=str(tmp_path / "s"))
    )
    assert outcome.status is Status.FAILED
    assert not (tmp_path / "s").exists()
    assert adapter.connections[0].closed


def test_catalog_shutdown_discards_an_interrupted_snapshot(tmp_path):
    handler, _ = catalog_handler()
    writer = SnapshotWriter(tmp_path / "s")
    writer.staging = tmp_path / ".s.r1.partial"
    writer.staging.mkdir()
    handler._writer = writer  # as if interrupted while writing
    handler.shutdown()
    assert list(tmp_path.iterdir()) == []
    assert handler.state is HandlerState.STOPPED


def test_catalog_refuses_an_output_inside_a_git_worktree(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    handler, adapter = catalog_handler()
    with pytest.raises(HandlerError) as exc:
        handler.handle(
            request("db.catalog", platform="fake", user="u", output=str(tmp_path / "repo" / "s"))
        )
    assert exc.value.code == "PATH_IN_SOURCE_TREE"
    assert adapter.connections == []


def test_database_operations_declare_and_report_safety_tiers():
    dispatcher = build_dispatcher(adapters=AdapterRegistry([FakeAdapter()]))
    with dispatcher:
        out = dispatcher.dispatch("system.operations")
    tiers = out.report["safety_tiers"]
    assert tiers["db.connection_test"] == tiers["db.permissions"] == tiers["db.catalog"] == "S1"
    assert out.result.safety_tier is None  # system.operations is local introspection only
