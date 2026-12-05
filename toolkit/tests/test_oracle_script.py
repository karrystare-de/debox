from __future__ import annotations

import importlib.util
import sys

import pytest
from conftest import TOOLS_DIR

_spec = importlib.util.spec_from_file_location("oracle_tool", TOOLS_DIR / "oracle" / "oracle.py")
oracle = importlib.util.module_from_spec(_spec)
sys.modules["oracle_tool"] = oracle
_spec.loader.exec_module(oracle)


def test_load_env_real_environment_wins(tmp_path):
    p = tmp_path / ".env"
    p.write_text("A=1\nB=2\n")
    env = {"A": "x"}
    oracle.load_env(p, env)
    assert env == {"A": "x", "B": "2"}


def test_load_env_quotes_and_hash(tmp_path):
    p = tmp_path / ".env"
    p.write_text("P=\"p@ss/w#rd\"\nQ='a b'\nR=v # note\n")
    env = {}
    oracle.load_env(p, env)
    assert env == {"P": "p@ss/w#rd", "Q": "a b", "R": "v"}


def test_read_settings_split_form_builds_dsn():
    s = oracle.read_settings(
        {
            "ORACLE_USER": "u",
            "ORACLE_PASSWORD": "p",
            "ORACLE_HOST": "h",
            "ORACLE_PORT": "1522",
            "ORACLE_SERVICE": "svc",
        }
    )
    assert (s.dsn, s.host, s.port, s.mode, s.timeout) == ("h:1522/svc", "h", 1522, "thin", 10.0)


def test_read_settings_sid_uses_descriptor():
    s = oracle.read_settings(
        {"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_HOST": "h", "ORACLE_SID": "ORCL"}
    )
    assert "(SID=ORCL)" in s.dsn and s.port == 1521


def test_read_settings_easy_connect_dsn_parses_host_and_port():
    s = oracle.read_settings(
        {"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_DSN": "db.example:1599/svc"}
    )
    assert (s.host, s.port) == ("db.example", 1599)
    alias = oracle.read_settings({"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_DSN": "PROD"})
    assert (alias.host, alias.port) == (None, None)


@pytest.mark.parametrize(
    "env,code",
    [
        ({}, "MISSING_SETTING"),
        (
            {"ORACLE_USER": "<user>", "ORACLE_PASSWORD": "p", "ORACLE_DSN": "h/s"},
            "PLACEHOLDER_SETTING",
        ),
        (
            {
                "ORACLE_USER": "u",
                "ORACLE_PASSWORD": "p",
                "ORACLE_HOST": "h",
                "ORACLE_PORT": "x",
                "ORACLE_SERVICE": "s",
            },
            "BAD_PORT",
        ),
        (
            {
                "ORACLE_USER": "u",
                "ORACLE_PASSWORD": "p",
                "ORACLE_HOST": "h",
                "ORACLE_SERVICE": "s",
                "ORACLE_SID": "x",
            },
            "SID_AND_SERVICE",
        ),
        (
            {"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_DSN": "h/s", "ORACLE_MODE": "fat"},
            "BAD_MODE",
        ),
    ],
)
def test_read_settings_errors_exit_2(env, code):
    with pytest.raises(oracle.CheckError) as e:
        oracle.read_settings(env)
    assert (e.value.code, e.value.exit_code) == (code, 2)


@pytest.mark.parametrize(
    "text,exit_code,hint_word",
    [
        ("ORA-01017: invalid username/password", 3, ".env"),
        ("ORA-28000: the account is locked", 3, "DBA"),
        ("ORA-28001: the password has expired", 3, "DBA"),
        ("ORA-01045: user lacks CREATE SESSION", 3, "CREATE SESSION"),
        ("ORA-12514: listener does not currently know of service", 2, "ORACLE_SID"),
        ("DPY-6001: cannot connect to database (CONNECTION_ID=x)", 2, "ORACLE_SID"),
        ("ORA-12505: listener does not currently know of SID", 2, "ORACLE_SERVICE"),
        ("DPY-4027: no configuration directory", 2, "ORACLE_CONFIG_DIR"),
        ("ORA-12541: TNS:no listener", 1, "firewall"),
        ("DPY-6005: cannot connect to database", 1, "firewall"),
        ("ORA-12170: TNS:Connect timeout occurred", 1, "firewall"),
        (
            "DPY-3010: connections to this database server version are not supported",
            4,
            "ORACLE_MODE=thick",
        ),
        (
            "DPY-3001: Native Network Encryption and Data Integrity is only supported in "
            "python-oracledb thick mode",
            4,
            "ORACLE_MODE=thick",
        ),
        ("DPY-3015: password verifier type 0x939 is not supported", 4, "ORACLE_MODE=thick"),
        ("DPI-1047: Cannot locate a 64-bit Oracle Client library", 4, "ORACLE_CLIENT_LIB_DIR"),
    ],
)
def test_classify_known_codes(text, exit_code, hint_word):
    err = oracle.classify(Exception(text), password="pw")
    assert err.exit_code == exit_code and hint_word in err.hint


def test_classify_unknown_reports_type_and_first_line():
    err = oracle.classify(ValueError("boom\nsecond"), password=None)
    assert (err.exit_code, err.message) == (1, "ValueError: boom")


def test_classify_scrubs_password():
    err = oracle.classify(Exception("ORA-01017: bad login for s3cr#t"), password="s3cr#t")
    assert "s3cr#t" not in err.message
