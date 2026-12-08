"""`runtimes explain` (Task 16b): a call planned without running it. It names the features,
the runtime the call would use, what it would install and what it would be granted, and
changes nothing. Storage is the fake one of `runtimes_helpers`, which records every call."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

import pytest
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    BUILT_AT,
    Defined,
    checkout_fixture,
    err,
    fake_storage,
    ok,
    storage_fixture,
)
from tests.unit.runtimes.test_manual import files_of

from debox.artifacts import MODULE as ARTIFACTS
from debox.cli import main
from debox.contracts import Status
from debox.core.config import ConnectorConfig, ModuleConfig
from debox.core.params import Params
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, Handler, ModuleSpec, Outcome, Request
from debox.dispatch.planner import debox_version
from debox.runs import MODULE as RUNS
from debox.runs.catalog import RunCatalog
from debox.runtimes import MODULE as RUNTIMES
from debox.runtimes.catalog import RuntimeCatalog, RuntimeRow
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.select import auto_name
from debox.session import session
from debox.tenants import service

MARKER = "EXPLAIN-S3CRET-MARKER-41"
FETCHED: list[str] = []  # the profiles whose secret the fake vault gave out


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str


class Resolve(Handler):
    """Resolve a profile (a fake vault): its settings hold the marker."""

    name = "vault.resolve"
    module = "vault"
    params_cls = NameParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"platform": "fakeplat", "settings": {"token": MARKER}})


class VaultSecret(Handler):
    """Return a profile's secret (a fake vault)."""

    name = "vault.secret"
    module = "vault"
    params_cls = NameParams
    safety_tier = "S2"

    def on_handle(self, request: Request) -> Outcome:
        FETCHED.append(request.params.name)
        return Outcome(report={"secret": MARKER})


@dataclass(frozen=True, kw_only=True)
class QueryParams(Params):
    profile: str = field(metadata={"complete": "profile"})
    sql: str
    binds: dict[str, Any] = field(default_factory=dict)
    to_scope: str = field(default="raw", metadata={"complete": "scope"})
    dry_run: bool = False


class Query(Handler):
    """Read rows, run a child, and register what it made (a fake plugin)."""

    name = "fakedb.query"
    module = "fakedb"
    params_cls = QueryParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.ask("storage.show", scope=params.to_scope)
        planner.child("fakedb.inner", profile=params.profile)
        planner.defer("artifacts.register", type="fakedb", name="rows")

    def on_handle(self, request: Request) -> Outcome:
        raise AssertionError("explain never runs the call")


@dataclass(frozen=True, kw_only=True)
class ProfileParams(Params):
    profile: str = field(metadata={"complete": "profile"})


class Inner(Handler):
    """A child the query runs in the runtime."""

    name = "fakedb.inner"
    module = "fakedb"
    params_cls = ProfileParams
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        raise AssertionError("explain never runs the call")


class Count(Handler):
    """A main-side read (runs in main)."""

    name = "fakedb.count"
    module = "fakedb"
    params_cls = ProfileParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        raise AssertionError("explain never runs the call")


class FakeConnection(ConnectorConfig):
    pass


VAULT = ModuleSpec("vault", ModuleConfig, (Resolve, VaultSecret))
FAKEDB = ModuleSpec(
    "fakedb",
    ModuleConfig,
    (Query, Inner, Count),
    artifact_types=("fakedb",),
    connector_configs={"fakeplat": FakeConnection},
)
QUERY = {"profile": "prod", "sql": "select :x from t", "binds": {"x": MARKER}}
NEEDED = "fakedb[fakeplat]"
PLANNED: list[Params] = []  # the params the fake loader's plan hook got


@dataclass(frozen=True, kw_only=True)
class LoadParams(Params):
    tables: list[str] = field(metadata={"help": "Tables to load."})
    limit: int = field(default=10, metadata={"help": "Rows per table."})
    token: str = field(default="", metadata={"help": "A token (never shown).", "secret": True})
    mode: Literal["full", "delta"] = field(default="full", metadata={"help": "How to load."})
    to_scope: str = field(default="", metadata={"help": "Where to.", "complete": "scope"})


class Load(Handler):
    """Load tables (a fake plugin the CLI explains)."""

    name = "fakeload.load"
    module = "fakeload"
    params_cls = LoadParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        PLANNED.append(params)
        planner.defer("artifacts.register", type="fakeload", name="loaded")

    def on_handle(self, request: Request) -> Outcome:
        raise AssertionError("explain never runs the call")


LOAD = ModuleSpec("fakeload", ModuleConfig, (Load,), artifact_types=("fakeload",))


def tenant():
    return resolve_tenant(debox_home(), "acme")


def add_runtime(storage, name: str, *features: str, **fields) -> None:
    """A ready runtime `name` with `features`: its row, and its scope in the fake storage."""
    base = {
        "status": "ready",
        "made_by": "manual",
        "debox_version": debox_version(),
        "created_at": BUILT_AT,
        "built_at": BUILT_AT,
    }
    scope = f"runtimes/{name}"
    row = RuntimeRow(name=name, scope=scope, features=features, **base | fields)
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        cat.add(row)
    storage.scopes[scope] = "runtime"
    storage.defs[scope] = Defined(features=list(features), built_at=BUILT_AT)


def rows() -> list[RuntimeRow]:
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        return cat.all()


@pytest.fixture(name="make_x")
def make_x_fixture(storage, checkout):
    """make_x(**configs): a dispatcher for tenant acme that records runs, with the runtimes
    module, the fake storage (it has a scope `raw`), artifacts, a fake vault and a fake
    database plugin."""
    FETCHED.clear()
    storage.scopes["raw"] = "folder"
    made = []

    def make(**configs):
        if not (debox_home() / "tenants" / "acme").exists():
            service.create(debox_home(), "acme")
        disp = Dispatcher(tenant(), configs, RUNS.run_store(tenant()))
        for spec in (fake_storage(storage), RUNTIMES, ARTIFACTS, RUNS, VAULT, FAKEDB):
            disp.register(spec)
        made.append(disp)
        return disp

    yield make
    for disp in made:
        disp.close()


@pytest.fixture(name="x")
def x_fixture(make_x):
    return make_x()


def explain(d, operation: str, params: dict | None = None):
    return d.dispatch("runtimes.explain", operation=operation, params=params or {})


def test_explain_shows_names_never_values(x, storage):
    res = explain(x, "fakedb.query", QUERY)
    got = ok(res)
    assert got["operation"] == "fakedb.query" and got["runs_in"] == "runtime"
    assert got["features"] == ["fakedb", NEEDED]
    assert (got["runtime"], got["install"]) == ("default", [NEEDED])
    assert got["profiles"] == ["prod"] and got["scopes"] == ["raw"]
    assert got["reads"] == ["storage.show", "vault.resolve", "vault.secret"]
    assert (got["children"], got["writes"]) == (["fakedb.inner"], ["artifacts.register"])
    assert FETCHED == []  # the secret is named, never fetched
    # no value reaches the result: not the params, not the answers (the profile's settings)
    for text in (res.to_json(), repr(res), *(f"{i.message} {i.hint}" for i in res.warnings)):
        assert MARKER not in text and "select :x" not in text
    with RunCatalog.for_tenant(tenant()) as cat:
        history = cat.rows("SELECT * FROM runs")
    assert {r["operation"] for r in history} >= {"runtimes.explain", "vault.resolve"}
    assert MARKER not in json.dumps(history, default=str)  # explain's params are redacted
    assert home_holds(MARKER) == [] and home_holds("select :x") == []  # nor any other file
    # a bad param is the operation's own error, without its value
    bad = explain(x, "fakedb.query", {**QUERY, "sql": 7, "limt": MARKER})
    e = err(bad, "INVALID_PARAMS")
    assert "QueryParams" in e.message and "`limt`" in e.message and "`sql`" in e.message
    assert MARKER not in f"{e.message} {e.hint}"
    assert FETCHED == []
    # the failed explain's run holds no value either, and nothing else under DEBOX_HOME does
    with RunCatalog.for_tenant(tenant()) as cat:
        (failed,) = cat.rows("SELECT * FROM runs WHERE id = ?", (bad.run_id,))
    assert failed["operation"] == "runtimes.explain" and failed["status"] == "failed"
    assert MARKER not in json.dumps(failed, default=str)
    assert home_holds(MARKER) == [] and home_holds("select :x") == []


def artifacts(d) -> list:
    return list(ok(d.dispatch("artifacts.find", status="all"))["artifacts"])


def test_explain_changes_nothing(make_x, storage):
    x = make_x()
    add_runtime(storage, "default", "fakedb")  # lacks fakedb[fakeplat]
    add_runtime(storage, "old", NEEDED, expires_at="2026-01-31T00:00:00+00:00")
    made_before, rows_before = artifacts(x), rows()  # first: reading makes its catalog
    home_before = files_of(debox_home())
    start = len(storage.calls)
    for config in ({}, {"auto_install": False}, {"auto_create": False}):
        d = make_x(runtimes=RuntimesConfig(**config))
        for operation, params in (("fakedb.query", QUERY), ("fakedb.count", {"profile": "p"})):
            assert ok(explain(d, operation, params))["operation"] == operation
    assert rows() == rows_before and artifacts(x) == made_before
    # storage was only read: no runtime made, installed or rebuilt, and no temp scope
    seen = {op for op, _, _ in storage.calls[start:]}
    assert seen == {"storage.show", "storage.env_status"}
    # no lock folder and nothing else on disk: only the catalogs changed (the run history)
    home_after = files_of(debox_home())
    every = home_before.keys() | home_after.keys()
    changed = {k for k in every if home_before.get(k) != home_after.get(k)}
    assert all(k.startswith("tenants/acme/catalogs/runs.sqlite") for k in changed), changed
    assert not (tenant().temp / "runtimes").exists()
    assert FETCHED == []


def test_explain_says_which_runtime_and_what_it_would_install(make_x, storage):
    x = make_x()
    first = ok(explain(x, "fakedb.query", QUERY))
    assert first["runtime"] == "default" and first["install"] == [NEEDED]
    assert "create runtime default" in first["would"] and NEEDED in first["would"]
    assert first["on_conflict"] == auto_name([NEEDED])
    add_runtime(storage, "default")
    into = ok(explain(x, "fakedb.query", QUERY))
    assert into["would"] == f"install {NEEDED} into runtime default"
    storage.stale["runtimes/default"] = {"plugins/fakedb/pyproject.toml": {"runtime": "a"}}
    synced = ok(explain(x, "fakedb.query", QUERY))
    assert synced["would"] == (
        "sync runtime default first, as plugins/fakedb/pyproject.toml changed; "
        f"then install {NEEDED} into it"
    )
    add_runtime(storage, "dev", NEEDED, "dataset")
    used = ok(explain(x, "fakedb.query", QUERY))
    assert (used["runtime"], used["install"], used["would"]) == ("dev", [], "use runtime dev")
    assert "on_conflict" not in used


def test_explain_says_when_a_runtime_would_be_rebuilt(x, storage):
    add_runtime(storage, "default", NEEDED, expires_at="2026-01-31T00:00:00+00:00")
    assert ok(explain(x, "fakedb.query", QUERY))["would"] == (
        "rebuild runtime default first, as it expired on 2026-01-31"
    )
    with RuntimeCatalog.for_tenant(tenant()) as cat:
        cat.update("default", status="building")
    got = ok(explain(x, "fakedb.query", QUERY))
    assert got["would"].startswith("rebuild runtime default first, as a change of it stopped")
    assert rows()[0].status == "building"  # explaining marks nothing


def test_explain_says_when_the_call_would_stop(make_x, storage):
    d = make_x(runtimes=RuntimesConfig(auto_create=False))
    res = explain(d, "fakedb.query", QUERY)
    got = ok(res)
    assert got["runtime"] == "default" and got["would"].startswith("stop: ")
    (w,) = res.warnings
    assert w.code == "FEATURE_MISSING" and "debox runtimes create default" in w.hint
    add_runtime(storage, "default", NEEDED, status="broken", last_error_code="REMOVING")
    res = explain(d, "fakedb.query", QUERY)
    assert ok(res)["would"].startswith("stop: RUNTIME_BEING_REMOVED: ")
    assert [w.code for w in res.warnings] == ["RUNTIME_BEING_REMOVED"]


def test_explaining_a_dry_run_lists_no_writes(x):
    # the call's own dry run is never granted a write, so explain names none
    got = ok(explain(x, "fakedb.query", {**QUERY, "dry_run": True}))
    assert got["writes"] == [] and got["children"] == ["fakedb.inner"]
    assert got["reads"] == ["storage.show", "vault.resolve", "vault.secret"]
    assert ok(explain(x, "fakedb.query", QUERY))["writes"] == ["artifacts.register"]


def test_explain_of_a_main_side_operation_says_so(x, storage):
    start = len(storage.calls)
    got = ok(explain(x, "fakedb.count", {"profile": "prod"}))
    assert got["runs_in"] == "main" and "runs in main" in got["note"]
    assert set(got) == {"operation", "runs_in", "note"}
    assert storage.calls[start:] == [] and FETCHED == []
    assert ok(explain(x, "runtimes.list"))["runs_in"] == "main"


def test_explain_of_an_unknown_operation_names_a_close_one(x):
    e = err(explain(x, "fakedb.qeury"), "UNKNOWN_OPERATION")
    assert "fakedb.query" in e.hint
    res = x.dispatch("runtimes.explain", operation="fakedb.query", params={"x": 1})
    assert res.status is Status.FAILED and res.errors[0].code == "INVALID_PARAMS"


def test_explain_completes_operation_names(capsys):
    assert main(["_complete", "runtimes", "explain", "runtimes.ex"]) == 0
    assert capsys.readouterr().out.split() == ["runtimes.explain"]
    assert main(["_complete", "runtimes", "explain", ""]) == 0
    offered = capsys.readouterr().out.split()
    assert {"runtimes.list", "storage.show"} <= set(offered) and "@last" not in offered


@pytest.fixture(name="cli")
def cli_fixture(monkeypatch, capsys):
    """cli(*argv) -> (exit code, stdout, stderr): the real CLI in tenant acme, with the fake
    loader plugin registered."""
    from debox import modules

    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, LOAD))
    PLANNED.clear()
    assert main(["tenant", "create", "acme"]) == 0
    capsys.readouterr()

    def run(*argv: str) -> tuple[int, str, str]:
        code = main(["--tenant", "acme", *argv])
        out, err = capsys.readouterr()
        return code, out, err

    return run


def home_holds(marker: str) -> list[str]:
    """The files under DEBOX_HOME whose bytes hold `marker`."""
    home = debox_home()
    return [
        str(f.relative_to(home))
        for f in home.rglob("*")
        if f.is_file() and marker.encode() in f.read_bytes()
    ]


def test_explain_in_the_cli_takes_the_operations_own_flags(cli):
    # the design's form: OPERATION, then its own flags, parsed by its own parser (typed values,
    # a list as a repeated flag); --json after them is still the global flag
    argv = ["fakeload.load", "--tables", "a", "--tables", "b", "--limit", "5"]
    code, out, err = cli("runtimes", "explain", *argv, "--token", MARKER, "--json")
    assert code == 0, err
    got = json.loads(out)["report"]
    assert (got["operation"], got["writes"]) == ("fakeload.load", ["artifacts.register"])
    (planned,) = PLANNED
    assert (planned.tables, planned.limit, planned.token) == (["a", "b"], 5, MARKER)
    assert MARKER not in out + err and home_holds(MARKER) == []  # explain's params: redacted
    # its words in a shell need no quotes: the same line runs in bash, cmd.exe and PowerShell
    code, out, err = cli("runtimes", "explain", "fakeload.load", "--tables", "a")
    assert code == 0 and "writes: artifacts.register" in out, err


def test_explain_in_the_cli_refuses_a_bad_flag_as_the_operation_would(cli):
    code, out, _ = cli(
        "runtimes", "explain", "fakeload.load", "--tables", "a", "--limt", MARKER, "--json"
    )
    (e,) = json.loads(out)["errors"]
    assert code != 0 and e["code"] == "INVALID_PARAMS"
    assert e["message"] == "LoadParams: unknown flag `--limt` (and 1 word not shown)"
    assert "Did you mean `--limit`?" in e["hint"]
    # two misspelled flags in a row: the first is named; the second may be its value, so not
    code, out, _ = cli("runtimes", "explain", "fakeload.load", "--tabels", "--limt", "--json")
    (e,) = json.loads(out)["errors"]
    assert "tabels`" in e["message"] and "limt" not in e["message"]
    code, out, _ = cli("runtimes", "explain", "fakeload.load", "--limit", "x", "--json")
    (e,) = json.loads(out)["errors"]
    assert e["code"] == "INVALID_PARAMS" and "`limit`: expected int" in e["message"]
    assert "missing required parameter `tables`" in e["message"]
    code, out, _ = cli("runtimes", "explain", "fakeload.load", "--tables", "a", MARKER, "--json")
    (e,) = json.loads(out)["errors"]
    assert e["code"] == "INVALID_PARAMS" and "--help" in e["hint"]
    assert MARKER not in out and home_holds(MARKER) == [] and PLANNED == []


@pytest.mark.parametrize(
    "words, near",
    [
        (["runtimes.install", "dev", "--expires_after", "7"], "--expires-after"),
        (["runtimes.install", "dev", "--features", "db"], None),
        (["runtimes.remove", "dev", "--dry_run"], "--dry-run"),
    ],
)
def test_explain_in_the_cli_parses_the_words_as_the_operations_own_command(cli, words, near):
    # a flag the operation's own command does not know is refused as that command refuses
    # it, with the close flag; never turned into a field (`--dry_run` is not dry_run=True)
    group, _, op = words[0].partition(".")
    _, out, _ = cli(group, op, *words[1:], "--json")
    (own,) = json.loads(out)["errors"]
    code, out, err = cli("runtimes", "explain", *words, "--json")
    (e,) = json.loads(out)["errors"]
    assert (code, e["code"]) == (2, "INVALID_PARAMS"), err
    cls = {"runtimes.install": "InstallParams", "runtimes.remove": "RemoveParams"}[words[0]]
    assert e["message"] == f"{cls}: {own['message']}" and "unknown flag `" in e["message"]
    if near is not None:
        assert f"Did you mean `{near}`?" in e["hint"] and f"Did you mean `{near}`?" in own["hint"]
    assert f"Run: debox runtimes explain {words[0]} --help" in e["hint"]


def test_last_in_the_operations_params_names_what_it_would_in_its_own_call(cli):
    assert cli("storage", "create", "landing")[0] == 0
    code, out, err = cli(
        "runtimes", "explain", "fakeload.load", "--tables", "a", "--to-scope", "@last"
    )
    assert code == 0, err
    assert PLANNED[-1].to_scope == "landing"  # resolved, as `fakeload load` resolves it
    with session("acme") as s:  # the Python API's dict too
        params = {"tables": ["a"], "to_scope": "@last"}
        ok(s.dispatch("runtimes.explain", operation="fakeload.load", params=params))
    assert PLANNED[-1].to_scope == "landing"


def test_explain_in_the_cli_takes_a_positional_field_positionally(cli):
    code, out, err = cli("runtimes", "explain", "runtimes.install", "dev", "db", "dataset")
    assert code == 0 and "runs_in: main" in out, err


PASSWORD = "Hunter2pwS3CRET"  # no dash: a flag-looking word keeps its spelling in errors


@pytest.mark.parametrize(
    "words",
    [
        ["runtimes.install", "dev", "--pakage", f"-{PASSWORD}"],
        ["runtimes.install", "dev", "--pakage", f"--{PASSWORD}"],
        ["runtimes.install", "dev", "--pakage", f"--{PASSWORD}", "-x"],
        ["fakeload.load", "--tables", "a", "--limt", f"-{PASSWORD}"],
        ["fakeload.load", "--tables", "a", f"--limt={PASSWORD}"],
    ],
)
def test_explain_in_the_cli_never_names_a_word_after_a_misspelled_flag(cli, words):
    # a word after an unknown flag may be its value (a password): only the flag is named
    for json_ in ([], ["--json"]):
        code, out, err = cli("runtimes", "explain", *words, *json_)
        said = out + err
        assert code == 2 and PASSWORD.lower() not in said.lower(), said
        assert "INVALID_PARAMS" in said and "Did you mean `" in said
        assert ("pakage`" in said) == ("--pakage" in words)
    assert home_holds(PASSWORD) == [] and PLANNED == []


@pytest.mark.parametrize(
    "words",
    [
        ["runtimes.remove", "dev", f"--dry-run={PASSWORD}"],
        ["runtimes.install", "dev", f"--e={PASSWORD}"],
    ],
)
def test_explain_in_the_cli_never_echoes_a_value_after_an_equals_sign(cli, words):
    for json_ in ([], ["--json"]):
        code, out, err = cli("runtimes", "explain", *words, *json_)
        said = out + err
        assert code == 2 and PASSWORD.lower() not in said.lower(), said
        assert ("`--dry-run` takes no value" in said) or ("ambiguous option: --e " in said)
    assert home_holds(PASSWORD) == []


@pytest.mark.parametrize(
    "words, says",
    [
        (["fakeload.load", "--tables"], "argument --tables: expected one argument"),
        (["fakeload.load", "--tables", "a", "--limit", "-x"], "--limit: expected one argument"),
        (["runtimes.install", "dev", "--package"], "argument --package: expected one argument"),
        (["runtimes.install", "dev", "--expires-after", "-x"], "expected one argument"),
        (["runtimes.remove", "dev", "--dry-run=x"], "`--dry-run` takes no value"),
    ],
)
def test_explain_in_the_cli_reports_what_the_operations_parser_refuses(cli, words, says):
    # the operation's own parser refused them: a rendered error, never a traceback
    help_ = f"Run: debox runtimes explain {words[0]} --help"
    code, out, err = cli("runtimes", "explain", *words, "--json")
    (e,) = json.loads(out)["errors"]
    assert (code, e["code"]) == (2, "INVALID_PARAMS") and says in e["message"], err
    assert e["message"].split(": ")[0] in ("LoadParams", "InstallParams", "RemoveParams")
    assert help_ in e["hint"]
    code, out, err = cli("runtimes", "explain", *words)
    assert (code, out) == (2, "") and err.startswith("error INVALID_PARAMS: ") and says in err
    assert help_ in err and PLANNED == []


def test_explain_in_the_cli_refuses_a_bad_choice_as_the_call_would(cli):
    words = ["runtimes", "explain", "fakeload.load", "--tables", "a", "--mode", "fulll"]
    code, out, _ = cli(*words, "--json")
    (e,) = json.loads(out)["errors"]
    assert (code, e["code"]) == (2, "INVALID_PARAMS")
    assert e["message"] == "LoadParams: `mode`: expected one of full|delta, got str"
    code, out, err = cli(*words)
    assert (code, out) == (2, "") and "`--mode`: expected one of full|delta" in err


def test_explain_in_the_cli_takes_its_params_as_json_too(cli):
    params = json.dumps({"tables": ["a"], "limit": 2})
    code, out, err = cli("runtimes", "explain", "fakeload.load", "--params", params, "--json")
    assert code == 0, err
    assert json.loads(out)["report"]["writes"] == ["artifacts.register"]
    assert (PLANNED[0].tables, PLANNED[0].limit) == (["a"], 2)
    both = ["--params", params, "fakeload.load", "--tables", "b", "--json"]
    code, out, _ = cli("runtimes", "explain", *both)
    (e,) = json.loads(out)["errors"]
    assert e["code"] == "INVALID_ARGS" and "--params" in e["message"]


def test_explain_in_the_cli_gives_the_operations_own_help_and_completion(cli, capsys):
    with pytest.raises(SystemExit) as done:
        main(["runtimes", "explain", "fakeload.load", "--help"])
    assert done.value.code == 0
    out = capsys.readouterr().out
    assert "debox runtimes explain fakeload.load" in out
    assert "--tables" in out and "Tables to load." in out
    with pytest.raises(SystemExit):
        main(["runtimes", "explain", "--help"])
    assert "OPERATION's own flags" in capsys.readouterr().out
    assert main(["_complete", "runtimes", "explain", "fakeload.load", "--ta"]) == 0
    assert capsys.readouterr().out.split() == ["--tables"]


def test_every_runtimes_operation_has_a_whole_sentence_of_help():
    # the help is the docstring's first line: a summary over two lines is cut mid-sentence
    from debox.session import operations

    ops = [o for o in operations() if o.name.startswith("runtimes.")]
    assert {"runtimes.explain", "runtimes.doctor"} <= {o.name for o in ops}
    assert [o.name for o in ops if not o.help.endswith(".")] == []
