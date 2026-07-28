# Descriptor reference: `.changed-check.toml`

The descriptor is the **only** source of truth changed-check reads. A check runs solely
because the descriptor maps a path class to a declared command — never a heuristic. This
document expands the normative example in [`plans/plan.md`](../plans/plan.md) section 6;
that example remains authoritative for table and field names.

## Discovery

- **Target root** defaults to the enclosing Git root of the current directory (the nearest
  ancestor containing a `.git` entry). `--root <path>` overrides it. No enclosing
  repository and no `--root` is an explicit usage error (**exit 3**) — there is no
  heuristic fallback.
- **Descriptor** is the well-known `.changed-check.toml` at the resolved target root.
  `--descriptor <path>` overrides it. A missing descriptor at the resolved root is an
  explicit error (**exit 3**); there is no default empty descriptor.

## Normative example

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

## Fields

### `version` (required)

Integer schema version. Only `1` is supported today. A missing, non-integer, or unknown
version fails validation (**exit 3**). Booleans are rejected (`true` is not `1`).

### `[commands.<name>]`

| Key | Type | Required | Default | Notes |
|---|---|---|---|---|
| `argv` | list of strings | yes | — | Non-empty token list; run with `shell=False`. Empty, non-list, or non-string tokens fail. |
| `cwd` | string | no | `"."` | Repo-relative. Must stay within the target root — absolute paths, drive letters, and `..` escapes fail. |
| `cost` | string enum | no | `"standard"` | One of `fast`, `standard`, `slow`. Display-only; never bounds runtime. Unknown values fail. |
| `timeout_seconds` | integer | no | `600` | Must be positive. Zero or negative fails. Bounds each command's runtime. |

Unknown keys inside a command table are rejected (a typo like `timout_seconds` fails loudly
rather than silently reverting to the default).

### `[path_classes]`

Table mapping a class name to a list of glob patterns (strings). Non-list values or
non-string entries fail.

### `[mappings]`

Table mapping a path class to a list of command names to run for that class. `[]` means
**explicitly no check** for the class (visible and intentional, not "unknown"). Failures:

- The same command listed more than once in a class's list (duplicate mapping).
- A class name not declared in `[path_classes]`.
- A command name not declared in `[commands]`.
- A path class mapped twice (a duplicate TOML key — rejected at parse time).

### `[[escalation]]`

Array of rules. Each rule has `when` (a non-empty string identifying the triggering path)
and `run` (a list of command names). Commands referenced by `run` must be declared in
`[commands]`. Escalation forces broader declared checks when shared/configuration paths
change.

## Validation summary (all map to exit 3)

| Failure | Example |
|---|---|
| Unknown / missing / non-int `version` | `version = 2` |
| Malformed command `argv` | `argv = []`, `argv = "pytest"`, `argv = ["uv", 3]` |
| Unsafe `cwd` | `cwd = "/etc"`, `cwd = "../escape"`, `cwd = "C:/x"` |
| Unknown `cost` | `cost = "blazing"` |
| Non-positive `timeout_seconds` | `timeout_seconds = 0` |
| Duplicate mapping | `python = ["pytest", "pytest"]`, or a class mapped twice |
| Unknown reference | mapping/escalation naming an undeclared class or command |
| Unknown key | a stray key in the root, a command, or an escalation rule |
| Missing descriptor | no `.changed-check.toml` at the target root |
| Unresolvable target root | not in a Git repo and no `--root` |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | all selected checks pass and no unsupported findings |
| 1 | at least one check failed (including timeouts) |
| 2 | checks passed but unsupported findings present |
| 3 | descriptor invalid or usage error |

Precedence when conditions co-occur: **3 > 1 > 2 > 0**.

## Trust boundary

The descriptor is **trusted repository code** — the same trust class as a Makefile or npm
scripts. Running changed-check against a repository executes that repository's declared
commands. Commands are argv token lists run with `shell=False`; changed file names are
never shell-interpolated.
