"""Lifecycle of the Oracle handlers. Unit tests may drive handlers directly."""

import builtins

import pytest

from debox.contracts import ErrorCategory, Status
from debox.oracle.handlers import ConnectionTestHandler, PermissionsHandler
from debox.runtime import HandlerContext, HandlerError, HandlerState, Request


def request(operation, **params):
    return Request(operation=operation, run_id="r1", params=params)


def test_init_refuses_when_driver_is_missing(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "oracledb":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    handler = ConnectionTestHandler()
    with pytest.raises(HandlerError) as exc:
        handler.init(HandlerContext())
    assert exc.value.category is ErrorCategory.UNSUPPORTED
    assert exc.value.code == "DRIVER_MISSING"
    assert handler.state is HandlerState.FAILED


def test_unknown_params_are_invalid_input():
    pytest.importorskip("oracledb")
    handler = ConnectionTestHandler()
    handler.init(HandlerContext())
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("oracle.connection_test", dsn="db/svc", password="x"))
    assert exc.value.code == "UNKNOWN_PARAMS"
    assert handler.state is HandlerState.READY
    handler.shutdown()
    assert handler.state is HandlerState.STOPPED


def test_alias_login_failure_is_a_failed_outcome(monkeypatch):
    pytest.importorskip("oracledb")
    import oracledb

    def refuse(**params):
        raise oracledb.DatabaseError("ORA-01017: invalid credential or not authorized")

    monkeypatch.setattr(oracledb, "connect", refuse)
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "pw-not-in-output")
    handler = ConnectionTestHandler()
    handler.init(HandlerContext())
    outcome = handler.handle(request("oracle.connection_test", dsn="ALIAS", user="scott"))
    assert outcome.status is Status.FAILED
    assert outcome.errors[0].code == "ORA-01017"
    assert outcome.errors[0].category is ErrorCategory.PERMISSION
    assert "pw-not-in-output" not in str(outcome)
    handler.shutdown()


def test_permissions_shutdown_closes_a_connection_left_open():
    closed = []

    class FakeConnection:
        def close(self):
            closed.append(True)

    handler = PermissionsHandler()
    handler._connection = FakeConnection()  # as if a request were interrupted mid-way
    handler._state = HandlerState.READY
    handler.shutdown()
    assert closed == [True]
    assert handler.state is HandlerState.STOPPED


def test_permissions_rejects_non_list_requirements(monkeypatch):
    pytest.importorskip("oracledb")
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "pw")
    handler = PermissionsHandler()
    handler.init(HandlerContext())
    with pytest.raises(HandlerError) as exc:
        handler.handle(request("oracle.permissions", dsn="db/svc", user="u", tables="HR.EMP"))
    assert exc.value.code == "INVALID_PARAMS"
    handler.shutdown()
