"""Bounded, contained subprocess execution of a resolved plan (Step 4).

This is the trust-boundary step: it turns a :class:`~changed_check.models.Plan` into a
:class:`~changed_check.models.RunResult` by actually running each declared command. Every
safety property lives here.

**cwd containment (defense in depth).** The descriptor loader already rejects an unsafe
declared ``cwd`` by *pure-path* arithmetic (absolute paths, ``..`` escapes). That is not
enough: a validated relative path such as ``sub`` can still be a symlink whose target
leaves the target root. So before anything executes, :func:`run_plan` resolves each
command's ``cwd`` under the target root, ``realpath``\\ s it (following symlinks), and
asserts via :func:`os.path.commonpath` that the *real* path is at or under the *real*
target root. A single escape raises :class:`RunnerError` and NOTHING runs -- fail closed.

**shell=False, always.** Commands are executed as the descriptor's ``argv`` token list
with ``shell=False``; the tokens are never joined into a string, so a filename or argument
can never be shell-interpolated. (File names never even reach ``argv`` here -- ``argv`` is
descriptor-declared, trusted repository code, the same trust class as a Makefile.)

**Timeout + tree kill.** Each command runs under its ``timeout_seconds`` bound (default
600). On expiry the check is a FAILED check with the bound recorded in evidence, and the
whole process *tree* is force-killed -- ``taskkill /T /F`` on Windows (where a
bash -> PowerShell -> child chain does not propagate signals) and ``killpg(SIGKILL)`` on a
POSIX new-session group -- so no orphaned child survives. The runner never hangs.

**Bounded capture, no OOM, no orphan.** stdout and stderr are captured by two concurrent
reader threads (never a single unbounded ``communicate``), each capped at
``_MAX_CAPTURE_BYTES``; a command that emits gigabytes has its excess drained-and-discarded
(the pipe never blocks, so the child cannot deadlock) with an explicit
``[output truncated at N bytes]`` marker appended to the evidence -- the tool's own memory
is bounded regardless of what the (trusted-but-possibly-runaway) command prints. The whole
run is wrapped so that a ``KeyboardInterrupt`` or any other exception mid-execution
tree-kills the child, bounded-drains, and closes the pipes before re-raising -- Ctrl-C
never orphans a process tree or leaks file descriptors.

**Complete evidence.** Every check yields a :class:`~changed_check.models.CheckResult`
carrying the command, the (declared, relative) cwd, exit code, wall-clock duration,
captured stdout/stderr, the timed-out flag (with the bound available on the command), and
whether it was skipped. A skipped command is recorded as skipped, never silently dropped.

**Exit contract.** :func:`run_exit_code` follows plan section 10 (precedence 3 > 1 > 2 >
0): a failed or timed-out check drives 1, unsupported-but-all-pass drives 2, else 0.
Descriptor/usage errors (exit 3) are raised as exceptions before a RunResult exists.

**Sanitized text output.** The human text report passes every untrusted string (paths,
argv, cwd, captured output) through :func:`~changed_check.textsafe.escape_controls` so a
hostile filename or output cannot inject terminal escapes. The JSON report is left to
:func:`json.dumps` (which already escapes control characters) -- the machine seam.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any

from changed_check.descriptor import ChangedCheckError
from changed_check.models import (
    SCHEMA_VERSION,
    CheckResult,
    Command,
    Plan,
    PlannedCheck,
    RunResult,
    resolve_exit_code,
)
from changed_check.textsafe import escape_controls

# Recorded exit codes for a check that could not be launched. Mirrors the shell
# convention (127 = command not found, 126 = found but not runnable) so the evidence
# reads naturally; both make the check FAILED and contribute exit 1.
_EXIT_COMMAND_NOT_FOUND = 127
_EXIT_COMMAND_NOT_RUNNABLE = 126
# Fallback exit code recorded for a timed-out check when the platform leaves the killed
# process's returncode unset. ``timed_out=True`` is the load-bearing failure signal.
_EXIT_TIMED_OUT = -1
# After a timeout tree-kill, how long to wait draining the (now-closed) pipes before
# giving up. A grandchild that escaped the tree and still holds a pipe cannot make the
# runner hang past this bound.
_DRAIN_TIMEOUT_SECONDS = 10
# Per-stream capture cap. A command emitting gigabytes (``cat /dev/zero``, a runaway build)
# must never OOM the tool: each of stdout/stderr is captured up to this many bytes, and any
# excess is DRAINED-AND-DISCARDED (so the child's pipe never blocks) with a truncation
# marker appended to the evidence. Read as a module global at call time so a test can lower
# it (monkeypatch) to exercise truncation without emitting the full cap.
_MAX_CAPTURE_BYTES = 4 * 1024 * 1024  # 4 MiB per stream.
# Size of each pipe read. Bounds per-read memory and keeps the drain loop responsive.
_READ_CHUNK_BYTES = 65536


class RunnerError(ChangedCheckError):
    """A refusal to execute: a declared cwd escapes the target root (exit 3).

    The descriptor's declared ``cwd`` passed load-time pure-path validation, but its
    *real* path on this filesystem (after resolving symlinks) lands outside the target
    root. That is a trust-boundary violation: the run is refused as a whole and NOTHING is
    executed (fail closed). Inherits ``exit_code = USAGE_OR_DESCRIPTOR_ERROR`` (3), the
    highest-precedence non-success code, from :class:`ChangedCheckError`.
    """


# --------------------------------------------------------------------------------------
# cwd containment. Real-path (symlink-resolved) assertion that a declared cwd stays in.
# --------------------------------------------------------------------------------------


def _resolve_contained_cwd(*, target_root: Path, command: Command) -> str:
    """Resolve ``command.cwd`` under ``target_root`` and assert real-path containment.

    Returns the absolute, symlink-resolved directory to execute from. Raises
    :class:`RunnerError` (a hard refusal) when that real path escapes the real target root
    -- the defense-in-depth catch for a symlink (or any resolution) that leaves the root
    even though the declared string was a validated relative path.
    """

    candidate = os.path.join(os.fspath(target_root), command.cwd)
    real_root = os.path.realpath(target_root)
    real_cwd = os.path.realpath(candidate)
    if not _is_within(root=real_root, path=real_cwd):
        raise RunnerError(
            f"command {escape_controls(command.name)!r} declares cwd "
            f"{escape_controls(command.cwd)!r} which resolves to "
            f"{escape_controls(real_cwd)!r}, OUTSIDE the target root "
            f"{escape_controls(real_root)!r}; refusing to execute "
            "(symlink escape or misconfiguration)"
        )
    return real_cwd


def _is_within(*, root: str, path: str) -> bool:
    """True when ``path`` is ``root`` itself or a descendant, on real paths.

    Case-folded via :func:`os.path.normcase` so a case-insensitive filesystem
    (Windows/macOS) compares correctly, and uses :func:`os.path.commonpath` -- which is
    prefix-safe (``/a/repo`` never "contains" ``/a/repo2``) and raises
    :class:`ValueError` for paths on different drives or a mixed absolute/relative pair,
    both treated here as an escape.
    """

    nc_root = os.path.normcase(root)
    nc_path = os.path.normcase(path)
    try:
        return os.path.commonpath([nc_root, nc_path]) == nc_root
    except ValueError:
        return False


# --------------------------------------------------------------------------------------
# Execution.
# --------------------------------------------------------------------------------------


def run_plan(
    *,
    plan: Plan,
    target_root: Path,
    skip: frozenset[str] = frozenset(),
) -> RunResult:
    """Execute ``plan``'s checks from contained real cwds and collect full evidence.

    Two passes, fail-closed. **Pass 1** resolves every check's declared cwd to a real path
    and asserts it is within the real ``target_root``; a single escape raises
    :class:`RunnerError` and no command runs. **Pass 2** executes each command (``shell=
    False``, its own timeout + tree-kill), unless its name is in ``skip`` -- a skipped
    command is recorded as skipped (never dropped) and never contributes a failure.
    """

    # Pass 1: containment pre-flight (refuse the whole run before any side effect).
    contained: list[tuple[PlannedCheck, str]] = [
        (check, _resolve_contained_cwd(target_root=target_root, command=check.command))
        for check in plan.checks
    ]

    # Pass 2: execute (or skip) each check.
    results: list[CheckResult] = []
    for check, real_cwd in contained:
        command = check.command
        if command.name in skip:
            results.append(
                CheckResult(
                    command=command,
                    exit_code=0,
                    duration_seconds=0.0,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    cwd=command.cwd,
                    skipped=True,
                )
            )
            continue
        results.append(_execute_check(command=command, real_cwd=real_cwd))

    return RunResult(
        results=tuple(results),
        unsupported=plan.unsupported,
        descriptor_sha256=plan.descriptor_sha256,
    )


def _execute_check(*, command: Command, real_cwd: str) -> CheckResult:
    """Run one command with ``shell=False``, bounded by its timeout, tree-killed on expiry.

    ``real_cwd`` is the already-contained absolute directory. A missing directory, a
    missing executable, or a launch error is a FAILED check with clear evidence (never a
    traceback and never a silent drop). ``result.cwd`` records the *declared, relative*
    cwd -- deterministic and non-leaking -- not the absolute machine path used internally.
    """

    display_cwd = command.cwd
    if not os.path.isdir(real_cwd):
        return CheckResult(
            command=command,
            exit_code=_EXIT_COMMAND_NOT_RUNNABLE,
            duration_seconds=0.0,
            stdout="",
            stderr=(
                f"declared cwd {command.cwd!r} does not exist as a directory under the "
                "target root; the check could not run"
            ),
            timed_out=False,
            cwd=display_cwd,
        )

    start = time.monotonic()
    # Binary pipes (no ``text=``): the reader threads cap and decode the bytes themselves,
    # so a gigabyte-emitting command cannot balloon an unbounded in-memory ``communicate``
    # buffer. ``errors="replace"`` decoding happens in ``_finalize_capture``.
    try:
        proc: subprocess.Popen[bytes] = subprocess.Popen(
            list(command.argv),
            cwd=real_cwd,
            shell=False,  # explicit: argv tokens are NEVER joined into a shell string.
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_new_session_kwargs(),
        )
    except FileNotFoundError as exc:
        return CheckResult(
            command=command,
            exit_code=_EXIT_COMMAND_NOT_FOUND,
            duration_seconds=time.monotonic() - start,
            stdout="",
            stderr=f"executable {command.argv[0]!r} was not found: {exc}",
            timed_out=False,
            cwd=display_cwd,
        )
    except OSError as exc:
        return CheckResult(
            command=command,
            exit_code=_EXIT_COMMAND_NOT_RUNNABLE,
            duration_seconds=time.monotonic() - start,
            stdout="",
            stderr=f"failed to launch {command.argv[0]!r}: {exc}",
            timed_out=False,
            cwd=display_cwd,
        )

    cap = _MAX_CAPTURE_BYTES  # module-global read at call time (a test can lower it).
    reader_out = _BoundedPipeReader(proc.stdout, cap)
    reader_err = _BoundedPipeReader(proc.stderr, cap)
    reader_out.start()
    reader_err.start()
    try:
        try:
            proc.wait(timeout=command.timeout_seconds)
            timed_out = False
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            _reap(proc)
            timed_out = True
        # Drain the reader threads. Bounded, so a grandchild that escaped the tree and still
        # holds a pipe write end (child already exited) can never make the runner hang.
        reader_out.join(_DRAIN_TIMEOUT_SECONDS)
        reader_err.join(_DRAIN_TIMEOUT_SECONDS)
    except BaseException:
        # KeyboardInterrupt (Ctrl-C) or any other exception mid-run: never orphan the child
        # tree or leak pipes. Tree-kill, bounded-drain the readers, close the fds, re-raise.
        _kill_tree(proc)
        _reap(proc)
        reader_out.join(_DRAIN_TIMEOUT_SECONDS)
        reader_err.join(_DRAIN_TIMEOUT_SECONDS)
        _close_streams(proc)
        raise

    duration = time.monotonic() - start
    stdout = _finalize_capture(reader_out, cap)
    stderr = _finalize_capture(reader_err, cap)
    _close_streams(proc)
    return CheckResult(
        command=command,
        exit_code=proc.returncode if proc.returncode is not None else _EXIT_TIMED_OUT,
        duration_seconds=duration,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        cwd=display_cwd,
    )


class _BoundedPipeReader(threading.Thread):
    """Drain one child pipe on its own thread, capturing at most ``cap`` bytes.

    Two of these run concurrently (one per stream) so the child never blocks writing to a
    full pipe -- the classic single-``communicate`` deadlock is avoided AND the tool's
    memory is bounded: once ``cap`` bytes are captured the reader keeps reading (so the pipe
    keeps draining and the child keeps running toward exit) but DISCARDS the overflow and
    sets :attr:`truncated`. A pipe closed under the thread (after a kill) simply ends the
    drain -- whatever was captured so far is kept.
    """

    def __init__(self, stream: IO[bytes] | None, cap: int) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._cap = cap
        self._chunks: list[bytes] = []
        self._captured = 0
        self.truncated = False

    def run(self) -> None:
        stream = self._stream
        if stream is None:  # pragma: no cover - PIPE always yields a stream
            return
        try:
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break  # EOF: the write end closed.
                room = self._cap - self._captured
                if room > 0:
                    kept = chunk[:room]
                    self._chunks.append(kept)
                    self._captured += len(kept)
                    if len(chunk) > room:
                        self.truncated = True  # dropped the tail of this chunk.
                else:
                    self.truncated = True  # already at the cap: discard, keep draining.
        except (OSError, ValueError):
            # Pipe closed out from under us (e.g. by ``_close_streams`` after a kill). Stop
            # draining; the bytes captured so far are still valid evidence.
            pass

    @property
    def data(self) -> bytes:
        return b"".join(self._chunks)


def _finalize_capture(reader: _BoundedPipeReader, cap: int) -> str:
    """Decode a reader's captured bytes (``errors="replace"``) and mark any truncation.

    Windows ``\\r\\n`` line endings are folded to ``\\n`` (a lone ``\\r`` cursor-return is
    left for :func:`~changed_check.textsafe.escape_controls` to neutralize). On overflow an
    explicit ``[output truncated at N bytes]`` marker is appended so the evidence never
    silently hides that output was dropped.
    """

    text = reader.data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if reader.truncated:
        text += f"\n[output truncated at {cap} bytes]"
    return text


def _reap(proc: subprocess.Popen[bytes]) -> None:
    """Bounded ``wait`` to reap the (killed) child and set its ``returncode``."""

    with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
        proc.wait(timeout=_DRAIN_TIMEOUT_SECONDS)


def _close_streams(proc: subprocess.Popen[bytes]) -> None:
    """Close the child's stdout/stderr pipes so no file descriptor is leaked."""

    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


def _new_session_kwargs() -> dict[str, Any]:
    """Popen kwargs that place the child in its own kill group.

    POSIX: ``start_new_session=True`` makes the child a session/process-group leader, so
    :func:`os.killpg` can reap the whole tree in one call. Windows: no flag is needed --
    ``taskkill /T`` walks the PID tree directly -- and ``start_new_session`` is POSIX-only,
    so nothing is passed there.
    """

    if sys.platform == "win32":
        return {}
    return {"start_new_session": True}


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill the child AND every descendant so no orphan survives a timeout.

    Windows: ``Popen.kill`` only terminates the direct child and a bash -> PowerShell ->
    child chain does not propagate signals, so ``taskkill /T /F /PID`` force-kills the
    whole PID tree. If ``taskkill`` itself cannot be launched (PATH-stripped or missing) we
    fall back to :meth:`Popen.kill` (direct child only) rather than crashing the timeout
    path. POSIX: the child leads its own session (see :func:`_new_session_kwargs`), so
    ``killpg(SIGKILL)`` reaps every descendant at once. A process that already exited (poll
    returns) is left alone.
    """

    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            # taskkill not found / not runnable: fall back to killing the direct child.
            with contextlib.suppress(OSError):
                proc.kill()
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            with contextlib.suppress(OSError):
                proc.kill()


# --------------------------------------------------------------------------------------
# Exit-code contract (plan section 10; precedence 3 > 1 > 2 > 0).
# --------------------------------------------------------------------------------------


def _check_failed(result: CheckResult) -> bool:
    """True when a result counts as a failed check (drives exit 1).

    A skipped check never fails; a timed-out check always fails; otherwise a non-zero exit
    code fails.
    """

    if result.skipped:
        return False
    if result.timed_out:
        return True
    return result.exit_code != 0


def run_exit_code(run: RunResult) -> int:
    """Resolve the run's process exit status per section 10 (precedence 3 > 1 > 2 > 0).

    Descriptor/usage errors (exit 3) are raised as exceptions before a
    :class:`~changed_check.models.RunResult` exists, so ``usage_or_descriptor_error`` is
    False here; :func:`~changed_check.models.resolve_exit_code` still honors the full
    precedence (a failed check outranks unsupported findings).
    """

    return int(
        resolve_exit_code(
            any_check_failed=any(_check_failed(result) for result in run.results),
            any_unsupported=bool(run.unsupported),
            usage_or_descriptor_error=False,
        )
    )


# --------------------------------------------------------------------------------------
# Rendering -- machine seam (JSON, schema_version = 1) + sanitized human text.
# --------------------------------------------------------------------------------------


def run_to_dict(run: RunResult) -> dict[str, Any]:
    """Serialize ``run`` to the ``schema_version = 1`` machine-seam dict.

    ``cwd`` is the descriptor-declared relative value (never an absolute machine path), so
    the report is deterministic and golden-testable. Control characters in captured output
    or paths are left to :func:`json.dumps` to escape -- the JSON stays a clean machine
    seam.
    """

    return {
        "schema_version": SCHEMA_VERSION,
        "descriptor_sha256": run.descriptor_sha256,
        "exit_status": run_exit_code(run),
        "results": [_result_to_dict(result) for result in run.results],
        "unsupported": [
            {"path": finding.path, "reason": finding.reason} for finding in run.unsupported
        ],
    }


def _result_to_dict(result: CheckResult) -> dict[str, Any]:
    command = result.command
    return {
        "command": command.name,
        "argv": list(command.argv),
        "cwd": result.cwd,
        "cost": command.cost.value,
        "timeout_seconds": command.timeout_seconds,
        "skipped": result.skipped,
        "timed_out": result.timed_out,
        "exit_code": result.exit_code,
        "duration_seconds": result.duration_seconds,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


def _status_label(result: CheckResult) -> str:
    if result.skipped:
        return "skipped"
    if result.timed_out:
        return "timeout"
    return "pass" if result.exit_code == 0 else "fail"


def render_run_text(run: RunResult) -> str:
    """Render ``run`` as human-readable text with all untrusted fields sanitized.

    Every interpolated path, argv token, cwd, and captured-output line passes through
    :func:`~changed_check.textsafe.escape_controls` so a hostile filename or program output
    cannot inject terminal escape sequences into the operator's terminal.
    """

    lines: list[str] = []
    lines.append(f"descriptor sha256: {run.descriptor_sha256}")
    lines.append(f"exit status: {run_exit_code(run)}")
    lines.append("")

    if run.results:
        passed = sum(
            1 for result in run.results if not result.skipped and not _check_failed(result)
        )
        failed = sum(1 for result in run.results if _check_failed(result))
        skipped = sum(1 for result in run.results if result.skipped)
        lines.append(
            f"Ran {len(run.results)} check(s): {passed} passed, {failed} failed, {skipped} skipped"
        )
        for result in run.results:
            command = result.command
            lines.append(f"  - {escape_controls(command.name)}  [{_status_label(result)}]")
            lines.append(f"      argv: {escape_controls(' '.join(command.argv))}")
            lines.append(f"      cwd: {escape_controls(result.cwd)}")
            if result.skipped:
                lines.append("      (skipped: not executed)")
                continue
            lines.append(f"      exit code: {result.exit_code}")
            lines.append(f"      duration: {result.duration_seconds:.3f}s")
            if result.timed_out:
                lines.append(
                    f"      TIMED OUT after the {command.timeout_seconds}s bound "
                    "(process tree killed; counts as a failed check)"
                )
            lines.extend(_render_captured("stdout", result.stdout))
            lines.extend(_render_captured("stderr", result.stderr))
    else:
        lines.append("Ran 0 checks: nothing to run")
    lines.append("")

    if run.unsupported:
        lines.append(f"UNSUPPORTED - no declared path class ({len(run.unsupported)}):")
        for finding in run.unsupported:
            lines.append(f"  - {escape_controls(finding.path)}: {escape_controls(finding.reason)}")
    else:
        lines.append("Unsupported (0): none")

    return "\n".join(lines)


def _render_captured(label: str, text: str) -> list[str]:
    """Render a captured stdout/stderr block, control-sanitized and indented.

    Empty output emits nothing. Newlines and tabs are preserved (line and column structure
    is meaningful in tool output); every other control character -- including ESC and CR --
    is escaped so the captured bytes cannot steer the terminal.
    """

    if not text:
        return []
    safe = escape_controls(text, keep_layout=True)
    out = [f"      {label}:"]
    out.extend(f"        {line}" for line in safe.split("\n"))
    return out
