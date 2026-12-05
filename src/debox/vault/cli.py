"""`debox vault ...`: maps arguments to the ``vault.*`` operations."""

from __future__ import annotations

import argparse
import getpass
import sys
from typing import Any


def register(subparsers: argparse._SubParsersAction) -> None:
    vault = subparsers.add_parser("vault", help="saved connection profiles (no secrets are stored)")
    commands = vault.add_subparsers(dest="vault_command", metavar="COMMAND")

    add = _command(commands, "add", "save a connection profile")
    add.add_argument("name")
    add.add_argument("--platform", required=True, help="database platform, e.g. oracle")
    _profile_fields(add)
    add.set_defaults(
        build=lambda a: (
            "vault.add",
            _fields(a, name=a.name, platform=a.platform, params=dict(a.param or ())),
        )
    )

    ls = _command(commands, "list", "list profiles")
    ls.add_argument("--all", action="store_true", help="include archived profiles")
    ls.add_argument("--env", dest="environment", help="only this environment")
    ls.add_argument("--tag", help="only profiles with this tag")
    ls.set_defaults(
        build=lambda a: (
            "vault.list",
            _drop_none(include_archived=a.all, environment=a.environment, tag=a.tag),
        )
    )

    show = _command(commands, "show", "show one profile (by name, alias or id)")
    show.add_argument("name")
    show.set_defaults(build=lambda a: ("vault.show", {"name": a.name}))

    search = _command(commands, "search", "find profiles whose fields contain every word")
    search.add_argument("text", nargs="+")
    search.add_argument("--all", action="store_true", help="include archived profiles")
    search.set_defaults(
        build=lambda a: ("vault.search", {"text": " ".join(a.text), "include_archived": a.all})
    )

    edit = _command(commands, "edit", "change a profile's params, environment or tags")
    edit.add_argument("name")
    _profile_fields(edit)
    edit.add_argument("--unset", action="append", metavar="KEY", help="remove a param")
    edit.set_defaults(build=_edit)

    for verb, help_text in (
        ("rename", "rename a profile; the old name keeps working as an alias"),
        ("clone", "copy a profile under a new name (the secret binding is not copied)"),
    ):
        cmd = _command(commands, verb, help_text)
        cmd.add_argument("name")
        cmd.add_argument("new_name")
        cmd.set_defaults(
            build=lambda a, verb=verb: (f"vault.{verb}", {"name": a.name, "new_name": a.new_name})
        )

    archive = _command(commands, "archive", "hide a profile and refuse its use")
    archive.add_argument("name")
    archive.set_defaults(build=lambda a: ("vault.archive", {"name": a.name}))

    for verb, help_text in (
        ("bind", "store the profile's password in the OS keyring (prompted, never an argument)"),
        ("rotate", "replace the stored password once the new one passes a connection test"),
    ):
        cmd = _command(commands, verb, help_text)
        cmd.add_argument("name")
        cmd.add_argument(
            "--stdin", action="store_true", help="read the password from the first line of stdin"
        )
        cmd.set_defaults(
            build=lambda a, verb=verb: (
                f"vault.{verb}",
                {"name": a.name, "value": _read_secret(a.stdin, f"Password for {a.name}: ")},
            )
        )

    export = _command(commands, "export", "write profiles, without secrets, to a new JSON file")
    export.add_argument("path")
    export.add_argument("--name", action="append", dest="names", help="only this profile")
    export.add_argument("--tag", help="only profiles with this tag")
    export.add_argument("--env", dest="environment", help="only this environment")
    export.add_argument("--all", action="store_true", help="include archived profiles")
    export.set_defaults(
        build=lambda a: (
            "vault.export",
            _drop_none(
                path=a.path,
                names=a.names,
                tag=a.tag,
                environment=a.environment,
                include_archived=a.all or None,
            ),
        )
    )

    imp = _command(commands, "import", "import profiles from an export file")
    imp.add_argument("path")
    imp.add_argument(
        "--on-conflict",
        choices=("skip", "rename", "replace"),
        help="what to do with existing names; without it, conflicts import nothing",
    )
    imp.set_defaults(
        build=lambda a: ("vault.import", _drop_none(path=a.path, on_conflict=a.on_conflict))
    )

    test = _command(commands, "test", "connection-test one profile or a group, in parallel")
    test.add_argument("name", nargs="?")
    test.add_argument("--tag", help="every profile with this tag")
    test.add_argument("--env", dest="environment", help="every profile in this environment")
    test.add_argument("--jobs", type=int, default=4, help="parallel tests (default 4, max 16)")
    test.set_defaults(
        build=lambda a: (
            "vault.test",
            _drop_none(name=a.name, tag=a.tag, environment=a.environment, jobs=a.jobs),
        )
    )


def _command(commands: argparse._SubParsersAction, name: str, help_text: str):
    parser = commands.add_parser(name, help=help_text, description=help_text.capitalize() + ".")
    # Also accept --json after the subcommand; SUPPRESS keeps the top-level value otherwise.
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the structured execution result on stdout",
    )
    return parser


def _profile_fields(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--param",
        action="append",
        type=_key_value,
        metavar="KEY=VALUE",
        help="connection param, e.g. host=db1 or user=reader (never a password)",
    )
    parser.add_argument("--env", dest="environment", help="environment, e.g. dev or prod")
    parser.add_argument("--classification", help="default from settings by environment")
    parser.add_argument("--tag", action="append", dest="tags", help="tag (repeatable)")


def _fields(args: argparse.Namespace, **base: Any) -> dict[str, Any]:
    return {
        **base,
        **_drop_none(
            environment=args.environment, classification=args.classification, tags=args.tags
        ),
    }


def _edit(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    changes: dict[str, Any] = dict(args.param or ())
    changes.update(dict.fromkeys(args.unset or ()))
    params = _fields(args, name=args.name)
    if changes:
        params["params"] = changes
    return "vault.edit", params


def _drop_none(**values: Any) -> dict[str, Any]:
    return {k: v for k, v in values.items() if v is not None}


def _read_secret(from_stdin: bool, prompt: str) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    if not sys.stdin.isatty():
        raise SystemExit("debox: no terminal to prompt on; pass --stdin")
    return getpass.getpass(prompt)


def _key_value(text: str) -> tuple[str, str]:
    key, sep, value = text.partition("=")
    if not sep or not key:
        raise argparse.ArgumentTypeError("expected KEY=VALUE")
    return key, value
