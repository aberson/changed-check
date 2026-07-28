"""Tests for Git change collection over REAL temporary repositories.

Every scenario builds a throwaway repo with ``git init`` + real commits (no mocks, per
the plan's testing strategy) and asserts the normalized, deterministically-sorted
:class:`ChangeRecord` output for each diff mode, plus rename/delete evidence, POSIX
normalization, space-in-path handling, empty diffs, and clean error paths.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from changed_check.changes import (
    ChangesError,
    DiffMode,
    _normalize_path,
    collect_changes,
    collect_combined,
    collect_ref,
    collect_staged,
    collect_unstaged,
)
from changed_check.descriptor import UsageError
from changed_check.models import (
    DEFAULT_TIMEOUT_SECONDS,
    ChangeKind,
    ChangeRecord,
    ExitCode,
    Origin,
    sort_change_records,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


# ----------------------------------------------------------------------------------
# Real-repo helpers.
# ----------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    """Run a git command in ``repo``, raising on failure (real subprocess, shell=False)."""

    subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        check=True,
        text=True,
    )


def _init_repo(path: Path) -> Path:
    """Create a fully-configured empty repo so commits succeed in any environment."""

    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    # Local config so commits never depend on (or require) global identity/signing.
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Changed Check Test")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "core.autocrlf", "false")
    return path


def _write(repo: Path, rel: str, text: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _triples(records: list[ChangeRecord]) -> list[tuple[str, ChangeKind, Origin]]:
    return [(r.path, r.change_kind, r.origin) for r in records]


# ----------------------------------------------------------------------------------
# Staged.
# ----------------------------------------------------------------------------------


def test_staged_add_and_modify(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "base.py", "print('base')\n")
    _commit(repo, "base")

    _write(repo, "base.py", "print('changed')\n")  # modify tracked
    _write(repo, "new.py", "print('new')\n")  # add untracked
    _git(repo, "add", "base.py", "new.py")  # stage both

    records = collect_staged(repo)
    assert _triples(records) == [
        ("base.py", ChangeKind.MODIFIED, Origin.STAGED),
        ("new.py", ChangeKind.ADDED, Origin.STAGED),
    ]
    assert all(r.old_path is None for r in records)


def test_staged_delete_preserves_delete_kind(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "gone.py", "print('gone')\n")
    _commit(repo, "base")

    _git(repo, "rm", "-q", "gone.py")  # staged deletion

    records = collect_staged(repo)
    assert _triples(records) == [("gone.py", ChangeKind.DELETED, Origin.STAGED)]
    assert records[0].old_path is None


# ----------------------------------------------------------------------------------
# Unstaged.
# ----------------------------------------------------------------------------------


def test_unstaged_modify_and_delete(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "keep.py", "print('keep')\n")
    _write(repo, "drop.py", "print('drop')\n")
    _commit(repo, "base")

    _write(repo, "keep.py", "print('edited')\n")  # unstaged modify
    (repo / "drop.py").unlink()  # unstaged delete (working tree)

    records = collect_unstaged(repo)
    assert _triples(records) == [
        ("drop.py", ChangeKind.DELETED, Origin.UNSTAGED),
        ("keep.py", ChangeKind.MODIFIED, Origin.UNSTAGED),
    ]


def test_unstaged_empty_when_only_staged(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")

    _write(repo, "a.py", "2\n")
    _git(repo, "add", "a.py")  # fully staged, working tree matches index

    assert collect_unstaged(repo) == []


# ----------------------------------------------------------------------------------
# Combined (union of staged + unstaged, per-origin).
# ----------------------------------------------------------------------------------


def test_combined_reports_each_origin(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "one.py", "1\n")
    _write(repo, "two.py", "2\n")
    _commit(repo, "base")

    # one.py: staged edit, then a further working-tree edit -> appears in BOTH origins.
    _write(repo, "one.py", "1-staged\n")
    _git(repo, "add", "one.py")
    _write(repo, "one.py", "1-staged-then-worktree\n")
    # two.py: unstaged edit only.
    _write(repo, "two.py", "2-worktree\n")

    records = collect_combined(repo)
    assert _triples(records) == [
        ("one.py", ChangeKind.MODIFIED, Origin.STAGED),
        ("one.py", ChangeKind.MODIFIED, Origin.UNSTAGED),
        ("two.py", ChangeKind.MODIFIED, Origin.UNSTAGED),
    ]


# ----------------------------------------------------------------------------------
# Base-ref.
# ----------------------------------------------------------------------------------


def test_ref_diffs_worktree_against_base(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "base.py", "v1\n")
    _commit(repo, "commit 1")

    _write(repo, "base.py", "v2\n")  # modify existing
    _write(repo, "feature.py", "feat\n")  # add new
    _commit(repo, "commit 2")

    # Working tree == HEAD (commit 2); diff against the previous commit.
    records = collect_ref(repo, "HEAD~1")
    assert _triples(records) == [
        ("base.py", ChangeKind.MODIFIED, Origin.REF),
        ("feature.py", ChangeKind.ADDED, Origin.REF),
    ]


def test_ref_empty_string_is_usage_error(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")
    # Empty ref is a caller usage error (Step-1 semantic UsageError), not a Git failure.
    with pytest.raises(UsageError) as exc:
        collect_ref(repo, "")
    assert exc.value.exit_code is ExitCode.USAGE_OR_DESCRIPTOR_ERROR
    assert int(exc.value.exit_code) == 3


def test_bad_ref_is_clean_usage_error(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")
    with pytest.raises(ChangesError) as exc:
        collect_ref(repo, "no-such-ref-xyz")
    assert exc.value.exit_code is ExitCode.USAGE_OR_DESCRIPTOR_ERROR
    assert int(exc.value.exit_code) == 3


# ----------------------------------------------------------------------------------
# Rename evidence (change_kind R + old_path), via -M rename detection.
# ----------------------------------------------------------------------------------


def test_staged_rename_preserves_old_path(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "old_name.py", "stable content that survives the move\n")
    _commit(repo, "base")

    _git(repo, "mv", "old_name.py", "new_name.py")  # staged rename, 100% similar

    records = collect_staged(repo)
    assert len(records) == 1
    record = records[0]
    assert record.change_kind is ChangeKind.RENAMED
    assert record.path == "new_name.py"
    assert record.old_path == "old_name.py"
    assert record.origin is Origin.STAGED


# ----------------------------------------------------------------------------------
# -z robustness: a path containing a space.
# ----------------------------------------------------------------------------------


def test_path_with_space_is_handled(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a file.py", "orig\n")
    _commit(repo, "base")

    _write(repo, "a file.py", "edited\n")
    _git(repo, "add", "a file.py")

    records = collect_staged(repo)
    assert _triples(records) == [("a file.py", ChangeKind.MODIFIED, Origin.STAGED)]


def test_nested_subdir_path_stays_posix(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "pkg/sub/mod.py", "orig\n")
    _commit(repo, "base")

    _write(repo, "pkg/sub/mod.py", "edited\n")
    _git(repo, "add", "pkg/sub/mod.py")

    records = collect_staged(repo)
    assert records[0].path == "pkg/sub/mod.py"  # forward slashes on every platform


# ----------------------------------------------------------------------------------
# Empty diff -> empty record list, for every mode.
# ----------------------------------------------------------------------------------


def test_empty_diff_all_modes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "only commit")

    assert collect_staged(repo) == []
    assert collect_unstaged(repo) == []
    assert collect_combined(repo) == []
    # Diffing HEAD against a clean working tree is also empty.
    assert collect_ref(repo, "HEAD") == []


# ----------------------------------------------------------------------------------
# Deterministic sort.
# ----------------------------------------------------------------------------------


def test_output_is_sorted_by_total_key(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    for name in ("zeta.py", "alpha.py", "mid.py"):
        _write(repo, name, "0\n")
    _commit(repo, "base")

    for name in ("zeta.py", "alpha.py", "mid.py"):
        _write(repo, name, "1\n")
    _git(repo, "add", "-A")

    records = collect_staged(repo)
    assert records == sort_change_records(records)  # already in total-key order
    assert [r.path for r in records] == ["alpha.py", "mid.py", "zeta.py"]


def test_collect_is_repeatable(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "0\n")
    _write(repo, "b.py", "0\n")
    _commit(repo, "base")
    _write(repo, "a.py", "1\n")
    _write(repo, "b.py", "1\n")
    _git(repo, "add", "-A")

    assert collect_staged(repo) == collect_staged(repo)


# ----------------------------------------------------------------------------------
# collect_changes dispatcher parity with the individual collectors.
# ----------------------------------------------------------------------------------


def test_collect_changes_dispatches_each_mode(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "base.py", "v1\n")
    _commit(repo, "commit 1")
    _write(repo, "base.py", "v2\n")
    _commit(repo, "commit 2")  # so HEAD~1 resolves
    _write(repo, "base.py", "v3\n")
    _write(repo, "added.py", "new\n")
    _git(repo, "add", "base.py")  # base.py staged; added.py left untracked/unstaged

    assert collect_changes(target_root=repo, mode=DiffMode.STAGED) == collect_staged(repo)
    assert collect_changes(target_root=repo, mode=DiffMode.UNSTAGED) == collect_unstaged(repo)
    assert collect_changes(target_root=repo, mode=DiffMode.COMBINED) == collect_combined(repo)
    assert collect_changes(target_root=repo, mode=DiffMode.REF, ref="HEAD~1") == collect_ref(
        repo, "HEAD~1"
    )


def test_collect_changes_ref_mode_requires_ref(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")
    with pytest.raises(UsageError) as exc:
        collect_changes(target_root=repo, mode=DiffMode.REF, ref=None)
    assert exc.value.exit_code is ExitCode.USAGE_OR_DESCRIPTOR_ERROR


# ----------------------------------------------------------------------------------
# Error paths: not a repo (clean exit 3, no traceback).
# ----------------------------------------------------------------------------------


def test_not_a_git_repository_is_clean_error(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    with pytest.raises(ChangesError) as exc:
        collect_staged(not_a_repo)
    assert exc.value.exit_code is ExitCode.USAGE_OR_DESCRIPTOR_ERROR
    assert int(exc.value.exit_code) == 3


# ----------------------------------------------------------------------------------
# Argument-injection defense: an option-shaped ref writes NO file and is a clean exit 3.
# ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "evil_ref",
    [
        "--output=INJECT.txt",  # arbitrary file write via git diff --output
        "-o",  # short option
        "--upload-pack=evil",  # command-execution-flavored option
        "-somearg",  # any leading-dash token
        "--end-of-options",  # even the guard token itself is refused up front
    ],
)
def test_option_shaped_ref_writes_no_file_and_is_usage_error(tmp_path: Path, evil_ref: str) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")
    sentinel = repo / "INJECT.txt"

    with pytest.raises(UsageError) as exc:
        collect_ref(repo, evil_ref)
    assert exc.value.exit_code is ExitCode.USAGE_OR_DESCRIPTOR_ERROR
    assert int(exc.value.exit_code) == 3
    # The ref is rejected before git ever runs, so no file is written anywhere.
    assert not sentinel.exists()
    assert list(repo.glob("*.txt")) == []


def test_option_shaped_ref_via_dispatcher_writes_no_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")
    with pytest.raises(UsageError):
        collect_changes(target_root=repo, mode=DiffMode.REF, ref="--output=INJECT.txt")
    assert not (repo / "INJECT.txt").exists()


def test_absolute_output_path_ref_writes_no_file(tmp_path: Path) -> None:
    # Even an absolute --output= target (outside the repo) is never reached.
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")
    target = tmp_path / "escape.txt"
    with pytest.raises(UsageError):
        collect_ref(repo, f"--output={target}")
    assert not target.exists()


# ----------------------------------------------------------------------------------
# Timeout: a hung/huge git diff fails cleanly (exit 3), never hangs forever.
# ----------------------------------------------------------------------------------


def test_git_diff_timeout_is_clean_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")

    captured: dict[str, object] = {}

    def _raise_timeout(*args: object, **kwargs: object) -> object:
        captured.update(kwargs)
        raise subprocess.TimeoutExpired(cmd="git diff", timeout=float(kwargs["timeout"]))  # type: ignore[arg-type]

    monkeypatch.setattr("changed_check.changes.subprocess.run", _raise_timeout)

    with pytest.raises(ChangesError) as exc:
        collect_staged(repo)
    assert exc.value.exit_code is ExitCode.USAGE_OR_DESCRIPTOR_ERROR
    assert int(exc.value.exit_code) == 3
    # Production actually passes a real wall-clock bound (the project default), not None.
    assert captured["timeout"] == DEFAULT_TIMEOUT_SECONDS


# ----------------------------------------------------------------------------------
# Merge conflict (unmerged 'U' status): the tool stays usable, mapping to MODIFIED.
# ----------------------------------------------------------------------------------


def _make_conflict(repo: Path) -> None:
    """Leave ``repo`` with an unresolved merge conflict on ``conflict.py``.

    Branches are created from the base commit SHA (not a hardcoded default-branch name),
    so the helper is independent of whether ``git init`` named the branch master or main.
    """

    _write(repo, "conflict.py", "base\n")
    _commit(repo, "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()

    _git(repo, "checkout", "-q", "-b", "branchA")
    _write(repo, "conflict.py", "A-change\n")
    _git(repo, "commit", "-q", "-am", "A")

    _git(repo, "checkout", "-q", "-b", "branchB", base)  # branchB from the base commit
    _write(repo, "conflict.py", "B-change\n")
    _git(repo, "commit", "-q", "-am", "B")

    # A conflicting merge exits non-zero by design; do not raise on it.
    subprocess.run(["git", "merge", "branchA"], cwd=repo, capture_output=True, check=False)


def test_unmerged_path_maps_to_modified_and_stays_usable(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _make_conflict(repo)

    # Staged diff emits a single 'U conflict.py'; unstaged emits 'U ... M' for the same
    # path. Both classify the conflicted path as MODIFIED (not a hard exit-3 crash), and
    # the unstaged duplicate is collapsed.
    assert _triples(collect_staged(repo)) == [
        ("conflict.py", ChangeKind.MODIFIED, Origin.STAGED),
    ]
    assert _triples(collect_unstaged(repo)) == [
        ("conflict.py", ChangeKind.MODIFIED, Origin.UNSTAGED),
    ]
    # Combined keeps one record per origin (no cross-origin dedup).
    assert _triples(collect_combined(repo)) == [
        ("conflict.py", ChangeKind.MODIFIED, Origin.STAGED),
        ("conflict.py", ChangeKind.MODIFIED, Origin.UNSTAGED),
    ]


# ----------------------------------------------------------------------------------
# -z is load-bearing: a non-ASCII + space filename round-trips (would be quoted/mangled
# without -z). Proves the NUL parse + utf-8/surrogateescape decode.
# ----------------------------------------------------------------------------------


def test_unicode_and_space_filename_round_trips(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    name = "café ñ.py"  # non-ASCII (multi-byte UTF-8) plus a space
    _write(repo, name, "orig\n")
    _git(repo, "add", "-A")

    records = collect_staged(repo)
    # Without -z git would wrap this in quotes and escape the non-ASCII bytes; the NUL
    # format keeps it raw, so it decodes back to the exact original name.
    assert _triples(records) == [(name, ChangeKind.ADDED, Origin.STAGED)]


# ----------------------------------------------------------------------------------
# REF mode against a DIRTY working tree (staged + unstaged edits both surface as REF).
# ----------------------------------------------------------------------------------


def test_ref_against_dirty_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "base.py", "v1\n")
    _commit(repo, "c1")

    _write(repo, "base.py", "v2-dirty\n")  # unstaged edit of a tracked file
    _write(repo, "added.py", "new\n")
    _git(repo, "add", "added.py")  # staged new file (tracked, uncommitted)

    # git diff HEAD = working tree vs HEAD, so both the staged-new and the unstaged edit
    # appear, all carrying Origin.REF.
    assert _triples(collect_ref(repo, "HEAD")) == [
        ("added.py", ChangeKind.ADDED, Origin.REF),
        ("base.py", ChangeKind.MODIFIED, Origin.REF),
    ]


# ----------------------------------------------------------------------------------
# Unborn branch: `git diff --cached` on a repo with no commits shows staged adds.
# ----------------------------------------------------------------------------------


def test_staged_on_unborn_branch(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")  # freshly init'd, no commit yet
    _write(repo, "first.py", "1\n")
    _git(repo, "add", "first.py")

    # HEAD is unborn; git diffs the index against the empty tree, so the staged file is
    # an addition (not a crash).
    assert _triples(collect_staged(repo)) == [("first.py", ChangeKind.ADDED, Origin.STAGED)]


# ----------------------------------------------------------------------------------
# Path normalization (unit-level: git itself always emits forward-slash paths).
# The backslash -> slash conversion is Windows-only; on POSIX a backslash is a legal
# filename byte and must be preserved. The injectable ``on_windows`` flag lets both
# branches be exercised deterministically regardless of the host OS.
# ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("already/posix.py", "already/posix.py"),
        ("pkg/sub/mod.py", "pkg/sub/mod.py"),
        ("no_sep.py", "no_sep.py"),
        ("Mixed/Case/Path.PY", "Mixed/Case/Path.PY"),  # case preserved
    ],
)
def test_normalize_path_passes_forward_slash_through(raw: str, expected: str) -> None:
    # Forward-slash paths (what git actually emits) are unchanged on every platform.
    assert _normalize_path(raw, on_windows=True) == expected
    assert _normalize_path(raw, on_windows=False) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a\\b\\c.py", "a/b/c.py"),
        ("pkg\\mod.py", "pkg/mod.py"),
        ("Mixed\\Case/Path.PY", "Mixed/Case/Path.PY"),  # case preserved
    ],
)
def test_normalize_path_converts_backslash_on_windows(raw: str, expected: str) -> None:
    assert _normalize_path(raw, on_windows=True) == expected


@pytest.mark.parametrize("raw", ["a\\b", "weird\\name.py", "a\\b\\c.py"])
def test_normalize_path_preserves_backslash_on_posix(raw: str) -> None:
    # On POSIX a backslash is a legal filename character; a file literally named 'a\\b'
    # must NOT be mangled into the two-component path 'a/b'.
    assert _normalize_path(raw, on_windows=False) == raw


def test_normalize_path_default_matches_host_platform() -> None:
    # The default flag follows the host OS, so real collection converts on Windows and
    # preserves on POSIX without the caller passing anything.
    if os.name == "nt":
        assert _normalize_path("a\\b") == "a/b"
    else:
        assert _normalize_path("a\\b") == "a\\b"
