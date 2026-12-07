"""A runtime's definition (the runtimes spec, "Environment operations"): `runtime.toml`, the
checkout it installs debox and its plugins from, its features and plain packages, and the
`pyproject.toml` generated from them. Nothing here runs uv; the operations are in
`debox.storage.envs`.

A runtime is `files/runtimes/<name>/`: `runtime.toml` (its whole definition), a generated
`pyproject.toml` (`package = false`, locked for this system only) that installs `debox` (no
extras) and its plugins as editable path installs from the checkout main runs from, `uv.lock`
and `.venv/`. `drift` says whether a runtime still matches the checkout."""

from __future__ import annotations

import difflib
import os
import platform
import re
import sys
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from debox.core.errors import DeboxError, ErrorCategory
from debox.storage import scopes, wheels
from debox.storage.configs import toml_str
from debox.storage.fsutil import replace_file

RUNTIME_TOML = "runtime.toml"
PYPROJECT = "pyproject.toml"
PYTHON = "3.12"
FEATURE = re.compile(r"^([a-z][a-z0-9_-]*)(?:\[([a-z0-9][a-z0-9_,-]*)\])?$")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
INSTALL_HINT = "debox runtimes install NAME FEATURE"


def invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)


def short(scope: str) -> str:
    """A runtime's name, as the runtimes commands take it: runtimes/dev -> dev."""
    return scope.rsplit("/", 1)[-1]


# -- runtime.toml ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RuntimeDef:
    """A runtime's whole definition: reset deletes everything else and rebuilds from it."""

    features: tuple[str, ...] = ()  # plugins with their extras: "db[oracle]", "echo"
    packages: tuple[str, ...] = ()  # plain libraries added by hand: "requests>=2"
    expires_after_days: int | None = None
    built_at: str | None = None  # when it was last built (ISO time, UTC)
    python: str = PYTHON
    source: str = ""  # the checkout it was built from
    plugin_hashes: Mapping[str, str] = field(default_factory=dict)  # plugin -> sha256


def write_runtime_toml(path: Path, d: RuntimeDef) -> None:
    lines = [
        "# Written by debox: this runtime's whole definition. debox runtimes reset rebuilds",
        "# everything else from it; change it with debox runtimes install / uninstall.",
        "features = [" + ", ".join(toml_str(f) for f in d.features) + "]",
        "packages = [" + ", ".join(toml_str(p) for p in d.packages) + "]",
    ]
    if d.expires_after_days is not None:
        lines.append(f"expires_after_days = {d.expires_after_days}")
    if d.built_at is not None:
        lines.append(f"built_at = {toml_str(d.built_at)}")
    lines += [f"python = {toml_str(d.python)}", f"source = {toml_str(d.source)}", ""]
    lines.append("[plugin_hashes]")
    lines += [f"{toml_str(k)} = {toml_str(v)}" for k, v in sorted(d.plugin_hashes.items())]
    replace_file(path, ("\n".join(lines) + "\n").encode("utf-8"))


def read_runtime_toml(path: Path) -> RuntimeDef:
    """The definition in `path`; a runtime nothing was installed in yet has none (empty).
    Fields it does not know are ignored."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return RuntimeDef()
    except (OSError, ValueError) as exc:  # TOMLDecodeError and UnicodeDecodeError too
        raise _bad_runtime_toml(path, f"it is not TOML ({type(exc).__name__})") from None

    def texts(key: str) -> tuple[str, ...]:
        value = data.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise _bad_runtime_toml(path, f"{key} must be a list of strings")
        return tuple(value)

    def text(key: str, default: str | None) -> str | None:
        value = data.get(key, default)
        if value is not None and not isinstance(value, str):
            raise _bad_runtime_toml(path, f"{key} must be a string")
        return value

    days = data.get("expires_after_days")
    if days is not None and (type(days) is not int or days < 1):
        raise _bad_runtime_toml(path, "expires_after_days must be a whole number of days")
    hashes = data.get("plugin_hashes", {})
    if not isinstance(hashes, dict) or not all(isinstance(v, str) for v in hashes.values()):
        raise _bad_runtime_toml(path, "plugin_hashes must map plugin names to strings")
    return RuntimeDef(
        features=texts("features"),
        packages=texts("packages"),
        expires_after_days=days,
        built_at=text("built_at", None),
        python=text("python", PYTHON) or PYTHON,
        source=text("source", "") or "",
        plugin_hashes=dict(hashes),
    )


def _bad_runtime_toml(path: Path, why: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "BAD_RUNTIME_TOML",
        f"{path} can't be read: {why}",
        "runtime.toml is written by debox: undo the change made by hand, or remove the "
        "runtime and create it again (debox runtimes remove NAME, then debox runtimes "
        "create NAME).",
    )


# -- the checkout and its plugins -----------------------------------------------------------


def checkout(start: Path | None = None) -> Path:
    """The source checkout main runs from (`src/debox/storage/envdef.py` lies in it):
    runtimes install debox and its plugins from it, as editable path installs."""
    here = (start or Path(__file__)).resolve()
    root = here.parents[3] if len(here.parents) > 3 else here.parent
    try:
        name = tomllib.loads((root / PYPROJECT).read_text(encoding="utf-8"))["project"]["name"]
    except (OSError, ValueError, KeyError, TypeError):
        name = None
    if name != "debox" or not (root / "uv.lock").is_file() or not (root / "src").is_dir():
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NOT_A_CHECKOUT",
            f"debox runs from {here.parents[1]}, which is not in a source checkout",
            "Runtimes install debox and its plugins from the checkout main runs from: clone "
            "the repository, run uv sync in it, and start debox from that checkout "
            "(run.sh / run.bat).",
        )
    return root


def venv_python(root: Path) -> Path:
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def plugins(ck: Path) -> list[str]:
    folder = ck / "plugins"
    found = folder.iterdir() if folder.is_dir() else ()
    return sorted(p.name for p in found if (p / PYPROJECT).is_file())


@dataclass(frozen=True)
class Feature:
    """A plugin a runtime installs, with the extras named for it (`db[oracle]`)."""

    plugin: str
    extras: tuple[str, ...]  # sorted, without `run` (always installed when declared)
    dist: str  # its distribution: debox-<plugin>
    path: Path  # its folder in the checkout
    declared: tuple[str, ...]  # every extra it has

    @property
    def text(self) -> str:
        return self.plugin + (f"[{','.join(self.extras)}]" if self.extras else "")

    @property
    def lock_extras(self) -> tuple[str, ...]:
        return (("run",) if "run" in self.declared else ()) + self.extras

    @property
    def requirement(self) -> str:
        extras = self.lock_extras
        return self.dist + (f"[{','.join(extras)}]" if extras else "")


def split_feature(text: str) -> tuple[str, frozenset[str]]:
    """`db[oracle,mssql]` -> ("db", {"oracle", "mssql"}); `run` is implied."""
    m = FEATURE.fullmatch(text.strip().lower())
    if m is None:
        raise invalid(
            f"{text!r} is not a feature",
            "A feature is a plugin's name, with its extras in brackets: echo, db[oracle].",
        )
    return m[1], frozenset(x for x in (m[2] or "").split(",") if x and x != "run")


def feature_text(plugin: str, extras: Iterable[str]) -> str:
    extras = sorted(extras)
    return plugin + (f"[{','.join(extras)}]" if extras else "")


def features_of(ck: Path, texts: Iterable[str]) -> dict[str, Feature]:
    """The features named, one per plugin (extras merged, as uv merges them), checked
    against the checkout's plugins."""
    wanted: dict[str, set[str]] = {}
    for t in texts:
        plugin, extras = split_feature(t)
        wanted.setdefault(plugin, set()).update(extras)
    return {p: _feature(ck, p, extras) for p, extras in sorted(wanted.items())}


def _feature(ck: Path, plugin: str, extras: set[str]) -> Feature:
    path = ck / "plugins" / plugin
    try:
        project = tomllib.loads((path / PYPROJECT).read_text(encoding="utf-8"))["project"]
    except (OSError, ValueError, KeyError, TypeError):
        known = plugins(ck)
        near = difflib.get_close_matches(plugin, known, n=1)
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "FEATURE_UNKNOWN",
            f"no plugin {plugin!r} in the checkout {ck}",
            (f"Did you mean {near[0]}? " if near else "")
            + f"The features are the plugins in {ck / 'plugins'}: {', '.join(known) or 'none'}.",
        ) from None
    declared = tuple(sorted(project.get("optional-dependencies", {})))
    unknown = sorted(extras - set(declared))
    if unknown:
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "FEATURE_UNKNOWN",
            f"the {plugin} plugin has no extra {unknown[0]!r}",
            f"Its extras: {', '.join(declared) or 'none'}. Name one as {plugin}[EXTRA].",
        )
    dist = str(project.get("name") or f"debox-{plugin}")
    return Feature(plugin, tuple(sorted(extras)), dist, path, declared)


# -- plain packages -------------------------------------------------------------------------


def check_packages(specs: Iterable[str]) -> tuple[str, ...]:
    """Plain requirements from the index: no paths, URLs or pip options, and not debox."""
    out = []
    for raw in specs:
        spec = " ".join(raw.split())
        name = NAME.match(spec)
        option = any(token.startswith("-") for token in spec.split())
        if name is None or option or any(c in spec for c in "@/\\"):
            raise invalid(
                f"{raw!r} is not a package requirement",
                "Name a package from the index, with an optional version: requests, "
                "'requests>=2.31'. Paths, URLs and options are not taken.",
            )
        if wheels.normal(name[0]) == "debox" or wheels.normal(name[0]).startswith("debox-"):
            raise invalid(
                f"{name[0]} is part of debox, not a plain package",
                f"debox is always installed; a plugin is a feature: {INSTALL_HINT}",
            )
        out.append(spec)
    return tuple(out)


def package_name(spec: str) -> str:
    m = NAME.match(spec)
    return wheels.normal(m[0] if m else spec)


def pinned(spec: str) -> bool:
    """Whether `spec` names one exact version (`requests==2.32.3`): the store can't hold an
    older release of it than the index, so it is resolved from the store first."""
    req = spec.split(";", 1)[0]
    m = wheels.PIN.search(req)
    return m is not None and "*" not in m[1] and "," not in req


def merge_packages(old: Sequence[str], new: Sequence[str]) -> tuple[str, ...]:
    """`old` with `new` added; a package named again takes its new requirement."""
    merged = {package_name(s): s for s in old}
    merged.update({package_name(s): s for s in new})
    return tuple(merged[n] for n in sorted(merged))


# -- the generated project ------------------------------------------------------------------


def plugin_hashes(feats: Mapping[str, Feature]) -> dict[str, str]:
    """The SHA-256 of each plugin's pyproject.toml: a change means its dependencies may
    have changed, so the runtime needs a sync."""
    return {p: scopes.sha256_of(f.path / PYPROJECT) for p, f in feats.items()}


def drift(d: RuntimeDef, ck: Path) -> dict[str, dict[str, str | None]]:
    """Where runtime `d` no longer matches the checkout `ck`: the checkout it was built from
    (`source`), and each of its plugins' pyproject.toml (`plugins/<name>/pyproject.toml`: a
    change may change its dependencies), each as {runtime, main}. Hashes are shortened to
    12 characters; a plugin gone from the checkout has none. Such a runtime is rebuilt from
    runtime.toml, never changed in place."""
    stale: dict[str, dict[str, str | None]] = {}
    if d.source and d.source != str(ck):
        stale["source"] = {"runtime": d.source, "main": str(ck)}
    for plugin in sorted({split_feature(t)[0] for t in d.features}):
        path = ck / "plugins" / plugin / PYPROJECT
        main = scopes.sha256_of(path) if path.is_file() else None
        had = d.plugin_hashes.get(plugin)
        if had is None or main is None or had.lower() != main:
            key = f"plugins/{plugin}/{PYPROJECT}"
            stale[key] = {"runtime": had and had[:12], "main": main and main[:12]}
    return stale


def requirements(feats: Mapping[str, Feature], packages: Sequence[str]) -> list[str]:
    return ["debox", *(f.requirement for f in feats.values()), *packages]


def this_system() -> str:
    """The PEP 508 marker of main's Python, which the store's wheels are resolved for (the
    fetch compiles with `--python sys.executable`)."""
    return (
        f"sys_platform == {sys.platform!r} and platform_machine == {platform.machine()!r} "
        f"and implementation_name == {sys.implementation.name!r}"
    )


def pyproject_text(
    scope: str, ck: Path, deps: Sequence[str], feats: Iterable[Feature], pins: Sequence[str]
) -> str:
    """The runtime's generated project: nothing to build itself (`package = false`), debox
    and its plugins from the checkout, and the lock's versions as constraints. It locks for
    this system only (`environments`): the store holds this system's wheels, so a package
    only another system needs (`tzdata ; sys_platform == 'win32'` on Linux) is not there."""
    lines = [
        "# Written by debox from runtime.toml; debox runtimes reset writes it again.",
        "[project]",
        f"name = {toml_str('debox-runtime-' + short(scope))}",
        'version = "0"',
        f'requires-python = ">={PYTHON},<3.13"',
        "dependencies = [",
        *(f"    {toml_str(d)}," for d in deps),
        "]",
        "",
        "[tool.uv]",
        "package = false",
        f"environments = [{toml_str(this_system())}]",
        "constraint-dependencies = [",
        *(f"    {toml_str(p)}," for p in pins),
        "]",
        "",
        "[tool.uv.sources]",
        f"debox = {{ path = {toml_str(ck.as_posix())}, editable = true }}",
        *(
            f"{toml_str(f.dist)} = {{ path = {toml_str(f.path.as_posix())}, editable = true }}"
            for f in feats
        ),
    ]
    return "\n".join(lines) + "\n"


def pytest_pin(ck: Path) -> str:
    """`pytest==<version>` from the checkout's lock: the version CI runs the tests with."""
    try:
        lock = tomllib.loads((ck / "uv.lock").read_text(encoding="utf-8"))
        version = next(p["version"] for p in lock["package"] if p.get("name") == "pytest")
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "PYTEST_NOT_LOCKED",
            f"the checkout's uv.lock ({ck / 'uv.lock'}) has no pytest",
            "Lock the dev dependencies in the checkout: uv lock",
        ) from None
    return f"pytest=={version}"
