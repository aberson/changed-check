"""Collect Git changes into normalized :class:`ChangeRecord`\\ s.

This module implements the four diff modes that feed the Step 3 planner:

* ``staged`` — ``git diff --cached`` (index vs ``HEAD``), :attr:`Origin.STAGED`.
* ``unstaged`` — ``git diff`` (working tree vs index), :attr:`Origin.UNSTAGED`.
* ``combined`` — the union of staged + unstaged; a path changed in both appears once
  per origin.
* ``ref`` — ``git diff <ref>`` (working tree vs a base ref), :attr:`Origin.REF`.

Every mode is collected with ``git diff --name-status -z -M``: ``-z`` makes the output
NUL-terminated (so paths containing spaces, non-ASCII bytes, or other shell-hostile
characters parse without quoting or ``core.quotepath`` escaping) and ``-M`` turns on
rename detection. Git always emits repo-root-relative, forward-slash paths on every
platform, so no separator conversion is needed for real Git output; the belt-and-suspenders
``\\`` → ``/`` normalization is applied only on Windows (where ``\\`` is never a legal
filename character), so a POSIX file literally named ``a\\b`` is preserved verbatim.

Every collector takes the already-resolved ``target_root`` as a parameter — resolving the
root (via :func:`changed_check.descriptor.resolve_target_root`) is the caller's job, not
this module's. Git is invoked as an argv token list with ``shell=False`` from that root,
under a wall-clock timeout. A base ref is passed after ``--end-of-options`` (git >= 2.24)
so it can never be interpreted as a Git option, and a leading-``-`` ref is rejected up
front as a :class:`~changed_check.descriptor.UsageError`. A missing ``git`` executable, a
directory that is not a Git repository, a bad base ref, a timeout, or any non-zero exit is
surfaced as a clean :class:`ChangesError` (exit 3), never a traceback.
"""

from __future__ import annotations

import enum
import os
import subprocess
from collections import deque
from collections.abc import Sequence
from pathlib import Path

from changed_check.descriptor import ChangedCheckError, UsageError
from changed_check.models import (
    DEFAULT_TIMEOUT_SECONDS,
    ChangeKind,
    ChangeRecord,
    Origin,
    sort_change_records,
)

GIT_EXECUTABLE = "git"

# Wall-clock bound for a single ``git diff`` invocation. Reuses the project-wide default
# (one source of truth in models.py) so a hung or pathologically large repository fails
# cleanly instead of hanging forever.
_GIT_DIFF_TIMEOUT_SECONDS = DEFAULT_TIMEOUT_SECONDS

# ``\\`` is a path separator (never a filename character) only on Windows; on POSIX it is
# a legal filename byte that must be preserved. Evaluated once at import.
_ON_WINDOWS = os.name == "nt"

# Single-path git status letters -> the pinned change_kind. ``T`` (type change, e.g. a
# file replaced by a symlink) is a modification of an existing path. ``R`` and ``C`` carry
# two paths and are handled separately in the parser.
_SINGLE_PATH_KINDS: dict[str, ChangeKind] = {
    "A": ChangeKind.ADDED,
    "M": ChangeKind.MODIFIED,
    "D": ChangeKind.DELETED,
    "T": ChangeKind.MODIFIED,
}


class DiffMode(enum.Enum):
    """Which diff a collection run should read.

    Distinct from :class:`~changed_check.models.Origin`: ``COMBINED`` is a union that
    produces records carrying the staged and unstaged origins, not an origin of its own.
    """

    STAGED = "staged"
    UNSTAGED = "unstaged"
    COMBINED = "combined"
    REF = "ref"


class ChangesError(ChangedCheckError):
    """Git change collection failed (exit 3).

    Raised for a missing ``git`` executable, a non-repository target root, a bad base
    ref, a ``git diff`` timeout, malformed diff output, or any non-zero ``git diff``
    exit. Inherits ``exit_code = ExitCode.USAGE_OR_DESCRIPTOR_ERROR`` from
    :class:`ChangedCheckError`. An empty or option-shaped *ref argument* is a
    :class:`~changed_check.descriptor.UsageError` instead (a caller usage error, not a
    Git failure), consistent with Step 1's semantic error split.
    """


# --------------------------------------------------------------------------------------
# Public collectors. Each returns records sorted by the total key (deterministic output).
# --------------------------------------------------------------------------------------


def collect_staged(target_root: Path) -> list[ChangeRecord]:
    """Collect staged changes (``git diff --cached``) as :attr:`Origin.STAGED` records."""

    payload = _run_git_diff(target_root, options=["--cached"])
    return sort_change_records(_parse_name_status_z(payload, Origin.STAGED))


def collect_unstaged(target_root: Path) -> list[ChangeRecord]:
    """Collect unstaged changes (``git diff``) as :attr:`Origin.UNSTAGED` records."""

    payload = _run_git_diff(target_root)
    return sort_change_records(_parse_name_status_z(payload, Origin.UNSTAGED))


def collect_ref(target_root: Path, ref: str) -> list[ChangeRecord]:
    """Collect working-tree-vs-``ref`` changes as :attr:`Origin.REF` records.

    An empty ref, or a ref beginning with ``-`` (which Git would otherwise read as an
    option — an arbitrary-file-write / argument-injection vector via e.g.
    ``--output=...``), is rejected up front as a
    :class:`~changed_check.descriptor.UsageError` (exit 3) before Git ever runs. A ref
    Git cannot resolve fails as a clean :class:`ChangesError` via the non-zero
    ``git diff`` exit.
    """

    if not ref:
        raise UsageError("base-ref diff requires a non-empty ref")
    if ref.startswith("-"):
        raise UsageError(
            f"base ref {ref!r} may not begin with '-'; a leading dash would be parsed as "
            "a git option (e.g. --output=), not a revision"
        )
    payload = _run_git_diff(target_root, ref=ref)
    return sort_change_records(_parse_name_status_z(payload, Origin.REF))


def collect_combined(target_root: Path) -> list[ChangeRecord]:
    """Collect the union of staged and unstaged changes.

    A path changed in both the index and the working tree yields two records — one per
    origin — so no evidence is lost. The union is re-sorted by the total key.
    """

    staged = _parse_name_status_z(_run_git_diff(target_root, options=["--cached"]), Origin.STAGED)
    unstaged = _parse_name_status_z(_run_git_diff(target_root), Origin.UNSTAGED)
    return sort_change_records([*staged, *unstaged])


def collect_changes(
    *,
    target_root: Path,
    mode: DiffMode,
    ref: str | None = None,
) -> list[ChangeRecord]:
    """Collect changes for ``mode``, returning deterministically sorted records.

    ``ref`` is required (and used) only for :attr:`DiffMode.REF`.
    """

    if mode is DiffMode.STAGED:
        return collect_staged(target_root)
    if mode is DiffMode.UNSTAGED:
        return collect_unstaged(target_root)
    if mode is DiffMode.COMBINED:
        return collect_combined(target_root)
    if mode is DiffMode.REF:
        if ref is None:
            raise UsageError("base-ref diff mode requires a ref")
        return collect_ref(target_root, ref)
    raise ChangesError(f"unknown diff mode {mode!r}")  # pragma: no cover - exhaustive


# --------------------------------------------------------------------------------------
# Git invocation.
# --------------------------------------------------------------------------------------


def _run_git_diff(
    target_root: Path,
    *,
    options: Sequence[str] = (),
    ref: str | None = None,
) -> bytes:
    """Run ``git diff --name-status -z -M <options> [--end-of-options <ref>] --``.

    ``options`` are our own trusted flags (e.g. ``--cached``) and stay in option
    position. ``ref`` is caller-supplied, so it is placed after ``--end-of-options``
    (git >= 2.24) where Git can never read it as an option, even if it somehow began
    with ``-`` (``collect_ref`` also rejects that up front). Returns the raw
    NUL-terminated stdout bytes. Any invocation failure — git missing, not a repository,
    bad ref, timeout, or non-zero exit — becomes a clean :class:`ChangesError`.
    """

    argv = [
        GIT_EXECUTABLE,
        "diff",
        "--name-status",
        "-z",
        "-M",
        *options,
    ]
    if ref is not None:
        argv += ["--end-of-options", ref]
    argv.append("--")

    try:
        completed = subprocess.run(
            argv,
            cwd=str(target_root),
            capture_output=True,
            check=False,
            timeout=_GIT_DIFF_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise ChangesError(f"the {GIT_EXECUTABLE!r} executable was not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        # subprocess.run kills the child before raising; surface a clean exit-3, no traceback.
        raise ChangesError(
            f"git diff timed out after {_GIT_DIFF_TIMEOUT_SECONDS}s in {target_root}"
        ) from exc
    except OSError as exc:
        raise ChangesError(f"failed to invoke git in {target_root}: {exc}") from exc

    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise ChangesError(
            f"git diff failed (exit {completed.returncode}) in {target_root}: {detail}"
        )
    return completed.stdout


# --------------------------------------------------------------------------------------
# Parsing + normalization.
# --------------------------------------------------------------------------------------


def _parse_name_status_z(payload: bytes, origin: Origin) -> list[ChangeRecord]:
    """Parse ``git diff --name-status -z`` output into change records.

    With ``-z`` the status letters and pathnames within a record are all NUL-separated:
    a normal change is ``<status>\\0<path>``; a rename or copy is
    ``<status>\\0<old_path>\\0<new_path>``. Fields are never empty, so empty tokens
    (only the trailing one after the final NUL) are dropped before parsing.

    An unmerged (merge-conflict) path is emitted with a ``U``-class status and a single
    pathname; it is classified :attr:`ChangeKind.MODIFIED` (a conflicted path *is*
    changed, and the change_kind enum has no conflict member) so the tool stays usable
    mid-conflict. In an unstaged conflict diff Git emits the same path twice (a ``U``
    line plus an ``M`` line); exact-duplicate records are collapsed before returning.
    """

    tokens: deque[bytes] = deque(token for token in payload.split(b"\x00") if token)
    records: list[ChangeRecord] = []
    while tokens:
        status = tokens.popleft().decode("ascii", errors="replace")
        letter = status[:1]

        if letter in ("R", "C"):
            if len(tokens) < 2:
                raise ChangesError(
                    f"malformed git --name-status -z output: status {status!r} "
                    "is missing its old/new path pair"
                )
            old_path = _normalize_path(_decode_path(tokens.popleft()))
            new_path = _normalize_path(_decode_path(tokens.popleft()))
            if letter == "R":
                records.append(
                    ChangeRecord(
                        path=new_path,
                        change_kind=ChangeKind.RENAMED,
                        origin=origin,
                        old_path=old_path,
                    )
                )
            else:
                # A copy leaves the source unchanged; only the new path is a change, and
                # it is an addition. (Copy detection needs ``-C``, which we never pass, so
                # this branch is defensive rather than reachable in normal collection.)
                records.append(
                    ChangeRecord(path=new_path, change_kind=ChangeKind.ADDED, origin=origin)
                )
            continue

        if _is_unmerged_status(status):
            if not tokens:
                raise ChangesError(
                    f"malformed git --name-status -z output: unmerged status {status!r} has no path"
                )
            path = _normalize_path(_decode_path(tokens.popleft()))
            records.append(ChangeRecord(path=path, change_kind=ChangeKind.MODIFIED, origin=origin))
            continue

        kind = _SINGLE_PATH_KINDS.get(letter)
        if kind is None:
            raise ChangesError(f"unrecognized git status {status!r} in --name-status output")
        if not tokens:
            raise ChangesError(
                f"malformed git --name-status -z output: status {status!r} has no path"
            )
        path = _normalize_path(_decode_path(tokens.popleft()))
        records.append(ChangeRecord(path=path, change_kind=kind, origin=origin))

    return _dedup_preserving_order(records)


def _is_unmerged_status(status: str) -> bool:
    """Return True for a git unmerged (merge-conflict) status code.

    The unmerged codes are ``DD``, ``AU``, ``UD``, ``UA``, ``DU``, ``AA``, ``UU`` and the
    bare ``U`` git emits in a two-way name-status diff. Every unmerged code either
    contains ``U`` or is ``AA`` / ``DD`` (both-added / both-deleted). Rename/copy codes
    (``R``/``C`` with a similarity score) and the plain single-path codes never contain
    ``U`` and are never ``AA`` / ``DD``, so there are no false positives.
    """

    return "U" in status or status in ("AA", "DD")


def _dedup_preserving_order(records: list[ChangeRecord]) -> list[ChangeRecord]:
    """Drop exact-duplicate records, keeping first occurrence.

    Only an unstaged merge-conflict diff (a ``U`` line plus an ``M`` line for the same
    path) produces identical records within a single parse; a normal diff never does.
    :class:`ChangeRecord` is a frozen dataclass and thus hashable.
    """

    seen: set[ChangeRecord] = set()
    deduped: list[ChangeRecord] = []
    for record in records:
        if record not in seen:
            seen.add(record)
            deduped.append(record)
    return deduped


def _decode_path(raw: bytes) -> str:
    """Decode a raw git path token, preserving any non-UTF-8 bytes losslessly."""

    return raw.decode("utf-8", errors="surrogateescape")


def _normalize_path(raw: str, *, on_windows: bool = _ON_WINDOWS) -> str:
    """Normalize a path to repo-root-relative POSIX form with case preserved.

    Git already emits forward-slash paths on every platform, so this is belt-and-suspenders
    for a record built from a native-separator path. The ``\\`` → ``/`` conversion runs
    **only on Windows** (``on_windows`` defaults to the host platform), where ``\\`` is a
    path separator and never a filename character. On POSIX ``\\`` is a legal filename byte,
    so the input is returned verbatim and a file literally named ``a\\b`` is not mangled.
    Case is preserved and no components are dropped in either case.
    """

    if on_windows:
        return raw.replace("\\", "/")
    return raw
