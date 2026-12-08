"""Shared helpers for the runtimes module's tests (imported by name, like storage_helpers):
a fake storage module whose environment operations record every call and keep each
runtime's definition in memory, and a fake checkout with plugins and kits."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from debox.artifacts import MODULE as ARTIFACTS
from debox.contracts import Issue, Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Request
from debox.runs import MODULE as RUNS
from debox.runtimes import MODULE as RUNTIMES
from debox.runtimes import common as runtimes_common
from debox.runtimes import locks
from debox.storage import handlers as real
from debox.storage.configs import StorageConfig
from debox.storage.envgc import UNUSED
from debox.storage.scopes import STORE_NAME
from debox.tenants import service

BUILT_AT = "2026-12-07T10:00:00+00:00"


@dataclass
class Defined:
    """A runtime's definition, as runtime.toml would hold it."""

    features: list[str] = field(default_factory=list)
    packages: list[str] = field(default_factory=list)
    expires_after_days: int | None = None
    built_at: str | None = None


@dataclass
class FakeStorage:
    """What the fake storage module did: every call (operation, caller, params), its scopes
    (name -> kind) and each runtime's definition. `hooks[op]()` runs first when `op` runs;
    `fail[op]` is then raised instead of running; `pinned` are the package names the
    workspace lock pins for a runtime."""

    calls: list[tuple[str, str | None, dict[str, Any]]] = field(default_factory=list)
    scopes: dict[str, str] = field(default_factory=dict)
    defs: dict[str, Defined] = field(default_factory=dict)
    hooks: dict[str, Callable[[], None]] = field(default_factory=dict)
    fail: dict[str, DeboxError] = field(default_factory=dict)
    pinned: set[str] = field(default_factory=lambda: {"pyarrow"})
    # what env_status reports as stale, by scope (envdef.drift); env_sync and env_reset clear it
    stale: dict[str, dict[str, dict[str, str | None]]] = field(default_factory=dict)
    sizes: dict[str, int] = field(default_factory=dict)  # storage.show --size, by scope
    # env_status of these scopes as storage gives it when a file can't be read: its warnings,
    # and the pins (generated pyproject.toml) or the installed versions (uv.lock) unknown
    status_warnings: dict[str, list[Issue]] = field(default_factory=dict)
    pins_unread: set[str] = field(default_factory=set)
    lock_unread: set[str] = field(default_factory=set)
    trashed: list[str] = field(default_factory=list)  # scopes storage.trash moved away
    # the store's wheels for env_gc_store: wheel -> (bytes, the runtimes using it, how many
    # days ago a fetch last needed it)
    wheels: dict[str, tuple[int, tuple[str, ...], int]] = field(default_factory=dict)

    def ops(self) -> list[str]:
        return [op for op, _, _ in self.calls]

    def last(self, op: str) -> dict[str, Any]:
        return [params for name, _, params in self.calls if name == op][-1]

    def runtime(self, scope: str) -> Defined:
        if self.scopes.get(scope) != "runtime":
            raise DeboxError(
                ErrorCategory.INVALID_INPUT, "NOT_A_RUNTIME", f"{scope} is no runtime", "fix"
            )
        return self.defs[scope]


def _name(spec: str) -> str:
    return spec.split("=")[0].split(">")[0].split("<")[0].strip().lower()


def _pin_at(spec: str, version: str) -> str:
    """`spec` at one exact version, its marker kept (as storage's `pin_at`)."""
    _, sep, marker = spec.partition(";")
    return f"{_name(spec)}=={version}" + (f";{marker}" if sep else "")


def fake_storage(state: FakeStorage) -> ModuleSpec:
    """A `storage` module with the operations the runtimes module calls, taking the real
    params classes, so a call that real storage would refuse is refused here too."""

    class _Fake(Handler):
        module = "storage"
        safety_tier = "S1"
        hidden = True

        def on_handle(self, request: Request) -> Outcome:
            state.calls.append((self.name, request.caller, dataclasses.asdict(request.params)))
            if self.name in state.hooks:
                state.hooks[self.name]()
            if self.name in state.fail:
                raise state.fail[self.name]
            got = self.run(request.params)
            return got if isinstance(got, Outcome) else Outcome(report=got)

        def run(self, p: Any) -> dict[str, Any] | Outcome:
            raise NotImplementedError

    class Ensure(_Fake):
        name = "storage.ensure_module_scope"
        params_cls = real.EnsureParams

        def run(self, p):
            state.scopes.setdefault(p.module, "module")
            return {"name": p.module, "kind": "module"}

    class Show(_Fake):
        name = "storage.show"
        params_cls = real.ShowParams
        safety_tier = "S0"

        def run(self, p):
            if p.scope not in state.scopes:
                raise _no_scope(p.scope)
            size = {"bytes": state.sizes.get(p.scope, 0)} if p.size else {}
            return {"name": p.scope, "kind": state.scopes[p.scope], **size}

    class Create(_Fake):
        name = "storage.create"
        params_cls = real.CreateParams

        def run(self, p):
            if p.scope in state.scopes:
                raise DeboxError(
                    ErrorCategory.CONFLICT, "SCOPE_EXISTS", f"{p.scope!r} exists", "fix"
                )
            parts = p.scope.split("/")
            if p.kind == "runtime" and (len(parts) != 2 or parts[1] == "store"):
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_NAME",
                    f"a runtime scope is named runtimes/NAME, not {p.scope!r}",
                    "Create it as runtimes/NAME ('store' is taken by the package store).",
                )
            state.scopes[p.scope] = p.kind
            if p.kind == "runtime":
                state.defs[p.scope] = Defined()
            return {"name": p.scope, "kind": p.kind}

    class EnvAdd(_Fake):
        name = "storage.env_add"
        params_cls = real.EnvAddParams

        def run(self, p):
            d = state.runtime(p.scope)
            added = [f for f in p.features if f not in d.features]
            added += [s for s in p.packages if s not in d.packages]
            d.features = sorted({*d.features, *p.features})
            d.packages = sorted({*d.packages, *p.packages})
            if p.expires_after_days is not None:  # 0 clears it, as storage does
                d.expires_after_days = p.expires_after_days or None
            d.built_at = d.built_at or BUILT_AT
            return {
                "scope": p.scope,
                "features": list(d.features),
                "packages": list(d.packages),
                "added": added,
                "fetched": len(added),
            }

    class EnvRemove(_Fake):
        name = "storage.env_remove"
        params_cls = real.EnvRemoveParams

        def run(self, p):
            d = state.runtime(p.scope)
            for what in [*p.features, *p.packages]:
                if what not in [*d.features, *d.packages]:
                    raise DeboxError(
                        ErrorCategory.NOT_FOUND,
                        "NOT_IN_RUNTIME",
                        f"{what} is not installed in runtime {p.scope}",
                        "It has features: ...",
                    )
            d.features = [f for f in d.features if f not in p.features]
            d.packages = [s for s in d.packages if s not in p.packages]
            return {
                "scope": p.scope,
                "features": list(d.features),
                "packages": list(d.packages),
                "removed": [*p.features, *p.packages],
            }

    class EnvSync(_Fake):
        name = "storage.env_sync"
        params_cls = real.EnvScopeParams

        def run(self, p):
            d = state.runtime(p.scope)
            state.stale.pop(p.scope, None)
            return {"scope": p.scope, "features": list(d.features), "fetched": 0}

    class EnvReset(_Fake):
        name = "storage.env_reset"
        params_cls = real.EnvResetParams

        def run(self, p):
            d = state.runtime(p.scope)
            report = {"scope": p.scope, "features": list(d.features), "packages": list(d.packages)}
            if p.dry_run:
                return {**report, "dry_run": True, "would_delete": [".venv"]}
            state.stale.pop(p.scope, None)
            d.built_at = datetime.now(UTC).isoformat(timespec="seconds")  # its expiry restarts
            return {**report, "dry_run": False, "deleted": [".venv"], "fetched": 0}

    class EnvStatus(_Fake):
        name = "storage.env_status"
        params_cls = real.EnvScopeParams
        safety_tier = "S0"

        def run(self, p):
            d = state.runtime(p.scope)
            installed = {"debox": "0.1.0", **{_name(s): "1.0" for s in d.packages}}
            if not d.built_at or p.scope in state.lock_unread:
                installed = {}
            read = p.scope not in state.pins_unread  # unread: every package counts as loose
            pinned = state.pinned if read else set()
            loose = [s for s in d.packages if _name(s) not in pinned and "==" not in s]
            report = {
                "scope": p.scope,
                "features": list(d.features),
                "packages": list(d.packages),
                "expires_after_days": d.expires_after_days,
                "built_at": d.built_at,
                "python": "3.12",
                "source": "/src/debox",
                "built": d.built_at is not None,
                "stale": dict(state.stale.get(p.scope, {})),
                "installed": installed,
                "not_pinned": loose,
                "pins_read": read,
                "pin_now": {s: _pin_at(s, installed[_name(s)]) for s in loose if installed},
            }
            warnings = tuple(state.status_warnings.get(p.scope, ()))
            return Outcome(report=report, warnings=warnings)

    class EnvCheck(_Fake):
        name = "storage.env_check"
        params_cls = real.EnvScopeParams
        safety_tier = "S0"

        def run(self, p):
            d = state.runtime(p.scope)
            stale = dict(state.stale.get(p.scope, {}))
            return {
                "scope": p.scope,
                "ok": not stale,
                "python": "3.12",
                "debox": "0.1.0",
                "packages": {_name(s): "1.0" for s in d.packages},
                "failed": {},
                "stale": stale,
            }

    class EnvTest(_Fake):
        name = "storage.env_test"
        params_cls = real.EnvTestParams

        def run(self, p):
            state.runtime(p.scope)
            return {"scope": p.scope, "plugin": p.plugin, "exit_code": 0, "passed": True}

    class EnvFetch(_Fake):
        name = "storage.env_fetch"
        params_cls = real.EnvFetchParams

        def run(self, p):
            if p.store not in state.scopes:
                raise _no_scope(p.store)
            wanted = [*p.features, *p.packages]
            return {
                "store": p.store,
                "runtime": p.runtime,
                "refresh": p.refresh,
                "features": list(p.features),
                "packages": list(p.packages),
                "wheels": len(wanted) + 1,  # and debox's own
                "present": 1,
                "downloaded": [f"{w}.whl" for w in wanted],
                "fetched": len(wanted),
                "build_wheels": [],
                "pins": [],
            }

    class Trash(_Fake):
        name = "storage.trash"
        params_cls = real.TrashParams

        def run(self, p):
            if p.scope not in state.scopes:
                raise _no_scope(p.scope)
            report = {
                "scope": p.scope,
                "kind": "scope",
                "path": None,
                "scopes": [{"name": p.scope, "kind": state.scopes[p.scope]}],
                "bytes": state.sizes.get(p.scope, 0),
                "store_wheels": 2,
                "test_logs": [f"test-{p.scope.rsplit('/', 1)[-1]}-echo.log"],
            }
            if p.dry_run:
                return {**report, "dry_run": True}
            del state.scopes[p.scope]
            state.defs.pop(p.scope, None)
            state.trashed.append(p.scope)
            tid = f"T{len(state.trashed)}"
            return {"trash_id": tid, **report, "restore": f"debox storage restore {tid}"}

    class EnvGcStore(_Fake):
        name = "storage.env_gc_store"
        params_cls = real.EnvGcStoreParams

        def run(self, p):
            if STORE_NAME not in state.scopes:
                raise DeboxError(
                    ErrorCategory.NOT_FOUND, "STORE_NOT_FOUND", "no store", "debox runtimes create"
                )
            live = {s for s, kind in state.scopes.items() if kind == "runtime"} - set(p.gone)
            unused = [
                (w, size, age)
                for w, (size, users, age) in sorted(state.wheels.items())
                if not live & set(users)
            ]
            gone = [
                {
                    "wheel": w,
                    "bytes": size,
                    "age_days": age,
                    "reason": f"{UNUSED}, fetched {age} days ago",
                }
                for w, size, age in unused
                if age >= p.keep_days
            ]
            kept = [
                {
                    "wheel": w,
                    "bytes": size,
                    "age_days": age,
                    "reason": f"{UNUSED}, but fetched {age} days ago (kept {p.keep_days} days)",
                }
                for w, size, age in unused
                if age < p.keep_days
            ]
            report = {"store": STORE_NAME, "dry_run": p.dry_run, "keep_days": p.keep_days}
            report |= {"wheels": gone, "kept": kept, "bytes": sum(i["bytes"] for i in gone)}
            if p.dry_run:
                return report
            for item in gone:
                del state.wheels[item["wheel"]]
            return {**report, "removed": len(gone)}

    handlers = (Ensure, Show, Create, EnvAdd, EnvRemove, EnvSync, EnvReset, EnvStatus)
    handlers += (EnvCheck, EnvTest, EnvFetch, Trash, EnvGcStore)
    return ModuleSpec("storage", StorageConfig, handlers)


def _no_scope(scope: str) -> DeboxError:
    return DeboxError(ErrorCategory.NOT_FOUND, "SCOPE_NOT_FOUND", f"no scope {scope!r}", "fix")


# -- a checkout with plugins and kits ----------------------------------------------------------


def _toml_list(values: list[str]) -> str:
    return "[" + ", ".join(f'"{v}"' for v in values) + "]"


def add_plugin(
    ck: Path,
    name: str,
    *,
    extras: dict[str, list[str]] | None = None,
    features: dict[str, str] | None = None,
    internal: bool = False,
    tags: tuple[str, ...] = (),
) -> Path:
    folder = ck / "plugins" / name
    folder.mkdir(parents=True)
    lines = [
        "[project]",
        f'name = "debox-{name}"',
        'version = "0.1.0"',
        'dependencies = ["debox"]',
        "",
        "[project.optional-dependencies]",
        *(f"{k} = {_toml_list(v)}" for k, v in (extras or {"run": []}).items()),
        "",
        "[tool.debox]",
        *(["internal = true"] if internal else []),
        f'title = "{name.title()}"',
        f'summary = "The {name} plugin."',
        f'module = "{name}"',
        f"tags = {_toml_list(list(tags))}",
    ]
    if features:
        lines += ["", "[tool.debox.features]", *(f'{k} = "{v}"' for k, v in features.items())]
    (folder / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder


def add_kit(ck: Path, where: str, name: str, deps: list[str], *, tags: tuple[str, ...] = ()):
    folder = ck / "toolkit" / where / name
    folder.mkdir(parents=True)
    kind = '\nkind = "utility"\nshape = "check"' if where == "utils" else ""
    (folder / "pyproject.toml").write_text(
        f'[project]\nname = "kit-{name}"\nversion = "0.1.0"\ndependencies = {_toml_list(deps)}\n'
        f'\n[tool.kit]\ntitle = "{name.title()} kit"\nsummary = "What {name} does."\n'
        f'script = "{name}.py"{kind}\ntags = {_toml_list(list(tags))}\n',
        encoding="utf-8",
    )
    return folder


def make_checkout(ck: Path, *, toolkit: bool = True) -> Path:
    """db (oracle, postgres), dataset, the internal echo and, with `toolkit`, the toolkit
    plugin; kits activemq (a tool), csvdoctor and fixedwidth (utilities)."""
    add_plugin(
        ck,
        "db",
        extras={
            "run": ["pyarrow>=26,<27"],
            "oracle": ["oracledb>=3,<4"],
            "postgres": ["psycopg>=3"],
        },
        features={"oracle": "Oracle databases (oracledb)", "postgres": "PostgreSQL (psycopg)"},
        tags=("sql",),
    )
    add_plugin(ck, "dataset", extras={"run": ["deltalake>=1,<2"]})
    add_plugin(ck, "echo", internal=True)
    if toolkit:
        add_plugin(ck, "toolkit", features={"run": "The toolkit's catalog."})
    add_kit(ck, "tools", "activemq", ["stomp-py>=8.1,<10"], tags=("messaging",))
    add_kit(ck, "utils", "csvdoctor", [])
    add_kit(ck, "utils", "fixedwidth", ["pyarrow>=26,<27"])
    (ck / "toolkit" / "tools" / "README.md").write_text("not a kit\n", encoding="utf-8")
    return ck


# -- fixtures -----------------------------------------------------------------------------------


def free(name: str, tenant: str = "acme") -> None:
    """Nothing holds runtime `name` of `tenant`: a change can start at once."""
    folder = locks.folder(resolve_tenant(debox_home(), tenant), name)
    with locks.for_change(folder, wait_s=0.5) as gate:
        gate.drain()


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res.report


def err(res, code):
    assert res.status is Status.FAILED, res.report
    assert res.errors[0].code == code, res.errors
    assert res.errors[0].hint
    return res.errors[0]


@pytest.fixture(name="storage")
def storage_fixture() -> FakeStorage:
    return FakeStorage()


@pytest.fixture(name="checkout")
def checkout_fixture(tmp_path, monkeypatch) -> Path:
    ck = make_checkout(tmp_path / "checkout")
    monkeypatch.setattr(runtimes_common, "checkout", lambda start=None: ck)
    return ck


@pytest.fixture(name="make_d")
def make_d_fixture(storage, checkout):
    """make_d(**configs): a dispatcher for tenant acme with the runtimes module, the fake
    storage, the real artifacts registry and the runs module (recording nothing)."""
    made = []

    def make(**configs):
        if not (debox_home() / "tenants" / "acme").exists():
            service.create(debox_home(), "acme")
        disp = Dispatcher(resolve_tenant(debox_home(), "acme"), configs, NullRunStore())
        for spec in (fake_storage(storage), RUNTIMES, ARTIFACTS, RUNS):
            disp.register(spec)
        made.append(disp)
        return disp

    yield make
    for disp in made:
        disp.close()


@pytest.fixture(name="d")
def d_fixture(make_d):
    return make_d()
