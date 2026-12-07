"""Runtime environments (the runtimes spec, "Environment operations"): the work of storage's
env_* operations. The handlers check the caller, then hand over to `EnvOps`. A runtime's
definition (`runtime.toml`, its features, the generated `pyproject.toml`) is
`debox.storage.envdef`; uv runs through a `UvRunner` (`debox.storage.uv`); the package store
and its fetch are `debox.storage.wheels`.

Every install is offline from the store (`--offline --no-index --find-links <store>/wheels`),
with the store's own uv cache and no uv config file (`Uv.run`); only `env_fetch` downloads."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from debox.contracts import Issue
from debox.core.checkout import checkout, feature_text, split_feature
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.paths import path_too_long
from debox.core.tenant import TenantContext
from debox.runtime.planner import debox_version
from debox.storage import procs, projects, scopes, temp, wheels
from debox.storage import uv as uvmod
from debox.storage.catalog import StorageCatalog
from debox.storage.envdef import (
    PYPROJECT,
    PYTHON,
    RUNTIME_TOML,
    Feature,
    RuntimeDef,
    check_packages,
    drift,
    features_of,
    invalid,
    merge_packages,
    package_name,
    pinned,
    pinned_names,
    plugin_hashes,
    pyproject_text,
    pytest_pin,
    read_runtime_toml,
    requirements,
    short,
    venv_python,
    write_runtime_toml,
)
from debox.storage.fsutil import remove_tree, replace_file
from debox.storage.scopes import ENV_OWNER, STORE_NAME
from debox.storage.uv import Uv, UvResult, UvRunner

UV_LOCK = "uv.lock"
CHECK_TIMEOUT = 300  # seconds the worker's self-test may take
# The runtime's Python runs isolated: no current folder, script folder, PYTHON* variable or
# user site on its path, so a module dropped in a temp scope can't shadow the venv's.
ISOLATED = "-I"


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

    def fetch_child(
        self, scope: str | None, d: RuntimeDef, *, refresh: bool = False
    ) -> dict[str, Any]:
        """env_fetch for `d`, as a child run of this one (storage may call it for its own
        operations; nobody else but the runtimes module may)."""
        got = self.dispatch(
            "storage.env_fetch",
            store=STORE_NAME,
            features=list(d.features),
            packages=list(d.packages),
            runtime=scope,
            refresh=refresh,
        )
        return dict(got.report)

    # -- env_fetch ------------------------------------------------------------------------

    def fetch(
        self,
        store_name: str,
        features: Sequence[str],
        packages: Sequence[str],
        runtime: str | None,
        refresh: bool = False,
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
                fetch = wheels.Fetch(uv, ck, store, dists, texts, pkgs, scratch)
                got = fetch.run(runtime, refresh=refresh)
            finally:
                remove_tree(scratch)
        return {"store": store_name, "runtime": runtime, "refresh": refresh, **got}

    # -- env_add / env_remove -------------------------------------------------------------

    def add(
        self, scope: str, features: Sequence[str], packages: Sequence[str], expires: int | None
    ) -> dict[str, Any]:
        if expires is not None and expires < 0:
            raise invalid(
                f"expires_after_days must be a whole number of days, 0 or more (not {expires})",
                "Give 1 or more: the runtime expires that many days after its last build; 0 "
                "clears it (no expiry). Leave it out to keep the runtime's expiry (none by "
                "default).",
            )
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
            # None keeps the expiry; 0 clears it
            expires_after_days=old.expires_after_days if expires is None else expires or None,
        )
        report: dict[str, Any] = {
            "scope": scope,
            "features": list(d.features),
            "packages": list(d.packages),
            "added": [f.text for f in changed] + new_pkgs,
            "fetched": 0,
        }
        if not report["added"] and old.built_at is not None and venv_python(root).is_file():
            if d != old:
                write_runtime_toml(root / RUNTIME_TOML, d)
            return {**report, "note": "nothing to add: the runtime has these already"}
        if not report["added"]:  # never built, or its venv is gone: build it as it is
            report["fetched"] = self.rebuild(scope, root, store, d)
            return report
        uv = self.uv(store)
        # a new package without an exact version may have a newer release than the store's
        fetched = self.fetch_child(scope, d, refresh=not all(map(pinned, new_pkgs)))
        with restoring(root / PYPROJECT):
            text = pyproject_text(
                scope, ck, requirements(have, old.packages), feats.values(), fetched["pins"]
            )
            replace_file(root / PYPROJECT, text.encode("utf-8"))
            res = uv.install(["add", "--raw", *(f.requirement for f in changed), *new_pkgs], root)
            if res.code != 0:
                raise _failed(res, "add", d, scope, uv)
        self.built(scope, root, store, d, feats, reset=False, build=fetched["build_wheels"])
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
        ck = checkout()
        fewer = any(p in kept and kept[p] != set(x) for p, x in have.items())
        if fewer or drift(d, ck):
            # fewer extras, or a project uv remove would keep from another checkout (its
            # paths and pins): write the project from runtime.toml and sync
            self.rebuild(scope, root, store, d)
        else:
            uv = self.uv(store)
            with restoring(root / PYPROJECT):
                res = uv.install(["remove", *whole, *names], root)
                if res.code != 0:
                    raise _failed(res, "remove", d, scope, uv)
            feats = features_of(ck, d.features)
            self.built(scope, root, store, d, feats, reset=False, build=None)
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
        fetched = self.rebuild(scope, root, store, d)
        return {"scope": scope, "features": list(d.features), "fetched": fetched}

    def reset(self, scope: str, dry_run: bool) -> dict[str, Any]:
        root, store = self.runtime(scope), self.store()
        d = read_runtime_toml(root / RUNTIME_TOML)
        doomed = sorted(p.name for p in root.iterdir() if p.name != RUNTIME_TOML)
        report = {"scope": scope, "features": list(d.features), "packages": list(d.packages)}
        if dry_run:
            return {**report, "dry_run": True, "would_delete": doomed}
        # a broken definition, a missing uv or a failed fetch stops it before the delete
        features_of(checkout(), d.features)
        check_packages(d.packages)
        self.uv(store)
        fetched = self.fetch_child(scope, d, refresh=True)  # a rebuild takes newer releases
        for name in doomed:
            _delete(root / name, scope)
        self.sync_project(scope, root, store, d, fetched, reset=True)
        return {**report, "dry_run": False, "deleted": doomed, "fetched": fetched["fetched"]}

    def rebuild(self, scope: str, root: Path, store: Path, d: RuntimeDef) -> int:
        """Fetch what `d` needs, then write the project and sync it. Returns the wheels
        fetched."""
        fetched = self.fetch_child(scope, d)
        self.sync_project(scope, root, store, d, fetched, reset=False)
        return int(fetched["fetched"])

    def sync_project(
        self,
        scope: str,
        root: Path,
        store: Path,
        d: RuntimeDef,
        fetched: Mapping[str, Any],
        *,
        reset: bool,
    ) -> None:
        """Write the project from `d` with the fetch's pins and sync it offline."""
        ck = checkout()
        feats = features_of(ck, d.features)
        uv = self.uv(store)
        with restoring(root / PYPROJECT):
            text = pyproject_text(
                scope, ck, requirements(feats, d.packages), feats.values(), fetched["pins"]
            )
            replace_file(root / PYPROJECT, text.encode("utf-8"))
            res = uv.install(["sync"], root)
            if res.code != 0:
                raise _failed(res, "sync", d, scope, uv)
        self.built(scope, root, store, d, feats, reset=reset, build=fetched["build_wheels"])

    def built(
        self,
        scope: str,
        root: Path,
        store: Path,
        d: RuntimeDef,
        feats: Mapping[str, Feature],
        *,
        reset: bool,
        build: Collection[str] | None,
    ) -> None:
        """After a successful install: the definition, then the store's users. `build`
        is the build backend's wheels the fetch for it needed (None: there was none)."""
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
        self.refresh_users(store, scope, root / UV_LOCK, build)

    def refresh_users(
        self, store: Path, scope: str, lock: Path, build: Collection[str] | None
    ) -> None:
        """store.toml's users from the runtime's lock: it uses the wheels its lock installs,
        and the build backend's wheels its last fetch needed (an editable install builds
        with them). Without a fetch (`build` None) it keeps the build wheels it had."""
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

        def builds(n: str, w: wheels.StoreWheel) -> bool:
            return n in build if build is not None else w.build and scope in w.users

        try:
            with wheels.store_lock(store):
                records = wheels.read_store(path)
                updated = {
                    n: replace(w, users=_users(w.users, scope, n in names or builds(n, w)))
                    for n, w in records.items()
                }
                if updated != records:
                    replace_file(path, wheels.store_text(updated).encode("utf-8"))
        except DeboxError as exc:
            if exc.code != "STORE_BUSY":
                raise
            # the runtime is installed; its fetch listed it as a user of what it needed
            self.warnings.append(
                Issue(
                    "STORE_USERS_STALE",
                    f"runtime {short(scope)} is installed, but store.toml could not be updated "
                    "with the wheels it uses: another debox process holds the package store",
                    "Nothing to fix now: the next install, uninstall or reset of runtime "
                    f"{short(scope)} records them.",
                )
            )

    # -- env_status / env_check / env_test --------------------------------------------------

    def status(self, scope: str) -> dict[str, Any]:
        """What the runtime is, read from its files only (no process starts): its
        definition, what makes it stale, what its lock installs, and the packages added by
        hand that the workspace lock does not pin."""
        root = self.runtime(scope)
        d = read_runtime_toml(root / RUNTIME_TOML)
        built = venv_python(root).is_file()
        installed = wheels.lock_versions(root / UV_LOCK)
        if installed is None:
            installed = {}
            if built or (root / UV_LOCK).exists():
                self.warnings.append(_unreadable(scope, UV_LOCK, "its installed versions"))
        pins = pinned_names(root / PYPROJECT)
        if pins is None:
            pins = set()  # every package added by hand counts as not pinned
            self.warnings.append(_unreadable(scope, PYPROJECT, "which packages the lock pins"))
        return {
            "scope": scope,
            "built": built,
            "features": list(d.features),
            "packages": list(d.packages),
            "expires_after_days": d.expires_after_days,
            "built_at": d.built_at,
            "python": d.python,
            "source": d.source,
            "stale": drift(d, checkout()),
            "installed": installed,
            "not_pinned": [s for s in d.packages if package_name(s) not in pins],
        }

    def check(self, scope: str) -> dict[str, Any]:
        root = self.runtime(scope)
        py = self.python(root, scope)
        d = read_runtime_toml(root / RUNTIME_TOML)
        scratch = self.tenant.temp / "envs"
        scratch.mkdir(parents=True, exist_ok=True)
        env = projects.base_env(scratch)
        try:
            done = subprocess.run(
                [str(py), ISOLATED, "-m", "debox.worker", "--self-test"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=CHECK_TIMEOUT,
                check=False,
            )
        except OSError as exc:
            too_long = _too_long(scope, exc)
            raise too_long or _no_answer(scope, type(exc).__name__, None, env) from None
        except subprocess.TimeoutExpired as exc:
            raise _no_answer(scope, type(exc).__name__, exc.stderr, env) from None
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
        if stale := drift(d, ck):
            raise DeboxError(
                ErrorCategory.CONFLICT,
                "RUNTIME_STALE",
                f"runtime {short(scope)} does not match main: {_said(stale)}",
                f"Rebuild it first, then run the tests again: debox runtimes reset {short(scope)}",
            )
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
        try:
            self.fetch_child(None, RuntimeDef(packages=(pin,)))
        except DeboxError as exc:
            raise _without_pytest(exc, scope, plugin, pin) from None
        res = uv.run(
            ["run", *uv.offline, "--no-python-downloads", "--project", str(root), "--no-sync"]
            + ["--with", pin, "python", "-m", "pytest", "-m", "not integration"]
            + ["-p", "no:cacheprovider", str(tests)],
            ck,  # the checkout's pytest settings and conftest.py, as in CI
        )
        if res.code != 0 and re.search(r"(?m)^error:", res.stderr_tail):
            failed = uvmod.failure(res, what="run", features=[plugin], runtime=scope, env=uv.env)
            raise _without_pytest(failed, scope, plugin, pin)
        if res.code != 0:
            raise self.tests_failed(scope, plugin, res, uv.env)
        return {"scope": scope, "plugin": plugin, "exit_code": 0, "passed": True}

    def tests_failed(
        self, scope: str, plugin: str, res: UvResult, env: Mapping[str, str]
    ) -> DeboxError:
        """TESTS_FAILED, saying where pytest's output is: above, when a terminal showed
        it; else its end (redacted) is kept in the tenant's temp folder."""
        message = f"the {plugin} plugin's tests failed in runtime {short(scope)} "
        message += f"(pytest exit {res.code})"
        compare = (
            f'Compare with main\'s environment: uv run pytest -m "not integration" '
            f"plugins/{plugin}/tests"
        )
        if res.stdout_tail is None:
            where = "Their output is above."
        else:
            text = uvmod.redact(res.stdout_tail, env)
            log = self.tenant.temp / "envs" / f"test-{short(scope)}-{plugin}.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            replace_file(log, text.encode("utf-8"))
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if lines:  # pytest's last line: how many failed
                message += f": {lines[-1][: uvmod.REASON]}"
            where = f"The end of their output is in {log}."
        return DeboxError(ErrorCategory.EXTERNAL, "TESTS_FAILED", message, f"{where} {compare}")

    # -- env_gc_store ---------------------------------------------------------------------

    def gc_store(self, dry_run: bool, gone: Sequence[str]) -> dict[str, Any]:
        """Delete the package store's wheels no runtime uses: none of their users is a runtime
        that exists, or store.toml does not record them (a fetch that died between moving
        them in and recording them). A dry run may count the runtimes in `gone` as removed
        already, to say what removing them frees. A wheel that can't be deleted keeps its
        record, with a warning."""
        if gone and not dry_run:
            raise invalid(
                "gone is only for a dry run: a gc deletes only what no runtime that exists uses",
                "Remove those runtimes first (debox runtimes remove NAME); with --dry-run, gone "
                "says what removing them would free.",
            )
        store = self.store()
        live = {r["name"] for r in self.cat.rows("SELECT name FROM scopes WHERE kind = 'runtime'")}
        if dry_run:
            _, unused = _unused(store, live - set(gone))
            return _gc_report(unused, dry_run=True)
        with wheels.store_lock(store):
            records, unused = _unused(store, live)
            removed = []
            for item in unused:
                try:
                    (store / "wheels" / item["wheel"]).unlink(missing_ok=True)
                except OSError as exc:  # Windows: a uv or pip run has it open
                    self.warnings.append(_wheel_left(item["wheel"], exc))
                    continue
                removed.append(item)
            gone_now = {i["wheel"] for i in removed}
            kept = {n: w for n, w in records.items() if n not in gone_now}
            if kept != records:
                replace_file(store / wheels.STORE_TOML, wheels.store_text(kept).encode("utf-8"))
        return _gc_report(removed, dry_run=False)

    # -- env_spawn ------------------------------------------------------------------------

    def spawn(
        self, scope: str, argv: Sequence[str], temp_scope: str, session: str
    ) -> tuple[dict[str, Any], procs.RuntimeProcess]:
        """Start the runtime's Python, isolated (`-I`: no module from the temp folder or
        the user's site shadows the venv's), with `argv`, stdin, stdout and stderr as pipes,
        in the call's temp scope (TEMP, TMP and TMPDIR point at it) with a clean environment.
        Its `kill()` ends it and every process it started (`procs`)."""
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
            env = projects.base_env(folder)
            proc = procs.start([str(py), ISOLATED, *argv], cwd=folder, env=env)
        except OSError as exc:
            raise _not_started(scope, row["name"], folder, exc) from None
        return {"scope": scope, "temp": row["name"], "pid": proc.pid}, proc

    def python(self, root: Path, scope: str) -> Path:
        py = venv_python(root)
        if not py.is_file():
            raise _not_built(scope)
        return py


# -- a runtime trashed, and the store's gc --------------------------------------------------

UNUSED = "no runtime uses it"
UNRECORDED = "not in store.toml"


def forget(
    cat: StorageCatalog, tenant: TenantContext, files: Path, gone: Sequence[str], *, dry_run: bool
) -> tuple[dict[str, Any], list[Issue]]:
    """What trashing runtime scopes `gone` also drops (storage.trash, for its owner): their
    place among store.toml's users, and the logs env_test kept for them in `temp/envs/`.
    Runs after the scopes went to the trash (a dry run: instead), so what fails here is a
    warning: the runtime is gone either way. Returns how many wheels named them as a user,
    and the logs' names."""
    warnings: list[Issue] = []
    named = 0
    if cat.one("SELECT 1 FROM scopes WHERE name = ? AND kind = 'store'", (STORE_NAME,)):
        try:
            named = _drop_users(scopes.folder(files, STORE_NAME), set(gone), dry_run)
        except DeboxError as exc:
            warnings.append(_users_left(gone, exc))
    logs = _test_logs(cat, tenant, gone)
    cleared = []
    for log in logs:
        try:
            if not dry_run:
                log.unlink(missing_ok=True)
            cleared.append(log.name)
        except OSError as exc:  # Windows: open in an editor
            warnings.append(
                Issue(
                    "TEST_LOG_LEFT",
                    f"{log} could not be deleted ({type(exc).__name__})",
                    "Close the program that has it open, then delete it by hand; nothing "
                    "else reads it.",
                )
            )
    return {"store_wheels": named, "test_logs": cleared}, warnings


def _drop_users(store: Path, gone: set[str], dry_run: bool) -> int:
    """How many store.toml wheels name a runtime in `gone` as a user; they stop naming it
    (under the store's lock) unless this is a dry run."""
    path = store / wheels.STORE_TOML
    if dry_run:
        return sum(1 for w in wheels.read_store(path).values() if gone & set(w.users))
    with wheels.store_lock(store):
        records = wheels.read_store(path)
        updated = {
            n: replace(w, users=tuple(sorted(set(w.users) - gone))) for n, w in records.items()
        }
        if updated != records:
            replace_file(path, wheels.store_text(updated).encode("utf-8"))
    return sum(1 for n in records if records[n] != updated[n])


def _users_left(gone: Sequence[str], exc: DeboxError) -> Issue:
    names = ", ".join(short(s) for s in gone)
    busy = exc.code == "STORE_BUSY"
    return Issue(
        "STORE_USERS_STALE",
        f"runtime {names} is in the trash, but store.toml still names it as a user of its "
        + ("wheels: another debox process holds the package store" if busy else exc.message),
        "Nothing to fix now: debox runtimes gc counts only the runtimes that exist, so it "
        "still deletes the wheels no other runtime uses."
        + ("" if busy else f" To fix store.toml: {exc.hint}"),
    )


def _test_logs(cat: StorageCatalog, tenant: TenantContext, gone: Sequence[str]) -> list[Path]:
    """The env_test logs of the runtimes in `gone`: `test-<runtime>-<plugin>.log`. Runtime
    and plugin names may hold a `-`, so a log that may be a longer runtime's (runtime dev,
    and dev-x exists: `test-dev-x-echo.log`) is left alone."""
    folder = tenant.temp / "envs"
    if not folder.is_dir():
        return []
    rows = cat.rows("SELECT name FROM scopes WHERE kind = 'runtime'")
    others = [short(r["name"]) for r in rows if r["name"] not in gone]
    found: set[Path] = set()
    for name in (short(s) for s in gone):
        longer = [o for o in others if o.startswith(f"{name}-")]
        found |= {
            log
            for log in folder.glob(f"test-{name}-*.log")
            if not any(log.name.startswith(f"test-{o}-") for o in longer)
        }
    return sorted(found)


def _unused(store: Path, live: set[str]) -> tuple[dict[str, wheels.StoreWheel], list[dict]]:
    """store.toml's records, and the wheels no runtime in `live` uses, each with its size and
    why it goes."""
    records = wheels.read_store(store / wheels.STORE_TOML)
    items = [
        {"wheel": n, "bytes": w.size, "reason": UNUSED}
        for n, w in sorted(records.items())
        if not live & set(w.users)
    ]
    folder = store / "wheels"
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        if path.name not in records and wheels.WHEEL.fullmatch(path.name) and path.is_file():
            items.append({"wheel": path.name, "bytes": path.stat().st_size, "reason": UNRECORDED})
    return records, items


def _gc_report(items: list[dict], *, dry_run: bool) -> dict[str, Any]:
    report = {"store": STORE_NAME, "dry_run": dry_run, "wheels": items}
    report["bytes"] = sum(i["bytes"] for i in items)
    return report if dry_run else {**report, "removed": len(items)}


def _wheel_left(name: str, exc: OSError) -> Issue:
    return Issue(
        "WHEEL_NOT_REMOVED",
        f"{name} in the package store could not be deleted ({type(exc).__name__}), so "
        "store.toml keeps it",
        "Close the program that has it open (a uv or pip run), then run debox runtimes gc again.",
    )


# -- small helpers --------------------------------------------------------------------------


def _users(users: Sequence[str], scope: str, uses: bool) -> tuple[str, ...]:
    return tuple(sorted({*users, scope} if uses else set(users) - {scope}))


def _delete(path: Path, scope: str) -> None:
    """Delete one of a runtime's files for env_reset. A failure leaves the runtime
    half-deleted: only a reset that succeeds makes it whole again."""
    try:
        if path.is_dir() and not path.is_symlink():
            remove_tree(path, strict=True)
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        name = short(scope)
        if scopes.busy_error(exc, path.name) is not None:
            code, why = "RESOURCE_BUSY", "is open in another program"
        else:
            code, why = "RESET_FAILED", f"could not be deleted ({type(exc).__name__})"
        raise DeboxError(
            ErrorCategory.RESOURCE,
            code,
            f"{path.name} in runtime {name} {why}, so the runtime is half-deleted until it "
            "is reset",
            f"Close the session or notebook kernel using runtime {name}, then run: debox "
            f"runtimes reset {name}",
        ) from None


def _too_long(scope: str, exc: OSError) -> DeboxError | None:
    """PATH_TOO_LONG, when that is why the runtime's Python did not start."""
    if path_too_long(exc):
        return DeboxError(
            ErrorCategory.RESOURCE,
            "PATH_TOO_LONG",
            f"runtime {short(scope)}'s Python can't start: its path is too long",
            uvmod.LONG_HINT,
        )
    return None


def _not_started(scope: str, temp_name: str, folder: Path, exc: OSError) -> DeboxError:
    """Why the runtime's Python did not start: a path too long, the call's temp folder gone
    (run the call again), or the runtime itself (rebuild it)."""
    name = short(scope)
    if too_long := _too_long(scope, exc):
        return too_long
    if not folder.is_dir():
        return DeboxError(
            ErrorCategory.NOT_FOUND,
            "TEMP_SCOPE_GONE",
            f"the folder of temp scope {temp_name} is gone, so runtime {name}'s Python can't "
            "start in it",
            "Something deleted it while the call ran (a cleanup, or by hand); the runtime is "
            "fine. Run the call again: it gets a new temp scope.",
        )
    return DeboxError(
        ErrorCategory.RESOURCE,
        "SPAWN_FAILED",
        f"runtime {name}'s Python can't start ({type(exc).__name__})",
        f"Rebuild the runtime: debox runtimes reset {name}",
    )


def _failed(res: UvResult, what: str, d: RuntimeDef, scope: str, uv: Uv) -> DeboxError:
    return uvmod.failure(
        res, what=what, features=d.features, packages=d.packages, runtime=scope, env=uv.env
    )


def _stale(got: Mapping[str, Any], d: RuntimeDef, ck: Path) -> dict[str, dict[str, Any]]:
    """What differs between the runtime and main: debox's version and each plugin's (from
    the self-test's answer `got`), then what `drift` finds (the checkout it was built from,
    its plugins' pyproject.toml)."""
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
    return {**stale, **drift(d, ck)}


def _said(stale: Mapping[str, Mapping[str, Any]]) -> str:
    return ", ".join(f"{k} {v['runtime']} (main: {v['main']})" for k, v in sorted(stale.items()))


def _stale_issue(scope: str, stale: Mapping[str, Mapping[str, Any]]) -> Issue:
    return Issue(
        "RUNTIME_STALE",
        f"runtime {short(scope)} does not match main: {_said(stale)}",
        f"Rebuild it: debox runtimes reset {short(scope)}",
    )


def _unreadable(scope: str, file: str, what: str) -> Issue:
    return Issue(
        "LOCK_UNREADABLE",
        f"runtime {short(scope)}'s {file} can't be read or has another shape, so {what} "
        "can't be shown",
        f"Rebuild the runtime: debox runtimes reset {short(scope)}",
    )


def _without_pytest(exc: DeboxError, scope: str, plugin: str, pin: str) -> DeboxError:
    """`exc`, when the store lacks pytest (or what it needs) for env_test, with a hint that
    gets it there: `debox runtimes fetch` takes features, not pytest."""
    if exc.code != "PACKAGES_UNAVAILABLE":
        return exc
    child = getattr(exc, "child_run_id", None)
    exc.hint = (
        f"The tests run with {pin} from the package store, which lacks it or a package it "
        f"needs. Run them once while online, which fetches it: debox runtimes test "
        f"{short(scope)} {plugin}. Behind a proxy or a package mirror, set HTTPS_PROXY / "
        "UV_INDEX_URL (and SSL_CERT_FILE for its certificate) in the shell that starts debox."
    ) + (f" (child run {child})" if child else "")
    return exc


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
