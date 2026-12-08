"""Projects: scaffold and git, clean-env task runs, approved secrets, the delete guard."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from tests.unit.storage.storage_helpers import d_fixture, err, files, make_d_fixture, ok  # noqa: F401 (fixtures)

from debox.core.config import ModuleConfig
from debox.core.params import Params
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Handler, ModuleSpec, Outcome, Request
from debox.storage import projects
from debox.storage.catalog import StorageCatalog
from debox.storage.configs import ENV_ALLOW, ProjectConfig

GIT = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
CONFIG = ProjectConfig(
    purpose="Monthly FX load",
    dependencies=("httpx>=0.27",),
    tasks={"show": "python -m fx_rates --all", "fail": "python -c 'raise SystemExit(3)'"},
    env={"FX_BASE": "EUR"},
    secrets={"API": "fx-api"},
)


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def state(scope: str) -> dict | None:
    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        return cat.one("SELECT * FROM project_state WHERE scope = ?", (scope,))


# -- a fake vault: these tests run a dispatcher without the real one, on purpose ------------


@dataclass(frozen=True, kw_only=True)
class SecretEnvParams(Params):
    names: dict[str, str] = field(metadata={"help": "prefix -> profile"})


class SecretEnv(Handler):
    """Fake: <PREFIX>_TOKEN for each approved profile."""

    name = "vault.secret_env"
    module = "vault"
    params_cls = SecretEnvParams
    safety_tier = "S1"
    hidden = True
    calls: list = []

    def on_handle(self, request: Request) -> Outcome:
        names = request.params.names
        SecretEnv.calls.append((request.caller, dict(names)))
        env = {f"{p}_TOKEN": f"s3cret-{v}" for p, v in names.items()}
        return Outcome(report={"names": sorted(env)}, value=env)  # values never recorded


VAULT = ModuleSpec("vault", ModuleConfig, (SecretEnv,))


@pytest.fixture
def spawned(monkeypatch):
    """Replace the process seam: record argv, cwd and env; exit with `code`."""

    class Calls(list):
        code = 0

    calls = Calls()

    def fake(argv, *, cwd, env):
        calls.append({"argv": list(argv), "cwd": cwd, "env": dict(env)})
        return calls.code

    monkeypatch.setattr(projects, "spawn", fake)
    monkeypatch.setattr(projects, "find_uv", lambda: "/bin/uv")
    return calls


# -- scaffold -----------------------------------------------------------------------


@GIT
def test_scaffold_layout_and_commit(d):
    rep = ok(d.dispatch("storage.create", scope="jobs/fx.rates", kind="project", project=CONFIG))
    root = files() / "jobs/fx.rates"
    assert sorted(rep["files"]) == [
        ".gitignore", ".python-version", "README.md", "inputs/.gitkeep", "notebooks/.gitkeep",
        "outputs/.gitkeep", "pyproject.toml", "src/fx_rates/__init__.py",
    ]  # fmt: skip
    assert "inputs/.gitkeep" in git(root, "ls-files")
    meta = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))
    assert meta["project"]["name"] == "fx-rates"
    assert meta["project"]["description"] == "Monthly FX load"
    assert meta["project"]["requires-python"] == ">=3.12"
    assert meta["project"]["dependencies"] == ["httpx>=0.27"]
    assert meta["tool"]["debox"] == {
        "tasks": dict(CONFIG.tasks),
        "env": {"FX_BASE": "EUR"},
        "secrets": {"API": "fx-api"},
    }
    head = git(root, "rev-parse", "HEAD").strip()
    assert rep["scaffold_commit"] == head
    assert git(root, "status", "--porcelain") == ""
    assert git(root, "rev-list", "--count", "HEAD").strip() == "1"
    row = state("jobs/fx.rates")
    assert row["scaffold_commit"] == head and json.loads(row["approved_secrets"]) == {}
    assert "approve_secrets jobs/fx.rates" in rep["note"]  # secrets wait for approval
    ok(d.dispatch("storage.trash", scope="jobs/fx.rates"))  # nothing unsaved yet


@GIT
def test_scaffold_keeps_files_and_makes_no_commit_in_an_existing_repo(d):
    root = files() / "p"
    root.mkdir(parents=True)
    git(root, "init", "-q")
    (root / "README.md").write_text("mine\n", encoding="utf-8")
    rep = ok(d.dispatch("storage.create", scope="p", kind="project"))
    assert rep["kept"] == ["README.md"] and (root / "README.md").read_text() == "mine\n"
    assert rep["scaffold_commit"] is None
    assert subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"]).returncode != 0


@GIT
def test_failed_create_leaves_nothing(d, monkeypatch):
    real = projects.git

    def failing(root, *args):
        return None if "commit" in args else real(root, *args)

    monkeypatch.setattr(projects, "git", failing)
    err(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG), "GIT_FAILED")
    assert not (files() / "p").exists()
    err(d.dispatch("storage.show", scope="p"), "SCOPE_NOT_FOUND")
    assert state("p") is None
    # an adopted folder keeps its own files; only what debox wrote goes
    (files() / "q").mkdir(parents=True)
    (files() / "q/data.csv").write_text("a\n", encoding="utf-8")
    err(d.dispatch("storage.create", scope="q", kind="project"), "GIT_FAILED")
    assert sorted(p.name for p in (files() / "q").iterdir()) == ["data.csv"]


@GIT
def test_failed_create_removes_a_read_only_git_tree(d, monkeypatch):
    """Windows: git object files are read-only; the undo must still remove .git."""
    real_unlink, real = os.unlink, projects.git

    def guarded(path, *a, dir_fd=None, **k):
        exists = os.access(path, os.F_OK, dir_fd=dir_fd)
        if exists and not os.access(path, os.W_OK, dir_fd=dir_fd):
            raise PermissionError(13, "read-only", path)
        return real_unlink(path, *a, dir_fd=dir_fd, **k)

    monkeypatch.setattr(os, "unlink", guarded)
    monkeypatch.setattr(os, "remove", guarded)
    monkeypatch.setattr(projects, "git", lambda root, *a: None if "commit" in a else real(root, *a))
    err(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG), "GIT_FAILED")
    assert not (files() / "p").exists()


def test_scaffold_without_git_is_noted(d, monkeypatch):
    monkeypatch.setattr(projects.shutil, "which", lambda name: None)
    rep = ok(d.dispatch("storage.create", scope="p", kind="project"))
    assert rep["scaffold_commit"] is None and "git" in rep["note"]
    assert (files() / "p/pyproject.toml").is_file() and not (files() / "p/.git").exists()
    e = err(d.dispatch("storage.trash", scope="p"), "PROJECT_HAS_WORK")  # can't tell: refuse
    assert "--force" in e.hint
    ok(d.dispatch("storage.trash", scope="p", force=True))


# -- names --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"python": "3.12\n"},
        {"env": {"A\n": "x"}},
        {"tasks": {"t\n": "echo"}},
        {"secrets": {"DEBOX": "x"}},
        {"secrets": {"UV": "x"}},
        {"secrets": {"uv": "x"}},
        {"secrets": {"LC": "x"}},
        {"env": {"aws_KEY": "1"}, "secrets": {"AWS": "x"}},
        {"secrets": {"DB": "a", "db_x": "b"}},
        {"env": {"PATH": "/x"}},
        {"env": {"DEBOX_HOME": "/x"}},
        {"env": {"PYTHONPATH": "/x"}},
        {"env": {"LD_PRELOAD": "/x"}},
        {"env": {"DYLD_INSERT_LIBRARIES": "/x"}},
        {"env": {"HTTPS_PROXY": "/x"}},
        {"env": {"ssl_cert_file": "/x"}},
        {"secrets": {"PYTHON": "x"}},
        {"secrets": {"LD": "x"}},
        {"secrets": {"DYLD": "x"}},
    ],
)
def test_secret_names_and_prefixes_refused(d, bad):
    res = d.dispatch("storage.create", scope="p", kind="project", project=bad)
    assert res.errors[0].code in ("INVALID_CONFIG", "INVALID_PARAMS"), res.errors
    assert not (files() / "p").exists()


@GIT
def test_edited_pyproject_with_reserved_names_refused_at_run(d, spawned):
    ok(d.dispatch("storage.create", scope="p", kind="project", project={"tasks": {"t": "x"}}))
    path = files() / "p/pyproject.toml"
    path.write_text(path.read_text("utf-8") + '\n[tool.debox.env]\nDEBOX_HOME = "/x"\n', "utf-8")
    e = err(d.dispatch("storage.run", scope="p", task="t"), "BAD_PROJECT")
    assert "pyproject.toml" in e.hint and not spawned


# -- runs ---------------------------------------------------------------------------


@GIT
def test_project_env_is_clean(make_d, spawned, monkeypatch):
    monkeypatch.setenv("DEBOX_EXTRA", "leak")
    monkeypatch.setenv("SOME_RANDOM", "leak")
    monkeypatch.setenv("VIRTUAL_ENV", "/debox/.venv")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    monkeypatch.setenv("UV_INDEX_URL", "https://mirror/simple")
    monkeypatch.setenv("UV_PYTHON", "3.11")  # not a pass-through uv setting
    d = make_d()
    d.register(VAULT)
    ok(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG))
    ok(d.dispatch("storage.approve_secrets", scope="p", confirm=True))
    rep = ok(d.dispatch("storage.run", scope="p", task="show", args=["--day", "2026-12-01"]))
    (call,) = spawned
    root = files() / "p"
    assert call["argv"] == [
        "/bin/uv", "run", "--project", str(root), "python", "-m", "fx_rates", "--all",
        "--day", "2026-12-01",
    ]  # fmt: skip
    assert call["cwd"] == root
    env = call["env"]
    assert not [k for k in env if k.upper().startswith("DEBOX_")]
    assert {k.upper() for k in env} <= ENV_ALLOW | {"FX_BASE", "API_TOKEN"}
    assert env["HTTPS_PROXY"] == "http://proxy:3128" and env["UV_INDEX_URL"].endswith("simple")
    assert "UV_PYTHON" not in env
    assert env["FX_BASE"] == "EUR" and env["API_TOKEN"] == "s3cret-fx-api"
    assert env["LANG"] == "C.UTF-8" and "SOME_RANDOM" not in env and "VIRTUAL_ENV" not in env
    temp = Path(env["TMPDIR"])
    assert env["TEMP"] == env["TMP"] == env["TMPDIR"] and temp.is_dir()
    assert temp.parent == debox_home() / "tenants/acme/temp/projects"
    own_bin = Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")
    assert str(own_bin) not in env["PATH"].split(os.pathsep)  # debox is not on the path
    assert SecretEnv.calls[-1] == ("storage", {"API": "fx-api"})
    assert rep["exit_code"] == 0 and rep["task"] == "show"
    assert "s3cret" not in repr(rep)


@GIT
def test_task_without_secrets_runs_without_the_vault(d, spawned):
    ok(d.dispatch("storage.create", scope="p", kind="project", project={"tasks": {"t": "x"}}))
    ok(d.dispatch("storage.run", scope="p", task="t"))
    assert spawned[0]["argv"][-1] == "x"


@GIT
def test_run_refusals(d, spawned, monkeypatch):
    ok(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG))
    e = err(d.dispatch("storage.run", scope="p", task="sho"), "TASK_NOT_FOUND")
    assert "`show`" in e.hint
    e = err(d.dispatch("storage.run", scope="p", task="show"), "SECRET_NOT_APPROVED")
    assert "approve_secrets p" in e.hint
    ok(d.dispatch("storage.approve_secrets", scope="p", confirm=True))
    # this dispatcher has no vault on purpose: a task that needs secrets can't get them
    e = err(d.dispatch("storage.run", scope="p", task="show"), "NOT_AVAILABLE")
    assert not spawned
    ok(d.dispatch("storage.create", scope="f"))
    err(d.dispatch("storage.run", scope="f", task="show"), "NOT_A_PROJECT")
    monkeypatch.setattr(projects, "find_uv", lambda: None)
    e = err(d.dispatch("storage.run", scope="p", task="show"), "NOT_INSTALLED")
    assert "uv" in e.hint


@GIT
def test_changed_secrets_need_new_approval_and_failed_task(make_d, spawned):
    d = make_d()
    d.register(VAULT)
    ok(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG))
    ok(d.dispatch("storage.approve_secrets", scope="p", confirm=True))
    path = files() / "p/pyproject.toml"
    text = path.read_text("utf-8").replace('API = "fx-api"', 'API = "prod-api"')
    path.write_text(text, encoding="utf-8")
    e = err(d.dispatch("storage.run", scope="p", task="show"), "SECRET_NOT_APPROVED")
    assert "API" in e.message
    rep = ok(d.dispatch("storage.approve_secrets", scope="p", confirm=True))
    assert rep["previous"] == {"API": "fx-api"} and rep["approved"] == {"API": "prod-api"}
    spawned.code = 3
    e = err(d.dispatch("storage.run", scope="p", task="fail"), "TASK_FAILED")
    assert "3" in e.message


# -- approvals ----------------------------------------------------------------------


@GIT
def test_approve_needs_confirm_non_tty(d, monkeypatch, capsys):
    ok(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG))
    monkeypatch.setattr(projects, "interactive", lambda: False)
    e = err(d.dispatch("storage.approve_secrets", scope="p"), "CONFIRM_REQUIRED")
    assert "--confirm" in e.hint
    assert json.loads(state("p")["approved_secrets"]) == {}
    monkeypatch.setattr(projects, "interactive", lambda: True)
    monkeypatch.setattr(projects, "ask", lambda question: "n")
    err(d.dispatch("storage.approve_secrets", scope="p"), "NOT_APPROVED")
    asked = []
    monkeypatch.setattr(projects, "ask", lambda question: asked.append(question) or "y")
    rep = ok(d.dispatch("storage.approve_secrets", scope="p"))
    shown = capsys.readouterr().err
    assert "API" in shown and "fx-api" in shown and "[y/N]" in asked[0]
    assert rep["previous"] == {} and rep["approved"] == {"API": "fx-api"}
    assert rep["added"] == ["API"] and rep["removed"] == []
    assert json.loads(state("p")["approved_secrets"]) == {"API": "fx-api"}


# -- delete guard -------------------------------------------------------------------


def _commit(work: Path, name: str = "work.py") -> str:
    (work / name).write_text("print(1)\n", encoding="utf-8")
    git(work, "add", name)
    git(work, "commit", "-qm", "real work")
    return git(work, "rev-parse", "--short", "HEAD").strip()


@GIT
@pytest.mark.parametrize(
    "how",
    ["detached", "tag", "worktree", "branch", "stash", "untracked", "amended", "ignored", "reflog"],
)
def test_delete_guard_detached_tag_worktree(d, tmp_path, how):
    ok(d.dispatch("storage.create", scope="p", kind="project"))
    root = files() / "p"
    sha = None
    if how == "worktree":
        git(root, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"))
        sha = _commit(tmp_path / "wt")
    elif how == "detached":
        git(root, "checkout", "-q", "--detach")
        sha = _commit(root)
    elif how == "tag":
        sha = _commit(root)
        git(root, "tag", "keep")
        git(root, "reset", "-q", "--hard", "HEAD~1")
    elif how == "branch":
        git(root, "checkout", "-qb", "feature")
        sha = _commit(root)
        git(root, "checkout", "-q", "-")
    elif how == "stash":
        (root / "README.md").write_text("changed\n", encoding="utf-8")
        git(root, "stash", "-q")
    elif how == "untracked":
        (root / "notes.txt").write_text("x\n", encoding="utf-8")
    elif how == "amended":
        (root / "work.py").write_text("print(1)\n", encoding="utf-8")
        git(root, "add", "work.py")
        git(root, "commit", "-q", "--amend", "--no-edit")
        sha = git(root, "rev-parse", "--short", "HEAD").strip()
    elif how == "reflog":  # a commit only the reflog still reaches
        sha = _commit(root)
        git(root, "reset", "-q", "--hard", "HEAD~1")
    elif how == "ignored":
        (root / "outputs").mkdir(exist_ok=True)
        (root / "outputs/result.csv").write_text("a\n", encoding="utf-8")
    e = err(d.dispatch("storage.trash", scope="p"), "PROJECT_HAS_WORK")
    assert "--force" in e.hint
    if sha:
        assert sha in e.hint  # the hint names the commits
    preview = ok(d.dispatch("storage.trash", scope="p", dry_run=True))
    assert preview["unsaved"]["p"]
    ok(d.dispatch("storage.trash", scope="p", force=True))


@GIT
def test_delete_guard_covers_child_projects_and_ignores_the_env(d):
    ok(d.dispatch("storage.create", scope="work/p", kind="project"))
    root = files() / "work/p"
    (root / ".venv/lib").mkdir(parents=True)  # made by uv run: not work
    (root / ".venv/lib/x.py").write_text("", encoding="utf-8")
    (root / "src/p/__pycache__").mkdir()
    (root / "src/p/__pycache__/a.pyc").write_bytes(b"")
    assert "unsaved" not in ok(d.dispatch("storage.trash", scope="work", dry_run=True))
    (root / "work.py").write_text("1\n", encoding="utf-8")
    err(d.dispatch("storage.trash", scope="work"), "PROJECT_HAS_WORK")


# -- project notebook ---------------------------------------------------------------


@GIT
def test_project_notebook_runs_in_the_project_env(d, monkeypatch):
    from debox.core import jupyter

    started = []

    def fake_popen(argv, *, cwd, env, log):
        started.append({"argv": argv, "cwd": cwd, "env": env})
        runtime = Path(env["JUPYTER_RUNTIME_DIR"])
        info = {"pid": 4242, "port": 8899, "url": "http://localhost:8899/", "token": "tok"}
        (runtime / "jpserver-4242.json").write_text(json.dumps(info), encoding="utf-8")
        return type("P", (), {"poll": lambda self: None, "pid": 4242})()

    monkeypatch.setattr(jupyter, "popen", fake_popen)
    monkeypatch.setattr(jupyter, "alive", lambda info: True)
    monkeypatch.setattr(projects, "find_uv", lambda: "/bin/uv")
    monkeypatch.setenv("DEBOX_EXTRA", "leak")
    ok(d.dispatch("storage.create", scope="p", kind="project", project={"env": {"A": "1"}}))
    rep = ok(d.dispatch("storage.notebook", scope="p"))
    (call,) = started
    root = files() / "p"
    assert call["argv"][:6] == ["/bin/uv", "run", "--project", str(root), "--with", "jupyterlab"]
    assert f"--ServerApp.root_dir={root}" in call["argv"]
    assert not [k for k in call["env"] if k.startswith("DEBOX_")] and call["env"]["A"] == "1"
    assert rep["port"] == 8899 and "tok" not in repr(rep)
    assert rep["url"] == "http://localhost:8899/lab"
    stopped = []
    monkeypatch.setattr(jupyter, "shutdown", lambda info: stopped.append(info["pid"]))
    rep = ok(d.dispatch("storage.notebook", scope="p", stop=True))
    assert stopped == [4242] and rep["stopped"][0]["pid"] == 4242


@pytest.mark.integration
@pytest.mark.skipif(not shutil.which("uv") or not shutil.which("git"), reason="needs uv, git")
def test_real_uv_run_has_a_clean_env(d, monkeypatch):
    monkeypatch.setenv("DEBOX_EXTRA", "leak")
    code = "import os, json; open('env.json', 'w').write(json.dumps(sorted(os.environ)))"
    cfg = {"tasks": {"env": f'python -c "{code}"'}, "python": "3.12"}
    ok(d.dispatch("storage.create", scope="p", kind="project", project=cfg))
    ok(d.dispatch("storage.run", scope="p", task="env"))
    names = json.loads((files() / "p/env.json").read_text("utf-8"))
    assert not [n for n in names if n.startswith("DEBOX_")]


# -- review fixes -------------------------------------------------------------------


class RecordingStore:
    def __init__(self):
        self.seen = []

    def started(self, **run):
        self.seen.append(repr(run))

    def finished(self, result):
        self.seen.append(repr(result.to_dict()) + repr(result))

    def cancelled(self, run_id, reason):
        self.seen.append(reason)


@GIT
def test_secret_values_never_reach_the_run_store(spawned):
    from debox.dispatch import Dispatcher
    from debox.storage import MODULE
    from debox.tenants import service

    service.create(debox_home(), "acme")
    store = RecordingStore()
    d = Dispatcher(resolve_tenant(debox_home(), "acme"), {}, store)
    d.register(MODULE)
    d.register(VAULT)
    ok(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG))
    ok(d.dispatch("storage.approve_secrets", scope="p", confirm=True))
    ok(d.dispatch("storage.run", scope="p", task="show"))
    d.close()
    assert spawned[0]["env"]["API_TOKEN"] == "s3cret-fx-api"
    assert store.seen and not [x for x in store.seen if "s3cret" in x]


@GIT
def test_debox_installed_elsewhere_is_off_the_path(d, spawned, monkeypatch, tmp_path):
    tool_bin = tmp_path / "tools"
    tool_bin.mkdir()
    (tool_bin / ("debox.exe" if os.name == "nt" else "debox")).write_text("", encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(tool_bin), str(other), os.environ["PATH"]]))
    ok(d.dispatch("storage.create", scope="p", kind="project", project={"tasks": {"t": "x"}}))
    ok(d.dispatch("storage.run", scope="p", task="t"))
    path = spawned[0]["env"]["PATH"].split(os.pathsep)
    assert str(tool_bin) not in path and str(other) in path


@GIT
def test_trash_refuses_a_running_project_notebook(d, monkeypatch):
    from debox.core import jupyter

    ok(d.dispatch("storage.create", scope="p", kind="project"))
    running = [{"pid": 9, "port": 1, "url": "http://localhost:1/", "token": "t"}]
    stopped = []
    monkeypatch.setattr(jupyter, "servers", lambda runtime: [] if stopped else running)
    monkeypatch.setattr(jupyter, "shutdown", lambda info: stopped.append(info["pid"]))
    e = err(d.dispatch("storage.trash", scope="p"), "PROJECT_NOTEBOOK_RUNNING")
    assert "debox storage notebook p --stop" in e.hint
    ok(d.dispatch("storage.trash", scope="p", force=True))
    assert stopped == [9]


@GIT
def test_rebuildable_files_are_not_work(d):
    ok(d.dispatch("storage.create", scope="p", kind="project"))
    root = files() / "p"
    (root / "uv.lock").write_text("lock\n", encoding="utf-8")
    (root / "inputs/a.csv").write_text("a\n", encoding="utf-8")
    rep = ok(d.dispatch("storage.trash", scope="p", dry_run=True))
    assert "unsaved" not in rep
    assert sorted(rep["rebuildable"]["p"]) == ["inputs/a.csv", "uv.lock"]
    ok(d.dispatch("storage.trash", scope="p"))


@GIT
def test_show_project_details(d):
    ok(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG))
    rep = ok(d.dispatch("storage.show", scope="p"))
    assert rep["tasks"] == ["fail", "show"]
    assert rep["secrets_requested"] == {"API": "fx-api"} and rep["secrets_approved"] == {}
    assert rep["scaffold_commit"] and rep["head"] == rep["scaffold_commit"]
    assert rep["branch"] and rep["unsaved"] == 0
    (files() / "p/x.py").write_text("1\n", encoding="utf-8")
    assert ok(d.dispatch("storage.show", scope="p"))["unsaved"] == 1


@GIT
def test_missing_task_is_asked_or_listed(d, spawned, monkeypatch):
    ok(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG))
    ok(d.dispatch("storage.approve_secrets", scope="p", confirm=True))
    monkeypatch.setattr(projects, "interactive", lambda: False)
    e = err(d.dispatch("storage.run", scope="p"), "TASK_REQUIRED")
    assert "fail, show" in e.hint
    monkeypatch.setattr(projects, "interactive", lambda: True)
    monkeypatch.setattr(projects, "ask", lambda q: "2")  # numbered: 1) fail 2) show
    err(d.dispatch("storage.run", scope="p"), "NOT_AVAILABLE")  # it got past the task


@GIT
def test_task_completion(d):
    from debox.session import NAMES

    ok(d.dispatch("storage.create", scope="p", kind="project", project=CONFIG))
    assert NAMES["task"]({"scope": "p"}, "") == ["fail", "show"]
    assert NAMES["task"]({}, "") == []


@GIT
def test_cli_passes_args_after_double_dash(d, spawned, capsys):
    from debox.cli.main import main

    ok(d.dispatch("storage.create", scope="p", kind="project", project={"tasks": {"t": "x"}}))
    assert main(["storage", "run", "p", "t", "--", "--day", "1"]) == 0
    assert spawned[-1]["argv"][-3:] == ["x", "--day", "1"]
    assert main(["storage", "run", "p", "t", "--args", '["-v"]']) == 0
    assert spawned[-1]["argv"][-1] == "-v"


@GIT
@pytest.mark.parametrize("how", ["staged", "modified", "deleted", "committed"])
def test_tracked_inputs_are_work(d, how):
    ok(d.dispatch("storage.create", scope="p", kind="project"))
    root = files() / "p"
    (root / "inputs/ref.csv").write_text("a\n", encoding="utf-8")
    git(root, "add", "-f", "inputs/ref.csv")  # tracked from here on
    if how == "committed":
        git(root, "commit", "-qm", "reference data")
    elif how == "modified":
        (root / "inputs/ref.csv").write_text("b\n", encoding="utf-8")
    elif how == "deleted":
        (root / "inputs/ref.csv").unlink()
    rep = ok(d.dispatch("storage.trash", scope="p", dry_run=True))
    assert any("inputs/ref.csv" in w or "commit" in w for w in rep["unsaved"]["p"])
    assert "inputs/ref.csv" not in rep.get("rebuildable", {}).get("p", [])
    err(d.dispatch("storage.trash", scope="p"), "PROJECT_HAS_WORK")


@GIT
def test_trash_names_rebuildable_items(d):
    ok(d.dispatch("storage.create", scope="p", kind="project"))
    root = files() / "p"
    (root / "uv.lock").write_text("lock\n", encoding="utf-8")
    (root / "inputs/a.csv").write_text("a\n", encoding="utf-8")
    rep = ok(d.dispatch("storage.trash", scope="p"))
    assert "2 rebuildable" in rep["note"] and "uv.lock" in rep["note"]


@GIT
def test_show_project_empties_keep_types_and_print_none(d, capsys):
    from debox.cli.main import main

    ok(d.dispatch("storage.create", scope="p", kind="project"))
    rep = ok(d.dispatch("storage.show", scope="p"))
    assert rep["tasks"] == [] and rep["secrets_requested"] == {} and rep["secrets_approved"] == {}
    capsys.readouterr()
    assert main(["storage", "show", "p"]) == 0
    out = capsys.readouterr().out
    for key in ("tasks", "secrets_requested", "secrets_approved"):
        assert f"{key}: none" in out


def test_run_args_are_redacted_in_history():
    from debox.core.params import parse, sanitize
    from debox.storage.handlers import RunParams

    p = parse(RunParams, {"scope": "p", "task": "t", "args": ["--password", "hunter2"]})
    assert p.args == ["--password", "hunter2"] and sanitize(p)["args"] == "<redacted>"
