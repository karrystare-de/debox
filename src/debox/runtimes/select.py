"""Choosing a runtime for a call (the runtimes spec, "Choosing a runtime"). Pure: it reads
the catalog's rows and changes nothing; `ensure.ensure_runtime` acts on the choice.

A feature is a plugin with its extras (`db[oracle]`). A runtime has a feature when it has the
plugin and each of its extras, so `db[oracle]` has `db`, and `db[oracle,postgres]` needs
both extras (`units`)."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from debox.core.checkout import feature_text, split_feature
from debox.runtime.planner import debox_version
from debox.runtimes.catalog import RuntimeRow

AUTO = "auto-"  # the runtimes made for features that can't share `default`

Unit = tuple[str, str]  # (plugin, extra); "" is the plugin itself


@dataclass(frozen=True)
class Choice:
    """The runtime a call runs in: `install` is what it lacks, `create` that it is missing."""

    name: str
    install: tuple[str, ...]
    create: bool


def units(features: Iterable[str]) -> frozenset[Unit]:
    """Each plugin, and each of its extras, that `features` name."""
    out: set[Unit] = set()
    for text in features:
        plugin, extras = split_feature(text)
        out |= {(plugin, ""), *((plugin, x) for x in extras)}
    return frozenset(out)


def features_of(have: Iterable[Unit]) -> tuple[str, ...]:
    """Units as features, one per plugin with its extras, sorted: db, db[oracle] -> db[oracle]."""
    extras: dict[str, set[str]] = {}
    for plugin, extra in have:
        extras.setdefault(plugin, set()).update({extra} - {""})
    return tuple(sorted(feature_text(p, x) for p, x in extras.items()))


def lacking(needed: Iterable[str], have: Iterable[str]) -> tuple[str, ...]:
    """What a runtime with features `have` must install to have `needed`."""
    return features_of(units(needed) - units(have))


def expired(row: RuntimeRow, now: datetime) -> bool:
    if row.status == "expired":
        return True
    if row.expires_at is None:
        return False
    at = datetime.fromisoformat(row.expires_at)
    return (at if at.tzinfo else at.replace(tzinfo=UTC)) <= now


def fits(row: RuntimeRow, needed: frozenset[Unit], now: datetime, version: str) -> bool:
    """Ready, not expired, built for main's debox, not a pipeline's own, and holding every
    feature: a call can run in it as it is."""
    return (
        row.status == "ready"
        and row.made_by != "pipeline"
        and row.debox_version == version
        and not expired(row, now)
        and needed <= units(row.features)
    )


def _last_used(row: RuntimeRow) -> float:
    """Sorts the most recently used first, one never used last."""
    if row.last_used_at is None:
        return math.inf
    return -datetime.fromisoformat(row.last_used_at).timestamp()


def select(
    features: frozenset[str], rows: Sequence[RuntimeRow], *, default: str, now: datetime
) -> Choice:
    """A runtime that has every feature already, preferring `default`, then the fewest extra
    features, then the most recently used; else `default`, with what it lacks to install
    (created when missing, with nothing but debox). Pipeline runtimes are never chosen."""
    needed = units(features)
    version = debox_version()
    found = [r for r in rows if fits(r, needed, now, version)]
    if found:

        def rank(r: RuntimeRow) -> tuple[bool, int, float, str]:
            return (r.name != default, len(units(r.features) - needed), _last_used(r), r.name)

        return Choice(min(found, key=rank).name, (), False)
    have = next((r for r in rows if r.name == default), None)
    return Choice(default, lacking(features, have.features if have else ()), have is None)


def auto_name(features: Iterable[str]) -> str:
    """The runtime made for `features` when they can't share `default` (ENV_CONFLICT):
    `auto-` and the first 8 hex digits of the SHA-256 of the sorted features, one per line."""
    text = "\n".join(features_of(units(features)))
    return AUTO + hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
