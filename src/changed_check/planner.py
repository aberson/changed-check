"""The mapping + escalation engine (Step 3).

Resolves a set of :class:`~changed_check.models.ChangeRecord`\\ s against a validated
:class:`~changed_check.models.Descriptor` and produces a deterministic
:class:`~changed_check.models.Plan`:

* **Mapping** — each changed path is matched against ``[path_classes]`` glob patterns;
  every matched class is resolved through ``[mappings]`` to declared command names, and
  each declared name to its :class:`~changed_check.models.Command`.
* **Deduplication** — the same command triggered by several files or rules appears in the
  plan exactly once, carrying every :class:`~changed_check.models.Trigger` that selected
  it.
* **Escalation** — ``[[escalation]]`` rules add their ``run`` commands when a changed path
  matches the rule's ``when`` pattern (conservative, explicit-only; a config/shared change
  pulls in broader declared checks).
* **Unknown is visible** — a path matching NO declared class becomes a visible
  :class:`~changed_check.models.UnsupportedFinding` (the plan's exit status is 2, never an
  empty green 0). A path matching a class explicitly mapped to ``[]`` is a
  :class:`~changed_check.models.NoCheckFinding` (visible and intentional, exit 0), never an
  unsupported finding.

**Match precedence.** A path may match multiple path classes. There is no "first class
wins": the plan takes the *union* of every matched class's mapped commands (conservative —
a narrower rule never suppresses a broader one). Every contributing class is recorded as a
separate :class:`~changed_check.models.Trigger` so the rationale is complete, and the final
ordering is fully sorted, so the output is independent of descriptor or change-record order.

**Deleted / renamed paths.** Matching is pure string arithmetic over ``record.path`` (the
current path; for a rename that is the new path), so it never touches the filesystem and a
deleted path still matches its class — a deletion that could break a declared check is not
silently dropped.

The engine is pure: it takes no target root and does no I/O, so the JSON it feeds is
machine-independent and golden-testable. Rendering (text + ``schema_version = 1`` JSON)
lives here too, beside the shapes it serializes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from functools import cache
from typing import Any

from changed_check.models import (
    SCHEMA_VERSION,
    ChangeRecord,
    Command,
    Descriptor,
    NoCheckFinding,
    Plan,
    PlannedCheck,
    SelectionKind,
    Trigger,
    UnsupportedFinding,
    resolve_exit_code,
)
from changed_check.textsafe import escape_controls

# --------------------------------------------------------------------------------------
# Glob matching. Pure-string, deterministic, supports ``**`` recursive globbing.
# --------------------------------------------------------------------------------------


def _translate_glob(pattern: str) -> str:
    """Translate a POSIX-path glob into an anchored regex source string.

    Supported syntax (``/`` is always the path separator):

    * ``*`` — any run of characters except ``/`` (stays within one path segment).
    * ``**`` — any characters including ``/`` (spans segments). Written as a bounded
      segment ``**/`` it matches zero or more leading directories, so ``src/**/*.py``
      matches ``src/a.py`` as well as ``src/pkg/deep/a.py``.
    * ``?`` — any single character except ``/``.
    * ``[seq]`` / ``[!seq]`` — a character class (``!`` or ``^`` negates).

    The result is anchored with ``^`` … ``$`` by :func:`_compile_glob`. Matching is
    filesystem-free, so patterns match deleted paths too.
    """

    i = 0
    n = len(pattern)
    out: list[str] = []
    while i < n:
        char = pattern[i]
        if char == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                i += 2
                if i < n and pattern[i] == "/":
                    # ``**/`` — zero or more path segments (each ending in ``/``).
                    i += 1
                    out.append("(?:[^/]*/)*")
                else:
                    # ``**`` — anything, including separators.
                    out.append(".*")
            else:
                out.append("[^/]*")
                i += 1
        elif char == "?":
            out.append("[^/]")
            i += 1
        elif char == "[":
            out.append(_translate_char_class(pattern, i))
            i = _char_class_end(pattern, i)
        else:
            out.append(re.escape(char))
            i += 1
    return "".join(out)


def _char_class_end(pattern: str, start: int) -> int:
    """Return the index just past a ``[...]`` class beginning at ``start``.

    Falls back to ``start + 1`` (treating ``[`` as a literal) when the class is never
    closed, matching :func:`_translate_char_class`.
    """

    j = start + 1
    if j < len(pattern) and pattern[j] in ("!", "^"):
        j += 1
    if j < len(pattern) and pattern[j] == "]":
        j += 1
    while j < len(pattern) and pattern[j] != "]":
        j += 1
    if j >= len(pattern):
        return start + 1
    return j + 1


def _translate_char_class(pattern: str, start: int) -> str:
    """Translate a ``[...]`` glob class at ``start`` into a regex class.

    An unterminated ``[`` is emitted as a literal (parity with :func:`_char_class_end`).
    """

    end = _char_class_end(pattern, start)
    if end == start + 1:
        return re.escape("[")
    body = pattern[start + 1 : end - 1]
    if body[:1] in ("!", "^"):
        body = "^" + body[1:]
    # Escape backslashes so a stray ``\`` in the class is literal, not a regex escape.
    body = body.replace("\\", "\\\\")
    return f"[{body}]"


@cache
def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile ``pattern`` to an anchored regex (whole-path match, ``.`` never magic).

    Memoized: each distinct pattern is translated + compiled once, then reused across
    every path it is matched against (the engine tests one pattern against many paths,
    and the descriptor loader pre-compiles the same patterns for load-time validation).
    A malformed glob (e.g. a reversed char range ``[z-a]``) raises :class:`re.error`;
    the descriptor loader validates every pattern up front so a bad pattern is a clean
    exit-3 :class:`~changed_check.descriptor.DescriptorError`, never a planning-time
    traceback.
    """

    return re.compile("^" + _translate_glob(pattern) + "$")


def _matches_any(path: str, patterns: Iterable[str]) -> bool:
    """True when ``path`` matches at least one glob in ``patterns``."""

    return any(_compile_glob(pattern).match(path) is not None for pattern in patterns)


# --------------------------------------------------------------------------------------
# The engine.
# --------------------------------------------------------------------------------------


def build_plan(*, descriptor: Descriptor, changes: Sequence[ChangeRecord]) -> Plan:
    """Resolve ``changes`` through ``descriptor`` into a deterministic :class:`Plan`.

    Multiple records for the same ``path`` (e.g. combined staged + unstaged) collapse to a
    single matched path — the plan is keyed on the path, not the diff origin.
    """

    # One matched path per distinct changed path, evaluated in sorted order for
    # deterministic trigger ordering.
    paths = sorted({record.path for record in changes})

    # command name -> accumulated triggers (dedup key is the command name).
    selected: dict[str, list[Trigger]] = {}
    no_check: list[NoCheckFinding] = []
    unsupported: list[UnsupportedFinding] = []

    for path in paths:
        matched_classes = tuple(
            class_name
            for class_name, patterns in descriptor.path_classes.items()
            if _matches_any(path, patterns)
        )
        escalation_hits = tuple(
            rule for rule in descriptor.escalation if _compile_glob(rule.when).match(path)
        )

        produced_command = False

        for class_name in matched_classes:
            for command_name in descriptor.mappings.get(class_name, ()):
                selected.setdefault(command_name, []).append(
                    Trigger(path=path, kind=SelectionKind.MAPPING, rule=class_name)
                )
                produced_command = True

        for rule in escalation_hits:
            for command_name in rule.run:
                selected.setdefault(command_name, []).append(
                    Trigger(path=path, kind=SelectionKind.ESCALATION, rule=rule.when)
                )
                produced_command = True

        if produced_command:
            continue
        if matched_classes:
            # Matched a class, but every mapping was empty (`[]`): explicit no-check.
            no_check.append(NoCheckFinding(path=path, classes=matched_classes))
        elif escalation_hits:
            # Matched only escalation rule(s) whose `run` list is empty: still explicit,
            # still supported, still no command — treat as a visible no-check.
            no_check.append(
                NoCheckFinding(
                    path=path, classes=tuple(f"escalation:{rule.when}" for rule in escalation_hits)
                )
            )
        else:
            unsupported.append(
                UnsupportedFinding(path=path, reason="no declared path class matches this path")
            )

    checks = tuple(
        PlannedCheck(command=descriptor.commands[name], triggers=_sort_triggers(triggers))
        for name, triggers in sorted(selected.items())
    )
    return Plan(
        checks=checks,
        no_check=tuple(no_check),
        unsupported=tuple(unsupported),
        descriptor_sha256=descriptor.sha256,
    )


def _sort_triggers(triggers: Iterable[Trigger]) -> tuple[Trigger, ...]:
    """Sort triggers by ``(path, kind, rule)`` for deterministic, stable output."""

    return tuple(
        sorted(triggers, key=lambda trigger: (trigger.path, trigger.kind.value, trigger.rule))
    )


def _escalation_rules(check: PlannedCheck) -> tuple[str, ...]:
    """The distinct escalation ``when`` patterns that forced ``check``, sorted.

    Empty when the check was selected only by path-class mappings. Used to surface the
    section-6-required escalation attribution in the plan *text* (the JSON already carries
    every trigger's kind + rule in ``reasons``).
    """

    return tuple(
        sorted(
            {trigger.rule for trigger in check.triggers if trigger.kind is SelectionKind.ESCALATION}
        )
    )


def plan_exit_code(plan: Plan) -> int:
    """The ``plan``/``explain`` exit status: 0 clean, 2 when unsupported findings exist.

    No execution happens for ``plan``/``explain``, so exit 1 (a failed check) is never
    produced here; the §10 precedence still resolves it (``2`` only when
    ``any_unsupported``). Descriptor/usage errors (exit 3) are raised as exceptions by the
    loader/collector and handled at the CLI boundary, never routed through this function.
    """

    return int(
        resolve_exit_code(
            any_check_failed=False,
            any_unsupported=plan.has_unsupported,
            usage_or_descriptor_error=False,
        )
    )


# --------------------------------------------------------------------------------------
# Rendering — machine seam (JSON, schema_version = 1) + human text.
# --------------------------------------------------------------------------------------


def plan_to_dict(plan: Plan) -> dict[str, Any]:
    """Serialize ``plan`` to the ``schema_version = 1`` machine-seam dict.

    Every path shown is repo-root-relative (``cwd`` is the descriptor-declared relative
    value, never an absolute machine path) so the output is deterministic and golden-testable.
    """

    return {
        "schema_version": SCHEMA_VERSION,
        "descriptor_sha256": plan.descriptor_sha256,
        "exit_status": plan_exit_code(plan),
        "checks": [_check_to_dict(check) for check in plan.checks],
        "no_check": [
            {"path": finding.path, "classes": list(finding.classes)} for finding in plan.no_check
        ],
        "unsupported": [
            {"path": finding.path, "reason": finding.reason} for finding in plan.unsupported
        ],
    }


def _check_to_dict(check: PlannedCheck) -> dict[str, Any]:
    command: Command = check.command
    return {
        "command": command.name,
        "argv": list(command.argv),
        "cwd": command.cwd,
        "cost": command.cost.value,
        "timeout_seconds": command.timeout_seconds,
        "triggering_files": list(check.triggering_files),
        "reasons": [
            {"path": trigger.path, "kind": trigger.kind.value, "rule": trigger.rule}
            for trigger in check.triggers
        ],
    }


def render_plan_text(plan: Plan) -> str:
    """Render ``plan`` as human-readable text (the default ``plan`` output).

    Shows, for every selected command: the exact argv, resolved (relative) cwd, cost
    class, and the triggering files — plus visible no-check and unsupported sections and
    the descriptor hash. This is the "plan before run" surface.
    """

    lines: list[str] = []
    lines.append(f"descriptor sha256: {plan.descriptor_sha256}")
    lines.append(f"exit status: {plan_exit_code(plan)}")
    lines.append("")

    if plan.checks:
        lines.append(f"Planned checks ({len(plan.checks)}):")
        for check in plan.checks:
            command = check.command
            files = ", ".join(escape_controls(path) for path in check.triggering_files)
            lines.append(f"  - {escape_controls(command.name)}  [{command.cost.value}]")
            lines.append(f"      argv: {escape_controls(' '.join(command.argv))}")
            lines.append(f"      cwd: {escape_controls(command.cwd)}")
            lines.append(f"      timeout: {command.timeout_seconds}s")
            lines.append(f"      triggered by: {files}")
            escalated_by = _escalation_rules(check)
            if escalated_by:
                # Section 6 "Plan before run": the escalation rule is a required field in
                # BOTH text and JSON, so escalated checks name their forcing rule here too.
                rules = ", ".join(escape_controls(rule) for rule in escalated_by)
                lines.append(f"      escalated by: {rules}")
    else:
        lines.append("Planned checks (0): none")
    lines.append("")

    if plan.no_check:
        lines.append(f"No check declared ({len(plan.no_check)}):")
        for no_check in plan.no_check:
            classes = ", ".join(escape_controls(name) for name in no_check.classes)
            lines.append(f"  - {escape_controls(no_check.path)}  (matched: {classes})")
        lines.append("")

    if plan.unsupported:
        lines.append(f"UNSUPPORTED - no declared path class ({len(plan.unsupported)}):")
        for finding in plan.unsupported:
            lines.append(f"  - {escape_controls(finding.path)}: {escape_controls(finding.reason)}")
    else:
        lines.append("Unsupported (0): none")

    return "\n".join(lines)


def render_explain_text(plan: Plan) -> str:
    """Render the full rationale: why each command runs, and why a path is unsupported.

    The ``explain`` surface. Every planned command lists each triggering path with the
    exact rule that selected it (a path class for a mapping, or the ``when`` pattern for an
    escalation), so the operator can audit narrowness and escalation end-to-end.
    """

    lines: list[str] = []
    lines.append(f"descriptor sha256: {plan.descriptor_sha256}")
    lines.append(f"exit status: {plan_exit_code(plan)}")
    lines.append("")

    if plan.checks:
        lines.append("Why each command runs:")
        for check in plan.checks:
            command = check.command
            name = escape_controls(command.name)
            argv = escape_controls(" ".join(command.argv))
            cwd = escape_controls(command.cwd)
            lines.append(f"  {name}  (argv: {argv}; cwd: {cwd})")
            for trigger in check.triggers:
                rule = escape_controls(trigger.rule)
                if trigger.kind is SelectionKind.MAPPING:
                    reason = f"matched path class '{rule}'"
                else:
                    reason = f"escalation rule when='{rule}'"
                lines.append(f"      - {escape_controls(trigger.path)}: {reason}")
    else:
        lines.append("Why each command runs: no commands were selected.")
    lines.append("")

    if plan.no_check:
        lines.append("Matched but no check declared (explicit, clean):")
        for no_check in plan.no_check:
            path = escape_controls(no_check.path)
            matched = ", ".join(escape_controls(name) for name in no_check.classes)
            lines.append(f"  - {path}: matched {matched} -> [] (no check)")
        lines.append("")

    if plan.unsupported:
        lines.append("Unsupported (unknown is visible; drives exit 2):")
        for finding in plan.unsupported:
            lines.append(f"  - {escape_controls(finding.path)}: {escape_controls(finding.reason)}")
    else:
        lines.append("Unsupported: none.")

    return "\n".join(lines)
