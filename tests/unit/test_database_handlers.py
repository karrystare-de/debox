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
    DdlHandler,
    ExtractHandler,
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

    def resolve_settings(self, params, *, secret=None, prompt=True):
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


# -- extract -------------------------------------------------------------------------


class FakeReader:
    """Yields ``batches`` of ``rows`` int64 rows each, optionally failing after some."""

    def __init__(self, batches=3, rows=2, fail_after=None, error=None, plan_error=None):
        self.batches_n, self.rows, self.fail_after = batches, rows, fail_after
        self.error = error or RuntimeError("ORA-03113 end-of-file")
        self.plan_error = plan_error
        self.planned = None
        self.closed = False
        self.cancelled = False

    def _plan(self, sql, binds, pushed):
        import pyarrow as pa

        from debox.contracts import ColumnSchema
        from debox.modules.database import ExtractPlan

        if self.plan_error:
            raise self.plan_error
        schema = pa.schema([("ID", pa.int64())])
        plan = ExtractPlan(
            sql=sql,
            binds=binds,
            columns=(ColumnSchema("ID", "int64", "NUMBER(10,0)", False),),
            schema=schema,
            fetch_schema=schema,
            warnings=(Issue("UNCONSTRAINED_NUMBER", "X: note"),),
            limit_pushed_down=pushed,
        )
        self.planned = plan
        return plan

    def plan_table(self, connection, table, *, columns, exclude, where, binds, limit, options):
        self.table_args = dict(table=table, where=where, limit=limit, options=options)
        return self._plan(f"SELECT * FROM {table}", {**binds, "debox_limit": limit}, True)

    def plan_query(self, connection, sql, *, binds, options):
        return self._plan(sql, dict(binds), False)

    def batches(self, connection, plan, size):
        import pyarrow as pa

        try:
            for i in range(self.batches_n):
                if self.fail_after is not None and i >= self.fail_after:
                    raise self.error
                start = i * self.rows
                yield pa.table({"ID": pa.array(range(start, start + self.rows), pa.int64())})
        finally:
            self.closed = True

    def cancel(self, connection):
        self.cancelled = True


def extract_handler(tmp_path, monkeypatch, reader=None):
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    adapter = FakeAdapter()
    adapter.extract = reader or FakeReader()
    return started(ExtractHandler(AdapterRegistry([adapter]))), adapter


def extract(handler, **params):
    base = dict(platform="fake", user="u", dataset="customers", table="APP.CUSTOMERS")
    base.update(params)
    return handler.handle(request("db.extract", **base))


def test_extract_publishes_a_verified_parquet_version(tmp_path, monkeypatch):
    import pyarrow.parquet as pq

    from debox.contracts import DatasetManifest

    handler, adapter = extract_handler(tmp_path, monkeypatch)
    outcome = extract(
        handler, binds={"d": "secret-bind-value"}, run_date="2026-12-04", profile="dev"
    )
    assert outcome.status is Status.SUCCESS
    assert outcome.metrics["rows"] == 6
    assert [w.code for w in outcome.warnings] == ["UNCONSTRAINED_NUMBER"]
    final = tmp_path / "home" / "datasets" / "customers" / outcome.report["version_id"]
    assert outcome.report["path"] == str(final.resolve())
    assert outcome.artifacts[0].path == f"datasets/customers/{outcome.report['version_id']}"
    manifest = DatasetManifest.load(final / "manifest.json")
    assert manifest.verify(final) == []
    assert manifest.row_count == 6 and manifest.columns[0].native_type == "NUMBER(10,0)"
    assert manifest.source.connection == "dev" and manifest.source.run_date == "2026-12-04"
    assert len(manifest.source.query_hash) == 64
    assert "secret-bind-value" not in (final / "manifest.json").read_text()
    assert pq.read_table(final / "part-0000.parquet").column("ID").to_pylist() == list(range(6))
    assert adapter.extract.table_args["limit"] == 1_000_001
    assert adapter.connections[0].closed and adapter.extract.closed


def test_extract_truncates_at_max_rows_and_reports_partial(tmp_path, monkeypatch):
    import pyarrow.parquet as pq

    handler, adapter = extract_handler(tmp_path, monkeypatch)
    outcome = extract(handler, max_rows=3)
    assert outcome.status is Status.PARTIAL
    assert outcome.report["truncated"] and outcome.report["row_count"] == 3
    assert "TRUNCATED" in [w.code for w in outcome.warnings]
    assert pq.read_table(outcome.report["path"] + "/part-0000.parquet").num_rows == 3
    assert adapter.extract.closed  # the generator was closed early
    assert adapter.extract.table_args["limit"] == 4


def test_extract_with_zero_rows_publishes_an_empty_typed_file(tmp_path, monkeypatch):
    import pyarrow.parquet as pq

    handler, _ = extract_handler(tmp_path, monkeypatch, FakeReader(batches=0))
    outcome = extract(handler)
    assert outcome.status is Status.SUCCESS and outcome.report["row_count"] == 0
    assert str(pq.read_schema(outcome.report["path"] + "/part-0000.parquet").field("ID").type) == (
        "int64"
    )


def test_extract_failure_mid_stream_publishes_nothing(tmp_path, monkeypatch):
    handler, adapter = extract_handler(tmp_path, monkeypatch, FakeReader(fail_after=2))
    outcome = extract(handler)
    assert outcome.status is Status.FAILED
    assert outcome.errors[0].code == "FAKE-1"
    datasets = tmp_path / "home" / "datasets"
    assert not (datasets / "customers").exists()
    assert list((datasets / ".staging").iterdir()) == []
    assert adapter.connections[0].closed and handler.open_connections == 0


def test_extract_dry_run_fetches_nothing_and_lists_bind_names_only(tmp_path, monkeypatch):
    handler, adapter = extract_handler(tmp_path, monkeypatch)
    outcome = extract(handler, dry_run=True, where="ccy = :ccy", binds={"ccy": "GBP"})
    assert outcome.status is Status.SUCCESS
    assert outcome.report["bind_names"] == ["ccy", "debox_limit"]
    assert "GBP" not in str(outcome.report)
    assert outcome.report["columns"][0]["name"] == "ID"
    assert not (tmp_path / "home" / "datasets").exists()
    assert not adapter.extract.closed  # batches never started


def test_extract_query_mode_and_reader_errors_map_to_categories(tmp_path, monkeypatch):
    from debox.modules.database import UnsupportedColumnsError

    handler, _ = extract_handler(tmp_path, monkeypatch)
    outcome = extract(handler, table=None, sql="SELECT 1 AS id FROM dual", max_rows=4)
    assert outcome.status is Status.PARTIAL and not outcome.report["limit_pushed_down"]

    for error, code in [
        (UnsupportedColumnsError({"SHAPE": "OBJECT"}), "UNSUPPORTED_COLUMN_TYPE"),
        (ValueError("No column named 'X' in the table."), "INVALID_EXTRACT"),
    ]:
        handler, _ = extract_handler(tmp_path, monkeypatch, FakeReader(plan_error=error))
        with pytest.raises(HandlerError) as exc:
            extract(handler)
        assert exc.value.code == code
    handler, _ = extract_handler(tmp_path, monkeypatch, FakeReader(plan_error=RuntimeError("x")))
    assert extract(handler).errors[0].code == "FAKE-1"


@pytest.mark.parametrize(
    "params",
    [
        {"dataset": None},
        {"dataset": "Bad Name"},
        {"sql": "SELECT 1 FROM dual"},  # both table and sql
        {"table": None},  # neither
        {"table": None, "sql": "SELECT 1 FROM dual", "where": "x = 1"},
        {"binds": {"1bad": "x"}},
        {"binds": {"x": ["list"]}},
        {"max_rows": 0},
        {"max_rows": True},
        {"dry_run": "yes"},
    ],
)
def test_extract_rejects_bad_params_before_connecting(tmp_path, monkeypatch, params):
    handler, adapter = extract_handler(tmp_path, monkeypatch)
    base = dict(platform="fake", user="u", dataset="customers", table="APP.CUSTOMERS")
    base.update(params)
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("db.extract", **{k: v for k, v in base.items() if v is not None}))
    assert exc.value.category is ErrorCategory.INVALID_INPUT
    assert adapter.connections == []


def test_extract_refuses_when_the_disk_budget_is_short(tmp_path, monkeypatch):
    handler, adapter = extract_handler(tmp_path, monkeypatch)
    with pytest.raises(HandlerError) as exc:
        extract(handler, max_bytes=2**62)
    assert exc.value.code == "DISK_BUDGET" and adapter.connections == []


def test_extract_shutdown_cancels_a_running_fetch_and_discards_staging(tmp_path, monkeypatch):
    from debox.datasets.publish import DatasetWriter

    handler, adapter = extract_handler(tmp_path, monkeypatch)
    connection = adapter.connect(None)
    handler._connections.append(connection)
    handler._fetching = (adapter.extract, connection)
    handler._writer = DatasetWriter(tmp_path / "home", "customers", "r1")
    handler.shutdown()
    assert adapter.extract.cancelled and connection.closed
    assert list((tmp_path / "home" / "datasets" / ".staging").iterdir()) == []


def test_extract_cli_maps_arguments(tmp_path, monkeypatch):
    from debox.cli import build_parser

    sql = tmp_path / "q.sql"
    sql.write_text("SELECT 1 FROM dual;\n")
    args = build_parser().parse_args(
        [
            "db",
            "extract",
            "--platform",
            "oracle",
            "--sql-file",
            str(sql),
            "--dataset",
            "d",
            "--bind",
            "a=1",
            "--bind",
            "b=x=y",
            "--max-rows",
            "5",
            "--dry-run",
        ]
    )
    operation, params = args.build(args)
    assert operation == "db.extract"
    assert params["sql"] == "SELECT 1 FROM dual"
    assert params["binds"] == {"a": "1", "b": "x=y"}
    assert params["max_rows"] == 5 and params["dry_run"] is True
    assert "table" not in params


# -- ddl -----------------------------------------------------------------------------


class FakeExporter:
    def __init__(self, denied=(), list_error=None):
        from debox.modules.database import DdlObject

        self.table = DdlObject("APP", "TABLE", "T", 1)
        self.view = DdlObject("APP", "VIEW", "V", 2)
        self.denied = set(denied)
        self.list_error = list_error

    def parse_schemas(self, schemas):
        if any(not s.isidentifier() for s in schemas):
            raise ValueError("bad schema")
        return tuple(s.upper() for s in schemas)

    def list_objects(self, connection, schemas):
        if self.list_error:
            raise self.list_error
        return [self.view, self.table], [(self.view, self.table)]

    def ddl(self, connection, obj):
        if obj.name in self.denied:
            raise PermissionError("ORA-31603 not found")
        return f"CREATE {obj.object_type} {obj.name};\n"


def ddl_handler(tmp_path, monkeypatch, exporter=None):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    adapter = FakeAdapter()
    adapter.ddl = exporter or FakeExporter()
    return started(DdlHandler(AdapterRegistry([adapter]))), adapter


def test_ddl_writes_files_in_dependency_order(tmp_path, monkeypatch):
    from debox.contracts import DatasetManifest

    handler, adapter = ddl_handler(tmp_path, monkeypatch)
    outcome = handler.handle(request("db.ddl", platform="fake", user="u", schemas=["app"]))
    assert outcome.status is Status.SUCCESS
    final = tmp_path / "home" / "datasets" / "ddl" / outcome.report["version_id"]
    assert (final / "order.txt").read_text().splitlines() == [
        "ddl/APP/TABLE/T.sql",
        "ddl/APP/VIEW/V.sql",
    ]
    assert (final / "ddl/APP/VIEW/V.sql").read_text() == "CREATE VIEW V;\n"
    manifest = DatasetManifest.load(final / "manifest.json")
    assert manifest.verify(final) == [] and manifest.format == "sql" and manifest.row_count == 2
    assert outcome.report["by_type"] == {"TABLE": 1, "VIEW": 1}
    assert adapter.connections[0].closed


def test_ddl_denied_objects_make_a_partial_result(tmp_path, monkeypatch):
    handler, _ = ddl_handler(tmp_path, monkeypatch, FakeExporter(denied={"V"}))
    outcome = handler.handle(request("db.ddl", platform="fake", user="u", dataset="app.ddl"))
    assert outcome.status is Status.PARTIAL
    assert outcome.report["failed"] == [{"object": "APP.V (VIEW)", "code": "FAKE-1"}]
    assert outcome.warnings[0].message.startswith("APP.V (VIEW): ")


def test_ddl_with_nothing_readable_fails_and_publishes_nothing(tmp_path, monkeypatch):
    handler, _ = ddl_handler(tmp_path, monkeypatch, FakeExporter(denied={"T", "V"}))
    outcome = handler.handle(request("db.ddl", platform="fake", user="u"))
    assert outcome.status is Status.FAILED
    assert outcome.errors[0].code == "DDL_UNAVAILABLE"
    assert outcome.errors[0].category is ErrorCategory.PERMISSION
    datasets = tmp_path / "home" / "datasets"
    assert not (datasets / "ddl").exists() and list((datasets / ".staging").iterdir()) == []


def test_ddl_rejects_bad_input_and_reports_listing_failures(tmp_path, monkeypatch):
    handler, adapter = ddl_handler(tmp_path, monkeypatch)
    for params, code in [
        ({"schemas": ["a;b"]}, "INVALID_SCHEMA"),
        ({"dataset": "Bad"}, "BAD_DATASET_NAME"),
    ]:
        with pytest.raises(HandlerError) as exc:
            handler.handle(request("db.ddl", platform="fake", user="u", **params))
        assert exc.value.code == code
    assert adapter.connections == []
    handler, _ = ddl_handler(tmp_path, monkeypatch, FakeExporter(list_error=RuntimeError("x")))
    assert handler.handle(request("db.ddl", platform="fake", user="u")).errors[0].code == "FAKE-1"


def test_extract_reports_progress_after_each_batch(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    adapter = FakeAdapter()
    adapter.extract = FakeReader(batches=3, rows=2)
    seen = []
    handler = ExtractHandler(AdapterRegistry([adapter]))
    handler.init(HandlerContext(progress=lambda **counters: seen.append(counters)))
    assert extract(handler).status is Status.SUCCESS
    assert [c["rows"] for c in seen] == [2, 4, 6]
    assert all(c["arrow_bytes"] > 0 for c in seen)


def test_extract_indexes_the_published_version(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    from debox.datasets.registry import DatasetIndexer

    home = tmp_path / "home"
    monkeypatch.setenv("DEBOX_HOME", str(home))
    adapter = FakeAdapter()
    adapter.extract = FakeReader()
    handler = started(ExtractHandler(AdapterRegistry([adapter]), None, DatasetIndexer()))
    outcome = extract(handler)
    assert outcome.status is Status.SUCCESS
    assert "INDEX_FAILED" not in [w.code for w in outcome.warnings]
    with build_dispatcher({"home": str(home)}, adapters=AdapterRegistry([])) as d:
        shown = d.dispatch("dataset.show", {"dataset": "customers@1"})
    assert shown.report["version_id"] == outcome.report["version_id"]


def test_an_index_failure_keeps_the_version_and_warns(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")

    class Broken:
        def index(self, settings, directory):
            raise OSError("disk full")

    handler, adapter = extract_handler(tmp_path, monkeypatch)
    handler = started(ExtractHandler(AdapterRegistry([adapter]), None, Broken()))
    outcome = extract(handler)
    assert outcome.status is Status.SUCCESS
    (warning,) = [w for w in outcome.warnings if w.code == "INDEX_FAILED"]
    assert "disk full" not in warning.message
    assert (tmp_path / "home" / "datasets" / "customers").is_dir()
