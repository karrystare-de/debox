"""Runtime environments (the runtimes spec, "Environment operations"): the work of storage's
env_* operations. The handlers check the caller, then hand over to `EnvOps`. A runtime's
definition (`runtime.toml`, its features, the generated `pyproject.toml`) is
`debox.storage.envdef`; uv runs through a `UvRunner` (`debox.storage.uv`); the package store
and its fetch are `debox.storage.wheels`.

Every install is offline from the store (`--offline --no-index --find-links <store>/wheels`),
with the store's own uv cache; only `env_fetch` downloads."""

from __future__ import annotations

import errno
import json
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.tenant import TenantContext
from debox.runtime.planner import debox_version
from debox.storage import projects, scopes, temp, wheels
from debox.storage import uv as uvmod
from debox.storage.catalog import StorageCatalog
from debox.storage.envdef import (
    PYPROJECT,
    PYTHON,
    RUNTIME_TOML,
    Feature,
    RuntimeDef,
    check_packages,
    checkout,
    feature_text,
    features_of,
    invalid,
    merge_packages,
    package_name,
    plugin_hashes,
    pyproject_text,
    pytest_pin,
    read_runtime_toml,
    requirements,
    short,
    split_feature,
    venv_python,
    write_runtime_toml,
)
from debox.storage.fsutil import remove_tree, replace_file
from debox.storage.scopes import ENV_OWNER, STORE_NAME
from debox.storage.uv import Uv, UvResult, UvRunner

UV_LOCK = "uv.lock"
CHECK_TIMEOUT = 300  # seconds the worker's self-test may take


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@contextmanager
def restoring(path: Path) -> Iterator[None]:
    """Put `path` back as it was (or remove it) when the block fails."""
    before = path.read_bytes() if path.is_file() else None
    try:
        yield
    except BaseException:
        if before is None:
            path.unlink(missing_ok=True)
        else:
            replace_file(path, before)
        raise


# -- the operations -------------------------------------------------------------------------


class EnvOps:
    """The env_* operations for one call. `warnings` collects what the caller reports."""

    def __init__(
        self,
        cat: StorageCatalog,
        tenant: TenantContext,
        files: Path,
        runner: Callable[[], UvRunner],
        dispatch: Callable[..., Any],
    ) -> None:
        self.cat, self.tenant, self.files = cat, tenant, files
        self.runner, self.dispatch = runner, dispatch
        self.warnings: list[Issue] = []

    # -- scopes ---------------------------------------------------------------------------

    def runtime(self, scope: str) -> Path:
        """The runtime's folder, refused for any other kind of scope."""
        row = scopes.get(self.cat, scope)
        if row["kind"] != "runtime":
            raise _not_a_runtime(f"{scope} is a {row['kind']}, not a runtime")
        path, _ = scopes.gate(
            self.cat, self.tenant, self.files, scope, "", ENV_OWNER, env_write=True
        )
        return path

    def store(self, name: str = STORE_NAME) -> Path:
        row = self.cat.one("SELECT kind FROM scopes WHERE name = ?", (name,))
        if row is None and name == STORE_NAME:
            raise DeboxError(
                ErrorCategory.NOT_FOUND,
                "STORE_NOT_FOUND",
                f"the package store {STORE_NAME} does not exist",
                "The runtimes module makes it with the first runtime: debox runtimes create NAME",
            )
        kind = scopes.get(self.cat, name)["kind"]
        if kind != "store":
            raise _not_a_runtime(f"{name} is a {kind}, not the package store {STORE_NAME}")
        path, _ = scopes.gate(
            self.cat, self.tenant, self.files, name, "", ENV_OWNER, env_write=True
        )
        return path

    def uv(self, store: Path) -> Uv:
        """uv with a clean environment (`ENV_ALLOW`, no `DEBOX_*`, TEMP in the tenant's
        temp folder) and the store's own cache, so no tenant installs from another's."""
        scratch = self.tenant.temp / "envs"
        scratch.mkdir(parents=True, exist_ok=True)
        env = {**projects.base_env(scratch), "UV_CACHE_DIR": str(store / ".uv-cache")}
        return Uv(self.runner(), store / "wheels", env)

    def fetch_child(self, scope: str | None, d: RuntimeDef) -> dict[str, Any]:
        """env_fetch for `d`, as a child run of this one."""
        got = self.dispatch(
            "storage.env_fetch",
            store=STORE_NAME,
            features=list(d.features),
            packages=list(d.packages),
            runtime=scope,
        )
        return dict(got.report)

    # -- env_fetch ------------------------------------------------------------------------

    def fetch(
        self, store_name: str, features: Sequence[str], packages: Sequence[str], runtime: str | None
    ) -> dict[str, Any]:
        store = self.store(store_name)
        if runtime is not None:
            self.runtime(runtime)
        ck = checkout()
        feats = features_of(ck, features)
        pkgs = check_packages(packages)
        uv = self.uv(store)
        dists = [wheels.Dist("debox", (), ck)]
        dists += [wheels.Dist(f.dist, f.lock_extras, f.path) for f in feats.values()]
        texts = [f.text for f in feats.values()]
        (store / "wheels").mkdir(exist_ok=True)
        (store / ".staging").mkdir(exist_ok=True)
        with wheels.store_lock(store):
            for left in (store / ".staging").iterdir():  # a fetch that died: nobody else runs
                remove_tree(left)
            scratch = store / ".staging" / new_id()
            scratch.mkdir()
            try:
                got = wheels.Fetch(uv, ck, store, dists, texts, pkgs, scratch).run(runtime)
            finally:
                remove_tree(scratch)
        return {"store": store_name, "runtime": runtime, **got}

    # -- env_add / env_remove -------------------------------------------------------------

    def add(
        self, scope: str, features: Sequence[str], packages: Sequence[str], expires: int | None
    ) -> dict[str, Any]:
        root, store, ck = self.runtime(scope), self.store(), checkout()
        old = read_runtime_toml(root / RUNTIME_TOML)
        have = features_of(ck, old.features)
        feats = features_of(ck, [*old.features, *features])
        pkgs = merge_packages(old.packages, check_packages(packages))
        changed = [f for p, f in feats.items() if have.get(p) != f]
        new_pkgs = [s for s in pkgs if s not in old.packages]
        d = replace(
            old,
            features=tuple(f.text for f in feats.values()),
            packages=pkgs,
            expires_after_days=old.expires_after_days if expires is None else expires,
        )
        report: dict[str, Any] = {
            "scope": scope,
            "features": list(d.features),
            "packages": list(d.packages),
            "added": [f.text for f in changed] + new_pkgs,
            "fetched": 0,
        }
        if not report["added"] and old.built_at is not None:
            if d != old:
                write_runtime_toml(root / RUNTIME_TOML, d)
            return {**report, "note": "nothing to add: the runtime has these already"}
        if not report["added"]:  # never built: build it as it is
            report["fetched"] = self.rebuild(scope, root, store, d, reset=False)
            return report
        uv = self.uv(store)
        fetched = self.fetch_child(scope, d)
        with restoring(root / PYPROJECT):
            text = pyproject_text(
                scope, ck, requirements(have, old.packages), feats.values(), fetched["pins"]
            )
            replace_file(root / PYPROJECT, text.encode("utf-8"))
            res = uv.install(["add", "--raw", *(f.requirement for f in changed), *new_pkgs], root)
            if res.code != 0:
                raise _failed(res, "add", d, scope, uv)
        self.built(scope, root, store, d, feats, reset=False)
        return {**report, "fetched": fetched.get("fetched", 0)}

    def remove(
        self, scope: str, features: Sequence[str], packages: Sequence[str]
    ) -> dict[str, Any]:
        root, store = self.runtime(scope), self.store()
        old = read_runtime_toml(root / RUNTIME_TOML)
        if not features and not packages:
            raise invalid(
                "nothing to remove", "Name features (echo, db[oracle]) or packages (requests)."
            )
        have = dict(split_feature(t) for t in old.features)
        kept = {p: set(x) for p, x in have.items()}
        whole: list[str] = []
        removed: list[str] = []
        for text in features:
            plugin, extras = split_feature(text)
            if plugin not in kept or not extras <= kept[plugin]:
                raise _not_in(scope, old, feature_text(plugin, extras))
            if extras and extras != kept[plugin]:
                kept[plugin] -= extras
            else:
                del kept[plugin]
                whole.append(f"debox-{plugin}")  # the plugins' naming rule (plugins/README)
            removed.append(feature_text(plugin, extras))
        names = [package_name(s) for s in packages]
        for spec, name in zip(packages, names, strict=True):
            if name not in {package_name(s) for s in old.packages}:
                raise _not_in(scope, old, spec)
            removed.append(spec)
        d = replace(
            old,
            features=tuple(feature_text(p, x) for p, x in sorted(kept.items())),
            packages=tuple(s for s in old.packages if package_name(s) not in names),
        )
        if any(p in kept and kept[p] != set(x) for p, x in have.items()):
            self.rebuild(scope, root, store, d, reset=False)  # fewer extras: write and sync
        else:
            uv = self.uv(store)
            with restoring(root / PYPROJECT):
                res = uv.install(["remove", *whole, *names], root)
                if res.code != 0:
                    raise _failed(res, "remove", d, scope, uv)
            self.built(scope, root, store, d, features_of(checkout(), d.features), reset=False)
        return {
            "scope": scope,
            "features": list(d.features),
            "packages": list(d.packages),
            "removed": removed,
        }

    # -- env_sync / env_reset -------------------------------------------------------------

    def sync(self, scope: str) -> dict[str, Any]:
        root, store = self.runtime(scope), self.store()
        d = read_runtime_toml(root / RUNTIME_TOML)
        fetched = self.rebuild(scope, root, store, d, reset=False)
        return {"scope": scope, "features": list(d.features), "fetched": fetched}

    def reset(self, scope: str, dry_run: bool) -> dict[str, Any]:
        root, store = self.runtime(scope), self.store()
        d = read_runtime_toml(root / RUNTIME_TOML)
        doomed = sorted(p.name for p in root.iterdir() if p.name != RUNTIME_TOML)
        report = {"scope": scope, "features": list(d.features), "packages": list(d.packages)}
        if dry_run:
            return {**report, "dry_run": True, "would_delete": doomed}
        features_of(checkout(), d.features)  # a broken definition fails before the delete
        self.uv(store)  # and so does a missing uv
        for name in doomed:
            _delete(root / name, scope)
        fetched = self.rebuild(scope, root, store, d, reset=True)
        return {**report, "dry_run": False, "deleted": doomed, "fetched": fetched}

    def rebuild(self, scope: str, root: Path, store: Path, d: RuntimeDef, *, reset: bool) -> int:
        """Write the project from `d` and sync it offline. Returns the wheels fetched."""
        ck = checkout()
        feats = features_of(ck, d.features)
        uv = self.uv(store)
        fetched = self.fetch_child(scope, d)
        with restoring(root / PYPROJECT):
            text = pyproject_text(
                scope, ck, requirements(feats, d.packages), feats.values(), fetched["pins"]
            )
            replace_file(root / PYPROJECT, text.encode("utf-8"))
            res = uv.install(["sync"], root)
            if res.code != 0:
                raise _failed(res, "sync", d, scope, uv)
        self.built(scope, root, store, d, feats, reset=reset)
        return int(fetched.get("fetched", 0))

    def built(
        self,
        scope: str,
        root: Path,
        store: Path,
        d: RuntimeDef,
        feats: Mapping[str, Feature],
        *,
        reset: bool,
    ) -> None:
        """After a successful install: the definition, then the store's users."""
        write_runtime_toml(
            root / RUNTIME_TOML,
            replace(
                d,
                built_at=_now() if reset or d.built_at is None else d.built_at,
                python=PYTHON,
                source=str(checkout()),
                plugin_hashes=plugin_hashes(feats),
            ),
        )
        self.refresh_users(store, scope, root / UV_LOCK)

    def refresh_users(self, store: Path, scope: str, lock: Path) -> None:
        """store.toml's users from the runtime's lock: it uses the wheels its lock installs,
        and the build backend's (an editable install builds with them)."""
        names = wheels.lock_wheels(lock)
        if names is None:
            self.warnings.append(
                Issue(
                    "STORE_USERS_STALE",
                    f"{scope}'s uv.lock can't be read, so store.toml keeps the wheels it used",
                    f"Rebuild the runtime: debox runtimes reset {short(scope)}",
                )
            )
            return
        path = store / wheels.STORE_TOML
        with wheels.store_lock(store):
            records = wheels.read_store(path)
            updated = {
                n: replace(w, users=_users(w.users, scope, n in names or w.build))
                for n, w in records.items()
            }
            if updated != records:
                replace_file(path, wheels.store_text(updated).encode("utf-8"))

    # -- env_check / env_test -------------------------------------------------------------

    def check(self, scope: str) -> dict[str, Any]:
        root = self.runtime(scope)
        py = self.python(root, scope)
        d = read_runtime_toml(root / RUNTIME_TOML)
        scratch = self.tenant.temp / "envs"
        scratch.mkdir(parents=True, exist_ok=True)
        env = projects.base_env(scratch)
        try:
            done = subprocess.run(
                [str(py), "-m", "debox.worker", "--self-test"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=CHECK_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise _no_answer(scope, type(exc).__name__, getattr(exc, "stderr", None), env) from None
        try:
            got = json.loads(done.stdout.decode("utf-8", errors="replace"))
        except ValueError:
            got = None
        if not isinstance(got, dict):
            raise _no_answer(scope, f"exit {done.returncode}", done.stderr, env)
        stale = _stale(got, d, checkout())
        failed = dict(got.get("failed") or {})
        if stale:
            self.warnings.append(_stale_issue(scope, stale))
        if failed:
            self.warnings.append(
                Issue(
                    "IMPORT_FAILED",
                    f"in runtime {short(scope)}, {', '.join(sorted(failed))} failed to import",
                    f"Rebuild it: debox runtimes reset {short(scope)}; if that does not help, "
                    f"run the plugin's tests there: debox runtimes test {short(scope)} PLUGIN",
                )
            )
        return {
            "scope": scope,
            "ok": not stale and not failed and done.returncode == 0,
            "python": got.get("python"),
            "debox": got.get("debox"),
            "packages": got.get("packages") or {},
            "failed": failed,
            "stale": stale,
        }

    def test(self, scope: str, plugin: str) -> dict[str, Any]:
        root, store = self.runtime(scope), self.store()
        d = read_runtime_toml(root / RUNTIME_TOML)
        if plugin not in {split_feature(t)[0] for t in d.features}:
            raise DeboxError(
                ErrorCategory.NOT_FOUND,
                "PLUGIN_NOT_INSTALLED",
                f"the {plugin} plugin is not installed in runtime {short(scope)}",
                f"Install it first: debox runtimes install {short(scope)} {plugin}",
            )
        if d.built_at is None or not (root / ".venv").is_dir():
            raise _not_built(scope)
        ck = checkout()
        tests = ck / "plugins" / plugin / "tests"
        if not tests.is_dir():
            raise DeboxError(
                ErrorCategory.NOT_FOUND,
                "NO_TESTS",
                f"the {plugin} plugin has no tests folder ({tests})",
                "A plugin's tests live in plugins/<name>/tests (plugins/README.md).",
            )
        pin = pytest_pin(ck)
        uv = self.uv(store)
        # pytest runs from an overlay (uv run --with), so the runtime itself stays as it is
        self.fetch_child(None, RuntimeDef(packages=(pin,)))
        res = uv.run(
            ["run", *uv.offline, "--no-python-downloads", "--project", str(root), "--no-sync"]
            + ["--with", pin, "python", "-m", "pytest", "-m", "not integration"]
            + ["-p", "no:cacheprovider", str(tests)],
            ck,  # the checkout's pytest settings and conftest.py, as in CI
        )
        if res.code != 0 and re.search(r"(?m)^error:", res.stderr_tail):
            raise uvmod.failure(res, what="run", features=[plugin], runtime=scope, env=uv.env)
        if res.code != 0:
            raise DeboxError(
                ErrorCategory.EXTERNAL,
                "TESTS_FAILED",
                f"the {plugin} plugin's tests failed in runtime {short(scope)} "
                f"(pytest exit {res.code})",
                "Their output is above. Compare with main's environment: uv run pytest -m "
                f'"not integration" plugins/{plugin}/tests',
            )
        return {"scope": scope, "plugin": plugin, "exit_code": 0, "passed": True}

    # -- env_spawn ------------------------------------------------------------------------

    def spawn(
        self, scope: str, argv: Sequence[str], temp_scope: str, session: str
    ) -> tuple[dict[str, Any], subprocess.Popen]:
        """Start the runtime's Python with `argv`, stdin and stdout as pipes, in the call's
        temp scope (TEMP, TMP and TMPDIR point at it) with a clean environment."""
        root = self.runtime(scope)
        row = scopes.get(self.cat, temp_scope)
        temp.check_use(
            row,
            ENV_OWNER,
            session,
            "env_spawn runs a call in the temp scope made for it with storage.temp_create.",
        )
        folder = scopes.temp_root(self.tenant) / row["name"]
        py = self.python(root, scope)
        try:
            proc = subprocess.Popen(
                [str(py), *argv],
                cwd=folder,
                env=projects.base_env(folder),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        except OSError as exc:
            if getattr(exc, "winerror", None) == 206 or exc.errno == errno.ENAMETOOLONG:
                raise DeboxError(
                    ErrorCategory.RESOURCE,
                    "PATH_TOO_LONG",
                    f"runtime {short(scope)}'s Python can't start: its path is too long",
                    uvmod.LONG_HINT,
                ) from None
            raise DeboxError(
                ErrorCategory.RESOURCE,
                "SPAWN_FAILED",
                f"runtime {short(scope)}'s Python can't start ({type(exc).__name__})",
                f"Rebuild the runtime: debox runtimes reset {short(scope)}",
            ) from None
        return {"scope": scope, "temp": row["name"], "pid": proc.pid}, proc

    def python(self, root: Path, scope: str) -> Path:
        py = venv_python(root)
        if not py.is_file():
            raise _not_built(scope)
        return py


# -- small helpers --------------------------------------------------------------------------


def _users(users: Sequence[str], scope: str, uses: bool) -> tuple[str, ...]:
    return tuple(sorted({*users, scope} if uses else set(users) - {scope}))


def _delete(path: Path, scope: str) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            remove_tree(path, strict=True)
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        raise scopes.busy_error(exc, path.name) or DeboxError(
            ErrorCategory.RESOURCE,
            "RESET_FAILED",
            f"{path.name} in runtime {short(scope)} could not be deleted ({type(exc).__name__})",
            "Close what uses the runtime (a session, a notebook kernel), then run: debox "
            f"runtimes reset {short(scope)}",
        ) from None


def _failed(res: UvResult, what: str, d: RuntimeDef, scope: str, uv: Uv) -> DeboxError:
    return uvmod.failure(
        res, what=what, features=d.features, packages=d.packages, runtime=scope, env=uv.env
    )


def _stale(got: Mapping[str, Any], d: RuntimeDef, ck: Path) -> dict[str, dict[str, Any]]:
    """What differs between the runtime and main: debox's version, each plugin's version,
    and the checkout it was built from."""
    stale: dict[str, dict[str, Any]] = {}
    if got.get("debox") != (main := debox_version()):
        stale["debox"] = {"runtime": got.get("debox"), "main": main}
    for name, version in (got.get("packages") or {}).items():
        if not name.startswith("debox-"):
            continue
        try:
            mine = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
        if mine != version:
            stale[name] = {"runtime": version, "main": mine}
    if d.source and d.source != str(ck):
        stale["source"] = {"runtime": d.source, "main": str(ck)}
    return stale


def _stale_issue(scope: str, stale: Mapping[str, Mapping[str, Any]]) -> Issue:
    said = ", ".join(f"{k} {v['runtime']} (main: {v['main']})" for k, v in sorted(stale.items()))
    return Issue(
        "RUNTIME_STALE",
        f"runtime {short(scope)} does not match main: {said}",
        f"Rebuild it: debox runtimes reset {short(scope)}",
    )


def _not_a_runtime(message: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "NOT_A_RUNTIME",
        message,
        "Environment operations change runtimes (runtimes/NAME) and fetch into the package "
        f"store ({STORE_NAME}); make a runtime with: debox runtimes create NAME. A project "
        "has its own environment: debox storage run PROJECT",
    )


def _no_answer(scope: str, what: str, stderr: bytes | None, env: Mapping[str, str]) -> DeboxError:
    why = uvmod.reason(uvmod.redact((stderr or b"").decode("utf-8", "replace"), env))
    return DeboxError(
        ErrorCategory.EXTERNAL,
        "SELF_TEST_FAILED",
        f"the self-test in runtime {short(scope)} gave no answer ({what})"
        + (f": {why}" if why else ""),
        f"Rebuild the runtime: debox runtimes reset {short(scope)}",
    )


def _not_built(scope: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "RUNTIME_NOT_BUILT",
        f"runtime {short(scope)} has no environment yet",
        f"Build it: debox runtimes reset {short(scope)}",
    )


def _not_in(scope: str, d: RuntimeDef, what: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "NOT_IN_RUNTIME",
        f"{what} is not installed in runtime {short(scope)}",
        f"It has features: {', '.join(d.features) or 'none'}; packages: "
        f"{', '.join(d.packages) or 'none'}.",
    )


def not_for(operation: str, caller: str | None) -> DeboxError:
    """The refusal for any caller but the runtimes module."""
    who = f"the {caller} module" if caller else "a direct call"
    return DeboxError(
        ErrorCategory.PERMISSION,
        "SCOPE_OWNED",
        f"{operation} belongs to the {ENV_OWNER} module; {who} can't run it",
        "Change runtimes with debox runtimes (debox runtimes --help); a plugin's call gets "
        "its runtime from the executor.",
    )
