"""End-to-end through the CLI and the library API, both of which use the Dispatcher."""

import json

import debox
from debox.cli import main
from debox.contracts import ExecutionResult


def run_cli(capsys, monkeypatch, password, *argv):
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", password)
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_test_connection_json_is_a_valid_result(capsys, monkeypatch, oracle_fixture):
    code, out, _ = run_cli(
        capsys,
        monkeypatch,
        "debox_reader_pw",
        "--json",
        "oracle",
        "test-connection",
        "--dsn",
        oracle_fixture,
        "--user",
        "debox_reader",
    )
    assert code == 0
    result = ExecutionResult.from_json(out)
    assert result.tool == "oracle.connection_test"
    assert result.status.value == "success"
    assert result.target.catalog == "FREEPDB1"
    assert "debox_reader_pw" not in out


def test_test_connection_report_lists_stages(capsys, monkeypatch, oracle_fixture):
    code, out, err = run_cli(
        capsys,
        monkeypatch,
        "debox_reader_pw",
        "oracle",
        "test-connection",
        "--dsn",
        oracle_fixture,
        "--user",
        "debox_reader",
    )
    assert code == 0
    report = json.loads(out)
    assert [s["name"] for s in report["stages"]][:3] == ["configuration", "dns", "tcp"]
    assert "oracle.connection_test: success" in err


def test_test_connection_wrong_password_exits_with_permission(capsys, monkeypatch, oracle_fixture):
    code, out, err = run_cli(
        capsys,
        monkeypatch,
        "wrong-pw-123",
        "oracle",
        "test-connection",
        "--dsn",
        oracle_fixture,
        "--user",
        "debox_reader",
    )
    assert code == 3
    assert "error: ORA-01017: login stage failed" in err
    assert "wrong-pw-123" not in out + err


def test_permissions_missing_grant_fails_and_proposes_it(capsys, monkeypatch, oracle_fixture):
    code, out, err = run_cli(
        capsys,
        monkeypatch,
        "debox_reader_pw",
        "oracle",
        "permissions",
        "--dsn",
        oracle_fixture,
        "--user",
        "debox_reader",
        "--table",
        "debox_owner.customers",
        "--table",
        "debox_owner.transactions",
    )
    assert code == 3
    report = json.loads(out)
    assert report["proposed_grants"] == [
        'GRANT SELECT ON "DEBOX_OWNER"."TRANSACTIONS" TO "DEBOX_READER";'
    ]
    assert "error: MISSING_PRIVILEGE: Missing SELECT on DEBOX_OWNER.TRANSACTIONS" in err
    assert "LIMITED_CATALOG_VISIBILITY" in err


def test_library_session_reuses_handlers_and_shuts_them_down(monkeypatch, oracle_fixture):
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "debox_reader_pw")
    params = {"dsn": oracle_fixture, "user": "debox_reader"}
    with debox.session() as dispatcher:
        first = dispatcher.dispatch("oracle.permissions", params)
        second = dispatcher.dispatch("oracle.permissions", params)
        states = {h.name: h.state.value for h in dispatcher.handlers()}
    assert first.result.status.value == second.result.status.value == "success"
    assert first.report["session_roles"] == ["DEBOX_READ_ROLE"]
    assert states == {"oracle.permissions": "ready"}
    assert {h.state.value for h in dispatcher.handlers()} == {"stopped"}
