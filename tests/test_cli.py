"""End-to-end CLI tests over REAL temporary Git repositories.

Drives ``changed_check.cli.main`` exactly as an operator would (``plan`` / ``explain`` /
``run`` with ``--root`` pointing at a throwaway repo), and asserts the section-10 exit-code
contract on live substrate: 0 (clean), 2 (unsupported present, never green), 3 (descriptor
or usage error), plus precedence (3 outranks 2). Also pins the finalized flag vocabulary
(``--staged`` / ``--unstaged`` / ``--combined`` / ``--ref`` and ``--json``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from changed_check.cli import main

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

_DESCRIPTOR = """\
version = 1

[commands.pytest]
argv = ["uv", "run", "pytest", "-q"]
cost = "standard"

[commands.ruff]
argv = ["uv", "run", "ruff", "check", "."]
cost = "fast"

[path_classes]
python = ["src/**/*.py", "tests/**/*.py"]
docs = ["docs/**", "*.md"]

[mappings]
python = ["pytest", "ruff"]
docs = []

[[escalation]]
when = "pyproject.toml"
run = ["pytest", "ruff"]
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True, text=True)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Changed Check Test")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "core.autocrlf", "false")
    return path


def _write(repo: Path, rel: str, text: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _repo_with_descriptor(tmp_path: Path, *, write_descriptor: bool = True) -> Path:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "src/base.py", "print('base')\n")
    _write(repo, "README.md", "# base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    if write_descriptor:
        # Untracked descriptor never appears in staged/unstaged diffs.
        _write(repo, ".changed-check.toml", _DESCRIPTOR)
    return repo


# ----------------------------------------------------------------------------------
# Exit 0 — clean.
# ----------------------------------------------------------------------------------


def test_plan_exit_zero_for_isolated_python_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "src/base.py", "print('changed')\n")  # unstaged python modify

    code = main(["plan", "--root", str(repo)])

    out = capsys.readouterr().out
    assert code == 0
    assert "pytest" in out
    assert "ruff" in out


def test_plan_exit_zero_for_docs_only_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "README.md", "# edited\n")  # docs -> [] -> clean, no check

    code = main(["plan", "--root", str(repo)])

    out = capsys.readouterr().out
    assert code == 0  # a [] mapping is clean, NOT unsupported
    assert "No check declared" in out


# ----------------------------------------------------------------------------------
# Exit 2 — unsupported present, never an empty green.
# ----------------------------------------------------------------------------------


def test_plan_exit_two_for_unknown_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "unknown.xyz", "data\n")
    _git(repo, "add", "unknown.xyz")  # stage so it shows in the diff

    code = main(["plan", "--root", str(repo), "--staged"])

    out = capsys.readouterr().out
    assert code == 2
    assert "UNSUPPORTED" in out
    assert "unknown.xyz" in out


def test_shared_config_change_escalates_and_stays_supported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "pyproject.toml", "[project]\nname='x'\n")
    _git(repo, "add", "pyproject.toml")

    code = main(["plan", "--root", str(repo), "--staged", "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0  # escalation makes the config change supported (not unsupported)
    assert {check["command"] for check in report["checks"]} == {"pytest", "ruff"}
    assert report["unsupported"] == []


# ----------------------------------------------------------------------------------
# Exit 3 — descriptor / usage error, and precedence 3 > 2.
# ----------------------------------------------------------------------------------


def test_plan_exit_three_when_descriptor_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_descriptor(tmp_path, write_descriptor=False)
    _write(repo, "src/base.py", "print('changed')\n")

    code = main(["plan", "--root", str(repo)])

    err = capsys.readouterr().err
    assert code == 3
    assert ".changed-check.toml" in err


def test_plan_exit_three_for_bad_ref(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_with_descriptor(tmp_path)

    code = main(["plan", "--root", str(repo), "--ref", "no-such-ref-exists"])

    assert code == 3  # git cannot resolve the ref -> clean exit 3


def test_leading_dash_ref_is_usage_error_exit_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_descriptor(tmp_path)

    # `--ref=<value>` so argparse hands the dash-leading value to the collector rather
    # than parsing it as an option; collect_ref then rejects the injection vector.
    code = main(["plan", "--root", str(repo), "--ref=--output=/tmp/x"])

    err = capsys.readouterr().err
    assert code == 3
    assert "may not begin with '-'" in err


def test_descriptor_error_outranks_unsupported_precedence_three_over_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An unknown file is staged (would be exit 2) AND the descriptor is invalid (exit 3).
    # Precedence 3 > 2: the descriptor error wins and nothing is planned.
    repo = _repo_with_descriptor(tmp_path, write_descriptor=False)
    _write(repo, ".changed-check.toml", "version = 2\n")  # unsupported version -> exit 3
    _write(repo, "unknown.xyz", "data\n")
    _git(repo, "add", "unknown.xyz")

    code = main(["plan", "--root", str(repo), "--staged"])

    err = capsys.readouterr().err
    assert code == 3  # 3 outranks 2
    assert "version" in err


def test_malformed_glob_descriptor_is_exit_three_no_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A descriptor with a glob that does not compile ([z-a] is a reversed range) must be a
    # clean exit-3 DescriptorError end-to-end, never an uncaught re.error traceback (exit 1).
    repo = _repo_with_descriptor(tmp_path, write_descriptor=False)
    _write(
        repo,
        ".changed-check.toml",
        'version = 1\n[commands.pytest]\nargv = ["pytest"]\n'
        '[path_classes]\npython = ["src/[z-a].py"]\n[mappings]\npython = ["pytest"]\n',
    )
    _write(repo, "src/base.py", "print('changed')\n")

    code = main(["plan", "--root", str(repo)])

    err = capsys.readouterr().err
    assert code == 3  # not exit 1 (no traceback), not exit 2
    assert "not a valid pattern" in err


# ----------------------------------------------------------------------------------
# argparse usage errors exit 3, NOT argparse's default 2 (§10: usage error = exit 3;
# 2 is reserved for real unsupported findings, so the two must be distinguishable).
# ----------------------------------------------------------------------------------


def test_unknown_flag_is_usage_error_exit_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_descriptor(tmp_path)

    code = main(["plan", "--root", str(repo), "--nonsense-flag"])

    err = capsys.readouterr().err
    assert code == 3  # remapped from argparse's default 2
    assert "error" in err


def test_bare_ref_without_value_is_usage_error_exit_three(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["plan", "--ref"])  # --ref expects one argument

    err = capsys.readouterr().err
    assert code == 3
    assert "error" in err


def test_invalid_subcommand_is_usage_error_exit_three(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["bogus-verb"])

    err = capsys.readouterr().err
    assert code == 3
    assert "error" in err


def test_usage_error_and_unsupported_exit_codes_are_distinct(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The exact confusion §10 guards against: a bad flag (usage) and a genuine unsupported
    # finding must NOT share exit code 2. One is 3, the other is 2.
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "unknown.xyz", "data\n")
    _git(repo, "add", "unknown.xyz")

    usage_code = main(["plan", "--root", str(repo), "--nonsense-flag"])
    capsys.readouterr()
    unsupported_code = main(["plan", "--root", str(repo), "--staged"])
    capsys.readouterr()

    assert usage_code == 3
    assert unsupported_code == 2
    assert usage_code != unsupported_code


# ----------------------------------------------------------------------------------
# Diff-mode flag vocabulary (finalized in Step 3).
# ----------------------------------------------------------------------------------


def test_staged_and_unstaged_modes_are_distinct(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_descriptor(tmp_path)
    # A staged unknown file + an unstaged python edit: each mode sees only its own change.
    _write(repo, "staged-only.xyz", "x\n")
    _git(repo, "add", "staged-only.xyz")
    _write(repo, "src/base.py", "print('unstaged edit')\n")

    staged_code = main(["plan", "--root", str(repo), "--staged", "--json"])
    staged = json.loads(capsys.readouterr().out)
    assert staged_code == 2  # only the unknown staged file
    assert [f["path"] for f in staged["unsupported"]] == ["staged-only.xyz"]
    assert staged["checks"] == []

    unstaged_code = main(["plan", "--root", str(repo), "--unstaged", "--json"])
    unstaged = json.loads(capsys.readouterr().out)
    assert unstaged_code == 0  # only the python edit
    assert {c["command"] for c in unstaged["checks"]} == {"pytest", "ruff"}
    assert unstaged["unsupported"] == []


def test_default_mode_is_combined(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "staged-only.xyz", "x\n")
    _git(repo, "add", "staged-only.xyz")
    _write(repo, "src/base.py", "print('unstaged edit')\n")

    code = main(["plan", "--root", str(repo), "--json"])  # no mode flag -> combined

    report = json.loads(capsys.readouterr().out)
    # Combined sees BOTH the staged unknown and the unstaged python edit.
    assert code == 2
    assert {c["command"] for c in report["checks"]} == {"pytest", "ruff"}
    assert [f["path"] for f in report["unsupported"]] == ["staged-only.xyz"]


def test_ref_mode_against_prior_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "src/feature.py", "print('feat')\n")
    _git(repo, "add", "src/feature.py")
    _git(repo, "commit", "-q", "-m", "feature")

    code = main(["plan", "--root", str(repo), "--ref", "HEAD~1", "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert {c["command"] for c in report["checks"]} == {"pytest", "ruff"}


# ----------------------------------------------------------------------------------
# JSON machine seam + explain verb + run stub + no-verb.
# ----------------------------------------------------------------------------------


def test_json_report_carries_schema_version_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "src/base.py", "print('x')\n")

    code = main(["plan", "--root", str(repo), "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["schema_version"] == 1
    assert "descriptor_sha256" in report
    assert report["exit_status"] == 0


def test_explain_verb_renders_rationale(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "src/base.py", "print('x')\n")

    code = main(["explain", "--root", str(repo)])

    out = capsys.readouterr().out
    assert code == 0
    assert "Why each command runs" in out
    assert "matched path class 'python'" in out


def test_explain_verb_exits_two_on_unsupported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # explain shares plan's exit contract: an unsupported finding drives exit 2 here too.
    repo = _repo_with_descriptor(tmp_path)
    _write(repo, "unknown.xyz", "data\n")
    _git(repo, "add", "unknown.xyz")

    code = main(["explain", "--root", str(repo), "--staged"])

    out = capsys.readouterr().out
    assert code == 2
    assert "Unsupported" in out
    assert "unknown.xyz" in out


def test_descriptor_override_flag_loads_named_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # --descriptor points at a descriptor OUTSIDE the target root; it overrides the
    # auto-discovered .changed-check.toml.
    repo = _repo_with_descriptor(tmp_path, write_descriptor=False)  # no in-repo descriptor
    _write(repo, "src/base.py", "print('changed')\n")
    external = tmp_path / "external.toml"
    external.write_text(_DESCRIPTOR, encoding="utf-8")

    code = main(["plan", "--root", str(repo), "--descriptor", str(external), "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0  # discovery would have failed (no in-repo descriptor); override supplies it
    assert {check["command"] for check in report["checks"]} == {"pytest", "ruff"}


# ----------------------------------------------------------------------------------
# run verb: real execution through the production CLI entry point.
# ----------------------------------------------------------------------------------


def _run_descriptor(*, script: str) -> str:
    """A descriptor whose single ``runcmd`` maps to a fast, real interpreter invocation.

    ``argv`` is serialized with :func:`json.dumps` so an interpreter path containing
    backslashes (Windows) is a valid TOML basic-string array.
    """

    argv = json.dumps([sys.executable, "-c", script])
    return (
        "version = 1\n\n"
        "[commands.runcmd]\n"
        f"argv = {argv}\n"
        'cost = "fast"\n\n'
        "[path_classes]\n"
        'python = ["src/**/*.py"]\n\n'
        "[mappings]\n"
        'python = ["runcmd"]\n'
    )


def _repo_for_run(tmp_path: Path, *, script: str) -> Path:
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "src/base.py", "print('base')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _write(repo, ".changed-check.toml", _run_descriptor(script=script))
    _write(repo, "src/base.py", "print('changed')\n")  # unstaged edit -> maps to runcmd
    return repo


def test_run_executes_and_reports_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_for_run(tmp_path, script="import sys; sys.stdout.write('RAN-OK')")

    code = main(["run", "--root", str(repo), "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["schema_version"] == 1
    assert report["exit_status"] == 0
    (result,) = report["results"]
    assert result["command"] == "runcmd"
    assert result["exit_code"] == 0
    assert result["skipped"] is False
    assert result["timed_out"] is False
    assert result["stdout"] == "RAN-OK"


def test_run_exits_one_on_failing_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_for_run(tmp_path, script="import sys; sys.exit(5)")

    code = main(["run", "--root", str(repo), "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 1  # a failed check drives exit 1
    assert report["results"][0]["exit_code"] == 5


def test_run_exits_two_when_all_pass_but_unsupported_present(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_for_run(tmp_path, script="import sys; sys.stdout.write('ok')")
    _write(repo, "mystery.xyz", "data\n")  # matches no declared class -> unsupported
    _git(repo, "add", "mystery.xyz")  # stage it so the combined diff surfaces it

    code = main(["run", "--root", str(repo), "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 2  # passed, but unsupported findings present
    assert report["results"][0]["exit_code"] == 0
    assert [f["path"] for f in report["unsupported"]] == ["mystery.xyz"]


def test_run_skip_flag_records_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_for_run(tmp_path, script="import sys; sys.exit(9)")  # would FAIL if run

    code = main(["run", "--root", str(repo), "--skip", "runcmd", "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0  # skipped, so no failure
    (result,) = report["results"]
    assert result["skipped"] is True
    assert result["command"] == "runcmd"


def test_run_text_report_renders_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo_for_run(tmp_path, script="import sys; sys.stdout.write('hi')")

    code = main(["run", "--root", str(repo)])

    out = capsys.readouterr().out
    assert code == 0
    assert "Ran 1 check(s): 1 passed" in out
    assert "runcmd" in out


def test_run_on_missing_descriptor_exits_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path / "repo")  # a git repo with no .changed-check.toml
    code = main(["run", "--root", str(repo)])
    err = capsys.readouterr().err
    assert code == 3  # descriptor error, highest precedence
    assert ".changed-check.toml" in err


def test_run_refuses_symlink_escape_cwd_exit_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # End-to-end security refusal through the production CLI: a descriptor cwd that passes
    # the loader's pure-path check but is a symlink escaping the root is refused at run.
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "src/base.py", "print('base')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, repo / "link", target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover - privilege/platform gated
        pytest.skip("symlink creation not permitted on this platform")

    argv = json.dumps([sys.executable, "-c", "print('nope')"])
    descriptor = (
        "version = 1\n\n"
        "[commands.runcmd]\n"
        f"argv = {argv}\n"
        'cwd = "link"\n\n'  # validated relative name; real path escapes the root
        "[path_classes]\n"
        'python = ["src/**/*.py"]\n\n'
        "[mappings]\n"
        'python = ["runcmd"]\n'
    )
    _write(repo, ".changed-check.toml", descriptor)
    _write(repo, "src/base.py", "print('changed')\n")

    code = main(["run", "--root", str(repo)])
    err = capsys.readouterr().err
    assert code == 3
    assert "OUTSIDE the target root" in err


def test_no_verb_prints_help_and_exits_three(capsys: pytest.CaptureFixture[str]) -> None:
    code = main([])
    err = capsys.readouterr().err
    assert code == 3
    assert "changed-check" in err


def test_root_that_is_not_a_repo_is_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A directory that is not a git repo, no --descriptor: root resolves (it's a dir) but
    # descriptor discovery fails -> exit 3.
    plain = tmp_path / "plain"
    plain.mkdir()
    code = main(["plan", "--root", str(plain)])
    assert code == 3
