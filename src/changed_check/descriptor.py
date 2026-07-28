"""Strict loader and validator for the ``.changed-check.toml`` descriptor.

Every validation failure raises a :class:`ChangedCheckError` subclass whose
``exit_code`` is :attr:`~changed_check.models.ExitCode.USAGE_OR_DESCRIPTOR_ERROR`
(exit 3). Nothing here is heuristic: a missing repo, a missing descriptor, an
unknown version, or a malformed field is an explicit error, never a silent default.

TOML is read with the stdlib :mod:`tomllib` (Python 3.11+); no external TOML
dependency is used. Duplicate table keys (e.g. a path class mapped twice) are
rejected by ``tomllib`` at parse time and re-raised as :class:`DescriptorError`.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from changed_check.models import (
    DEFAULT_CWD,
    DEFAULT_TIMEOUT_SECONDS,
    Command,
    Cost,
    Descriptor,
    EscalationRule,
    ExitCode,
)
from changed_check.planner import _compile_glob

DESCRIPTOR_FILENAME = ".changed-check.toml"
SUPPORTED_VERSION = 1

_ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {"version", "commands", "path_classes", "mappings", "escalation"}
)
_ALLOWED_COMMAND_KEYS = frozenset({"argv", "cwd", "cost", "timeout_seconds"})
_ALLOWED_ESCALATION_KEYS = frozenset({"when", "run"})


class ChangedCheckError(Exception):
    """Base error for descriptor/usage failures. Maps to exit code 3."""

    exit_code: ExitCode = ExitCode.USAGE_OR_DESCRIPTOR_ERROR


class DescriptorError(ChangedCheckError):
    """The descriptor is missing, unreadable, or invalid (exit 3)."""


class UsageError(ChangedCheckError):
    """The target root cannot be resolved (exit 3).

    Raised when there is no enclosing Git repository and no ``--root`` was given, when
    a supplied ``--root`` is missing or not a directory, or when a filesystem probe
    while resolving the root fails — never a silent heuristic fallback.
    """


# --------------------------------------------------------------------------------------
# Discovery: target root + descriptor path. No heuristic fallbacks.
# --------------------------------------------------------------------------------------


def resolve_target_root(*, cwd: Path, root_override: Path | None) -> Path:
    """Resolve the target root.

    With ``root_override`` the directory is used directly (it must exist). Otherwise the
    enclosing Git root of ``cwd`` is discovered by walking up for a ``.git`` entry. No
    enclosing repository and no override is an explicit usage error (exit 3).
    """

    try:
        if root_override is not None:
            root = root_override.expanduser()
            if not root.is_dir():
                raise UsageError(f"--root {root_override} is not an existing directory")
            return root.resolve()

        start = cwd.expanduser().resolve()
        for candidate in (start, *start.parents):
            if (candidate / ".git").exists():
                return candidate
    except OSError as exc:
        # A path probe (resolve/is_dir/exists) may raise on a permission or I/O
        # error; surface it as the contracted clean exit-3, never a traceback.
        raise UsageError(
            f"cannot resolve the target root (filesystem probe failed): {exc}"
        ) from exc
    raise UsageError(
        f"no enclosing Git repository found from {cwd} and no --root was given; "
        "the target root cannot be resolved (there is no heuristic fallback)"
    )


def resolve_descriptor_path(*, target_root: Path, descriptor_override: Path | None) -> Path:
    """Resolve the descriptor path.

    With ``descriptor_override`` that file is used (it must exist). Otherwise the
    well-known ``.changed-check.toml`` at ``target_root`` is required; a missing file is
    an explicit error (exit 3), never a default empty descriptor.
    """

    try:
        if descriptor_override is not None:
            descriptor = descriptor_override.expanduser()
            if not descriptor.is_file():
                raise DescriptorError(f"--descriptor {descriptor_override} is not an existing file")
            return descriptor.resolve()

        descriptor = target_root / DESCRIPTOR_FILENAME
        if not descriptor.is_file():
            raise DescriptorError(
                f"no {DESCRIPTOR_FILENAME} found at target root {target_root}; "
                "the descriptor is required and has no default"
            )
        return descriptor.resolve()
    except OSError as exc:
        # A path probe (is_file/resolve) may raise on a permission or I/O error;
        # surface it as the contracted clean exit-3, never a traceback.
        raise DescriptorError(
            f"cannot resolve the descriptor path (filesystem probe failed): {exc}"
        ) from exc


def load_from_target(
    *,
    cwd: Path,
    root_override: Path | None,
    descriptor_override: Path | None,
) -> Descriptor:
    """Resolve the target root, discover the descriptor, and load + validate it."""

    target_root = resolve_target_root(cwd=cwd, root_override=root_override)
    descriptor_path = resolve_descriptor_path(
        target_root=target_root, descriptor_override=descriptor_override
    )
    return load_descriptor(descriptor_path)


# --------------------------------------------------------------------------------------
# Loading + strict validation.
# --------------------------------------------------------------------------------------


def load_descriptor(path: Path) -> Descriptor:
    """Read, parse, and strictly validate a descriptor file."""

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise DescriptorError(f"cannot read descriptor {path}: {exc}") from exc

    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DescriptorError(f"descriptor {path} is not valid UTF-8") from exc

    try:
        parsed: Any = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        # Syntax errors and duplicate table keys (e.g. a path class mapped twice) land here.
        raise DescriptorError(f"descriptor {path} is not valid TOML: {exc}") from exc

    document = _require_table(parsed, ctx="descriptor")
    return _build_descriptor(document, source_path=path, sha256=sha256)


def _build_descriptor(document: dict[str, Any], *, source_path: Path, sha256: str) -> Descriptor:
    _reject_unknown_keys(document, allowed=_ALLOWED_TOP_LEVEL_KEYS, ctx="descriptor")
    version = _parse_version(document)
    commands = _parse_commands(document.get("commands"))
    path_classes = _parse_string_list_table(document.get("path_classes"), ctx="path_classes")
    mappings = _parse_mappings(document.get("mappings"))
    escalation = _parse_escalation(document.get("escalation"))
    _check_references(
        commands=commands,
        path_classes=path_classes,
        mappings=mappings,
        escalation=escalation,
    )
    _validate_globs(path_classes=path_classes, escalation=escalation)
    return Descriptor(
        version=version,
        commands=commands,
        path_classes=path_classes,
        mappings=mappings,
        escalation=escalation,
        source_path=source_path,
        sha256=sha256,
    )


def _parse_version(document: dict[str, Any]) -> int:
    if "version" not in document:
        raise DescriptorError("descriptor is missing the required key 'version'")
    version = document["version"]
    # bool is a subclass of int; reject it explicitly.
    if isinstance(version, bool) or not isinstance(version, int):
        raise DescriptorError("descriptor 'version' must be an integer")
    if version != SUPPORTED_VERSION:
        raise DescriptorError(
            f"unsupported descriptor version {version!r}; "
            f"only version {SUPPORTED_VERSION} is supported"
        )
    return version


def _parse_commands(value: object) -> dict[str, Command]:
    if value is None:
        return {}
    table = _require_table(value, ctx="commands")
    commands: dict[str, Command] = {}
    for name, body in table.items():
        commands[name] = _parse_command(name, body)
    return commands


def _parse_command(name: str, value: object) -> Command:
    body = _require_table(value, ctx=f"command '{name}'")
    _reject_unknown_keys(body, allowed=_ALLOWED_COMMAND_KEYS, ctx=f"command '{name}'")
    return Command(
        name=name,
        argv=_parse_argv(name, body.get("argv")),
        cwd=_parse_cwd(name, body.get("cwd")),
        cost=_parse_cost(name, body.get("cost")),
        timeout_seconds=_parse_timeout(name, body.get("timeout_seconds")),
    )


def _parse_argv(name: str, value: object) -> tuple[str, ...]:
    if value is None:
        raise DescriptorError(f"command '{name}' is missing the required key 'argv'")
    if not isinstance(value, list):
        raise DescriptorError(f"command '{name}' argv must be a list of string tokens")
    if not value:
        raise DescriptorError(f"command '{name}' argv must not be empty")
    tokens: list[str] = []
    for token in value:
        if isinstance(token, bool) or not isinstance(token, str):
            raise DescriptorError(f"command '{name}' argv tokens must all be strings")
        tokens.append(token)
    return tuple(tokens)


def _parse_cwd(name: str, value: object) -> str:
    if value is None:
        return DEFAULT_CWD
    if not isinstance(value, str):
        raise DescriptorError(f"command '{name}' cwd must be a string")
    if value == "":
        raise DescriptorError(f"command '{name}' cwd must not be empty (use '.' for the root)")
    if _is_unsafe_cwd(value):
        raise DescriptorError(
            f"command '{name}' cwd {value!r} is unsafe; it must be relative and stay "
            "within the target root (no absolute path and no '..' escape)"
        )
    return value


def _is_unsafe_cwd(cwd: str) -> bool:
    """Return True if ``cwd`` is absolute or escapes the target root.

    A safe cwd is a *relative* path that stays at or under the root (``.`` or
    ``sub/dir``). Everything else is unsafe. The check is pure-path arithmetic (no
    filesystem access, since the directory may not exist yet) and relies on **no**
    sentinel directory name — a magic-name sentinel collides with a real path
    component (e.g. ``../__root__``) and would wrongly accept a sibling escape.

    Backslashes are converted to forward slashes FIRST so Windows-style traversal
    (``..\\..\\x``) is analysed identically to POSIX. A cwd is unsafe when it is:

    1. a Windows drive / drive-relative / UNC path (``C:\\``, ``C:foo``, ``\\\\srv\\s``)
       — ``PureWindowsPath.drive`` is non-empty. (This conservatively also rejects a
       relative POSIX name whose first component is a single letter + colon such as
       ``a:b``; that fails *safe* and is structurally indistinguishable from the
       genuine drive-relative escape ``c:foo``, so it is left rejected on purpose.)
    2. POSIX-absolute (leading ``/``; also catches a normalised UNC ``//srv/s``), or
    3. any relative path whose ``..`` components climb *at or above* the root.
    """

    normalized = cwd.replace("\\", "/")
    if PureWindowsPath(cwd).drive:
        return True  # C:\..., C:foo (drive-relative), or \\server\share
    if PurePosixPath(normalized).is_absolute():
        return True  # leading /
    depth = 0
    for part in normalized.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            depth -= 1
            if depth < 0:
                return True  # climbs at or above the root -> escape
        else:
            depth += 1
    return False


def _parse_cost(name: str, value: object) -> Cost:
    if value is None:
        return Cost.STANDARD
    if not isinstance(value, str):
        raise DescriptorError(f"command '{name}' cost must be a string")
    try:
        return Cost(value)
    except ValueError:
        allowed = ", ".join(member.value for member in Cost)
        raise DescriptorError(
            f"command '{name}' cost {value!r} is unknown; allowed values: {allowed}"
        ) from None


def _parse_timeout(name: str, value: object) -> int:
    if value is None:
        return DEFAULT_TIMEOUT_SECONDS
    if isinstance(value, bool) or not isinstance(value, int):
        raise DescriptorError(f"command '{name}' timeout_seconds must be an integer")
    if value <= 0:
        raise DescriptorError(f"command '{name}' timeout_seconds must be positive")
    return value


def _parse_string_list_table(value: object, *, ctx: str) -> dict[str, tuple[str, ...]]:
    if value is None:
        return {}
    table = _require_table(value, ctx=ctx)
    result: dict[str, tuple[str, ...]] = {}
    for key, raw_list in table.items():
        result[key] = _parse_string_list(raw_list, ctx=f"{ctx}.{key}")
    return result


def _parse_mappings(value: object) -> dict[str, tuple[str, ...]]:
    if value is None:
        return {}
    table = _require_table(value, ctx="mappings")
    result: dict[str, tuple[str, ...]] = {}
    for path_class, raw_list in table.items():
        commands = _parse_string_list(raw_list, ctx=f"mappings.{path_class}")
        _reject_duplicate_commands(commands, ctx=f"mapping for path class '{path_class}'")
        result[path_class] = commands
    return result


def _reject_duplicate_commands(commands: tuple[str, ...], *, ctx: str) -> None:
    """Reject a command list that names the same command more than once."""

    seen: set[str] = set()
    for command_name in commands:
        if command_name in seen:
            raise DescriptorError(f"{ctx} lists command '{command_name}' more than once")
        seen.add(command_name)


def _parse_escalation(value: object) -> tuple[EscalationRule, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise DescriptorError("escalation must be an array of tables ([[escalation]])")
    rules: list[EscalationRule] = []
    for index, raw_rule in enumerate(value):
        body = _require_table(raw_rule, ctx=f"escalation[{index}]")
        _reject_unknown_keys(body, allowed=_ALLOWED_ESCALATION_KEYS, ctx=f"escalation[{index}]")
        when = body.get("when")
        if not isinstance(when, str) or when == "":
            raise DescriptorError(f"escalation[{index}] 'when' must be a non-empty string")
        run = _parse_string_list(body.get("run"), ctx=f"escalation[{index}].run")
        _reject_duplicate_commands(run, ctx=f"escalation[{index}] run list")
        rules.append(EscalationRule(when=when, run=run))
    return tuple(rules)


def _check_references(
    *,
    commands: dict[str, Command],
    path_classes: dict[str, tuple[str, ...]],
    mappings: dict[str, tuple[str, ...]],
    escalation: tuple[EscalationRule, ...],
) -> None:
    """Reject mappings/escalations that reference undeclared classes or commands."""

    known_commands = set(commands)
    known_classes = set(path_classes)
    for path_class, command_names in mappings.items():
        if path_class not in known_classes:
            raise DescriptorError(
                f"mapping references path class '{path_class}' that is not declared "
                "in [path_classes]"
            )
        for command_name in command_names:
            if command_name not in known_commands:
                raise DescriptorError(
                    f"mapping for '{path_class}' references command '{command_name}' "
                    "that is not declared in [commands]"
                )
    for index, rule in enumerate(escalation):
        for command_name in rule.run:
            if command_name not in known_commands:
                raise DescriptorError(
                    f"escalation[{index}] references command '{command_name}' that is "
                    "not declared in [commands]"
                )


def _validate_globs(
    *,
    path_classes: dict[str, tuple[str, ...]],
    escalation: tuple[EscalationRule, ...],
) -> None:
    """Reject any glob pattern that does not compile under the planner's matcher.

    Every ``[path_classes]`` pattern and every ``[[escalation]]`` ``when`` pattern is
    compiled at load time through the *same* :func:`~changed_check.planner._compile_glob`
    the engine uses, so a malformed pattern (e.g. a reversed char range ``[z-a]`` or an
    unterminated range ``[a-\\d]``) is a clean exit-3 :class:`DescriptorError` here rather
    than an uncaught :class:`re.error` traceback reaching the planner. Validating up front
    guarantees no bad pattern is ever handed to :func:`~changed_check.planner.build_plan`.
    """

    for class_name, patterns in path_classes.items():
        for pattern in patterns:
            _require_compilable_glob(pattern, ctx=f"path_classes.{class_name}")
    for index, rule in enumerate(escalation):
        _require_compilable_glob(rule.when, ctx=f"escalation[{index}].when")


def _require_compilable_glob(pattern: str, *, ctx: str) -> None:
    try:
        _compile_glob(pattern)
    except re.error as exc:
        raise DescriptorError(
            f"{ctx} glob pattern {pattern!r} is not a valid pattern: {exc}"
        ) from exc


# --------------------------------------------------------------------------------------
# Small typed helpers over the ``Any`` parse boundary.
# --------------------------------------------------------------------------------------


def _require_table(value: object, *, ctx: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DescriptorError(f"{ctx} must be a table")
    return value


def _parse_string_list(value: object, *, ctx: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise DescriptorError(f"{ctx} must be a list of strings")
    items: list[str] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, str):
            raise DescriptorError(f"{ctx} entries must all be strings")
        items.append(item)
    return tuple(items)


def _reject_unknown_keys(table: dict[str, Any], *, allowed: frozenset[str], ctx: str) -> None:
    unknown = sorted(key for key in table if key not in allowed)
    if unknown:
        raise DescriptorError(f"{ctx} has unknown key(s): {', '.join(unknown)}")
