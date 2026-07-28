"""Runner tests: real subprocess fixtures (PASS / FAIL / TIMEOUT), cwd containment, exit
precedence, skip handling, sanitized text, and a deterministic JSON report.

The pass/fail/timeout fixtures shell out to the *real* interpreter (``sys.executable``)
with tiny inline scripts, so the timeout + tree-kill path is exercised against a genuine
child process, not a mock. The containment tests are adversarial: a ``..`` escape and a
symlink escape must both be REFUSED before anything runs.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from changed_check import runner as runner_mod
from changed_check.models import (
    CheckResult,
    Command,
    Cost,
    Plan,
    PlannedCheck,
    RunResult,
    UnsupportedFinding,
)
from changed_check.runner import (
    RunnerError,
    render_run_text,
    run_exit_code,
    run_plan,
    run_to_dict,
)

# ----------------------------------------------------------------------------------
# Builders.
# ----------------------------------------------------------------------------------


def _cmd(
    name: str,
    argv: list[str],
    *,
    cwd: str = ".",
    timeout: int = 600,
) -> Command:
    return Command(name=name, argv=tuple(argv), cwd=cwd, cost=Cost.FAST, timeout_seconds=timeout)


def _plan(
    commands: list[Command],
    *,
    unsupported: tuple[UnsupportedFinding, ...] = (),
    sha: str = "deadbeef",
) -> Plan:
    checks = tuple(PlannedCheck(command=command, triggers=()) for command in commands)
    return Plan(checks=checks, no_check=(), unsupported=unsupported, descriptor_sha256=sha)


def _py(script: str) -> list[str]:
    return [sys.executable, "-c", script]


# ----------------------------------------------------------------------------------
# PASS / FAIL / TIMEOUT subprocess fixtures.
# ----------------------------------------------------------------------------------


def test_passing_command_captures_full_evidence(tmp_path: Path) -> None:
    command = _cmd(
        "ok",
        _py("import sys; sys.stdout.write('hello-out'); sys.stderr.write('hello-err')"),
    )
    run = run_plan(plan=_plan([command]), target_root=tmp_path)

    (result,) = run.results
    assert result.exit_code == 0
    assert result.stdout == "hello-out"
    assert result.stderr == "hello-err"
    assert result.timed_out is False
    assert result.skipped is False
    assert result.cwd == "."  # declared, relative cwd preserved (never an abs machine path)
    assert result.duration_seconds >= 0.0
    assert run_exit_code(run) == 0


def test_failing_command_makes_run_exit_one(tmp_path: Path) -> None:
    command = _cmd("bad", _py("import sys; sys.exit(3)"))
    run = run_plan(plan=_plan([command]), target_root=tmp_path)

    (result,) = run.results
    assert result.exit_code == 3
    assert result.timed_out is False
    assert run_exit_code(run) == 1  # a failed check drives exit 1


def test_timeout_fails_the_check_with_bound_in_evidence_and_no_hang(tmp_path: Path) -> None:
    # sleep(30) under a 1s bound: must be killed promptly (never wait the full 30s).
    command = _cmd("slow", _py("import time; time.sleep(30)"), timeout=1)
    started = time.monotonic()
    run = run_plan(plan=_plan([command]), target_root=tmp_path)
    elapsed = time.monotonic() - started

    (result,) = run.results
    assert result.timed_out is True
    assert run_exit_code(run) == 1  # a timed-out check is a FAILED check
    assert result.command.timeout_seconds == 1  # the bound is in the evidence
    assert elapsed < 20  # proves the child was killed, not waited out (30s sleep)
    # And the text report names the bound, so the operator sees why it failed.
    assert "TIMED OUT after the 1s bound" in render_run_text(run)


@pytest.mark.skipif(os.name != "posix", reason="grandchild-reap check is POSIX-specific")
def test_timeout_tree_kill_reaps_the_grandchild(tmp_path: Path) -> None:
    # The direct child spawns a grandchild that sleeps 60s and records its PID. A correct
    # tree-kill (killpg on the new session) must reap the grandchild too -- no orphan.
    pidfile = tmp_path / "grandchild.pid"
    child_script = (
        "import subprocess, sys, time;"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        f"open({str(pidfile)!r}, 'w').write(str(gc.pid));"
        "time.sleep(60)"
    )
    command = _cmd("spawner", _py(child_script), timeout=2)
    run = run_plan(plan=_plan([command]), target_root=tmp_path)
    assert run.results[0].timed_out is True

    grandchild_pid = int(pidfile.read_text())
    # Poll briefly for the reap; a live orphan would keep answering signal 0.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            break  # reaped -> tree-kill worked
        time.sleep(0.1)
    else:
        os.kill(grandchild_pid, signal.SIGKILL)  # clean up the orphan we just proved exists
        pytest.fail("grandchild survived the timeout tree-kill (orphaned process)")


def _win_process_alive(pid: int) -> bool:
    """True while the Windows process `pid` is still running (dependency-free liveness)."""

    import ctypes

    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]  # win32-only test
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False  # cannot open -> already gone (or reaped)
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return bool(code.value == still_active)
    finally:
        kernel32.CloseHandle(handle)


def _win_terminate(pid: int) -> None:
    """Best-effort TerminateProcess for cleaning up a proven orphan on Windows."""

    import ctypes

    process_terminate = 0x0001
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]  # win32-only test
    handle = kernel32.OpenProcess(process_terminate, False, pid)
    if handle:
        kernel32.TerminateProcess(handle, 1)
        kernel32.CloseHandle(handle)


@pytest.mark.skipif(sys.platform != "win32", reason="taskkill /T tree-kill is Windows-specific")
def test_timeout_tree_kill_reaps_the_grandchild_windows(tmp_path: Path) -> None:
    # Windows analogue of the POSIX grandchild reap: the direct child spawns a grandchild
    # (sleep 60) and records its PID; taskkill /T on timeout must walk the PID tree and reap
    # the grandchild too -- no orphan survives on this platform either.
    pidfile = tmp_path / "grandchild.pid"
    child_script = (
        "import subprocess, sys, time;"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        f"open({str(pidfile)!r}, 'w').write(str(gc.pid));"
        "time.sleep(60)"
    )
    command = _cmd("spawner", _py(child_script), timeout=2)
    run = run_plan(plan=_plan([command]), target_root=tmp_path)
    assert run.results[0].timed_out is True

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not pidfile.exists():
        time.sleep(0.05)
    grandchild_pid = int(pidfile.read_text())

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not _win_process_alive(grandchild_pid):
            break  # reaped -> tree-kill worked
        time.sleep(0.1)
    else:
        _win_terminate(grandchild_pid)  # clean up the orphan we just proved exists
        pytest.fail("grandchild survived the taskkill /T tree-kill (orphaned process)")


# ----------------------------------------------------------------------------------
# cwd containment (adversarial). A cwd that escapes the root is REFUSED, never run.
# ----------------------------------------------------------------------------------


def test_dotdot_cwd_escape_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    # A cwd that climbs out of the root (the runner catches it even though a real
    # descriptor's loader would already reject a literal '..'): fail closed.
    command = _cmd("escape", _py("print('should never run')"), cwd="../sibling")
    with pytest.raises(RunnerError, match="OUTSIDE the target root"):
        run_plan(plan=_plan([command]), target_root=root)


def test_dotdot_escape_refuses_before_any_command_runs(tmp_path: Path) -> None:
    # Cross-platform refuse-BEFORE-execute (no symlink privilege needed, unlike the symlink
    # variant): a '..'-escaping cwd on ANY check refuses the WHOLE run in the pass-1
    # pre-flight, so the innocent earlier check must NOT have executed (no side-effect file).
    root = tmp_path / "root"
    root.mkdir()
    marker = tmp_path / "ran.txt"
    innocent = _cmd("innocent", _py(f"open({str(marker)!r}, 'w').write('x')"))
    escaping = _cmd("escape", _py("print('nope')"), cwd="../sibling")
    with pytest.raises(RunnerError, match="OUTSIDE the target root"):
        run_plan(plan=_plan([innocent, escaping]), target_root=root)
    assert not marker.exists()  # nothing ran: refused before pass-2 executed anything


def test_symlink_cwd_escape_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover - privilege/platform gated
        pytest.skip("symlink creation not permitted on this platform")

    # 'link' is a validated relative name, but its REAL path leaves the root -> refuse.
    command = _cmd("via-symlink", _py("print('should never run')"), cwd="link")
    with pytest.raises(RunnerError, match="OUTSIDE the target root"):
        run_plan(plan=_plan([command]), target_root=root)


def test_symlink_escape_refuses_before_any_command_runs(tmp_path: Path) -> None:
    # Fail-closed: an escaping cwd on ANY check refuses the WHOLE run; the earlier,
    # innocent check must not have executed (no side-effect file).
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover - privilege/platform gated
        pytest.skip("symlink creation not permitted on this platform")

    marker = tmp_path / "ran.txt"
    innocent = _cmd("innocent", _py(f"open({str(marker)!r}, 'w').write('x')"))
    escaping = _cmd("escape", _py("print('nope')"), cwd="link")
    with pytest.raises(RunnerError):
        run_plan(plan=_plan([innocent, escaping]), target_root=root)
    assert not marker.exists()  # pass-1 pre-flight refused before pass-2 executed anything


def test_legit_subdir_cwd_runs_from_there(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    command = _cmd(
        "in-sub",
        _py("import os, sys; sys.stdout.write(os.path.basename(os.getcwd()))"),
        cwd="sub",
    )
    run = run_plan(plan=_plan([command]), target_root=tmp_path)

    (result,) = run.results
    assert result.exit_code == 0
    assert result.stdout == "sub"  # executed from the declared subdir
    assert result.cwd == "sub"  # and the declared relative cwd is preserved


# ----------------------------------------------------------------------------------
# Launch failures are FAILED checks (never a traceback, never a silent drop).
# ----------------------------------------------------------------------------------


def test_missing_cwd_directory_is_a_failed_check(tmp_path: Path) -> None:
    command = _cmd("no-dir", _py("print('x')"), cwd="does-not-exist")
    run = run_plan(plan=_plan([command]), target_root=tmp_path)

    (result,) = run.results
    assert result.timed_out is False
    assert result.exit_code != 0
    assert "does not exist" in result.stderr
    assert run_exit_code(run) == 1


def test_missing_executable_is_a_failed_check(tmp_path: Path) -> None:
    command = _cmd("ghost", ["changed-check-no-such-exe-xyz", "--version"])
    run = run_plan(plan=_plan([command]), target_root=tmp_path)

    (result,) = run.results
    assert result.exit_code == 127  # shell convention: command not found
    assert run_exit_code(run) == 1


# ----------------------------------------------------------------------------------
# Skip + exit-code precedence (3 > 1 > 2 > 0).
# ----------------------------------------------------------------------------------


def test_skipped_command_is_recorded_not_dropped(tmp_path: Path) -> None:
    command = _cmd("skipme", _py("import sys; sys.exit(9)"))  # would FAIL if it ran
    run = run_plan(plan=_plan([command]), target_root=tmp_path, skip=frozenset({"skipme"}))

    (result,) = run.results  # present in the report, not silently dropped
    assert result.skipped is True
    assert result.exit_code == 0
    assert result.stdout == ""
    assert run_exit_code(run) == 0  # a skip never contributes a failure


def test_unsupported_present_but_all_pass_exits_two(tmp_path: Path) -> None:
    command = _cmd("ok", _py("print('ok')"))
    unsupported = (UnsupportedFinding(path="mystery.xyz", reason="no declared path class"),)
    run = run_plan(plan=_plan([command], unsupported=unsupported), target_root=tmp_path)

    assert run.results[0].exit_code == 0
    assert run_exit_code(run) == 2  # passed, but unsupported findings present


def test_failed_check_outranks_unsupported_precedence(tmp_path: Path) -> None:
    command = _cmd("bad", _py("import sys; sys.exit(1)"))
    unsupported = (UnsupportedFinding(path="mystery.xyz", reason="no declared path class"),)
    run = run_plan(plan=_plan([command], unsupported=unsupported), target_root=tmp_path)

    assert run_exit_code(run) == 1  # 1 outranks 2 (precedence 3 > 1 > 2 > 0)


def test_empty_plan_exits_zero(tmp_path: Path) -> None:
    run = run_plan(plan=_plan([]), target_root=tmp_path)
    assert run.results == ()
    assert run_exit_code(run) == 0


# ----------------------------------------------------------------------------------
# Deterministic JSON report + text sanitization (no live subprocess needed).
# ----------------------------------------------------------------------------------


def test_json_report_is_deterministic() -> None:
    command = Command(
        name="pytest",
        argv=("uv", "run", "pytest", "-q"),
        cwd="sub",
        cost=Cost.STANDARD,
        timeout_seconds=600,
    )
    result = CheckResult(
        command=command,
        exit_code=0,
        duration_seconds=1.5,  # fixed -> deterministic (real runs vary)
        stdout="ok\n",
        stderr="",
        timed_out=False,
        cwd="sub",
    )
    run = RunResult(
        results=(result,),
        unsupported=(UnsupportedFinding(path="mystery.xyz", reason="no declared path class"),),
        descriptor_sha256="abc123",
    )

    payload = json.loads(json.dumps(run_to_dict(run)))
    assert payload == {
        "schema_version": 1,
        "descriptor_sha256": "abc123",
        "exit_status": 2,  # passed check + unsupported present
        "results": [
            {
                "command": "pytest",
                "argv": ["uv", "run", "pytest", "-q"],
                "cwd": "sub",
                "cost": "standard",
                "timeout_seconds": 600,
                "skipped": False,
                "timed_out": False,
                "exit_code": 0,
                "duration_seconds": 1.5,
                "stdout": "ok\n",
                "stderr": "",
            }
        ],
        "unsupported": [{"path": "mystery.xyz", "reason": "no declared path class"}],
    }


def test_text_report_sanitizes_control_chars_json_does_not() -> None:
    # A hostile command name + captured stdout carrying an ANSI escape sequence.
    command = Command(name="evil\x1b[31m", argv=("echo", "\x1b]0;pwned\x07"), cwd=".")
    result = CheckResult(
        command=command,
        exit_code=1,
        duration_seconds=0.1,
        stdout="line1\x1b[2Joverwrite\r",
        stderr="",
        timed_out=False,
        cwd=".",
    )
    run = RunResult(
        results=(result,),
        unsupported=(UnsupportedFinding(path="weird\x1bname", reason="x\x07y"),),
        descriptor_sha256="abc",
    )

    text = render_run_text(run)
    assert "\x1b" not in text  # no raw ESC can reach the terminal
    assert "\x07" not in text  # no raw BEL either
    assert "\\x1b" in text  # ...it is shown as a visible escape instead
    assert "line1" in text  # legitimate text survives
    assert "\n" in text  # newlines in captured output are preserved (line structure)

    # The JSON seam is left to json.dumps -- it escapes controls as \uXXXX, not our \xNN.
    encoded = json.dumps(run_to_dict(run))
    assert "\\u001b" in encoded
    assert "\\x1b" not in encoded


# ----------------------------------------------------------------------------------
# Bounded capture (no OOM), no-orphan-on-exception, and real-subprocess decode/sanitize.
# ----------------------------------------------------------------------------------


def test_oversized_output_is_truncated_not_oomed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Lower the per-stream cap so the test stays fast (no need to emit 4 MiB). The command
    # writes 200_000 bytes -- >> the 1_000-byte cap AND >> the OS pipe buffer (~64 KiB), so
    # this proves both (a) memory stays bounded (capture is capped, overflow discarded) and
    # (b) no deadlock: the reader keeps draining past the cap, so the child never blocks.
    monkeypatch.setattr(runner_mod, "_MAX_CAPTURE_BYTES", 1000)
    command = _cmd("spew", _py("import sys; sys.stdout.write('A' * 200000)"))
    run = run_plan(plan=_plan([command]), target_root=tmp_path)

    (result,) = run.results
    assert result.exit_code == 0  # the command itself completed (was not blocked/killed)
    assert result.timed_out is False
    assert result.stdout.startswith("A" * 1000)  # captured exactly up to the cap
    assert "[output truncated at 1000 bytes]" in result.stdout  # explicit truncation marker
    assert len(result.stdout) < 1200  # bounded to ~cap + marker, NOT the full 200_000 bytes


def test_exception_mid_run_reaps_child_and_closes_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inject a KeyboardInterrupt (Ctrl-C) into the FIRST proc.wait (the timeout wait). The
    # try/except BaseException guard must tree-kill + reap the child and close its pipes
    # before re-raising -- never orphan a process or leak fds.
    captured: dict[str, subprocess.Popen[bytes]] = {}
    real_popen = subprocess.Popen

    def fake_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        proc = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        captured["proc"] = proc
        original_wait = proc.wait
        state = {"first": True}

        def boom_wait(timeout: float | None = None) -> int:
            if state["first"]:
                state["first"] = False
                raise KeyboardInterrupt("simulated Ctrl-C mid-run")
            return original_wait(timeout=timeout)  # the reap call proceeds normally

        proc.wait = boom_wait  # type: ignore[method-assign]
        return proc

    monkeypatch.setattr(runner_mod.subprocess, "Popen", fake_popen)

    command = _cmd("interrupted", _py("import time; time.sleep(30)"))
    with pytest.raises(KeyboardInterrupt):
        run_plan(plan=_plan([command]), target_root=tmp_path)

    proc = captured["proc"]
    assert proc.returncode is not None  # child was reaped (not left orphaned)
    assert proc.stdout is not None and proc.stdout.closed  # stdout pipe closed (no fd leak)
    assert proc.stderr is not None and proc.stderr.closed  # stderr pipe closed (no fd leak)


def test_non_utf8_child_output_decodes_without_crash(tmp_path: Path) -> None:
    # A real subprocess emits invalid UTF-8 on stdout. Capture must decode with
    # errors="replace" (never raise UnicodeDecodeError) and still preserve the valid tail.
    command = _cmd(
        "binary",
        _py("import sys; sys.stdout.buffer.write(b'\\xff\\xfe bad-utf8 \\x80 tail')"),
    )
    run = run_plan(plan=_plan([command]), target_root=tmp_path)

    (result,) = run.results
    assert result.exit_code == 0
    assert isinstance(result.stdout, str)  # decoded, not bytes
    assert "�" in result.stdout  # invalid bytes became the U+FFFD replacement char
    assert "bad-utf8" in result.stdout  # valid text survived
    assert "tail" in result.stdout


def test_real_subprocess_output_round_trips_through_sanitizer(tmp_path: Path) -> None:
    # End-to-end (not synthetic): a real child emits an ANSI escape, a TAB, and a newline.
    # render_run_text must neutralize the ESC while PRESERVING the tab and newline (layout).
    command = _cmd(
        "ansi",
        _py("import sys; sys.stdout.write('\\x1b[31mred\\x1b[0m\\tTABBED\\nSECOND')"),
    )
    run = run_plan(plan=_plan([command]), target_root=tmp_path)

    assert len(run.results) == 1
    text = render_run_text(run)
    assert "\x1b" not in text  # raw ESC neutralized
    assert "\\x1b" in text  # ...shown as a visible escape
    assert "red" in text and "TABBED" in text and "SECOND" in text  # legit text survives
    assert "\t" in text  # TAB preserved in captured block (finding 4)
    assert "\tTABBED" in text  # ...positioned exactly where the child emitted it
