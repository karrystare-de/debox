"""`debox oracle ...` subcommands.

They only map arguments to an operation name and params; the Dispatcher runs
the handlers in ``debox.oracle.handlers``.
"""

from __future__ import annotations

import argparse
from typing import Any

from .settings import DEFAULT_PASSWORD_ENV


def register(subparsers: argparse._SubParsersAction) -> None:
    oracle = subparsers.add_parser("oracle", help="Oracle connection test and permissions report")
    commands = oracle.add_subparsers(dest="oracle_command", metavar="COMMAND")

    test = commands.add_parser(
        "test-connection",
        allow_abbrev=False,  # so "--password" is never read as "--password-env"
        help="test DNS, TCP, TLS, login and session setup stage by stage",
        description="Test an Oracle connection stage by stage. Read-only.",
    )
    _connection_arguments(test)
    test.set_defaults(build=lambda args: ("oracle.connection_test", _connection_params(args)))

    perms = commands.add_parser(
        "permissions",
        allow_abbrev=False,
        help="report roles and privileges and probe what the account can do",
        description=(
            "Report the account's roles, system and object privileges, and read-only "
            "capability probes. Proposes grants for anything required but missing; "
            "never runs them."
        ),
    )
    _connection_arguments(perms)
    perms.add_argument(
        "--table",
        dest="tables",
        action="append",
        default=[],
        metavar="OWNER.NAME",
        help="table or view that needs SELECT access (repeatable)",
    )
    perms.add_argument(
        "--routine",
        dest="routines",
        action="append",
        default=[],
        metavar="OWNER.NAME",
        help="package, procedure or function that needs EXECUTE access (repeatable)",
    )
    perms.add_argument(
        "--require-privilege",
        dest="required_privileges",
        action="append",
        default=[],
        metavar="PRIVILEGE",
        help='system privilege the account needs, e.g. "CREATE TABLE" (repeatable)',
    )
    perms.set_defaults(
        build=lambda args: (
            "oracle.permissions",
            {
                **_connection_params(args),
                "tables": args.tables,
                "routines": args.routines,
                "required_privileges": args.required_privileges,
            },
        )
    )


def _connection_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("connection")
    group.add_argument("--dsn", help="Easy Connect string, TNS alias or descriptor")
    group.add_argument("--host", help="database host (with --service)")
    group.add_argument("--port", type=int, help="listener port (default 1521)")
    group.add_argument("--service", dest="service_name", help="service name (with --host)")
    group.add_argument("--user", help="database user")
    group.add_argument(
        "--password-env",
        default=DEFAULT_PASSWORD_ENV,
        metavar="VAR",
        help=f"environment variable holding the password (default {DEFAULT_PASSWORD_ENV}); "
        "without it, you are prompted on a terminal",
    )
    group.add_argument(
        "--timeout", type=float, default=10.0, help="connect timeout in seconds (default 10)"
    )
    group.add_argument("--profile", help="profile name recorded in the result's target")
    # Also accept --json after the subcommand; SUPPRESS keeps the top-level value otherwise.
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the structured execution result on stdout",
    )


def _connection_params(args: argparse.Namespace) -> dict[str, Any]:
    params = {
        "dsn": args.dsn,
        "host": args.host,
        "port": args.port,
        "service_name": args.service_name,
        "user": args.user,
        "password_env": args.password_env,
        "timeout": args.timeout,
        "profile": args.profile,
    }
    return {k: v for k, v in params.items() if v is not None}
