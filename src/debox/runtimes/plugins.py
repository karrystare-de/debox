"""The processor catalog (the design, "The plugin catalog"): what a runtime can install, read from
the checkout main runs from. A plugin is `plugins/<name>/` (`[tool.debox]`); its features are
`<name>` and `<name>[<extra>]`. A kit is a folder under `toolkit/tools/` or `toolkit/utils/`
(`[tool.kit]`); it runs through the toolkit plugin, so its feature is `toolkit[<kit>]`."""

from __future__ import annotations

import difflib
import re
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from debox.contracts import Issue
from debox.core.checkout import PYPROJECT, feature_text, split_feature
from debox.core.errors import DeboxError, ErrorCategory

TOOLKIT = "toolkit"  # the plugin that runs kits
KIT_FOLDERS = ("tools", "utils")
RUN = "run"  # a plugin's execution dependencies: installed with its base feature
PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
KIT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
PLUGINS_HINT = "See them all: debox runtimes plugins"
KITS_HINT = "See them all: debox runtimes plugins --kind kit"

ProcessorKind = Literal["plugin", "kit"]


@dataclass(frozen=True, kw_only=True)
class ProcessorInfo:
    """A plugin or a kit, and the features it gives a runtime (feature -> one-line help)."""

    name: str
    kind: ProcessorKind
    title: str
    summary: str
    features: Mapping[str, str]
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class Catalog:
    """The processors in a checkout (iterate it), and the ones left out because their
    pyproject.toml is broken: (kind, name) -> why, as a BAD_PROCESSOR issue."""

    processors: tuple[ProcessorInfo, ...] = ()
    broken: Mapping[tuple[ProcessorKind, str], Issue] = field(default_factory=dict)

    def __iter__(self) -> Iterator[ProcessorInfo]:
        return iter(self.processors)

    def warnings(self) -> tuple[Issue, ...]:
        """One warning per broken processor: the rest of the catalog still works."""
        return tuple(
            Issue(i.code, f"{i.message}, so it is left out", i.hint) for i in self.broken.values()
        )

    def refuse(self, kind: ProcessorKind, name: str) -> None:
        """Raise why `name` is left out, when it is broken."""
        if (i := self.broken.get((kind, name))) is not None:
            raise DeboxError(ErrorCategory.INVALID_INPUT, i.code, i.message, i.hint)


def plugin_catalog(checkout: Path, *, internal: bool = False) -> Catalog:
    """Every plugin (sorted by name), then every kit, in `checkout`. Plugins only tests use
    (`[tool.debox] internal = true`) are left out unless `internal`. A plugin or kit whose
    pyproject.toml is broken is left out too, and named in `broken`: it blocks only itself."""
    broken: dict[tuple[ProcessorKind, str], Issue] = {}
    plugins: list[ProcessorInfo] = []
    for path in _folders(checkout / "plugins"):
        try:
            info, only_tests = _plugin(path)
        except DeboxError as exc:
            broken[("plugin", path.name)] = Issue.from_error(exc)
            continue
        if internal or not only_tests:
            plugins.append(info)
    kits: dict[str, ProcessorInfo] = {}
    for where in KIT_FOLDERS:  # toolkit rules keep a tool's and a utility's names apart
        for path in _folders(checkout / TOOLKIT / where):
            if path.name in kits or ("kit", path.name) in broken:
                continue
            try:
                kits[path.name] = _kit(path)
            except DeboxError as exc:
                broken[("kit", path.name)] = Issue.from_error(exc)
    return Catalog(tuple(plugins + sorted(kits.values(), key=lambda k: k.name)), broken)


def _folders(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(
        p
        for p in root.iterdir()
        if p.is_dir() and not p.name.startswith((".", "_")) and (p / PYPROJECT).is_file()
    )


def _read(path: Path, table: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """`[project]` and `[tool.<table>]` of a pyproject.toml."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise _bad(path, f"can't be read ({type(exc).__name__})") from None
    tool = data.get("tool", {}).get(table) if isinstance(data.get("tool"), dict) else None
    if not isinstance(tool, dict):
        raise _bad(path, f"has no [tool.{table}] table")
    project = data.get("project")
    return (project if isinstance(project, dict) else {}), tool


def _bad(path: Path, why: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "BAD_PROCESSOR",
        f"{path} {why}",
        "Fix the file, or restore it from git: a plugin describes itself in [tool.debox] "
        "(plugins/README.md), a kit in [tool.kit] (toolkit/tools/README.md).",
    )


def _text(value: Any, default: str) -> str:
    return value if isinstance(value, str) and value else default


def _tags(value: Any) -> tuple[str, ...]:
    return tuple(t for t in value if isinstance(t, str)) if isinstance(value, list) else ()


def _installs(requirements: Any) -> str:
    names = [m[0] for r in requirements or () if isinstance(r, str) and (m := PACKAGE.match(r))]
    return f"installs {', '.join(names)}" if names else "installs nothing beyond debox"


def _plugin(path: Path) -> tuple[ProcessorInfo, bool]:
    """The plugin, and whether only tests use it (`internal = true`)."""
    project, tool = _read(path / PYPROJECT, "debox")
    extras = project.get("optional-dependencies")
    extras = extras if isinstance(extras, dict) else {}
    helps = tool.get("features") if isinstance(tool.get("features"), dict) else {}
    features = {path.name: _text(helps.get(RUN), _installs(extras.get(RUN)))}
    for extra in sorted(e for e in extras if e != RUN):
        features[feature_text(path.name, [extra])] = _text(
            helps.get(extra), _installs(extras[extra])
        )
    info = ProcessorInfo(
        name=path.name,
        kind="plugin",
        title=_text(tool.get("title"), path.name),
        summary=_text(tool.get("summary"), ""),
        features=features,
        tags=_tags(tool.get("tags")),
    )
    return info, tool.get("internal") is True


def _kit(path: Path) -> ProcessorInfo:
    project, tool = _read(path / PYPROJECT, "kit")
    return ProcessorInfo(
        name=path.name,
        kind="kit",
        title=_text(tool.get("title"), path.name),
        summary=_text(tool.get("summary"), ""),
        features={kit_feature(path.name): _installs(project.get("dependencies"))},
        tags=_tags(tool.get("tags")),
    )


def kit_feature(kit: str) -> str:
    return f"{TOOLKIT}[{kit}]"


# -- naming what to install -------------------------------------------------------------------


def wanted(catalog: Catalog, features: Iterable[str], kits: Iterable[str]) -> list[str]:
    """The features to install, normalized (`DB[oracle,run]` -> `db[oracle]`) and checked
    against the catalog, then each kit as its toolkit feature. Unknown ones are
    FEATURE_UNKNOWN with the close names; a broken one is BAD_PROCESSOR; a kit with no
    toolkit plugin is KIT_NOT_READY."""
    plugins = {p.name: p for p in catalog if p.kind == "plugin"}
    known_kits = {k.name: k for k in catalog if k.kind == "kit"}
    out: list[str] = []
    for text in features:
        plugin, extras = split_feature(text)
        if plugin == TOOLKIT:
            for kit in sorted(extras):
                _known_kit(kit, known_kits, catalog)
        elif plugin not in plugins:
            catalog.refuse("plugin", plugin)
            raise _no_plugin(plugin, plugins, known_kits)
        else:
            _known_extras(plugins[plugin], extras)
        if plugin == TOOLKIT:
            _toolkit_ready(sorted(extras), plugins, catalog)
        out.append(feature_text(plugin, extras))
    named = [_known_kit(_kit_name(k), known_kits, catalog) for k in kits]
    if named:
        _toolkit_ready(named, plugins, catalog)
    out += [kit_feature(k) for k in named]
    return list(dict.fromkeys(out))


def normalized(features: Iterable[str], kits: Iterable[str]) -> list[str]:
    """What to uninstall, normalized but not checked: a runtime may hold a feature the
    checkout no longer has, and storage says what it does not hold."""
    out = [feature_text(*split_feature(t)) for t in features]
    out += [kit_feature(_kit_name(k)) for k in kits]
    return list(dict.fromkeys(out))


def _kit_name(text: str) -> str:
    kit = text.strip().lower()
    if KIT_NAME.fullmatch(kit) is None:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{text!r} is not a kit name",
            f"A kit is named after its folder in toolkit/tools or toolkit/utils: fixedwidth. "
            f"{KITS_HINT}",
        )
    return kit


def _known_kit(kit: str, kits: Mapping[str, ProcessorInfo], catalog: Catalog) -> str:
    if kit in kits:
        return kit
    catalog.refuse("kit", kit)
    near = difflib.get_close_matches(kit, sorted(kits), n=3)
    raise DeboxError(
        ErrorCategory.NOT_FOUND,
        "FEATURE_UNKNOWN",
        f"no kit {kit!r} in the toolkit",
        (f"Did you mean {' or '.join(near)}? " if near else "") + KITS_HINT,
    )


def _no_plugin(
    plugin: str, plugins: Mapping[str, ProcessorInfo], kits: Mapping[str, ProcessorInfo]
) -> DeboxError:
    if plugin in kits:
        hint = (
            f"{plugin} is a kit, not a plugin: install it with --kit {plugin} (the feature "
            f"{kit_feature(plugin)})."
        )
    else:
        near = difflib.get_close_matches(plugin, sorted(plugins), n=3)
        hint = (f"Did you mean {' or '.join(near)}? " if near else "") + PLUGINS_HINT
    return DeboxError(
        ErrorCategory.NOT_FOUND, "FEATURE_UNKNOWN", f"no plugin {plugin!r} in the checkout", hint
    )


def _known_extras(plugin: ProcessorInfo, extras: Iterable[str]) -> None:
    for extra in sorted(extras):
        text = feature_text(plugin.name, [extra])
        if text in plugin.features:
            continue
        near = difflib.get_close_matches(text, list(plugin.features), n=1)
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "FEATURE_UNKNOWN",
            f"the {plugin.name} plugin has no feature {text}",
            (f"Did you mean {near[0]}? " if near else "")
            + f"Its features: {', '.join(plugin.features)}. {PLUGINS_HINT}",
        )


def _toolkit_ready(
    kits: Sequence[str], plugins: Mapping[str, ProcessorInfo], catalog: Catalog
) -> None:
    if TOOLKIT not in plugins:
        catalog.refuse("plugin", TOOLKIT)
        raise _kits_not_ready(kits)


def _kits_not_ready(kits: Sequence[str]) -> DeboxError:
    first = kits[0] if kits else "KIT"
    return DeboxError(
        ErrorCategory.UNSUPPORTED,
        "KIT_NOT_READY",
        f"kits run in a runtime through the {TOOLKIT} plugin, which this checkout does not "
        "have yet",
        f"Run the kit on its own meanwhile: uv run --project toolkit kit show {first} "
        "lists its run commands.",
    )
