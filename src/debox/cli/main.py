"""`debox [--tenant T] [--environment E] [--json] <group> <operation> [args]`.

Commands are generated from every registered operation's Params. Everything runs through
a Session (one Dispatcher), which is always closed, also on Ctrl-C and SIGTERM."""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import getpass
import json
import re
import signal
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import debox
from debox.cli.complete import (
    GLOBAL_FLAGS,
    SCRIPTS,
    SHELLS,
    candidates,
    groups,
    is_bool,
    values,
)
from debox.cli.doctor import doctor
from debox.cli.render import EXIT, exit_code, flag, issue_lines, issues, render
from debox.contracts import DispatchResult, Issue, Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import FieldInfo, check_cli, describe, list_type, pairs_type, parse
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import OperationInfo, missing_value, moved_hint
from debox.dispatch.files import split_dir_name
from debox.session import Session, operations, session

PREFIX = "p_"  # argparse dest of a field, so fields never clash with global options
REST = "rest_of_operation"  # argparse dest of the words after a `params_of` field's operation


class ArgError(Exception):
    def __init__(self, message: str, hint: str) -> None:
        super().__init__(message)
        self.message, self.hint = message, hint


class Parser(argparse.ArgumentParser):
    def error(self, message: str):  # argparse would print usage; we print a fix instead
        hint = f"Run: {self.prog} --help"
        m = re.search(r"invalid choice: '([^']*)' \(choose from (.*)\)", message)
        if m and not message.startswith("argument -"):  # a sub-command: its name is no value
            group = self.prog.split()[-1]  # `debox storage`: the operation's group
            moved = moved_hint(f"{group}.{m[1].replace('-', '_')}")
            near = difflib.get_close_matches(m[1], re.findall(r"[\w.-]+", m[2]), n=1)
            if moved is not None:  # where it went, not a close name
                hint = moved
            elif near:
                hint = f"Did you mean `{near[0]}`? {hint}"
        raise ArgError(_without_values(message), hint)


def _without_values(message: str) -> str:
    """argparse's message without what the user typed as a flag's value (a password may be
    there): the text after `=`, and an option's invalid choice. A sub-command's choice stays."""
    ignored = re.match(r"argument (-[^:]*): ignored explicit argument ", message, re.DOTALL)
    if ignored:  # `--dry-run/--no-dry-run` -> the long flag, `--dry-run`
        names = ignored[1].split("/")
        return f"`{next((n for n in names if n.startswith('--')), names[0])}` takes no value"
    message = re.sub(r"(ambiguous option: [^=\s]+)=\S*", r"\1", message)
    return re.sub(r"^(argument -[^:]*: invalid choice):? '[^']*'", r"\1", message)


# Flags an operation used to take, with what to pass now: (operation, old flag) -> new flag.
RENAMED_FLAGS = {
    ("storage.write_file", "--overwrite"): "--if-exists overwrite",
    ("storage.copy_in", "--overwrite"): "--if-exists overwrite",
}


def _unknown_args(args: argparse.Namespace, extra: list[str]) -> None:
    """Unknown arguments: suggest the operation's closest flag (`--dry_run` -> `--dry-run`)."""
    info: OperationInfo | None = getattr(args, "info", None)
    operation = f"{args.command}.{getattr(args, 'op', '')}".replace("-", "_")
    where = " ".join(x for x in ("debox", args.command, getattr(args, "op", None)) if x)
    raise ArgError(*_unrecognized(extra, info, operation, where))


def _valid_flags(info: OperationInfo | None) -> list[str]:
    valid = list(GLOBAL_FLAGS)
    for f in describe(info.params_cls) if info is not None else ():
        if not f.positional:
            valid += [flag(f), "--no-" + flag(f)[2:]] if is_bool(f) else [flag(f)]
    return valid


def _unrecognized(
    extra: list[str], info: OperationInfo | None, operation: str, where: str
) -> tuple[str, str]:
    """The message and hint for words the parser did not take. Any of them may be a value (a
    password), so only the first unknown `--flag` is named (before its `=`), with the close
    flag; a word after it, a bare word and a `-x` word are counted, never shown."""
    first = next((x for x in extra if x.startswith("-")), "")
    shown = first.split("=", 1)[0] if first.startswith("--") else ""
    hidden = len(extra) - (1 if shown else 0)
    words = f"{hidden} word{'s' if hidden != 1 else ''}"
    if shown:
        message = f"unknown flag `{shown}`" + (f" (and {words} not shown)" if hidden else "")
    else:
        may = "they may be values" if hidden != 1 else "it may be a value"
        message = f"{words} it does not take (not shown: {may})"
    near = []
    if shown:
        near = difflib.get_close_matches(shown.replace("_", "-"), _valid_flags(info), n=1)
        renamed = RENAMED_FLAGS.get((operation, shown.replace("_", "-")))
        near = [renamed] if renamed else near
    hint = f"Run: {where} --help"
    if not shown and all(not x.startswith("-") for x in extra) and _takes_words(info):
        hint = f"Positional words go together, before the flags. {hint}"
    return message, (f"Did you mean `{near[0]}`? " if near else "") + hint


def _takes_words(info: OperationInfo | None) -> bool:
    """Whether the operation has a positional field that takes several words."""
    fields = describe(info.params_cls) if info is not None else ()
    return any(f.positional and list_type(f.type) is not None for f in fields)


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
    if f.secret:
        text += " (secret: pass - to type it hidden)"
    if f.required and not f.positional:
        text += " (required)"
    elif not f.required and f.default not in (None, (), [], {}):  # empty says nothing
        text += f" (default: {f.default})"
    if list_type(f.type) is not None:
        text += " (several: " + ("one word each)" if f.positional else "repeat the flag)")
    elif _takes_pairs(f):
        text += " (KEY=VALUE, repeat the flag; or one JSON object)"
    return text.strip()


def _takes_pairs(f: FieldInfo) -> bool:
    """A mapping field that takes KEY=VALUE flags (not explain's `params`: its operation's
    own flags follow it, or one JSON value)."""
    return pairs_type(f.type) is not None and not f.params_of and not f.positional


def _add_field(p: argparse.ArgumentParser, f: FieldInfo, *, nested: bool = True) -> None:
    """One argument per field. A list field takes several values: positional words
    (`nargs="*"`) or a repeated flag (`append`); `params.cli_value` reads them, a single JSON
    list included. A `params_of` field (explain's `params`) is a flag that takes JSON, and
    the words after its operation are kept for that operation's own parser (`_nested`). A
    mapping field is a repeated flag too: one KEY=VALUE each, or one JSON object."""
    dest, help_ = PREFIX + f.name, _field_help(f)
    many = list_type(f.type) is not None or _takes_pairs(f)
    if f.positional:
        nargs = "*" if many else "?"
        p.add_argument(dest, nargs=nargs, default=argparse.SUPPRESS, metavar=flag(f), help=help_)
    elif is_bool(f):
        p.add_argument(
            flag(f),
            dest=dest,
            action=argparse.BooleanOptionalAction,
            default=argparse.SUPPRESS,
            help=help_,
        )
    else:
        meta = (
            "{" + ",".join(map(str, f.choices)) + "}" if f.choices else f.name.rstrip("_").upper()
        )
        meta = "KEY=VALUE" if _takes_pairs(f) else meta
        action = "append" if many else "store"
        p.add_argument(
            flag(f), dest=dest, action=action, default=argparse.SUPPRESS, metavar=meta, help=help_
        )
    if f.params_of and nested:
        of = f.params_of.upper()
        p.add_argument(
            REST,
            nargs=argparse.REMAINDER,
            metavar="--PARAM VALUE",
            help=f"{of}'s own flags, as its own command takes them, e.g. --name x (to list "
            f"them: {p.prog} {of} --help)",
        )


def _fill(op: argparse.ArgumentParser, info: OperationInfo, *, nested: bool = True) -> None:
    """An operation's parser: its defaults, the global flags, and one argument per field."""
    op.set_defaults(info=info)
    _globals(op, top=False)
    for f in describe(info.params_cls):
        _add_field(op, f, nested=nested)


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
            dashed = [name.replace("_", "-")] if "_" in name else []  # `fetch-many` works too
            op = opsub.add_parser(name, aliases=dashed, help=info.help, description=info.help)
            _fill(op, info)
    checks = (
        "run every module's checks and print the fixes (exit code 5 when a check finds something)"
    )
    doc = sub.add_parser("doctor", help=checks, description=checks)
    _globals(doc, top=False)
    comp = sub.add_parser("completion", help="print a shell completion script")
    comp.add_argument("shell", choices=SHELLS)
    return parser


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


CONFIRM_TRIES = 3  # pairs a `confirm` field may be typed in before the command gives up


def _prompt(f: FieldInfo) -> str | None:
    """Ask for one missing value until it fits (twice for a `confirm` field); choices and
    known names are numbered. Enter (or end of input) skips: the operation then reports a
    required value missing, and an optional one (`ask`) is left out."""
    options = values(f)
    for i, o in enumerate(options, 1):
        print(f"  {i}) {o}")
    label = f.name + (f" ({f.help.rstrip('.')})" if f.help else "")
    label += ("" if f.required else " [Enter for none]") + ": "

    def ask() -> str | None:
        while True:
            try:
                answer = _read(f, label)
            except EOFError:
                return None
            if not answer:
                return None
            if options and answer.isdigit() and 1 <= int(answer) <= len(options):
                return options[int(answer) - 1]
            if f.choices and answer not in options:
                print(f"  pick 1-{len(options)} or one of: {', '.join(options)}")
                continue
            problem = None if f.secret else check_cli(answer, f.type)
            if problem is None:
                return answer
            print(f"  {problem}, got {answer!r}; try again")  # never for secrets

    return _confirmed(f, ask)


def _read(f: FieldInfo, label: str) -> str:
    """One answer from the terminal: hidden for a secret."""
    return getpass.getpass(label) if f.secret else input(label).strip()


def _confirmed(f: FieldInfo, ask: Callable[[], str | None]) -> str | None:
    """`ask()`'s answer; for a `confirm` field, typed again and compared (a typo in a
    passphrase that seals an export can't be undone). A mismatch asks for both again, at
    most CONFIRM_TRIES times, then CONFIRM_MISMATCH. No answer (Enter) needs no second."""
    for _ in range(CONFIRM_TRIES):
        answer = ask()
        if not f.confirm or not answer:
            return answer
        try:
            again = _read(f, f"{f.name} (again): ")
        except EOFError:
            again = None
        if again == answer:
            return answer
        print(f"  the two {f.name}s did not match; type it again")  # never the values
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "CONFIRM_MISMATCH",
        f"`{f.name}` and its second typing differed {CONFIRM_TRIES} times",
        f"Run the command again and type the same {f.name} twice; nothing was done.",
    )


def _read_secrets(raw: dict, fields: list[FieldInfo]) -> dict:
    """`--password -`: type the secret hidden (TTY) or read one line from stdin."""
    used = False
    for f in fields:
        if not (f.secret and raw.get(f.name) == "-"):
            continue
        if sys.stdin.isatty():  # a pipe gives one line: only a terminal is asked twice
            raw[f.name] = _confirmed(f, lambda f=f: getpass.getpass(f"{f.name}: "))
            continue
        if used:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "STDIN_USED",
                f"`{f.name}`: stdin already gave another secret",
                "Read only one secret from stdin; pass the others in a terminal.",
            )
        used = True
        line = sys.stdin.readline()
        if not line:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "STDIN_EMPTY",
                f"`{f.name}`: nothing to read on stdin",
                f"Pipe the secret in, e.g. `... --{f.name.replace('_', '-')} - < file`.",
            )
        raw[f.name] = line.rstrip("\r\n")
    return raw


def _split_file_name(raw: dict, fields: list[FieldInfo]) -> dict:
    """A file in a scope (`scope`, `dir` and `name`: a `FileSource`, files.show's params) is
    one `DIR/NAME` argument: split at the last `/` into `dir` and `name`, unless `--dir` was
    given too."""
    names = {f.name for f in fields}
    name = raw.get("name")
    if {"scope", "dir", "name"} <= names and "dir" not in raw and "/" in (name or ""):
        folder, leaf = split_dir_name(name)
        if not folder or not leaf:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_ARGS",
                f"{name!r} is not DIR/NAME: "
                + ("the folder" if not folder else "the name")
                + " is empty",
                "Give the folder and the file name, e.g. 2026/12/orders.csv (no leading or "
                "trailing /); a file in the scope's top folder is just its name.",
            )
        raw["dir"], raw["name"] = folder, leaf
    return raw


@dataclass
class _Nested:
    """The params of the operation a `params_of` field names (`debox runtimes explain
    OPERATION --name x`), from the words after it, parsed by that operation's own parser."""

    field: FieldInfo  # the field that holds them
    info: OperationInfo  # the operation they are for
    raw: dict[str, Any]  # its fields, as its own command line gave them


def _nested(
    args: argparse.Namespace, raw: dict, fields: list[FieldInfo], ops: list[OperationInfo]
) -> _Nested | None:
    """The words after a `params_of` field's operation, parsed by that operation's own
    parser: its flags, its types, its help. The global flags among them (--json, --tenant,
    --environment) are this command's. None without such a field, for an unknown operation
    (the operation reports it, with a close name) or when the params come as JSON
    (`--params`, the fallback, before or after the operation)."""
    f = next((g for g in fields if g.params_of), None)
    target = None if f is None else _operation(ops, raw.get(f.params_of))
    if f is None or target is None:
        return None
    own = describe(target.params_cls)
    rest = list(getattr(args, REST, None) or [])
    if not any(t.name == f.name for t in own):  # else the flag is the operation's own
        rest = _take_flag(rest, flag(f), raw, f.name)
    prog = f"debox {args.command} {args.op} {target.name}"
    parser = Parser(prog=prog, description=target.help)
    _fill(parser, target, nested=False)
    try:
        ns, extra = parser.parse_known_args(rest)
    except ArgError as exc:  # what its own command says for the same words, as its error
        args.json = args.json or "--json" in rest
        raise _refused(target, exc.message, exc.hint) from None
    for name in ("tenant", "environment", "json"):
        if name in vars(ns):
            setattr(args, name, getattr(ns, name))
    given = {k[len(PREFIX) :]: v for k, v in vars(ns).items() if k.startswith(PREFIX)}
    if f.name in raw:
        if given or extra:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_ARGS",
                f"{target.name}'s params came both as flags and as {flag(f)}",
                f"Give them one way: its own flags after {target.name} (see: {prog} --help), "
                f"or one JSON value with {flag(f)}.",
            )
        return None
    if extra:  # refused as its own command refuses them: the flag named, never a value
        raise _refused(target, *_unrecognized(extra, target, target.name, prog))
    return _Nested(f, target, given)


def _refused(target: OperationInfo, message: str, hint: str) -> DeboxError:
    """What the operation's own command says of its words, as its own INVALID_PARAMS."""
    cls = target.params_cls.__name__
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", f"{cls}: {message}", hint)


def _operation(ops: list[OperationInfo], name: object) -> OperationInfo | None:
    return next((o for o in ops if o.name == name), None)


def _take_flag(words: list[str], name: str, raw: dict, key: str) -> list[str]:
    """`words` without flag `name` (and its value), which goes into `raw[key]`."""
    out: list[str] = []
    it = iter(words)
    for w in it:
        if w == name:
            raw[key] = next(it, "")
        elif w.startswith(name + "="):
            raw[key] = w.split("=", 1)[1]
        else:
            out.append(w)
    return out


def _ask_missing(raw: dict, fields: list[FieldInfo]) -> None:
    """Ask for each required field not given, and each optional one marked `ask`."""
    for f in fields:
        if (f.required or f.ask) and f.name not in raw and (answer := _prompt(f)) is not None:
            raw[f.name] = answer


# refusals a value typed in a terminal fixes, by code: the field to ask for (a pattern's
# files say no format, and only the person knows it)
ASK_AFTER = {"FORMAT_REQUIRED": "format"}


def _asked_after(
    active: Session, operation: str, raw: dict, fields: list[FieldInfo], result: DispatchResult
) -> DispatchResult:
    """A call refused for a field the person left out but can answer (ASK_AFTER): ask for
    it once and run the call again with it; with no answer, the refusal stands."""
    code = result.errors[0].code if len(result.errors) == 1 else None
    name = ASK_AFTER.get(code or "")
    field = next((f for f in fields if f.name == name), None)
    if result.ok or field is None or name in raw:
        return result
    print(f"{result.errors[0].message}:", file=sys.stderr)
    answer = _prompt(field)
    if answer is None:
        return result
    return active.dispatch(operation, from_cli=True, **raw, **{field.name: answer})


def _typed(nested: _Nested, ask: bool) -> dict[str, Any]:
    """The nested params, typed as the operation's own call types them: its INVALID_PARAMS
    when they don't fit. Missing ones are asked for in a terminal; `-` reads a secret."""
    fields = describe(nested.info.params_cls)
    raw = _read_secrets(_split_file_name(nested.raw, fields), fields)
    if ask:
        _ask_missing(raw, fields)
    parsed = parse(nested.info.params_cls, raw, from_cli=True)
    return {k: getattr(parsed, k) for k in raw}


def _args_of(nested: _Nested | None, raw: dict, fields: list[FieldInfo]) -> dict | None:
    """Where `-- ARGS...` goes: the nested operation's params when it takes `args`, else
    this operation's own; None when neither takes them."""
    if nested is not None and any(f.name == "args" for f in describe(nested.info.params_cls)):
        return nested.raw
    return raw if any(f.name == "args" for f in fields) else None


def _more() -> bool:
    try:
        return input("more? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _fetched(
    active: Session, result: DispatchResult, as_json: bool, fields: list[FieldInfo]
) -> int:
    """A fetch prints its table. A cursor (fetch-many) can't outlive the command: in a
    terminal it shows each batch and asks for more; with --json or outside a terminal it
    shows the first batch only. Either way it is closed here, so its run is finished."""
    cursor = result.report.get("cursor") if result.ok else None
    if cursor is None or result.report.get("done", True):  # not a cursor, or closed already
        return render(result, as_json=as_json, fields=fields, value=result.value)
    if as_json or not _interactive():
        final = active.dispatcher.close_cursor(cursor)
        final = dataclasses.replace(final, warnings=(*result.warnings, *final.warnings))
        return render(final, as_json=as_json, fields=fields, value=result.value)
    render(result, as_json=False, fields=fields, value=result.value)
    while not result.report.get("done", True):
        if not _more():
            return issues(active.dispatcher.close_cursor(cursor), fields)
        result = active.dispatcher.next_batch(cursor)
        render(result, as_json=False, fields=fields, value=result.value if result.ok else None)
    return exit_code(result)


def _failed(operation: str, exc: DeboxError) -> DispatchResult:
    return DispatchResult(new_id(), operation, Status.FAILED, errors=(Issue.from_error(exc),))


def _usage(operation: str, hint: str, as_json: bool, help_of: argparse.ArgumentParser) -> int:
    if not as_json:
        help_of.print_help(sys.stderr)
        return 2
    err = DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_ARGS", "no command given", hint)
    return render(_failed(operation, err), as_json=True, fields=[])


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


TENANT_IGNORED = Issue(
    "TENANT_FLAG_IGNORED",
    "--tenant has no effect on tenant commands",
    "Tenant commands take the tenant as an argument, e.g. debox tenant show NAME.",
)


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_complete"]:
        words = [w if w != '""' else "" for w in argv[1:]]  # PowerShell passes '' as ""
        print("\n".join(candidates(words, operations())))
        return 0
    if argv[:1] == ["_tenant"]:
        return _resolve_tenant(argv[1:])

    tail: list[str] | None = None  # `-- ARGS...`: passed as the operation's `args`
    if "--" in argv:
        cut = argv.index("--")
        argv, tail = argv[:cut], argv[cut + 1 :]
    as_json = "--json" in argv
    ops = operations()
    active: Session | None = None
    on_main = threading.current_thread() is threading.main_thread()  # signal needs it
    previous = signal.signal(signal.SIGTERM, _raise_on_sigterm) if on_main else None
    try:
        parser = build_parser(ops)
        try:
            args, extra = parser.parse_known_args(argv)
            if extra:
                _unknown_args(args, extra)
        except ArgError as exc:
            err = DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_ARGS", exc.message, exc.hint)
            return render(_failed("debox", err), as_json=as_json, fields=[])
        if args.command is None:
            return _usage("debox", "Run: debox --help", args.json, parser)
        if args.command == "completion":
            print(SCRIPTS[args.shell], end="")
            return 0
        if args.command == "doctor":
            return doctor(args, ops)
        info: OperationInfo | None = getattr(args, "info", None)
        if info is None:
            hint = f"Run: debox {args.command} --help"
            return _usage(args.command, hint, args.json, args.group_parser)
        fields = describe(info.params_cls)
        raw = {k[len(PREFIX) :]: v for k, v in vars(args).items() if k.startswith(PREFIX)}
        try:
            nested = _nested(args, raw, fields, ops)  # first: its words may hold --tenant
        except DeboxError as exc:
            return render(_failed(info.name, exc), as_json=args.json, fields=fields)
        if tail is not None:
            gets = _args_of(nested, raw, fields)
            if gets is None:
                err = DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_ARGS",
                    f"{info.name} takes no arguments after --",
                    f"Run: debox {args.command} {args.op} --help",
                )
                return render(_failed(info.name, err), as_json=args.json, fields=fields)
            gets["args"] = json.dumps(tail)
        if info.value_required is not None:  # the CLI has no value to give: refuse, not prompt
            err = missing_value(info.name, info.value_required)
            return render(_failed(info.name, err), as_json=args.json, fields=fields)
        try:
            raw = _read_secrets(_split_file_name(raw, fields), fields)
            # tenant commands need no tenant
            active = session(args.tenant, args.environment) if info.needs_tenant else Session(None)
        except DeboxError as exc:
            return render(_failed(info.name, exc), as_json=args.json, fields=fields)
        ask, had = not args.json and _interactive(), set(raw)
        try:
            if ask:
                _ask_missing(raw, fields)
            if nested is None and set(raw) != had:  # OPERATION was typed in just now
                nested = _nested(args, raw, fields, ops)
            if nested is not None:
                raw[nested.field.name] = _typed(nested, ask)
        except DeboxError as exc:
            own = describe(nested.info.params_cls) if nested else fields  # its flags in the fix
            return render(_failed(info.name, exc), as_json=args.json, fields=own)
        result = active.dispatch(info.name, from_cli=True, **raw)
        if ask:
            result = _asked_after(active, info.name, raw, fields, result)
        if args.tenant and not info.needs_tenant:
            result = dataclasses.replace(result, warnings=(TENANT_IGNORED, *result.warnings))
        if info.returns_value:
            return _fetched(active, result, args.json, fields)
        preview = result.value if info.previews and result.ok else None
        return render(result, as_json=args.json, fields=fields, preview=preview)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    finally:
        if on_main:
            signal.signal(signal.SIGTERM, previous)
        if active is not None:
            active.close()
