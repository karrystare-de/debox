"""What a runtime leaves behind in storage, and the package store's gc (the runtimes spec,
"Environment operations"): when its owner trashes a runtime scope (`storage.trash`), `forget`
drops it from store.toml's users and deletes the logs env_test kept for it; `gc_store`
(`storage.env_gc_store`, which runtimes gc calls) deletes the wheels no runtime uses."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from debox.contracts import Issue
from debox.core.errors import DeboxError
from debox.core.tenant import TenantContext
from debox.storage import scopes, wheels
from debox.storage.catalog import StorageCatalog
from debox.storage.envdef import short
from debox.storage.fsutil import replace_file
from debox.storage.scopes import ENV_OWNER, STORE_NAME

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
        try:  # found as the env operations find it: never through a link out of the tenant
            store, _ = scopes.gate(cat, tenant, files, STORE_NAME, "", ENV_OWNER, env_write=True)
            named = _drop_users(store, set(gone), dry_run)
        except DeboxError as exc:
            warnings.append(_users_left(gone, exc.code, exc.message, exc.hint))
        except OSError as exc:  # Windows: a reader has store.toml open; a full disk
            why = f"store.toml could not be written ({type(exc).__name__})"
            warnings.append(_users_left(gone, "", why, None))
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


def gc_store(
    store: Path, live: set[str], *, dry_run: bool, gone: Sequence[str]
) -> tuple[dict[str, Any], list[Issue]]:
    """storage.env_gc_store's work on package store `store` once its checks passed: the
    wheels no runtime in `live` uses (a dry run may count those in `gone` as removed) are
    listed, or deleted under the store's lock with their records. A wheel that can't be
    deleted keeps its record, with a warning."""
    warnings: list[Issue] = []
    if dry_run:
        _, unused = _unused(store, live - set(gone))
        return _gc_report(unused, dry_run=True), warnings
    with wheels.store_lock(store):
        records, unused = _unused(store, live)
        removed = []
        for item in unused:
            try:
                (store / "wheels" / item["wheel"]).unlink(missing_ok=True)
            except OSError as exc:  # Windows: a uv or pip run has it open
                warnings.append(_wheel_left(item["wheel"], exc))
                continue
            removed.append(item)
        gone_now = {i["wheel"] for i in removed}
        kept = {n: w for n, w in records.items() if n not in gone_now}
        if kept != records:
            replace_file(store / wheels.STORE_TOML, wheels.store_text(kept).encode("utf-8"))
    return _gc_report(removed, dry_run=False), warnings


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


def _users_left(gone: Sequence[str], code: str, why: str, hint: str | None) -> Issue:
    """STORE_USERS_STALE: the runtimes in `gone` are in the trash, but store.toml still names
    them, because of `why` (a DeboxError's `code` and `hint`, if it was one)."""
    names = ", ".join(short(s) for s in gone)
    busy = code == "STORE_BUSY"
    return Issue(
        "STORE_USERS_STALE",
        f"runtime {names} is in the trash, but store.toml still names it as a user of its "
        + ("wheels: another debox process holds the package store" if busy else f"wheels: {why}"),
        "Nothing to fix now: debox runtimes gc counts only the runtimes that exist, so it "
        "still deletes the wheels no other runtime uses."
        + (f" To fix store.toml: {hint}" if hint and not busy else ""),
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
