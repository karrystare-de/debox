import json

import pytest

from debox.cli import main


@pytest.fixture(autouse=True)
def no_oracle_env(monkeypatch):
    for var in ("DEBOX_ORACLE_DSN", "DEBOX_ORACLE_USER", "DEBOX_ORACLE_PASSWORD"):
        monkeypatch.delenv(var, raising=False)


def test_operations_lists_oracle_handlers(capsys):
    assert main(["operations"]) == 0
    operations = json.loads(capsys.readouterr().out)["operations"]
    assert {"oracle.connection_test", "oracle.permissions"} <= set(operations)


def test_missing_settings_is_invalid_input_with_structured_result(capsys):
    assert main(["oracle", "test-connection", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["tool"] == "oracle.connection_test"
    assert result["status"] == "failed"
    assert result["errors"][0]["code"] == "INVALID_SETTINGS"
    assert result["errors"][0]["category"] == "invalid_input"


def test_json_flag_works_before_the_subcommand(capsys):
    assert main(["--json", "oracle", "test-connection"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "failed"


def test_bad_table_name_is_rejected_before_connecting(capsys, monkeypatch):
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "unused")
    argv = ["oracle", "permissions", "--dsn", "db/svc", "--user", "u", "--table", "a;b", "--json"]
    assert main(argv) == 2
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "INVALID_REQUIREMENT"


def test_password_flag_does_not_exist(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["oracle", "test-connection", "--password", "x"])
    assert exc.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err
