# changed-check

A local-first utility that maps a Git change set to the **narrowest** repository-native validation
commands explicitly declared safe for those changes. It shows the complete plan and rationale
before execution, escalates shared/configuration changes, and reports *unsupported* classifications
instead of inventing confidence.

## Stack

| Tool | Why |
|---|---|
| Python 3.12+ | Implementation language |
| uv | Environment + dependency management |
| argparse | CLI |
| pytest | Temp-repo, descriptor, planner, and subprocess tests |
| Ruff | Lint + format |
| mypy (strict) | Static typing |

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)

## Setup

```bash
uv sync --extra dev
uv run pytest -q
uv run ruff check .
uv run mypy --strict src
```

## Usage

```bash
changed-check plan     # show the narrowest declared checks for the current change set
changed-check explain  # rationale: exact command, cwd, triggering files, escalation, cost class
changed-check run      # execute the resolved plan with bounded subprocesses
```

Target root defaults to the enclosing git root of cwd (`--root <path>` override); the descriptor is
auto-discovered as `.changed-check.toml` at that root (`--descriptor <path>` override). A missing
descriptor is an explicit error (exit 3), never a heuristic fallback.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | all selected checks pass and no unsupported findings |
| 1 | at least one check failed (including timeouts) |
| 2 | checks passed but unsupported findings present |
| 3 | descriptor invalid or usage error |

Precedence when conditions co-occur: `3 > 1 > 2 > 0`.

## Descriptor (`.changed-check.toml`)

```toml
version = 1

[commands.pytest]
argv = ["uv", "run", "pytest", "-q"]   # token list; executed with shell=False
cwd = "."                              # repo-relative; default "."
cost = "standard"                      # fast | standard | slow (display-only)
timeout_seconds = 600                  # optional; default 600 when absent

[path_classes]
python = ["src/**/*.py", "tests/**/*.py"]
docs = ["docs/**", "*.md"]

[mappings]
python = ["pytest"]
docs = []                              # [] = explicitly no check for this class

[[escalation]]
when = "pyproject.toml"
run = ["pytest"]
```

## Design decisions

- **Explicit mappings beat heuristics.** A check runs only because the descriptor maps a path class
  to a declared command.
- **Unknown is visible.** Unmatched files and invalid descriptors produce unsupported findings and a
  non-success exit — never an empty green plan.
- **Plan before run.** Both text and JSON expose exact command, cwd, triggering files, escalation
  rule, and estimated cost class before execution.
- **Trust boundary.** Commands are argv token lists run with `shell=False` (no shell interpolation of
  filenames). The descriptor is *trusted repository code* — running against an untrusted repo
  executes that repo's commands.

  > **Environment inheritance — read before running against an unfamiliar repo.** `changed-check run`
  > executes the repository's declared commands **with your full environment inherited** — the same
  > `PATH`, virtualenv, and **every environment variable in your shell, including any secrets** (API
  > tokens, cloud credentials). This is deliberate: real checks need `PATH`/venv/etc., exactly like
  > `make` or an `npm` script. It also means **only run descriptors you trust**, the same rule you
  > already apply to `make`/`npm`. A future opt-in `--clean-env` / env-allowlist mode (v1.1 idea) may
  > let you scrub the child environment, but it is off by default because it would break legitimate
  > checks that rely on inherited tooling.
- **Machine seam is the JSON format.** JSON reports carry `schema_version = 1`; downstream consumers
  bind to the format contract, never to internals.

## Project structure

```
src/changed_check/
  models.py      change classes, check declarations, plan, result shapes
  descriptor.py  strict TOML descriptor loader + validator
  changes.py     Git diff collection + normalization
  planner.py     mapping + escalation engine
  runner.py      bounded subprocess execution
  cli.py         plan / run / explain
```

See [plans/plan.md](plans/plan.md) for the full build plan and the normative descriptor shape.

## Sibling utilities

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/utility-family-dark.svg">
  <img alt="Seven local-first utilities around one dev session. Opening the session: find-again recovers the context, heads-up claims the work, tripwire preflights the command. Closing the session: changed-check validates the change, same-page reconciles the status, mesh-lens measures the routing. Across sessions: paper-trail records the decision." src="assets/utility-family-light.svg">
</picture>

One of seven local-first utilities for a dev workspace. Each is a standalone CLI with no shared
runtime and no cross-imports; where two of them meet, the seam is a file-format contract, so any
one of them can be replaced without touching the others.

- [find-again](https://github.com/aberson/find-again) - local full-text search across dev-memory artifacts
- [heads-up](https://github.com/aberson/heads-up) - advisory expiring claims across parallel sessions
- [tripwire](https://github.com/aberson/tripwire) - preflight checks on repo state and commands
- [changed-check](https://github.com/aberson/changed-check) - narrowest declared validation for a change set (you are here)
- [same-page](https://github.com/aberson/same-page) - deterministic contradiction detection across status artifacts
- [mesh-lens](https://github.com/aberson/mesh-lens) - cohort analysis of skill and model telemetry
- [paper-trail](https://github.com/aberson/paper-trail) - immutable decision records with explicit supersession

More at [github.com/aberson](https://github.com/aberson) and [aberson.github.io](https://aberson.github.io).
