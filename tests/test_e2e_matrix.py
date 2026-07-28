"""End-to-end validation MATRIX driving the INSTALLED CLI through a real process.

Every case here shells out to the production entry point --
``python -m changed_check.cli`` (the exact ``main()`` the ``changed-check`` console
script calls) -- against a throwaway Git repository, and asserts the four Step-5
properties on live substrate through a real process boundary (real argv, real stdout,
real exit codes):

* **NARROWNESS** -- a narrow change (one python file, or one frontend file) selects ONLY
  its mapped checks and never an unrelated group's checks.
* **ESCALATION** -- a shared/config path, the descriptor itself, or a CI-infra file
  (none of which belong to any path class) ESCALATES to broad declared checks via the
  explicit ``[[escalation]]`` rule, and stays supported (never unsupported).
* **UNKNOWN NEVER PASSES** -- a file matching no class yields an unsupported finding and
  exit 2, never an empty green plan.
* **EXPLAINABILITY** -- every planned command is explainable: ``explain`` names the
  path class (mapping) or the ``when`` pattern (escalation) that selected it.

and the section-10 exit contract end-to-end: 0 (clean) / 1 (a check failed under ``run``)
/ 2 (unsupported present) / 3 (descriptor or usage error), including precedence 3 > 1 > 2.

The matrix descriptor is the on-disk fixture ``tests/fixtures/matrix.changed-check.toml``
(copied into each repo as ``.changed-check.toml``), so the real descriptor-on-disk load
path is exercised, not an in-memory shortcut.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_MATRIX_DESCRIPTOR = (_FIXTURES / "matrix.changed-check.toml").read_text(encoding="utf-8")

# The full set of every command the matrix descriptor can select (both groups).
_FULL_GATE = {"pytest", "ruff", "mypy", "frontend-build"}
_PYTHON_GATE = {"pytest", "ruff", "mypy"}


# ----------------------------------------------------------------------------------
# Repository + CLI-subprocess harness.
# ----------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True, text=True)


def _write(repo: Path, rel: str, text: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _matrix_repo(tmp_path: Path) -> Path:
    """A fresh Git repo with a committed baseline and the matrix descriptor (untracked).

    The descriptor is left UNTRACKED so it never appears in a diff by default (matching
    how an operator would keep it committed-but-unchanged); cases that want to exercise a
    descriptor change stage it explicitly.
    """

    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Changed Check Matrix")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    # Baseline tracked files across both groups so a later edit registers as a change.
    _write(repo, "src/pkg/core.py", "print('base')\n")
    _write(repo, "tests/test_core.py", "def test_x():\n    assert True\n")
    _write(repo, "web/app/main.ts", "export const x = 1;\n")
    _write(repo, "docs/notes.md", "# notes\n")
    _write(repo, "pyproject.toml", "[project]\nname = 'demo'\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "baseline")
    _write(repo, ".changed-check.toml", _MATRIX_DESCRIPTOR)  # untracked
    return repo


def _cli(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Invoke the installed CLI as a real subprocess against ``repo`` (via ``--root``).

    Uses ``sys.executable -m changed_check.cli`` -- the same ``main()`` the installed
    ``changed-check`` console script calls -- so this is the production entry point over a
    real process boundary (real exit code, real stdout).
    """

    return subprocess.run(
        [sys.executable, "-m", "changed_check.cli", *args, "--root", str(repo)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(repo),
    )


def _plan_json(repo: Path, *flags: str) -> tuple[int, dict[str, Any]]:
    proc = _cli(repo, "plan", "--json", *flags)
    assert proc.stdout, f"no stdout from plan; stderr={proc.stderr!r}"
    return proc.returncode, json.loads(proc.stdout)


def _selected_commands(report: dict[str, Any]) -> set[str]:
    return {check["command"] for check in report["checks"]}


# ----------------------------------------------------------------------------------
# The matrix: table-driven plan cases.
# ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanCase:
    """One end-to-end plan expectation: a repo mutation and the plan it must produce."""

    name: str
    mutate: Callable[[Path], None]
    expect_exit: int
    expect_commands: set[str]
    expect_unsupported: list[str] = field(default_factory=list)
    expect_no_check: list[str] = field(default_factory=list)


def _edit(rel: str, text: str) -> Callable[[Path], None]:
    """A mutation that edits an already-tracked file (registers as an unstaged change)."""

    return lambda repo: _write(repo, rel, text)


def _add_new(rel: str, text: str) -> Callable[[Path], None]:
    """A mutation that creates and STAGES a new file (untracked files are invisible to diff)."""

    def mutate(repo: Path) -> None:
        _write(repo, rel, text)
        _git(repo, "add", rel)

    return mutate


def _stage_descriptor(repo: Path) -> None:
    """Stage the descriptor itself so a descriptor change appears in the diff."""

    _git(repo, "add", ".changed-check.toml")


_PLAN_MATRIX: tuple[PlanCase, ...] = (
    # NARROWNESS: one python file -> ONLY the python gate; frontend-build must NOT appear.
    PlanCase(
        name="narrow-python",
        mutate=_edit("src/pkg/core.py", "print('changed')\n"),
        expect_exit=0,
        expect_commands=_PYTHON_GATE,
    ),
    # NARROWNESS (other direction): one frontend file -> ONLY frontend-build; no python gate.
    PlanCase(
        name="narrow-frontend",
        mutate=_edit("web/app/main.ts", "export const x = 2;\n"),
        expect_exit=0,
        expect_commands={"frontend-build"},
    ),
    # DOCS -> [] : clean no-check, exit 0, no unsupported.
    PlanCase(
        name="docs-no-check",
        mutate=_edit("docs/notes.md", "# edited\n"),
        expect_exit=0,
        expect_commands=set(),
        expect_no_check=["docs/notes.md"],
    ),
    # ESCALATION: shared config (in NO path class) -> full python gate; stays supported.
    PlanCase(
        name="escalate-config",
        mutate=_edit("pyproject.toml", "[project]\nname = 'demo2'\n"),
        expect_exit=0,
        expect_commands=_PYTHON_GATE,
    ),
    # ESCALATION: the descriptor itself -> the WIDEST set (both groups).
    PlanCase(
        name="escalate-descriptor",
        mutate=_stage_descriptor,
        expect_exit=0,
        expect_commands=_FULL_GATE,
    ),
    # ESCALATION: CI/test infra (in NO path class) -> full gate set.
    PlanCase(
        name="escalate-ci-infra",
        mutate=_add_new(".github/workflows/ci.yml", "name: ci\n"),
        expect_exit=0,
        expect_commands=_FULL_GATE,
    ),
    # UNKNOWN NEVER PASSES: a file matching no class -> unsupported + exit 2, no checks.
    PlanCase(
        name="unknown-never-passes",
        mutate=_add_new("LICENSE", "All rights reserved.\n"),
        expect_exit=2,
        expect_commands=set(),
        expect_unsupported=["LICENSE"],
    ),
)


@pytest.mark.parametrize("case", _PLAN_MATRIX, ids=lambda c: c.name)
def test_plan_matrix(tmp_path: Path, case: PlanCase) -> None:
    repo = _matrix_repo(tmp_path)
    case.mutate(repo)

    exit_code, report = _plan_json(repo)

    assert exit_code == case.expect_exit, f"{case.name}: exit {exit_code} != {case.expect_exit}"
    assert _selected_commands(report) == case.expect_commands, f"{case.name}: wrong checks"
    assert [f["path"] for f in report["unsupported"]] == case.expect_unsupported
    assert [f["path"] for f in report["no_check"]] == case.expect_no_check
    # The JSON's self-reported exit_status must equal the real process exit code.
    assert report["exit_status"] == exit_code


def test_narrowness_python_change_excludes_frontend(tmp_path: Path) -> None:
    """A python-only change must NEVER pull the unrelated frontend build (the core promise)."""

    repo = _matrix_repo(tmp_path)
    _write(repo, "src/pkg/core.py", "print('narrow')\n")

    _, report = _plan_json(repo)

    selected = _selected_commands(report)
    assert selected == _PYTHON_GATE
    assert "frontend-build" not in selected


def test_narrowness_frontend_change_excludes_python(tmp_path: Path) -> None:
    """A frontend-only change must NEVER pull the python gate."""

    repo = _matrix_repo(tmp_path)
    _write(repo, "web/app/main.ts", "export const y = 3;\n")

    _, report = _plan_json(repo)

    selected = _selected_commands(report)
    assert selected == {"frontend-build"}
    assert not (selected & _PYTHON_GATE)


# ----------------------------------------------------------------------------------
# EXPLAINABILITY: every planned command names the rule (mapping or escalation) that
# selected it.
# ----------------------------------------------------------------------------------


def test_explainability_every_command_names_its_rule(tmp_path: Path) -> None:
    """A mixed change (python edit + staged descriptor) -- every planned command in the
    ``explain`` output is attributed to a mapping path class or an escalation ``when``.
    """

    repo = _matrix_repo(tmp_path)
    _write(repo, "src/pkg/core.py", "print('mixed')\n")  # python mapping
    _git(repo, "add", ".changed-check.toml")  # descriptor escalation (widest)

    # The set of commands the run WILL contain, from the machine seam.
    _, report = _plan_json(repo)
    planned = _selected_commands(report)
    assert planned == _FULL_GATE  # python gate (mapping+escalation) + frontend (escalation)

    explain = _cli(repo, "explain")
    assert explain.returncode == 0
    text = explain.stdout

    # Both flavours of rationale are present.
    assert "matched path class 'python'" in text  # a mapping reason
    assert "escalation rule when='.changed-check.toml'" in text  # an escalation reason

    # Structural: EVERY planned command appears as an explained header with >= 1 reason.
    for command in planned:
        header = f"  {command}  (argv:"
        assert header in text, f"{command} has no explain header"
    # frontend-build was selected purely by escalation -- it must still be explained.
    frontend_block = text.split("frontend-build  (argv:", 1)[1]
    assert "escalation rule when='.changed-check.toml'" in frontend_block


def test_explainability_escalation_names_when_in_plan_text(tmp_path: Path) -> None:
    """The default ``plan`` text also surfaces the escalation rule that forced a check."""

    repo = _matrix_repo(tmp_path)
    _write(repo, "pyproject.toml", "[project]\nname = 'demo3'\n")  # escalation only

    proc = _cli(repo, "plan")

    assert proc.returncode == 0
    assert "escalated by: pyproject.toml" in proc.stdout


# ----------------------------------------------------------------------------------
# Section-10 exit contract end-to-end: 0 / 1 / 2 / 3, and full precedence 3 > 1 > 2
# (3 > 2 here; 1 > 2 and 3 > 1 in the run-based precedence tests below, which need a
# real failing check).
# ----------------------------------------------------------------------------------


def test_exit_zero_clean_python_plan(tmp_path: Path) -> None:
    repo = _matrix_repo(tmp_path)
    _write(repo, "src/pkg/core.py", "print('ok')\n")
    exit_code, _ = _plan_json(repo)
    assert exit_code == 0


def test_exit_two_unsupported_present(tmp_path: Path) -> None:
    repo = _matrix_repo(tmp_path)
    _write(repo, "LICENSE", "x\n")
    _git(repo, "add", "LICENSE")
    exit_code, report = _plan_json(repo)
    assert exit_code == 2
    assert report["unsupported"]  # non-empty -- never an empty green


def test_exit_three_missing_descriptor(tmp_path: Path) -> None:
    repo = _matrix_repo(tmp_path)
    (repo / ".changed-check.toml").unlink()  # remove the descriptor
    _write(repo, "src/pkg/core.py", "print('x')\n")
    proc = _cli(repo, "plan")
    assert proc.returncode == 3
    assert ".changed-check.toml" in proc.stderr


def test_exit_three_usage_error(tmp_path: Path) -> None:
    repo = _matrix_repo(tmp_path)
    proc = _cli(repo, "plan", "--nonsense-flag")
    assert proc.returncode == 3  # remapped from argparse's default 2


def test_exit_three_outranks_unsupported(tmp_path: Path) -> None:
    """Precedence 3 > 2: an invalid descriptor wins over a would-be unsupported finding."""

    repo = _matrix_repo(tmp_path)
    _write(repo, ".changed-check.toml", "version = 2\n")  # unsupported version -> exit 3
    _write(repo, "LICENSE", "x\n")
    _git(repo, "add", "LICENSE")  # would be exit 2 on its own
    proc = _cli(repo, "plan")
    assert proc.returncode == 3


# ----------------------------------------------------------------------------------
# Exit 0 / 1 require real execution: a run-matrix descriptor with real interpreter
# commands, driven through the installed CLI's ``run`` verb.
# ----------------------------------------------------------------------------------


def _run_repo(tmp_path: Path, *, script: str) -> Path:
    """A repo whose single python-mapped command is a real (fast) interpreter call."""

    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Changed Check Run")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, "src/base.py", "print('base')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    argv = json.dumps([sys.executable, "-c", script])
    _write(
        repo,
        ".changed-check.toml",
        "version = 1\n\n"
        "[commands.check]\n"
        f"argv = {argv}\n"
        'cost = "fast"\n\n'
        "[path_classes]\n"
        'python = ["src/**/*.py"]\n\n'
        "[mappings]\n"
        'python = ["check"]\n',
    )
    _write(repo, "src/base.py", "print('changed')\n")  # unstaged python edit -> maps to check
    return repo


def test_exit_zero_run_all_pass(tmp_path: Path) -> None:
    repo = _run_repo(tmp_path, script="import sys; sys.stdout.write('RAN')")
    proc = _cli(repo, "run", "--json")
    report = json.loads(proc.stdout)
    assert proc.returncode == 0
    assert report["results"][0]["exit_code"] == 0
    assert report["results"][0]["stdout"] == "RAN"


def test_exit_one_run_check_failed(tmp_path: Path) -> None:
    repo = _run_repo(tmp_path, script="import sys; sys.exit(7)")
    proc = _cli(repo, "run", "--json")
    report = json.loads(proc.stdout)
    assert proc.returncode == 1  # a failed check drives exit 1
    assert report["results"][0]["exit_code"] == 7


def test_exit_one_failed_check_outranks_unsupported(tmp_path: Path) -> None:
    """Precedence 1 > 2: a FAILED check outranks a present unsupported finding under ``run``.

    The run has BOTH a would-be exit-2 cause (an unsupported file) AND a would-be exit-1
    cause (a check that exits non-zero); section 10 puts 1 above 2, so the process exits 1.
    """

    repo = _run_repo(tmp_path, script="import sys; sys.exit(7)")  # the mapped check fails
    _write(repo, "unknown.xyz", "data\n")  # matches no class -> unsupported (an exit-2 cause)
    _git(repo, "add", "unknown.xyz")

    proc = _cli(repo, "run", "--json")
    report = json.loads(proc.stdout)

    assert proc.returncode == 1  # 1 (a failed check) wins over 2 (unsupported present)
    assert report["results"][0]["exit_code"] == 7  # the check really ran and failed
    # ...and the exit-2 cause (the unsupported finding) was genuinely present in the same run.
    assert [f["path"] for f in report["unsupported"]] == ["unknown.xyz"]


def test_exit_three_descriptor_error_outranks_failed_check(tmp_path: Path) -> None:
    """Precedence 3 > 1: an invalid descriptor outranks a check that would fail under ``run``.

    The staged change would map to a failing check, but the on-disk descriptor is invalid,
    so planning itself errors (exit 3) before any check executes -- the descriptor error
    dominates the would-be exit-1 check failure.
    """

    repo = _run_repo(tmp_path, script="import sys; sys.exit(7)")  # a check that WOULD fail
    _write(repo, ".changed-check.toml", "version = 2\n")  # unsupported version -> exit 3

    proc = _cli(repo, "run")

    assert proc.returncode == 3  # 3 (descriptor error) wins over 1 (the would-fail check)
    assert "version" in proc.stderr  # the descriptor error, not a check-failure report


# ----------------------------------------------------------------------------------
# Faithfulness: the ACTUAL installed `changed-check` console script (not just `-m`).
# ----------------------------------------------------------------------------------


def _console_script() -> Path | None:
    """Locate the installed ``changed-check`` console script next to the interpreter."""

    bindir = Path(sys.executable).parent
    for candidate in (bindir / "changed-check.exe", bindir / "changed-check"):
        if candidate.is_file():
            return candidate
    return None


def test_installed_console_script_runs_and_plans(tmp_path: Path) -> None:
    """The real ``changed-check`` entry point (console script) plans a narrow change."""

    script = _console_script()
    if script is None:  # pragma: no cover - install-layout dependent
        pytest.skip("changed-check console script not found next to the interpreter")

    repo = _matrix_repo(tmp_path)
    _write(repo, "src/pkg/core.py", "print('via console script')\n")

    proc = subprocess.run(
        [str(script), "plan", "--json", "--root", str(repo)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(repo),
    )

    assert proc.returncode == 0
    report = json.loads(proc.stdout)
    assert _selected_commands(report) == _PYTHON_GATE
