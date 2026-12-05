"""Metadata-only profile export and import.

An export holds names, platforms, connection params, environment, classification, tags
and aliases. It never holds a secret: ``secret_ref`` is always null, and profiles that
had one are flagged ``rebind_required`` so ``debox vault bind`` can be run after import.

Import plans every entry before writing. With conflicts and no ``on_conflict`` it writes
nothing; otherwise it applies ``skip``, ``rename`` or ``replace`` in one transaction.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox.contracts import ErrorCategory
from debox.runtime import HandlerError
from debox.state.guard import ensure_outside_worktree

from .profiles import PROFILE_NAME, Profile, ProfileStore

FORMAT = "debox.vault.profiles"
SCHEMA_VERSION = 1
ON_CONFLICT = ("skip", "rename", "replace")
MAX_IMPORT_BYTES = 10 * 1024 * 1024


def export_profiles(store: ProfileStore, profiles: Iterable[Profile]) -> dict[str, Any]:
    return {
        "format": FORMAT,
        "schema_version": SCHEMA_VERSION,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "profiles": [
            {
                "id": p.id,
                "name": p.name,
                "platform": p.platform,
                "environment": p.environment,
                "params": dict(p.params),
                "classification": p.classification,
                "tags": list(p.tags),
                "aliases": store.aliases(p.id),
                "archived_at": p.archived_at,
                "secret_ref": None,
                "rebind_required": p.secret_ref is not None,
            }
            for p in profiles
        ],
    }


def write_new(path: Path, document: Mapping[str, Any]) -> Path:
    """Write JSON to a new file (mode 0600) outside any worktree; never overwrite."""
    path = ensure_outside_worktree(Path(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise _invalid("FILE_EXISTS", f"{path.name} already exists; choose a new path.") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(document, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return path


def read_export(path: Path) -> list[dict[str, Any]]:
    """The entries of an export file, checked for shape (not yet against adapters)."""
    path = Path(path).expanduser()
    try:
        if path.stat().st_size > MAX_IMPORT_BYTES:
            raise _bad(f"{path.name} is larger than {MAX_IMPORT_BYTES // 1024 // 1024} MiB")
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise _invalid("FILE_NOT_FOUND", f"{path.name} does not exist.") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _bad(f"{path.name} is not JSON") from exc
    if not isinstance(document, dict) or document.get("format") != FORMAT:
        raise _bad(f"{path.name} is not a debox profile export")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise _bad(f"unsupported schema_version {document.get('schema_version')!r}")
    entries = document.get("profiles")
    if not isinstance(entries, list):
        raise _bad("profiles must be a list")
    names: set[str] = set()
    for i, entry in enumerate(entries):
        where = f"profiles[{i}]"
        if not isinstance(entry, dict):
            raise _bad(f"{where} must be an object")
        for key in ("id", "name", "platform"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise _bad(f"{where}.{key} must be a non-empty string")
        if not PROFILE_NAME.match(entry["name"]):
            raise _bad(f"{where}.name is not a valid profile name")
        if entry["name"] in names:
            raise _bad(f"{where}.name {entry['name']!r} appears twice")
        names.add(entry["name"])
        if entry.get("secret_ref") is not None:
            raise _bad(f"{where}.secret_ref must be null; exports never carry secrets")
        for key in ("environment", "classification", "archived_at"):
            if entry.get(key) is not None and not isinstance(entry[key], str):
                raise _bad(f"{where}.{key} must be a string or null")
        for key in ("tags", "aliases"):
            value = entry.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise _bad(f"{where}.{key} must be a list of strings")
        if not isinstance(entry.get("params", {}), dict):
            raise _bad(f"{where}.params must be an object")
    return entries


def import_profiles(
    store: ProfileStore,
    entries: list[dict[str, Any]],
    *,
    on_conflict: str | None,
    check_params: Callable[[str, Any], dict[str, Any]],
) -> dict[str, Any]:
    """Validate everything, report conflicts, then apply in one transaction."""
    if on_conflict is not None and on_conflict not in ON_CONFLICT:
        raise _invalid("INVALID_PARAMS", f"on_conflict must be one of {', '.join(ON_CONFLICT)}")
    for entry in entries:  # every entry must be valid before anything is written
        entry["params"] = check_params(entry["platform"], entry.get("params", {}))

    report: dict[str, Any] = {
        "added": [],
        "replaced": [],
        "renamed": [],
        "skipped": [],
        "conflicts": [],
        "aliases_skipped": [],
        "rebind_required": [],
    }
    with store.transaction():
        planned = []
        for entry in entries:
            existing = store.lookup(entry["name"]) or store.lookup(entry["id"])
            if existing is not None:
                reason = "name" if existing.name == entry["name"] else "name or id in use"
                report["conflicts"].append(
                    {"name": entry["name"], "existing": existing.name, "reason": reason}
                )
            planned.append((entry, existing))
        if report["conflicts"] and on_conflict is None:
            raise HandlerError(
                ErrorCategory.INVALID_INPUT,
                "IMPORT_CONFLICTS",
                f"{len(report['conflicts'])} profile(s) already exist: "
                f"{', '.join(c['name'] for c in report['conflicts'])}. Nothing was imported; "
                "choose on_conflict skip, rename or replace.",
            )

        for entry, existing in planned:
            if existing is None:
                profile = _add(store, entry, entry["name"], keep_id=True)
                report["added"].append(profile.name)
            elif on_conflict == "skip":
                report["skipped"].append(entry["name"])
                continue
            elif on_conflict == "rename":
                profile = _add(store, entry, _free_name(store, entry["name"]), keep_id=False)
                report["renamed"].append({"from": entry["name"], "to": profile.name})
            else:  # replace: the existing profile keeps its id, aliases and history
                fields = {
                    "platform": entry["platform"],
                    "params": entry["params"],
                    "environment": entry.get("environment"),
                    "classification": entry.get("classification") or "internal",
                    "tags": entry.get("tags", []),
                    "archived_at": entry.get("archived_at"),
                }
                if entry["platform"] != existing.platform:
                    fields["secret_ref"] = None  # a secret for another system is no use
                profile = store.update(existing.id, **fields)
                report["replaced"].append(profile.name)
            if entry.get("rebind_required") and profile.secret_ref is None:
                report["rebind_required"].append(profile.name)
            if existing is None:
                for alias in entry.get("aliases", []):
                    if not store.add_alias(alias, profile.id):
                        report["aliases_skipped"].append(alias)
    return report


def _add(store: ProfileStore, entry: dict[str, Any], name: str, *, keep_id: bool) -> Profile:
    profile = store.add(
        name,
        entry["platform"],
        entry["params"],
        environment=entry.get("environment"),
        classification=entry.get("classification") or "internal",
        tags=entry.get("tags", []),
        profile_id=entry["id"] if keep_id else None,
    )
    if entry.get("archived_at"):
        profile = store.update(profile.id, archived_at=entry["archived_at"])
    return profile


def _free_name(store: ProfileStore, name: str) -> str:
    base = name[:55]
    for n in range(1, 1000):
        candidate = f"{base}-imported" if n == 1 else f"{base}-imported-{n}"
        if store.lookup(candidate) is None:
            return candidate
    raise _invalid("PROFILE_EXISTS", f"No free name for {name!r}.")


def _bad(detail: str) -> HandlerError:
    return _invalid("BAD_IMPORT", f"Cannot import: {detail}.")


def _invalid(code: str, message: str) -> HandlerError:
    return HandlerError(ErrorCategory.INVALID_INPUT, code, message)
