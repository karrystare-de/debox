"""Fixtures for tests that run against a disposable Oracle database.

Start the database with ``docker compose -f connections/oracle/docker-compose.yml
up -d --wait`` and set ``DEBOX_TEST_ORACLE_DSN`` (for example
``localhost:1521/FREEPDB1``). Without it these tests are skipped. The session
fixture reloads ``connections/oracle/fixture/setup.sql`` as SYSTEM, which
drops and recreates the fixture accounts, so never point it at a real database.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

oracledb = pytest.importorskip("oracledb")

from debox.modules.database.types.oracle.fixture import apply_script  # noqa: E402
from debox.modules.database.types.oracle.settings import OracleSettings  # noqa: E402

FIXTURE_SQL = Path(__file__).parents[3] / "connections" / "oracle" / "fixture" / "setup.sql"

# Throwaway passwords defined in the fixture script.
ACCOUNTS = {
    "owner": ("DEBOX_OWNER", "debox_owner_pw"),
    "reader": ("DEBOX_READER", "debox_reader_pw"),
    "minimal": ("DEBOX_MINIMAL", "debox_minimal_pw"),
}


def pytest_collection_modifyitems(items):
    here = Path(__file__).parent
    for item in items:
        if here in Path(item.fspath).parents:
            item.add_marker(pytest.mark.oracle)
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def oracle_dsn() -> str:
    dsn = os.environ.get("DEBOX_TEST_ORACLE_DSN")
    if not dsn:
        pytest.skip(
            "DEBOX_TEST_ORACLE_DSN is not set; start the Docker fixture to run Oracle tests."
        )
    return dsn


@pytest.fixture(scope="session")
def oracle_fixture(oracle_dsn) -> str:
    password = os.environ.get("DEBOX_TEST_ORACLE_SYSTEM_PASSWORD", "debox_system")
    with oracledb.connect(user="system", password=password, dsn=oracle_dsn) as conn:
        apply_script(conn, FIXTURE_SQL)
    return oracle_dsn


@pytest.fixture
def account(oracle_fixture):
    def make(name: str, **overrides) -> OracleSettings:
        user, password = ACCOUNTS[name]
        params = {
            "dsn": oracle_fixture,
            "user": user,
            "password": password,
            "connect_timeout": 10.0,
        }
        params.update(overrides)
        return OracleSettings(**params)

    return make


@pytest.fixture
def connect(account):
    opened = []

    def make(name: str):
        conn = oracledb.connect(**account(name).connect_params())
        opened.append(conn)
        return conn

    yield make
    for conn in opened:
        conn.close()
