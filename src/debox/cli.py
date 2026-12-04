"""`debox` command-line entry point.

Operations are added as tools land; see `debox oracle --help`. Diagnostics go to
stderr; machine-readable results go to stdout on request.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from debox import __version__
from debox.contracts import ExitCode
from debox.oracle import cli as oracle_cli


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="debox", description="Portable data engineering toolbox.")
    parser.add_argument("--version", action="version", version=f"debox {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")
    oracle_cli.register(subparsers)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is not None:
        return int(handler(args))
    parser.print_help(sys.stderr)
    return int(ExitCode.INVALID_INPUT)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
