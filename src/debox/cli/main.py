"""`debox [--tenant T] [--environment E] [--json] <group> <operation> [args]`.

Commands are generated from every registered operation's Params. Everything runs through
a Session (one Dispatcher), which is always closed, also on Ctrl-C and SIGTERM."""

from __future__ import annotations

import argparse
import difflib
import getpass
import re
import signal
import sys
from collections.abc import Sequence

import debox
from debox.cli.complete import SCRIPTS, SHELLS, candidates, groups, is_bool, values
from debox.cli.render import EXIT, flag, issue_lines, render
from debox.contracts import DispatchResult, Issue, Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import FieldInfo, describe
from debox.core.tenant import debox_home, resolve_tenant
from debox.runtime import OperationInfo
from debox.session import Session, session

PREFIX = "p_"  # argparse dest of a field, so fields never clash with global options


class ArgError(Exception):
    def __init__(self, message: str, hint: str) -> None:
        super().__init__(message)
        self.message, self.hint = message, hint


class Parser(argparse.ArgumentParser):
    def error(self, message: str):  # argparse would print usage; we print a fix instead
        hint = f"Run: {self.prog} --help"
        m = re.search(r"invalid choice: '([^']*)' \(choose from (.*)\)", message)
        if m:
            near = difflib.get_close_matches(m[1], re.findall(r"[\w.-]+", m[2]), n=1)
            hint = (f"Did you mean `{near[0]}`? " if near else "") + hint
        raise ArgError(message, hint)


def _globals(parser: argparse.ArgumentParser, *, top: bool) -> None:
    # below the top level, SUPPRESS keeps a subcommand from resetting the top-level value
    d = (lambda v: v) if top else (lambda v: argparse.SUPPRESS)
    parser.add_argument(
        "--tenant", default=d(None), help="tenant (default: DEBOX_TENANT, else the only one)"
    )
    parser.add_argument("--environment", default=d(None), help="environment, e.g. dev or prod")
    parser.add_argument(
        "--json", action="store_true", default=d(False), help="print the result contract as JSON"
    )


def _field_help(f: FieldInfo) -> str:
    text = f.help or ""
    if f.required and not f.positional:
        text += " (required)"
    elif not f.required and f.default is not None:
        text += f" (default: {f.default})"
    return text.strip()


def _add_field(p: argparse.ArgumentParser, f: FieldInfo) -> None:
    dest, help_ = PREFIX + f.name, _field_help(f)
    if f.positional:
        p.add_argument(dest, nargs="?", default=argparse.SUPPRESS, metavar=flag(f), help=help_)
    elif is_bool(f):
        p.add_argument(
            flag(f),
            dest=dest,
            action=argparse.BooleanOptionalAction,
            default=argparse.SUPPRESS,
            help=help_,
        )
    else:
        meta = "{" + ",".join(map(str, f.choices)) + "}" if f.choices else f.name.upper()
        p.add_argument(flag(f), dest=dest, default=argparse.SUPPRESS, metavar=meta, help=help_)


def build_parser(ops: list[OperationInfo]) -> Parser:
    parser = Parser(prog="debox", description="debox: a personal data engineering workbench.")
    parser.add_argument("--version", action="version", version=f"debox {debox.__version__}")
    _globals(parser, top=True)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    for group, members in groups(ops).items():
        gp = sub.add_parser(group, help=", ".join(sorted(members)))
        gp.set_defaults(group_parser=gp)
        _globals(gp, top=False)
        opsub = gp.add_subparsers(dest="op", metavar="OPERATION")
        for name, info in sorted(members.items()):
            op = opsub.add_parser(name, help=info.help, description=info.help)
            op.set_defaults(info=info)
            _globals(op, top=False)
            for f in describe(info.params_cls):
                _add_field(op, f)
    comp = sub.add_parser("completion", help="print a shell completion script")
    comp.add_argument("shell", choices=SHELLS)
    return parser


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _prompt(f: FieldInfo) -> str | None:
    """Ask for one missing value; choices and known names are numbered."""
    options = values(f)
    for i, o in enumerate(options, 1):
        print(f"  {i}) {o}")
    label = f.name + (f" ({f.help.rstrip('.')})" if f.help else "") + ": "
    try:
        answer = getpass.getpass(label) if f.secret else input(label).strip()
    except EOFError:
        return None
    if options and answer.isdigit() and 1 <= int(answer) <= len(options):
        return options[int(answer) - 1]
    return answer or None


def _failed(operation: str, exc: DeboxError) -> DispatchResult:
    return DispatchResult(new_id(), operation, Status.FAILED, errors=(Issue.from_error(exc),))


def _resolve_tenant(argv: list[str]) -> int:
    """Hidden `debox _tenant [NAME]`: print the tenant a session would use (run scripts)."""
    try:
        print(resolve_tenant(debox_home(), argv[0] if argv else None).name)
        return 0
    except DeboxError as exc:
        print("\n".join(issue_lines("error", Issue.from_error(exc), [])), file=sys.stderr)
        return EXIT.get(exc.category, 1)


def _raise_on_sigterm(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_complete"]:
        words = [w if w != '""' else "" for w in argv[1:]]  # PowerShell passes '' as ""
        with Session(None) as s:
            found = candidates(words, s.operations())
        print("\n".join(found))
        return 0
    if argv[:1] == ["_tenant"]:
        return _resolve_tenant(argv[1:])

    lister = Session(None)  # tenant commands need no tenant; it also lists the operations
    active = lister
    as_json = "--json" in argv
    previous = signal.signal(signal.SIGTERM, _raise_on_sigterm)
    try:
        parser = build_parser(lister.operations())
        try:
            args = parser.parse_args(argv)
        except ArgError as exc:
            err = DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_ARGS", exc.message, exc.hint)
            return render(_failed("debox", err), as_json=as_json, fields=[])
        if args.command is None:
            parser.print_help(sys.stderr)
            return 2
        if args.command == "completion":
            print(SCRIPTS[args.shell], end="")
            return 0
        info: OperationInfo | None = getattr(args, "info", None)
        if info is None:
            args.group_parser.print_help(sys.stderr)
            return 2
        fields = describe(info.params_cls)
        raw = {k[len(PREFIX) :]: v for k, v in vars(args).items() if k.startswith(PREFIX)}
        if info.needs_tenant:
            try:
                active = session(args.tenant, args.environment)
            except DeboxError as exc:
                return render(_failed(info.name, exc), as_json=args.json, fields=fields)
        if not args.json and _interactive():
            for f in fields:
                if f.required and f.name not in raw and (answer := _prompt(f)) is not None:
                    raw[f.name] = answer
        result = active.dispatch(info.name, from_cli=True, **raw)
        return render(result, as_json=args.json, fields=fields)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    finally:
        signal.signal(signal.SIGTERM, previous)
        if active is not lister:
            active.close()
        lister.close()
