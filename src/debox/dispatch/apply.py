"""What main does with a runtime's result envelope.

`apply_result` trusts nothing in the envelope that the ticket does not allow: it refuses an
envelope for another ticket (TICKET_MISMATCH), records the runtime's child runs under the
call's run, and applies each effect in order as a child dispatch from the effect's module,
through the normal gates, only if the ticket deferred it. The first effect that fails makes
the call PARTIAL with its error; the effects after it are not applied (they may depend on
it), and a warning says how many. The applied effects' reports go, in order, in the
report's `effects` (replacing any the handler set), and the artifacts they touched join the
call's. When any `storage.write_file` effect was applied (a download), the report's `files`
lists each file written (`download_report`), also replacing any the handler set.
"""

from __future__ import annotations

from typing import Any

from debox.contracts import DispatchResult, Effect, Issue, RuntimeResult, Status, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch.files import download_report
from debox.dispatch.grants import Grants
from debox.dispatch.handler import HandlerContext, Outcome
from debox.dispatch.wire import FOLDER_WRITE, fields_from_json


def apply_result(context: HandlerContext, ticket: Ticket, result: RuntimeResult) -> Outcome:
    """The call's outcome in main. `context` is the executor module's context (effects are
    applied with `dispatch_for`, as the module that asked for them)."""
    if result.ticket_id != ticket.ticket_id:
        raise DeboxError(
            ErrorCategory.PERMISSION,
            "TICKET_MISMATCH",
            f"a runtime result for ticket {result.ticket_id} arrived for ticket {ticket.ticket_id}",
            "Main accepts one result per ticket, from the runtime it started for it. Run the "
            "call again; if it repeats, check the runtime: debox runtimes check NAME.",
        )
    ran = DispatchResult.from_dict(dict(result.outcome))
    warnings, errors = list(ran.warnings), list(ran.errors)
    note = context.dispatcher.record_imported(result.child_runs, ticket.run_id)
    if note:
        warnings.append(note)
    reports: list[dict[str, Any]] = []
    written: list[dict[str, Any]] = []  # the storage.write_file reports: files written
    artifacts = list(ran.artifacts)
    grants = Grants.from_ticket(ticket)
    failed: Issue | None = None
    for effect in result.effects:
        try:
            res = _apply(context, grants, effect)
        except DeboxError as exc:
            failed = Issue.from_error(exc)
            break
        reports.append(dict(res.report))
        if effect.operation == FOLDER_WRITE:
            written.append(dict(res.report))
        warnings += res.warnings
        artifacts += [a for a in res.artifacts if a not in artifacts]
    status = ran.status
    if failed is not None:
        errors.append(failed)
        status = Status.FAILED if ran.status is Status.FAILED else Status.PARTIAL
        skipped = len(result.effects) - len(reports) - 1
        if skipped:
            warnings.append(
                Issue(
                    "EFFECTS_SKIPPED",
                    f"{skipped} later effect(s) of this call were not applied",
                    "Effects apply in order and stop at the first that fails: fix its error, "
                    "then run the call again.",
                )
            )
    report = dict(ran.report)
    if result.effects:
        report["effects"] = reports
    if written:
        report["files"] = download_report(Outcome(report={"effects": written}))
    return Outcome(
        status,
        report,
        tuple(warnings),
        tuple(errors),
        ran.metrics,
        classification=ran.classification,
        artifacts=tuple(artifacts),
    )


def _apply(context: HandlerContext, grants: Grants, effect: Effect) -> DispatchResult:
    """One effect, only if the ticket deferred it and the grant is not used yet; raises its
    error. Params a defer allocated take the grant's ids, whatever the envelope says."""
    grant = grants.use(effect.module, effect.operation, effect.params)
    if effect.value_file is not None:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "VALUE_NOT_DEFERRABLE",
            f"the {effect.operation} effect carries a value file, which this debox does not apply",
            "Write the data into the call's temp folder and pass its path as `staged` "
            "(or `from_file`).",
        )
    cls = context.dispatcher.handler_for(effect.operation)
    params = fields_from_json(cls.params_cls, {**effect.params, **grant.ids})
    return context.dispatch_for(effect.module, effect.operation, **params)
