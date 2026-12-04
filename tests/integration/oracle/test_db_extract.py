"""``db.extract`` end to end through the Dispatcher, as the scoped reader account."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

import debox
from debox.contracts import DatasetManifest, Status

pq = pytest.importorskip("pyarrow.parquet")


@pytest.fixture
def run(monkeypatch, tmp_path, oracle_fixture):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "debox_reader_pw")
    base = {"platform": "oracle", "dsn": oracle_fixture, "user": "debox_reader"}

    def call(dispatcher, **params):
        return dispatcher.dispatch("db.extract", {**base, **params})

    return call


def rows(outcome, key):
    path = Path(outcome.report["path"])
    assert DatasetManifest.load(path / "manifest.json").verify(path) == []
    return {r[key]: r for r in pq.read_table(path / "part-0000.parquet").to_pylist()}


def test_decimal_roundtrip(run):
    with debox.session() as d:
        out = run(d, table="debox_owner.accounts", dataset="accounts")
    assert out.result.status is Status.SUCCESS, out.result.errors
    got = rows(out, "ACCOUNT_ID")
    assert got[100]["BALANCE"] == Decimal("2500000.00")
    assert got[101]["BALANCE"] == Decimal("1200.50")
    assert got[100]["OPENED_ON"] == datetime(2024, 1, 15)


def test_timezone_unicode_and_null_roundtrip(run):
    with debox.session() as d:
        out = run(d, table="debox_owner.customers", dataset="customers")
    assert out.result.status is Status.SUCCESS, out.result.errors
    got = rows(out, "CUSTOMER_ID")
    # Either side of the Europe/London change from GMT to BST.
    assert got[3]["CREATED_AT"] == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    assert got[4]["CREATED_AT"] == datetime(2026, 3, 29, 0, 30, tzinfo=UTC)
    assert got[1]["FULL_NAME"] == "Nguyễn Văn An"
    assert got[3]["FULL_NAME"] == "Zoë Null-Country"
    assert got[3]["COUNTRY_CODE"] is None


def test_resource_cleanup(run):
    with debox.session() as d:
        first = run(d, table="debox_owner.customers", dataset="customers", max_rows=1)
        second = run(d, table="debox_owner.customers", dataset="customers")
    assert first.result.status is Status.PARTIAL
    assert first.report["row_count"] == 1
    assert second.result.status is Status.SUCCESS
    assert second.report["version"] == first.report["version"] + 1


def test_query_with_binds_and_no_values_in_the_result(run):
    with debox.session() as d:
        out = run(
            d,
            sql="SELECT account_id, balance FROM debox_owner.accounts WHERE currency = :ccy",
            binds={"ccy": "GBP"},
            dataset="gbp",
        )
    assert out.result.status is Status.SUCCESS, out.result.errors
    assert list(rows(out, "ACCOUNT_ID")) == [101]
    assert "GBP" not in out.result.to_json()


def test_denied_table_fails_with_permission(run):
    with debox.session() as d:
        out = run(d, table="debox_owner.transactions", dataset="tx")
    assert out.result.status is Status.FAILED
    assert out.result.errors[0].code == "ORA-00942"
    assert int(out.result.exit_code) == 3


def test_query_cancellation(run):
    cartesian = (
        "SELECT COUNT(*) AS n FROM all_objects a CROSS JOIN all_objects b CROSS JOIN all_objects c"
    )
    with debox.session() as d:
        slow = run(d, sql=cartesian, dataset="slow", call_timeout=2)
        after = run(d, table="debox_owner.accounts", dataset="accounts")
    assert slow.result.status is Status.FAILED
    assert slow.result.errors[0].code == "DPY-4024"
    assert after.result.status is Status.SUCCESS
