import pytest

from debox.modules.database.types.oracle.catalog import (
    OracleCatalogCollector,
    logical_type,
    native_type,
)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("NUMBER", 22, 0, None, 10, 0), "NUMBER(10)"),
        (("NUMBER", 22, 0, None, 18, 2), "NUMBER(18,2)"),
        (("NUMBER", 22, 0, None, None, None), "NUMBER"),
        (("NUMBER", 22, 0, None, None, 0), "NUMBER(*,0)"),
        (("VARCHAR2", 800, 200, "C", None, None), "VARCHAR2(200 CHAR)"),
        (("VARCHAR2", 200, 200, "B", None, None), "VARCHAR2(200 BYTE)"),
        (("NVARCHAR2", 400, 200, "C", None, None), "NVARCHAR2(200)"),
        (("RAW", 16, 0, None, None, None), "RAW(16)"),
        (("TIMESTAMP(6) WITH TIME ZONE", 13, 0, None, None, 6), "TIMESTAMP(6) WITH TIME ZONE"),
    ],
)
def test_native_type_spells_ddl(args, expected):
    assert native_type(*args) == expected


@pytest.mark.parametrize(
    ("data_type", "precision", "scale", "expected"),
    [
        ("NUMBER", 10, 0, "integer"),
        ("NUMBER", 18, 2, "decimal"),
        ("NUMBER", None, None, "decimal"),
        ("BINARY_DOUBLE", None, None, "float"),
        ("NVARCHAR2", None, None, "string"),
        ("CLOB", None, None, "text"),
        ("BLOB", None, None, "binary"),
        ("DATE", None, None, "datetime"),
        ("TIMESTAMP(6)", None, 6, "timestamp"),
        ("TIMESTAMP(6) WITH TIME ZONE", None, 6, "timestamp_tz"),
        ("TIMESTAMP(6) WITH LOCAL TIME ZONE", None, 6, "timestamp_ltz"),
        ("INTERVAL DAY(2) TO SECOND(6)", None, None, "interval"),
        ("SDO_GEOMETRY", None, None, "other"),
    ],
)
def test_logical_type(data_type, precision, scale, expected):
    assert logical_type(data_type, precision, scale) == expected


def test_parse_schemas_normalizes_and_rejects():
    collector = OracleCatalogCollector()
    assert collector.parse_schemas(["hr", '"MixedCase"', "HR"]) == ("HR", "MixedCase")
    for bad in ["a;b", "hr.emp", ""]:
        with pytest.raises(ValueError):
            collector.parse_schemas([bad])
