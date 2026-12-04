"""Catalog collection against the disposable Oracle fixture, through the Dispatcher."""

import json

import pytest

import debox
from debox.cli import main
from debox.contracts import CatalogSnapshot, ExecutionResult


def collect(monkeypatch, account, tmp_path, **params):
    user, password = account
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", password)
    out = tmp_path / "snapshot"
    result = debox.run(
        "db.catalog",
        {"platform": "oracle", "user": user, "output": str(out), **params},
    )
    return result, out


@pytest.fixture
def dsn(oracle_fixture):
    return oracle_fixture


def rows(out, name):
    snapshot = CatalogSnapshot.load(out)
    return snapshot.read_rows(out, name)


def by(items, *keys):
    return {tuple(i[k] for k in keys) if len(keys) > 1 else i[keys[0]]: i for i in items}


def test_owner_catalog_is_complete(monkeypatch, tmp_path, dsn):
    result, out = collect(monkeypatch, ("DEBOX_OWNER", "debox_owner_pw"), tmp_path, dsn=dsn)
    assert result.result.status.value == "success", result.result.errors
    snapshot = CatalogSnapshot.load(out)
    assert snapshot.verify(out) == []
    assert snapshot.scope["schemas"] == ["DEBOX_OWNER"]
    assert {c.status for c in snapshot.coverage} == {"collected"}

    objects = by(rows(out, "objects"), "name", "object_type")
    for key in [
        ("CUSTOMERS", "table"),
        ("TRANSACTIONS", "table"),
        ("DAILY_BALANCES", "table"),
        ("CUSTOMER_BALANCES", "view"),
        ("BANKING_API", "package"),
        ("BANKING_API", "package_body"),
        ("TRANSACTION_SEQ", "sequence"),
        ("TRANSACTIONS_BI", "trigger"),
    ]:
        assert key in objects, key
    assert objects[("CUSTOMERS", "table")]["comment"] == "Synthetic customers for debox fixtures"

    columns = by(rows(out, "columns"), "table", "column")
    balance = columns[("ACCOUNTS", "BALANCE")]
    assert balance["data_type"] == "NUMBER(18,2)"
    assert balance["logical_type"] == "decimal"
    assert balance["default"] == "0"
    assert balance["comment"] == "Current balance in the account currency"
    assert columns[("CUSTOMERS", "CREATED_AT")]["logical_type"] == "timestamp_tz"
    assert columns[("TRANSACTIONS", "MEMO")]["data_type"] == "NVARCHAR2(200)"
    assert columns[("ACCOUNTS", "OPENED_ON")]["nullable"] is False

    constraints = rows(out, "constraints")
    fks = [c for c in constraints if c["constraint_type"] == "foreign_key"]
    assert {(c["table"], c["referenced_table"]) for c in fks} == {
        ("ACCOUNTS", "CUSTOMERS"),
        ("TRANSACTIONS", "ACCOUNTS"),
    }
    check = by(constraints, "constraint")["ACCOUNTS_CURRENCY_CK"]
    assert check["constraint_type"] == "check" and not check["system_named"]
    assert any(c["constraint_type"] == "not_null" for c in constraints)
    pk_cols = [c for c in rows(out, "constraint_columns") if c["constraint"] == "DAILY_BALANCES_PK"]
    assert [c["column"] for c in sorted(pk_cols, key=lambda c: c["position"])] == [
        "ACCOUNT_ID",
        "AS_OF",
    ]

    index_columns = by(rows(out, "index_columns"), "index", "position")
    assert index_columns[("ACCOUNTS_CUSTOMER_IX", 2)]["column"] == "OPENED_ON"
    assert index_columns[("ACCOUNTS_CUSTOMER_IX", 2)]["descending"] is True
    assert index_columns[("CUSTOMERS_NAME_IX", 1)]["expression"] == 'UPPER("FULL_NAME")'
    assert by(rows(out, "indexes"), "index")["DAILY_BALANCES_PK"]["unique"] is True

    partitions = rows(out, "partitions")
    assert [p["partition"] for p in partitions] == ["P2024H1", "P2024H2"]
    assert partitions[0]["partitioning_type"] == "range"
    assert partitions[0]["key_columns"] == ["AS_OF"]
    assert "2024-07-01" in partitions[0]["bound"]

    stats = by(rows(out, "statistics"), "table")
    assert stats["CUSTOMERS"]["row_estimate"] == 4
    assert stats["CUSTOMERS"]["size_bytes"] > 0

    source = by(rows(out, "source_code"), "name", "object_type")
    assert "account_count" in source[("BANKING_API", "package_body")]["text"]
    assert source[("CUSTOMER_BALANCES", "view")]["language"] == "sql"
    assert len(source[("TRANSACTIONS_BI", "trigger")]["sha256"]) == 64

    deps = {(d["name"], d["referenced_name"]) for d in rows(out, "dependencies")}
    assert ("CUSTOMER_BALANCES", "ACCOUNTS") in deps
    assert ("TRANSACTIONS_BI", "TRANSACTION_SEQ") in deps


def test_reader_sees_only_granted_objects_and_says_so(monkeypatch, tmp_path, dsn):
    result, out = collect(monkeypatch, ("DEBOX_READER", "debox_reader_pw"), tmp_path, dsn=dsn)
    assert result.result.status.value == "success"
    assert "LIMITED_CATALOG_VISIBILITY" in {w.code for w in result.result.warnings}
    snapshot = CatalogSnapshot.load(out)
    assert snapshot.scope["schemas"] == ["DEBOX_OWNER"]
    assert snapshot.coverage_of("objects").visibility == "accessible"
    names = {(o["name"], o["object_type"]) for o in rows(out, "objects")}
    assert ("CUSTOMERS", "table") in names
    assert ("TRANSACTIONS", "table") not in names  # no grant
    assert ("BANKING_API", "package") in names
    assert ("BANKING_API", "package_body") not in names  # bodies need ownership
    stats = by(rows(out, "statistics"), "table")
    assert stats["CUSTOMERS"]["size_bytes"] is None  # DBA_SEGMENTS denied
    assert any("DBA_SEGMENTS" in n for n in snapshot.coverage_of("statistics").notes)


def test_minimal_account_has_an_empty_scope(monkeypatch, tmp_path, dsn):
    result, out = collect(monkeypatch, ("DEBOX_MINIMAL", "debox_minimal_pw"), tmp_path, dsn=dsn)
    assert result.result.status.value == "success"
    assert "EMPTY_CATALOG_SCOPE" in {w.code for w in result.result.warnings}
    assert CatalogSnapshot.load(out).dataset("objects").rows == 0


def test_requested_schema_that_is_not_visible_is_noted(monkeypatch, tmp_path, dsn):
    result, out = collect(
        monkeypatch,
        ("DEBOX_READER", "debox_reader_pw"),
        tmp_path,
        dsn=dsn,
        schemas=["debox_owner", "no_such_schema"],
    )
    assert result.result.status.value == "success"
    notes = CatalogSnapshot.load(out).coverage_of("schemas").notes
    assert notes == ("not visible or not found: NO_SUCH_SCHEMA",)


def test_cli_catalog_json_result(capsys, monkeypatch, tmp_path, dsn):
    monkeypatch.setenv("DEBOX_ORACLE_PASSWORD", "debox_reader_pw")
    out = tmp_path / "cli"
    argv = ["--json", "db", "catalog", "--platform", "oracle", "--dsn", dsn]
    argv += ["--user", "debox_reader", "--schema", "debox_owner", "--output", str(out)]
    assert main(argv) == 0
    stdout = capsys.readouterr().out
    result = ExecutionResult.from_json(stdout)
    assert result.tool == "db.catalog"
    assert {a.path for a in result.artifacts} >= {"snapshot.json", "objects.jsonl"}
    assert "debox_reader_pw" not in stdout
    assert "debox_reader_pw" not in (out / "snapshot.json").read_text(encoding="utf-8")
    # A second run into the same directory is refused.
    assert main(argv) == 2
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "OUTPUT_EXISTS"
