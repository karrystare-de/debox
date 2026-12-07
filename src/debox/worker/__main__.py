"""`python -m debox.worker`: run one ticket in this runtime and send its result back.

1. Take the protocol's own copies of stdin and stdout, then point file descriptor 0 at the
   null device and descriptor 1 at stderr (`sys.stdout` too). A plugin, a driver or a child
   process that prints or reads cannot touch the channel; what it prints reaches the
   owner's terminal on stderr.
2. Read exactly one ticket frame. Close stdin, unless the call opens a cursor: then the
   worker serves it (`_serve_cursor`), sending a batch frame per request until the source
   ends, main closes it or stdin ends, and then the final result.
3. Check the ticket's schema version (`TICKET_VERSION`) and that this runtime has main's
   debox and plugin versions (`RUNTIME_STALE`).
4. Register the modules the ticket names (its operation, children, answers and deferred
   writes): managing modules from `debox.modules`, a plugin by importing `debox_<name>` and
   reading its `MODULE`. A module that is neither is `PLUGIN_NOT_INSTALLED`.
5. Run the ticket with `TicketRun`, write its value into the ticket's temp folder as an Arrow
   IPC file, send the result frame and exit 0. A result over the frame limit goes back failed
   with `FRAME_TOO_LARGE`, keeping only what main must still do: the call's effects.

A ticket that is refused still gets a failed result, so main learns why. Only a stream that
never carries a whole ticket (or no ticket id) ends without one: exit 2, and the reason on
stderr. The ticket is never written anywhere: it lives in this process's memory only.

`serve(channel_in, channel_out)` is steps 2 to 5 over any pair of streams; `main` sets up the
process first. stderr is UTF-8 (main forwards it to its own stderr, a notebook cell's
output too). `--debug` prints where a bug happened, file:line only (main passes it when it
runs with DEBOX_DEBUG=1: the worker's clean environment has no DEBOX_* variable).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import importlib
import io
import json
import os
import platform
import re
import sys
from collections.abc import Iterator, Sequence
from importlib import metadata
from pathlib import Path
from typing import IO

from debox.contracts import (
    BatchMessage,
    BatchRequest,
    DispatchResult,
    Effect,
    Issue,
    RuntimeResult,
    Status,
    Ticket,
)
from debox.core.errors import DeboxError, ErrorCategory
from debox.runtime import ModuleSpec, TicketRun, opens_cursor
from debox.runtime.channel import (
    channel_corrupt,
    check_frame_size,
    check_hint,
    read_frame,
    write_frame,
)
from debox.runtime.dispatcher import debug_on, unexpected
from debox.runtime.planner import debox_version
from debox.runtime.ticketrun import fail_result
from debox.runtime.values import read_value_in, write_value

EXIT_OK = 0
EXIT_NOT_SENT = 1  # the result could not be sent: main sees RUNTIME_CRASHED
EXIT_NO_TICKET = 2  # no whole ticket arrived, so there is nobody to answer
_REQUIREMENT = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")  # a requirement's name
_EXTRA = re.compile(r"\bextra\s*==")  # its marker names an extra


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    _utf8_stderr()
    if args.debug:
        debug_on()
    if args.self_test:
        return _self_test(_take_stdout())
    channel_in, channel_out = _take_std_streams()
    return serve(channel_in, channel_out)


def serve(channel_in: IO[bytes], channel_out: IO[bytes]) -> int:
    """Answer the one ticket that arrives on `channel_in` on `channel_out` (the worker loop,
    without the process set-up); the exit code."""
    try:
        raw = _read_ticket(channel_in)
    except EOFError:
        _say("NO_TICKET", "no whole ticket arrived on stdin", _START_HINT)
        return EXIT_NO_TICKET
    except DeboxError as exc:
        _say(exc.code, exc.message, exc.hint)
        return EXIT_NO_TICKET
    result = _answer(raw, channel_in, channel_out)
    if result is None:
        return EXIT_NO_TICKET
    try:
        write_frame(channel_out, "result", _encoded(result))
        channel_out.close()
    except OSError:  # main is gone: nobody is left to answer
        return EXIT_NOT_SENT
    return EXIT_OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m debox.worker",
        description="Run one debox ticket, read from stdin; the result goes to stdout. "
        "Main starts this inside a runtime: run it by hand only with --self-test.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="import every installed feature's packages, print their versions as JSON, and "
        "exit 1 if one fails to import",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="print where a bug happened (file and line, never its message) on stderr; main "
        "passes it when it runs with DEBOX_DEBUG=1",
    )
    return parser


def _utf8_stderr() -> None:
    """stderr in UTF-8 whatever the console's code page: main decodes what it forwards as
    UTF-8 (a character that cannot be encoded is escaped, never an error)."""
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")


# -- the channel ----------------------------------------------------------------------------

_START_HINT = (
    "The worker runs a ticket main sends it; start it through debox (a runtime call), or run "
    "python -m debox.worker --self-test to check this environment."
)


def _take_std_streams() -> tuple[IO[bytes], IO[bytes]]:
    """The channel's own stdin and stdout. Afterwards descriptor 0 reads the null device and
    descriptor 1 writes to stderr, for this process and the processes it starts."""
    channel_in = os.fdopen(_binary(os.dup(0)), "rb")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    return channel_in, _take_stdout()


def _take_stdout() -> IO[bytes]:
    """A copy of stdout that only debox writes to. Afterwards descriptor 1 and `sys.stdout`
    write to stderr, so what a plugin, a driver or a child process prints ends up there."""
    sys.stdout.flush()
    saved = os.fdopen(_binary(os.dup(1)), "wb")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return saved


def _binary(fd: int) -> int:
    if sys.platform == "win32":  # no newline translation on the channel's descriptors
        import msvcrt

        msvcrt.setmode(fd, os.O_BINARY)
    return fd


def _read_ticket(channel_in: IO[bytes]) -> bytes:
    kind, payload = read_frame(channel_in)
    if kind != "ticket":
        raise DeboxError(
            ErrorCategory.INTERNAL,
            "NO_TICKET",
            f"the worker's first frame is a {kind}, not a ticket",
            _START_HINT,
        )
    return payload


def _encoded(result: RuntimeResult) -> bytes:
    """The result frame's payload. A result over the frame limit goes back failed instead, with
    FRAME_TOO_LARGE: without its report, value and child runs, and with its effects (what main
    must still do for the call) unless even they are over the limit."""
    payload = result.to_bytes()
    try:
        check_frame_size(len(payload))
    except DeboxError as exc:
        return _too_large(result, Issue.from_error(exc))
    return payload


def _too_large(result: RuntimeResult, issue: Issue) -> bytes:
    kept = _failed_payload(result, issue, result.effects)
    try:
        check_frame_size(len(kept))
    except DeboxError:  # the last resort, and never a silent one
        lost = f"; the call's {len(result.effects)} effect(s) are over it too and were dropped"
        return _failed_payload(result, dataclasses.replace(issue, message=issue.message + lost))
    return kept


def _failed_payload(result: RuntimeResult, issue: Issue, effects: tuple[Effect, ...] = ()) -> bytes:
    """`result` failed with only `issue`: no report, value or child runs."""
    outcome = result.outcome
    failed = DispatchResult(
        outcome.get("run_id", ""), outcome.get("operation", ""), Status.FAILED, errors=(issue,)
    )
    return RuntimeResult(result.ticket_id, failed.to_dict(), effects=effects).to_bytes()


def _say(code: str, message: str, hint: str | None) -> None:
    """A reason on stderr, for an exit without a result (never the ticket's contents)."""
    print(f"debox worker: {code}: {message}", file=sys.stderr)
    if hint:
        print(f"  hint: {hint}", file=sys.stderr)


# -- one ticket ----------------------------------------------------------------------------


def _answer(raw: bytes, channel_in: IO[bytes], channel_out: IO[bytes]) -> RuntimeResult | None:
    """The result for the ticket in `raw`: its run's, or a failed one saying why it was
    refused. None when `raw` names no ticket to answer."""
    try:
        return _run(Ticket.from_bytes(raw), channel_in, channel_out)
    except DeboxError as exc:
        issue = Issue.from_error(exc)
    except Exception as exc:  # a bug: its type only, since messages can carry secrets
        issue = unexpected(exc, "the worker", _field(raw, "run_id"))
    return _refusal(raw, issue)


def _run(ticket: Ticket, channel_in: IO[bytes], channel_out: IO[bytes]) -> RuntimeResult:
    _check_versions(ticket)
    specs = _specs(ticket)
    cursor = _opens_cursor(ticket, specs)
    if not cursor:  # a cursor reads its requests from it
        channel_in.close()
    run = TicketRun(ticket, specs, read_value_in(ticket))
    if cursor:
        return _serve_cursor(run, channel_in, channel_out)
    result = run.result()
    if run.value is None:
        return result
    try:
        name = write_value(run.value, Path(ticket.temp))
    except DeboxError as exc:  # the call ran: its effects and child runs still go back
        return fail_result(result, Issue.from_error(exc))
    return dataclasses.replace(result, value_file=name)


def _serve_cursor(run: TicketRun, channel_in: IO[bytes], channel_out: IO[bytes]) -> RuntimeResult:
    """Open the cursor and send its first batch, then answer a request with the next batch
    until the source runs out, main asks to close, or its stdin ends. The final result is
    returned (the caller sends it). A batch that cannot be sent ends the cursor and fails
    the call, keeping its effects."""
    try:
        message = run.batch()
        while True:
            try:
                _send_batch(run, message, Path(run.ticket.temp), channel_out)
            except DeboxError as exc:  # too large, or its value did not write
                return fail_result(run.close(), Issue.from_error(exc))
            if message.done:
                break
            try:
                request = _next_request(channel_in, run.ticket.runtime)
            except DeboxError as exc:  # bytes that are not a request: nothing more is served
                return fail_result(run.close(), Issue.from_error(exc))
            if request is None or request.close:
                break
            message = run.batch(request.size)  # a request grants nothing: its size only
        return run.close()
    except BaseException:  # a bug or a broken channel: the source is still cancelled
        # (a broken pipe means main is gone: nobody is left to hear the effects, so the
        # OSError goes on to a bare refusal instead of a result that keeps them)
        with contextlib.suppress(Exception):
            run.close()
        raise


def _send_batch(run: TicketRun, message: BatchMessage, temp: Path, channel_out: IO[bytes]) -> None:
    """The batch as a frame: its rows are an Arrow file in the temp folder, named in it."""
    name = write_value(run.value, temp) if run.value is not None else None
    write_frame(channel_out, "batch", dataclasses.replace(message, value_file=name).to_bytes())


def _next_request(channel_in: IO[bytes], runtime: str | None) -> BatchRequest | None:
    """The next request main sent, or None when its end of the channel is closed. It is read
    from the same buffered stream as the ticket, which may hold bytes read ahead."""
    try:
        kind, payload = read_frame(channel_in, runtime=runtime)
    except EOFError:
        return None
    if kind != "request":
        raise channel_corrupt(f"a {kind} frame where it expected a request", runtime)
    return BatchRequest.from_bytes(payload)


def _check_versions(ticket: Ticket) -> None:
    mine = debox_version()
    if ticket.debox_version != mine:
        raise _stale(ticket, f"this runtime has debox {mine}, and main runs {ticket.debox_version}")
    for name, wanted in sorted(ticket.plugin_versions.items()):
        try:
            have = metadata.version(f"debox-{name}")
        except metadata.PackageNotFoundError:
            have = "none"
        if have != wanted:
            raise _stale(
                ticket,
                f"this runtime has debox-{name} {have}, and main runs {wanted}",
                missing=name if have == "none" else None,
            )


def _stale(ticket: Ticket, message: str, *, missing: str | None = None) -> DeboxError:
    name = ticket.runtime or "NAME"
    if missing is not None:  # a plugin that is not installed: rebuilding would not add it
        return DeboxError(
            ErrorCategory.CONFLICT,
            "RUNTIME_STALE",
            message,
            f"Install the plugin into the runtime: debox runtimes install {name} {missing}",
        )
    return DeboxError(
        ErrorCategory.CONFLICT,
        "RUNTIME_STALE",
        message,
        f"Main syncs a stale runtime before it uses it. If this repeats, rebuild it: "
        f"debox runtimes reset {name}",
    )


def _specs(ticket: Ticket) -> tuple[ModuleSpec, ...]:
    """The specs of every module the ticket names, each once."""
    operations = [
        ticket.operation,
        *(c.operation for c in ticket.children),
        *(a.call.operation for a in ticket.answers),
        *(d.call.operation for d in ticket.deferred),
    ]
    names = dict.fromkeys(op.split(".")[0] for op in operations)
    return tuple(_spec(name, ticket) for name in names)


def _spec(name: str, ticket: Ticket) -> ModuleSpec:
    """A managing module's spec, or a plugin's `MODULE` from `debox_<name>`."""
    from debox.modules import MODULES

    for spec in MODULES:
        if spec.name == name:
            return spec
    package = f"debox_{name}"
    if not name.isidentifier():
        raise _not_installed(name, ticket)
    try:
        module = importlib.import_module(package)
    except ModuleNotFoundError as exc:
        if exc.name != package:  # the plugin is there, but something it imports is not
            raise _broken(name, ticket, type(exc).__name__) from None
        raise _not_installed(name, ticket) from None
    except Exception as exc:  # its import failed: the type only
        raise _broken(name, ticket, type(exc).__name__) from None
    spec = getattr(module, "MODULE", None)
    if not isinstance(spec, ModuleSpec) or spec.name != name:
        raise _broken(name, ticket, f"its MODULE is not the {name!r} module")
    return spec


def _not_installed(name: str, ticket: Ticket) -> DeboxError:
    runtime = ticket.runtime or "NAME"
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "PLUGIN_NOT_INSTALLED",
        f"the module {name!r} is not in this runtime: no debox module and no plugin debox-{name}",
        f"Install the plugin into the runtime: debox runtimes install {runtime} {name}. "
        f"If it is installed, rebuild the runtime: debox runtimes reset {runtime}",
    )


def _broken(name: str, ticket: Ticket, why: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INTERNAL,
        "PLUGIN_BROKEN",
        f"the plugin debox-{name} does not load in this runtime ({why})",
        check_hint(ticket.runtime),
    )


def _opens_cursor(ticket: Ticket, specs: Sequence[ModuleSpec]) -> bool:
    handler = next((h for s in specs for h in s.handlers if h.name == ticket.operation), None)
    return handler is not None and opens_cursor(handler)


def _refusal(raw: bytes, issue: Issue) -> RuntimeResult | None:
    """A failed result for a ticket that did not run; None if `raw` names no ticket."""
    ticket_id = _field(raw, "ticket_id")
    if not ticket_id:
        _say(issue.code, issue.message, issue.hint)
        return None
    refused = DispatchResult(
        _field(raw, "run_id"), _field(raw, "operation"), Status.FAILED, errors=(issue,)
    )
    return RuntimeResult(ticket_id, refused.to_dict())


def _field(raw: bytes, key: str) -> str:
    """A text field of the ticket's JSON, read without trusting the rest ("" if missing)."""
    try:
        value = json.loads(raw.decode("utf-8")).get(key)
    except (UnicodeDecodeError, ValueError, AttributeError):
        return ""
    return value if isinstance(value, str) else ""


# -- the self-test -------------------------------------------------------------------------


def _self_test(out: IO[bytes]) -> int:
    """Import debox, every plugin, and the installed packages they need (a plugin's extras:
    the features installed here; debox's base only: a runtime installs it without extras),
    then write the versions as JSON to `out`, the saved stdout (what an import prints goes to
    stderr). Exit 1 if anything fails to import."""
    packages: dict[str, str] = {}
    failed: dict[str, str] = {}
    imports = _import_names()
    for dist in _debox_distributions():
        name = _normal(dist.metadata["Name"])
        packages[name] = dist.version
        if name != "debox":
            _check_plugin(name, failed)
        for requirement in dist.requires or ():
            needed, for_extra = _requirement(requirement)
            if needed == "debox" or (name == "debox" and for_extra):
                continue
            try:
                packages[needed] = metadata.version(needed)
            except metadata.PackageNotFoundError:
                continue  # a feature not installed in this runtime
            for top in imports.get(needed, [needed.replace("-", "_")]):
                _try_import(top, needed, failed)
    report = {
        "debox": debox_version(),
        "python": platform.python_version(),
        "packages": packages,
        "failed": failed,
    }
    out.write(json.dumps(report, indent=2, sort_keys=True).encode("utf-8") + b"\n")
    out.close()
    return 1 if failed else 0


def _debox_distributions() -> Iterator[metadata.Distribution]:
    """debox, and every installed plugin: a `debox-<name>` distribution that needs debox."""
    seen: set[str] = set()
    for dist in metadata.distributions():
        name = _normal(dist.metadata["Name"] or "")
        if name in seen:
            continue
        needs_debox = any(_requirement(r)[0] == "debox" for r in dist.requires or ())
        if name == "debox" or (name.startswith("debox-") and needs_debox):
            seen.add(name)
            yield dist


def _check_plugin(name: str, failed: dict[str, str]) -> None:
    package = "debox_" + name.removeprefix("debox-").replace("-", "_")
    try:
        module = importlib.import_module(package)
    except Exception as exc:  # reported, not raised: the self-test checks them all
        failed[name] = type(exc).__name__
        return
    if not isinstance(getattr(module, "MODULE", None), ModuleSpec):
        failed[name] = f"{package} has no MODULE"


def _try_import(top: str, name: str, failed: dict[str, str]) -> None:
    try:
        importlib.import_module(top)
    except Exception as exc:  # reported, not raised: the self-test checks them all
        failed[name] = f"{type(exc).__name__} importing {top}"


def _import_names() -> dict[str, list[str]]:
    """Normalized distribution name -> the top-level names to import for it: the one that
    matches the distribution's name when there is one (duckdb's wheel also ships
    `adbc_driver_duckdb`, which needs a package duckdb does not require), else all it installs."""
    found: dict[str, list[str]] = {}
    for top, dists in metadata.packages_distributions().items():
        for dist in dists:
            found.setdefault(_normal(dist), []).append(top)
    return {
        dist: [top for top in tops if _normal(top) == dist] or tops for dist, tops in found.items()
    }


def _requirement(text: str) -> tuple[str, bool]:
    """A requirement's normalized name, and whether it belongs to an extra."""
    match = _REQUIREMENT.match(text)
    return (_normal(match.group(1)) if match else "", _EXTRA.search(text) is not None)


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


if __name__ == "__main__":
    sys.exit(main())
