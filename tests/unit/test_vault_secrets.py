"""Keyring secrets: ``vault.bind``, ``vault.rotate``, ``vault.test`` and ``db.*`` resolution.

An in-memory keyring backend stands in for the OS keyring; no secret may appear in a
result, report or the vault file.
"""

from __future__ import annotations

import io
import json
import sqlite3
from dataclasses import dataclass, field

import pytest

from debox.cli import main
from debox.contracts import Status, Target
from debox.handlers import build_dispatcher
from debox.modules.database import (
    AdapterRegistry,
    ConnectionReport,
    DatabaseAdapter,
    Diagnosis,
    Stage,
)

keyring = pytest.importorskip("keyring")
from keyring.backend import KeyringBackend  # noqa: E402
from keyring.errors import KeyringError, PasswordDeleteError  # noqa: E402

SERVER_PASSWORD = {"value": "old-pw-123"}  # what the fake "database" accepts


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self) -> None:
        super().__init__()
        self.items: dict[tuple[str, str], str] = {}
        self.locked = False

    def get_password(self, service, username):
        if self.locked:
            raise KeyringError("locked")
        return self.items.get((service, username))

    def set_password(self, service, username, password):
        self.items[(service, username)] = password

    def delete_password(self, service, username):
        if self.items.pop((service, username), None) is None:
            raise PasswordDeleteError("missing")


@dataclass
class FakeSettings:
    params: dict
    password: str | None = field(default=None, repr=False)

    def target(self) -> dict:
        return {"platform": "fake"}

    def result_target(self) -> Target:
        return Target(platform="fake", profile=self.params.get("profile"))


class PasswordProbe:
    def run(self, settings):
        if settings.password == SERVER_PASSWORD["value"]:
            return ConnectionReport([Stage("login", "passed", 1.0)])
        diagnosis = Diagnosis("FAKE-1017", "authentication", "invalid credentials", None)
        return ConnectionReport([Stage("login", "failed", error=diagnosis)])


class FakeAdapter(DatabaseAdapter):
    platform = "fake"
    connection_params = frozenset({"user", "password_env", "profile"})

    def __init__(self) -> None:
        self.connection_probe = PasswordProbe()
        self.prompted = []

    def check_driver(self):
        pass

    def resolve_settings(self, params, *, secret=None, prompt=True):
        self.prompted.append(prompt)
        password = secret
        if password is None and params.get("password_env"):
            password = {"ENV_PW": SERVER_PASSWORD["value"]}.get(params["password_env"])
        return FakeSettings(dict(params), password)

    def connect(self, settings):
        raise AssertionError("not used")

    def diagnose(self, exc, settings=None):
        return Diagnosis("FAKE", "unknown", type(exc).__name__, None)


@pytest.fixture
def ring(monkeypatch):
    backend = MemoryKeyring()
    previous = keyring.get_keyring()
    keyring.set_keyring(backend)
    SERVER_PASSWORD["value"] = "old-pw-123"
    yield backend
    keyring.set_keyring(previous)


@pytest.fixture
def run(tmp_path, ring):
    home = tmp_path / "home"
    adapter = FakeAdapter()
    outputs = []

    def run(operation, **params):
        with build_dispatcher({"home": str(home)}, adapters=AdapterRegistry([adapter])) as d:
            out = d.dispatch(operation, params)
        outputs.append(out.result.to_json() + json.dumps(dict(out.report), default=str))
        return out

    run.home, run.adapter, run.outputs = home, adapter, outputs
    return run


def add(run, name="dev", **extra):
    out = run("vault.add", name=name, platform="fake", params={"user": "u"}, **extra)
    assert out.result.status is Status.SUCCESS, out.result.errors
    return out.report


def code(out):
    return out.result.errors[0].code


def no_secret_leaked(run, *values):
    vault = (run.home / "vault" / "credentials.sqlite").read_bytes()
    for value in values:
        assert value.encode() not in vault
        assert not any(value in text for text in run.outputs)


def test_bind_stores_in_the_keyring_and_db_commands_use_it(run, ring):
    created = add(run)
    bound = run("vault.bind", name="dev", value="old-pw-123").report
    assert bound["secret_ref"] == f"keyring:debox/{created['id']}"
    assert ring.items[("debox", created["id"])] == "old-pw-123"

    out = run("db.connection_test", profile="dev")
    assert out.result.status is Status.SUCCESS
    run("vault.rename", name="dev", new_name="dev2")  # keyed by id, so a rename keeps it
    assert run("db.connection_test", profile="dev2").result.status is Status.SUCCESS
    no_secret_leaked(run, "old-pw-123")


def test_explicit_password_env_wins_over_the_keyring(run):
    add(run)
    run("vault.bind", name="dev", value="wrong")
    assert run("db.connection_test", profile="dev").result.status is Status.FAILED
    out = run("db.connection_test", profile="dev", password_env="ENV_PW")
    assert out.result.status is Status.SUCCESS


@pytest.mark.parametrize("problem", ["missing", "locked"])
def test_unavailable_secret_asks_for_a_rebind(run, ring, problem):
    add(run)
    run("vault.bind", name="dev", value="old-pw-123")
    if problem == "missing":
        ring.items.clear()
    else:
        ring.locked = True
    out = run("db.connection_test", profile="dev")
    assert code(out) == "SECRET_UNAVAILABLE"
    assert "vault bind" in out.result.errors[0].message


def test_rotate_promotes_only_after_a_successful_probe(run, ring):
    created = add(run)
    assert code(run("vault.rotate", name="dev", value="x")) == "NOT_BOUND"
    run("vault.bind", name="dev", value="old-pw-123")

    failed = run("vault.rotate", name="dev", value="new-pw-456")  # server not changed yet
    assert code(failed) == "ROTATION_FAILED"
    assert failed.result.errors[0].category.value == "permission"
    assert ring.items == {("debox", created["id"]): "old-pw-123"}  # old kept, no :next left

    SERVER_PASSWORD["value"] = "new-pw-456"
    assert run("vault.rotate", name="dev", value="new-pw-456").result.status is Status.SUCCESS
    assert ring.items == {("debox", created["id"]): "new-pw-456"}
    assert set(run.adapter.prompted) == {False}  # rotation probes never prompt
    no_secret_leaked(run, "old-pw-123", "new-pw-456")


def test_group_test_isolates_failures_and_records_them(run, ring):
    for name in ("a", "b", "c"):
        add(run, name=name, tags=["team"])
    run("vault.bind", name="a", value="old-pw-123")
    run("vault.bind", name="b", value="wrong")
    # c has no secret and no password env: it must fail without prompting
    out = run("vault.test", tag="team", jobs=3)
    assert out.result.status is Status.PARTIAL
    by_name = {r["profile"]: r for r in out.report["results"]}
    assert by_name["a"]["status"] == "passed"
    assert by_name["b"]["error_code"] == "FAKE-1017"
    assert by_name["c"]["status"] == "failed"
    assert set(run.adapter.prompted) == {False}
    assert out.result.metrics == {"profiles": 3, "passed": 1, "failed": 2}

    con = sqlite3.connect(run.home / "vault" / "credentials.sqlite")
    rows = con.execute("SELECT status, count(*) FROM connection_tests GROUP BY status").fetchall()
    con.close()
    assert sorted(rows) == [("failed", 2), ("passed", 1)]
    assert code(run("vault.test", tag="nobody")) == "NO_PROFILES"
    assert code(run("vault.test", jobs=99)) == "INVALID_PARAMS"
    no_secret_leaked(run, "old-pw-123", "wrong")


def test_cli_bind_reads_stdin_never_an_argument(tmp_path, monkeypatch, capsys, ring):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    assert main(["vault", "add", "dev", "--platform", "oracle", "--param", "user=u"]) == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO("s3cret-value\n"))
    assert main(["vault", "bind", "dev", "--stdin", "--json"]) == 0
    out = capsys.readouterr().out
    assert "s3cret-value" not in out
    assert json.loads(out)["status"] == "success"
    assert "s3cret-value" in ring.items.values()
    with pytest.raises(SystemExit):
        main(["vault", "bind", "dev", "s3cret-value"])  # positional secret is not accepted
