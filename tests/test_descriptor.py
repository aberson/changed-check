"""Tests for strict descriptor loading, validation, and discovery.

Every invalid case must fail EXPLICITLY with the exit-3 error class
(DescriptorError or UsageError, both carrying ExitCode.USAGE_OR_DESCRIPTOR_ERROR).
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

import changed_check.descriptor as descriptor_module
import changed_check.models as models_module
from changed_check.descriptor import (
    DESCRIPTOR_FILENAME,
    ChangedCheckError,
    DescriptorError,
    UsageError,
    _is_unsafe_cwd,
    load_descriptor,
    load_from_target,
    resolve_descriptor_path,
    resolve_target_root,
)
from changed_check.models import Cost, ExitCode

FIXTURES = Path(__file__).parent / "fixtures"


def _write_descriptor(directory: Path, body: str) -> Path:
    path = directory / DESCRIPTOR_FILENAME
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _assert_exit3(error: ChangedCheckError) -> None:
    assert error.exit_code is ExitCode.USAGE_OR_DESCRIPTOR_ERROR
    assert int(error.exit_code) == 3


# ----------------------------------------------------------------------------------
# Valid / golden.
# ----------------------------------------------------------------------------------


def test_golden_valid_descriptor_parses() -> None:
    descriptor = load_descriptor(FIXTURES / "valid.changed-check.toml")

    assert descriptor.version == 1
    assert set(descriptor.commands) == {"pytest", "ruff", "build"}
    assert descriptor.commands["pytest"].argv == ("uv", "run", "pytest", "-q")

    ruff = descriptor.commands["ruff"]
    assert ruff.cwd == "."  # defaulted
    assert ruff.timeout_seconds == 600  # defaulted
    assert ruff.cost is Cost.FAST

    assert descriptor.commands["build"].cwd == "packages/app"
    assert descriptor.commands["build"].cost is Cost.SLOW
    assert descriptor.commands["build"].timeout_seconds == 1200

    assert descriptor.path_classes["python"] == ("src/**/*.py", "tests/**/*.py")
    assert descriptor.mappings["docs"] == ()  # explicitly no check
    assert descriptor.mappings["python"] == ("pytest", "ruff")
    assert descriptor.escalation[0].when == "pyproject.toml"
    assert descriptor.escalation[0].run == ("pytest", "ruff")

    assert len(descriptor.sha256) == 64
    assert descriptor.source_path == (FIXTURES / "valid.changed-check.toml")


def test_minimal_descriptor_with_only_version_parses(tmp_path: Path) -> None:
    path = _write_descriptor(tmp_path, "version = 1\n")
    descriptor = load_descriptor(path)
    assert descriptor.commands == {}
    assert descriptor.escalation == ()


# ----------------------------------------------------------------------------------
# Version.
# ----------------------------------------------------------------------------------


def test_unknown_version_fails(tmp_path: Path) -> None:
    path = _write_descriptor(tmp_path, "version = 2\n")
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_missing_version_fails(tmp_path: Path) -> None:
    path = _write_descriptor(tmp_path, "[commands.pytest]\nargv = ['pytest']\n")
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_boolean_version_fails(tmp_path: Path) -> None:
    path = _write_descriptor(tmp_path, "version = true\n")
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


# ----------------------------------------------------------------------------------
# Duplicate mappings.
# ----------------------------------------------------------------------------------


def test_duplicate_command_in_mapping_fails(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        [path_classes]
        python = ["**/*.py"]
        [mappings]
        python = ["pytest", "pytest"]
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_malformed_glob_in_path_class_fails_at_load(tmp_path: Path) -> None:
    # A reversed char range never compiles; it must be a clean exit-3 DescriptorError at
    # LOAD time, never an uncaught re.error traceback reaching the planner.
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        [path_classes]
        python = ["src/[z-a].py"]
        [mappings]
        python = ["pytest"]
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)
    assert "path_classes.python" in str(exc.value)


def test_malformed_glob_in_escalation_when_fails_at_load(tmp_path: Path) -> None:
    # The escalation `when` pattern is validated at load time too (same exit-3 contract).
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        [[escalation]]
        when = "[9-0]config.toml"
        run = ["pytest"]
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)
    assert "escalation[0].when" in str(exc.value)


def test_duplicate_mapping_key_fails_at_parse(tmp_path: Path) -> None:
    # A path class mapped twice is a duplicate TOML key -> rejected as exit-3, not a crash.
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [mappings]
        python = ["pytest"]
        python = ["ruff"]
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


# ----------------------------------------------------------------------------------
# Unsafe cwd — adversarial containment suite.
#
# The validator is a pure-path, string-only containment check (drop-the-sentinel):
# a safe cwd is a RELATIVE path that stays at/under the root. The suite is deliberately
# adversarial because the prior sentinel-name approach silently ACCEPTED
# ``../__root__`` (a real escape) and never exercised backslash traversal.
# ----------------------------------------------------------------------------------

# Every one of these MUST be rejected (escapes or absolute).
_UNSAFE_CWDS = [
    "/etc",  # POSIX absolute
    "../escape",  # simple parent escape
    "a/../../b",  # net escape after re-entry
    "C:/windows",  # Windows drive (forward slash)
    "C:\\windows",  # Windows drive (backslash)
    "\\\\server\\share",  # UNC root
    "c:foo",  # Windows drive-relative
    "../__root__",  # sentinel-name COLLISION (was wrongly accepted)
    "foo/../../__root__",  # sentinel-name COLLISION (was wrongly accepted)
    "..\\..\\x",  # backslash traversal (short-circuited before, now covered)
    "..\\",  # backslash parent
    "foo\\..\\..\\bar",  # backslash net escape
    "../foo\\..\\..",  # mixed separators, net escape
]

# Every one of these MUST be accepted (relative, stays at/under root).
_SAFE_CWDS = [
    ".",  # the root itself
    "src",  # one level down
    "a/b",  # nested, forward slash
    "a\\b",  # nested, backslash
    "packages/app",  # deeper nesting
    "a/../b",  # dips then re-enters — never leaves the root
]


@pytest.mark.parametrize("cwd", _UNSAFE_CWDS)
def test_is_unsafe_cwd_rejects_escapes(cwd: str) -> None:
    assert _is_unsafe_cwd(cwd) is True


@pytest.mark.parametrize("cwd", _SAFE_CWDS)
def test_is_unsafe_cwd_accepts_contained(cwd: str) -> None:
    assert _is_unsafe_cwd(cwd) is False


@pytest.mark.parametrize("bad_cwd", ["/etc", "../escape", "a/../../b", "../__root__"])
def test_unsafe_cwd_fails_via_load(tmp_path: Path, bad_cwd: str) -> None:
    # Forward-slash vectors round-trip cleanly through the descriptor load path.
    path = _write_descriptor(
        tmp_path,
        f"""
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        cwd = {bad_cwd!r}
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_unsafe_backslash_cwd_fails_via_load(tmp_path: Path) -> None:
    # TOML single-quoted literals preserve backslashes verbatim, so this proves the
    # full load path (not just the unit) rejects backslash traversal.
    path = _write_descriptor(
        tmp_path,
        r"""
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        cwd = '..\..\x'
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_safe_nested_cwd_parses(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        cwd = "packages/app"
        """,
    )
    assert load_descriptor(path).commands["pytest"].cwd == "packages/app"


def test_safe_backslash_nested_cwd_parses(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        r"""
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        cwd = 'a\b'
        """,
    )
    assert load_descriptor(path).commands["pytest"].cwd == "a\\b"


# ----------------------------------------------------------------------------------
# Malformed commands.
# ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv_literal",
    ["[]", '"pytest"', "['uv', 3]", "['uv', true]"],
)
def test_malformed_argv_fails(tmp_path: Path, argv_literal: str) -> None:
    path = _write_descriptor(
        tmp_path,
        f"""
        version = 1
        [commands.pytest]
        argv = {argv_literal}
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_missing_argv_fails(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        cost = "fast"
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_unknown_command_key_fails(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        timout_seconds = 5
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


# ----------------------------------------------------------------------------------
# Cost + timeout.
# ----------------------------------------------------------------------------------


def test_unknown_cost_fails(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        cost = "blazing"
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


@pytest.mark.parametrize("timeout", ["0", "-5"])
def test_non_positive_timeout_fails(tmp_path: Path, timeout: str) -> None:
    path = _write_descriptor(
        tmp_path,
        f"""
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        timeout_seconds = {timeout}
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


# ----------------------------------------------------------------------------------
# Reference integrity.
# ----------------------------------------------------------------------------------


def test_mapping_references_unknown_command_fails(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [path_classes]
        python = ["**/*.py"]
        [mappings]
        python = ["nope"]
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_mapping_references_unknown_class_fails(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        [mappings]
        python = ["pytest"]
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_escalation_references_unknown_command_fails(tmp_path: Path) -> None:
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [[escalation]]
        when = "pyproject.toml"
        run = ["ghost"]
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


def test_duplicate_command_in_escalation_run_fails(tmp_path: Path) -> None:
    # Escalation run lists reject a repeated command, matching the mappings contract.
    path = _write_descriptor(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        [[escalation]]
        when = "pyproject.toml"
        run = ["pytest", "pytest"]
        """,
    )
    with pytest.raises(DescriptorError) as exc:
        load_descriptor(path)
    _assert_exit3(exc.value)


# ----------------------------------------------------------------------------------
# Discovery: target root + descriptor path.
# ----------------------------------------------------------------------------------


def test_target_root_discovers_enclosing_git_root(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    nested = root / "a" / "b"
    nested.mkdir(parents=True)
    assert resolve_target_root(cwd=nested, root_override=None) == root.resolve()


def test_no_repo_and_no_root_is_usage_error(tmp_path: Path) -> None:
    # tmp_path (under the system temp dir) has no .git ancestor.
    with pytest.raises(UsageError) as exc:
        resolve_target_root(cwd=tmp_path, root_override=None)
    _assert_exit3(exc.value)


def test_root_override_used_directly(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    assert resolve_target_root(cwd=tmp_path, root_override=target) == target.resolve()


def test_root_override_missing_is_usage_error(tmp_path: Path) -> None:
    with pytest.raises(UsageError) as exc:
        resolve_target_root(cwd=tmp_path, root_override=tmp_path / "nope")
    _assert_exit3(exc.value)


def test_missing_descriptor_at_root_is_exit3(tmp_path: Path) -> None:
    with pytest.raises(DescriptorError) as exc:
        resolve_descriptor_path(target_root=tmp_path, descriptor_override=None)
    _assert_exit3(exc.value)


def test_descriptor_override_missing_is_exit3(tmp_path: Path) -> None:
    with pytest.raises(DescriptorError) as exc:
        resolve_descriptor_path(target_root=tmp_path, descriptor_override=tmp_path / "x.toml")
    _assert_exit3(exc.value)


def test_load_from_target_end_to_end(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / DESCRIPTOR_FILENAME).write_text(
        (FIXTURES / "valid.changed-check.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    nested = root / "src"
    nested.mkdir()
    descriptor = load_from_target(cwd=nested, root_override=None, descriptor_override=None)
    assert descriptor.version == 1
    assert descriptor.source_path == (root / DESCRIPTOR_FILENAME).resolve()


# ----------------------------------------------------------------------------------
# Filesystem-probe errors must be the contracted clean exit-3, never a traceback.
# ----------------------------------------------------------------------------------


def test_target_root_probe_oserror_is_exit3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Path) -> bool:
        raise OSError("simulated probe failure")

    # The git-walk probes ``(candidate / '.git').exists()``.
    monkeypatch.setattr(Path, "exists", boom)
    with pytest.raises(UsageError) as exc:
        resolve_target_root(cwd=tmp_path, root_override=None)
    _assert_exit3(exc.value)


def test_descriptor_probe_oserror_is_exit3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: Path) -> bool:
        raise OSError("simulated probe failure")

    # The discovery path probes ``descriptor.is_file()``.
    monkeypatch.setattr(Path, "is_file", boom)
    with pytest.raises(DescriptorError) as exc:
        resolve_descriptor_path(target_root=tmp_path, descriptor_override=None)
    _assert_exit3(exc.value)


# ----------------------------------------------------------------------------------
# Single source of truth for command defaults (no producer/consumer drift).
# ----------------------------------------------------------------------------------


def test_command_defaults_are_single_sourced() -> None:
    # The loader constants ARE the model constants (same object, asserted with ``is``
    # so a future re-duplication fails CI).
    assert descriptor_module.DEFAULT_CWD is models_module.DEFAULT_CWD
    assert descriptor_module.DEFAULT_TIMEOUT_SECONDS is models_module.DEFAULT_TIMEOUT_SECONDS
    # The dataclass defaults reference that same object.
    command = models_module.Command(name="x", argv=("a",))
    assert command.cwd is models_module.DEFAULT_CWD
    assert command.timeout_seconds is models_module.DEFAULT_TIMEOUT_SECONDS
