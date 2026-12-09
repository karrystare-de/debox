"""Storage's module config and what a lake or project is created with (ported from main)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from debox.core.config import Classification, Config, ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.storage.uv import UvRunner

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
TASK_NAME = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
PYTHON = re.compile(r"^3\.\d{1,2}$")
SURROGATE = re.compile("[\ud800-\udfff]")
# System variables `storage run` passes through to a project (Task 11); a project can't set them.
ENV_ALLOW = frozenset(
    {
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
        "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "APPDATA", "LOCALAPPDATA",
        # network settings uv needs behind a proxy or mirror (any case: http_proxy too)
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL", "UV_DEFAULT_INDEX",
        "UV_INDEX", "UV_NATIVE_TLS", "UV_CACHE_DIR",
    }
)  # fmt: skip
# Prefixes a project may not set: debox's own, uv's, and what changes how Python or the
# dynamic loader starts (PYTHONPATH, LD_PRELOAD, DYLD_INSERT_LIBRARIES...).
RESERVED_PREFIXES = ("DEBOX_", "UV_", "PYTHON", "LD_", "DYLD_")


@dataclass(frozen=True, kw_only=True)
class StorageConfig(ModuleConfig):
    trash_days: int = 7
    open_warn_days: int = 14
    max_copy_bytes: int = 10 * 2**30  # storage.copy_in copies at most this many bytes
    # In a terminal, storage.copy_in asks before copying more; progress shows above an eighth.
    copy_warn_bytes: int = 2**30
    # How the environment operations run uv: None finds uv on PATH. Set from Python only
    # (a test's fake): JSON and the CLI can't give an object with a `run` method.
    uv: UvRunner | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, kw_only=True)
class LakeConfig(Config):
    alias: str | None = None
    classification: Classification | None = None
    purpose: str | None = None


@dataclass(frozen=True, kw_only=True)
class ProjectConfig(Config):
    python: str = "3.12"
    dependencies: tuple[str, ...] = ()
    tasks: Mapping[str, str] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    secrets: Mapping[str, str] = field(default_factory=dict)  # env prefix -> vault profile
    purpose: str | None = None
    classification: Classification | None = None

    def __post_init__(self) -> None:
        if isinstance(self.dependencies, list):  # JSON from the CLI or a notebook
            object.__setattr__(self, "dependencies", tuple(self.dependencies))
        super().__post_init__()
        if not PYTHON.fullmatch(self.python):
            raise _invalid("python must look like 3.12", "Set `python` to e.g. 3.12.")
        if not all(d.strip() for d in self.dependencies):
            raise _invalid("dependencies must be non-empty requirement strings", 'e.g. ["polars"]')
        object.__setattr__(self, "dependencies", tuple(d.strip() for d in self.dependencies))
        for label, table, pattern in (
            ("tasks", self.tasks, TASK_NAME),
            ("env", self.env, ENV_NAME),
            ("secrets", self.secrets, ENV_NAME),
        ):
            for key in table:
                if not pattern.fullmatch(key):
                    raise _invalid(
                        f"{label} name {key!r} is not valid",
                        f"{label} names match {pattern.pattern}",
                    )
        check_env_names(self.env, self.secrets)
        texts = (self.purpose or "", *self.dependencies, *self.tasks.values())
        texts += (*self.env.values(), *self.secrets.values())
        if any(SURROGATE.search(t) for t in texts):
            raise _invalid("text must be valid Unicode (no lone surrogates)", "Fix the text.")


def check_env_names(env: Mapping[str, str], secrets: Mapping[str, str]) -> None:
    """Names a project may set: not `RESERVED_PREFIXES` (`DEBOX_*`, `UV_*`...) or the passed-through
    system ones, and no secret prefix that could overwrite another name."""
    for name in [*env, *secrets]:
        if name.upper().startswith(RESERVED_PREFIXES) or name.upper() in ENV_ALLOW:
            raise _invalid(f"{name} is reserved", "Choose another variable name.")
    for prefix in secrets:  # a prefix makes <PREFIX>_<KEY> names: check what they can become
        start = prefix.upper() + "_"
        if any(r.startswith(start) or start.startswith(r) for r in RESERVED_PREFIXES) or any(
            name.startswith(start) for name in ENV_ALLOW
        ):
            raise _invalid(f"secret prefix {prefix} could set reserved variables", "Rename it.")
        clash = [n for n in [*env, *secrets] if n != prefix and n.upper().startswith(start)]
        if clash:
            raise _invalid(
                f"secret prefix {prefix} would overwrite {', '.join(clash)}",
                "Rename the prefix or the variables.",
            )


def toml_str(value: str) -> str:
    """A TOML basic string. JSON escaping is TOML-compatible except for DEL, which TOML
    requires escaped too."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def lake_toml(row: Mapping[str, Any]) -> str:
    lines = ["# Written by debox: this folder is a lake. Change it with debox storage mark."]
    lines += [f"{k} = {toml_str(row[k])}" for k in ("alias", "classification", "purpose") if row[k]]
    return "\n".join(lines) + "\n"


def _invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_CONFIG", message, hint)
