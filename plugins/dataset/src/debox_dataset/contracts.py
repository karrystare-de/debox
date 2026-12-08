"""Notes and contracts: what a lake table carries besides its rows, kept in main.

`dataset.annotate` keeps a note with a table, `dataset.contract` the quality rules every
write to it must keep; `dataset.show` shows both. They live in the tenant's dataset catalog
(`DatasetCatalog`), keyed by the lake's scope id and the table's folder, so an alias change
or a scope rename keeps them. The rules are validated here, in main, and each relationship
rule's other table must be there; their columns are not checked, as main cannot open a Delta
table: a trial `dataset.check(table, rules=...)` or the next write finds a missing column.
Writes ask `dataset.contract_rules` while planning and check the rules in their runtime;
`show` asks `dataset.entry`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import HandlerContext, Outcome, Request
from debox_dataset import refs
from debox_dataset.catalog import Change, DatasetCatalog, Key, key_of
from debox_dataset.handlers import asker, find_table, relationship_targets
from debox_dataset.manage import InMain, rules_in_file, touched
from debox_dataset.params import AnnotateParams, ContractParams, EntryParams
from debox_dataset.quality import CONTRACT_FILE_FORM, given_rules

MAX_NOTE_CHARS = 4000  # a note says what a table is; longer documents belong in a file
_INLINE_FORM = (
    'debox dataset contract sales.orders --rules \'[{"type": "unique", "columns": ["id"]}]\''
)


class Annotate(InMain):
    """Keep a note with a lake table, shown by dataset show; an empty note clears it.

    The note belongs to the table, every version of it, and stays when the lake's alias
    changes or the table is dropped and restored."""

    name = "dataset.annotate"
    params_cls = AnnotateParams
    safety_tier = "S1"
    history_keys = ("table", "updated_at")

    def on_handle(self, request: Request) -> Outcome:
        p: AnnotateParams = request.params
        note = _note(p.note)
        found, artifact = _table(self.context, p.table, "a note belongs to every version")
        now = _now()
        with DatasetCatalog.for_tenant(self.context.tenant) as cat:
            change = cat.set_note(key_of(found), note, now)
        return Outcome(
            report={"table": found.ref.name, "note": note, "updated_at": now},
            warnings=_replaced(self.context, found, change),
            artifacts=touched(artifact),
        )


class Contract(InMain):
    """Set a lake table's contract: quality rules every write to the table must keep.

    The rules (inline, or a TOML file of [[rules]] tables in a scope, as for dataset check)
    replace the whole contract; `clear=True` removes it. Every write checks the table as it
    would be after the write and writes nothing when an error-level rule fails
    (CONTRACT_FAILED). The rules are validated now, and a relationship rule's other table
    must be there; their columns are not (main cannot open the table): try them first with
    `debox dataset check TABLE --rules ...`."""

    name = "dataset.contract"
    params_cls = ContractParams
    safety_tier = "S1"
    history_keys = ("table", "rules", "replaced", "cleared")

    def on_handle(self, request: Request) -> Outcome:
        p: ContractParams = request.params
        found, artifact = _table(self.context, p.table, "a contract holds for every version")
        given = (p.rules, p.rules_scope, p.rules_file) != (None, None, None)
        if p.clear and given:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                "pass rules or clear, not both",
                "New rules replace the whole contract already; clear=True (--clear) removes "
                "it and takes no rules.",
            )
        rules = None if p.clear else self._rules(p)
        if rules is not None:  # a missing other table is refused now, not at every write
            relationship_targets(asker(self.context), rules, own=found.ref.name)
        with DatasetCatalog.for_tenant(self.context.tenant) as cat:
            change = cat.set_rules(key_of(found), rules, _now())
        had = change.old is not None and change.old.rules is not None
        report = {
            "table": found.ref.name,
            "rules": 0 if rules is None else len(rules),
            "replaced": had and rules is not None,
            "cleared": p.clear,
        }
        return Outcome(
            report=report,
            warnings=_replaced(self.context, found, change),
            artifacts=touched(artifact),
        )

    def _rules(self, p: ContractParams) -> list[dict[str, Any]]:
        """The rules given, read and validated here; RULES_REQUIRED when there are none."""

        def read(scope: str, path: str) -> list[dict[str, Any]]:
            return rules_in_file(self.context, scope, path)

        rules = given_rules(
            p.rules, p.rules_scope, p.rules_file, read=read, file_form=CONTRACT_FILE_FORM
        )
        if rules is None:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "RULES_REQUIRED",
                "dataset.contract needs the rules to keep, or clear=True to remove them",
                f"Pass rules inline: {_INLINE_FORM}; or from a TOML file in a scope: "
                f"{CONTRACT_FILE_FORM}; or remove the contract with --clear.",
            )
        return rules


class ContractRules(InMain):
    """Read a lake table's contract rules, for a write or a check to plan (none if unset)."""

    name = "dataset.contract_rules"
    params_cls = EntryParams
    safety_tier = "S0"
    hidden = True
    child_only = True

    def on_handle(self, request: Request) -> Outcome:
        key, table = _key(self.context, request.params.table)
        with DatasetCatalog.for_tenant(self.context.tenant) as cat:
            entry = cat.entry(key, table)  # a damaged contract refuses: no write goes unchecked
        rules = [] if entry is None or entry.rules is None else entry.rules
        return Outcome(report={"rules": rules}, metrics={"rules": len(rules)})


class TableEntry(InMain):
    """Read a lake table's note and contract, for dataset show to plan."""

    name = "dataset.entry"
    params_cls = EntryParams
    safety_tier = "S0"
    hidden = True
    child_only = True

    def on_handle(self, request: Request) -> Outcome:
        key, _ = _key(self.context, request.params.table)
        with DatasetCatalog.for_tenant(self.context.tenant) as cat:
            entry = cat.shown(key)  # a damaged contract is shown as one, with the note
        if entry is None:
            report = {"note": None, "rules": [], "updated_at": None, "unreadable": False}
            return Outcome(report=report)
        report = {
            "note": entry.note,
            "rules": entry.rules or [],
            "updated_at": entry.updated_at,
            "unreadable": entry.unreadable is not None,
        }
        return Outcome(report=report)


def _table(context: HandlerContext, text: str, why: str) -> tuple[refs.Located, str | None]:
    """The existing table named `text` (TABLE_NOT_FOUND, with close names, otherwise) and
    its artifact, which the call touches (`@last`)."""
    ref = refs.parse_table(text)
    refs.no_version(ref, why)
    ask = asker(context)
    return find_table(ask, ref), refs.artifact_id(ask, ref)


def _key(context: HandlerContext, text: str) -> tuple[Key, str]:
    """The table's catalog key, by its lake's scope id (the alias is read now, so an alias
    change keeps its entry), and its name. The table need not exist: a new table has no
    entry."""
    ref = refs.parse_table(text)
    refs.no_version(ref, "a table's note and contract hold for every version")
    lake = refs.find_lake(asker(context)("storage.list", kind="lake")["scopes"], ref.alias)
    return Key(str(lake["id"]), ref.table), ref.name


def _replaced(context: HandlerContext, found: refs.Located, change: Change) -> tuple[Issue, ...]:
    """DROPPED_ENTRY_REPLACED when the change took the place of a dropped table's note and
    contract: restoring that table now brings it back without them. Once its trash item is
    gone (`storage.trash_list`), no restore is named: it cannot come back."""
    tid = change.replaced_dropped
    if tid is None:
        return ()
    head = f"a dropped table named {found.ref.name} (trash id {tid}) had a note or contract, "
    trash = asker(context)("storage.trash_list")["trash"]
    if not any(str(item["trash_id"]) == tid for item in trash):
        return (
            Issue(
                "DROPPED_ENTRY_REPLACED",
                f"{head}which this one replaced; its trash item is gone, so that table cannot "
                "come back",
                "Nothing to do: the note and contract are this table's own now.",
            ),
        )
    return (
        Issue(
            "DROPPED_ENTRY_REPLACED",
            f"{head}which this one replaced: restoring it brings it back without them",
            f"If you restore it (debox dataset restore {tid}), set its contract and note "
            "again: debox dataset contract, debox dataset annotate.",
        ),
    )


def _note(text: str) -> str | None:
    """The note to keep, trimmed; None (clear) when it is empty."""
    note = text.strip()
    if len(note) > MAX_NOTE_CHARS:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"the note is {len(note)} characters, over the {MAX_NOTE_CHARS} a note may have",
            "Say in a few lines what the table holds and where it comes from; keep longer "
            "documents in a file of a scope and name it in the note.",
        )
    try:
        note.encode("utf-8")
    except UnicodeEncodeError:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "the note holds characters that are not text (a lone surrogate)",
            "Pass the note as plain text.",
        ) from None
    return note or None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


HANDLERS = (Annotate, Contract, ContractRules, TableEntry)
