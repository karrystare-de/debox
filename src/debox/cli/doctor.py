"""`debox doctor`: every module's checks in one summary, with the fixes."""

from __future__ import annotations

import argparse
import dataclasses
import json

from debox.cli.render import EXIT_PARTIAL, issue_lines, render
from debox.contracts import DispatchResult, Issue, Status
from debox.core.errors import DeboxError
from debox.core.ids import new_id
from debox.dispatch import OperationInfo
from debox.session import session


def doctor(args: argparse.Namespace, ops: list[OperationInfo]) -> int:
    """Run every `<module>.doctor` operation and print one summary with the fixes. Exits 5
    when any check found something (a warning or an error), 0 when all are clean."""
    checks = [o for o in ops if o.name.endswith(".doctor")]
    if not checks:
        print(json.dumps({"doctors": []}) if args.json else "no checks yet")
        return 0
    try:
        s = session(args.tenant, args.environment)
    except DeboxError as exc:
        failed = DispatchResult(new_id(), "doctor", Status.FAILED, errors=(Issue.from_error(exc),))
        return render(failed, as_json=args.json, fields=[])
    with s:
        results = [_skip_without_tenant(s.dispatch(o.name)) for o in checks]
    if args.json:
        print(json.dumps({"doctors": [r.to_dict() for r in results]}, indent=2, default=str))
    else:
        for r in results:
            clean = r.status is Status.SUCCESS and not r.warnings
            state = "skipped" if _skipped(r) else "ok" if clean else _state(r)
            print(f"{r.operation}: {state}")
            for kind, issues in (("error", r.errors), ("warning", r.warnings)):
                for issue in issues:
                    print("\n".join("  " + x for x in issue_lines(kind, issue, [])))
        skipped = sum(map(_skipped, results))
        found = sum(map(_found, results))
        print(
            f"{len(results)} checks, {found} with findings"
            + (f", {skipped} skipped" if skipped else "")
        )
    return EXIT_PARTIAL if any(map(_found, results)) else 0


def _state(result: DispatchResult) -> str:
    """A check that ran and found something: "found" when it succeeded with warnings (a
    check that "succeeded" beside a warning reads as a contradiction), else its status."""
    return "found" if result.status is Status.SUCCESS else result.status.value


def _found(result: DispatchResult) -> bool:
    """The check found something (a skipped one did not run)."""
    return not _skipped(result) and (result.status is not Status.SUCCESS or bool(result.warnings))


def _skip_without_tenant(result: DispatchResult) -> DispatchResult:
    """A check that needs a tenant, on a fresh install: skipped, not failed."""
    if result.ok or result.errors[0].code != "TENANT_REQUIRED":
        return result
    why = result.errors[0]
    note = Issue("SKIPPED_NO_TENANT", "skipped: no tenant chosen", why.hint)
    return dataclasses.replace(result, status=Status.SUCCESS, errors=(), warnings=(note,))


def _skipped(result: DispatchResult) -> bool:
    return any(w.code == "SKIPPED_NO_TENANT" for w in result.warnings)
