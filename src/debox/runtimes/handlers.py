"""The runtimes module's operations (the runtimes spec, "The `runtimes` module"): the plugin
catalog, and runtimes made by hand (create, install, uninstall, list, show).

The module never touches a runtime's folder, runs uv or starts a process: every change is a
storage environment operation, dispatched as a child run (the scope `runtimes/<name>`, the
package store `runtimes/store`). Its own record is a row in the runtimes catalog, which it
reads back from storage (`storage.env_status`) after each change."""

from __future__ import annotations

import difflib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from debox.contracts import Issue, Status
from debox.core.checkout import checkout
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.runtime import Handler, Outcome, Request
from debox.runtime.planner import debox_version
from debox.runtimes.catalog import RuntimeCatalog, RuntimeRow
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.plugins import normalized, plugin_catalog, wanted

MODULE_NAME = "runtimes"
STORE = f"{MODULE_NAME}/store"  # the package store every runtime installs from
ARTIFACT_TYPE = "runtime"
# Storage refuses these before it changes a runtime's environment, so a runtime that was
# ready stays ready; any other failure may have left it half-changed, so it is broken.
KEEPS = frozenset(
    {"ENV_CONFLICT", "PACKAGES_UNAVAILABLE", "INVALID_PARAMS", "FEATURE_UNKNOWN", "NOT_IN_RUNTIME"}
)

# One name, or several as a JSON list (the CLI passes one string per field).
Names = tuple[str, ...] | list[str] | str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)


def names(value: Names, what: str) -> list[str]:
    """`value` as a list: a string is one name, or a JSON list of names (`'["a", "b"]'`)."""
    if not isinstance(value, str):
        return list(value)
    text = value.strip()
    if not text.startswith("["):
        return [text] if text else []
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
        raise _invalid(
            f"`{what}` is neither one name nor a JSON list of names",
            f'Give one, or several as a JSON list: --{what} \'["a", "b"]\'.',
        )
    return parsed


def _as_arg(items: Sequence[str]) -> str:
    """How the CLI takes `items` as one value (see `names`)."""
    return items[0] if len(items) == 1 else f"'{json.dumps(list(items))}'"


def _install_command(name: str, features: Sequence[str]) -> str:
    return f"debox runtimes install {name}" + (f" {_as_arg(features)}" if features else "")


def _expiry(built_at: str | None, days: int | None) -> str | None:
    if built_at is None or days is None:
        return None
    return (datetime.fromisoformat(built_at) + timedelta(days=days)).isoformat()


def _not_found(cat: RuntimeCatalog, name: str) -> DeboxError:
    near = difflib.get_close_matches(name, [r.name for r in cat.all()], n=1)
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "RUNTIME_NOT_FOUND",
        f"no runtime {name!r}",
        (f"Did you mean {near[0]}? " if near else "")
        + f"Make it: debox runtimes create {name}; see them all: debox runtimes list",
    )


# -- params -----------------------------------------------------------------------------------

_RUNTIME = {"help": "The runtime's name.", "positional": True, "complete": ARTIFACT_TYPE}
_FEATURES_HELP = (
    "Features to install, e.g. db[oracle] (see debox runtimes plugins); several as a JSON list."
)


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str = field(metadata=_RUNTIME)


@dataclass(frozen=True, kw_only=True)
class CreateParams(Params):
    name: str = field(
        metadata={"help": "A new runtime's name (its folder is runtimes/NAME).", "positional": True}
    )
    features: Names = field(default=(), metadata={"help": _FEATURES_HELP})
    expires_after: int | None = field(
        default=None,
        metadata={
            "help": "Days from its last build to its expiry (1 or more). Default: the "
            "expire_after_days config, which is no expiry."
        },
    )


@dataclass(frozen=True, kw_only=True)
class ChangeParams(Params):
    name: str = field(metadata=_RUNTIME)
    features: Names = field(default=(), metadata={"help": _FEATURES_HELP, "positional": True})
    kit: Names = field(
        default=(),
        metadata={"help": "Kits, e.g. fixedwidth (debox runtimes plugins --kind kit)."},
    )
    package: Names = field(
        default=(),
        metadata={
            "help": "Plain libraries from the index, e.g. 'requests>=2.31'. They mark nothing "
            "as runnable and are not pinned by the lock."
        },
    )


@dataclass(frozen=True, kw_only=True)
class PluginsParams(Params):
    kind: Literal["plugin", "kit"] | None = field(
        default=None, metadata={"help": "Only plugins, or only kits."}
    )
    internal: bool = field(
        default=False, metadata={"help": "Also list the plugins only tests use (echo)."}
    )


# -- handlers ---------------------------------------------------------------------------------


class _Runtimes(Handler):
    module = MODULE_NAME

    def on_handle(self, request: Request) -> Outcome:
        with RuntimeCatalog.for_tenant(self.context.tenant) as cat:
            got = self.run(cat, request.params)
        return got if isinstance(got, Outcome) else Outcome(report=got)

    def run(self, cat: RuntimeCatalog, p: Any) -> dict[str, Any] | Outcome:
        raise NotImplementedError

    @property
    def config(self) -> RuntimesConfig:
        return cast(RuntimesConfig, self.context.config)  # the Dispatcher checked its class

    def row(self, cat: RuntimeCatalog, name: str) -> RuntimeRow:
        row = cat.get(name)
        if row is None:
            raise _not_found(cat, name)
        return row

    def change(
        self, cat: RuntimeCatalog, row: RuntimeRow, op: str, **params: Any
    ) -> tuple[RuntimeRow, dict[str, Any]]:
        """Run storage's environment operation `op` on runtime `row`, then read what the
        runtime now holds (`storage.env_status`) into its row. Returns the row and `op`'s
        report.

        The row is `building` meanwhile. When it fails, the row keeps its status if storage
        refused before changing anything (KEEPS), else it is `broken`; either way it records
        the error's code. A run stopped outright (Ctrl-C) leaves it `building`. Task 15 puts
        the runtime's lock (RUNTIME_BUSY) around this, the one place a runtime changes."""
        cat.update(row.name, status="building")
        try:
            done = dict(self.context.dispatch(op, scope=row.scope, **params).report)
            now = self.context.dispatch("storage.env_status", scope=row.scope).report
        except DeboxError as exc:
            kept = exc.code in KEEPS and row.status != "building"
            cat.update(row.name, status=row.status if kept else "broken", last_error_code=exc.code)
            raise
        cat.update(
            row.name,
            status="ready",
            features=now["features"],
            packages=now["packages"],
            built_at=now["built_at"],
            expires_at=_expiry(now["built_at"], now["expires_after_days"]),
            debox_version=debox_version(),
            last_error_code=None,
        )
        return self.row(cat, row.name), done


class Plugins(Handler):
    """List the plugins and kits a runtime can install, with their features."""

    name = "runtimes.plugins"
    module = MODULE_NAME
    params_cls = PluginsParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        rows = [
            {
                "feature": feature,
                "kind": info.kind,
                "title": info.title,
                "help": help_,
                "tags": ", ".join(info.tags),
            }
            for info in plugin_catalog(checkout(), internal=p.internal)
            if p.kind in (None, info.kind)
            for feature, help_ in info.features.items()
        ]
        return Outcome(report={"features": rows})


class Create(_Runtimes):
    """Make a runtime by hand, with the features it should run."""

    name = "runtimes.create"
    params_cls = CreateParams
    safety_tier = "S1"
    history_keys = ("name", "status", "artifact_id")

    def run(self, cat, p):
        days = self.expiry_days(p.expires_after)
        if cat.get(p.name) is not None:
            raise DeboxError(
                ErrorCategory.CONFLICT,
                "RUNTIME_EXISTS",
                f"runtime {p.name!r} already exists",
                f"Install into it: debox runtimes install {p.name} FEATURE; or pick another name.",
            )
        _check_name(p.name)
        feats = wanted(plugin_catalog(checkout(), internal=True), names(p.features, "features"), ())
        self.context.dispatch("storage.ensure_module_scope", module=MODULE_NAME)
        self.make_store()
        scope = f"{MODULE_NAME}/{p.name}"
        adopted = self.make_scope(scope)
        row = RuntimeRow(
            name=p.name,
            scope=scope,
            status="building",
            made_by="manual",
            debox_version=debox_version(),
            created_at=_now(),
        )
        cat.add(row)
        try:
            # registered first, so a runtime kept broken is still found (and @last works)
            artifact_id, warnings = self.register(p.name)
            row, done = self.change(
                cat, row, "storage.env_add", features=feats, packages=[], expires_after_days=days
            )
        except DeboxError as exc:
            if (left := cat.get(p.name)) is not None and left.status == "building":
                cat.update(p.name, status="broken", last_error_code=exc.code)
            exc.hint = (
                f"{exc.hint or ''} Runtime {p.name} is kept, marked broken: once that is "
                f"fixed, finish it with: {_install_command(p.name, feats)}"
            ).strip()
            raise
        report = {**_summary(row), "artifact_id": artifact_id, "fetched": done.get("fetched", 0)}
        return Outcome(report=report, warnings=adopted + warnings, artifacts=(artifact_id,))

    def expiry_days(self, given: int | None) -> int | None:
        days = given if given is not None else self.config.expire_after_days
        if days is not None and days < 1:
            where = "--expires-after" if given is not None else "the expire_after_days config"
            raise _invalid(
                f"a runtime expires 1 or more days after its build, not {days}",
                f"Set {where} to 1 or more days, or leave it out: no expiry.",
            )
        return days

    def make_store(self) -> None:
        """The package store, made with the first runtime."""
        seen = self.context.dispatch("storage.show", check=False, scope=STORE)
        if seen.ok:
            return
        if seen.errors[0].code != "SCOPE_NOT_FOUND":
            seen.raise_for_error()
        self.context.dispatch("storage.create", scope=STORE, kind="store")

    def make_scope(self, scope: str) -> tuple[Issue, ...]:
        """The runtime's scope. One left by a create that stopped before its catalog row was
        written (the catalog said there is none) is taken over, with a warning."""
        try:
            self.context.dispatch("storage.create", scope=scope, kind=ARTIFACT_TYPE)
            return ()
        except DeboxError as exc:
            if exc.code != "SCOPE_EXISTS":
                raise
            seen = self.context.dispatch("storage.show", check=False, scope=scope)
            if not seen.ok or seen.report.get("kind") != ARTIFACT_TYPE:
                raise
        name = scope.split("/", 1)[1]
        return (
            Issue(
                "RUNTIME_ADOPTED",
                f"{scope} was left by a create that stopped; runtime {name} takes it over, with "
                "what it already holds",
                f"Nothing to do. If it misbehaves, rebuild it: debox runtimes reset {name}",
            ),
        )

    def register(self, name: str) -> tuple[str, tuple[Issue, ...]]:
        """The runtime's artifact. An active one left by a runtime whose row is gone (the
        catalog said there is none) is archived first, with a warning."""
        art = {"type": ARTIFACT_TYPE, "name": name}
        try:
            return self.context.dispatch("artifacts.register", **art).report["id"], ()
        except DeboxError as exc:
            if exc.code != "ARTIFACT_EXISTS":
                raise
            old = self.context.dispatch("artifacts.get", **art).report
            if old["module"] != MODULE_NAME or old["status"] != "active":
                raise
        self.context.dispatch("artifacts.set_status", id=old["id"], status="archived")
        new = self.context.dispatch("artifacts.register", **art).report["id"]
        note = Issue(
            "ARTIFACT_REPLACED",
            f"the runtime artifact {old['id']} named {name!r} belonged to no runtime, so it "
            "was archived",
            f"Nothing to do; it is still there: debox artifacts get {old['id']}",
        )
        return new, (note,)


def _check_name(name: str) -> None:
    if not name or name == "store" or any(c in name for c in "/\\"):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"{name!r} can't name a runtime",
            "Give one name without slashes, other than 'store' (the package store's): "
            "debox runtimes create dev",
        )


def _summary(row: RuntimeRow) -> dict[str, Any]:
    keep = ("name", "scope", "status", "features", "packages", "built_at", "expires_at")
    return {k: v for k, v in row.to_dict().items() if k in keep}


class Install(_Runtimes):
    """Install features, kits or plain libraries into a runtime."""

    name = "runtimes.install"
    params_cls = ChangeParams
    safety_tier = "S1"
    history_keys = ("name", "status", "fetched")

    def run(self, cat, p):
        row = self.row(cat, p.name)
        feats = wanted(
            plugin_catalog(checkout(), internal=True),
            names(p.features, "features"),
            names(p.kit, "kit"),
        )
        pkgs = names(p.package, "package")
        row, done = self.change(
            cat, row, "storage.env_add", features=feats, packages=pkgs, expires_after_days=None
        )
        report = {
            **_summary(row),
            "added": done.get("added", []),
            "fetched": done.get("fetched", 0),
        }
        return report | ({"note": done["note"]} if "note" in done else {})


class Uninstall(_Runtimes):
    """Uninstall features, kits or plain libraries from a runtime."""

    name = "runtimes.uninstall"
    params_cls = ChangeParams
    safety_tier = "S1"
    history_keys = ("name", "status")

    def run(self, cat, p):
        row = self.row(cat, p.name)
        feats = normalized(names(p.features, "features"), names(p.kit, "kit"))
        pkgs = names(p.package, "package")
        if not feats and not pkgs:
            raise _invalid(
                "nothing to uninstall",
                f"Name features, kits or packages: debox runtimes uninstall {p.name} db[oracle] "
                "(--kit KIT, --package PKG). See what it holds: "
                f"debox runtimes show {p.name}",
            )
        row, done = self.change(cat, row, "storage.env_remove", features=feats, packages=pkgs)
        return {**_summary(row), "removed": done.get("removed", [])}


class ListRuntimes(_Runtimes):
    """List runtimes: features, packages, status, when built and last used."""

    name = "runtimes.list"
    safety_tier = "S0"

    def run(self, cat, p):
        return {
            "runtimes": [
                {
                    "name": r.name,
                    "status": r.status,
                    "features": ", ".join(r.features),
                    "packages": ", ".join(r.packages),
                    "made_by": r.made_by,
                    "built_at": r.built_at,
                    "expires_at": r.expires_at,
                    "last_used_at": r.last_used_at,
                    "last_error_code": r.last_error_code,
                }
                for r in cat.all()
            ]
        }


class Show(_Runtimes):
    """Show a runtime: its definition, installed versions and unpinned packages."""

    name = "runtimes.show"
    params_cls = NameParams
    safety_tier = "S0"
    history_keys = ("name", "status")

    def run(self, cat, p):
        row = self.row(cat, p.name)
        report = row.to_dict()
        try:
            now = self.context.dispatch("storage.env_status", scope=row.scope).report
        except DeboxError as exc:  # the row still says what the module knows
            return Outcome(Status.PARTIAL, report=report, warnings=(Issue.from_error(exc),))
        loose = set(now["not_pinned"])
        report.update(
            built=now["built"],
            features=now["features"],
            packages=[
                {"package": s, "lock": "not pinned" if s in loose else "pinned"}
                for s in now["packages"]
            ],
            installed=[{"name": n, "version": v} for n, v in now["installed"].items()],
            expires_after_days=now["expires_after_days"],
            python=now["python"],
            source=now["source"],
            stale=now["stale"],
        )
        warnings = ()
        if now["stale"]:
            said = ", ".join(sorted(now["stale"]))
            warnings = (
                Issue(
                    "RUNTIME_STALE",
                    f"runtime {row.name} does not match the checkout: {said}",
                    f"Rebuild it: debox runtimes reset {row.name}",
                ),
            )
        return Outcome(report=report, warnings=warnings)


HANDLERS = (Plugins, Create, Install, Uninstall, ListRuntimes, Show)
