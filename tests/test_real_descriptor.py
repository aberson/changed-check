"""Validate changed-check's OWN ``.changed-check.toml`` (the dogfood descriptor).

Step 6 runs the installed CLI against this repo using the descriptor committed at the
repo root. Before that operator step, this test proves the descriptor (a) loads clean
under Step 1's strict validator and (b) plans SANELY against changed-check's real
structure -- a python change selects the full gate, a docs change (markdown at ANY depth)
is a clean no-check, a test-fixture change runs pytest only, a pyproject.toml / uv.lock /
descriptor change escalates to the full gate, and an unclassified file is visibly
unsupported (never a green plan).

The plan is built in-process (``load_descriptor`` + ``build_plan`` over synthetic
:class:`ChangeRecord`\\ s) so it is deterministic and needs no Git repository; the
subprocess/live-substrate faithfulness is covered by ``test_e2e_matrix.py``.
"""

from __future__ import annotations

from pathlib import Path

from changed_check.descriptor import load_descriptor
from changed_check.models import ChangeKind, ChangeRecord, Descriptor, Origin, Plan
from changed_check.planner import build_plan, plan_exit_code

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REAL_DESCRIPTOR = _REPO_ROOT / ".changed-check.toml"

_FULL_GATE = {"pytest", "ruff", "mypy"}


def _load() -> Descriptor:
    return load_descriptor(_REAL_DESCRIPTOR)


def _plan_for(*paths: str) -> Plan:
    descriptor = _load()
    changes = [
        ChangeRecord(path=path, change_kind=ChangeKind.MODIFIED, origin=Origin.UNSTAGED)
        for path in paths
    ]
    return build_plan(descriptor=descriptor, changes=changes)


def _commands(plan: Plan) -> set[str]:
    return {check.command.name for check in plan.checks}


def test_real_descriptor_exists_at_repo_root() -> None:
    assert _REAL_DESCRIPTOR.is_file(), f"missing dogfood descriptor at {_REAL_DESCRIPTOR}"


def test_real_descriptor_is_valid() -> None:
    """It parses + passes strict validation, and declares the three real gates + version 1."""

    descriptor = _load()
    assert descriptor.version == 1
    assert set(descriptor.commands) == _FULL_GATE
    assert descriptor.commands["pytest"].argv == ("uv", "run", "pytest", "-q")
    assert descriptor.commands["ruff"].argv == ("uv", "run", "ruff", "check", ".")
    assert descriptor.commands["mypy"].argv == ("uv", "run", "mypy", "--strict", "src")


def test_real_descriptor_python_change_selects_full_gate() -> None:
    plan = _plan_for("src/changed_check/planner.py")
    assert _commands(plan) == _FULL_GATE
    assert plan.unsupported == ()
    assert plan.no_check == ()
    assert plan_exit_code(plan) == 0


def test_real_descriptor_tests_change_selects_full_gate() -> None:
    plan = _plan_for("tests/test_planner.py")
    assert _commands(plan) == _FULL_GATE
    assert plan.unsupported == ()


def test_real_descriptor_docs_change_is_clean_no_check() -> None:
    """A docs-only change is explicitly no-check (exit 0), not unsupported."""

    plan = _plan_for("docs/authoring-descriptors.md")
    assert _commands(plan) == set()
    assert [f.path for f in plan.no_check] == ["docs/authoring-descriptors.md"]
    assert plan.unsupported == ()
    assert plan_exit_code(plan) == 0


def test_real_descriptor_top_level_readme_is_no_check() -> None:
    plan = _plan_for("README.md")
    assert [f.path for f in plan.no_check] == ["README.md"]
    assert plan.unsupported == ()


def test_real_descriptor_nested_markdown_is_no_check() -> None:
    """Nested markdown (e.g. ``plans/plan.md``) matches ``**/*.md`` -> clean no-check.

    The ``docs`` class globs markdown at any depth, so a nested doc is a clean no-check
    (exit 0), never a spurious unsupported finding during the operator's Step-6 dogfood.
    """

    plan = _plan_for("plans/plan.md")
    assert _commands(plan) == set()
    assert [f.path for f in plan.no_check] == ["plans/plan.md"]
    assert plan.unsupported == ()
    assert plan_exit_code(plan) == 0


def test_real_descriptor_fixture_change_selects_pytest_only() -> None:
    """A test-fixture change runs pytest ONLY (not the linters) and stays supported.

    Fixtures under ``tests/`` are data the suite consumes, so the ``fixtures`` class maps
    to just ``pytest`` -- a narrowness exemplar, and it keeps the descriptor's own test
    fixtures from reading as unsupported during the dogfood.
    """

    plan = _plan_for("tests/fixtures/matrix.changed-check.toml")
    assert _commands(plan) == {"pytest"}
    assert plan.unsupported == ()
    assert plan.no_check == ()
    assert plan_exit_code(plan) == 0


def test_real_descriptor_pyproject_change_escalates_full_gate() -> None:
    """pyproject.toml is in NO mapped-to-a-command class -- escalation makes it supported."""

    plan = _plan_for("pyproject.toml")
    assert _commands(plan) == _FULL_GATE
    assert plan.unsupported == ()
    assert plan_exit_code(plan) == 0


def test_real_descriptor_self_change_escalates_full_gate() -> None:
    plan = _plan_for(".changed-check.toml")
    assert _commands(plan) == _FULL_GATE
    assert plan.unsupported == ()


def test_real_descriptor_lockfile_change_escalates_full_gate() -> None:
    """A uv.lock change means dependencies moved -> escalate to the full gate (never green-unknown).

    A lockfile belongs to no path class; the ``when = "uv.lock"`` escalation makes it a
    supported, broad plan (like pyproject.toml) rather than an unsupported finding.
    """

    plan = _plan_for("uv.lock")
    assert _commands(plan) == _FULL_GATE
    assert plan.unsupported == ()
    assert plan_exit_code(plan) == 0


def test_real_descriptor_unknown_file_is_unsupported() -> None:
    """A genuinely unclassified file (no class, no escalation) is visibly unsupported -> exit 2.

    The "unknown never passes" safety net still holds: a file matching no path class and no
    escalation rule surfaces as an unsupported finding rather than an empty green plan.
    """

    plan = _plan_for("unknown.xyz")
    assert _commands(plan) == set()
    assert [f.path for f in plan.unsupported] == ["unknown.xyz"]
    assert plan_exit_code(plan) == 2


def test_real_descriptor_mixed_change_unions_and_stays_supported() -> None:
    """A python edit + a pyproject change together -> the full gate, no unsupported."""

    plan = _plan_for("src/changed_check/cli.py", "pyproject.toml")
    assert _commands(plan) == _FULL_GATE
    assert plan.unsupported == ()
    assert plan_exit_code(plan) == 0
