"""``db.ddl`` through the Dispatcher against the disposable fixture."""

from pathlib import Path

import pytest

import debox
from debox.contracts import DatasetManifest, ErrorCategory, Status


@pytest.fixture
def ddl(monkeypatch, tmp_path, oracle_fixture):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))

    def call(user, password):
        monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", password)
        params = {"platform": "oracle", "dsn": oracle_fixture, "user": user}
        with debox.session() as d:
            return d.dispatch("db.ddl", {**params, "schemas": ["debox_owner"]})

    return call


def test_owner_exports_everything_in_dependency_order(ddl):
    out = ddl("debox_owner", "debox_owner_pw")
    assert out.result.status is Status.SUCCESS, out.result.warnings
    final = Path(out.report["path"])
    assert DatasetManifest.load(final / "manifest.json").verify(final) == []
    order = (final / "order.txt").read_text().splitlines()

    def at(name, kind):
        return order.index(f"ddl/DEBOX_OWNER/{kind}/{name}.sql")

    assert at("CUSTOMERS", "TABLE") < at("ACCOUNTS", "TABLE") < at("TRANSACTIONS", "TABLE")
    assert at("ACCOUNTS", "TABLE") < at("CUSTOMER_BALANCES", "VIEW")
    assert at("BANKING_API", "PACKAGE_SPEC") < at("BANKING_API", "PACKAGE_BODY")
    assert at("TRANSACTIONS", "TABLE") < at("TRANSACTIONS_BI", "TRIGGER")
    assert out.report["by_type"]["TABLE"] == 4
    assert "INDEX" in out.report["by_type"]
    assert not any("SYS_C" in line for line in order)  # constraint indexes come with tables
    table = (final / "ddl/DEBOX_OWNER/TABLE/ACCOUNTS.sql").read_text()
    assert table.startswith("CREATE TABLE") and table.rstrip().endswith(";")


def test_reader_without_catalog_role_is_refused_with_permission(ddl):
    out = ddl("debox_reader", "debox_reader_pw")
    assert out.result.status is Status.FAILED
    assert out.result.errors[0].code == "DDL_UNAVAILABLE"
    assert out.result.errors[0].category is ErrorCategory.PERMISSION
    assert int(out.result.exit_code) == 3
    assert "SELECT_CATALOG_ROLE" in out.result.warnings[0].message
