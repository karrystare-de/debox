"""The main workspace: Jupyter in the notebook module scope, with debox and the tenant."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from debox.contracts import Status
from debox.core import jupyter
from debox.core.tenant import TenantContext, debox_home, resolve_tenant
from debox.notebook import MODULE, handlers
from debox.runtime import Dispatcher, NullRunStore
from debox.storage import MODULE as STORAGE
from debox.tenants import service


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res.report


def err(res, code):
    assert res.status is Status.FAILED and res.errors[0].code == code, res.errors
    assert res.errors[0].hint
    return res.errors[0]


@pytest.fixture
def d():
    service.create(debox_home(), "acme")
    disp = Dispatcher(resolve_tenant(debox_home(), "acme"), {}, NullRunStore())
    disp.register(STORAGE)
    disp.register(MODULE)
    yield disp
    disp.close()


@pytest.fixture
def started(monkeypatch):
    calls: list[dict] = []
    stopped: list[int] = []

    def fake_popen(argv, *, cwd, env, log):
        calls.append({"argv": argv, "cwd": cwd, "env": env})
        info = {"pid": 77, "port": 8890, "url": "http://localhost:8890/", "token": "tok"}
        info["root_dir"] = str(cwd)
        Path(env["JUPYTER_RUNTIME_DIR"], "jpserver-77.json").write_text(json.dumps(info))
        return type("P", (), {"poll": lambda self: None, "pid": 77})()

    monkeypatch.setattr(jupyter, "popen", fake_popen)
    monkeypatch.setattr(jupyter, "alive", lambda info: info["pid"] not in stopped)
    monkeypatch.setattr(jupyter, "shutdown", lambda info: stopped.append(info["pid"]))
    monkeypatch.setattr(handlers, "installed", lambda: True)
    return calls


def test_main_notebook_env_has_tenant(d, started, monkeypatch):
    monkeypatch.setenv("SOME_USER_VAR", "kept")  # the main workspace keeps the user's env
    d = Dispatcher(
        TenantContext("acme", debox_home() / "tenants/acme", "dev", False),
        {},
        NullRunStore(),
    )
    d.register(STORAGE)
    d.register(MODULE)
    rep = ok(d.dispatch("notebook.start", port=8890))
    (call,) = started
    scope = debox_home() / "tenants/acme/files/notebook"
    env = call["env"]
    assert env["DEBOX_HOME"] == str(debox_home()) and env["DEBOX_TENANT"] == "acme"
    assert env["DEBOX_ENVIRONMENT"] == "dev" and env["SOME_USER_VAR"] == "kept"
    temp = debox_home() / "tenants/acme/temp"
    assert env["TEMP"] == env["TMP"] == env["TMPDIR"] == str(temp)
    assert call["cwd"] == scope and f"--ServerApp.root_dir={scope}" in call["argv"]
    assert "--port=8890" in call["argv"]
    assert rep["url"] == "http://localhost:8890/lab" and "tok" not in repr(rep)
    assert ok(d.dispatch("storage.show", scope="notebook"))["owner"] == "notebook"
    again = ok(d.dispatch("notebook.start"))  # one server per tenant: reuse it
    assert again["pid"] == 77 and "already running" in again["note"] and len(started) == 1
    assert ok(d.dispatch("notebook.list"))["servers"][0]["port"] == 8890
    assert ok(d.dispatch("notebook.stop"))["stopped"][0]["pid"] == 77
    assert ok(d.dispatch("notebook.list"))["servers"] == []
    d.close()


def test_notebook_without_jupyter(d, monkeypatch):
    monkeypatch.setattr(handlers, "installed", lambda: False)
    e = err(d.dispatch("notebook.start"), "NOT_INSTALLED")
    assert "uv sync --extra notebook" in e.hint


def test_wait_runs_in_the_foreground(d, monkeypatch):
    ran = []
    monkeypatch.setattr(handlers, "installed", lambda: True)
    monkeypatch.setattr(jupyter, "run", lambda argv, *, cwd, env: ran.append(argv) or 0)
    assert ok(d.dispatch("notebook.start", wait=True))["exit_code"] == 0
    assert ran and "--no-browser" not in ran[0]


def test_stop_with_nothing_running(d):
    rep = ok(d.dispatch("notebook.stop"))
    assert rep["stopped"] == []


def test_cli_has_notebook_start_wait():
    from debox.cli.main import main

    with pytest.raises(SystemExit) as exc:
        main(["notebook", "start", "--help"])
    assert exc.value.code == 0


def test_session_reads_environment_from_env(monkeypatch):
    import debox

    service.create(debox_home(), "acme")
    monkeypatch.setenv("DEBOX_ENVIRONMENT", "dev")
    with debox.session() as s:
        assert s.context.environment == "dev"
