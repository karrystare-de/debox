import json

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
        "oracle",
        "test-connection",
        "--dsn",
        oracle_fixture,
        "--user",
        "debox_reader",
        "--json",
    )
    assert code == 0
    document = json.loads(out)
    result = ExecutionResult.from_dict(document)
    assert result.status.value == "success"
    assert result.target.catalog == "FREEPDB1"
    assert document["report"]["stages"][0]["name"] == "configuration"
    assert "debox_reader_pw" not in out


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
    assert "FAILED" in out and "login" in out
    assert "ORA-01017" in err
    assert "wrong-pw-123" not in out + err


def test_permissions_missing_grant_fails_and_proposes_it(
    capsys, monkeypatch, oracle_fixture, tmp_path
):
    output = tmp_path / "report.json"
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
        "--output",
        str(output),
    )
    assert code == 3
    assert 'GRANT SELECT ON "DEBOX_OWNER"."TRANSACTIONS" TO "DEBOX_READER";' in out
    assert "LIMITED_CATALOG_VISIBILITY" in err
    document = json.loads(output.read_text())
    assert document["status"] == "failed"
    assert document["errors"][0]["code"] == "MISSING_PRIVILEGE"
    assert document["metrics"]["capabilities_supported"] > 0


def test_permissions_without_requirements_succeeds(capsys, monkeypatch, oracle_fixture):
    code, out, _ = run_cli(
        capsys,
        monkeypatch,
        "debox_reader_pw",
        "oracle",
        "permissions",
        "--dsn",
        oracle_fixture,
        "--user",
        "debox_reader",
        "--json",
    )
    assert code == 0
    document = json.loads(out)
    assert document["status"] == "success"
    assert document["report"]["session_roles"] == ["DEBOX_READ_ROLE"]
