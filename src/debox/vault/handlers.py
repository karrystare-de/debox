"""``vault.*`` operations: manage connection profiles. Local only (S0).

Params are checked against the platform adapter's ``connection_params``, which come
from the ``AdapterRegistry`` injected by ``build_dispatcher``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, ClassVar

from debox.contracts import ErrorCategory
from debox.runtime import Handler, HandlerError, Outcome, Request
from debox.state import paths
from debox.state import settings as settings_file

from .profiles import Profile, ProfileStore, check_params

if TYPE_CHECKING:
    from debox.modules.database import AdapterRegistry
    from debox.runtime import Dispatcher

DEFAULT_CLASSIFICATION = "internal"


class VaultHandler(Handler):
    safety_tier = "S0"  # local only
    accepts: ClassVar[frozenset[str]] = frozenset()
    requires: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, adapters: AdapterRegistry) -> None:
        super().__init__()
        self._adapters = adapters

    def on_handle(self, request: Request) -> Outcome:
        params = request.params
        unknown = set(params) - self.accepts - self.requires
        if unknown:
            raise _invalid("UNKNOWN_PARAMS", f"{self.name} does not accept: {_names(unknown)}")
        missing = self.requires - set(params)
        if missing:
            raise _invalid("MISSING_PARAMS", f"{self.name} needs: {_names(missing)}")
        for key in ("name", "new_name", "platform", "environment", "classification", "text"):
            if key in params and not isinstance(params[key], str):
                raise _invalid("INVALID_PARAMS", f"{key} must be a string")
        if "tags" in params and not _is_strings(params["tags"]):
            raise _invalid("INVALID_PARAMS", "tags must be a list of strings")
        home = paths.home(self.context.settings)
        with ProfileStore.open(home) as store:
            return self.run(store, params)

    def run(self, store: ProfileStore, params: Mapping[str, Any]) -> Outcome:
        raise NotImplementedError

    def _params(self, platform: str, params: Any) -> dict[str, Any]:
        return check_params(params, self._adapters.get(platform).connection_params)

    def _classification(self, environment: str | None) -> str:
        """``classification.by_environment`` from settings.toml, else ``internal``."""
        path = paths.home(self.context.settings) / "config" / "settings.toml"
        if environment is None or not path.exists():
            return DEFAULT_CLASSIFICATION
        by_env = settings_file.load(path).get("classification", {}).get("by_environment", {})
        return by_env.get(environment, DEFAULT_CLASSIFICATION)


def _one(store: ProfileStore, profile: Profile) -> Outcome:
    return Outcome(report={**profile.to_dict(), "aliases": store.aliases(profile.id)})


def _many(profiles: list[Profile]) -> Outcome:
    return Outcome(
        metrics={"profiles": len(profiles)}, report={"profiles": [p.to_dict() for p in profiles]}
    )


class AddHandler(VaultHandler):
    name = "vault.add"
    requires = frozenset({"name", "platform"})
    accepts = frozenset({"params", "environment", "classification", "tags"})

    def run(self, store, params):
        environment = params.get("environment")
        profile = store.add(
            params["name"],
            params["platform"],
            self._params(params["platform"], params.get("params", {})),
            environment=environment,
            classification=params.get("classification") or self._classification(environment),
            tags=params.get("tags", ()),
        )
        return _one(store, profile)


class ListHandler(VaultHandler):
    name = "vault.list"
    accepts = frozenset({"include_archived", "environment", "tag"})

    def run(self, store, params):
        return _many(
            store.find(
                include_archived=bool(params.get("include_archived")),
                environment=params.get("environment"),
                tag=params.get("tag"),
            )
        )


class ShowHandler(VaultHandler):
    name = "vault.show"
    requires = frozenset({"name"})

    def run(self, store, params):
        return _one(store, store.get(params["name"]))


class SearchHandler(VaultHandler):
    name = "vault.search"
    requires = frozenset({"text"})
    accepts = frozenset({"include_archived"})

    def run(self, store, params):
        if not params["text"].strip():
            raise _invalid("INVALID_PARAMS", "text must not be empty")
        return _many(
            store.find(text=params["text"], include_archived=bool(params.get("include_archived")))
        )


class EditHandler(VaultHandler):
    """``params`` are merged into the stored ones; a ``None`` value removes a key."""

    name = "vault.edit"
    requires = frozenset({"name"})
    accepts = frozenset({"params", "environment", "classification", "tags"})

    def run(self, store, params):
        profile = store.get(params["name"])
        fields = {k: params[k] for k in ("environment", "classification", "tags") if k in params}
        if "params" in params:
            changes = params["params"]
            if not isinstance(changes, Mapping):
                raise _invalid("INVALID_PARAMS", "params must be a mapping")
            merged = {**profile.params, **changes}
            fields["params"] = self._params(
                profile.platform, {k: v for k, v in merged.items() if v is not None}
            )
        if not fields:
            raise _invalid("MISSING_PARAMS", "Nothing to change.")
        return _one(store, store.update(profile.id, **fields))


class RenameHandler(VaultHandler):
    name = "vault.rename"
    requires = frozenset({"name", "new_name"})

    def run(self, store, params):
        return _one(store, store.rename(params["name"], params["new_name"]))


class CloneHandler(VaultHandler):
    name = "vault.clone"
    requires = frozenset({"name", "new_name"})

    def run(self, store, params):
        return _one(store, store.clone(params["name"], params["new_name"]))


class ArchiveHandler(VaultHandler):
    name = "vault.archive"
    requires = frozenset({"name"})

    def run(self, store, params):
        return _one(store, store.archive(params["name"]))


HANDLERS = (
    AddHandler,
    ListHandler,
    ShowHandler,
    SearchHandler,
    EditHandler,
    RenameHandler,
    CloneHandler,
    ArchiveHandler,
)


def register(dispatcher: Dispatcher, adapters: AdapterRegistry) -> None:
    for cls in HANDLERS:
        dispatcher.register(cls.name, lambda cls=cls: cls(adapters), safety_tier=cls.safety_tier)


def _is_strings(value: Any) -> bool:
    return isinstance(value, list | tuple) and all(isinstance(v, str) for v in value)


def _names(keys: set[str]) -> str:
    return ", ".join(sorted(keys))


def _invalid(code: str, message: str) -> HandlerError:
    return HandlerError(ErrorCategory.INVALID_INPUT, code, message)
