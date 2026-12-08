"""What the end-to-end tests share: shutting the network after the one fetch, and a check
that a call succeeded."""

from __future__ import annotations

import pytest

from debox.contracts import DispatchResult, Status

DEAD = "http://127.0.0.1:9"  # the discard port: nothing listens, so a download fails at once
PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


def offline(mp: pytest.MonkeyPatch) -> None:
    """No network from here on: uv is told to stay offline, and every proxy is a dead one."""
    mp.setenv("UV_OFFLINE", "1")
    for name in PROXIES:
        for spelled in (name, name.lower()):  # uv reads both on Linux
            mp.setenv(spelled, DEAD)
    for spelled in ("NO_PROXY", "no_proxy"):
        mp.delenv(spelled, raising=False)


def ok(res: DispatchResult) -> DispatchResult:
    assert res.status is Status.SUCCESS, (res.operation, res.errors)
    return res
