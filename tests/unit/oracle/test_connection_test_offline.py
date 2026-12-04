import pytest

from debox.modules.database.types.oracle.connection_test import FAILED, SKIPPED, run_connection_test
from debox.modules.database.types.oracle.settings import OracleSettings

pytest.importorskip("oracledb")


class Refused(Exception):
    pass


def test_alias_dsn_skips_network_stages_and_reports_login_failure():
    def connect(**params):
        raise Refused(f"ORA-01017: invalid credential (password was {params['password']})")

    settings = OracleSettings(dsn="MY_TNS_ALIAS", user="scott", password="tiger-secret")
    report = run_connection_test(settings, connect=connect)

    assert report.stage("dns").status == SKIPPED
    assert report.stage("tcp").status == SKIPPED
    login = report.stage("login")
    assert login.status == FAILED
    assert login.error.code == "ORA-01017"
    assert "tiger-secret" not in str([s.as_dict() for s in report.stages])
    assert report.stage("session").status == SKIPPED
    assert not report.ok


def test_unreachable_port_fails_at_tcp_before_login():
    calls = []
    settings = OracleSettings(dsn="127.0.0.1:1/SVC", user="u", password="p", connect_timeout=2)
    report = run_connection_test(settings, connect=lambda **kw: calls.append(kw))
    assert report.failure.name == "tcp"
    assert report.failure.error.category == "network"
    assert report.stage("login").status == SKIPPED
    assert calls == []
