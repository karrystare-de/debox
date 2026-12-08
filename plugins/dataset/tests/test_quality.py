"""dataset.profile, dataset.check and dataset.read_rules: quality rules over lake tables."""

from __future__ import annotations

import pytest
from plugins.dataset.tests.dataset_helpers import error, ok

from debox.core.errors import DeboxError
from debox.core.tenant import debox_home
from debox_dataset.configs import DatasetConfig

RULES_TOML = """
[[rules]]
type = "not_null"
column = "id"

[[rules]]
type = "row_count"
min = 1
"""


@pytest.fixture
def rules_scope(s) -> str:
    ok(s.dispatch("storage.create", scope="work/rules"))
    return "work/rules"


def put_rules(s, scope: str, path: str, text: str | bytes = RULES_TOML):
    data = text.encode("utf-8") if isinstance(text, str) else text
    return ok(s.dispatch("storage.write_file", data, scope=scope, path=path))


def read_rules(s, **params):
    """read_rules is child-only: the session runs it as the planner of check does."""
    return s.dispatcher.session_call("dataset.read_rules", **params)


def assert_no_host_path(*texts: str) -> None:
    home = str(debox_home())
    for text in texts:
        assert home not in text and str(debox_home().anchor) not in text.replace(" ", ""), text


def test_read_rules_parses_a_toml_file_in_main(s, rules_scope):
    put_rules(s, rules_scope, "orders.toml")
    got = ok(read_rules(s, scope=rules_scope, path="orders.toml"))
    assert got.report == {
        "rules": [
            {"type": "not_null", "column": "id", "level": "error"},
            {"type": "row_count", "min": 1, "level": "error"},
        ]
    }


def test_read_rules_is_hidden_child_only_and_main(s):
    cls = s.dispatcher.handler_for("dataset.read_rules")
    assert (cls.hidden, cls.child_only, cls.runs_in, cls.safety_tier) == (
        True,
        True,
        "main",
        "S0",
    )
    assert s.dispatch("dataset.read_rules", scope="work/x", path="a.toml").errors[0].code == (
        "CHILD_ONLY"
    )


def test_read_rules_refuses_large_file(s, rules_scope):
    put_rules(s, rules_scope, "big.toml", b"#" * (1024 * 1024 + 1))
    e = error(read_rules(s, scope=rules_scope, path="big.toml"))
    assert e.code == "RULES_TOO_LARGE" and "1 MiB" in e.message
    assert_no_host_path(e.message, e.hint)
    pad = 1024 * 1024 - len(RULES_TOML)
    put_rules(s, rules_scope, "edge.toml", RULES_TOML + "#" * pad)  # exactly 1 MiB is allowed
    assert len(read_rules(s, scope=rules_scope, path="edge.toml").report["rules"]) == 2


def test_read_rules_missing_file(s, rules_scope):
    e = error(read_rules(s, scope=rules_scope, path="nope.toml"))
    assert e.code == "RULES_UNREADABLE"
    assert "nope.toml" in e.message
    assert_no_host_path(e.message, e.hint)
    folder = error(read_rules(s, scope=rules_scope, path=""))  # a folder is not a file
    assert folder.code == "RULES_UNREADABLE"


def test_read_rules_not_utf8_is_unreadable(s, rules_scope):
    put_rules(s, rules_scope, "bad.toml", b"\xff\xfe\x00 not text")
    e = error(read_rules(s, scope=rules_scope, path="bad.toml"))
    assert e.code == "RULES_UNREADABLE"
    assert_no_host_path(e.message, e.hint)


def test_read_rules_escape(s, rules_scope):
    put_rules(s, rules_scope, "a.toml")
    e = error(read_rules(s, scope=rules_scope, path="../../outside.toml"))
    assert e.code == "PATH_OUTSIDE_SCOPE"
    assert_no_host_path(e.message, e.hint)


def test_read_rules_bad_toml_names_the_source_not_the_path(s, rules_scope):
    put_rules(s, rules_scope, "bad.toml", "[[rules]\ntype =")
    e = error(read_rules(s, scope=rules_scope, path="bad.toml"))
    assert e.code == "INVALID_RULES" and "work/rules:bad.toml" in e.message
    assert_no_host_path(e.message, e.hint)


def test_sample_rows_config_bounds():
    assert DatasetConfig().sample_rows == 20
    assert DatasetConfig.from_dict({"sample_rows": 5}).sample_rows == 5
    assert DatasetConfig(sample_rows=0).sample_rows == 0
    assert DatasetConfig(sample_rows=1000).sample_rows == 1000
    for bad in (-1, 1001):
        with pytest.raises(DeboxError) as e:
            DatasetConfig(sample_rows=bad)
        assert e.value.code == "INVALID_CONFIG" and "sample_rows" in e.value.hint
