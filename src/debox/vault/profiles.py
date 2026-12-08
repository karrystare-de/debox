"""The rules of a connection profile (ported from the old vault's `profiles.py`): its name, its
settings (never a secret), its tag and classification, which session environment may use it,
and the environment variables a project gets from it.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import SECRET_KEY
from debox.core.tenant import check_name
from debox.vault.catalog import ProfileRow, VaultCatalog

PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SETTING_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")  # a project's <PREFIX>_<SETTING>
SCALARS = (str, int, float, bool)
LEVELS: tuple[Classification, ...] = ("public", "internal", "confidential", "restricted")
DEFAULT_CLASSIFICATION: Classification = "internal"
ADD_HINT = "debox vault add NAME --platform PLATFORM"


def timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _invalid(code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, code, message, hint)


def check_profile_name(name: str) -> str:
    if not PROFILE_NAME.fullmatch(name):
        raise _invalid(
            "INVALID_NAME",
            f"{name!r} can't name a profile",
            "A profile's name is 1-64 letters, digits, '_', '.' or '-', starting with a letter "
            "or digit, e.g. erp-prod.",
        )
    return name


def check_tag(tag: str | None) -> str | None:
    """A profile's tag is an environment name (the tenant name rule); '' or None: untagged."""
    return check_name(tag, "environment") if tag else None


def check_settings(settings: Mapping[str, Any]) -> dict[str, Any]:
    """Settings a profile may keep: names, scalar values, and nothing that looks like a secret
    (SECRET_IN_SETTINGS: secrets go to the store, `--secret`). Errors name keys, never values."""
    secrets = sorted(k for k in settings if SECRET_KEY.fullmatch(k))
    if secrets:
        raise _invalid(
            "SECRET_IN_SETTINGS",
            f"settings never hold a secret, and {', '.join(secrets)} looks like one",
            "Give the secret with --secret - (typed hidden; in Python: secret=...), which the "
            "vault keeps in the OS keyring, and leave it out of the settings.",
        )
    by_variable: dict[str, list[str]] = {}
    for k in settings:
        by_variable.setdefault(k.upper(), []).append(k)
    twins = [sorted(names) for names in by_variable.values() if len(names) > 1]
    if twins:
        first = twins[0]
        raise _invalid(
            "SETTING_NAME_CLASH",
            "settings "
            + " and ".join(f"`{k}`" for k in first)
            + " differ only in case, and would both be one variable",
            f"Keep one: both become <PREFIX>_{first[0].upper()}. To rename a profile's "
            "setting, remove the old name in the same edit: --settings OLD=null --settings "
            "NEW=VALUE.",
        )
    bad = sorted(k for k in settings if not SETTING_NAME.fullmatch(k))
    if bad:
        raise _invalid(
            "INVALID_PARAMS",
            f"setting names must be letters, digits and _: {', '.join(map(repr, bad))}",
            "Name each setting like host or service_name: a project gets it as the variable "
            "<PREFIX>_<SETTING>.",
        )
    nested = sorted(k for k, v in settings.items() if not isinstance(v, SCALARS))
    if nested:
        raise _invalid(
            "INVALID_PARAMS",
            f"settings take one text, number or true/false each, not: {', '.join(nested)}",
            "Give each setting one value, e.g. --settings host=db1 --settings port=1521.",
        )
    return dict(settings)


def merged(old: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """`old` with `changes` applied: a key with None is removed (`vault.edit`)."""
    out = {**old, **changes}
    return {k: v for k, v in out.items() if v is not None}


def default_classification(
    tag: str | None, by_environment: Mapping[str, Classification]
) -> Classification:
    return by_environment.get(tag, DEFAULT_CLASSIFICATION) if tag else DEFAULT_CLASSIFICATION


def stricter(a: Classification, b: Classification) -> Classification:
    return a if LEVELS.index(a) >= LEVELS.index(b) else b


def check_environment(row: ProfileRow, environment: str | None) -> ProfileRow:
    """`row`, if a session with `environment` may use it: an untagged profile resolves in every
    session, a tagged one only in a session of its environment (running against `prod` is a
    deliberate choice). PROFILE_WRONG_ENVIRONMENT otherwise."""
    if row.environment is None or row.environment == environment:
        return row
    session = f"this session's is {environment!r}" if environment else "this session has none"
    tag = row.environment
    raise DeboxError(
        ErrorCategory.PERMISSION,
        "PROFILE_WRONG_ENVIRONMENT",
        f"profile {row.name!r} is for environment {tag!r}, and {session}",
        f"Run it in that environment on purpose: --environment {tag} (in Python: "
        f"debox.session(environment={tag!r}), or set DEBOX_ENVIRONMENT={tag}).",
    )


def find(cat: VaultCatalog, name: str) -> ProfileRow:
    """The active profile `name`; PROFILE_ARCHIVED or PROFILE_NOT_FOUND (with a close name)."""
    row = cat.active(name)
    if row is not None:
        return row
    gone = cat.archived(name)
    if gone is not None:
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "PROFILE_ARCHIVED",
            f"profile {name!r} was archived ({gone.archived_at})",
            f"Add it again to use the name: debox vault add {name} --platform {gone.platform}",
        )
    near = difflib.get_close_matches(name, cat.names(), n=1)
    raise DeboxError(
        ErrorCategory.NOT_FOUND,
        "PROFILE_NOT_FOUND",
        f"no profile {name!r}",
        (f"Did you mean {near[0]!r}? " if near else "")
        + f"See them: debox vault list; add one: {ADD_HINT}",
    )


def summary(row: ProfileRow) -> dict[str, Any]:
    """What a report says about a profile: never its secret, only whether it has one."""
    keep = (
        "name",
        "platform",
        "environment",
        "classification",
        "settings",
        "connector",
        "has_secret",
        "id",
        "artifact_id",
        "created_at",
        "updated_at",
    )
    data = row.to_dict()
    return {k: data[k] for k in keep}


def env_text(value: Any) -> str:
    """A setting as an environment variable's text (true/false for a boolean)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def env_clash(variable: str, first: tuple[str, str], second: tuple[str, str]) -> DeboxError:
    """SECRET_ENV_CLASH: two (prefix, profile) pairs give the same variable; never a value."""
    (p1, n1), (p2, n2) = first, second
    return _invalid(
        "SECRET_ENV_CLASH",
        f"variable {variable} would come from both {p1} (profile {n1!r}) and {p2} (profile {n2!r})",
        "Change a prefix in the project's [tool.debox.secrets] (then approve again: debox "
        "storage approve_secrets SCOPE), or rename the setting, so each variable comes from "
        "one profile.",
    )


def secret_env(prefix: str, row: ProfileRow, secret: str | None) -> dict[str, str]:
    """A project's variables from one profile: `<PREFIX>_<SETTING>` (the setting's name in
    upper case) for each setting, and `<PREFIX>_SECRET` when it has a secret."""
    env = {f"{prefix}_{k.upper()}": env_text(v) for k, v in row.settings.items()}
    if secret is not None:
        env[f"{prefix}_SECRET"] = secret
    return env
