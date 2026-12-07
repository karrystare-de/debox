"""The runtimes config refuses waits it cannot honour, before anything uses them."""

from __future__ import annotations

import threading

import pytest

from debox.core.errors import DeboxError
from debox.runtimes.configs import RuntimesConfig

WAITS = ["busy_wait_s", "cursor_idle_s"]


@pytest.mark.parametrize("name", WAITS)
@pytest.mark.parametrize(
    "seconds",
    [0, -1, float("nan"), float("inf"), threading.TIMEOUT_MAX * 2],
    ids=["zero", "negative", "nan", "inf", "past-timeout-max"],
)
def test_a_wait_out_of_range_is_refused(name, seconds):
    with pytest.raises(DeboxError) as caught:
        RuntimesConfig(**{name: seconds})
    e = caught.value
    assert e.code == "INVALID_CONFIG"
    assert name in e.message
    assert "above 0" in e.hint and f"{threading.TIMEOUT_MAX:g}" in e.hint


@pytest.mark.parametrize("name", WAITS)
@pytest.mark.parametrize("seconds", [0.001, 60, threading.TIMEOUT_MAX], ids=["tiny", "60", "max"])
def test_a_wait_in_range_is_kept(name, seconds):
    assert getattr(RuntimesConfig(**{name: seconds}), name) == seconds


@pytest.mark.parametrize(
    "field, value, hint",
    [
        ("keep_unused_days", -1, "0 or more"),
        ("expire_after_days", -3, "0 or more, or None"),
    ],
)
def test_a_days_value_out_of_range_is_refused(field, value, hint):
    with pytest.raises(DeboxError) as caught:
        RuntimesConfig(**{field: value})
    e = caught.value
    assert e.code == "INVALID_CONFIG" and field in e.message and hint in e.hint


@pytest.mark.parametrize("name", ["Dev Box", "store", "con", ""])
def test_a_default_that_breaks_the_name_rule_is_refused(name):
    with pytest.raises(DeboxError) as caught:
        RuntimesConfig(default=name)
    e = caught.value
    assert e.code == "INVALID_CONFIG" and "RuntimesConfig.default" in e.message
    assert "NAME is the runtime's folder" in e.hint


def test_days_in_range_are_kept():
    c = RuntimesConfig(keep_unused_days=0, expire_after_days=0, default="dev")
    assert (c.keep_unused_days, c.expire_after_days, c.default) == (0, 0, "dev")
    assert RuntimesConfig(expire_after_days=None).expire_after_days is None
