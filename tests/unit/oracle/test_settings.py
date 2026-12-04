import pytest

from debox.modules.database.types.oracle.settings import (
    Endpoint,
    SettingsError,
    parse_endpoint,
    resolve_settings,
)


@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        ("db.example.com:1521/ORCLPDB1", Endpoint("db.example.com", 1521, "ORCLPDB1", "tcp")),
        ("db.example.com/ORCLPDB1", Endpoint("db.example.com", 1521, "ORCLPDB1", "tcp")),
        ("tcps://db.example.com:2484/svc", Endpoint("db.example.com", 2484, "svc", "tcps")),
        ("[::1]:1521/FREEPDB1", Endpoint("::1", 1521, "FREEPDB1", "tcp")),
        (
            "localhost:1521/FREEPDB1?connect_timeout=5",
            Endpoint("localhost", 1521, "FREEPDB1", "tcp"),
        ),
    ],
)
def test_parse_easy_connect(dsn, expected):
    assert parse_endpoint(dsn) == expected


@pytest.mark.parametrize("dsn", ["ORCL_ALIAS", "(DESCRIPTION=(ADDRESS=(HOST=x)(PORT=1)))", ""])
def test_aliases_and_descriptors_have_no_endpoint(dsn):
    assert parse_endpoint(dsn) is None


def test_host_flags_build_dsn():
    settings = resolve_settings(
        host="db",
        port=1600,
        service_name="svc",
        user="scott",
        environ={"DEBOX_ORACLE_PASSWORD": "pw"},
    )
    assert settings.dsn == "db:1600/svc"


def test_environment_fallbacks_and_custom_password_variable():
    env = {"DEBOX_ORACLE_DSN": "db/svc", "DEBOX_ORACLE_USER": "scott", "MY_PW": "tiger"}
    settings = resolve_settings(password_env="MY_PW", environ=env, prompt=False)
    assert (settings.dsn, settings.user, settings.password) == ("db/svc", "scott", "tiger")


def test_password_is_never_in_repr_or_target():
    settings = resolve_settings(
        dsn="db/svc", user="scott", environ={"DEBOX_ORACLE_PASSWORD": "s3cret!"}
    )
    assert "s3cret!" not in repr(settings)
    assert "s3cret!" not in str(settings.target())


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"user": "u"}, "No database"),
        ({"dsn": "db/svc"}, "No user"),
        ({"dsn": "db/svc", "host": "db", "user": "u"}, "not both"),
        ({"host": "db", "user": "u"}, "--service"),
        ({"dsn": "db/svc", "user": "u", "connect_timeout": 0}, "--timeout"),
    ],
)
def test_invalid_input(kwargs, message):
    with pytest.raises(SettingsError, match=message):
        resolve_settings(environ={"DEBOX_ORACLE_PASSWORD": "pw"}, **kwargs)


def test_missing_password_without_terminal():
    with pytest.raises(SettingsError, match="DEBOX_ORACLE_PASSWORD"):
        resolve_settings(dsn="db/svc", user="u", environ={}, prompt=False)


def test_target_never_holds_a_connection_string():
    env = {"DEBOX_ORACLE_PASSWORD": "pw"}
    easy = resolve_settings(dsn="db:1521/svc?wallet_location=/secret", user="u", environ=env)
    assert easy.target() == {
        "platform": "oracle",
        "user": "u",
        "host": "db",
        "port": 1521,
        "service_name": "svc",
        "protocol": "tcp",
    }
    alias = resolve_settings(dsn="PROD_DW", user="u", environ=env)
    assert alias.target()["tns_alias"] == "PROD_DW"
    descriptor = resolve_settings(dsn="(DESCRIPTION=(ADDRESS=(HOST=h)))", user="u", environ=env)
    assert descriptor.target()["dsn_form"] == "descriptor"
    assert "HOST" not in str(descriptor.target())
