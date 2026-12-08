"""Storage's environment operations for runtimes (Task 13). A `FakeUv` stands in for uv: it
records every call and answers as uv would, from a tiny index of fake wheels."""

from __future__ import annotations

import base64
import dataclasses
import errno
import hashlib
import inspect
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.unit.storage.storage_helpers import CallParams, err, files, ok

from debox.core import locks
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Request
from debox.storage import MODULE, envdef, envgc, envs, projects, scopes, wheels
from debox.storage import uv as uvmod
from debox.storage.configs import StorageConfig
from debox.storage.envdef import (
    RuntimeDef,
    pin_at,
    pinned,
    read_runtime_toml,
    write_runtime_toml,
)
from debox.storage.uv import UvResult
from debox.tenants import service

CHECKOUT = Path(envdef.__file__).resolve().parents[3]
STORE = "runtimes/store"
DEV = "runtimes/dev"

# uv's own words (uv 0.13, copied from real runs against a throwaway project)
CONFLICT = """error: Failed to add dependencies
  cause: No solution found when resolving dependencies
  cause: Because all versions of tinyb depend on tinyc==2.0 and all versions of tinya depend \
on tinyc==1.0, we can conclude that all versions of tinya and all versions of tinyb are \
incompatible.
         And because your project depends on tinya==1.0 and tinyb, we can conclude that your \
project's requirements are unsatisfiable.

hint: If you want to add the package regardless of the failed resolution, provide the \
`--frozen` flag to skip locking and syncing
"""
NOT_IN_STORE = """error: No solution found when resolving dependencies
  cause: Because {name} was not found in the provided package locations and you require \
{name}, we can conclude that your requirements are unsatisfiable.
"""
MISSING_WHEEL = """error: No solution found when resolving dependencies
  cause: Because pyarrow was not found in the provided package locations and debox depends \
on pyarrow, we can conclude that your project's requirements are unsatisfiable.
"""
NETWORK = """error: Request failed after 3 retries
  Caused by: Failed to fetch: `https://bob:t0ken@mirror.example/simple/requests/`
  Caused by: error sending request for url (https://bob:t0ken@mirror.example/simple/requests/)
  Caused by: client error (Connect) via http://alice:s3cret@proxy.example:8080
  Caused by: tcp connect error: also tried https://carol:hunter2@other.example/simple
"""
LONG_PATH = """error: Failed to install: pyarrow-26.0.1-cp312-cp312-win_amd64.whl \
(pyarrow==26.0.1)
  Caused by: failed to create directory \
`C:\\very\\deep\\.venv\\Lib\\site-packages\\pyarrow\\include`: \
The filename or extension is too long. (os error 206)
"""


# -- a fake uv ------------------------------------------------------------------------------


def blob(name: str, version: str) -> bytes:
    return f"wheel {name} {version}".encode()


def digest(name: str, version: str) -> str:
    return hashlib.sha256(blob(name, version)).hexdigest()


def wheel_file(name: str, version: str) -> str:
    return f"{name.replace('-', '_')}-{version}-py3-none-any.whl"


@dataclass
class Call:
    args: list[str]
    cwd: Path
    env: dict[str, str]

    @property
    def cmd(self) -> str:
        a = self.args
        if a[0] == "pip":
            return f"pip {a[1]}"
        if a[0] == "tool":  # uv tool run ... pip download|wheel
            return "pip " + a[a.index("pip") + 1]
        return a[0]

    def opt(self, flag: str) -> str:
        return self.args[self.args.index(flag) + 1]


class FakeUv:
    """Records each call; answers like uv from `index` (name -> version) and `pins` (the
    workspace lock: package -> pinned names). `fail[cmd]` is returned instead of running."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.index = {"pyarrow": "26.0.1", "hatchling": "1.27.0", "requests": "2.32.3"}
        self.index |= {"editables": "0.5", "pytest": "9.0.0"}
        self.pins: dict[str, list[str]] = {"debox": ["pyarrow"], "debox-echo": []}
        self.fail: dict[str, UvResult] = {}
        self.tamper = False  # pip download writes bytes that do not match their hash
        self.locked: list[str] | None = None  # the wheels a runtime's lock names (None: all)
        self.hooks: dict[str, Callable[[Call], None]] = {}

    def run(self, args: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> UvResult:
        call = Call([str(a) for a in args], Path(cwd), dict(env))
        self.calls.append(call)
        if hook := self.hooks.get(call.cmd):
            hook(call)
        if call.cmd in self.fail:
            return self.fail[call.cmd]
        answer = getattr(self, "_" + call.cmd.replace(" ", "_"), None)
        return (answer(call) if answer else None) or UvResult(0, "")

    def cmds(self) -> list[str]:
        return [c.cmd for c in self.calls]

    def last(self, cmd: str) -> Call:
        return [c for c in self.calls if c.cmd == cmd][-1]

    def _export(self, c: Call) -> None:
        lines = []
        for pin in self.pins[c.opt("--package")]:  # a name, with its marker: "x ; marker"
            name, _, marker = (s.strip() for s in pin.partition(";"))
            version = self.index[name]
            spec = f"{name}=={version}" + (f" ; {marker}" if marker else "")
            lines.append(f"{spec} \\\n    --hash=sha256:{digest(name, version)}")
        Path(c.opt("-o")).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _pip_compile(self, c: Call) -> UvResult | None:
        out = []
        for raw in Path(c.args[2]).read_text(encoding="utf-8").splitlines():
            line = raw.split(";")[0].strip()
            if not line:
                continue
            name = re.split(r"[<>=!~\[ ]", line, maxsplit=1)[0].lower()
            version = line.split("==")[1].strip() if "==" in line else self.index.get(name)
            if version is None:
                return UvResult(1, NOT_IN_STORE.format(name=name))
            store = Path(c.opt("--find-links")) if "--find-links" in c.args else None
            stored = store is not None and (store / wheel_file(name, version)).is_file()
            if "--offline" in c.args and not stored:
                return UvResult(1, NOT_IN_STORE.format(name=name))
            out.append(f"{name}=={version} \\\n    --hash=sha256:{digest(name, version)}")
        Path(c.opt("-o")).write_text("\n".join(out) + "\n", encoding="utf-8")
        return None

    def _pip_download(self, c: Call) -> None:
        dest = Path(c.opt("-d"))
        dest.mkdir(parents=True, exist_ok=True)
        for raw in Path(c.opt("-r")).read_text(encoding="utf-8").splitlines():
            m = re.match(r"^([A-Za-z0-9_.-]+)==([^ ;\\]+)", raw)
            if m:
                data = b"tampered" if self.tamper else blob(m[1], m[2])
                (dest / wheel_file(m[1], m[2])).write_bytes(data)

    def _install(self, c: Call) -> None:
        """add, remove and sync: lock the wheels of the store and make the venv."""
        root = Path(c.opt("--project"))
        store = Path(c.opt("--find-links"))
        names = self.locked if self.locked is not None else [p.name for p in store.glob("*.whl")]
        lock = ["version = 1"]
        for name in sorted(names):
            lock += ["", "[[package]]", f'name = "{name.split("-")[0]}"']
            lock += [f'source = {{ registry = "{store.as_posix()}" }}']
            lock += [f'wheels = [{{ path = "{name}" }}]']
        (root / "uv.lock").write_text("\n".join(lock) + "\n", encoding="utf-8")
        python = envdef.venv_python(root)
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()

    _add = _remove = _sync = _install


# -- fixtures and helpers -------------------------------------------------------------------


class RecordingStore:
    """A run store that keeps everything it is handed, to look for secrets in it."""

    def __init__(self) -> None:
        self.started_runs: list[dict] = []
        self.seen: list[str] = []

    def started(self, **run):
        self.started_runs.append(run)
        self.seen.append(repr(run))

    def finished(self, result):
        self.seen.append(repr(result.to_dict()))

    def cancelled(self, run_id, reason):
        self.seen.append(reason)

    def imported(self, records, parent_run_id):
        self.seen.append(repr(records))


def maker(name: str) -> ModuleSpec:
    """`<name>.call` child-dispatches a storage op and passes its whole result on (the value
    too), so `caller` is real."""

    class CallOp(Handler):
        module = name
        params_cls = CallParams
        safety_tier = "S1"

        def on_handle(self, request: Request) -> Outcome:
            p = request.params
            res = self.context.dispatch(p.op, value=request.value, check=False, **p.args)
            return Outcome(res.status, res.report, res.warnings, res.errors, value=res.value)

    CallOp.name = f"{name}.call"
    return ModuleSpec(name, ModuleConfig, (CallOp,))


@pytest.fixture(name="uv")
def uv_fixture() -> FakeUv:
    return FakeUv()


@pytest.fixture(name="runs")
def runs_fixture() -> RecordingStore:
    return RecordingStore()


@pytest.fixture(name="d")
def d_fixture(uv, runs):
    service.create(debox_home(), "acme")
    disp = Dispatcher(resolve_tenant(debox_home(), "acme"), {"storage": StorageConfig(uv=uv)}, runs)
    for spec in (MODULE, maker("runtimes"), maker("dataset")):
        disp.register(spec)
    yield disp
    disp.close()


def as_(d, who, op, value=None, **args):
    return d.dispatch(f"{who}.call", value=value, op=op, args=args)


def rt(d, op, **args):
    """`op` called by the runtimes module."""
    return as_(d, "runtimes", f"storage.{op}", **args)


def make_envs(d, *, store: bool = True) -> None:
    """What the runtimes module does first: its scope, a runtime `dev` and the store."""
    ok(as_(d, "runtimes", "storage.ensure_module_scope", module="runtimes"))
    ok(as_(d, "runtimes", "storage.create", scope=DEV, kind="runtime"))
    if store:
        ok(as_(d, "runtimes", "storage.create", scope=STORE, kind="store"))


def root() -> Path:
    return files() / "runtimes" / "dev"


def store_root() -> Path:
    return files() / "runtimes" / "store"


def users() -> dict[str, list[str]]:
    data = tomllib.loads((store_root() / "store.toml").read_text(encoding="utf-8"))
    return {name: w["users"] for name, w in data["wheels"].items()}


PYARROW = wheel_file("pyarrow", "26.0.1")
HATCHLING = wheel_file("hatchling", "1.27.0")
EDITABLES = wheel_file("editables", "0.5")  # hatchling's editable builds ask for it
REQUESTS = wheel_file("requests", "2.32.3")

# every environment operation with valid args (the scope is a runtime, or the store)
OPS: dict[str, dict] = {
    "env_fetch": {"store": STORE, "features": ["echo"]},
    "env_add": {"scope": DEV, "features": ["echo"]},
    "env_remove": {"scope": DEV, "features": ["echo"]},
    "env_sync": {"scope": DEV},
    "env_reset": {"scope": DEV},
    "env_check": {"scope": DEV},
    "env_test": {"scope": DEV, "plugin": "echo"},
    "env_spawn": {"scope": DEV, "argv": ["-c", "pass"], "temp": "X"},
    "env_status": {"scope": DEV},
    "env_gc_store": {"dry_run": True},
}


# -- the brief's tests ----------------------------------------------------------------------


@pytest.mark.parametrize("op", sorted(OPS))
def test_env_ops_refused_for_other_callers(d, uv, op):
    make_envs(d)
    for res in (
        d.dispatch(f"storage.{op}", **OPS[op]),  # the user, at the top level
        as_(d, "dataset", f"storage.{op}", **OPS[op]),  # another module
    ):
        e = err(res, "SCOPE_OWNED")
        assert "debox runtimes" in e.hint
    assert uv.calls == []
    assert sorted(p.name for p in root().iterdir()) == []


@pytest.mark.parametrize("kind", ["project", "folder"])
def test_env_ops_refuse_project(d, uv, kind):
    make_envs(d)
    ok(d.dispatch("storage.create", scope="work", kind=kind))
    for op, args in OPS.items():
        if op in ("env_fetch", "env_gc_store"):  # they take the store, not a runtime
            continue
        e = err(rt(d, op, **{**args, "scope": "work"}), "NOT_A_RUNTIME")
        assert f"work is a {kind}" in e.message
    # the store takes fetches only, and env_fetch takes only the store
    err(rt(d, "env_add", scope=STORE, features=["echo"]), "NOT_A_RUNTIME")
    e = err(rt(d, "env_fetch", store=DEV, features=["echo"]), "NOT_A_RUNTIME")
    assert STORE in e.message
    err(rt(d, "env_fetch", store="work", features=["echo"]), "NOT_A_RUNTIME")
    e = err(rt(d, "env_fetch", store=STORE, features=["echo"], runtime="work"), "NOT_A_RUNTIME")
    assert "work" in e.message
    assert uv.calls == []


def test_env_add_runs_offline_from_store(d, uv, monkeypatch):
    monkeypatch.setenv("DEBOX_SECRET_THING", "x")
    make_envs(d)
    got = ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    assert got["features"] == ["echo"] and got["added"] == ["echo"]
    add = uv.last("add")
    wheels = str(store_root() / "wheels")
    assert {"--offline", "--no-index", "--find-links"} <= set(add.args)
    assert add.opt("--find-links") == wheels and add.opt("--project") == str(root())
    assert "debox-echo[run]" in add.args and "--raw" in add.args
    assert add.opt("--python") == sys.executable and "--no-python-downloads" in add.args
    assert add.cwd == root()
    assert add.env["UV_CACHE_DIR"] == str(store_root() / ".uv-cache")
    assert not any(k.upper().startswith("DEBOX_") for k in add.env)
    # the generated project: debox and the plugin as editable installs from the checkout
    project = tomllib.loads((root() / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["uv"]["package"] is False
    sources = project["tool"]["uv"]["sources"]
    assert sources["debox"] == {"path": CHECKOUT.as_posix(), "editable": True}
    assert sources["debox-echo"] == {
        "path": (CHECKOUT / "plugins" / "echo").as_posix(),
        "editable": True,
    }
    assert "pyarrow==26.0.1" in project["tool"]["uv"]["constraint-dependencies"]
    assert project["project"]["dependencies"][0] == "debox"
    # the definition
    defined = read_runtime_toml(root() / "runtime.toml")
    assert defined.features == ("echo",) and defined.packages == ()
    assert defined.source == str(CHECKOUT) and defined.python == "3.12"
    echo_hash = hashlib.sha256((CHECKOUT / "plugins/echo/pyproject.toml").read_bytes()).hexdigest()
    assert dict(defined.plugin_hashes) == {"echo": echo_hash}
    assert defined.built_at is not None
    # nothing is left to add: no uv call at all
    before = len(uv.calls)
    again = ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    assert again["added"] == [] and len(uv.calls) == before


def test_env_add_fetches_missing_first_as_child(d, uv, runs):
    make_envs(d)
    got = ok(rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"]))
    cmds = uv.cmds()
    assert cmds.index("pip download") < cmds.index("add")
    assert "export" in cmds and "pip compile" in cmds
    add_run = next(r for r in runs.started_runs if r["operation"] == "storage.env_add")
    fetch = next(r for r in runs.started_runs if r["operation"] == "storage.env_fetch")
    assert fetch["parent_run_id"] == add_run["run_id"] and fetch["caller"] == "storage"
    assert got["fetched"] == 4  # pyarrow, requests and the build backend's two
    # every wheel is in the store, checked, and used by the runtime
    stored = sorted(p.name for p in (store_root() / "wheels").iterdir())
    assert stored == sorted([PYARROW, REQUESTS, HATCHLING, EDITABLES])
    assert all(DEV in u for u in users().values())
    assert not list((store_root() / ".staging").iterdir())
    assert "requests" in uv.last("add").args


@pytest.mark.parametrize("cmd", ["add", "pip compile"])
def test_resolution_conflict_maps_env_conflict(d, uv, cmd):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV))  # debox only
    before = (root() / "pyproject.toml").read_bytes()
    uv.fail[cmd] = UvResult(1, CONFLICT)
    e = err(rt(d, "env_add", scope=DEV, features=["echo"]), "ENV_CONFLICT")
    assert "echo" in e.message and "tinyb" in e.message
    assert "runtimes create" in e.hint
    assert read_runtime_toml(root() / "runtime.toml").features == ()
    assert (root() / "pyproject.toml").read_bytes() == before


@pytest.mark.parametrize(
    ("cmd", "text"), [("pip compile", NETWORK), ("add", MISSING_WHEEL), ("pip download", NETWORK)]
)
def test_offline_maps_packages_unavailable_with_hint(d, uv, cmd, text):
    make_envs(d)
    uv.fail[cmd] = UvResult(2, text)
    res = rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"])
    e = err(res, "PACKAGES_UNAVAILABLE")
    assert "debox runtimes fetch echo" in e.hint
    assert "HTTPS_PROXY" in e.hint and "UV_INDEX_URL" in e.hint
    assert read_runtime_toml(root() / "runtime.toml").features == ()
    assert not list((store_root() / "wheels").glob("*.whl")) or cmd == "add"


def test_env_reset_keeps_only_runtime_toml(d, uv):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    first = read_runtime_toml(root() / "runtime.toml")
    (root() / "notes.txt").write_text("x", encoding="utf-8")
    (root() / ".venv" / "junk").write_text("x", encoding="utf-8")
    calls = len(uv.calls)
    dry = ok(rt(d, "env_reset", scope=DEV, dry_run=True))
    assert dry["dry_run"] is True
    assert dry["would_delete"] == [".venv", "notes.txt", "pyproject.toml", "uv.lock"]
    assert len(uv.calls) == calls and (root() / "notes.txt").exists()

    seen: list[list[str]] = []
    uv.hooks["sync"] = lambda c: seen.append(sorted(p.name for p in root().iterdir()))
    got = ok(rt(d, "env_reset", scope=DEV))
    assert seen == [["pyproject.toml", "runtime.toml"]]  # rebuilt from runtime.toml alone
    assert got["deleted"] == [".venv", "notes.txt", "pyproject.toml", "uv.lock"]
    again = read_runtime_toml(root() / "runtime.toml")
    assert again.features == first.features == ("echo",)
    assert again.built_at >= first.built_at
    assert {"--offline", "--no-index"} <= set(uv.last("sync").args)
    assert not (root() / "notes.txt").exists()


def test_env_spawn_env_is_clean(d, monkeypatch):
    monkeypatch.setenv("DEBOX_SECRET_THING", "x")
    monkeypatch.setenv("NOT_ALLOWED_VAR", "y")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    make_envs(d)
    temp = ok(as_(d, "runtimes", "storage.temp_create", purpose="t", session=d.session_id))
    show = "import json, os, sys; sys.stdout.write(json.dumps(dict(os.environ)))"
    res = rt(d, "env_spawn", scope=DEV, argv=["-c", show], temp=temp["scope"])
    report = ok(res)
    proc = res.value
    assert isinstance(proc, subprocess.Popen) and proc.stdin is not None
    out, _ = proc.communicate(timeout=60)
    seen = json.loads(out)
    assert report["pid"] == proc.pid
    assert not [k for k in seen if k.upper().startswith("DEBOX_")]
    assert "NOT_ALLOWED_VAR" not in seen
    assert seen["HTTPS_PROXY"] == "http://proxy.example:8080"
    for k in ("TEMP", "TMP", "TMPDIR"):
        assert seen[k] == temp["path"]


def test_long_path_failure_maps_path_too_long(d, uv):
    make_envs(d)
    uv.fail["add"] = UvResult(2, LONG_PATH)
    e = err(rt(d, "env_add", scope=DEV, features=["echo"]), "PATH_TOO_LONG")
    assert "long paths" in e.hint and "DEBOX_HOME" in e.hint
    assert "os error 206" not in e.hint

    # the same when the OS refuses to start uv at all
    def refuse(*a, **k):
        raise OSError(errno.ENAMETOOLONG, "File name too long")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(uvmod.subprocess, "run", refuse)
        got = uvmod.SubprocessUv("uv").run(["sync"], cwd=Path("."), env={})
    assert got.code != 0
    assert uvmod.failure(got, what="sync", features=["echo"]).code == "PATH_TOO_LONG"


def test_runtime_toml_round_trip(tmp_path):
    full = RuntimeDef(
        features=("db[oracle]", "echo"),
        packages=("requests>=2",),
        expires_after_days=30,
        built_at="2026-12-07T10:00:00+00:00",
        python="3.12",
        source='C:\\Users\\a "b"\\debox',
        plugin_hashes={"db": "ab" * 32, "echo": "cd" * 32},
    )
    for d in (full, RuntimeDef(source="/srv/debox")):
        path = tmp_path / "runtime.toml"
        write_runtime_toml(path, d)
        assert read_runtime_toml(path) == d
        tomllib.loads(path.read_text(encoding="utf-8"))  # plain TOML
    assert not list(tmp_path.glob("*.tmp"))
    # readers ignore fields they do not know
    path.write_text(path.read_text(encoding="utf-8") + 'later = "x"\n', encoding="utf-8")
    assert read_runtime_toml(path).source == "/srv/debox"
    path.write_text('features = "echo"\n', encoding="utf-8")
    with pytest.raises(DeboxError) as caught:
        read_runtime_toml(path)
    assert caught.value.code == "BAD_RUNTIME_TOML" and caught.value.hint


# -- what the rulings add -----------------------------------------------------------------


@pytest.mark.parametrize("cmd", ["pip compile", "pip download"])
def test_proxy_credentials_never_reach_errors_reports_or_runs(d, uv, runs, monkeypatch, cmd):
    monkeypatch.setenv("HTTPS_PROXY", "http://alice:s3cret@proxy.example:8080")
    monkeypatch.setenv("UV_INDEX_URL", "https://bob:t0ken@mirror.example/simple")
    make_envs(d)
    uv.fail[cmd] = UvResult(2, NETWORK)
    res = rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"])
    e = err(res, "PACKAGES_UNAVAILABLE")
    seen = repr(res.to_dict()) + e.message + e.hint + "".join(runs.seen)
    for secret in ("s3cret", "t0ken", "hunter2", "alice:", "bob:", "carol:"):
        assert secret not in seen
    assert "Request failed" in e.message  # uv's reason, redacted
    # uv itself still gets the settings
    assert uv.last("pip compile").env["HTTPS_PROXY"] == "http://alice:s3cret@proxy.example:8080"


def test_fetch_downloads_only_what_the_store_lacks(d, uv, monkeypatch):
    monkeypatch.setenv("UV_INDEX_URL", "https://mirror.example/simple")
    make_envs(d)
    got = ok(rt(d, "env_fetch", store=STORE, features=["echo"]))
    assert sorted(got["downloaded"]) == sorted([PYARROW, HATCHLING, EDITABLES])
    assert got["pins"] == ["pyarrow==26.0.1"]
    # pip downloads with the same index uv reads, and checks the hashes
    pip = uv.last("pip download")
    assert pip.env["PIP_INDEX_URL"] == "https://mirror.example/simple"
    assert "--no-deps" in pip.args and "--only-binary=:all:" in pip.args
    assert pip.opt("--python") == sys.executable
    assert "--no-cache-dir" in pip.args  # pip's cache is the user's, shared by tenants
    uv.calls.clear()
    dead = store_root() / ".staging" / "01DEADFETCH"  # what a fetch that died left
    dead.mkdir()
    (dead / "pyarrow.whl").write_bytes(b"half")
    again = ok(rt(d, "env_fetch", store=STORE, features=["echo"]))
    assert again["downloaded"] == [] and again["present"] == 3
    assert "pip download" not in uv.cmds()  # the store had it all: no network at all
    assert all("--offline" in c.args for c in uv.calls)
    assert not list((store_root() / ".staging").iterdir())
    # no runtime given: nobody uses them yet
    assert users() == {PYARROW: [], HATCHLING: [], EDITABLES: []}


def test_hash_mismatch_leaves_nothing_behind(d, uv):
    make_envs(d)
    uv.tamper = True
    e = err(rt(d, "env_fetch", store=STORE, features=["echo"]), "HASH_MISMATCH")
    assert any(name in e.message for name in ("pyarrow", "hatchling", "editables"))
    assert not list((store_root() / "wheels").iterdir())
    assert not list((store_root() / ".staging").iterdir())
    assert not (store_root() / "store.toml").exists()


def test_store_users_follow_the_runtime_lock(d, uv):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"]))
    assert users()[REQUESTS] == [DEV]
    uv.locked = [PYARROW]  # after the remove, the runtime's lock no longer names requests
    got = ok(rt(d, "env_remove", scope=DEV, packages=["requests"]))
    assert got["removed"] == ["requests"]
    rm = uv.last("remove")
    assert rm.args[:2] == ["remove", "requests"]
    assert {"--offline", "--no-index", "--find-links"} <= set(rm.args)
    # the build backend's wheels stay: an editable install builds with them
    assert users() == {PYARROW: [DEV], REQUESTS: [], HATCHLING: [DEV], EDITABLES: [DEV]}
    assert read_runtime_toml(root() / "runtime.toml").packages == ()
    e = err(rt(d, "env_remove", scope=DEV, packages=["requests"]), "NOT_IN_RUNTIME")
    assert "echo" in e.hint


def test_env_remove_feature_runs_uv_remove(d, uv):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    got = ok(rt(d, "env_remove", scope=DEV, features=["echo"]))
    assert got["features"] == [] and got["removed"] == ["echo"]
    assert uv.last("remove").args[:2] == ["remove", "debox-echo"]
    assert read_runtime_toml(root() / "runtime.toml").features == ()


def test_extras_merge_and_removing_one_keeps_the_rest(d, uv, tmp_path, monkeypatch):
    """A plugin is one requirement with all its extras (as uv merges them): removing one
    extra rewrites the project and syncs, instead of removing the plugin."""
    ck = tmp_path / "checkout"
    (ck / "src").mkdir(parents=True)
    (ck / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    build = '[build-system]\nrequires = ["hatchling"]\n'
    (ck / "pyproject.toml").write_text(f'[project]\nname = "debox"\n{build}', encoding="utf-8")
    (ck / "plugins" / "db").mkdir(parents=True)
    (ck / "plugins" / "db" / "pyproject.toml").write_text(
        '[project]\nname = "debox-db"\n[project.optional-dependencies]\n'
        f"run = []\noracle = []\nmssql = []\n{build}",
        encoding="utf-8",
    )
    monkeypatch.setattr(envs, "checkout", lambda start=None: ck)
    uv.pins["debox-db"] = []
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["db[oracle]"]))
    got = ok(rt(d, "env_add", scope=DEV, features=["db[mssql]"]))
    assert got["features"] == ["db[mssql,oracle]"] and got["added"] == ["db[mssql,oracle]"]
    assert "debox-db[run,mssql,oracle]" in uv.last("add").args
    calls = len(uv.calls)
    got = ok(rt(d, "env_remove", scope=DEV, features=["db[oracle]"]))
    assert got["features"] == ["db[mssql]"] and got["removed"] == ["db[oracle]"]
    assert "remove" not in uv.cmds()[calls:] and uv.cmds()[-1] == "sync"
    project = tomllib.loads((root() / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["dependencies"] == ["debox", "debox-db[run,mssql]"]
    err(rt(d, "env_remove", scope=DEV, features=["db[oracle]"]), "NOT_IN_RUNTIME")
    err(rt(d, "env_remove", scope=DEV), "INVALID_PARAMS")  # nothing named


def test_env_sync_runs_uv_sync_offline(d, uv):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    old = read_runtime_toml(root() / "runtime.toml")
    write_runtime_toml(root() / "runtime.toml", dataclasses.replace(old, plugin_hashes={}))
    ok(rt(d, "env_sync", scope=DEV))
    sync = uv.last("sync")
    assert {"--offline", "--no-index", "--find-links"} <= set(sync.args)
    assert read_runtime_toml(root() / "runtime.toml").plugin_hashes == old.plugin_hashes


def test_env_add_without_store_is_hinted(d, uv):
    make_envs(d, store=False)
    e = err(rt(d, "env_add", scope=DEV, features=["echo"]), "STORE_NOT_FOUND")
    assert "debox runtimes create NAME" in e.hint
    assert uv.calls == []


def test_missing_uv_is_hinted(d, monkeypatch):
    make_envs(d)
    d2 = Dispatcher(d.tenant, {}, NullRunStore())
    d2.register(MODULE)
    d2.register(maker("runtimes"))
    monkeypatch.setattr(projects, "find_uv", lambda: None)
    e = err(rt(d2, "env_add", scope=DEV, features=["echo"]), "NOT_INSTALLED")
    assert e.hint == projects.UV_HINT
    d2.close()


def test_unknown_feature_is_hinted(d, uv):
    make_envs(d)
    e = err(rt(d, "env_add", scope=DEV, features=["ecko"]), "FEATURE_UNKNOWN")
    assert "echo" in e.hint
    e = err(rt(d, "env_add", scope=DEV, features=["echo[nope]"]), "FEATURE_UNKNOWN")
    assert "run" in e.hint
    err(rt(d, "env_add", scope=DEV, packages=["-e ../x"]), "INVALID_PARAMS")
    err(rt(d, "env_add", scope=DEV, packages=["requests @ https://x/r.whl"]), "INVALID_PARAMS")
    assert uv.calls == []


def test_a_refused_package_is_named_by_position_not_value(d, uv):
    make_envs(d)
    e = err(
        rt(d, "env_add", scope=DEV, packages=["ok", "git+https://u:UNKNOWN-S3CRET-7@h/r"]),
        "INVALID_PARAMS",
    )
    assert "#2" in e.message and "UNKNOWN-S3CRET-7" not in e.message + (e.hint or "")


def test_uv_config_cannot_come_from_json():
    for value in ("C:/uv.exe", {"run": "x"}):
        with pytest.raises(DeboxError) as caught:
            StorageConfig.from_dict({"uv": value})
        assert caught.value.code == "INVALID_CONFIG"
    assert StorageConfig().uv is None


def test_env_spawn_temp_must_be_this_sessions_and_for_runtimes(d, monkeypatch):
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    make_envs(d)
    ok(d.dispatch("storage.create", scope="work"))
    other = as_(d, "dataset", "storage.temp_create", purpose="t", session=d.session_id)
    err(rt(d, "env_spawn", scope=DEV, argv=["-c", "pass"], temp=ok(other)["scope"]), "SCOPE_OWNED")
    err(rt(d, "env_spawn", scope=DEV, argv=["-c", "pass"], temp="work"), "NOT_A_TEMP_SCOPE")
    d2 = Dispatcher(d.tenant, {}, NullRunStore())
    d2.register(MODULE)
    d2.register(maker("runtimes"))
    theirs = ok(as_(d2, "runtimes", "storage.temp_create", purpose="t", session=d2.session_id))
    res = rt(d, "env_spawn", scope=DEV, argv=["-c", "pass"], temp=theirs["scope"])
    err(res, "SESSION_MISMATCH")
    d2.close()


def test_env_spawn_needs_a_built_runtime(d):
    make_envs(d)
    temp = ok(as_(d, "runtimes", "storage.temp_create", purpose="t", session=d.session_id))
    res = rt(d, "env_spawn", scope=DEV, argv=["-c", "pass"], temp=temp["scope"])
    e = err(res, "RUNTIME_NOT_BUILT")
    assert "debox runtimes reset dev" in e.hint


def test_env_check_runs_the_self_test(d, monkeypatch):
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    make_envs(d)
    write_runtime_toml(root() / "runtime.toml", RuntimeDef(source=str(CHECKOUT)))
    got = ok(rt(d, "env_check", scope=DEV))
    assert got["ok"] is True and got["failed"] == {} and got["stale"] == {}
    assert "pyarrow" in got["packages"] and got["python"].startswith("3.12")
    monkeypatch.setattr(envs, "debox_version", lambda: "9.9.9")
    res = rt(d, "env_check", scope=DEV)
    stale = ok(res)
    assert stale["ok"] is False and stale["stale"]["debox"]["main"] == "9.9.9"
    assert [w.code for w in res.warnings] == ["RUNTIME_STALE"]


def test_env_test_runs_plugin_tests_offline_in_an_overlay(d, uv):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    got = ok(rt(d, "env_test", scope=DEV, plugin="echo"))
    assert got["passed"] is True and got["exit_code"] == 0
    run = uv.last("run")
    assert {"--offline", "--no-index", "--find-links", "--no-sync"} <= set(run.args)
    assert run.opt("--with").startswith("pytest==") and run.opt("--project") == str(root())
    tail = run.args[run.args.index("pytest") - 2 :]
    assert tail[:3] == ["python", "-m", "pytest"]
    assert tail[3:5] == ["-m", "not integration"]
    assert run.args[-1] == str(CHECKOUT / "plugins" / "echo" / "tests")
    assert run.cwd == CHECKOUT
    assert any(p.name.startswith("pytest-") for p in (store_root() / "wheels").iterdir())
    uv.fail["run"] = UvResult(1, "")
    e = err(rt(d, "env_test", scope=DEV, plugin="echo"), "TESTS_FAILED")
    assert "echo" in e.message
    e = err(rt(d, "env_test", scope=DEV, plugin="nope"), "PLUGIN_NOT_INSTALLED")
    assert "debox runtimes install dev nope" in e.hint


def test_checkout_outside_a_checkout_is_hinted(tmp_path):
    """The helper lives in debox.core.checkout (tests/unit/core/test_checkout.py); storage
    builds from the checkout it finds."""
    fake = tmp_path / "site-packages" / "debox" / "storage" / "envdef.py"
    fake.parent.mkdir(parents=True)
    with pytest.raises(DeboxError) as caught:
        envs.checkout(fake)
    assert caught.value.code == "NOT_A_CHECKOUT" and "checkout" in caught.value.hint
    assert envs.checkout() == CHECKOUT


# -- the review of 66ea0bd --------------------------------------------------------------------


def compiles(uv: FakeUv) -> list[Call]:
    return [c for c in uv.calls if c.cmd == "pip compile"]


def test_sync_and_test_resolve_from_the_store_first(d, uv):
    """A store that holds everything needs no network, even for a package without a pin."""
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"]))
    ok(rt(d, "env_test", scope=DEV, plugin="echo"))  # puts the lock's pytest in the store
    uv.calls.clear()
    ok(rt(d, "env_sync", scope=DEV))
    ok(rt(d, "env_test", scope=DEV, plugin="echo"))  # pytest==X is an exact pin
    assert {"export", "pip compile", "sync", "run"} <= set(uv.cmds())
    assert all("--offline" in c.args for c in uv.calls)


def test_reset_and_new_unpinned_packages_ask_the_index_first(d, uv, runs):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    uv.calls.clear()
    ok(rt(d, "env_reset", scope=DEV))  # a rebuild picks up newer releases
    assert "--offline" not in compiles(uv)[0].args
    uv.calls.clear()
    ok(rt(d, "env_add", scope=DEV, packages=["requests==2.32.3"]))  # an exact pin: the store
    assert "--offline" in compiles(uv)[0].args
    uv.calls.clear()
    ok(rt(d, "env_add", scope=DEV, packages=["requests>=2"]))  # may have a newer release
    assert "--offline" not in compiles(uv)[0].args
    fetches = [r for r in runs.started_runs if r["operation"] == "storage.env_fetch"]
    assert [r["params"]["refresh"] for r in fetches[-3:]] == [True, False, True]
    uv.calls.clear()
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))  # nothing new: no fetch at all
    assert uv.calls == []


def test_env_spawn_ignores_modules_in_the_temp_folder(d, monkeypatch):
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    make_envs(d)
    temp = ok(as_(d, "runtimes", "storage.temp_create", purpose="t", session=d.session_id))
    Path(temp["path"], "json.py").write_text("raise SystemExit('shadowed')\n", encoding="utf-8")
    show = "import json, sys; sys.stdout.write(json.__file__)"
    proc = rt(d, "env_spawn", scope=DEV, argv=["-c", show], temp=temp["scope"]).value
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 0
    assert Path(out.decode()).parent != Path(temp["path"])


@pytest.mark.parametrize("days", [-1, -3])
def test_env_add_refuses_a_negative_expiry(d, uv, days):
    make_envs(d)
    res = rt(d, "env_add", scope=DEV, features=["echo"], expires_after_days=days)
    e = err(res, "INVALID_PARAMS")
    assert "expires_after_days" in e.message and "1 or more" in e.hint and "0" in e.hint
    assert uv.calls == [] and not (root() / "runtime.toml").exists()


def test_env_add_sets_keeps_and_clears_the_expiry(d, uv):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"], expires_after_days=30))
    assert read_runtime_toml(root() / "runtime.toml").expires_after_days == 30
    calls = len(uv.calls)
    ok(rt(d, "env_add", scope=DEV))  # None keeps it
    assert read_runtime_toml(root() / "runtime.toml").expires_after_days == 30
    got = ok(rt(d, "env_add", scope=DEV, expires_after_days=0))  # 0 clears it: no expiry
    assert read_runtime_toml(root() / "runtime.toml").expires_after_days is None
    assert "expires_after_days" not in (root() / "runtime.toml").read_text(encoding="utf-8")
    assert got["note"] and len(uv.calls) == calls  # only the definition changed


@pytest.mark.parametrize(
    "name",
    [
        "foo-1.0-1/../../../x-py3-none-any.whl",
        "foo-1.0-1\\..\\..\\x-py3-none-any.whl",
        "foo-1.0-1:x-py3-none-any.whl",
        "foo-1.0-py3-none-any:x.whl",
    ],
)
def test_wheel_names_never_hold_a_path(tmp_path, name):
    assert wheels.wheel_key(name) is None
    path = tmp_path / "store.toml"
    record = wheels.StoreWheel("ab" * 32, 1)
    path.write_text(wheels.store_text({name: record, PYARROW: record}), encoding="utf-8")
    assert list(wheels.read_store(path)) == [PYARROW]


def test_real_wheel_names_still_parse():
    for name, key in [
        ("pyarrow-26.0.1-cp312-cp312-win_amd64.whl", ("pyarrow", "26.0.1")),
        ("foo_bar-1.0-1-py2.py3-none-any.whl", ("foo-bar", "1.0")),
        (
            "numpy-2.0.0-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            ("numpy", "2.0.0"),
        ),
    ]:
        assert wheels.wheel_key(name) == key


def test_build_wheels_are_used_by_the_runtimes_that_needed_them(d, uv):
    """A newer build backend in the store does not make every runtime a user of the old
    one: each runtime uses the build wheels its own fetch needed."""
    uv.locked = [PYARROW]  # uv.lock never names the build backend
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    uv.index["hatchling"] = "1.28.0"
    newer = wheel_file("hatchling", "1.28.0")
    ok(as_(d, "runtimes", "storage.create", scope="runtimes/other", kind="runtime"))
    ok(rt(d, "env_add", scope="runtimes/other", features=["echo"]))
    both = sorted([DEV, "runtimes/other"])
    assert users() == {PYARROW: both, HATCHLING: [DEV], newer: ["runtimes/other"], EDITABLES: both}
    # a change without a fetch keeps the build wheels the runtime had
    ok(rt(d, "env_remove", scope="runtimes/other", features=["echo"]))
    assert users()[newer] == ["runtimes/other"] and users()[HATCHLING] == [DEV]


def test_store_wheel_with_another_recorded_hash_is_fetched_again(d, uv):
    make_envs(d)
    ok(rt(d, "env_fetch", store=STORE, features=["echo"]))
    path = store_root() / "store.toml"
    good = digest("pyarrow", "26.0.1")
    path.write_text(path.read_text(encoding="utf-8").replace(good, "0" * 64), encoding="utf-8")
    again = ok(rt(d, "env_fetch", store=STORE, features=["echo"]))
    assert again["downloaded"] == [PYARROW] and again["present"] == 2
    assert wheels.read_store(path)[PYARROW].sha256 == good


def test_env_reset_deletes_nothing_until_the_fetch_is_done(d, uv):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    kept = sorted(p.name for p in root().iterdir())
    assert kept == [".venv", "pyproject.toml", "runtime.toml", "uv.lock"]
    uv.fail["export"] = UvResult(2, NETWORK)
    err(rt(d, "env_reset", scope=DEV), "PACKAGES_UNAVAILABLE")
    assert sorted(p.name for p in root().iterdir()) == kept
    del uv.fail["export"]
    # a package runtime.toml should not hold is refused before anything runs
    old = read_runtime_toml(root() / "runtime.toml")
    write_runtime_toml(root() / "runtime.toml", dataclasses.replace(old, packages=("-e ../x",)))
    uv.calls.clear()
    err(rt(d, "env_reset", scope=DEV), "INVALID_PARAMS")
    assert sorted(p.name for p in root().iterdir()) == kept and uv.calls == []


def test_env_reset_that_cannot_delete_is_hinted(d, uv, monkeypatch):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    real = envs.remove_tree

    def stuck(path: Path, *, strict: bool = False) -> bool:
        if path.name == ".venv":
            raise OSError(errno.EIO, "Input/output error")
        return real(path, strict=strict)

    monkeypatch.setattr(envs, "remove_tree", stuck)
    e = err(rt(d, "env_reset", scope=DEV), "RESET_FAILED")
    assert ".venv" in e.message and "debox runtimes reset dev" in e.hint
    assert "half-deleted" in e.message


def test_env_spawn_failures_say_which_fix(d, monkeypatch, tmp_path):
    make_envs(d)
    temp = ok(as_(d, "runtimes", "storage.temp_create", purpose="t", session=d.session_id))
    args = {"scope": DEV, "argv": ["-c", "pass"], "temp": temp["scope"]}
    # a Python that can't start: rebuild the runtime
    broken = tmp_path / ("python.exe" if os.name == "nt" else "python")
    broken.write_text("not a program", encoding="utf-8")
    monkeypatch.setattr(envs, "venv_python", lambda root: broken)
    e = err(rt(d, "env_spawn", **args), "SPAWN_FAILED")
    assert "debox runtimes reset dev" in e.hint

    def too_long(*a, **k):
        raise OSError(errno.ENAMETOOLONG, "File name too long")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(envs.procs, "start", too_long)
        e = err(rt(d, "env_spawn", **args), "PATH_TOO_LONG")
    assert "DEBOX_HOME" in e.hint
    # the temp scope's folder went away: run the call again, the runtime is fine
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    shutil.rmtree(temp["path"])
    e = err(rt(d, "env_spawn", **args), "TEMP_SCOPE_GONE")
    assert temp["scope"] in e.message and "again" in e.hint and "reset" not in e.hint


def test_a_busy_store_is_hinted(d, uv, monkeypatch):
    make_envs(d)
    monkeypatch.setattr(wheels, "STORE_WAIT", 0.0)
    held = locks.try_lock(store_root() / ".store.lock")
    assert held is not None
    try:
        e = err(rt(d, "env_fetch", store=STORE, features=["echo"]), "STORE_BUSY")
    finally:
        locks.unlock(held)
    assert "again" in e.hint and uv.calls == []


def test_a_broken_store_toml_is_hinted(d, uv):
    make_envs(d)
    (store_root() / "store.toml").write_text("[wheels\n", encoding="utf-8")
    e = err(rt(d, "env_fetch", store=STORE, features=["echo"]), "BAD_STORE_TOML")
    assert "delete it" in e.hint and "debox runtimes fetch" in e.hint
    assert not list((store_root() / "wheels").iterdir())


def test_self_test_failure_is_redacted(d, runs, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://alice:s3cret@proxy.example:8080")
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    make_envs(d)
    said = b"Traceback\nProxyError: can't reach http://alice:s3cret@proxy.example:8080 now\n"

    def crash(args, **kw):
        return subprocess.CompletedProcess(args, 1, b"", said)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(envs.subprocess, "run", crash)
        res = rt(d, "env_check", scope=DEV)
    e = err(res, "SELF_TEST_FAILED")
    assert "ProxyError" in e.message
    seen = repr(res.to_dict()) + e.message + e.hint + "".join(runs.seen)
    assert "s3cret" not in seen and "alice:" not in seen


def test_env_check_ignores_modules_in_the_runtime_folder(d, monkeypatch):
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    make_envs(d)
    write_runtime_toml(root() / "runtime.toml", RuntimeDef(source=str(CHECKOUT)))
    (root() / "json.py").write_text("raise SystemExit('shadowed')\n", encoding="utf-8")
    assert ok(rt(d, "env_check", scope=DEV))["ok"] is True


def test_subprocess_uv_keeps_the_output_no_terminal_shows(tmp_path):
    prog = "import sys; print('collected 3 items'); print('1 failed, 2 passed'); sys.exit(1)"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "stderr", io.StringIO())  # a notebook's stderr: nobody sees a pipe
        got = uvmod.SubprocessUv(sys.executable).run(
            ["-c", prog], cwd=tmp_path, env=dict(os.environ)
        )
    assert got.code == 1 and got.stdout_tail is not None
    assert "1 failed, 2 passed" in got.stdout_tail


def test_failed_plugin_tests_say_where_their_output_is(d, uv, runs, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://alice:s3cret@proxy.example:8080")
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    uv.fail["run"] = UvResult(1, "")  # shown: uv's runner sent it to a terminal
    e = err(rt(d, "env_test", scope=DEV, plugin="echo"), "TESTS_FAILED")
    assert "above" in e.hint and "plugins/echo/tests" in e.hint
    out = "F...\nFAILED test_x.py::test_y - http://alice:s3cret@proxy.example:8080\n1 failed\n"
    uv.fail["run"] = UvResult(1, "", stdout_tail=out)  # kept: no terminal showed it
    res = rt(d, "env_test", scope=DEV, plugin="echo")
    e = err(res, "TESTS_FAILED")
    log = d.tenant.temp / "envs" / "test-dev-echo.log"
    assert e.message.endswith(": 1 failed") and "above" not in e.hint
    assert str(log) in e.hint
    kept = log.read_text(encoding="utf-8")
    assert "FAILED test_x.py::test_y" in kept
    seen = kept + repr(res.to_dict()) + e.message + e.hint + "".join(runs.seen)
    assert "s3cret" not in seen and "alice:" not in seen


# -- the whole-PR review of 1daf3bf -------------------------------------------------------------

# uv 0.13's words when a lock needs a package the store does not hold for any version
NO_VERSIONS = """error: No solution found when resolving dependencies
  cause: Because there are no versions of tzdata{sys_platform == 'win32'} and debox==0.1.0 \
depends on tzdata{sys_platform == 'win32'}, we can conclude that debox==0.1.0 cannot be used.
         And because your project depends on debox, we can conclude that your project's \
requirements are unsatisfiable.
"""
THIS_SYSTEM = (
    f"sys_platform == {sys.platform!r} and platform_machine == {platform.machine()!r} "
    f"and implementation_name == {sys.implementation.name!r}"
)


def test_generated_project_locks_for_this_system_only(d, uv):
    """The store holds this system's wheels only (the compile resolves for main's Python),
    so the runtime's lock may not ask for another system's: `environments` says which."""
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    project = tomllib.loads((root() / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["uv"]["environments"] == [THIS_SYSTEM]


def test_no_versions_at_all_maps_packages_unavailable():
    e = uvmod.failure(UvResult(1, NO_VERSIONS), what="sync", runtime="runtimes/default")
    assert e.code == "PACKAGES_UNAVAILABLE" and "tzdata" in e.message


# -- a real uv, offline, against wheels made by hand ----------------------------------------

UV_EXE = shutil.which("uv")
OTHER_SYSTEM = "win32" if sys.platform == "linux" else "linux"
WHEEL_TAGS = "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n"


def make_wheel(
    folder: Path,
    name: str,
    version: str,
    requires: Sequence[str] = (),
    files: Mapping[str, str] | None = None,
) -> Path:
    """A pure-Python wheel written by hand: no build tool, no index."""
    info = f"{name}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    meta += "".join(f"Requires-Dist: {r}\n" for r in requires)
    content = {**(files or {f"{name}/__init__.py": ""}), f"{info}/METADATA": meta}
    content[f"{info}/WHEEL"] = WHEEL_TAGS
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}-{version}-py3-none-any.whl"
    record = []
    with zipfile.ZipFile(path, "w") as z:
        for arc, text in content.items():
            data = text.encode("utf-8")
            z.writestr(arc, data)
            sha = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record.append(f"{arc},sha256={sha},{len(data)}")
        z.writestr(f"{info}/RECORD", "\n".join([*record, f"{info}/RECORD,,"]) + "\n")
    return path


# An in-tree build backend just big enough for an editable install (PEP 517 and PEP 660):
# the fake checkout's debox builds offline with it, as the real one does with hatchling.
EDITABLE_HOOKS = r"""
def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    src = Path(__file__).resolve().parent / "src"
    pth = {"debox.pth": f"{src}\n"}
    return make_wheel(Path(wheel_directory), "debox", "0.0.0", ["pkga"], pth).name


build_wheel = build_editable


def build_sdist(sdist_directory, config_settings=None):
    raise NotImplementedError("editable installs only")
"""


def fake_checkout(tmp_path: Path) -> tuple[Path, Path]:
    """A checkout whose debox needs `pkga`, which needs `pkgc`, and `pkgb` on another system
    only; its uv.lock is made by the real uv from a folder holding all three. Returns the
    checkout and that folder."""
    index, ck = tmp_path / "index", tmp_path / "checkout"
    make_wheel(index, "pkga", "1.0", [f"pkgb ; sys_platform == '{OTHER_SYSTEM}'", "pkgc"])
    make_wheel(index, "pkgb", "1.0")
    make_wheel(index, "pkgc", "1.0")
    (ck / "src").mkdir(parents=True)
    (ck / "pyproject.toml").write_text(
        '[project]\nname = "debox"\nversion = "0.0.0"\nrequires-python = ">=3.12,<3.13"\n'
        'dependencies = ["pkga"]\n\n[build-system]\nrequires = []\n'
        'build-backend = "backend"\nbackend-path = ["."]\n',
        encoding="utf-8",
    )
    backend = "\n".join(
        [
            "from __future__ import annotations\n",
            "import base64\nimport hashlib\nimport zipfile",
            "from collections.abc import Mapping, Sequence\nfrom pathlib import Path\n",
            f"WHEEL_TAGS = {WHEEL_TAGS!r}\n",
            inspect.getsource(make_wheel),
            EDITABLE_HOOKS,
        ]
    )
    (ck / "backend.py").write_text(backend, encoding="utf-8")
    env = {**os.environ, "UV_CACHE_DIR": str(tmp_path / "uv-cache"), "UV_NO_CONFIG": "1"}
    subprocess.run(
        [UV_EXE, "lock", "--offline", "--no-index", "--find-links", str(index)]
        + ["--python", sys.executable, "--no-python-downloads", "--project", str(ck)],
        cwd=ck,
        env=env,
        capture_output=True,
        check=True,
        timeout=120,
    )
    return ck, index


def user_uv_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """A uv.toml where uv looks for the user's own (Windows: %APPDATA%\\uv; elsewhere:
    ~/.config/uv), both reached through the variables storage passes on to uv."""
    for home, folder in (("APPDATA", "appdata/uv"), ("HOME", "home/.config/uv")):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "uv.toml").write_text(text, encoding="utf-8")
        monkeypatch.setenv(home, str(tmp_path / folder.split("/")[0]))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


@pytest.mark.skipif(UV_EXE is None, reason="needs uv on PATH")
def test_runtime_builds_offline_with_real_uv(tmp_path, monkeypatch):
    """The store holds what the compile resolved for this system (pkga, pkgc), never pkgb,
    which only another system needs: the runtime still builds, offline. A user's own
    uv.toml (here: never install a wheel) does not reach the runtime's uv."""
    ck, index = fake_checkout(tmp_path)
    user_uv_toml(tmp_path, monkeypatch, "no-binary = true\n")
    # no network: an index that never answers, so a step that went online would fail
    for name in ("UV_INDEX", "UV_EXTRA_INDEX_URL", "UV_DEFAULT_INDEX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UV_INDEX_URL", "http://127.0.0.1:9/simple")
    monkeypatch.setattr(envs, "checkout", lambda start=None: ck)
    service.create(debox_home(), "acme")
    disp = Dispatcher(resolve_tenant(debox_home(), "acme"), {}, NullRunStore())
    disp.register(MODULE)
    disp.register(maker("runtimes"))
    try:
        make_envs(disp)
        (store_root() / "wheels").mkdir()
        for name in ("pkga-1.0-py3-none-any.whl", "pkgc-1.0-py3-none-any.whl"):
            shutil.copy2(index / name, store_root() / "wheels" / name)
        got = ok(rt(disp, "env_add", scope=DEV))  # never built: built as it is (uv sync)
        assert got["fetched"] == 0
        ok(rt(disp, "env_add", scope=DEV, packages=["pkgc==1.0"]))  # uv add
    finally:
        disp.close()
    installed = {p.name for p in root().glob(".venv/**/*.dist-info")}
    assert {"pkga-1.0.dist-info", "pkgc-1.0.dist-info", "debox-0.0.0.dist-info"} <= installed
    assert not any(n.startswith("pkgb-") for n in installed)
    assert read_runtime_toml(root() / "runtime.toml").built_at is not None
    assert users() == {"pkga-1.0-py3-none-any.whl": [DEV], "pkgc-1.0-py3-none-any.whl": [DEV]}


# -- staleness: the checkout a runtime was built from, and its plugins' pyproject.toml ------

ECHO_TOML = "plugins/echo/pyproject.toml"


def built_elsewhere(how: str) -> None:
    """Make runtime dev's definition say it was built from another checkout, or with
    another echo pyproject.toml."""
    old = read_runtime_toml(root() / "runtime.toml")
    if how == "source":
        drifted = dataclasses.replace(old, source=str(Path("/elsewhere/debox").resolve()))
    else:
        drifted = dataclasses.replace(old, plugin_hashes={"echo": "0" * 64})
    write_runtime_toml(root() / "runtime.toml", drifted)


@pytest.mark.parametrize("how", ["source", "plugin_hashes"])
def test_env_remove_rebuilds_a_runtime_built_from_another_checkout(d, uv, how):
    """`uv remove` keeps the old project (the other checkout's paths and pins), so a
    runtime that no longer matches the checkout is rebuilt instead."""
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"]))
    built_elsewhere(how)
    calls = len(uv.calls)
    ok(rt(d, "env_remove", scope=DEV, packages=["requests"]))
    assert "remove" not in uv.cmds()[calls:] and uv.cmds()[-1] == "sync"
    project = tomllib.loads((root() / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["uv"]["sources"]["debox"]["path"] == CHECKOUT.as_posix()
    assert project["project"]["dependencies"] == ["debox", "debox-echo[run]"]
    now = read_runtime_toml(root() / "runtime.toml")
    assert now.source == str(CHECKOUT) and now.packages == ()
    assert now.plugin_hashes["echo"] == scopes.sha256_of(CHECKOUT / ECHO_TOML)


def test_env_check_compares_plugin_hashes(d, monkeypatch):
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    make_envs(d)
    real = scopes.sha256_of(CHECKOUT / ECHO_TOML)
    good = RuntimeDef(features=("echo",), source=str(CHECKOUT), plugin_hashes={"echo": real})
    write_runtime_toml(root() / "runtime.toml", good)
    assert ok(rt(d, "env_check", scope=DEV))["stale"] == {}
    write_runtime_toml(
        root() / "runtime.toml", dataclasses.replace(good, plugin_hashes={"echo": "0" * 64})
    )
    res = rt(d, "env_check", scope=DEV)
    got = ok(res)
    assert got["ok"] is False
    assert got["stale"] == {ECHO_TOML: {"runtime": "0" * 12, "main": real[:12]}}
    assert [w.code for w in res.warnings] == ["RUNTIME_STALE"]
    assert ECHO_TOML in res.warnings[0].message


@pytest.mark.parametrize("how", ["source", "plugin_hashes"])
def test_env_test_refuses_a_stale_runtime(d, uv, how):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    built_elsewhere(how)
    calls = len(uv.calls)
    e = err(rt(d, "env_test", scope=DEV, plugin="echo"), "RUNTIME_STALE")
    assert "debox runtimes reset dev" in e.hint
    assert (ECHO_TOML if how == "plugin_hashes" else "elsewhere") in e.message
    assert uv.cmds()[calls:] == []  # refused before anything ran


def test_two_exports_pinning_one_package_merge_their_markers(d, uv):
    """debox and a plugin both pin a package: it applies where either export says so."""
    nt = "hatchling ; os_name == 'nt'"  # the same marker on both sides
    uv.pins = {
        "debox": ["pyarrow ; sys_platform == 'win32'", "requests ; python_version >= '3.12'", nt],
        "debox-echo": ["pyarrow ; sys_platform == 'linux'", "requests", nt],
    }
    compiled: list[str] = []
    uv.hooks["pip compile"] = lambda c: compiled.append(Path(c.args[2]).read_text("utf-8"))
    make_envs(d)
    got = ok(rt(d, "env_fetch", store=STORE, features=["echo"]))
    merged = [
        "hatchling==1.27.0 ; os_name == 'nt'",
        "pyarrow==26.0.1 ; (sys_platform == 'win32') or (sys_platform == 'linux')",
        "requests==2.32.3",  # one side has no marker: it applies everywhere
    ]
    assert got["pins"] == merged
    assert sorted(compiled[0].splitlines()) == merged  # what is resolved for this system


@pytest.mark.parametrize("cmd", ["pip compile", "run"])
def test_env_test_without_pytest_in_the_store_says_how_to_get_it(d, uv, cmd):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    uv.fail[cmd] = UvResult(2, NOT_IN_STORE.format(name="pytest"))
    e = err(rt(d, "env_test", scope=DEV, plugin="echo"), "PACKAGES_UNAVAILABLE")
    assert "pytest==" in e.hint and "debox runtimes test dev echo" in e.hint
    assert "online" in e.hint and "HTTPS_PROXY" in e.hint
    assert "runtimes fetch" not in e.hint


# -- the minor findings -----------------------------------------------------------------------


def test_env_add_rebuilds_a_runtime_whose_venv_is_gone(d, uv):
    """A reset that failed mid-sync keeps runtime.toml (built_at and all) but no venv: an
    env_add with nothing new builds it again instead of saying there is nothing to add."""
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    shutil.rmtree(root() / ".venv")
    (root() / "pyproject.toml").unlink()
    calls = len(uv.calls)
    got = ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    assert "note" not in got and "sync" in uv.cmds()[calls:]
    assert envdef.venv_python(root()).is_file() and (root() / "pyproject.toml").is_file()


def test_a_busy_store_after_the_install_only_warns(d, uv, monkeypatch):
    """The runtime is installed: a store another process holds only delays store.toml's
    users, which the next environment operation records."""
    make_envs(d)
    monkeypatch.setattr(wheels, "STORE_WAIT", 0.0)
    held: list = []
    uv.hooks["add"] = lambda c: held.append(locks.try_lock(store_root() / ".store.lock"))
    try:
        res = rt(d, "env_add", scope=DEV, features=["echo"])
    finally:
        for fh in held:
            locks.unlock(fh)
    ok(res)
    assert held[0] is not None and [w.code for w in res.warnings] == ["STORE_USERS_STALE"]
    warning = res.warnings[0]
    assert "installed" in warning.message and "dev" in warning.message
    assert "next" in warning.hint
    assert read_runtime_toml(root() / "runtime.toml").built_at is not None
    uv.hooks.clear()
    assert rt(d, "env_sync", scope=DEV).warnings == ()


def test_env_check_path_too_long_is_hinted(d, monkeypatch):
    monkeypatch.setattr(envs, "venv_python", lambda root: Path(sys.executable))
    make_envs(d)

    def too_long(*a, **k):
        exc = OSError(errno.EINVAL, "The filename or extension is too long")
        exc.winerror = 206  # what Windows says (CreateProcess), on any system here
        raise exc

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(envs.subprocess, "run", too_long)
        e = err(rt(d, "env_check", scope=DEV), "PATH_TOO_LONG")
    assert "DEBOX_HOME" in e.hint and "long paths" in e.hint


@pytest.mark.parametrize(
    "spec", ["requests --find-links=..", "requests -c constraints.txt", "requests\t--no-index"]
)
def test_packages_refuse_options(d, uv, spec):
    make_envs(d)
    e = err(rt(d, "env_add", scope=DEV, packages=[spec]), "INVALID_PARAMS")
    assert "options" in e.hint
    assert uv.calls == []


def test_env_reset_with_a_busy_venv_says_which_runtime_to_free(d, uv, monkeypatch):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    real = envs.remove_tree

    def busy(path: Path, *, strict: bool = False) -> bool:
        if path.name == ".venv":
            exc = PermissionError(errno.EACCES, "it is being used by another process")
            exc.winerror = 32  # a sharing violation, as Windows reports it
            raise exc
        return real(path, strict=strict)

    monkeypatch.setattr(envs, "remove_tree", busy)
    e = err(rt(d, "env_reset", scope=DEV), "RESOURCE_BUSY")
    assert ".venv" in e.message and "half-deleted" in e.message
    assert "session" in e.hint and "kernel" in e.hint and "debox runtimes reset dev" in e.hint
    assert "Excel" not in e.hint  # not storage's hint for a user's file


def test_redact_named_indexes_and_keeps_no_proxy_hosts():
    """UV_INDEX entries are `name=URL` and uv prints only the URL, which may hold a token in
    its path; NO_PROXY names hosts, which are no secret."""
    env = {
        "UV_INDEX": "corp=https://pkgs.example/t0k3n-9f8e/simple/ team=https://two.example/s3cr3t",
        "UV_EXTRA_INDEX_URL": "extra=https://three.example/api/k3y-77/simple",
        "NO_PROXY": "localhost,mirror.example",
    }
    said = (
        "error: Failed to fetch: `https://pkgs.example/t0k3n-9f8e/simple/requests/`\n"
        "  Caused by: https://two.example/s3cr3t/pyarrow/ and "
        "https://three.example/api/k3y-77/simple/pyarrow/\n"
        "  Caused by: tcp connect error to mirror.example (not localhost)\n"
    )
    out = uvmod.redact(said, env)
    for secret in ("t0k3n", "s3cr3t", "k3y-77"):
        assert secret not in out
    assert "<UV_INDEX>/requests/" in out and "<UV_EXTRA_INDEX_URL>/pyarrow/" in out
    assert "mirror.example (not localhost)" in out and "<NO_PROXY>" not in out


def test_every_uv_run_ignores_the_users_uv_config(d, uv):
    """A user's uv.toml (prereleases, lowest versions, exclude-newer, an index) must not
    move a runtime away from the lock: every uv run storage makes reads no config file."""
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"]))
    ok(rt(d, "env_test", scope=DEV, plugin="echo"))
    ok(rt(d, "env_remove", scope=DEV, packages=["requests"]))
    ok(rt(d, "env_sync", scope=DEV))
    seen = set(uv.cmds())
    assert {"export", "pip compile", "pip download", "add", "run", "remove", "sync"} <= seen
    assert all(c.env.get("UV_NO_CONFIG") == "1" for c in uv.calls)


# -- env_status: what runtimes show reads (Task 14) ------------------------------------------

LOCK = """version = 1
revision = 2
requires-python = ">=3.12, <3.13"

[[package]]
name = "debox"
version = "0.1.0"
source = { editable = "../../../../.." }

[[package]]
name = "debox-runtime-dev"
version = "0"
source = { virtual = "." }

[[package]]
name = "pyarrow"
version = "26.0.1"
source = { registry = "../store/wheels" }

[[package]]
name = "requests"
version = "2.32.3"
source = { registry = "../store/wheels" }
"""


def no_process(*args, **kwargs):
    raise AssertionError("env_status started a process")


def test_env_status_reports_definition_lock_and_not_pinned(d, uv, monkeypatch):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests", "pyarrow>=20"]))
    (root() / "uv.lock").write_text(LOCK, encoding="utf-8")
    calls = len(uv.calls)
    monkeypatch.setattr(subprocess, "Popen", no_process)
    monkeypatch.setattr(subprocess, "run", no_process)
    res = rt(d, "env_status", scope=DEV)
    got = ok(res)
    assert len(uv.calls) == calls and not res.warnings
    defined = read_runtime_toml(root() / "runtime.toml")
    assert got["scope"] == DEV and got["built"] is True
    assert got["features"] == ["echo"] and got["packages"] == ["pyarrow>=20", "requests"]
    assert got["built_at"] == defined.built_at and got["expires_after_days"] is None
    assert got["source"] == str(CHECKOUT) and got["python"] == "3.12"
    assert got["stale"] == {}
    # the lock's versions, without the runtime's own project
    assert got["installed"] == {"debox": "0.1.0", "pyarrow": "26.0.1", "requests": "2.32.3"}
    # pyarrow is one of the workspace lock's pins (the runtime's constraints); requests is not
    assert got["not_pinned"] == ["requests"]
    # the exact spec that pins it at the version installed now (what runtimes doctor offers)
    assert got["pin_now"] == {"requests": "requests==2.32.3"} and got["pins_read"] is True
    # one exact version is pinned too, though not by the lock
    ok(rt(d, "env_add", scope=DEV, packages=["requests==2.32.3"]))
    (root() / "uv.lock").write_text(LOCK, encoding="utf-8")
    again = ok(rt(d, "env_status", scope=DEV))
    assert again["packages"] == ["pyarrow>=20", "requests==2.32.3"]
    assert again["not_pinned"] == [] and again["pin_now"] == {}


@pytest.mark.parametrize(
    "spec,pin",
    [
        ("requests", "requests==2.32.3"),
        ("Requests_X>=2,<3", "Requests_X==2.32.3"),
        ("requests[socks]~=2.31", "requests[socks]==2.32.3"),
        ("requests>=2; python_version >= '3.12'", "requests==2.32.3; python_version >= '3.12'"),
    ],
)
def test_pin_at_keeps_extras_and_markers(spec, pin):
    assert pin_at(spec, "2.32.3") == pin and pinned(pin)


def test_env_status_says_why_a_runtime_is_stale_and_when_it_is_not_built(d, uv):
    make_envs(d)
    fresh = ok(rt(d, "env_status", scope=DEV))
    assert fresh["built"] is False and fresh["built_at"] is None
    assert fresh["features"] == [] and fresh["installed"] == {} and fresh["stale"] == {}
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    built_elsewhere("plugin_hashes")
    got = ok(rt(d, "env_status", scope=DEV))
    real = scopes.sha256_of(CHECKOUT / ECHO_TOML)
    assert got["stale"] == {ECHO_TOML: {"runtime": "0" * 12, "main": real[:12]}}


def test_env_status_with_an_unreadable_lock_warns(d, uv):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    (root() / "uv.lock").write_text("not [ toml", encoding="utf-8")
    res = rt(d, "env_status", scope=DEV)
    assert ok(res)["installed"] == {}
    assert [w.code for w in res.warnings] == ["LOCK_UNREADABLE"]
    assert "debox runtimes reset dev" in res.warnings[0].hint


BAD_LOCKS = {
    "package_not_a_list": "package = 5\n",
    "package_not_a_table": "package = [1]\n",
    "source_not_a_table": '[[package]]\nname = "x"\nversion = "1"\nsource = 1\n',
    "wheels_not_a_list": '[[package]]\nname = "x"\nversion = "1"\nwheels = 5\n',
}


@pytest.mark.parametrize("text", BAD_LOCKS.values(), ids=BAD_LOCKS.keys())
def test_a_lock_of_the_wrong_shape_is_unreadable_not_a_bug(d, uv, text, tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text(text, encoding="utf-8")
    assert wheels.lock_versions(lock) is None and wheels.lock_wheels(lock) is None
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"]))
    (root() / "uv.lock").write_text(text, encoding="utf-8")
    res = rt(d, "env_status", scope=DEV)
    assert ok(res)["installed"] == {}
    assert [w.code for w in res.warnings] == ["LOCK_UNREADABLE"]


@pytest.mark.parametrize("pins", ["5", "[5]", '"pyarrow"'])
def test_constraints_of_the_wrong_shape_are_unreadable_not_a_bug(d, uv, pins):
    make_envs(d)
    ok(rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"]))
    project = root() / "pyproject.toml"
    text = re.sub(
        r"constraint-dependencies = \[[^\]]*\]",
        f"constraint-dependencies = {pins}",
        project.read_text(encoding="utf-8"),
    )
    project.write_text(text, encoding="utf-8")
    res = rt(d, "env_status", scope=DEV)
    got = ok(res)
    assert got["not_pinned"] == ["requests"]  # nothing is known to be pinned
    assert got["pins_read"] is False
    (w,) = res.warnings
    assert w.code == "LOCK_UNREADABLE" and "pyproject.toml" in w.message
    assert "debox runtimes reset dev" in w.hint


# -- Task 16a: removing a runtime and the store's gc ------------------------------------------

DEV_X = "runtimes/dev-x"


def two_runtimes(d, uv) -> None:
    """dev uses every wheel (requests too); dev-x the same but requests."""
    make_envs(d)
    ok(as_(d, "runtimes", "storage.create", scope=DEV_X, kind="runtime"))
    ok(rt(d, "env_add", scope=DEV, features=["echo"], packages=["requests"]))
    uv.locked = [PYARROW]  # dev-x's lock: pyarrow; its fetch adds the build backend's wheels
    ok(rt(d, "env_add", scope=DEV_X, features=["echo"]))
    uv.locked = None
    assert users() == {
        PYARROW: [DEV, DEV_X],
        HATCHLING: [DEV, DEV_X],
        EDITABLES: [DEV, DEV_X],
        REQUESTS: [DEV],
    }


def test_trashing_a_runtime_drops_its_store_users_and_test_logs(d, uv):
    """storage.trash of a runtime (its owner, runtimes remove) also drops it from store.toml's
    users and clears its env_test logs; a dry run says what it would."""
    two_runtimes(d, uv)
    logs = d.tenant.temp / "envs"
    for name in ("test-dev-echo.log", "test-dev-x-echo.log", "test-devx-echo.log"):
        (logs / name).write_text("1 failed\n", encoding="utf-8")
    dry = ok(rt(d, "trash", scope=DEV, dry_run=True))
    assert dry["store_wheels"] == 4 and dry["test_logs"] == ["test-dev-echo.log"]
    assert root().is_dir() and DEV in users()[REQUESTS]
    got = ok(rt(d, "trash", scope=DEV))
    assert got["kind"] == "scope" and got["trash_id"]
    assert got["store_wheels"] == 4 and got["test_logs"] == ["test-dev-echo.log"]
    assert not root().exists()
    assert users() == {PYARROW: [DEV_X], HATCHLING: [DEV_X], EDITABLES: [DEV_X], REQUESTS: []}
    # dev-x's log is its own (a runtime dev-x exists); devx's never was dev's
    assert sorted(p.name for p in logs.glob("test-*.log")) == [
        "test-dev-x-echo.log",
        "test-devx-echo.log",
    ]


def test_trashing_a_runtime_while_the_store_is_busy_warns(d, uv, monkeypatch):
    two_runtimes(d, uv)
    monkeypatch.setattr(wheels, "STORE_WAIT", 0.0)
    held = locks.try_lock(store_root() / ".store.lock")
    assert held is not None
    try:
        res = rt(d, "trash", scope=DEV)
    finally:
        locks.unlock(held)
    got = ok(res)
    assert got["trash_id"] and not root().exists()
    (w,) = res.warnings
    assert w.code == "STORE_USERS_STALE" and "dev" in w.message
    assert "debox runtimes gc" in w.hint
    assert DEV in users()[REQUESTS]  # still named: env_gc_store counts runtimes that exist


def test_trashing_a_runtime_when_store_toml_cannot_be_written_warns(d, uv, monkeypatch):
    """The scope is in the trash before store.toml changes, so a write that fails (Windows:
    a reader has it open; a full disk) is a warning, never a failed trash."""
    two_runtimes(d, uv)
    real = envgc.replace_file

    def refused(path, data):
        if path.name == wheels.STORE_TOML:
            raise PermissionError(errno.EACCES, "in use")
        real(path, data)

    monkeypatch.setattr(envgc, "replace_file", refused)
    res = rt(d, "trash", scope=DEV)
    got = ok(res)
    assert got["trash_id"] and not root().exists()
    (w,) = res.warnings
    assert w.code == "STORE_USERS_STALE" and "PermissionError" in w.message
    assert "debox runtimes gc" in w.hint
    assert DEV in users()[REQUESTS]


def test_a_test_log_that_cannot_be_deleted_is_left_with_a_warning(d, uv, monkeypatch):
    two_runtimes(d, uv)
    log = d.tenant.temp / "envs" / "test-dev-echo.log"
    log.write_text("1 failed\n", encoding="utf-8")
    real_unlink = Path.unlink

    def busy(self, missing_ok=False):
        if self.name == log.name:
            raise PermissionError(errno.EACCES, "in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", busy)
    res = rt(d, "trash", scope=DEV)
    got = ok(res)
    assert got["trash_id"] and got["test_logs"] == [] and log.is_file()
    (w,) = res.warnings
    assert w.code == "TEST_LOG_LEFT" and log.name in w.message and "PermissionError" in w.message
    assert "Close the program" in w.hint


def link_folder(link: Path, target: Path) -> None:
    """`link` pointing at folder `target`: a symlink, or on Windows without the privilege
    to make one a junction; skipped when neither can be made."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        if sys.platform != "win32":
            raise
    import _winapi

    try:
        _winapi.CreateJunction(str(target), str(link))
    except OSError as exc:
        pytest.skip(f"no link can be made here ({exc})")


def test_trashing_a_runtime_never_writes_a_store_linked_outside_the_tenant(d, uv, tmp_path):
    """store.toml is found as the env operations find the store (scopes.gate): a store
    folder that is a link out of the tenant is refused, with a warning, not written."""
    two_runtimes(d, uv)
    elsewhere = tmp_path / "elsewhere"
    shutil.copytree(store_root(), elsewhere)
    before = (elsewhere / "store.toml").read_bytes()
    shutil.rmtree(store_root())
    link_folder(store_root(), elsewhere)
    res = rt(d, "trash", scope=DEV)
    assert ok(res)["trash_id"] and not root().exists()
    (w,) = res.warnings
    assert w.code == "STORE_USERS_STALE"
    assert (elsewhere / "store.toml").read_bytes() == before


def test_env_gc_store_removes_the_wheels_no_runtime_uses(d, uv):
    two_runtimes(d, uv)
    folder = store_root() / "wheels"
    size = len(blob("requests", "2.32.3"))
    # nothing unused while both runtimes exist; a dry run may count some as gone already
    assert ok(rt(d, "env_gc_store", dry_run=True, keep_days=0))["wheels"] == []
    dry = ok(rt(d, "env_gc_store", dry_run=True, gone=[DEV], keep_days=0))
    assert dry["dry_run"] is True and dry["bytes"] == size and dry["keep_days"] == 0
    assert dry["wheels"] == [
        {
            "wheel": REQUESTS,
            "bytes": size,
            "age_days": 0,
            "reason": "no runtime uses it, fetched 0 days ago",
        }
    ]
    assert (folder / REQUESTS).is_file()
    e = err(rt(d, "env_gc_store", gone=[DEV]), "INVALID_PARAMS")
    assert "--dry-run" in e.hint
    ok(rt(d, "trash", scope=DEV))
    (folder / "stray-1.0-py3-none-any.whl").write_bytes(b"12345")  # a fetch that died
    (folder / "README.txt").write_text("not a wheel\n", encoding="utf-8")
    got = ok(rt(d, "env_gc_store", keep_days=0))
    assert got["dry_run"] is False and got["removed"] == 2 and got["bytes"] == size + 5
    assert {w["wheel"]: w["reason"] for w in got["wheels"]} == {
        REQUESTS: "no runtime uses it, fetched 0 days ago",
        "stray-1.0-py3-none-any.whl": "not in store.toml, written 0 days ago",
    }
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        [PYARROW, HATCHLING, EDITABLES, "README.txt"]
    )
    assert REQUESTS not in users()
    assert ok(rt(d, "env_gc_store", keep_days=0))["wheels"] == []


def fetched(days_ago: float | None, *names: str) -> None:
    """Record the store's wheels `names` (all, if none) as fetched `days_ago` days ago, or
    with no fetch time (None), as a store.toml written before debox recorded it."""
    path = store_root() / wheels.STORE_TOML
    records = wheels.read_store(path)
    at = None
    if days_ago is not None:
        at = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    for name in names or list(records):
        records[name] = dataclasses.replace(records[name], fetched_at=at)
    path.write_text(wheels.store_text(records), encoding="utf-8")


def test_fetch_records_when_each_wheel_was_last_fetched(d, uv):
    make_envs(d)
    before = datetime.now(UTC).replace(microsecond=0)
    ok(rt(d, "env_fetch", store=STORE, features=["echo"]))
    times = {n: w.fetched_at for n, w in wheels.read_store(store_root() / "store.toml").items()}
    assert set(times) == {PYARROW, HATCHLING, EDITABLES}
    assert all(datetime.fromisoformat(t) >= before for t in times.values())
    assert 'fetched_at = "' in (store_root() / "store.toml").read_text(encoding="utf-8")
    fetched(40)
    ok(rt(d, "env_fetch", store=STORE, features=["echo"]))  # present: fetched again, now
    again = wheels.read_store(store_root() / "store.toml")
    assert all(datetime.fromisoformat(w.fetched_at) >= before for w in again.values())


def test_env_gc_store_keeps_an_unused_wheel_fetched_lately(d, uv):
    """keep_days (runtimes gc passes keep_unused_days): an unused wheel fetched fewer days
    ago stays, so a fetch ahead of time (runtimes fetch) or the pytest wheels of runtimes
    test survive a gc soon after. The age counts from the last fetch that needed it."""
    two_runtimes(d, uv)
    ok(rt(d, "trash", scope=DEV))
    size = len(blob("requests", "2.32.3"))
    got = ok(rt(d, "env_gc_store", keep_days=30))
    assert got["wheels"] == [] and got["removed"] == 0 and got["bytes"] == 0
    (kept,) = got["kept"]
    assert kept["wheel"] == REQUESTS and kept["bytes"] == size and kept["age_days"] == 0
    assert "fetched 0 days ago" in kept["reason"] and "30" in kept["reason"]
    assert (store_root() / "wheels" / REQUESTS).is_file() and REQUESTS in users()
    fetched(40, REQUESTS)
    dry = ok(rt(d, "env_gc_store", dry_run=True, keep_days=30))
    (item,) = dry["wheels"]
    assert item["wheel"] == REQUESTS and item["age_days"] == 40
    assert "no runtime uses it" in item["reason"] and "40 days ago" in item["reason"]
    assert dry["kept"] == [] and (store_root() / "wheels" / REQUESTS).is_file()
    got = ok(rt(d, "env_gc_store", keep_days=30))
    assert [w["wheel"] for w in got["wheels"]] == [REQUESTS] and REQUESTS not in users()
    e = err(rt(d, "env_gc_store", keep_days=-1), "INVALID_PARAMS")
    assert "0 or more" in e.hint


def test_env_gc_store_counts_a_wheel_with_no_fetch_time_as_fetched_now(d, uv):
    """A store.toml from before fetch times were recorded: its unused wheels are kept by the
    first gc, which records now as their time, so they age from then."""
    two_runtimes(d, uv)
    ok(rt(d, "trash", scope=DEV))
    fetched(None)
    dry = ok(rt(d, "env_gc_store", dry_run=True, keep_days=30))
    (kept,) = dry["kept"]
    assert kept["wheel"] == REQUESTS and kept["age_days"] == 0
    assert "no fetch time" in kept["reason"]
    assert wheels.read_store(store_root() / "store.toml")[REQUESTS].fetched_at is None
    got = ok(rt(d, "env_gc_store", keep_days=30))
    assert got["wheels"] == [] and [k["wheel"] for k in got["kept"]] == [REQUESTS]
    assert wheels.read_store(store_root() / "store.toml")[REQUESTS].fetched_at is not None
    # the wheels a runtime uses are none of gc's business: no time is written for them
    assert wheels.read_store(store_root() / "store.toml")[PYARROW].fetched_at is None


def test_env_gc_store_ages_a_wheel_store_toml_does_not_record_by_its_file(d, uv):
    """A wheel a fetch that died left unrecorded counts its age from its file's time."""
    two_runtimes(d, uv)
    stray = store_root() / "wheels" / "stray-1.0-py3-none-any.whl"
    stray.write_bytes(b"12345")
    got = ok(rt(d, "env_gc_store", keep_days=30))
    assert [k["wheel"] for k in got["kept"]] == [stray.name] and stray.is_file()
    assert "not in store.toml" in got["kept"][0]["reason"]
    old = (datetime.now(UTC) - timedelta(days=40)).timestamp()
    os.utime(stray, (old, old))
    got = ok(rt(d, "env_gc_store", keep_days=30))
    (item,) = got["wheels"]
    assert item["wheel"] == stray.name and item["age_days"] == 40 and not stray.exists()
    assert "not in store.toml" in item["reason"]


def test_env_gc_store_counts_a_user_that_is_gone_as_none(d, uv, monkeypatch):
    """A runtime trashed while the store was busy is still named in store.toml: gc goes by
    the runtimes that exist."""
    two_runtimes(d, uv)
    monkeypatch.setattr(wheels, "STORE_WAIT", 0.0)
    held = locks.try_lock(store_root() / ".store.lock")
    try:
        ok(rt(d, "trash", scope=DEV))
    finally:
        locks.unlock(held)
    got = ok(rt(d, "env_gc_store", keep_days=0))
    assert [w["wheel"] for w in got["wheels"]] == [REQUESTS]
    assert REQUESTS not in users() and users()[PYARROW] == [DEV, DEV_X]


def test_env_gc_store_keeps_the_record_of_a_wheel_it_cannot_delete(d, uv, monkeypatch):
    two_runtimes(d, uv)
    ok(rt(d, "trash", scope=DEV))
    real_unlink = Path.unlink

    def busy(self, missing_ok=False):
        if self.name == REQUESTS:
            raise PermissionError(errno.EACCES, "in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", busy)
    res = rt(d, "env_gc_store", keep_days=0)
    got = ok(res)
    assert got["removed"] == 0 and REQUESTS in users()
    (w,) = res.warnings
    assert w.code == "WHEEL_NOT_REMOVED" and REQUESTS in w.message and "again" in w.hint
