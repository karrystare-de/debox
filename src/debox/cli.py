"""`debox` command-line entry point.

Only the skeleton for now: operations are added as tools land. Diagnostics go to
stderr; machine-readable results go to stdout on request.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from debox import __version__
from debox.contracts import ExitCode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="debox", description="Portable data engineering toolbox.")
    parser.add_argument("--version", action="version", version=f"debox {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help(sys.stderr)
    return int(ExitCode.INVALID_INPUT)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
