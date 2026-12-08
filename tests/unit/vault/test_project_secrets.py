"""A project's task gets its approved profiles from the real `vault.secret_env`."""

from __future__ import annotations

import shutil

import pytest
from tests.unit.vault.vault_helpers import SECRET, failed, ok, run_rows, session

from debox.storage import projects
from debox.testing import MemorySecrets, add_profile

GIT = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
PROJECT = {"tasks": {"show": "python -m fx"}, "secrets": {"API": "fx-api", "WH": "warehouse"}}


@pytest.fixture
def spawned(monkeypatch):
    """The process seam: record the task's env instead of starting it."""
    calls: list[dict[str, str]] = []

    def fake(argv, *, cwd, env):
        calls.append(dict(env))
        return 0

    monkeypatch.setattr(projects, "spawn", fake)
    monkeypatch.setattr(projects, "find_uv", lambda: "/bin/uv")
    return calls


@GIT
def test_storage_run_gets_the_real_secret_env(spawned):
    with session() as s:
        add_profile(s, "fx-api", "echo", secret=SECRET, settings={"host": "fx.example"})
        add_profile(s, "warehouse", "echo", settings={"port": 5432})  # no secret
        ok(s.dispatch("storage.create", scope="p", kind="project", project=PROJECT))
        ok(s.dispatch("storage.approve_secrets", scope="p", confirm=True))
        res = s.dispatch("storage.run", scope="p", task="show")
        assert ok(res)["exit_code"] == 0
        (env,) = spawned
        assert {k: v for k, v in env.items() if k.startswith(("API_", "WH_"))} == {
            "API_HOST": "fx.example",
            "API_SECRET": SECRET,
            "WH_PORT": "5432",  # and no WH_SECRET
        }
        assert SECRET not in res.to_json() and SECRET not in run_rows(s)


@GIT
def test_storage_run_refused_for_a_profile_of_another_environment(spawned):
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        add_profile(s, "fx-api", "echo", secret=SECRET, tag="prod")
        add_profile(s, "warehouse", "echo")
        ok(s.dispatch("storage.create", scope="p", kind="project", project=PROJECT))
        ok(s.dispatch("storage.approve_secrets", scope="p", confirm=True))
        e = failed(s.dispatch("storage.run", scope="p", task="show"), "PROFILE_WRONG_ENVIRONMENT")
        assert "--environment prod" in e.hint
        assert spawned == []
    with session(environment="prod", secrets=secrets) as s:
        ok(s.dispatch("storage.run", scope="p", task="show"))
        assert spawned[0]["API_SECRET"] == SECRET
