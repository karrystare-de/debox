"""End to end (Task 16b): a call through a real runtime, with no fake anywhere.

`runtimes fetch echo` fills the package store; it is the only step that may use the network.
Then, with the network shut (UV_OFFLINE=1, and every proxy pointing at a closed port, so any
download fails), the first runtime calls make the `default` runtime with the real storage
(env_create, env_add: uv builds a virtual environment from the store) and run in a real
worker process. One runtime serves the whole module: it is built once.

The secret marker travels as `echo.token`'s secret param, in the ticket only: a real runtime
has no vault module, so a profile's secret (echo.secret's answer) cannot reach one yet."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import debox_echo
from debox import modules
from debox.contracts import DispatchResult, Status
from debox.session import session

pytestmark = pytest.mark.e2e

MARKER = "E2E-T0KEN-MARKER-5"
DEAD = "http://127.0.0.1:9"  # the discard port: nothing listens, so a download fails at once
PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


@dataclass
class World:
    home: Path
    fetched: dict[str, Any]
    registered: DispatchResult
    env: DispatchResult
    token: DispatchResult
    runs: dict[str, dict[str, Any]]  # each call's run, as runs.show tells it
    artifact: DispatchResult
    seconds: dict[str, float]


def _offline(mp: pytest.MonkeyPatch) -> None:
    """No network from here on: uv is told to stay offline, and every proxy is a dead one."""
    mp.setenv("UV_OFFLINE", "1")
    for name in PROXIES:
        for spelled in (name, name.lower()):  # uv reads both on Linux
            mp.setenv(spelled, DEAD)
    for spelled in ("NO_PROXY", "no_proxy"):
        mp.delenv(spelled, raising=False)


def _ok(res: DispatchResult) -> DispatchResult:
    assert res.status is Status.SUCCESS, (res.operation, res.errors)
    return res


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    home = tmp_path_factory.mktemp("e2e") / "debox_home"
    seconds: dict[str, float] = {}
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DEBOX_HOME", str(home))
        mp.delenv("DEBOX_TENANT", raising=False)
        mp.setattr(modules, "MODULES", (*modules.MODULES, debox_echo.MODULE))
        with session() as admin:
            _ok(admin.dispatch("tenant.create", name="acme"))
        with session("acme") as s:
            start = time.perf_counter()
            fetched = _ok(s.dispatch("runtimes.fetch", features=["echo"])).report
            seconds["fetch"] = time.perf_counter() - start
            _offline(mp)
            start = time.perf_counter()
            registered = s.dispatch("echo.register", name="e2e")  # makes default, installs echo
            seconds["first call"] = time.perf_counter() - start
            env = s.dispatch("echo.env")
            token = s.dispatch("echo.token", token=MARKER)
            runs = {
                r.operation: dict(s.dispatch("runs.show", run_id=r.run_id).report)
                for r in (registered, env, token)
            }
            artifact = s.dispatch("artifacts.get", type="echo", name="e2e")
        got = set(fetched["downloaded"])  # the network's share: what the fetch downloaded
        size = sum(f.stat().st_size for f in home.rglob("*.whl") if f.name in got)
        print(f"\ne2e: {seconds}; fetched {len(got)} of {fetched['wheels']} wheels, {size} B")
        yield World(home, dict(fetched), registered, env, token, runs, artifact, seconds)


def test_fetch_fills_the_store(world: World) -> None:
    assert world.fetched["features"] == ["echo"]
    assert world.fetched["wheels"] > 0  # debox, its dependencies and the echo plugin


def test_a_call_runs_in_a_real_runtime(world: World) -> None:
    report = _ok(world.registered).report
    assert (report["runtime"], report["installed"]) == ("default", "echo")  # its first use
    assert report["deferred"] is True and len(report["ticket_id"]) == 26
    # the effect main applied once the call ended: the deferred registration
    found = _ok(world.artifact).report
    assert (found["name"], found["type"], found["module"]) == ("e2e", "echo", "echo")
    # the next calls run in the same runtime, with nothing more to install
    for res in (world.env, world.token):
        assert (_ok(res).report["runtime"], res.report["installed"]) == ("default", "")


def test_run_history_says_where_it_ran_never_the_ticket(world: World) -> None:
    run = world.runs["echo.register"]
    assert run["status"] == "success"
    summary = run["result"]["summary"]
    assert summary == {
        "runtime": "default",
        "installed": "echo",
        "ticket_id": world.registered.report["ticket_id"],
    }
    catalogs = world.home / "tenants" / "acme" / "catalogs"
    stored = b"".join(p.read_bytes() for p in catalogs.glob("runs.sqlite*"))
    for ticket_field in (b"plugin_versions", b"debox_version", b"planned_at"):
        assert ticket_field not in stored  # nothing of the ticket itself
    assert world.runs["echo.token"]["params"] == {"token": "<redacted>"}


def test_the_worker_sees_no_debox_variables(world: World) -> None:
    names = _ok(world.env).report["names"]
    assert names and not [n for n in names if n.upper().startswith("DEBOX_")]


def test_no_file_keeps_the_tickets_secret(world: World) -> None:
    assert _ok(world.token).report["length"] == len(MARKER)  # it reached the runtime
    marker = MARKER.encode()
    kept = [
        p.relative_to(world.home).as_posix()
        for p in world.home.rglob("*")
        if p.is_file() and marker in p.read_bytes()
    ]
    assert kept == []


def test_a_test_without_the_world_gets_a_home_of_its_own(tmp_path: Path) -> None:
    # the root conftest's per-test home: an e2e test that does not ask for `world` (whose
    # home is the module's) never reaches the real DEBOX_HOME
    assert os.environ["DEBOX_HOME"] == str(tmp_path / "debox_home")
