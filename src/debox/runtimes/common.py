"""What the runtimes module's operations share (`handlers`, `maintenance`, `ensure`): its
names, the params every runtime operation takes, the plugin catalog, and how a runtime is said
to a person (its size, a progress line, a row's summary, a failure's code)."""

from __future__ import annotations

import difflib
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from debox.core.checkout import checkout
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.names import SEGMENT, is_reserved, slug
from debox.core.params import Params
from debox.runtimes.catalog import RuntimeCatalog, RuntimeRow
from debox.runtimes.plugins import Catalog, plugin_catalog

MODULE_NAME = "runtimes"
STORE = f"{MODULE_NAME}/store"  # the package store every runtime installs from
ARTIFACT_TYPE = "runtime"

NAME_RULE = (
    "NAME is the runtime's folder, runtimes/NAME: up to 100 of a-z, 0-9, '_', '.' and '-', "
    "starting with a letter or digit; not 'store' (the package store's) and no Windows "
    "device name (con, nul, aux, com1...)"
)


def check_name(name: str) -> None:
    """A runtime's name is its scope's last segment, so it follows storage's segment rule;
    checked before anything is made."""
    if SEGMENT.fullmatch(name) and not is_reserved(name) and name != "store":
        return
    if name.lower() == "store":
        why = "it is the package store's name"
    elif is_reserved(name):
        why = "it is a Windows device name"
    else:
        why = "it breaks the rule"
    fix = slug(name)
    usable = SEGMENT.fullmatch(fix) and not is_reserved(fix) and fix not in ("store", name)
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "INVALID_NAME",
        f"{name!r} can't name a runtime: {why}",
        f"{NAME_RULE}; "
        + (
            f"try {fix!r}: debox runtimes create {fix}"
            if usable
            else "e.g. debox runtimes create dev"
        ),
    )


# Several names: on the CLI one word each (FEATURES) or a repeated flag (--kit a --kit b).
Names = tuple[str, ...] | list[str]

# The code a runtime's row records while it is removed: broken, so no call picks it. A remove
# that stops part-way (killed, or failed once its folder may have moved) leaves it so: calls
# and changes refuse the runtime (`not_being_removed`), and only remove (or gc) finishes it.
REMOVING = "REMOVING"

RUNTIME_ARG = {"help": "The runtime's name.", "positional": True, "complete": ARTIFACT_TYPE}
FEATURES_HELP = "Features to install, e.g. db[oracle] dataset (see debox runtimes plugins)."


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str = field(metadata=RUNTIME_ARG)


def timestamp() -> str:
    """Now, as the catalog records it."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def progress(name: str, what: str) -> None:
    """One line on stderr saying what is done to runtime `name`, and why, or what it waits
    for: `runtime default: installing db[oracle] (first use)`."""
    print(f"runtime {name}: {what}", file=sys.stderr, flush=True)


UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def human_size(count: int) -> str:
    """Bytes as people read them: 512 B, 3.0 MiB, 1.2 GiB."""
    size, unit = float(count), 0
    while size >= 1024 and unit < len(UNITS) - 1:
        size, unit = size / 1024, unit + 1
    return f"{count} B" if unit == 0 else f"{size:.1f} {UNITS[unit]}"


def failure_code(exc: BaseException) -> str:
    """The code a runtime's row records for a change that failed with `exc`: the error's own
    code, the one its run records for a bug (UNEXPECTED_ERROR), or INTERRUPTED (Ctrl-C)."""
    if isinstance(exc, DeboxError):
        return exc.code
    return "UNEXPECTED_ERROR" if isinstance(exc, Exception) else "INTERRUPTED"


def not_found(cat: RuntimeCatalog, name: str) -> DeboxError:
    near = difflib.get_close_matches(name, [r.name for r in cat.all()], n=1)
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "RUNTIME_NOT_FOUND",
        f"no runtime {name!r}",
        (f"Did you mean {near[0]}? " if near else "")
        + f"Make it: debox runtimes create {name}; see them all: debox runtimes list",
    )


def not_being_removed(row: RuntimeRow) -> RuntimeRow:
    """`row`, unless a remove of it is running or stopped part-way (REMOVING):
    RUNTIME_BEING_REMOVED. Rebuilding one would fail once its folder is in the trash (and
    lose the mark), or bring back one its owner asked to remove; its row is left as it is."""
    if row.last_error_code != REMOVING:
        return row
    raise DeboxError(
        ErrorCategory.CONFLICT,
        "RUNTIME_BEING_REMOVED",
        f"runtime {row.name} is being removed, or a remove of it stopped part-way",
        "If a remove is running, wait for it; otherwise finish it: "
        f"debox runtimes remove {row.name} (debox runtimes gc finishes it too)",
    )


def summary(row: RuntimeRow) -> dict[str, Any]:
    """What a report says about runtime `row`."""
    keep = ("name", "scope", "status", "features", "packages", "built_at", "expires_at")
    return {k: v for k, v in row.to_dict().items() if k in keep}


def plugins(*, internal: bool = True) -> Catalog:
    """The checkout's processors; by default internal ones too: a runtime may install any of
    them."""
    return plugin_catalog(checkout(), internal=internal)
