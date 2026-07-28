"""argparse entry point for ``changed-check``.

Verbs:

* ``plan`` — collect changes for the chosen diff mode, load the descriptor, build the
  plan, and render it (text by default, ``--json`` for the ``schema_version = 1`` machine
  seam). Exit status follows plan section 10: ``0`` clean, ``2`` when unsupported findings
  are present, ``3`` on a descriptor or usage error. No execution happens, so ``1`` is
  never produced by ``plan``.
* ``explain`` — the same resolution, rendered as full rationale (why each command runs /
  why a path is unsupported). Same flags and exit contract as ``plan``.
* ``run`` — collect changes, build the plan, then execute each check with bounded,
  cwd-contained subprocess handling and render an execution report (text or ``--json``).
  Exit status follows section 10: ``0`` all pass / ``1`` a check failed or timed out /
  ``2`` all pass but unsupported findings present / ``3`` descriptor or usage error.
  ``--skip NAME`` (repeatable) records the named command as skipped without running it.

Flag vocabulary (finalized here, per section 10, against Step 2's ``DiffMode``):

* Diff mode: ``--staged`` / ``--unstaged`` / ``--combined`` / ``--ref REF`` (mutually
  exclusive; default ``--combined`` = the union of staged + unstaged, the operator's
  complete uncommitted change set).
* Output format: ``--json`` (default is human-readable text).
* ``--root PATH`` / ``--descriptor PATH`` — normative overrides (section 10); accepted
  after the verb, e.g. ``changed-check plan --root <path> --descriptor <path>``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path
from typing import NoReturn

from changed_check.changes import DiffMode, collect_changes
from changed_check.descriptor import (
    ChangedCheckError,
    load_descriptor,
    resolve_descriptor_path,
    resolve_target_root,
)
from changed_check.models import ExitCode, Plan
from changed_check.planner import (
    build_plan,
    plan_exit_code,
    plan_to_dict,
    render_explain_text,
    render_plan_text,
)
from changed_check.runner import render_run_text, run_exit_code, run_plan, run_to_dict
from changed_check.textsafe import escape_controls


class _UsageErrorParser(argparse.ArgumentParser):
    """An ``ArgumentParser`` whose usage errors exit 3, not argparse's default 2.

    Section 10 makes a *usage* error exit 3; argparse's built-in ``error()`` exits 2,
    which collides with this tool's UNSUPPORTED exit code (also 2) and would make an
    unknown flag indistinguishable from a real unsupported-findings plan. Overriding
    ``error`` keeps the two distinct: the only source of exit 2 is a plan that actually
    carries unsupported findings. ``add_subparsers`` defaults its ``parser_class`` to
    ``type(self)``, so every subcommand parser inherits this behavior too.
    """

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(
            int(ExitCode.USAGE_OR_DESCRIPTOR_ERROR),
            f"{self.prog}: error: {message}\n",
        )


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the shared diff-mode / output-format / override arguments to ``parser``."""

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
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit the schema_version=1 JSON report (default: human-readable text)",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--staged",
        dest="mode",
        action="store_const",
        const=DiffMode.STAGED,
        help="diff the index against HEAD (git diff --cached)",
    )
    mode_group.add_argument(
        "--unstaged",
        dest="mode",
        action="store_const",
        const=DiffMode.UNSTAGED,
        help="diff the working tree against the index (git diff)",
    )
    mode_group.add_argument(
        "--combined",
        dest="mode",
        action="store_const",
        const=DiffMode.COMBINED,
        help="union of staged + unstaged changes (default)",
    )
    mode_group.add_argument(
        "--ref",
        metavar="REF",
        dest="ref",
        help="diff the working tree against a base ref (git diff <ref>)",
    )
    parser.set_defaults(mode=None, ref=None)


def build_parser() -> argparse.ArgumentParser:
    parser = _UsageErrorParser(
        prog="changed-check",
        description="Map a Git change set to the narrowest declared validation commands.",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="{plan,run,explain}")

    plan_parser = subparsers.add_parser("plan", help="show the plan of checks to run")
    _add_common_arguments(plan_parser)

    explain_parser = subparsers.add_parser(
        "explain", help="explain why each check runs / why a path is unsupported"
    )
    _add_common_arguments(explain_parser)

    run_parser = subparsers.add_parser("run", help="execute the planned checks")
    _add_common_arguments(run_parser)
    run_parser.add_argument(
        "--skip",
        metavar="NAME",
        action="append",
        default=[],
        help="skip the named command without running it (repeatable); "
        "recorded as skipped in the execution report",
    )
    return parser


def _resolve_mode(args: argparse.Namespace) -> tuple[DiffMode, str | None]:
    """Resolve the diff mode + ref from the mutually-exclusive flags.

    ``--ref`` implies :attr:`DiffMode.REF`; an explicit ``--staged``/``--unstaged``/
    ``--combined`` selects that mode; nothing given defaults to :attr:`DiffMode.COMBINED`.
    """

    if args.ref is not None:
        return DiffMode.REF, args.ref
    if args.mode is not None:
        mode: DiffMode = args.mode
        return mode, None
    return DiffMode.COMBINED, None


def _resolve_root_and_plan(args: argparse.Namespace) -> tuple[Path, Plan]:
    """Resolve root + descriptor, collect changes, and build the plan.

    Returns the resolved target root alongside the plan -- the ``run`` verb needs the root
    to bound subprocess execution under it. Any
    :class:`~changed_check.descriptor.ChangedCheckError` (missing repo, missing or invalid
    descriptor, git failure, bad ref) propagates to the caller, which maps it to exit 3.
    """

    root_override = Path(args.root) if args.root else None
    descriptor_override = Path(args.descriptor) if args.descriptor else None
    mode, ref = _resolve_mode(args)

    target_root = resolve_target_root(cwd=Path.cwd(), root_override=root_override)
    descriptor_path = resolve_descriptor_path(
        target_root=target_root, descriptor_override=descriptor_override
    )
    descriptor = load_descriptor(descriptor_path)
    changes = collect_changes(target_root=target_root, mode=mode, ref=ref)
    return target_root, build_plan(descriptor=descriptor, changes=changes)


def _emit(text: str) -> None:
    print(text)


def _run_plan_verb(args: argparse.Namespace, *, explain: bool) -> int:
    try:
        _, plan = _resolve_root_and_plan(args)
    except ChangedCheckError as error:
        print(escape_controls(str(error)), file=sys.stderr)
        return int(error.exit_code)

    if args.json:
        _emit(json.dumps(plan_to_dict(plan), indent=2, ensure_ascii=False))
    elif explain:
        _emit(render_explain_text(plan))
    else:
        _emit(render_plan_text(plan))
    return plan_exit_code(plan)


def _run_run_verb(args: argparse.Namespace) -> int:
    """Execute the plan and render the execution report; exit per section 10.

    A descriptor/usage error while resolving (exit 3) and a cwd-containment refusal
    (:class:`~changed_check.runner.RunnerError`, also exit 3) are both
    :class:`~changed_check.descriptor.ChangedCheckError`\\ s caught here. The refusal is
    fail-closed: nothing executed. Error text is control-sanitized before it reaches the
    terminal (it can embed untrusted resolved paths).
    """

    try:
        target_root, plan = _resolve_root_and_plan(args)
        run_result = run_plan(plan=plan, target_root=target_root, skip=frozenset(args.skip))
    except ChangedCheckError as error:
        print(escape_controls(str(error)), file=sys.stderr)
        return int(error.exit_code)

    if args.json:
        _emit(json.dumps(run_to_dict(run_result), indent=2, ensure_ascii=False))
    else:
        _emit(render_run_text(run_result))
    return run_exit_code(run_result)


def _configure_utf8_output() -> None:
    """Best-effort: force UTF-8 on stdout/stderr so non-ASCII paths never crash output.

    Guarded and swallowed — a captured or already-configured stream simply stays as-is.
    """

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(ValueError, OSError):
                reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_output()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exit_signal:
        # argparse uses ``sys.exit`` internally: usage errors (remapped to 3 by
        # ``_UsageErrorParser.error``) and ``--help`` (code 0). Convert the signal into a
        # returned int so ``main`` never itself raises SystemExit and the entry point owns
        # the single ``sys.exit`` boundary.
        code = exit_signal.code
        if code is None:
            return int(ExitCode.SUCCESS)
        if isinstance(code, int):
            return code
        # A string code means a message was passed to ``sys.exit`` (an error): treat it as
        # a usage error per section 10.
        return int(ExitCode.USAGE_OR_DESCRIPTOR_ERROR)

    if args.command is None:
        parser.print_help(sys.stderr)
        return int(ExitCode.USAGE_OR_DESCRIPTOR_ERROR)
    if args.command == "run":
        return _run_run_verb(args)
    if args.command == "explain":
        return _run_plan_verb(args, explain=True)
    return _run_plan_verb(args, explain=False)


if __name__ == "__main__":
    raise SystemExit(main())
