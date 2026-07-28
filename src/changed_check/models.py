"""Core data shapes for changed-check.

This module is the single home for the contract-pinned shapes:

* :class:`ChangeRecord` — the Step 2 (changes) -> Step 3 (planner) contract.
* Descriptor shapes (:class:`Command`, :class:`EscalationRule`, :class:`Descriptor`)
  parsed from ``.changed-check.toml`` by :mod:`changed_check.descriptor`.
* Plan / result shapes for the plan-before-run and machine-seam contracts.
* :class:`ExitCode` and :func:`resolve_exit_code` — the section-10 exit-code contract.

No engine logic lives here; the loader, planner, and runner import these shapes.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

# Machine seam: JSON plan/run reports carry this integer version (plan section 6).
SCHEMA_VERSION = 1

# Single source of truth for command defaults. The descriptor loader and the
# ``Command`` dataclass both reference these so the two can never drift.
DEFAULT_CWD = "."
DEFAULT_TIMEOUT_SECONDS = 600


class ChangeKind(enum.Enum):
    """How a path changed. Values are the Git status letters used on the wire."""

    ADDED = "A"
    MODIFIED = "M"
    DELETED = "D"
    RENAMED = "R"


class Origin(enum.Enum):
    """Which diff mode produced a change record."""

    STAGED = "staged"
    UNSTAGED = "unstaged"
    REF = "ref"


class Cost(enum.Enum):
    """Display-only cost class for a declared command. Never bounds runtime."""

    FAST = "fast"
    STANDARD = "standard"
    SLOW = "slow"


@dataclass(frozen=True)
class ChangeRecord:
    """A single changed path (the Step 2 -> Step 3 contract).

    ``path`` is repo-root-relative, POSIX-separated, and case-preserved. ``old_path``
    is present only when ``change_kind`` is :attr:`ChangeKind.RENAMED`. Records sort
    by a *total* key — ``(path, origin, change_kind, old_path)`` — see
    :func:`sort_change_records`, so two distinct records never compare equal.
    """

    path: str
    change_kind: ChangeKind
    origin: Origin
    old_path: str | None = None

    def __post_init__(self) -> None:
        if self.change_kind is ChangeKind.RENAMED and self.old_path is None:
            raise ValueError("a renamed change (change_kind=R) requires old_path")
        if self.change_kind is not ChangeKind.RENAMED and self.old_path is not None:
            raise ValueError("old_path is only valid when change_kind is R (renamed)")


def sort_change_records(records: Iterable[ChangeRecord]) -> list[ChangeRecord]:
    """Return records sorted by a total, deterministic key.

    The key is ``(path, origin, change_kind, old_path)``. Including ``change_kind``
    and ``old_path`` as tiebreakers makes the order total: two records that differ in
    any field never compare equal, so the result is stable regardless of input order
    (``old_path`` is coalesced to ``""`` so ``None`` never compares against ``str``).
    """

    return sorted(
        records,
        key=lambda record: (
            record.path,
            record.origin.value,
            record.change_kind.value,
            record.old_path or "",
        ),
    )


@dataclass(frozen=True)
class Command:
    """A declared command from ``[commands.<name>]``.

    ``argv`` is a token list executed with ``shell=False``. ``cwd`` is repo-relative
    (default ``"."``). ``cost`` is display-only. ``timeout_seconds`` bounds runtime
    (default 600 when absent).
    """

    name: str
    argv: tuple[str, ...]
    cwd: str = DEFAULT_CWD
    cost: Cost = Cost.STANDARD
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS


@dataclass(frozen=True)
class EscalationRule:
    """A ``[[escalation]]`` rule: when ``when`` matches, force ``run`` commands."""

    when: str
    run: tuple[str, ...]


@dataclass(frozen=True)
class Descriptor:
    """A validated ``.changed-check.toml`` descriptor.

    ``sha256`` is the hex digest of the raw descriptor bytes as read (the visible
    descriptor hash surfaced in plan/report output). ``source_path`` is the resolved
    path the descriptor was loaded from.
    """

    version: int
    commands: Mapping[str, Command]
    path_classes: Mapping[str, tuple[str, ...]]
    mappings: Mapping[str, tuple[str, ...]]
    escalation: tuple[EscalationRule, ...]
    source_path: Path
    sha256: str


@dataclass(frozen=True)
class PlannedCheck:
    """One command selected for the plan, with why it was selected."""

    command: Command
    triggered_by: tuple[str, ...]
    escalated_by: str | None = None


@dataclass(frozen=True)
class UnsupportedFinding:
    """A changed path with no declared mapping (unknown is visible, never green)."""

    path: str
    reason: str


@dataclass(frozen=True)
class Plan:
    """The resolved plan shown before execution (text and JSON)."""

    checks: tuple[PlannedCheck, ...]
    unsupported: tuple[UnsupportedFinding, ...]
    descriptor_sha256: str


@dataclass(frozen=True)
class CheckResult:
    """The outcome of executing one planned check."""

    command: Command
    exit_code: int
    duration_seconds: float
    stdout: str
    stderr: str
    timed_out: bool
    cwd: str
    skipped: bool = False


@dataclass(frozen=True)
class RunResult:
    """The outcome of executing a whole plan."""

    results: tuple[CheckResult, ...]
    unsupported: tuple[UnsupportedFinding, ...]
    descriptor_sha256: str


class ExitCode(enum.IntEnum):
    """Process exit codes (plan section 10). Precedence: 3 > 1 > 2 > 0."""

    SUCCESS = 0
    CHECK_FAILED = 1
    UNSUPPORTED = 2
    USAGE_OR_DESCRIPTOR_ERROR = 3


def resolve_exit_code(
    *,
    any_check_failed: bool,
    any_unsupported: bool,
    usage_or_descriptor_error: bool,
) -> ExitCode:
    """Resolve the process exit code honoring precedence ``3 > 1 > 2 > 0``."""

    if usage_or_descriptor_error:
        return ExitCode.USAGE_OR_DESCRIPTOR_ERROR
    if any_check_failed:
        return ExitCode.CHECK_FAILED
    if any_unsupported:
        return ExitCode.UNSUPPORTED
    return ExitCode.SUCCESS
