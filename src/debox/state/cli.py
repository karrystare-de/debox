"""`debox init`: maps to the ``state.init`` operation."""

from __future__ import annotations

import argparse


def register(subparsers: argparse._SubParsersAction) -> None:
    init = subparsers.add_parser(
        "init",
        help="create DEBOX_HOME (default ~/.debox) from pristine templates",
        description=(
            "Create the debox home directory, its layout and config/settings.toml from the "
            "pristine templates. Never overwrites a file; safe to run again."
        ),
    )
    init.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the structured execution result on stdout",
    )
    init.set_defaults(build=lambda args: ("state.init", {}))
