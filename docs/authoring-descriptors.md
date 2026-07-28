# Authoring a `.changed-check.toml`

A short, task-oriented guide to writing the descriptor that changed-check reads for your
repository. For the full field-by-field contract (every key, type, default, and the exact
validation failures) see [`descriptor-reference.md`](descriptor-reference.md); this guide
does not restate it. For a worked, real-repository example, read this repo's own
[`.changed-check.toml`](../.changed-check.toml).

## The mental model

changed-check never guesses. A check runs for exactly one of two reasons:

1. A changed file matched a **path class**, and that class is **mapped** to the command.
2. A changed file matched an **escalation** rule that **forces** the command.

Anything a file does not match is **visible**, not silently ignored: an unmatched file is
reported `UNSUPPORTED` and the run cannot exit green. Your job as author is to declare, for
your repo, which files belong to which class and which commands each class deserves.

## Four steps

1. **Declare your commands.** One `[commands.<name>]` per real gate, with `argv` as a token
   list (run with `shell=False`). Give a slow command a larger `timeout_seconds`; `cost` is
   display-only.
2. **Group your files into path classes.** `[path_classes]` maps a class name to glob
   patterns. `*` stays within one path segment; `**` spans directories (`src/**/*.py`).
3. **Map each class to commands.** `[mappings]` says which commands a class runs. Use `[]`
   for a class that intentionally needs **no** check (e.g. docs) -- that is clean, not
   unsupported.
4. **Escalate shared/config paths.** `[[escalation]]` rules force broader checks when a
   file that affects everything changes (a dependency manifest, this descriptor, CI infra).

## The three behaviors to design for

### Narrowness -- a small change runs a small plan

Put unrelated concerns in **separate path classes with disjoint mappings**. A change to one
class then selects only that class's commands and never the others':

```toml
[path_classes]
python   = ["src/**/*.py", "tests/**/*.py"]
frontend = ["web/**/*.ts", "web/**/*.tsx"]

[mappings]
python   = ["pytest", "ruff", "mypy"]
frontend = ["frontend-build"]
```

Editing `src/app/core.py` plans `pytest`, `ruff`, `mypy` -- and **not** `frontend-build`.
(A path may match several classes; the plan is the *union* of every matched class's
commands, so a broader class is never suppressed. Keep classes disjoint when you want
narrowness.)

### Escalation -- a shared change runs the broad plan

A file that can invalidate any gate should not get a narrow plan. Escalation forces the
right commands even when the file belongs to no path class at all:

```toml
[[escalation]]
when = "pyproject.toml"        # a dependency/tooling change...
run  = ["pytest", "ruff", "mypy"]   # ...runs the whole gate.

[[escalation]]
when = ".changed-check.toml"   # the descriptor itself changed...
run  = ["pytest", "ruff", "mypy", "frontend-build"]   # ...re-plan everything.
```

`when` is a glob (`.github/workflows/*.yml` works too). Because `pyproject.toml` matches no
path class, without this rule it would be **unsupported**; the escalation makes it a
supported, broad plan instead. Escalation is additive -- it only ever adds commands.

### Unknown never passes -- the safety net

Any changed file that matches no path class **and** no escalation rule is reported
`UNSUPPORTED`, and the process exits **2** (never 0). This is the point: an unclassified
file is surfaced for you to classify, not assumed safe. If you see an unsupported finding,
either add the file to a path class or add an escalation rule -- do not ignore it.

## Verify before you commit

`explain` shows *why* every planned command was selected -- the path class (a mapping) or
the `when` pattern (an escalation) behind each one:

```
changed-check explain --root .
```

Then confirm the plan and its exit status:

```
changed-check plan --root .
```

Exit statuses follow the [section-10 contract](descriptor-reference.md#exit-codes):
`0` clean, `1` a check failed (under `run`), `2` an unsupported finding is present, `3` the
descriptor is invalid or the invocation is a usage error. When `run` executes the plan, a
failed check drives `1`.

## Trust boundary

The descriptor is **trusted repository code** -- the same class as a Makefile or npm
scripts. Running changed-check against a repository executes that repository's declared
`argv` commands (with `shell=False`; changed file names are never shell-interpolated). Only
run it against repositories whose descriptor you trust.
