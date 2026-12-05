"""`debox runs ...`: maps arguments to the ``runs.*`` operations."""

from __future__ import annotations

import argparse
import json
from typing import Any


def register(subparsers: argparse._SubParsersAction) -> None:
    runs = subparsers.add_parser("runs", help="run history: list, show and retry runs")
    commands = runs.add_subparsers(dest="runs_command", metavar="COMMAND")

    ls = _command(commands, "list", "recent runs, newest first")
    ls.add_argument("--failed", action="store_true", help="only failed, partial or abandoned")
    ls.add_argument("--operation", help="only this operation, e.g. db.extract")
    ls.add_argument("--limit", type=int, default=50)
    ls.set_defaults(
        build=lambda a: (
            "runs.list",
            {"failed": a.failed, "limit": a.limit}
            | ({"operation": a.operation} if a.operation else {}),
        )
    )

    show = _command(commands, "show", "one run: params (secrets hashed), events and result")
    show.add_argument("run_id")
    show.set_defaults(build=lambda a: ("runs.show", {"run_id": a.run_id}))

    retry = _command(commands, "retry", "run it again with the same params")
    retry.add_argument("run_id")
    retry.add_argument(
        "--bind",
        action="append",
        type=_key_value,
        metavar="NAME=VALUE",
        help="bind value to supply again (they are never stored)",
    )
    retry.add_argument("--params-json", help="JSON object merged over the stored params")
    retry.set_defaults(build=_retry)


def _retry(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {}
    if args.params_json:
        try:
            params = json.loads(args.params_json)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"debox: --params-json is not JSON: {exc.msg}") from exc
        if not isinstance(params, dict):
            raise SystemExit("debox: --params-json must be a JSON object")
    if args.bind:
        params["binds"] = {**params.get("binds", {}), **dict(args.bind)}
    return "runs.retry", {"run_id": args.run_id, "params": params}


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


def _key_value(text: str) -> tuple[str, str]:
    key, sep, value = text.partition("=")
    if not sep or not key:
        raise argparse.ArgumentTypeError("expected NAME=VALUE")
    return key, value
