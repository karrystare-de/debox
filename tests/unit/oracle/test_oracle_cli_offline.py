import json

from debox.cli import main


def test_oracle_without_command_prints_help(capsys):
    assert main(["oracle"]) == 2
    assert "test-connection" in capsys.readouterr().err


def test_missing_settings_is_invalid_input_with_structured_result(capsys, monkeypatch):
    for var in ("DEBOX_ORACLE_DSN", "DEBOX_ORACLE_USER", "DEBOX_ORACLE_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    assert main(["oracle", "test-connection", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["tool"] == "oracle.test_connection"
    assert result["status"] == "failed"
    assert result["errors"][0]["category"] == "invalid_input"


def test_bad_table_name_is_rejected_before_connecting(capsys, monkeypatch):
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "unused")
    code = main(
        ["oracle", "permissions", "--dsn", "db/svc", "--user", "u", "--table", "a;b", "--json"]
    )
    assert code == 2
    result = json.loads(capsys.readouterr().out)
    assert result["errors"][0]["code"] == "INVALID_REQUIREMENT"


def test_password_flag_does_not_exist(capsys):
    try:
        main(["oracle", "test-connection", "--password", "x"])
    except SystemExit as exc:
        assert exc.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err
