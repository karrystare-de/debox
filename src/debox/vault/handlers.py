"""The vault's operations (the design, "Vault and connectors"): connection profiles per tenant,
their secrets in a `SecretStore`, and the answers the planner and storage rely on.

- `add`, `edit`, `show`, `list`, `archive` and `test` are for people. A profile is an artifact
  of type `profile` (`@last`, completion). Connector values are checked by the module that owns
  the platform (`<module>.connector_schema`, child dispatch), never by importing it, and `test`
  child-dispatches that module's `probe`, which runs in a runtime. `export` and `import` are in
  `exports.py`, `doctor` in `doctor.py`; they share `VaultHandler`.
- `resolve`, `secret` and `secret_env` are child-only: the planner asks `resolve` and `secret`
  for a runtime call's profile (`planner.profile`), storage asks `secret_env` for a project's
  task. Each applies the environment rule, so a profile of another environment fails when the
  call is planned, before any worker starts. A secret is in `secret`'s report and
  `secret_env`'s value only: run history keeps neither.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from debox.contracts import Issue
from debox.core.classification import LEVELS, strictest
from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params
from debox.dispatch import Handler, HandlerContext, Outcome, Request, platform_owners
from debox.vault import profiles
from debox.vault.catalog import ProfileRow, VaultCatalog
from debox.vault.configs import VaultConfig
from debox.vault.store import SecretStore, default_store, service_for

MODULE_NAME = "vault"
ARTIFACT_TYPE = "profile"

NAME_ARG = {"help": "The profile's name.", "positional": True, "complete": ARTIFACT_TYPE}
_SECRET_HELP = "Its secret (password, token), kept in the OS keyring, never in a report."
_TAG_HELP = (
    "The environment it belongs to, e.g. prod: only a session with that environment "
    "(--environment prod) uses it. Untagged: every session."
)
_CLASS_HELP = "Its data level: public, internal, confidential or restricted."


# -- params -----------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str = field(metadata=NAME_ARG)


@dataclass(frozen=True, kw_only=True)
class AddParams(Params):
    name: str = field(
        metadata={
            "help": "A new profile's name: letters, digits, '_', '.' or '-'.",
            "positional": True,
        }
    )
    platform: str = field(
        metadata={
            "help": "Its platform, e.g. oracle: the plugin that provides it checks --connector.",
            "complete": "platform",
        }
    )
    settings: Mapping[str, Any] = field(
        default_factory=dict,
        metadata={
            "help": "Settings that are no secret, one text, number or true/false each, e.g. "
            "host=db1 (a project gets them)."
        },
    )
    secret: str | None = field(
        default=None,
        metadata={
            "help": _SECRET_HELP,
            "secret": True,
            "ask": True,
        },
    )
    tag: str | None = field(default=None, metadata={"help": _TAG_HELP})
    connector: Mapping[str, Any] = field(
        default_factory=dict,
        metadata={"help": "Connector values for the platform's plugin, e.g. port=1521."},
    )
    classification: Classification | None = field(
        default=None,
        metadata={"help": _CLASS_HELP + " Default: by its tag (prod: confidential), or internal."},
    )


@dataclass(frozen=True, kw_only=True)
class EditParams(Params):
    name: str = field(metadata=NAME_ARG)
    settings: Mapping[str, Any] | None = field(
        default=None,
        metadata={"help": "Settings to change, e.g. host=db2; KEY=null removes one."},
    )
    secret: str | None = field(
        default=None, metadata={"help": "A new secret (- to type it hidden).", "secret": True}
    )
    connector: Mapping[str, Any] | None = field(
        default=None,
        metadata={"help": "Connector values to change, e.g. port=1522; KEY=null removes one."},
    )
    tag: str | None = field(
        default=None, metadata={"help": "A new tag (environment); '' makes it untagged."}
    )
    classification: Classification | None = field(default=None, metadata={"help": _CLASS_HELP})


@dataclass(frozen=True, kw_only=True)
class ListParams(Params):
    tag: str | None = field(default=None, metadata={"help": "Only profiles with this tag."})


@dataclass(frozen=True, kw_only=True)
class SecretEnvParams(Params):
    names: Mapping[str, str] = field(
        metadata={"help": "Variable prefix -> profile name, e.g. {'API': 'fx-api'}."}
    )


# -- handlers ---------------------------------------------------------------------------------


class VaultHandler(Handler):
    """The vault's operations: the catalog, the secret store and the owner lookups."""

    module = MODULE_NAME
    params_cls = NameParams
    safety_tier = "S0"
    history_keys = ("name",)

    store: SecretStore

    def on_init(self, context: HandlerContext) -> None:
        given = self.config.secret_store
        self.store = default_store() if given is None else given

    @property
    def config(self) -> VaultConfig:
        return cast(VaultConfig, self.context.config)  # the Dispatcher checked its class

    @property
    def service(self) -> str:
        return service_for(self.context.tenant.name)

    @property
    def environment(self) -> str | None:
        return self.context.tenant.environment

    def on_handle(self, request: Request) -> Outcome:
        with VaultCatalog.for_tenant(self.context.tenant) as cat:
            got = self.run(cat, request.params)
        return got if isinstance(got, Outcome) else Outcome(report=got)

    def run(self, cat: VaultCatalog, p: Any) -> dict[str, Any] | Outcome:
        raise NotImplementedError

    def check_new(
        self,
        *,
        name: str,
        platform: str,
        tag: str | None,
        settings: Mapping[str, Any],
        secret: str | None,
        classification: str | None,
        connector: Mapping[str, Any],
        empty_secret_hint: str,
    ) -> tuple[str | None, dict[str, Any]]:
        """The checks every new profile passes, from `vault.add` or `vault.import`: its name,
        tag, settings, secret and classification, and its connector values by the plugin
        that provides its platform. Returns the tag and settings as the vault keeps them."""
        profiles.check_profile_name(name)
        checked_tag = profiles.check_tag(tag)
        checked_settings = profiles.check_settings(settings)
        check_secret(secret, empty_secret_hint)
        check_level(name, classification)
        self.check_connector(name, platform, connector)
        return checked_tag, checked_settings

    def check_connector(self, name: str, platform: str, values: Mapping[str, Any]) -> None:
        """Connector values, checked by each module that owns `platform` (its
        `connector_schema`, child dispatch): its INVALID_CONFIG names a field, with a close
        name. An unowned platform is PROFILE_PLATFORM_UNOWNED."""
        dispatcher = self.context.dispatcher
        ops = {o.name for o in dispatcher.operations()}
        for spec in platform_owners(dispatcher.modules(), platform, name):
            op = f"{spec.name}.connector_schema"
            if op not in ops:
                raise DeboxError(
                    ErrorCategory.INTERNAL,
                    "CONNECTOR_SCHEMA_MISSING",
                    f"module {spec.name!r} provides platform {platform!r}, but no {op}",
                    "A module with connector configs lists "
                    f"debox.dispatch.connector_schema_handler({spec.name!r}) in its handlers; "
                    "report it to the plugin's author.",
                )
            self.context.dispatch(op, platform=platform, values=dict(values))

    def secret_of(self, row: ProfileRow) -> str | None:
        """The profile's secret: None when it never had one; SECRET_UNAVAILABLE when its
        store entry is gone."""
        if not row.has_secret:
            return None
        value = self.store.get(self.service, row.id)
        if value is None:
            raise DeboxError(
                ErrorCategory.NOT_FOUND,
                "SECRET_UNAVAILABLE",
                f"profile {row.name!r} has a secret, but the OS keyring has no entry for it",
                f"Set it again: debox vault edit {row.name} --secret -",
            )
        return value

    def new_row(
        self,
        *,
        name: str,
        platform: str,
        tag: str | None,
        settings: Mapping[str, Any],
        connector: Mapping[str, Any],
        classification: Classification | None,
        has_secret: bool,
    ) -> ProfileRow:
        """A new profile's row, checked by the caller; its classification defaults by tag."""
        now = profiles.timestamp()
        return ProfileRow(
            id=new_id(),
            name=name,
            platform=platform,
            environment=tag,
            settings=dict(settings),
            connector=dict(connector),
            classification=classification
            or profiles.default_classification(tag, self.config.classification_by_environment),
            has_secret=has_secret,
            created_at=now,
            updated_at=now,
        )

    def insert(self, cat: VaultCatalog, row: ProfileRow, secret: str | None) -> str:
        """Add a new profile (`vault.add`, `vault.import`): its row, its secret and its
        artifact, all or nothing. Returns the artifact's id."""
        try:
            cat.add(row)
        except sqlite3.IntegrityError:  # the name was taken meanwhile, by another process
            raise _exists(row.name) from None
        return self.keep(cat, row, secret)

    def keep(self, cat: VaultCatalog, row: ProfileRow, secret: str | None) -> str:
        """The new profile's secret, its artifact, then the artifact's id on the row; when
        any step fails, what was done is undone (row, secret, artifact), so a failed add
        leaves nothing."""
        stored = False
        artifact_id: str | None = None
        try:
            if secret is not None:
                self.store.set(self.service, row.id, secret)
                stored = True
            artifact_id = self.context.dispatch(
                "artifacts.register",
                type=ARTIFACT_TYPE,
                name=row.name,
                description=f"{row.platform} connection profile",
                classification=row.classification,
            ).report["id"]
            cat.update(row.id, artifact_id=artifact_id)
        except BaseException as exc:  # Ctrl-C too: no half-made profile stays
            cat.delete(row.id)
            if stored:
                self.forget(row, exc)
            if artifact_id is not None:
                self.unregister(artifact_id, exc)
            raise
        return artifact_id

    def forget(self, row: ProfileRow, exc: BaseException) -> None:
        """Undo a stored secret; when that fails too, the error says where it was left."""
        try:
            self.store.delete(self.service, row.id)
        except DeboxError:
            add_hint(
                exc,
                f"The new secret may be left in the OS keyring under {self.service}, key "
                f"{row.id}; remove it with your keyring's tool.",
            )

    def unregister(self, artifact_id: str, exc: BaseException) -> None:
        """Undo a registered artifact; when that fails too, the error says which is left."""
        got = self.context.dispatch("artifacts.remove", check=False, id=artifact_id)
        if not got.ok:
            add_hint(
                exc,
                f"Its artifact {artifact_id} may be left; archive it: debox artifacts "
                f"set_status {artifact_id} archived",
            )

    def archive_artifact(self, row: ProfileRow) -> tuple[Issue, ...]:
        """Archive an archived profile's artifact; ARTIFACT_NOT_ARCHIVED when that fails."""
        if row.artifact_id is None:
            return ()
        got = self.context.dispatch(
            "artifacts.set_status", check=False, id=row.artifact_id, status="archived"
        )
        if got.ok:
            return ()
        why = got.errors[0]
        return (
            Issue(
                "ARTIFACT_NOT_ARCHIVED",
                f"profile {row.name} is archived, but its artifact is not: {why.message}",
                f"Archive it: debox artifacts set_status {row.artifact_id} archived",
            ),
        )

    def delete_secret(self, row: ProfileRow) -> tuple[Issue, ...]:
        """Delete an archived profile's keyring entry: nothing reads an archived profile's
        secret again (there is no unarchive, and backup's restore puts secrets back from its
        export). SECRET_NOT_DELETED when the store refuses: a warning, never a lost archive."""
        if not row.has_secret:  # no entry to delete: a store without a keyring is not asked
            return ()
        try:
            self.store.delete(self.service, row.id)
        except DeboxError as exc:
            return (
                Issue(
                    "SECRET_NOT_DELETED",
                    f"profile {row.name} is archived, but its secret is still in the OS "
                    f"keyring: {exc.message}",
                    "Remove it with your keyring's tool (Credential Manager, Keychain Access, "
                    f"secret-tool): service {self.service}, user {row.id}.",
                ),
            )
        return ()


_EMPTY_SECRET_ADD = (
    "Give the secret (--secret - types it hidden), or leave --secret out for a profile without one."
)
_EMPTY_SECRET_EDIT = (
    "Give the new secret (--secret - types it hidden), or leave --secret out to keep the one "
    "it has."
)


def check_secret(secret: str | None, hint: str) -> None:
    if secret == "":
        raise DeboxError(
            ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", "a secret cannot be empty", hint
        )
    if secret is not None and not _is_text(secret):
        # a lone surrogate: Credential Manager keeps it but can never give it back, and
        # keyring re-reads the tenant's entry on every later write, so it would block them all
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "SECRET_NOT_TEXT",
            "the secret holds half of a character (a lone surrogate), which is not text",
            "Type or paste the secret again: a broken paste, or bytes that are not UTF-8, can "
            "leave half of a character in it.",
        )


def _is_text(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def check_level(name: str, classification: str | None) -> None:
    """A classification is one of the levels (an import's file may say anything)."""
    if classification is not None and classification not in LEVELS:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"profile {name!r} has classification {classification!r}, which is no level",
            "A classification is public, internal, confidential or restricted: fix it in the "
            "file, or add the profile by hand: debox vault add NAME --platform PLATFORM.",
        )


class Add(VaultHandler):
    """Add a connection profile: its platform, settings, connector values and secret."""

    name = "vault.add"
    params_cls = AddParams
    safety_tier = "S1"
    history_keys = ("name", "platform", "environment", "artifact_id")

    def run(self, cat, p):
        if cat.active(p.name) is not None:  # first: the rest can't help a taken name
            raise _exists(p.name)
        tag, settings = self.check_new(
            name=p.name,
            platform=p.platform,
            tag=p.tag,
            settings=p.settings,
            secret=p.secret,
            classification=p.classification,
            connector=p.connector,
            empty_secret_hint=_EMPTY_SECRET_ADD,
        )
        row = self.new_row(
            name=p.name,
            platform=p.platform,
            tag=tag,
            settings=settings,
            connector=p.connector,
            classification=p.classification,
            has_secret=p.secret is not None,
        )
        artifact_id = self.insert(cat, row, p.secret)
        report = profiles.summary(profiles.find(cat, p.name))
        if p.secret is None:
            report["note"] = (
                f"no secret: give one with debox vault edit {p.name} --secret - if it needs one"
            )
        return Outcome(report=report, artifacts=(artifact_id,))


def add_hint(exc: BaseException, more: str) -> None:
    """Tell what an undo left behind, in the hint of the error that is raised."""
    if isinstance(exc, DeboxError):
        exc.hint = f"{exc.hint or ''} {more}".strip()


def _exists(name: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.CONFLICT,
        "PROFILE_EXISTS",
        f"profile {name!r} already exists",
        f"Change it: debox vault edit {name} ...; or archive it first: debox vault archive {name}",
    )


class Edit(VaultHandler):
    """Change a profile: its settings, connector values, secret, tag or classification."""

    name = "vault.edit"
    params_cls = EditParams
    safety_tier = "S1"
    history_keys = ("name", "environment", "artifact_id")

    def run(self, cat, p):
        row = profiles.find(cat, p.name)
        changes: dict[str, Any] = {}
        if p.settings is not None:
            changes["settings"] = profiles.check_settings(profiles.merged(row.settings, p.settings))
        if p.connector is not None:
            changes["connector"] = profiles.merged(row.connector, p.connector)
            self.check_connector(row.name, row.platform, changes["connector"])
        if p.tag is not None:
            changes["environment"] = profiles.check_tag(p.tag)
        if p.classification is not None:
            changes["classification"] = p.classification
        elif "environment" in changes:  # a new tag never lowers it: lower it on purpose
            by = self.config.classification_by_environment
            new = profiles.default_classification(changes["environment"], by)
            changes["classification"] = strictest(row.classification, new)
        check_secret(p.secret, _EMPTY_SECRET_EDIT)
        if not changes and p.secret is None:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                f"nothing to change in profile {row.name!r}",
                f"Pass what to change, e.g. debox vault edit {row.name} --settings host=db2 "
                "(or --connector KEY=VALUE, --secret -, --tag TAG, --classification LEVEL).",
            )
        if p.secret is None:
            cat.update(row.id, **changes, updated_at=profiles.timestamp())
        else:
            changes["has_secret"] = True
            self.replace_secret(cat, row, p.secret, changes)
        now = profiles.find(cat, row.name)
        warnings = self.reclassify(row, now)
        report = {**profiles.summary(now), "changed": sorted(_shown(changes))}
        artifacts = (now.artifact_id,) if now.artifact_id else ()
        return Outcome(report=report, warnings=warnings, artifacts=artifacts)

    def replace_secret(
        self, cat: VaultCatalog, row: ProfileRow, secret: str, changes: Mapping[str, Any]
    ) -> None:
        """Keep the new secret, then make the row's `changes`. The secret goes first: if the
        store refuses, nothing has changed. If the update fails, the old secret is put back
        (the entry is deleted when there was none), so the profile and its secret agree."""
        old = self.store.get(self.service, row.id)
        self.store.set(self.service, row.id, secret)
        try:
            cat.update(row.id, **changes, updated_at=profiles.timestamp())
        except BaseException as exc:  # Ctrl-C too
            try:
                if old is None:
                    self.store.delete(self.service, row.id)
                else:
                    self.store.set(self.service, row.id, old)
            except DeboxError:
                add_hint(
                    exc,
                    f"The new secret is in the OS keyring under {self.service}, key {row.id}, "
                    f"and the profile was not changed; set the secret you want again: debox "
                    f"vault edit {row.name} --secret -",
                )
            raise

    def reclassify(self, old: ProfileRow, new: ProfileRow) -> tuple[Issue, ...]:
        """Keep the profile's artifact at its classification."""
        if new.classification == old.classification or new.artifact_id is None:
            return ()
        got = self.context.dispatch(
            "artifacts.set_classification",
            check=False,
            id=new.artifact_id,
            level=new.classification,
        )
        if got.ok:
            return ()
        why = got.errors[0]
        return (
            Issue(
                "ARTIFACT_NOT_UPDATED",
                f"profile {new.name}'s artifact still has its old classification: {why.message}",
                why.hint or "Fix it: debox artifacts doctor --repair",
            ),
        )


def _shown(changes: Mapping[str, Any]) -> list[str]:
    """What an edit changed, by the names a person passes (`tag`, `secret`)."""
    names = {"environment": "tag", "has_secret": "secret"}
    return [names.get(k, k) for k in changes]


class Show(VaultHandler):
    """Show a profile, never its secret: only whether it has one."""

    name = "vault.show"

    def run(self, cat, p):
        return profiles.summary(profiles.find(cat, p.name))


class ListProfiles(VaultHandler):
    """List the active profiles: platform, tag, classification and whether each has a secret."""

    name = "vault.list"
    params_cls = ListParams
    history_keys = ()

    def run(self, cat, p):
        tag = profiles.check_tag(p.tag)
        rows = [
            {
                "name": r.name,
                "platform": r.platform,
                "environment": r.environment,
                "classification": r.classification,
                "has_secret": r.has_secret,
                "updated_at": r.updated_at,
            }
            for r in cat.all(tag)
        ]
        return Outcome(report={"profiles": rows}, metrics={"profiles": len(rows)})


class Archive(VaultHandler):
    """Archive a profile: no call can use it, its name is free again, and its secret leaves
    the OS keyring."""

    name = "vault.archive"
    safety_tier = "S1"

    def run(self, cat, p):
        row = profiles.find(cat, p.name)
        when = profiles.timestamp()
        cat.update(row.id, archived_at=when, updated_at=when)
        warnings = (*self.archive_artifact(row), *self.delete_secret(row))
        report = {"name": row.name, "id": row.id, "archived_at": when}
        return Outcome(report=report, warnings=warnings)


class Test(VaultHandler):
    """Test a profile: the plugin that provides its platform connects with it, in a runtime."""

    name = "vault.test"
    history_keys = ("name", "platform", "ok")

    def run(self, cat, p):
        row = profiles.find(cat, p.name)
        # a runtime call like any other: planning it resolves the profile, applies the
        # environment rule and puts the secret in the ticket; a failure is the probe's own
        got = self.context.dispatch(self.probe_of(row), profile=row.name).report
        report = {"name": row.name, "platform": row.platform, "ok": got.get("ok", True)}
        return {**report, **{k: v for k, v in got.items() if k not in report}}

    def probe_of(self, row: ProfileRow) -> str:
        """`<module>.probe` of the first module that owns the profile's platform and has one;
        PROBE_MISSING when none has."""
        dispatcher = self.context.dispatcher
        ops = {o.name for o in dispatcher.operations()}
        owners = platform_owners(dispatcher.modules(), row.platform, row.name)
        probes = [f"{spec.name}.probe" for spec in owners if f"{spec.name}.probe" in ops]
        if probes:
            return probes[0]
        names = [spec.name for spec in owners]
        use = f"check profile {row.name} by using it in a call."
        if len(names) == 1:
            why = f"comes from {names[0]}, which has no probe operation"
            hint = f"The {names[0]} plugin does not support `vault test` yet: {use}"
        else:
            listed = ", ".join(names[:-1]) + f" and {names[-1]}"
            why = f"comes from {listed}, none of which has a probe operation"
            hint = (
                f"None of the plugins that provide it ({listed}) supports `vault test` yet: {use}"
            )
        raise DeboxError(
            ErrorCategory.UNSUPPORTED, "PROBE_MISSING", f"platform {row.platform!r} {why}", hint
        )


class _Answer(VaultHandler):
    """What the planner and storage ask: child-only, hidden, read-only."""

    hidden = True
    child_only = True


class Resolve(_Answer):
    """Resolve a profile for a call: platform, settings, connector values, classification."""

    name = "vault.resolve"
    history_keys = ("platform", "environment")

    def run(self, cat, p):
        row = profiles.check_environment(profiles.find(cat, p.name), self.environment)
        return {
            "platform": row.platform,
            "settings": row.settings,
            "connector": row.connector,
            "classification": row.classification,
            "environment": row.environment,
        }


class Secret(_Answer):
    """Give a profile's secret to the planner (None for a profile without one)."""

    name = "vault.secret"
    history_keys = ()  # the report is the secret: run history never keeps it

    def run(self, cat, p):
        row = profiles.check_environment(profiles.find(cat, p.name), self.environment)
        return {"secret": self.secret_of(row)}


class SecretEnv(_Answer):
    """Give a project's task the variables of its approved profiles (names in the report)."""

    name = "vault.secret_env"
    params_cls = SecretEnvParams
    history_keys = ()

    def run(self, cat, p):
        env: dict[str, str] = {}
        given_by: dict[str, tuple[str, str]] = {}  # variable -> (prefix, profile)
        for prefix, name in sorted(p.names.items()):
            row = profiles.check_environment(profiles.find(cat, name), self.environment)
            for var, value in profiles.secret_env(prefix, row, self.secret_of(row)).items():
                if var in given_by:  # API + x_host and API_X + host: never overwrite one
                    raise profiles.env_clash(var, given_by[var], (prefix, name))
                env[var], given_by[var] = value, (prefix, name)
        # the value holds the secrets: the dispatcher never records a value
        return Outcome(report={"names": sorted(env)}, value=env)


HANDLERS = (Add, Edit, Show, ListProfiles, Archive, Test, Resolve, Secret, SecretEnv)
