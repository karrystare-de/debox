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
