"""`debox registry ...`: maps arguments to the ``registry.*`` operations."""

from __future__ import annotations

import argparse
import json
from typing import Any


def register(subparsers: argparse._SubParsersAction) -> None:
    registry = subparsers.add_parser("registry", help="namespaced lookup values (no secrets)")
    commands = registry.add_subparsers(dest="registry_command", metavar="COMMAND")

    set_ = _command(commands, "set", "set a lookup value (recorded in history)")
    set_.add_argument("namespace")
    set_.add_argument("key")
    set_.add_argument("value")
    set_.add_argument(
        "--json-value", action="store_true", help="parse VALUE as JSON (default: plain text)"
    )
    set_.add_argument("--tag", action="append", dest="tags", help="tag (repeatable; replaces)")
    set_.add_argument("--description")
    set_.set_defaults(build=_set)

    get = _command(commands, "get", "show one lookup")
    get.add_argument("namespace")
    get.add_argument("key")
    get.set_defaults(build=lambda a: ("registry.get", {"namespace": a.namespace, "key": a.key}))

    ls = _command(commands, "list", "list namespaces, or the entries of one")
    ls.add_argument("namespace", nargs="?")
    ls.add_argument("--tag", help="only entries with this tag")
    ls.set_defaults(build=lambda a: ("registry.list", _drop_none(namespace=a.namespace, tag=a.tag)))

    search = _command(commands, "search", "full-text search over keys, values and descriptions")
    search.add_argument("text", nargs="+")
    search.add_argument("--namespace")
    search.set_defaults(
        build=lambda a: (
            "registry.search",
            _drop_none(text=" ".join(a.text), namespace=a.namespace),
        )
    )

    delete = _command(commands, "delete", "delete a lookup (kept in history)")
    delete.add_argument("namespace")
    delete.add_argument("key")
    delete.set_defaults(
        build=lambda a: ("registry.delete", {"namespace": a.namespace, "key": a.key})
    )

    history = _command(commands, "history", "recent changes of a namespace or key")
    history.add_argument("namespace")
    history.add_argument("key", nargs="?")
    history.set_defaults(
        build=lambda a: ("registry.history", _drop_none(namespace=a.namespace, key=a.key))
    )

    diff = _command(commands, "diff", "compare two namespaces key by key")
    diff.add_argument("left")
    diff.add_argument("right")
    diff.set_defaults(build=lambda a: ("registry.diff", {"left": a.left, "right": a.right}))

    export = _command(commands, "export", "write lookups to a new JSON file")
    export.add_argument("path")
    export.add_argument("--namespace", action="append", dest="namespaces")
    export.add_argument("--tag")
    export.set_defaults(
        build=lambda a: (
            "registry.export",
            _drop_none(path=a.path, namespaces=a.namespaces, tag=a.tag),
        )
    )

    imp = _command(commands, "import", "preview an import; --apply writes it")
    imp.add_argument("path")
    imp.add_argument("--apply", action="store_true", help="write the changes")
    imp.set_defaults(build=lambda a: ("registry.import", {"path": a.path, "apply": a.apply}))


def _set(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    value: Any = args.value
    if args.json_value:
        try:
            value = json.loads(args.value)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"debox: VALUE is not JSON: {exc.msg}") from exc
    params = {"namespace": args.namespace, "key": args.key, "value": value}
    return "registry.set", {**params, **_drop_none(tags=args.tags, description=args.description)}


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


def _drop_none(**values: Any) -> dict[str, Any]:
    return {k: v for k, v in values.items() if v is not None}
