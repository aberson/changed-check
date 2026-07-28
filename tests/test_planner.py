"""Tests for the mapping + escalation engine and its text/JSON rendering.

The engine is pure (no git, no filesystem), so these tests construct
:class:`ChangeRecord`\\ s directly and load descriptors from TOML text. They cover the
five Step-3 scenarios (docs-only, isolated, shared/config escalation, unknown, and the
exit-code contract), plus deduplication, multi-class union, deleted/renamed matching,
and deterministic JSON goldens. The end-to-end CLI + real-git exit-code contract lives in
``test_cli.py``.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from changed_check.descriptor import load_descriptor
from changed_check.models import (
    ChangeKind,
    ChangeRecord,
    Descriptor,
    Origin,
    Plan,
    SelectionKind,
)
from changed_check.planner import (
    _compile_glob,
    build_plan,
    plan_exit_code,
    plan_to_dict,
    render_explain_text,
    render_plan_text,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _load_fixture() -> Descriptor:
    return load_descriptor(FIXTURES / "planner.changed-check.toml")


def _load_text(tmp_path: Path, body: str) -> Descriptor:
    path = tmp_path / ".changed-check.toml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return load_descriptor(path)


def _change(path: str, kind: ChangeKind = ChangeKind.MODIFIED, **kw: str) -> ChangeRecord:
    return ChangeRecord(path=path, change_kind=kind, origin=Origin.STAGED, **kw)


def _commands(plan: Plan) -> list[str]:
    return [check.command.name for check in plan.checks]


# ----------------------------------------------------------------------------------
# Glob matching (the `**` recursive matcher).
# ----------------------------------------------------------------------------------


def test_single_star_stays_within_a_segment() -> None:
    matcher = _compile_glob("*.md")
    assert matcher.match("README.md")
    assert matcher.match("CHANGES.md")
    assert matcher.match("docs/guide.md") is None  # '*' never crosses '/'


def test_double_star_prefix_matches_everything_under_dir() -> None:
    matcher = _compile_glob("docs/**")
    assert matcher.match("docs/guide.md")
    assert matcher.match("docs/sub/deep/x.rst")
    assert matcher.match("docs") is None  # the directory itself is not a file under it


def test_double_star_middle_matches_zero_or_more_dirs() -> None:
    matcher = _compile_glob("src/**/*.py")
    assert matcher.match("src/a.py")  # zero intermediate dirs
    assert matcher.match("src/pkg/mod.py")  # one
    assert matcher.match("src/pkg/deep/mod.py")  # many
    assert matcher.match("src/a.txt") is None
    assert matcher.match("tests/a.py") is None


def test_question_mark_matches_one_non_separator() -> None:
    matcher = _compile_glob("v?.txt")
    assert matcher.match("v1.txt")
    assert matcher.match("v12.txt") is None
    assert matcher.match("v/.txt") is None


def test_char_class_and_negation() -> None:
    assert _compile_glob("[abc].py").match("a.py")
    assert _compile_glob("[abc].py").match("d.py") is None
    assert _compile_glob("[!abc].py").match("d.py")
    assert _compile_glob("[!abc].py").match("a.py") is None


def test_dot_is_literal_not_wildcard() -> None:
    # A regex-naive translation would let '.' match any char; it must be literal.
    assert _compile_glob("a.py").match("axpy") is None
    assert _compile_glob("a.py").match("a.py")


def test_compile_glob_is_memoized() -> None:
    # lru_cache: the same pattern yields the identical compiled object (compiled once).
    assert _compile_glob("src/**/*.py") is _compile_glob("src/**/*.py")


# ----------------------------------------------------------------------------------
# Scenario: ISOLATED (narrow) — only the mapped check, nothing unrelated.
# ----------------------------------------------------------------------------------


def test_isolated_python_change_selects_only_python_checks() -> None:
    plan = build_plan(descriptor=_load_fixture(), changes=[_change("src/pkg/mod.py")])

    assert _commands(plan) == ["pytest", "ruff"]  # sorted by command name
    assert plan.no_check == ()
    assert plan.unsupported == ()
    assert plan_exit_code(plan) == 0
    # Narrowness: the app-build command (a different class) is NOT pulled in.
    assert "app-build" not in _commands(plan)


def test_isolated_app_change_selects_only_app_build_with_subdir_cwd() -> None:
    plan = build_plan(descriptor=_load_fixture(), changes=[_change("packages/app/src/main.py")])

    assert _commands(plan) == ["app-build"]
    (check,) = plan.checks
    assert check.command.cwd == "packages/app"  # resolved (declared) subdir cwd
    assert check.command.argv == ("uv", "build")
    assert plan_exit_code(plan) == 0


# ----------------------------------------------------------------------------------
# Scenario: DOCS-ONLY — a class mapped to [] is a clean, visible no-check (exit 0).
# ----------------------------------------------------------------------------------


def test_docs_only_change_is_clean_no_check_not_unsupported() -> None:
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("docs/guide.md"), _change("README.md")],
    )

    assert plan.checks == ()  # no command runs
    assert plan.unsupported == ()  # a [] mapping is explicit, NOT unknown
    assert {finding.path for finding in plan.no_check} == {"docs/guide.md", "README.md"}
    assert plan.no_check[0].classes == ("docs",)
    assert plan_exit_code(plan) == 0  # clean green


# ----------------------------------------------------------------------------------
# Scenario: SHARED / CONFIG — escalation pulls in broader declared checks.
# ----------------------------------------------------------------------------------


def test_shared_config_change_escalates_to_broader_checks() -> None:
    plan = build_plan(descriptor=_load_fixture(), changes=[_change("pyproject.toml")])

    assert _commands(plan) == ["pytest", "ruff"]  # forced by the escalation rule
    assert plan.unsupported == ()  # escalation makes the config change supported
    # The rationale attributes every trigger to the escalation rule, not a path class.
    pytest_check = next(c for c in plan.checks if c.command.name == "pytest")
    (trigger,) = pytest_check.triggers
    assert trigger.kind is SelectionKind.ESCALATION
    assert trigger.rule == "pyproject.toml"
    assert trigger.path == "pyproject.toml"


def test_escalation_only_rule_with_empty_run_is_visible_no_check(tmp_path: Path) -> None:
    # A path that matches NO path class but hits an escalation rule whose `run` list is
    # empty is a visible, supported no-check (exit 0) — never an unsupported finding.
    descriptor = _load_text(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        [path_classes]
        python = ["src/**/*.py"]
        [mappings]
        python = ["pytest"]
        [[escalation]]
        when = "CHANGELOG.md"
        run = []
        """,
    )
    plan = build_plan(descriptor=descriptor, changes=[_change("CHANGELOG.md")])

    assert plan.checks == ()
    assert plan.unsupported == ()  # matched an escalation rule -> supported, not unknown
    assert [finding.path for finding in plan.no_check] == ["CHANGELOG.md"]
    assert plan.no_check[0].classes == ("escalation:CHANGELOG.md",)
    assert plan_exit_code(plan) == 0


# ----------------------------------------------------------------------------------
# Scenario: UNKNOWN — an unmatched file is a visible unsupported finding (exit 2).
# ----------------------------------------------------------------------------------


def test_unknown_file_is_unsupported_and_never_green() -> None:
    plan = build_plan(descriptor=_load_fixture(), changes=[_change("assets/logo.bin")])

    assert plan.checks == ()
    assert plan.no_check == ()
    assert [finding.path for finding in plan.unsupported] == ["assets/logo.bin"]
    assert plan_exit_code(plan) == 2  # unsupported present -> never an empty green 0


def test_unknown_alongside_supported_still_flips_exit_to_two() -> None:
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("src/a.py"), _change("mystery.dat")],
    )

    assert _commands(plan) == ["pytest", "ruff"]  # the python change is still planned
    assert [f.path for f in plan.unsupported] == ["mystery.dat"]
    assert plan_exit_code(plan) == 2  # any unsupported -> 2


# ----------------------------------------------------------------------------------
# Deduplication — one command, many triggering files / reasons.
# ----------------------------------------------------------------------------------


def test_same_command_from_many_files_appears_once_with_all_triggers() -> None:
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("src/a.py"), _change("src/b.py"), _change("tests/test_a.py")],
    )

    # pytest appears exactly ONCE despite three triggering files.
    pytest_checks = [c for c in plan.checks if c.command.name == "pytest"]
    assert len(pytest_checks) == 1
    assert pytest_checks[0].triggering_files == ("src/a.py", "src/b.py", "tests/test_a.py")


def test_command_deduped_across_mapping_and_escalation() -> None:
    # src/a.py -> mapping(python) -> pytest; pyproject.toml -> escalation -> pytest.
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("src/a.py"), _change("pyproject.toml")],
    )

    pytest_check = next(c for c in plan.checks if c.command.name == "pytest")
    kinds = {(t.path, t.kind) for t in pytest_check.triggers}
    assert kinds == {
        ("src/a.py", SelectionKind.MAPPING),
        ("pyproject.toml", SelectionKind.ESCALATION),
    }
    assert pytest_check.triggering_files == ("pyproject.toml", "src/a.py")


def test_combined_origins_collapse_to_one_matched_path(tmp_path: Path) -> None:
    descriptor = _load_text(
        tmp_path,
        """
        version = 1
        [commands.pytest]
        argv = ["pytest"]
        [path_classes]
        python = ["**/*.py"]
        [mappings]
        python = ["pytest"]
        """,
    )
    # Same path in two origins (as `combined` mode produces) -> one trigger, not two.
    plan = build_plan(
        descriptor=descriptor,
        changes=[
            ChangeRecord(path="a.py", change_kind=ChangeKind.MODIFIED, origin=Origin.STAGED),
            ChangeRecord(path="a.py", change_kind=ChangeKind.MODIFIED, origin=Origin.UNSTAGED),
        ],
    )
    (check,) = plan.checks
    assert check.triggering_files == ("a.py",)
    assert len(check.triggers) == 1


# ----------------------------------------------------------------------------------
# Multi-class union + match-precedence documentation.
# ----------------------------------------------------------------------------------


def test_path_matching_multiple_classes_unions_their_commands(tmp_path: Path) -> None:
    descriptor = _load_text(
        tmp_path,
        """
        version = 1
        [commands.lint]
        argv = ["lint"]
        [commands.typecheck]
        argv = ["typecheck"]
        [path_classes]
        anypy = ["**/*.py"]
        srcfiles = ["src/**"]
        [mappings]
        anypy = ["lint"]
        srcfiles = ["typecheck"]
        """,
    )
    plan = build_plan(descriptor=descriptor, changes=[_change("src/a.py")])

    # src/a.py matches BOTH classes -> union of both mapped commands (no first-wins).
    assert _commands(plan) == ["lint", "typecheck"]
    lint_check = next(c for c in plan.checks if c.command.name == "lint")
    typecheck_check = next(c for c in plan.checks if c.command.name == "typecheck")
    assert lint_check.triggers[0].rule == "anypy"
    assert typecheck_check.triggers[0].rule == "srcfiles"


# ----------------------------------------------------------------------------------
# Deleted / renamed paths still match (pure-string, filesystem-free).
# ----------------------------------------------------------------------------------


def test_deleted_python_file_still_selects_its_check() -> None:
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("src/gone.py", kind=ChangeKind.DELETED)],
    )
    assert _commands(plan) == ["pytest", "ruff"]


def test_renamed_file_matches_on_new_path() -> None:
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("src/new.py", kind=ChangeKind.RENAMED, old_path="docs/old.md")],
    )
    # New path (src/new.py) is python -> pytest/ruff; the old docs path is not re-checked.
    assert _commands(plan) == ["pytest", "ruff"]


# ----------------------------------------------------------------------------------
# Empty change set.
# ----------------------------------------------------------------------------------


def test_empty_change_set_is_clean_and_green() -> None:
    plan = build_plan(descriptor=_load_fixture(), changes=[])
    assert plan.checks == ()
    assert plan.no_check == ()
    assert plan.unsupported == ()
    assert plan_exit_code(plan) == 0


# ----------------------------------------------------------------------------------
# Determinism + JSON golden (schema_version = 1).
# ----------------------------------------------------------------------------------


def test_build_plan_is_order_independent_and_deterministic() -> None:
    descriptor = _load_fixture()
    changes = [_change("src/b.py"), _change("pyproject.toml"), _change("src/a.py")]
    first = plan_to_dict(build_plan(descriptor=descriptor, changes=changes))
    second = plan_to_dict(build_plan(descriptor=descriptor, changes=list(reversed(changes))))
    assert first == second


def test_json_report_is_exact_golden() -> None:
    descriptor = _load_fixture()
    changes = [
        _change("src/a.py"),
        _change("docs/guide.md"),
        _change("pyproject.toml"),
        _change("weird.xyz"),
    ]
    report = plan_to_dict(build_plan(descriptor=descriptor, changes=changes))

    assert report == {
        "schema_version": 1,
        "descriptor_sha256": descriptor.sha256,
        "exit_status": 2,  # unsupported (weird.xyz) present
        "checks": [
            {
                "command": "pytest",
                "argv": ["uv", "run", "pytest", "-q"],
                "cwd": ".",
                "cost": "standard",
                "timeout_seconds": 600,
                "triggering_files": ["pyproject.toml", "src/a.py"],
                "reasons": [
                    {"path": "pyproject.toml", "kind": "escalation", "rule": "pyproject.toml"},
                    {"path": "src/a.py", "kind": "mapping", "rule": "python"},
                ],
            },
            {
                "command": "ruff",
                "argv": ["uv", "run", "ruff", "check", "."],
                "cwd": ".",
                "cost": "fast",
                "timeout_seconds": 600,
                "triggering_files": ["pyproject.toml", "src/a.py"],
                "reasons": [
                    {"path": "pyproject.toml", "kind": "escalation", "rule": "pyproject.toml"},
                    {"path": "src/a.py", "kind": "mapping", "rule": "python"},
                ],
            },
        ],
        "no_check": [{"path": "docs/guide.md", "classes": ["docs"]}],
        "unsupported": [
            {"path": "weird.xyz", "reason": "no declared path class matches this path"}
        ],
    }


def test_json_exit_status_is_zero_when_clean() -> None:
    report = plan_to_dict(build_plan(descriptor=_load_fixture(), changes=[_change("src/a.py")]))
    assert report["exit_status"] == 0
    assert report["unsupported"] == []


# ----------------------------------------------------------------------------------
# Text + explain rendering.
# ----------------------------------------------------------------------------------


def test_plan_text_shows_argv_cwd_cost_and_triggers() -> None:
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("packages/app/src/main.py")],
    )
    text = render_plan_text(plan)
    assert "app-build" in text
    assert "uv build" in text  # exact argv
    assert "cwd: packages/app" in text  # resolved (declared) cwd
    assert "[slow]" in text  # cost class
    assert "packages/app/src/main.py" in text  # triggering file
    assert plan.descriptor_sha256 in text


def test_plan_text_shows_escalation_rule_attribution() -> None:
    # Section 6 "Plan before run" requires the escalation rule in BOTH text and JSON.
    # An escalated check must name its forcing rule in the plan TEXT, not only in explain.
    plan = build_plan(descriptor=_load_fixture(), changes=[_change("pyproject.toml")])
    text = render_plan_text(plan)
    assert "escalated by: pyproject.toml" in text


def test_plan_text_omits_escalation_line_for_mapping_only_checks() -> None:
    # A purely mapping-selected check carries no escalation attribution line.
    plan = build_plan(descriptor=_load_fixture(), changes=[_change("src/pkg/mod.py")])
    text = render_plan_text(plan)
    assert "escalated by:" not in text


def test_plan_text_marks_unsupported_and_no_check_sections() -> None:
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("docs/x.md"), _change("weird.xyz")],
    )
    text = render_plan_text(plan)
    assert "No check declared (1)" in text
    assert "UNSUPPORTED" in text
    assert "weird.xyz" in text


def test_explain_text_gives_per_file_reason() -> None:
    plan = build_plan(
        descriptor=_load_fixture(),
        changes=[_change("src/a.py"), _change("pyproject.toml"), _change("weird.xyz")],
    )
    explain = render_explain_text(plan)
    assert "matched path class 'python'" in explain
    assert "escalation rule when='pyproject.toml'" in explain
    assert "weird.xyz" in explain
    assert "drives exit 2" in explain
