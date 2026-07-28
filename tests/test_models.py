"""Tests for the pinned model shapes and the exit-code contract."""

from __future__ import annotations

import pytest

from changed_check.models import (
    ChangeKind,
    ChangeRecord,
    ExitCode,
    Origin,
    resolve_exit_code,
    sort_change_records,
)


def test_change_records_sort_by_path_then_origin() -> None:
    records = [
        ChangeRecord(path="b.py", change_kind=ChangeKind.MODIFIED, origin=Origin.STAGED),
        ChangeRecord(path="a.py", change_kind=ChangeKind.MODIFIED, origin=Origin.UNSTAGED),
        ChangeRecord(path="a.py", change_kind=ChangeKind.MODIFIED, origin=Origin.REF),
    ]
    ordered = sort_change_records(records)
    assert [(record.path, record.origin) for record in ordered] == [
        ("a.py", Origin.REF),
        ("a.py", Origin.UNSTAGED),
        ("b.py", Origin.STAGED),
    ]


def test_sort_is_deterministic_regardless_of_input_order() -> None:
    first = ChangeRecord(path="x", change_kind=ChangeKind.ADDED, origin=Origin.STAGED)
    second = ChangeRecord(path="x", change_kind=ChangeKind.ADDED, origin=Origin.UNSTAGED)
    assert sort_change_records([first, second]) == sort_change_records([second, first])


def test_sort_key_is_total_over_change_kind() -> None:
    # Same path + origin, differing only in change_kind: the key must still be total
    # so the order is independent of input order (A < M by the status letter).
    added = ChangeRecord(path="x", change_kind=ChangeKind.ADDED, origin=Origin.STAGED)
    modified = ChangeRecord(path="x", change_kind=ChangeKind.MODIFIED, origin=Origin.STAGED)
    assert sort_change_records([modified, added]) == [added, modified]
    assert sort_change_records([added, modified]) == [added, modified]


def test_sort_key_tiebreaks_on_old_path() -> None:
    # Same path + origin + change_kind, differing only in old_path: old_path is the
    # final tiebreaker and the None-coalescing never compares None against str.
    rename_a = ChangeRecord(
        path="x", change_kind=ChangeKind.RENAMED, origin=Origin.STAGED, old_path="a"
    )
    rename_b = ChangeRecord(
        path="x", change_kind=ChangeKind.RENAMED, origin=Origin.STAGED, old_path="b"
    )
    assert sort_change_records([rename_b, rename_a]) == [rename_a, rename_b]


def test_rename_requires_old_path() -> None:
    with pytest.raises(ValueError):
        ChangeRecord(path="new.py", change_kind=ChangeKind.RENAMED, origin=Origin.STAGED)


def test_old_path_only_valid_for_rename() -> None:
    with pytest.raises(ValueError):
        ChangeRecord(
            path="a.py",
            change_kind=ChangeKind.MODIFIED,
            origin=Origin.STAGED,
            old_path="b.py",
        )


def test_rename_with_old_path_is_valid() -> None:
    record = ChangeRecord(
        path="new.py",
        change_kind=ChangeKind.RENAMED,
        origin=Origin.STAGED,
        old_path="old.py",
    )
    assert record.old_path == "old.py"
    assert record.change_kind is ChangeKind.RENAMED


@pytest.mark.parametrize(
    ("failed", "unsupported", "usage", "expected"),
    [
        (False, False, False, ExitCode.SUCCESS),
        (False, True, False, ExitCode.UNSUPPORTED),
        (True, False, False, ExitCode.CHECK_FAILED),
        (True, True, False, ExitCode.CHECK_FAILED),  # 1 outranks 2
        (True, True, True, ExitCode.USAGE_OR_DESCRIPTOR_ERROR),  # 3 outranks all
        (False, True, True, ExitCode.USAGE_OR_DESCRIPTOR_ERROR),
    ],
)
def test_exit_code_precedence(
    failed: bool, unsupported: bool, usage: bool, expected: ExitCode
) -> None:
    result = resolve_exit_code(
        any_check_failed=failed,
        any_unsupported=unsupported,
        usage_or_descriptor_error=usage,
    )
    assert result == expected


def test_exit_code_int_values() -> None:
    assert (
        ExitCode.SUCCESS,
        ExitCode.CHECK_FAILED,
        ExitCode.UNSUPPORTED,
        ExitCode.USAGE_OR_DESCRIPTOR_ERROR,
    ) == (0, 1, 2, 3)
