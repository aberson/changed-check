"""Minimal argparse entry point (scaffold).

The ``plan``, ``run``, and ``explain`` verbs are stubs in this build; Steps 2-4
implement change collection, planning, and execution. The ``--root`` and
``--descriptor`` overrides are wired here because they are normative and shared by
every verb (plan section 10).
"""

from __future__ import annotations

import argparse
import sys

from changed_check.models import ExitCode

_NOT_IMPLEMENTED = "changed-check: '{verb}' is not implemented yet (scaffold build)"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="changed-check",
        description="Map a Git change set to the narrowest declared validation commands.",
    )
    parser.add_argument(
        "--root",
        metavar="PATH",
        help="target root (defaults to the enclosing Git root of cwd)",
    )
    parser.add_argument(
        "--descriptor",
        metavar="PATH",
        help="descriptor path (defaults to .changed-check.toml at the target root)",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="{plan,run,explain}")
    for verb in ("plan", "run", "explain"):
        subparsers.add_parser(verb, help=f"{verb} (not implemented in this scaffold build)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(sys.stderr)
        return int(ExitCode.USAGE_OR_DESCRIPTOR_ERROR)
    print(_NOT_IMPLEMENTED.format(verb=args.command), file=sys.stderr)
    return int(ExitCode.USAGE_OR_DESCRIPTOR_ERROR)


if __name__ == "__main__":
    raise SystemExit(main())
