"""Connector configs: the core `<module>.connector_schema` operation and who owns a platform."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from debox.contracts import Status
from debox.core.config import ConnectorConfig, ModuleConfig
from debox.core.errors import DeboxError
from debox.core.tenant import TenantContext
from debox.dispatch import Dispatcher, ModuleSpec, NullRunStore, operation_info
from debox.dispatch.connectors import connector_schema_handler, platform_owners


@dataclass(frozen=True, kw_only=True)
class FakeOracle(ConnectorConfig):
    service: str = field(default="ORCL", metadata={"help": "The service name."})
    port: int = field(default=1521, metadata={"help": "The listener's port."})
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class FakePostgres(ConnectorConfig):
    sslmode: str = "prefer"


DB = ModuleSpec(
    "fakedb",
    ModuleConfig,
    (connector_schema_handler("fakedb"),),
    connector_configs={"oracle": FakeOracle, "postgres": FakePostgres},
)
MAIL = ModuleSpec("fakemail", ModuleConfig, (), connector_configs={"ews": FakePostgres})


def dispatcher() -> Dispatcher:
    d = Dispatcher(TenantContext("acme", Path("/nowhere"), None, False), {}, NullRunStore())
    for spec in (DB, MAIL):
        d.register(spec)
    return d


def schema(**params):
    with dispatcher() as d:
        return d.dispatch("fakedb.connector_schema", **params)


def test_the_operation_is_hidden_read_only_and_runs_in_main():
    info = operation_info(connector_schema_handler("fakedb"))
    assert info.name == "fakedb.connector_schema" and info.module == "fakedb"
    assert (info.safety_tier, info.runs_in, info.hidden) == ("S0", "main", True)
    assert info.help


def test_it_lists_the_fields_of_a_platform():
    res = schema(platform="oracle")
    assert res.status is Status.SUCCESS, res.errors
    assert res.report == {
        "platform": "oracle",
        "fields": [
            {"name": "service", "type": "str", "default": "ORCL", "help": "The service name."},
            {"name": "port", "type": "int", "default": 1521, "help": "The listener's port."},
            {"name": "tags", "type": "tuple[str, ...]", "default": [], "help": ""},
        ],
    }


def test_good_values_pass_where_the_class_lives():
    res = schema(platform="oracle", values={"service": "ERP", "port": 1522, "tags": ["a"]})
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["platform"] == "oracle"


@pytest.mark.parametrize(
    ("values", "says"),
    [
        ({"service": "ERP", "prot": 1}, "Did you mean `port`?"),
        ({"service": "ERP", "port": "x"}, "type int"),
        ({"tags": "a"}, "tags"),
    ],
)
def test_bad_values_are_invalid_config_with_the_cores_hint(values, says):
    res = schema(platform="oracle", values=values)
    assert res.status is Status.FAILED
    (e,) = res.errors
    assert e.code == "INVALID_CONFIG"
    assert says in f"{e.message} {e.hint}"


def test_an_unknown_platform_names_the_modules_own_with_a_close_one():
    res = schema(platform="oracel")
    (e,) = res.errors
    assert e.code == "UNKNOWN_PLATFORM" and "oracel" in e.message
    assert "Did you mean `oracle`?" in e.hint and "postgres" in e.hint


def test_owners_of_a_platform():
    with dispatcher() as d:
        assert [s.name for s in platform_owners(d.modules(), "oracle", "erp")] == ["fakedb"]
        assert [s.name for s in platform_owners(d.modules(), "ews", "mail")] == ["fakemail"]


def test_an_unowned_platform_names_the_owned_ones():
    with dispatcher() as d, pytest.raises(DeboxError) as e:
        platform_owners(d.modules(), "oracel", "erp")
    assert e.value.code == "PROFILE_PLATFORM_UNOWNED"
    assert "erp" in e.value.message and "oracel" in e.value.message
    assert "Did you mean `oracle`?" in e.value.hint
    assert "ews, oracle, postgres" in e.value.hint
    with pytest.raises(DeboxError) as e:
        platform_owners([], "oracle", "erp")
    assert e.value.code == "PROFILE_PLATFORM_UNOWNED" and "available" not in e.value.hint


@dataclass(frozen=True, kw_only=True)
class NeedsHost(ConnectorConfig):
    host: str = field(metadata={"help": "A connection detail: it belongs in settings."})
    user: str
    port: int = 1


def test_a_connector_field_without_a_default_is_refused_at_register():
    """A connector config is tuning knobs a profile may leave out; connection details go in
    the profile's settings. So every field has a default, checked when a module registers."""
    spec = ModuleSpec("needy", ModuleConfig, (), connector_configs={"needy": NeedsHost})
    d = Dispatcher(TenantContext("acme", Path("/nowhere"), None, False), {}, NullRunStore())
    with d, pytest.raises(DeboxError) as e:
        d.register(spec)
    assert e.value.code == "CONNECTOR_FIELD_WITHOUT_DEFAULT"
    assert "`host`, `user`" in e.value.message and "needy" in e.value.message
    assert "default" in e.value.hint and "settings" in e.value.hint
    assert [s.name for s in d.modules()] == []  # nothing registered
