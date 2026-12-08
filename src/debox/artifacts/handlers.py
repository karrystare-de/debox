"""Artifact registry operations.

Owner-only operations (`register`, `rename`, `remove`, `set_classification`) need
`request.caller` to be the module that registered the artifact; they are module-only
(hidden). Everything else is open to anyone in the tenant. Run history keeps ids and counts
only: names, descriptions and tags are user text."""

from __future__ import annotations

import difflib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from debox.artifacts.catalog import ArtifactCatalog
from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params
from debox.dispatch import Handler, Outcome, Request

Level = Literal["public", "internal", "confidential", "restricted"]
ArtifactStatus = Literal["active", "archived", "superseded"]
LinkType = Literal[
    "explains",
    "supports",
    "references",
    "derived_from",
    "produced_by",
    "depends_on",
    "part_of",
    "supersedes",
    "related_to",
]
# storage scope kind -> artifact type (doctor re-registers scopes from storage.list)
SCOPE_TYPES = {"folder": "scope", "module": "scope", "project": "project", "lake": "lake"}
RUN = "run:"
STORAGE = "storage"
RECENT_RUNS = 500  # shortcut: recent scans this many runs; upgrade to an index if it misses

_ID = {
    "help": "Artifact id, its first characters, or a unique name (or @last).",
    "positional": True,
    "complete": "artifact",
}
_TAGS = {"help": "Tags: one word each, comma-separated (a,b) or a JSON list.", "positional": True}
_REPAIR = "Run: debox artifacts doctor --repair"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _err(category: ErrorCategory, code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(category, code, message, hint)


def _invalid(message: str, hint: str) -> DeboxError:
    return _err(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)


def _check_text(value: str, what: str, limit: int) -> str:
    text = value.strip()
    if not text or len(text) > limit or any(ord(c) < 32 for c in text):
        raise _invalid(
            f"{what} must be 1-{limit} characters on one line",
            f"Pass a shorter {what} without line breaks.",
        )
    return text


def _tags(value: list[str] | str) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.lstrip().startswith("[") else value.split(",")
        except ValueError:
            raise _invalid("tags are not a JSON list", 'Pass a, b or ["a", "b"].') from None
    if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
        raise _invalid("tags must be text", 'Pass a, b or ["a", "b"].')
    out: list[str] = []
    for t in (t.strip() for t in value):
        if t and t.casefold() not in {x.casefold() for x in out}:
            out.append(_check_text(t.replace(",", " "), "a tag", 50))
    if not out:
        raise _invalid("no tags given", "Pass one or more tags, e.g. --tags finance,q3")
    return out


def _row(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "tags": json.loads(row["tags"])}


def _label(row: dict[str, Any]) -> str:
    return f"{row['id']} ({row['type']} {row['name']})"


def resolve(cat: ArtifactCatalog, ref: str) -> dict[str, Any]:
    """An artifact by id, a unique first part of its id, or a unique name."""
    key = ref.strip()
    if not key:
        raise _invalid("the artifact id is empty", "Pass an id (debox artifacts find) or @last.")
    up = key.upper()
    if row := cat.one("SELECT * FROM artifacts WHERE id = ?", (up,)):
        return row
    rows = cat.rows(
        "SELECT * FROM artifacts WHERE substr(id, 1, ?) = ? ORDER BY id DESC LIMIT 6",
        (len(up), up),
    )
    if not rows:
        rows = cat.rows("SELECT * FROM artifacts WHERE name = ? ORDER BY id DESC LIMIT 6", (key,))
        active = [r for r in rows if r["status"] == "active"]
        rows = active if len(active) == 1 else rows
    if len(rows) == 1:
        return rows[0]
    if rows:
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "ARTIFACT_ID_AMBIGUOUS",
            f"several artifacts match {ref!r}",
            f"Type more of the id; it matches {', '.join(_label(r) for r in rows[:5])}.",
        )
    names = [r["name"] for r in cat.rows("SELECT DISTINCT name FROM artifacts")]
    near = difflib.get_close_matches(key, names, n=1)
    raise _err(
        ErrorCategory.NOT_FOUND,
        "ARTIFACT_NOT_FOUND",
        f"no artifact {ref!r} in this tenant",
        (f"Did you mean `{near[0]}`? " if near else "") + "Find them: debox artifacts find",
    )


def live_scopes(context: Any) -> list[dict[str, Any]]:
    """Storage's scopes (child dispatch), or none when storage is not registered."""
    if not any(o.name == "storage.list" for o in context.dispatcher.operations()):
        return []
    scopes = context.dispatch("storage.list").report["scopes"]
    return [s for s in scopes if s["kind"] in SCOPE_TYPES]  # runtime, store, temp: none here


def _owned(row: dict[str, Any], caller: str | None) -> None:
    if caller != row["module"]:
        raise _err(
            ErrorCategory.PERMISSION,
            "NOT_OWNER",
            f"{row['type']} {row['name']!r} belongs to the {row['module']} module",
            f"Change it through the {row['module']} module's operations "
            f"(debox {row['module']} --help); tags, descriptions, status and links are open "
            "to everyone (debox artifacts tag|describe|set_status|link).",
        )


def _write(cat: ArtifactCatalog, sql: str, args: tuple, row: dict[str, Any] | None = None) -> None:
    """A write that may clash with an active artifact's name."""
    try:
        cat.execute(sql, args)
    except sqlite3.IntegrityError:
        raise _exists(cat, row) from None


def _clash(cat: ArtifactCatalog, type_: str, name: str) -> dict[str, Any] | None:
    return cat.one(
        "SELECT * FROM artifacts WHERE type = ? AND name = ? AND status = 'active'",
        (type_, name),
    )


def _exists(cat: ArtifactCatalog, row: dict[str, Any] | None) -> DeboxError:
    other = _clash(cat, row["type"], row["name"]) if row else None
    if other is None:
        hint = "Pick another name, or archive the other one: debox artifacts set_status ID archived"
    else:
        hint = (
            f"{other['id']} has that name. Pick another name, or archive it: "
            f"debox artifacts set_status {other['id']} archived"
        )
        if other["module"] == "storage":
            hint += "; if its scope is gone: debox artifacts doctor --repair"
    what = f"{row['type']} {row['name']!r}" if row else "artifact with that name"
    return _err(ErrorCategory.CONFLICT, "ARTIFACT_EXISTS", f"an active {what} already exists", hint)


def _set(cat: ArtifactCatalog, aid: str, **changes: Any) -> None:
    row = cat.one("SELECT * FROM artifacts WHERE id = ?", (aid,))
    sets = ", ".join(f"{k} = ?" for k in changes)
    _write(
        cat,
        f"UPDATE artifacts SET {sets}, updated_at = ? WHERE id = ?",
        (*changes.values(), _now(), aid),
        {**row, **changes},
    )


def _supersede(cat: ArtifactCatalog, old: str, new: str | None) -> None:
    """Keep `old.superseded_by` and the `new supersedes old` link in step (None: undo)."""
    cat.execute("DELETE FROM links WHERE type = 'supersedes' AND target = ?", (old,))
    if new is None:
        return
    seen, at = {new}, new
    while at := (cat.one("SELECT superseded_by FROM artifacts WHERE id = ?", (at,)) or {}).get(
        "superseded_by"
    ):
        if at == old or at in seen:
            raise _err(
                ErrorCategory.CONFLICT,
                "SUPERSEDES_CYCLE",
                f"{new} is itself superseded by {old} (directly or through a chain)",
                f"Reactivate one first: debox artifacts set_status {new} active",
            )
        seen.add(at)
    cat.execute(
        "INSERT INTO links (id, source_id, type, target, created_at) "
        "VALUES (?, ?, 'supersedes', ?, ?)",
        (new_id(), new, old, _now()),
    )


# -- params ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class IdParams(Params):
    id: str = field(metadata=_ID)


@dataclass(frozen=True, kw_only=True)
class RegisterParams(Params):
    type: str = field(metadata={"help": "One of the calling module's artifact types."})
    name: str = field(metadata={"help": "Unique per type among active artifacts."})
    workspace: str = field(default="main", metadata={"help": "`main` or a project scope."})
    description: str | None = field(default=None, metadata={"help": "What it is."})
    classification: Level | None = field(default=None, metadata={"help": "Data level."})
    tags: list[str] | None = field(
        default=None,
        metadata={"help": "Tags, one word each, checked as artifacts.tag checks them."},
    )
    id: str | None = field(
        default=None, metadata={"help": "Use this id (storage: the scope's).", "internal": True}
    )


@dataclass(frozen=True, kw_only=True)
class RenameParams(Params):
    id: str = field(metadata=_ID)
    name: str = field(metadata={"help": "New name."})


@dataclass(frozen=True, kw_only=True)
class ClassifyParams(Params):
    id: str = field(metadata=_ID)
    level: Level | None = field(
        metadata={"help": "public|internal|confidential|restricted (None clears it)."}
    )


@dataclass(frozen=True, kw_only=True)
class GetParams(Params):
    id: str | None = field(default=None, metadata=_ID)
    type: str | None = field(
        default=None, metadata={"help": "With --name: its type.", "complete": "artifact_type"}
    )
    name: str | None = field(default=None, metadata={"help": "Exact name (with or without type)."})


@dataclass(frozen=True, kw_only=True)
class FindParams(Params):
    type: str | None = field(
        default=None, metadata={"help": "Only this type.", "complete": "artifact_type"}
    )
    name: str | None = field(
        default=None, metadata={"help": "Part of the name, any case (--exact: the whole name)."}
    )
    exact: bool = field(
        default=False,
        metadata={"help": "Match --name exactly, case too: the name it was registered with."},
    )
    tags: list[str] | str = field(default_factory=list, metadata={"help": "Has all these tags."})
    text: str | None = field(
        default=None, metadata={"help": "Text in name, description or tags, any case."}
    )
    status: ArtifactStatus | Literal["all"] = field(
        default="active", metadata={"help": "Only this status (default active), or all."}
    )
    limit: int = field(default=100, metadata={"help": "At most this many (default 100)."})


@dataclass(frozen=True, kw_only=True)
class RecentParams(Params):
    type: str | None = field(
        default=None,
        metadata={"help": "Only these types (comma-separated).", "complete": "artifact_type"},
    )
    limit: int = field(default=10, metadata={"help": "At most this many (default 10)."})


@dataclass(frozen=True, kw_only=True)
class RelatedParams(Params):
    id: str = field(metadata=_ID)
    direction: Literal["both", "out", "in"] = field(
        default="both", metadata={"help": "out: its links, in: links to it, or both."}
    )
    depth: int = field(default=1, metadata={"help": "Follow links this many steps (1-5)."})


@dataclass(frozen=True, kw_only=True)
class TagParams(Params):
    id: str = field(metadata=_ID)
    tags: list[str] | str = field(metadata=_TAGS)


@dataclass(frozen=True, kw_only=True)
class DescribeParams(Params):
    id: str = field(metadata=_ID)
    text: str = field(metadata={"help": "The description ('' clears it).", "positional": True})


@dataclass(frozen=True, kw_only=True)
class StatusParams(Params):
    id: str = field(metadata=_ID)
    status: ArtifactStatus = field(
        metadata={
            "help": "active, archived or superseded. Anything but superseded drops the "
            "supersedes link to it; storage trash archives and restore sets active again.",
            "positional": True,
        }
    )
    superseded_by: str | None = field(
        default=None,
        metadata={"help": "The artifact replacing it (for superseded).", "complete": "artifact"},
    )


@dataclass(frozen=True, kw_only=True)
class LinkParams(Params):
    source: str = field(metadata=_ID)
    type: LinkType = field(metadata={"help": "How source relates to target.", "positional": True})
    target: str = field(
        metadata={
            "help": "An artifact (id, prefix or name) or run:RUN_ID.",
            "positional": True,
            "complete": "artifact",
        }
    )


@dataclass(frozen=True, kw_only=True)
class UnlinkParams(Params):
    link_id: str = field(
        metadata={
            "help": "Link id or its first characters (debox artifacts related ID), or the "
            "source artifact when TYPE and TARGET follow.",
            "positional": True,
            "complete": "artifact",
        }
    )
    type: LinkType | None = field(
        default=None, metadata={"help": "With TARGET: the link's type.", "positional": True}
    )
    target: str | None = field(
        default=None,
        metadata={
            "help": "With TYPE: the link's target.",
            "positional": True,
            "complete": "artifact",
        },
    )


@dataclass(frozen=True, kw_only=True)
class DoctorParams(Params):
    repair: bool = field(
        default=False,
        metadata={"help": "Fix what it finds: drop broken links, re-register scopes."},
    )


# -- handlers -------------------------------------------------------------------------


class _Artifacts(Handler):
    module = "artifacts"
    params_cls = IdParams
    safety_tier = "S1"
    history_keys = ("id",)
    touches = True  # the report's `id` is an artifact this run touched

    def on_handle(self, request: Request) -> Outcome:
        with ArtifactCatalog.for_tenant(self.context.tenant) as cat:
            report = self.run(cat, request.params, request)
        warnings = tuple(report.pop("_warnings", ()))
        touched = (report["id"],) if self.touches and "id" in report else ()
        return Outcome(report=report, warnings=warnings, artifacts=touched)

    def run(self, cat: ArtifactCatalog, p: Any, r: Request) -> dict[str, Any]:
        raise NotImplementedError


class Register(_Artifacts):
    """Register an artifact the calling module made (modules only)."""

    name = "artifacts.register"
    params_cls = RegisterParams
    hidden = True

    def run(self, cat, p, r):
        if r.caller is None:
            raise _err(
                ErrorCategory.PERMISSION,
                "NOT_OWNER",
                "artifacts are registered by the module that makes them",
                "Make it with its module's operation (e.g. debox storage create NAME); tags, "
                "descriptions, status and links are open to everyone.",
            )
        spec = next((m for m in self.context.dispatcher.modules() if m.name == r.caller), None)
        types = spec.artifact_types if spec else ()
        if p.type not in types:
            near = difflib.get_close_matches(p.type, types, n=1)
            raise _invalid(
                f"the {r.caller} module registers no artifact type {p.type!r}",
                (f"Did you mean `{near[0]}`? " if near else "")
                + f"Its types: {', '.join(types) or '(none: set ModuleSpec.artifact_types)'}.",
            )
        name = _check_text(p.name, "name", 200)
        tags = [] if p.tags is None else _tags(p.tags)  # with the row: never registered untagged
        if p.id and r.caller != STORAGE:
            raise _err(
                ErrorCategory.PERMISSION,
                "NOT_OWNER",
                f"only storage registers an artifact under a given id, not {r.caller}",
                "Leave out `id`; register returns the new id.",
            )
        if p.id and (row := cat.one("SELECT * FROM artifacts WHERE id = ?", (p.id,))):
            _owned(row, r.caller)  # registering again is a no-op for its owner
            return {"id": row["id"], "type": row["type"], "note": "already registered"}
        aid = p.id or new_id()
        now = _now()
        _write(
            cat,
            "INSERT INTO artifacts (id, type, module, name, workspace, description, "
            "classification, tags, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                aid,
                p.type,
                r.caller,
                name,
                p.workspace,
                p.description,
                p.classification,
                json.dumps(tags),
                now,
                now,
            ),
            {"type": p.type, "name": name},
        )
        return {"id": aid, "type": p.type, "name": name}


class Rename(_Artifacts):
    """Rename an artifact (its owning module only)."""

    name = "artifacts.rename"
    params_cls = RenameParams
    hidden = True

    def run(self, cat, p, r):
        row = resolve(cat, p.id)
        _owned(row, r.caller)
        _set(cat, row["id"], name=_check_text(p.name, "name", 200))
        return {"id": row["id"], "from": row["name"], "to": p.name.strip()}


class Remove(_Artifacts):
    """Remove an artifact and its links; links to it stay, broken (its owner only)."""

    name = "artifacts.remove"
    hidden = True
    history_keys = ("id", "broken_links", "removed_links")
    touches = False

    def run(self, cat, p, r):
        row = resolve(cat, p.id)
        _owned(row, r.caller)
        with cat.transaction():
            out = cat.one("SELECT count(*) AS n FROM links WHERE source_id = ?", (row["id"],))
            into = cat.one("SELECT count(*) AS n FROM links WHERE target = ?", (row["id"],))
            cat.execute("DELETE FROM links WHERE source_id = ?", (row["id"],))
            cat.execute("DELETE FROM artifacts WHERE id = ?", (row["id"],))
        report = {"id": row["id"], "removed_links": out["n"], "broken_links": into["n"]}
        if into["n"]:
            report["note"] = f"{into['n']} link(s) to it are broken now; {_REPAIR} drops them"
        return report


class SetClassification(_Artifacts):
    """Set an artifact's data level (its owning module only)."""

    name = "artifacts.set_classification"
    params_cls = ClassifyParams
    hidden = True

    def run(self, cat, p, r):
        row = resolve(cat, p.id)
        _owned(row, r.caller)
        _set(cat, row["id"], classification=p.level)
        return {"id": row["id"], "classification": p.level}


class Get(_Artifacts):
    """Show one artifact: by id, id prefix or name, or by --type and --name."""

    name = "artifacts.get"
    params_cls = GetParams
    safety_tier = "S0"
    touches = False

    def run(self, cat, p, r):
        if p.id:
            row = resolve(cat, p.id)
        elif p.name:
            rows = cat.rows(
                "SELECT * FROM artifacts WHERE name = ? AND (? IS NULL OR type = ?) "
                "ORDER BY status = 'active' DESC, id DESC",
                (p.name, p.type, p.type),
            )
            if not rows:
                raise _err(
                    ErrorCategory.NOT_FOUND,
                    "ARTIFACT_NOT_FOUND",
                    f"no {p.type or 'artifact'} named {p.name!r}",
                    "Find them: debox artifacts find --name PART",
                )
            row = rows[0]
        else:
            raise _invalid("which artifact?", "Pass an id (or @last), or --name NAME.")
        counts = cat.one(
            "SELECT (SELECT count(*) FROM links WHERE source_id = ?) AS links_out, "
            "(SELECT count(*) FROM links WHERE target = ?) AS links_in",
            (row["id"], row["id"]),
        )
        return {**_row(row), **counts}


class Find(_Artifacts):
    """Find artifacts by type, name (or --exact name), tags or text, newest change first."""

    name = "artifacts.find"
    params_cls = FindParams
    safety_tier = "S0"
    touches = False

    def run(self, cat, p, r):
        if p.limit < 1:
            raise _invalid(f"limit {p.limit} is below 1", "Pass --limit 1 or more.")
        if p.exact and p.name is None:
            raise _invalid(
                "--exact matches --name exactly, and no name is given",
                "Pass --name NAME with --exact, or leave out --exact.",
            )
        status = None if p.status == "all" else p.status
        exact = p.name if p.exact else None  # in SQL, so newer partial matches never crowd it
        rows = cat.rows(
            "SELECT * FROM artifacts WHERE (? IS NULL OR type = ?) AND (? IS NULL OR status = ?) "
            "AND (? IS NULL OR name = ?) ORDER BY updated_at DESC, id DESC",
            (p.type, p.type, status, status, exact, exact),
        )
        want = {t.casefold() for t in _tags(p.tags)} if p.tags else set()
        out = []
        for row in rows:
            tags = json.loads(row["tags"])
            folded = {t.casefold() for t in tags}
            hay = " ".join([row["name"], row["description"] or "", *tags]).casefold()
            if p.name and p.name.casefold() not in row["name"].casefold():
                continue
            if not want <= folded or (p.text and p.text.casefold() not in hay):
                continue
            out.append(
                {
                    "id": row["id"],
                    "type": row["type"],
                    "name": row["name"],
                    "status": row["status"],
                    "tags": ", ".join(tags),
                    "updated": row["updated_at"][:19].replace("T", " "),
                }
            )
        return {"artifacts": out[: p.limit]}


class Recent(_Artifacts):
    """The active artifacts the latest runs touched, newest first (for @last)."""

    name = "artifacts.recent"
    params_cls = RecentParams
    safety_tier = "S0"
    recorded = False  # resolving @last must not become @last-run
    touches = False

    def run(self, cat, p, r):
        if p.limit < 1:
            raise _invalid(f"limit {p.limit} is below 1", "Pass --limit 1 or more.")
        types = {t.strip() for t in p.type.split(",")} if p.type else None
        runs = self.context.dispatch("runs.recent", limit=RECENT_RUNS).report["runs"]
        seen: dict[str, str] = {}  # artifact id -> the newest run that touched it
        for run in runs:
            for aid in run["artifacts"]:
                seen.setdefault(aid, run["run_id"])
        out = []
        for aid, run_id in seen.items():
            row = cat.one("SELECT * FROM artifacts WHERE id = ?", (aid,))
            if row and row["status"] == "active" and (types is None or row["type"] in types):
                out.append({"id": aid, "type": row["type"], "name": row["name"], "run_id": run_id})
                if len(out) == p.limit:
                    break
        return {"artifacts": out}


class Related(_Artifacts):
    """What an artifact links to and what links to it, as a small tree."""

    name = "artifacts.related"
    params_cls = RelatedParams
    safety_tier = "S0"
    touches = False

    def run(self, cat, p, r):
        if not 1 <= p.depth <= 5:
            raise _invalid(f"depth {p.depth} is not 1-5", "Pass --depth 1 to 5.")
        start = resolve(cat, p.id)
        lines: list[dict[str, Any]] = []
        seen = {start["id"]}

        def walk(aid: str, depth: int) -> None:
            edges = []
            if p.direction in ("out", "both"):
                q = "SELECT * FROM links WHERE source_id = ? ORDER BY id"
                edges += [("->", x, x["target"]) for x in cat.rows(q, (aid,))]
            if p.direction in ("in", "both"):
                q = "SELECT * FROM links WHERE target = ? ORDER BY id"
                edges += [("<-", x, x["source_id"]) for x in cat.rows(q, (aid,))]
            for arrow, link, other in edges:
                info = self.describe(cat, other)
                lines.append(
                    {
                        "link": "  " * (depth - 1) + f"{arrow} {link['type']}",
                        "direction": arrow,
                        "type": link["type"],
                        "id": other,
                        "kind": info["kind"],
                        "name": info["name"],
                        "status": info["status"],
                        "link_id": link["id"],
                    }
                )
                if depth < p.depth and other not in seen and info["kind"] not in ("run", "-"):
                    seen.add(other)
                    walk(other, depth + 1)

        walk(start["id"], 1)
        return {"artifact": _label(start), "links": lines}

    def describe(self, cat: ArtifactCatalog, target: str) -> dict[str, str]:
        if target.startswith(RUN):
            res = self.context.dispatch("runs.show", run_id=target[len(RUN) :], check=False)
            if not res.ok:
                return {"kind": "run", "name": "", "status": "missing"}
            return {"kind": "run", "name": res.report["operation"], "status": res.report["status"]}
        row = cat.one("SELECT type, name, status FROM artifacts WHERE id = ?", (target,))
        if row is None:
            return {"kind": "-", "name": "", "status": "missing"}
        return {"kind": row["type"], "name": row["name"], "status": row["status"]}


class Tag(_Artifacts):
    """Add tags to an artifact."""

    name = "artifacts.tag"
    params_cls = TagParams

    def run(self, cat, p, r):
        row = resolve(cat, p.id)
        tags = json.loads(row["tags"])
        have = {t.casefold() for t in tags}
        tags += [t for t in _tags(p.tags) if t.casefold() not in have]
        _set(cat, row["id"], tags=json.dumps(tags))
        return {"id": row["id"], "tags": tags}


class Untag(_Artifacts):
    """Remove tags from an artifact (any case)."""

    name = "artifacts.untag"
    params_cls = TagParams

    def run(self, cat, p, r):
        row = resolve(cat, p.id)
        drop = {t.casefold() for t in _tags(p.tags)}
        tags = [t for t in json.loads(row["tags"]) if t.casefold() not in drop]
        _set(cat, row["id"], tags=json.dumps(tags))
        return {"id": row["id"], "tags": tags}


class Describe(_Artifacts):
    """Set an artifact's description ('' clears it)."""

    name = "artifacts.describe"
    params_cls = DescribeParams

    def run(self, cat, p, r):
        row = resolve(cat, p.id)
        text = p.text.strip() or None
        if text and len(text) > 2000:
            raise _invalid("the description is over 2000 characters", "Shorten it.")
        _set(cat, row["id"], description=text)
        return {"id": row["id"], "description": text}


class SetStatus(_Artifacts):
    """Archive, supersede or reactivate an artifact."""

    name = "artifacts.set_status"
    params_cls = StatusParams

    def run(self, cat, p, r):
        row = resolve(cat, p.id)
        by = None
        if p.status == "superseded":
            if not p.superseded_by:
                raise _invalid(
                    "superseded needs the artifact that replaces it",
                    f"Pass --superseded-by ID: debox artifacts set_status {row['id']} "
                    "superseded --superseded-by NEW",
                )
            by = resolve(cat, p.superseded_by)["id"]
            if by == row["id"]:
                raise _err(
                    ErrorCategory.INVALID_INPUT,
                    "SELF_LINK",
                    "an artifact cannot supersede itself",
                    "Pass the newer artifact.",
                )
        elif p.superseded_by:
            raise _invalid(
                f"--superseded-by goes with superseded, not {p.status}", "Drop --superseded-by."
            )
        with cat.transaction():
            _set(cat, row["id"], status=p.status, superseded_by=by)
            _supersede(cat, row["id"], by)
        return {"id": row["id"], "status": p.status, "superseded_by": by}


class Link(_Artifacts):
    """Link an artifact to another one or to a run (run:RUN_ID)."""

    name = "artifacts.link"
    params_cls = LinkParams
    history_keys = ("id", "link_id")

    def run(self, cat, p, r):
        source = resolve(cat, p.source)
        if p.target.startswith(RUN):
            if p.type == "supersedes":
                raise _invalid("a run cannot be superseded", "Link supersedes to an artifact.")
            run = self.context.dispatch("runs.show", run_id=p.target[len(RUN) :])
            target = RUN + run.report["run_id"]
        else:
            target = resolve(cat, p.target)["id"]
        if target == source["id"]:
            raise _err(
                ErrorCategory.INVALID_INPUT,
                "SELF_LINK",
                "an artifact cannot link to itself",
                "Pick another target: debox artifacts find",
            )
        report = {"id": source["id"], "type": p.type, "target": target}
        same = cat.one(
            "SELECT id FROM links WHERE source_id = ? AND type = ? AND target = ?",
            (source["id"], p.type, target),
        )
        if same:
            return {**report, "link_id": same["id"], "note": "already linked; nothing changed"}
        with cat.transaction():
            if p.type == "supersedes":  # the link and the target's status go together
                _set(cat, target, status="superseded", superseded_by=source["id"])
                _supersede(cat, target, source["id"])
                link = cat.one(
                    "SELECT id FROM links WHERE type = 'supersedes' AND target = ?", (target,)
                )["id"]
            else:
                link = new_id()
                cat.execute(
                    "INSERT INTO links (id, source_id, type, target, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (link, source["id"], p.type, target, _now()),
                )
        return {**report, "link_id": link}


class Unlink(_Artifacts):
    """Remove one link (ids: debox artifacts related ID)."""

    name = "artifacts.unlink"
    params_cls = UnlinkParams
    history_keys = ("link_id",)

    def run(self, cat, p, r):
        link = self.find(cat, p)
        with cat.transaction():
            cat.execute("DELETE FROM links WHERE id = ?", (link["id"],))
            if link["type"] == "supersedes":  # the target is no longer superseded
                row = cat.one("SELECT * FROM artifacts WHERE id = ?", (link["target"],))
                if row and row["superseded_by"] == link["source_id"]:
                    _set(cat, row["id"], status="active", superseded_by=None)
        return {"id": link["source_id"], "link_id": link["id"]}

    def find(self, cat: ArtifactCatalog, p: UnlinkParams) -> dict[str, Any]:
        if (p.type is None) != (p.target is None):
            raise _invalid("pass both TYPE and TARGET, or neither", "e.g. unlink a supports b")
        if p.type is not None:
            source = resolve(cat, p.link_id)["id"]
            if p.target.startswith(RUN):
                target = RUN + p.target[len(RUN) :].strip().upper()
            else:
                try:
                    target = resolve(cat, p.target)["id"]
                except DeboxError:  # a removed target: its links stay until unlinked
                    target = p.target.strip().upper()
            rows = cat.rows(
                "SELECT * FROM links WHERE source_id = ? AND type = ? AND target = ?",
                (source, p.type, target),
            )
        else:
            key = p.link_id.strip().upper()
            rows = cat.rows(
                "SELECT * FROM links WHERE substr(id, 1, ?) = ? ORDER BY id DESC LIMIT 6",
                (len(key), key),
            )
        if len(rows) == 1:
            return rows[0]
        if rows:
            raise _err(
                ErrorCategory.INVALID_INPUT,
                "LINK_ID_AMBIGUOUS",
                f"several links start with {p.link_id!r}",
                f"Type more of the id; it matches {', '.join(x['id'] for x in rows[:5])}.",
            )
        raise _err(
            ErrorCategory.NOT_FOUND,
            "LINK_NOT_FOUND",
            "no such link",
            "See an artifact's links and their ids: debox artifacts related ID",
        )


class Doctor(_Artifacts):
    """Check the registry: broken links, and storage scopes out of step with their
    artifacts. The plain run lists what --repair would fix."""

    name = "artifacts.doctor"
    params_cls = DoctorParams
    safety_tier = "S0"
    history_keys = ("broken_links", "missing", "stale_names", "inactive", "orphaned")
    touches = False

    def run(self, cat, p, r):
        t = self.context.tenant
        if p.repair and t.archived:
            raise _err(
                ErrorCategory.PERMISSION,
                "TENANT_ARCHIVED",
                f"tenant {t.name!r} is archived; repair would change it",
                f"debox tenant unarchive {t.name}",
            )
        broken = cat.rows(
            "SELECT l.*, a.name AS source FROM links l JOIN artifacts a ON a.id = l.source_id "
            "WHERE substr(l.target, 1, 4) != 'run:' "
            "AND NOT EXISTS (SELECT 1 FROM artifacts b WHERE b.id = l.target) ORDER BY l.id"
        )
        scopes = live_scopes(self.context)
        mine = {
            x["id"]: x for x in cat.rows("SELECT * FROM artifacts WHERE module = ?", (STORAGE,))
        }
        live = {s["id"] for s in scopes}
        found = {
            "missing": [s for s in scopes if s["id"] not in mine],
            "stale": [
                s
                for s in scopes
                if s["id"] in mine
                and (mine[s["id"]]["name"], mine[s["id"]]["classification"])
                != (s["name"], s["classification"])
            ],
            # a live scope is never in the trash, so its artifact should be active
            "inactive": [s for s in scopes if mine.get(s["id"], {}).get("status") == "archived"],
            "orphaned": [
                x for x in mine.values() if x["status"] == "active" and x["id"] not in live
            ],
        }
        report: dict[str, Any] = {
            "artifacts": cat.one("SELECT count(*) AS n FROM artifacts")["n"],
            "broken_links": len(broken),
            "missing": len(found["missing"]),
            "stale_names": len(found["stale"]),
            "inactive": len(found["inactive"]),
            "orphaned": len(found["orphaned"]),
            "broken": [
                {
                    "link_id": x["id"],
                    "source": x["source"],
                    "type": x["type"],
                    "target": x["target"],
                }
                for x in broken
            ],
            "scopes": [
                {"problem": k, "name": x["name"], "id": x["id"]}
                for k, xs in found.items()
                for x in xs
            ],
        }
        if p.repair:
            return {**report, **self.repair(cat, broken, found)}
        messages = {
            "missing": ("ARTIFACT_MISSING", "scope(s) have no artifact"),
            "stale": ("ARTIFACT_STALE", "scope artifact(s) have an old name or level"),
            "inactive": ("ARTIFACT_INACTIVE", "live scope(s) have an archived artifact"),
            "orphaned": ("ARTIFACT_ORPHANED", "active scope artifact(s) have no scope"),
        }
        warnings = [
            Issue(code, f"{len(found[k])} {what}", _REPAIR + " (its `scopes` list shows each one)")
            for k, (code, what) in messages.items()
            if found[k]
        ]
        if broken:
            warnings.insert(
                0,
                Issue(
                    "ARTIFACT_LINKS_BROKEN",
                    f"{len(broken)} link(s) point to removed artifacts",
                    _REPAIR + " (drops them)",
                ),
            )
        report["_warnings"] = warnings
        return report

    def repair(self, cat, broken, found) -> dict[str, Any]:
        now = _now()
        done = {"renamed": 0, "reactivated": 0, "registered": 0}
        clashes = {"name_clashes": 0, "id_clashes": 0}
        with cat.transaction():
            for link in broken:
                cat.execute("DELETE FROM links WHERE id = ?", (link["id"],))
            for x in found["orphaned"]:  # trashed or gone: archiving frees their names
                _set(cat, x["id"], status="archived")
            steps = [
                (
                    "renamed",
                    s,
                    lambda s: _set(
                        cat, s["id"], name=s["name"], classification=s["classification"]
                    ),
                )
                for s in found["stale"]
            ]
            steps += [
                ("reactivated", s, lambda s: _set(cat, s["id"], status="active"))
                for s in found["inactive"]
            ]
            steps += [
                ("registered", s, lambda s: self.insert(cat, s, now)) for s in found["missing"]
            ]
            for key, s, step in steps:
                if key == "registered" and cat.one(
                    "SELECT 1 FROM artifacts WHERE id = ?", (s["id"],)
                ):
                    clashes["id_clashes"] += 1  # another module's artifact has the scope's id
                    continue
                try:
                    step(s)
                    done[key] += 1
                except DeboxError:  # another active artifact has the name
                    clashes["name_clashes"] += 1
        out = {"removed_links": len(broken), "archived": len(found["orphaned"]), **done}
        if any(clashes.values()):
            out.update(clashes)
            out["note"] = (
                f"skipped {clashes['name_clashes']} name clash(es) and {clashes['id_clashes']} "
                "id clash(es); see them with debox artifacts find --name NAME --status all"
            )
        return out

    def insert(self, cat: ArtifactCatalog, s: dict[str, Any], now: str) -> None:
        _write(
            cat,
            "INSERT INTO artifacts (id, type, module, name, description, classification, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                s["id"],
                SCOPE_TYPES[s["kind"]],
                STORAGE,
                s["name"],
                s["purpose"],
                s["classification"],
                now,
                now,
            ),
            {"type": SCOPE_TYPES[s["kind"]], "name": s["name"]},
        )


HANDLERS = (
    Register,
    Rename,
    Remove,
    SetClassification,
    Get,
    Find,
    Recent,
    Related,
    Tag,
    Untag,
    Describe,
    SetStatus,
    Link,
    Unlink,
    Doctor,
)
