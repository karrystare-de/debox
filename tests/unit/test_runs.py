"""Run history: recording through the Dispatcher, sanitizing, abandonment and retries."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from debox.cli import main
from debox.contracts import ErrorCategory, Status
from debox.handlers import build_dispatcher
from debox.modules.database import AdapterRegistry
from debox.runs.store import RunStore, hashed_paths, sanitize
from debox.runtime import Dispatcher, Handler, HandlerError, Outcome


class Echo(Handler):
    """Fails without binds; reports progress three times."""

    name = "t.echo"
    safety_tier = "S2"

    def on_handle(self, request):
        for i in range(3):
            self.context.progress(step=i)
        if request.params.get("fail"):
            raise HandlerError(ErrorCategory.EXECUTION, "BOOM", "it failed")
        if request.params.get("interrupt"):
            raise KeyboardInterrupt
        if "binds" not in request.params:
            raise HandlerError(ErrorCategory.INVALID_INPUT, "NO_BINDS", "binds needed")
        return Outcome(report={"binds": sorted(request.params["binds"])})


@pytest.fixture
def home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return home


@pytest.fixture
def dispatcher(home):
    with build_dispatcher({"home": str(home)}, adapters=AdapterRegistry([])) as d:
        d.register(Echo.name, Echo, safety_tier=Echo.safety_tier)
        yield d


def store(home):
    return RunStore(home)


def test_sanitize_hashes_secrets_and_bind_values_only():
    params = {
        "binds": {"d": "2026-12-01"},
        "password_env": "PW",
        "nested": {"secret_token": "x", "binds": {"k": 1}, "value": "kept"},
        "value": "kept-outside-vault",
    }
    out = sanitize("db.extract", params)
    assert out["binds"]["d"].startswith("sha256:")
    assert out["password_env"] == "PW"
    assert out["nested"]["secret_token"].startswith("sha256:")
    assert out["nested"]["binds"]["k"].startswith("sha256:")
    assert out["value"] == "kept-outside-vault"
    assert sanitize("vault.bind", {"name": "dev", "value": "pw"})["value"].startswith("sha256:")
    assert sorted(hashed_paths(out)) == [
        ("binds", "d"),
        ("nested", "binds", "k"),
        ("nested", "secret_token"),
    ]


def test_runs_are_recorded_without_secret_values(dispatcher, home):
    ok = dispatcher.dispatch("t.echo", {"binds": {"d": "secret-bind-value"}})
    bad = dispatcher.dispatch("t.echo", {"fail": True})
    runs = {r["run_id"]: r for r in store(home).recent()}
    assert runs[ok.result.run_id]["status"] == "success"
    assert runs[ok.result.run_id]["safety_tier"] == "S2"
    assert (runs[bad.result.run_id]["status"], runs[bad.result.run_id]["error_code"]) == (
        "failed",
        "BOOM",
    )
    shown = store(home).get(ok.result.run_id)
    assert shown["params"]["binds"]["d"].startswith("sha256:")
    assert shown["result"]["status"] == "success"
    for path in (home / "state").glob("registry.sqlite*"):
        assert b"secret-bind-value" not in path.read_bytes()
    assert [r["run_id"] for r in store(home).recent(failed=True)] == [bad.result.run_id]


def test_progress_is_throttled_and_logged(home):
    times = iter(datetime(2026, 12, 5, tzinfo=UTC) + timedelta(seconds=6 * i) for i in range(10))
    d = Dispatcher({"home": str(home)}, clock=lambda: next(times), run_store=store(home))
    d.register(Echo.name, Echo)
    out = d.dispatch("t.echo", {"binds": {}})
    events = store(home).get(out.result.run_id)["events"]
    # progress at +6 s, +12 s (skipped: 6 s later), +18 s (12 s after the first)
    assert [e["detail"] for e in events] == [{"step": 0}, {"step": 2}]
    log = (home / "logs" / f"{out.result.run_id}.jsonl").read_text().splitlines()
    assert [json.loads(line)["kind"] for line in log] == ["progress", "progress"]


def test_an_interrupted_run_is_failed_and_cancelled(dispatcher, home):
    with pytest.raises(KeyboardInterrupt):
        dispatcher.dispatch("t.echo", {"interrupt": True})
    (run,) = store(home).recent()
    assert (run["status"], run["error_code"]) == ("failed", "CANCELLED")
    assert store(home).get(run["run_id"])["events"][-1]["kind"] == "cancel"


def test_a_crashed_run_becomes_abandoned(dispatcher, home):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    out = dispatcher.dispatch("t.echo", {"binds": {}})
    con = sqlite3.connect(home / "state" / "registry.sqlite")
    now = datetime.now(UTC).isoformat()
    for run_id, pid in (("crashed", dead.pid), ("alive", None)):
        con.execute(
            "INSERT INTO runs (run_id, operation, status, params_json, pid, heartbeat_at, "
            "started_at) VALUES (?, 't.echo', 'running', '{}', ?, ?, ?)",
            (run_id, pid, now, now),
        )
    con.execute("UPDATE runs SET pid = ? WHERE run_id = 'alive'", (__import__("os").getpid(),))
    con.commit()
    con.close()
    statuses = {r["run_id"]: r["status"] for r in store(home).recent()}
    assert statuses == {"crashed": "abandoned", "alive": "running", out.result.run_id: "success"}


def test_retry_needs_hashed_values_again_and_links_attempts(dispatcher, home):
    first = dispatcher.dispatch("t.echo", {"binds": {"d": "v1"}, "fail": True})
    run_id = first.result.run_id

    refused = dispatcher.dispatch("runs.retry", {"run_id": run_id})
    assert refused.result.errors[0].code == "RETRY_NEEDS_VALUES"
    assert "binds.d" in refused.result.errors[0].message

    retried = dispatcher.dispatch(
        "runs.retry", {"run_id": run_id, "params": {"binds": {"d": "v2"}, "fail": False}}
    )
    assert retried.result.status is Status.SUCCESS
    child_id = retried.report["retry_run_id"]
    assert store(home).get(child_id)["attempt_of"] == run_id
    assert retried.report["report"] == {"binds": ["d"]}

    for params, code in (
        ({"run_id": "nope"}, "RUN_NOT_FOUND"),
        ({"run_id": retried.result.run_id}, "NOT_RETRYABLE"),
        ({}, "MISSING_PARAMS"),
    ):
        assert dispatcher.dispatch("runs.retry", params).result.errors[0].code == code


def test_nothing_is_recorded_before_home_exists(tmp_path):
    home = tmp_path / "not-yet"
    with build_dispatcher({"home": str(home)}, adapters=AdapterRegistry([])) as d:
        assert d.dispatch("system.operations").result.status is Status.SUCCESS
    assert not home.exists()


def test_a_broken_store_never_fails_the_run(home, caplog):
    (home / "state" / "registry.sqlite").mkdir(parents=True)  # cannot be opened
    with build_dispatcher({"home": str(home)}, adapters=AdapterRegistry([])) as d:
        assert d.dispatch("system.operations").result.status is Status.SUCCESS
    assert "run history" in caplog.text


def test_cli_list_show_and_retry(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    assert main(["init"]) == 0  # history starts once the home exists
    assert main(["registry", "set", "m", "k", "v"]) == 0
    capsys.readouterr()
    assert main(["runs", "list", "--operation", "registry.set"]) == 0
    (run,) = json.loads(capsys.readouterr().out)["runs"]
    assert main(["runs", "show", run["run_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["params"]["value"] == "v"
    assert main(["runs", "retry", run["run_id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "success"
