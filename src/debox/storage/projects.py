"""Projects (ported from main's storage/project.py): the scaffold and its git repo, the
clean environment a project runs in, secret approvals and the unsaved-work guard.

A project is same-user code with a clean environment (hygiene, not a sandbox): no `DEBOX_*`,
debox not on its PATH, only its own `[tool.debox] env` and the secrets main approved."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import TenantContext
from debox.storage.configs import ENV_ALLOW, ENV_NAME, ProjectConfig, check_env_names, toml_str
from debox.storage.fsutil import remove_tree

# inputs/ and outputs/ hold data, not code; their .gitkeep keeps the folders in git.
GITIGNORE = (
    "inputs/*\n!inputs/.gitkeep\noutputs/*\n!outputs/.gitkeep\n"
    ".venv/\n__pycache__/\n.ipynb_checkpoints/\n"
)
KEEP_DIRS = ("inputs", "outputs", "notebooks")
DEBOX_EXES = ("debox", "debox.exe", "debox.cmd")
INITIAL_COMMIT = "New project from debox"
GIT_TIMEOUT = 30
# The repo's own config could name commands (fsmonitor, hooks): never run them.
GIT_SAFE = ("-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}")
GIT_IDENTITY = ("-c", "user.name=debox", "-c", "user.email=debox@localhost")
ENV_DIRS = frozenset({".venv", "__pycache__", ".ipynb_checkpoints"})  # rebuilt, not work
SHOWN = 10  # findings named in a message
UV_HINT = "Install uv: https://docs.astral.sh/uv/getting-started/installation/"


def _err(category: ErrorCategory, code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(category, code, message, hint)


# -- environment ----------------------------------------------------------------------


def base_env(temp: Path | None = None) -> dict[str, str]:
    """The allow-listed system variables; debox's own bin folder is dropped from PATH and
    TEMP/TMP/TMPDIR point at `temp` when given."""
    env = {k: v for k, v in os.environ.items() if k.upper() in ENV_ALLOW}
    own_bin = os.path.normcase(str(Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")))
    path = env.get("PATH", "").split(os.pathsep)
    env["PATH"] = os.pathsep.join(
        p
        for p in path
        if p
        and os.path.normcase(p) != own_bin
        and not any(Path(p, exe).is_file() for exe in DEBOX_EXES)  # uv tool, pipx installs
    )
    for k in ("TEMP", "TMP", "TMPDIR"):
        env.pop(k, None)
        if temp is not None:
            env[k] = str(temp)
    return env


def find_uv() -> str | None:
    return shutil.which("uv")


def spawn(argv: list[str], *, cwd: Path, env: Mapping[str, str]) -> int:
    """The one place a project process starts: output goes to this terminal."""
    return subprocess.run(argv, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL).returncode


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty()


def ask(question: str) -> str:
    sys.stderr.write(question)
    sys.stderr.flush()
    return sys.stdin.readline().strip()


# -- git ------------------------------------------------------------------------------


def git(root: Path, *args: str) -> str | None:
    """`git -C root args` stdout, or None when git is missing or the command fails."""
    exe = shutil.which("git")
    if exe is None:
        return None
    try:
        done = subprocess.run(
            [exe, "-C", str(root), *GIT_SAFE, *args],
            env=base_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


# -- scaffold -------------------------------------------------------------------------


def project_files(name: str, config: ProjectConfig) -> dict[str, str]:
    """The files of a new project, relative path -> text."""
    dist = re.sub(r"[^A-Za-z0-9]+", "-", name.rsplit("/", 1)[-1]).strip("-").lower() or "project"
    package = dist.replace("-", "_")
    if package[0].isdigit():
        package = "p_" + package
    purpose = " ".join((config.purpose or "").split())
    lines = [
        "[project]",
        f"name = {toml_str(dist)}",
        'version = "0.1.0"',
        f"description = {toml_str(purpose)}",
        f'requires-python = ">={config.python}"',
        "dependencies = [" + ", ".join(toml_str(d) for d in config.dependencies) + "]",
    ]
    for table, values in (
        ("tool.debox.tasks", config.tasks),
        ("tool.debox.env", config.env),
        ("tool.debox.secrets", config.secrets),
    ):
        lines += ["", f"[{table}]", *(f"{k} = {toml_str(v)}" for k, v in values.items())]
    pyproject = "\n".join(lines) + "\n"
    tomllib.loads(pyproject)  # every value was escaped; this must never fail
    return {
        "pyproject.toml": pyproject,
        ".python-version": config.python + "\n",
        ".gitignore": GITIGNORE,
        "README.md": f"# {name}\n\n{purpose or 'What this project is for.'}\n",
        f"src/{package}/__init__.py": f'"""{name}."""\n',
        **{f"{d}/.gitkeep": "" for d in KEEP_DIRS},
    }


def scaffold(
    root: Path, name: str, config: ProjectConfig
) -> tuple[dict[str, Any], Callable[[], None]]:
    """Write the files that don't exist yet and, in a repo debox makes, commit them.
    Returns the report and an undo that removes what this call made (it runs itself when
    the scaffold fails)."""
    written: list[Path] = []
    dirs: list[Path] = []
    made_repo = False

    def undo() -> None:
        cause = sys.exc_info()[1]
        if made_repo and not remove_tree(root / ".git"):
            why = cause.code if isinstance(cause, DeboxError) else type(cause).__name__
            raise _err(
                ErrorCategory.RESOURCE,
                "PROJECT_UNDO_INCOMPLETE",
                f"creating the project failed ({why}), and its new .git could not be removed",
                f"Close programs using {root}, delete {root / '.git'} by hand, then retry.",
            )
        for p in reversed(written):
            p.unlink(missing_ok=True)
        for p in reversed(dirs):
            with contextlib.suppress(OSError):
                p.rmdir()

    try:
        kept = []
        for rel, text in project_files(name, config).items():
            path = root / rel
            if path.exists():
                kept.append(rel)
                continue
            for parent in reversed(path.relative_to(root).parents):
                if parent != Path(".") and not (root / parent).exists():
                    (root / parent).mkdir(mode=0o700)
                    dirs.append(root / parent)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            written.append(path)
        report: dict[str, Any] = {
            "files": [p.relative_to(root).as_posix() for p in written],
            "kept": kept,
            "scaffold_commit": None,
        }
        if shutil.which("git") is None:
            report["note"] = (
                "git is not installed, so the project has no history; trashing it needs "
                "--force (install git, then run git init in the folder)"
            )
        elif not (root / ".git").exists():
            made_repo = True
            files = report["files"]
            sha = None
            if git(root, "init", "-q") is not None and git(root, "add", "--", *files) is not None:
                commit = [*GIT_IDENTITY, "-c", "commit.gpgsign=false", "commit", "-q"]
                if git(root, *commit, "-m", INITIAL_COMMIT) is not None:
                    sha = (git(root, "rev-parse", "HEAD") or "").strip() or None
            if sha is None:
                raise _err(
                    ErrorCategory.EXTERNAL,
                    "GIT_FAILED",
                    "git could not make the project's first commit",
                    "Check that `git init` and `git commit` work in that folder, then retry.",
                )
            report["scaffold_commit"] = sha
    except BaseException:
        undo()
        raise
    return report, undo


# -- settings -------------------------------------------------------------------------


def settings(root: Path) -> dict[str, dict[str, str]]:
    """`[tool.debox] tasks, env, secrets` from pyproject.toml, checked again: the file is
    project code, so it may have changed since the scaffold."""

    def bad(why: str) -> DeboxError:
        return _err(
            ErrorCategory.INVALID_INPUT,
            "BAD_PROJECT",
            f"{root / 'pyproject.toml'}: {why}",
            "Fix [tool.debox] in the project's pyproject.toml, then retry.",
        )

    try:
        meta = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        meta = {}
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise bad(f"can't be read ({type(exc).__name__})") from None
    tool = meta.get("tool", {}).get("debox", {})
    out: dict[str, dict[str, str]] = {}
    for key in ("tasks", "env", "secrets"):
        table = tool.get(key, {}) if isinstance(tool, dict) else None
        if not isinstance(table, dict) or not all(isinstance(v, str) for v in table.values()):
            raise bad(f"[tool.debox.{key}] must be a table of strings")
        if key != "tasks" and not all(ENV_NAME.fullmatch(k) for k in table):
            raise bad(f"[tool.debox.{key}] names must match {ENV_NAME.pattern}")
        out[key] = dict(table)
    try:
        check_env_names(out["env"], out["secrets"])
    except DeboxError as exc:
        raise bad(exc.message) from None
    return out


def split(command: str) -> list[str]:
    """Shell-split a task string. On Windows backslashes are path separators: split without
    POSIX escapes, then drop each token's matching outer quotes."""
    if os.name != "nt":
        return shlex.split(command)
    tokens = shlex.split(command, posix=False)
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]


def temp_dir(tenant: TenantContext, scope_id: str) -> Path:
    path = tenant.temp / "projects" / scope_id
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def show(cat: Any, root: Path, scope: str) -> dict[str, Any]:
    """What `storage show` adds for a project: tasks, secrets asked for and approved, the
    scaffold commit, branch and HEAD, and how much unsaved work there is."""
    state = cat.one("SELECT * FROM project_state WHERE scope = ?", (scope,)) or {}
    out: dict[str, Any] = {"tasks": [], "secrets_requested": {}}
    try:
        settings_ = settings(root)
        out["tasks"] = sorted(settings_["tasks"])
        out["secrets_requested"] = settings_["secrets"]
    except DeboxError as exc:
        out["settings_error"] = exc.message
    out["secrets_approved"] = approvals(state.get("approved_secrets"))
    out["scaffold_commit"] = state.get("scaffold_commit")
    out.update(git_state(root))
    work, redo = unsaved_work(root, state.get("scaffold_commit"))
    out["unsaved"] = len(work)
    if redo:
        out["rebuildable"] = len(redo)
    return out


def notebook_runtime(tenant: TenantContext, scope_id: str) -> Path:
    """Where a project's Jupyter servers write their runtime files (not created here)."""
    return tenant.temp / "projects" / scope_id / "jupyter"


def check_secret_env(env: Mapping[str, Any], prefixes: Mapping[str, str]) -> dict[str, str]:
    """Only <PREFIX>_* string values from the vault reach the project."""
    starts = tuple(p.upper() + "_" for p in prefixes)
    out = {k: v for k, v in env.items() if isinstance(v, str) and k.upper().startswith(starts)}
    if len(out) != len(env):
        raise _err(
            ErrorCategory.INTERNAL,
            "SECRET_ENV_INVALID",
            "the vault returned variables outside the approved prefixes",
            "This is a bug in the vault module; report it.",
        )
    return out


def approvals(text: str | None) -> dict[str, str]:
    return json.loads(text or "{}")


# -- the delete guard -----------------------------------------------------------------


def unsaved_work(root: Path, scaffold_commit: str | None) -> tuple[list[str], list[str]]:
    """(work, rebuildable). Work is what trashing the project would lose that is not the
    scaffold debox can redo: commits (also reflog-only ones), refs, linked worktrees,
    changed, untracked and ignored files. Rebuildable is an untracked `uv.lock` and untracked
    or ignored files under inputs/ (copied in); `.venv` and caches are skipped. Fails
    closed when git can't answer."""
    if not root.is_dir():
        return [], []
    if not (root / ".git").exists() or shutil.which("git") is None:
        return ["git can't check this project (no git or no repo)"], []
    refs = git(root, "for-each-ref", "--format=%(objectname) %(refname:short)")
    trees = git(root, "worktree", "list", "--porcelain")
    status = git(root, "status", "--porcelain", "--untracked-files=all", "--ignored=matching")
    head = git(root, "rev-parse", "-q", "--verify", "HEAD")
    if refs is None or trees is None or status is None:
        return ["git could not read the repo"], []
    found, rebuildable = [], []
    log_args = ["log", "--all", "--reflog", "--format=%h %s"]
    if scaffold_commit:
        log_args += ["--not", scaffold_commit]
    found += [f"commit {c}" for c in (git(root, *log_args) or "").splitlines() if c]
    if head and head.strip() != scaffold_commit:
        found.append(f"HEAD at {head.strip()[:12]}")
    for line in refs.splitlines():
        sha, _, ref = line.partition(" ")
        if sha != scaffold_commit:
            found.append(f"ref {ref}")
    linked = [ln[9:] for ln in trees.splitlines() if ln.startswith("worktree ")][1:]
    found += [f"worktree {p}" for p in linked]
    for line in status.splitlines():
        code, path = line[:2], line[3:].strip('"')
        parts = Path(path.rstrip("/")).parts
        if not ENV_DIRS.isdisjoint(parts):
            continue
        # untracked or ignored only: a tracked file there was added on purpose
        new = code in ("??", "!!")
        if new and (parts[:1] == ("inputs",) or path == "uv.lock"):
            rebuildable.append(path)
        else:
            found.append(("ignored " if code == "!!" else "changed ") + path)
    return found, rebuildable


def git_state(root: Path) -> dict[str, str | None]:
    """The current branch and HEAD commit (None without git or commits)."""
    head = (git(root, "rev-parse", "-q", "--verify", "HEAD") or "").strip() or None
    branch = (git(root, "symbolic-ref", "-q", "--short", "HEAD") or "").strip() or None
    return {"branch": branch, "head": head}


def describe_work(found: Mapping[str, list[str]]) -> tuple[str, str]:
    """(message, hint) naming what was found, commits first."""
    items = [f"{scope}: {w}" for scope, work in found.items() for w in work]
    commits = [i for i in items if " commit " in i]
    named = (commits + [i for i in items if i not in commits])[:SHOWN]
    more = f" (+{len(items) - SHOWN} more)" if len(items) > SHOWN else ""
    message = f"{', '.join(found)} has work that exists only here: {len(items)} item(s)"
    hint = (
        "Found: " + "; ".join(named) + more + ". Save it first (commit and push, or copy it "
        "out), or pass --force (force=True): it goes to the trash, debox storage restore "
        "brings it back."
    )
    return message, hint
