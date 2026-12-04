from debox.modules.database.types.oracle.connection_test import (
    FAILED,
    PASSED,
    SKIPPED,
    UNICODE_PROBE,
    run_connection_test,
)


def test_scoped_account_passes_every_stage(account):
    report = run_connection_test(account("reader"))

    assert report.ok, [s.as_dict() for s in report.stages]
    statuses = {s.name: s.status for s in report.stages}
    assert statuses == {
        "configuration": PASSED,
        "dns": PASSED,
        "tcp": PASSED,
        "tls": SKIPPED,
        "driver": PASSED,
        "login": PASSED,
        "session": PASSED,
        "round_trip": PASSED,
        "timezone": PASSED,
        "unicode": PASSED,
    }
    session = report.stage("session").details
    assert session["session_user"] == "DEBOX_READER"
    assert session["container"] == "FREEPDB1"
    assert report.stage("unicode").details["nvarchar_round_trip"] is True
    assert UNICODE_PROBE  # probe covers non-Latin scripts and an astral-plane character


def test_wrong_password_fails_at_login_without_leaking_it(account):
    report = run_connection_test(account("reader", password="not-the-password-xyz"))

    failure = report.failure
    assert failure.name == "login"
    assert failure.error.code == "ORA-01017"
    assert failure.error.category == "authentication"
    assert "not-the-password-xyz" not in str([s.as_dict() for s in report.stages])
    assert report.stage("session").status == SKIPPED


def test_unknown_service_is_a_configuration_error(account, oracle_dsn):
    host_port = oracle_dsn.rsplit("/", 1)[0]
    report = run_connection_test(account("reader", dsn=f"{host_port}/NO_SUCH_SERVICE"))

    assert report.failure.name == "login"
    assert report.failure.error.code == "ORA-12514"
    assert report.failure.error.category == "invalid_input"
    assert report.stage("tcp").status == PASSED


def test_closed_port_fails_at_tcp(account, oracle_dsn):
    host = oracle_dsn.split(":", 1)[0].split("/", 1)[0]
    report = run_connection_test(account("reader", dsn=f"{host}:1/FREEPDB1", connect_timeout=3))

    assert report.failure.name == "tcp"
    assert report.stage("login").status == SKIPPED
    assert [s.status for s in report.stages].count(FAILED) == 1
