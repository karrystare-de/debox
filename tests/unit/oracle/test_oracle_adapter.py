"""The Oracle adapter behind the database interface."""

import builtins

import pytest

from debox.contracts import ErrorCategory, Status
from debox.modules.database import AdapterRegistry
from debox.modules.database.handlers import ConnectionTestHandler, PermissionsHandler
from debox.modules.database.types.oracle.adapter import OracleAdapter
from debox.runtime import HandlerContext, HandlerError, Request


def request(operation, **params):
    return Request(operation=operation, run_id="r1", params={"platform": "oracle", **params})


def started(handler_cls):
    handler = handler_cls(AdapterRegistry([OracleAdapter()]))
    handler.init(HandlerContext())
    return handler


def test_missing_driver_is_unsupported(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "oracledb":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(HandlerError) as exc:
        OracleAdapter().check_driver()
    assert exc.value.category is ErrorCategory.UNSUPPORTED
    assert exc.value.code == "DRIVER_MISSING"


def test_settings_errors_are_invalid_input(monkeypatch):
    monkeypatch.delenv("DEBOX_ORACLE_DSN", raising=False)
    with pytest.raises(HandlerError) as exc:
        OracleAdapter().resolve_settings({"user": "u"})
    assert exc.value.code == "INVALID_SETTINGS"
    assert exc.value.category is ErrorCategory.INVALID_INPUT


def test_settings_give_a_safe_result_target(monkeypatch):
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "pw")
    settings = OracleAdapter().resolve_settings({"dsn": "db:1521/svc", "user": "scott"})
    target = settings.result_target()
    assert (target.platform, target.catalog, target.schema) == ("oracle", "svc", "SCOTT")


def test_alias_login_failure_is_a_failed_outcome(monkeypatch):
    oracledb = pytest.importorskip("oracledb")

    def refuse(**params):
        raise oracledb.DatabaseError("ORA-01017: invalid credential or not authorized")

    monkeypatch.setattr(oracledb, "connect", refuse)
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "pw-not-in-output")
    handler = started(ConnectionTestHandler)
    outcome = handler.handle(request("db.connection_test", dsn="ALIAS", user="scott"))
    assert outcome.status is Status.FAILED
    assert outcome.errors[0].code == "ORA-01017"
    assert outcome.errors[0].category is ErrorCategory.PERMISSION
    assert "pw-not-in-output" not in str(outcome)
    handler.shutdown()


def test_permissions_login_failure_scrubs_the_password(monkeypatch):
    oracledb = pytest.importorskip("oracledb")

    def refuse(**params):
        raise oracledb.DatabaseError(f"ORA-01017: rejected {params['password']}")

    monkeypatch.setattr(oracledb, "connect", refuse)
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "pw-not-in-output")
    handler = started(PermissionsHandler)
    outcome = handler.handle(request("db.permissions", dsn="db/svc", user="scott"))
    assert outcome.errors[0].code == "ORA-01017"
    assert "pw-not-in-output" not in str(outcome)
    assert handler.open_connections == 0
    handler.shutdown()


def test_bad_oracle_identifier_is_invalid_requirement(monkeypatch):
    pytest.importorskip("oracledb")
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "pw")
    handler = started(PermissionsHandler)
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("db.permissions", dsn="db/svc", user="u", tables=["a;b"]))
    assert exc.value.code == "INVALID_REQUIREMENT"
    handler.shutdown()
