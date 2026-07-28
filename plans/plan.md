# Seed Plan: changed-check

<!-- decisions-applied: 2026-07-26 per dev/docs/plan-reviews/2026-07-25-utility/DECISIONS.md -->

## 1. What This Is

Proposal artifact: `../../docs/utility-project-proposal.html`

Changed Check is a local-first utility project that maps a Git change set to the narrowest
repository-native validation commands that are explicitly declared safe for those changes. It
shows the complete plan and rationale before execution, escalates shared/configuration changes,
and reports unsupported classifications instead of inventing confidence.

## 2. Existing Context

- Repositories in the workspace expose tests, lint, type checks, and builds through different files
  and conventions.
- The approved seed is `../../docs/seeds/seed_changed_check.md`.
- Changed Check is fully independent: it reads only the target repository's own
  `.changed-check.toml` descriptor (a file-format contract any repository can author), takes no
  build or import dependency on any other project, does not require Dev Observatory (the workspace
  control plane), and does not invent analyzers.
- Tripwire (a workspace command-preflight utility) may later consume the JSON plan output; that
  seam is the JSON format contract only. Changed Check works fully in isolation, and any
  substitute consumer speaking the same format works identically.

## 3. Scope

**In:** Python 3.12+ and uv; staged/unstaged/ref diff modes; versioned repository descriptor; path
classification; deterministic plan/run/explain; subprocess execution; text/JSON reports.

**Out:** installing tools, auto-fix, universal test-impact analysis, implicit success for unknown
files, and broad full-repository checks by default when narrower declared checks exist.

## 4. Impact Analysis

| File | Change Type | Reason | Verified |
|---|---|---|---|
| `plans/plan.md` | add | Canonical project plan | New project; no existing source |
| `../../docs/seeds/seed_changed_check.md` | read-only input | Approved seed and boundary | Read directly |
| `../../.claude/references/descriptor-contract.md` | read-only input | Existing command discovery conventions | Read directly; no schema modification planned |

No existing command descriptor is modified in v1; fixtures define the initial explicit contract.

## 5. New Components

- `src/changed_check/models.py`: change classes, check declarations, plan, and result shapes.

  ChangeRecord — the Step 2 → Step 3 contract. Fields listed here are contract-pinned; everything
  beyond them stays builder-decided in the build step:

  | Field | Type | Meaning |
  |---|---|---|
  | `path` | str | repo-root-relative, POSIX separators, case preserved |
  | `change_kind` | enum `A\|M\|D\|R` | added / modified / deleted / renamed |
  | `old_path` | str | present only when `change_kind` is `R` |
  | `origin` | enum `staged\|unstaged\|ref` | which diff mode produced the record |

  Records sort deterministically by `(path, origin)`; rename/delete evidence lives in
  `change_kind` + `old_path`.

- `src/changed_check/descriptor.py`: strict TOML descriptor loader and validator.
- `src/changed_check/changes.py`: Git diff collection and normalization.
- `src/changed_check/planner.py`: mapping and escalation engine.
- `src/changed_check/runner.py`: bounded subprocess execution.
- `src/changed_check/cli.py`: `plan`, `run`, and `explain`.

## 6. Design Decisions

**Explicit mappings beat heuristics.** File type may help classify, but a check runs only because the
repository descriptor maps a path class to a declared command.

**Unknown is visible.** Unmatched files and invalid descriptors produce unsupported findings and a
non-success exit, never an empty green plan.

**Plan before run.** Both text and JSON expose exact command, cwd, triggering files, escalation rule,
and estimated cost class before execution.

**Conservative escalation.** Shared configuration, dependency manifests, test infrastructure, and
descriptor changes map to broader declared checks through explicit rules.

**Target-root and descriptor discovery.** The target root defaults to the enclosing git root of
cwd, with `--root <path>` as the override; no enclosing repo and no `--root` is an explicit usage
error, never a heuristic fallback. The descriptor is the well-known `.changed-check.toml` at the
resolved target root, auto-discovered, with `--descriptor <path>` as the override; a missing
descriptor at the resolved root is an explicit error (exit 3). The dotted filename is this tool's
deliberate per-tool choice; no cross-tool filename family is implied.

**Descriptor shape (normative).** `docs/descriptor-reference.md` (Step 1) is the expanded
reference; this example is normative for table and field names:

```toml
version = 1                              # int; unknown versions fail explicitly

[commands.pytest]
argv = ["uv", "run", "pytest", "-q"]     # token list; executed with shell=False
cwd = "."                                # repo-relative; default "."
cost = "standard"                        # enum: fast | standard | slow (display-only)
timeout_seconds = 600                    # optional; default 600 when absent

[path_classes]
python = ["src/**/*.py", "tests/**/*.py"]
docs = ["docs/**", "*.md"]

[mappings]
python = ["pytest"]
docs = []                                # [] = explicitly no check for this class

[[escalation]]
when = "pyproject.toml"
run = ["pytest"]
```

`timeout_seconds` bounds each command's runtime (global default 600 s when absent); `cost` is
display-only and never sets the bound. A timed-out command is a failed check (exit 1) with the
timeout bound recorded in result evidence.

**Subprocess execution and trust boundary.** Commands are argv token lists executed with
`shell=False`; file names are never shell-interpolated. The descriptor is trusted repository code —
the same trust class as make or npm scripts — so running Changed Check against an untrusted
repository executes that repository's commands.

**Machine seam is the JSON format.** JSON plan and run reports carry integer `schema_version = 1`;
readers tolerate older report versions and refuse newer ones with an explicit error. Downstream
consumers (e.g. a preflight tool) bind to this format contract, never to Changed Check internals;
any substitute producer or consumer speaking the same format works identically.

## 7. Build Steps

<!-- autofix-applied: 2026-07-25 -->
### Step 1: Scaffold and define the repository descriptor
- **Problem:** Create the uv project and strict versioned TOML contract for commands, path classes, mappings, escalation, cwd, and cost class.
- **Type:** code
- **Issue:** #1
- **Flags:** --reviewers deep --isolation worktree
- **Produces:** scaffold, `models.py`, `descriptor.py`, `docs/descriptor-reference.md` (expanded descriptor reference; the §6 example stays normative for table and field names)
- **Done when:** valid descriptors parse; unknown versions, duplicate mappings, unsafe cwd, and malformed commands fail explicitly
- **Depends on:** none
- **Status:** DONE (2026-07-27)

<!-- autofix-applied: 2026-07-25 -->
### Step 2: Collect and classify Git changes
- **Problem:** Implement staged, unstaged, combined, and base-ref change collection with rename/delete handling and Windows path normalization.
- **Type:** code
- **Issue:** #2
- **Flags:** --reviewers deep --isolation worktree
- **Produces:** `changes.py`, temporary-repository fixtures
- **Done when:** all diff modes produce deterministic normalized change records and preserve rename/delete evidence
- **Depends on:** 1
- **Status:** DONE (2026-07-27)

<!-- autofix-applied: 2026-07-25 -->
### Step 3: Build plan and explanation output
- **Problem:** Resolve changed files through mappings, deduplicate commands, apply explicit escalation, and render exact rationale.
- **Type:** code
- **Issue:** #3
- **Flags:** --reviewers deep --isolation worktree
- **Produces:** `planner.py`, `changed-check plan/explain`, text and JSON output
- **Done when:** docs-only, isolated, shared, config, and unknown fixtures select the expected checks or visible unsupported state, and the process exit status follows the §10 exit-code contract
- **Depends on:** 1, 2
- **Status:** DONE (2026-07-27)

<!-- autofix-applied: 2026-07-25 -->
### Step 4: Execute declared checks safely
- **Problem:** Run the resolved plan from declared roots with bounded subprocess handling and complete result evidence.
- **Type:** code
- **Issue:** #4
- **Flags:** --reviewers deep --isolation worktree
- **Produces:** `runner.py`, `changed-check run`, execution reports
- **Done when:** exit codes, duration, stdout/stderr, skipped commands, and cwd are preserved; a failed check makes the run fail; a timed-out command fails its check with the timeout bound preserved in result evidence; the run's own exit status follows the §10 exit-code contract
- **Depends on:** 3
- **Status:** DONE (2026-07-27)

### Step 5: Validate narrowness and escalation end-to-end
- **Problem:** Exercise the production CLI against representative fixture repositories and compare selected checks with expected safe coverage.
- **Type:** code
- **Issue:** #5
- **Flags:** --reviewers code --isolation worktree
- **Produces:** end-to-end fixture matrix, `docs/authoring-descriptors.md`, and a real `.changed-check.toml` for changed-check's own repository (used by Step 6)
- **Done when:** narrow changes avoid unrelated checks, shared changes escalate, unknowns never pass, and every command is explainable
- **Depends on:** 4
- **Status:** DONE (2026-07-27)

### Step 6: Operator dogfood on a real change set
- **Problem:** Run the installed `changed-check` CLI (`plan` and `run`) against a real change set in changed-check's own repository, using the Step 5 descriptor, and confirm narrowness, escalation, and explainability on live substrate.
- **Type:** operator
- **Issue:** #6
- **Done when:** the operator confirms from observed output that narrow changes select only their mapped checks, shared/configuration changes escalate, and every planned command is explainable
- **Depends on:** 5

## 8. Risks and Open Questions

| Item | Risk | Mitigation |
|---|---|---|
| Missed indirect impact | Narrow plan is incomplete | Explicit shared-path escalation and unsupported state |
| Descriptor burden | Mappings become stale | Small schema, audit command, visible descriptor hash (sha256 of canonical descriptor bytes, surfaced in plan/report output) |
| Unsafe execution | Wrong cwd or command | Strict root resolution and exact pre-run plan |
| False optimization | Runtime falls but defects rise | Preserve full-check escape hatch and later measurement |

## 9. Testing Strategy

Use temporary Git repositories for every diff mode, table-driven descriptor fixtures, planner golden
tests, subprocess fixtures for pass/fail/timeout, deterministic JSON tests, and a real installed-CLI
smoke. The tool is one-shot; no autonomous observation phase is required.

## 10. Build and Run Contract

Bootstrap with Python 3.12+ and `uv sync --extra dev`. Quality gates are `uv run pytest -q`,
`uv run ruff check .`, and `uv run mypy --strict src`. The dev-run form is `uv run changed-check ...`;
there is no build/packaging step in v1 (local install only). The installed CLI entry point is
`changed-check`.

Target and descriptor resolution: the target root defaults to the enclosing git root of cwd, with
`--root <path>` as the override; no enclosing repo and no `--root` is an explicit usage error
(exit 3), never a heuristic fallback. The descriptor is auto-discovered as `.changed-check.toml`
at the resolved target root; `--descriptor <path>` overrides; a missing descriptor at the resolved
root is an explicit error (exit 3). Checks run only from `cwd` values declared in the descriptor,
resolved under the target root. Example invocation: `changed-check plan --root <path>
--descriptor <path>` (`--root`/`--descriptor` are normative; diff-mode and output-format flag
names are finalized by Step 3 against Step 2's diff-mode vocabulary).

Exit codes (this tool's own contract — the divergence from sibling utilities' exit maps is
deliberate; no cross-tool family is forced):

| Code | Meaning |
|---|---|
| 0 | all selected checks pass and no unsupported findings |
| 1 | at least one check failed (including timeouts) |
| 2 | checks passed but unsupported findings present |
| 3 | descriptor invalid or usage error |

Precedence when conditions co-occur: 3 > 1 > 2 > 0.

## Appendix: Decision Inventory

| ID | P/D | Choice | Status |
|---|---|---|---|
| P3 | P | Build Changed Check as an explicit standalone utility project | accepted |
| D1 | D | Use Python 3.12+, uv, argparse, pytest, Ruff, and mypy strict | accepted |
| D3 | D | Initialize a separate nested GitHub repository before build | accepted |
| D5 | D | Require explicit mappings and treat unknown changes as unsupported | accepted |

## Manual UAT

*Generated by /build-phase on 2026-07-27. Append-only; re-running the phase adds new items below, never modifies existing ones.*

### M1: Operator dogfood on a real change set
- **Source step:** Step 6 (from this plan's §7)
- **Issue:** #6
- **Commands to run:**
  ```powershell
  cd C:\Users\abero\dev\changed-check
  # make a small real change (edit a src file, a doc, and/or pyproject.toml), then:
  uv run changed-check plan --combined
  uv run changed-check explain --combined
  uv run changed-check run --combined
  ```
- **What you're looking for:**

  | Check | Expected outcome |
  |---|---|
  | narrow `src/**/*.py` change | selects only its mapped checks (pytest/ruff/mypy); no unrelated checks |
  | shared/config change (`pyproject.toml` / `.changed-check.toml` / `uv.lock`) | escalates to the full gate set |
  | docs-only change (`plans/*.md`, `docs/**`, any `**/*.md`) | no-check, clean (exit 0) |
  | an unknown/unmapped file | visible unsupported finding (exit 2), never green |
  | every planned command | explainable — `explain` names the mapping/escalation rule that selected it |
  | `run` on a passing tree | exit 0; a failing check | exit 1 with evidence |
