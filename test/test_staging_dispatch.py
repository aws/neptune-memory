#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for staging session live dispatch (_execute_live v2).

Tests the staging session lifecycle:
  swap-out → dispatch → poll (mirror) → swap-back

All tmux commands and graph calls are mocked. No graph container,
no tmux session needed.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# Each @test case is registered here and runs as one pytest case
# (test_case at the end of the file), in definition order. A script run goes
# through pytest.main, so every lane runs and counts the same cases.
_CASES = []


def test(name):
    def decorator(fn):
        _CASES.append((name, fn))
    return decorator


test.__test__ = False  # the registering decorator, not a case


# ---------------------------------------------------------------------------
# Import from the extracted module
# ---------------------------------------------------------------------------
import neptune_memory.live_dispatch as _ld


def _make_mock_subprocess():
    """Create a mock subprocess module for tests (no real tmux calls).

    Dispatch scripts (cmd[0] contains "dispatch-task") are delegated to
    real subprocess — they're bash scripts that emit staging info.
    Health check tmux commands return sensible defaults:
    - display-message #{pane_dead}: rc=0, stdout="0" (pane alive)
    - display-message #{session_name}: rc=0, stdout=staging session name
    - capture-pane: rc=0, stdout="" (no "Session ended" text)
    - send-keys: rc=0 (success)
    Other tmux commands return rc=1 (conservative default).
    """
    import types as _types
    _mock_sp = _types.ModuleType("subprocess")
    _mock_sp.DEVNULL = subprocess.DEVNULL
    _mock_sp.PIPE = subprocess.PIPE
    _mock_sp.TimeoutExpired = subprocess.TimeoutExpired
    _mock_sp.SubprocessError = subprocess.SubprocessError
    def _mock_run(cmd, **kwargs):
        # Dispatch scripts run as real processes
        if isinstance(cmd, (list, tuple)) and len(cmd) >= 1 and \
           "dispatch-task" in str(cmd[0]):
            return subprocess.run(cmd, **kwargs)
        r = MagicMock()
        if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == "tmux":
            if "display-message" in cmd:
                r.returncode = 0
                if "#{pane_dead}" in cmd:
                    r.stdout = "0"
                elif "#{session_name}" in cmd:
                    r.stdout = "work-staging-0"
                else:
                    r.stdout = ""
            elif "capture-pane" in cmd:
                r.returncode = 0
                r.stdout = ""
            elif "send-keys" in cmd:
                r.returncode = 0
                r.stdout = ""
            else:
                r.returncode = 1
                r.stdout = ""
        else:
            r.returncode = 1
            r.stdout = ""
        r.stderr = ""
        return r
    _mock_sp.run = _mock_run
    _mock_sp.Popen = subprocess.Popen
    _mock_sp.CompletedProcess = subprocess.CompletedProcess
    return _mock_sp


def _make_mock_dispatch(tmpdir: str, exit_code: int = 0, stderr: str = "",
                        emit_staging: bool = True) -> str:
    """Create a mock tmux-dispatch-task.

    On exit_code=0, emits staging info (STAGING_PANE_ID, LABEL, MIRROR_FIFO)
    so _execute_live can parse them and _swap_back is exercised.
    """
    script = os.path.join(tmpdir, "tmux-dispatch-task")
    with open(script, "w") as f:
        f.write("#!/bin/bash\n")
        if stderr:
            f.write(f"echo '{stderr}' >&2\n")
        if exit_code == 0 and emit_staging:
            f.write("echo 'STAGING_PANE_ID=%99'\n")
            f.write("echo 'LABEL=test-agent'\n")
            f.write("echo 'STAGING_SLOT=0'\n")
            f.write("echo 'STAGING_SESSION=work-staging-0'\n")
            f.write("echo 'MIRROR_FIFO=/tmp/tmux-dispatch-mirror-test/pipe.fifo'\n")
            f.write("echo 'Dispatched T-test0001 to test-agent'\n")
        elif exit_code == 0:
            f.write("echo 'Dispatched T-test0001 to test-agent'\n")
        f.write(f"exit {exit_code}\n")
    os.chmod(script, 0o755)
    return script


def _patched_execute(task_id, label, script, tmpdir,
                     is_task_terminal=None,
                     task_update=None,
                     task_get=None,
                     graph_query=None,
                     log_metric=None,
                     is_shutdown=None,
                     mock_sp=None,
                     swap_back=None,
                     poll_interval=0.1,
                     parked=False,
                     timeout=None):
    """Run _execute_live with all dependencies patched via unittest.mock.patch.

    Returns (task_update_mock, swap_calls) for assertions.
    """
    if is_task_terminal is None:
        is_task_terminal = MagicMock(return_value=False)
    if task_update is None:
        task_update = MagicMock()
    if task_get is None:
        task_get = MagicMock(return_value='{"task": {"status": "active"}}')
    if graph_query is None:
        graph_query = MagicMock(return_value='{"results": [{"name": "test-submitter"}]}')
    if log_metric is None:
        log_metric = MagicMock()
    if is_shutdown is None:
        is_shutdown = lambda: False
    if mock_sp is None:
        mock_sp = _make_mock_subprocess()

    swap_calls = []
    if swap_back is None:
        def _capture_swap(*a, **k):
            swap_calls.append((a, k))
        swap_back = _capture_swap

    patches = [
        patch.object(_ld, 'TaskUpdate', task_update),
        patch.object(_ld, 'TaskGet', task_get),
        patch.object(_ld, 'GraphQuery', graph_query),
        patch.object(_ld, '_is_task_terminal', is_task_terminal),
        patch.object(_ld, '_log_metric', log_metric, create=True),
        patch.object(_ld, '_sp', mock_sp),
        patch.object(_ld, '_swap_back', swap_back),
        patch.object(_ld, 'LIVE_POLL_INTERVAL', poll_interval),
    ]
    if timeout is not None:
        patches.append(patch.object(_ld, 'LIVE_DISPATCH_TIMEOUT', timeout))

    for p in patches:
        p.start()
    try:
        _ld._execute_live(task_id, label, script, tmpdir,
                          parked=parked, is_shutdown=is_shutdown)
    finally:
        for p in patches:
            p.stop()

    return task_update, swap_calls


# ===========================================================================
# Tests
# ===========================================================================

@test("STG-LIVE01: dispatch success + terminal → swap-back called")
def _():
    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0)
        task_update, swap_calls = _patched_execute(
            "T-test0001", "test-agent", script, td,
            is_task_terminal=MagicMock(side_effect=[False, True]),
            task_get=MagicMock(return_value='{"task": {"status": "active"}}'))

    # Task should NOT have been blocked
    for c in task_update.call_args_list:
        assert "blocked" not in str(c), f"Unexpected blocked call: {c}"

    # _swap_back MUST have been called with staging info
    assert len(swap_calls) == 1, f"Expected 1 _swap_back call, got {len(swap_calls)}"
    assert swap_calls[0][0][0] == "%99", f"Wrong staging_pane_id: {swap_calls[0][0][0]}"
    assert swap_calls[0][0][1] == "test-agent", f"Wrong label: {swap_calls[0][0][1]}"


@test("STG-LIVE02: dispatch exit 3 (window not found) → failed, no swap-back")
def _():
    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=3, stderr="window not found")
        task_update, swap_calls = _patched_execute(
            "T-test0002", "test-agent", script, td)

    blocked = [c for c in task_update.call_args_list if "failed" in str(c)]
    assert len(blocked) > 0, "Task should be failed on dispatch failure"
    assert len(swap_calls) == 0, "No swap-back when dispatch fails (nothing to swap)"


@test("STG-LIVE03: dispatch exit 2 (staging busy) → blocked, no swap-back")
def _():
    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=2, stderr="staging busy")
        task_update, swap_calls = _patched_execute(
            "T-test0003", "test-agent", script, td)

    blocked = [c for c in task_update.call_args_list if "blocked" in str(c)]
    assert len(blocked) > 0, "Task should be blocked on staging busy"
    assert len(swap_calls) == 0, "No swap-back when staging busy"


@test("STG-LIVE04: health check detects dead pane → blocked + swap-back")
def _():
    import types
    real_sp = subprocess
    mock_sp = types.ModuleType("subprocess")
    mock_sp.DEVNULL = real_sp.DEVNULL
    mock_sp.PIPE = real_sp.PIPE
    # Simulate: tmux display-message returns pane_dead=1 (pane process exited)
    # Must differentiate between queries — returning "1" for ALL display-message
    # calls makes the PID-recycling guard fire instead of the pane_dead path.
    def _dead_pane_run(cmd, **kwargs):
        if cmd and cmd[0] == "tmux":
            r = MagicMock()
            r.returncode = 0
            if "display-message" in cmd:
                # Check what's being queried
                fmt = next((a for a in cmd if '#{' in a), '')
                if 'pane_dead' in fmt:
                    r.stdout = "1\n"  # pane is dead
                elif 'session_name' in fmt:
                    r.stdout = "work-staging-0\n"  # correct session
                else:
                    r.stdout = "0\n"  # default for other queries
            else:
                r.stdout = ""
            r.stderr = ""
            return r
        return real_sp.run(cmd, **kwargs)
    mock_sp.run = _dead_pane_run
    mock_sp.Popen = real_sp.Popen

    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0)
        task_update, swap_calls = _patched_execute(
            "T-test0004", "test-agent", script, td,
            is_task_terminal=MagicMock(return_value=False),
            task_get=MagicMock(return_value='{"task": {"status": "active"}}'),
            mock_sp=mock_sp)

    blocked = [c for c in task_update.call_args_list if "blocked" in str(c)]
    assert len(blocked) > 0, "Task should be blocked when pane dies"
    assert len(swap_calls) == 1, f"swap-back must be called, got {len(swap_calls)}"


@test("STG-LIVE05: Claim + terminal → normal exit + swap-back")
def _():
    import types
    real_sp = subprocess
    mock_sp = types.ModuleType("subprocess")
    mock_sp.DEVNULL = real_sp.DEVNULL
    mock_sp.PIPE = real_sp.PIPE
    mock_sp.TimeoutExpired = real_sp.TimeoutExpired
    mock_sp.SubprocessError = real_sp.SubprocessError
    def _smart_run(cmd, **kwargs):
        if cmd and cmd[0] == "tmux":
            r = MagicMock()
            r.returncode = 0
            r.stdout = "work-staging-0\n"
            r.stderr = ""
            return r
        return real_sp.run(cmd, **kwargs)
    mock_sp.run = _smart_run
    mock_sp.Popen = real_sp.Popen
    mock_sp.CompletedProcess = real_sp.CompletedProcess

    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0)
        task_update, swap_calls = _patched_execute(
            "T-test0005", "test-agent", script, td,
            is_task_terminal=MagicMock(side_effect=[False, False, True]),
            task_get=MagicMock(return_value='{"task": {"status": "active"}}'),
            mock_sp=mock_sp)

    for c in task_update.call_args_list:
        assert "blocked" not in str(c), f"Task should not be blocked: {c}"
    assert len(swap_calls) == 1, "swap-back must be called on normal exit"


@test("STG-LIVE06: _shutdown flag → exits quickly + swap-back called")
def _():
    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0)
        task_update, swap_calls = _patched_execute(
            "T-test0006", "test-agent", script, td,
            task_get=MagicMock(return_value='{"task": {"status": "active"}}'),
            is_shutdown=lambda: True)

    # _execute_live marks task blocked on shutdown (interrupted dispatch)
    blocked = [c for c in task_update.call_args_list if "blocked" in str(c)]
    assert len(blocked) >= 1, "Should mark blocked on shutdown (interrupted)"
    assert len(swap_calls) == 1, "swap-back must be called even on shutdown"


@test("STG-LIVE07: dispatch error exit 1 → failed, no swap-back")
def _():
    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=1, stderr="general error")
        task_update, swap_calls = _patched_execute(
            "T-test0007", "test-agent", script, td)

    blocked = [c for c in task_update.call_args_list if "failed" in str(c)]
    assert len(blocked) > 0, "Task should be failed on dispatch error"
    assert len(swap_calls) == 0, "No swap-back when dispatch fails"


@test("STG-LIVE08: dispatch exit 0 without staging info → logs warning + swap-back skipped")
def _():
    """R3 M3: malformed dispatch output. _swap_back should be skipped safely."""
    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0, emit_staging=False)
        task_update, swap_calls = _patched_execute(
            "T-test0008", "test-agent", script, td,
            is_task_terminal=MagicMock(side_effect=[False, True]),
            task_get=MagicMock(return_value='{"task": {"status": "active"}}'))

    # With no staging info, swap-back should be skipped (guard condition)
    assert len(swap_calls) == 0, "swap-back should be skipped when staging info missing"


@test("STG-LIVE09: LIVE_DISPATCH_TIMEOUT fires → blocked + swap-back")
def _():
    """Execution timeout marks blocked and swaps back."""
    # Build a custom mock_sp that returns sensible health-check defaults
    # but does NOT trigger pane-dead or pane-gone (so the timeout fires).
    mock_sp = _make_mock_subprocess()

    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0)

        # We need to disable the health check to avoid hitting fake pane IDs.
        # Patch _check_pane_health to always return ALIVE.
        with patch.object(_ld, '_check_pane_health',
                          return_value=_ld.PaneStatus.ALIVE):
            task_update, swap_calls = _patched_execute(
                "T-test0009", "test-agent", script, td,
                is_task_terminal=MagicMock(return_value=False),
                mock_sp=mock_sp,
                timeout=1)

    blocked = [c for c in task_update.call_args_list if "blocked" in str(c)]
    assert len(blocked) > 0, "Task should be blocked on dispatch timeout"
    assert any("timed out" in str(c).lower() for c in blocked), \
        "Outcome should mention timeout"
    assert len(swap_calls) == 1, "swap-back must be called on timeout"


# ===========================================================================
# STG-LIVE10: Health check detects pane-gone via empty output (rc=0, empty)
#   Regression: tmux display-message returns rc=0 with empty stdout for
#   nonexistent panes. The old code only checked returncode != 0, so it
#   never detected the dead pane. Fix checks stdout.strip() is non-empty.
# ===========================================================================
@test("STG-LIVE10: health check detects pane-gone via rc=0 + empty stdout")
def _():
    import types
    real_sp = subprocess
    mock_sp = types.ModuleType("subprocess")
    mock_sp.DEVNULL = real_sp.DEVNULL
    mock_sp.PIPE = real_sp.PIPE

    call_count = [0]
    def _empty_pane_run(cmd, **kwargs):
        if cmd and cmd[0] == "tmux":
            r = MagicMock()
            # Simulate killed pane: rc=0 but empty output (just a newline)
            r.returncode = 0
            r.stdout = "\n"  # tmux returns newline-only for dead panes
            r.stderr = ""
            call_count[0] += 1
            return r
        return real_sp.run(cmd, **kwargs)
    mock_sp.run = _empty_pane_run
    mock_sp.Popen = real_sp.Popen

    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0)
        task_update, swap_calls = _patched_execute(
            "T-test0010", "test-agent", script, td,
            mock_sp=mock_sp)

    # Task should be blocked (pane destroyed externally)
    blocked = [c for c in task_update.call_args_list if "blocked" in str(c)]
    assert len(blocked) > 0, \
        f"Task should be blocked when pane returns empty output (calls: {task_update.call_args_list})"
    assert any("destroyed" in str(c).lower() or "pane" in str(c).lower()
               for c in blocked), \
        f"Outcome should mention destroyed pane"
    # staging_pane_id should be set to None (skip swap-back in finally)
    # — verified by the return from _execute_live without swap-back for the pane


# ===========================================================================
# STG-LIVE11: Parked dispatch passes --parked --agent-dir to dispatch script
#   Regression: parked agents must use _execute_live with parked=True,
#   which passes --parked and --agent-dir to tmux-dispatch-task.
# ===========================================================================
@test("STG-LIVE11: parked dispatch passes --parked --agent-dir flags")
def _():
    import types
    real_sp = subprocess
    mock_sp = types.ModuleType("subprocess")
    mock_sp.DEVNULL = real_sp.DEVNULL
    mock_sp.PIPE = real_sp.PIPE

    dispatch_args = []
    def _capture_run(cmd, **kwargs):
        r = MagicMock()
        if cmd and isinstance(cmd, list):
            cmd_str = str(cmd[0])
            if 'dispatch-task' in cmd_str or cmd_str.endswith('.sh'):
                dispatch_args.append(list(cmd))
                r.returncode = 0
                r.stdout = "STAGING_PANE_ID=%99\nLABEL=test-agent\nMIRROR_FIFO=/tmp/fake.fifo\nSTAGING_SESSION=work-staging-0\nSTAGING_SLOT=0\n"
                r.stderr = ""
                return r
        # Default: empty output = pane gone (fast exit from health check)
        r.returncode = 0
        r.stdout = "\n"
        r.stderr = ""
        return r
    mock_sp.run = _capture_run
    mock_sp.Popen = real_sp.Popen

    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0)
        _patched_execute(
            "T-test0011", "test-agent", script, td,
            mock_sp=mock_sp, parked=True)

    assert len(dispatch_args) > 0, \
        f"Dispatch script should have been called"
    cmd = dispatch_args[0]
    assert "--parked" in cmd, f"--parked not in dispatch args: {cmd}"
    assert "--agent-dir" in cmd, f"--agent-dir not in dispatch args: {cmd}"


# ===========================================================================
# STG-LIVE12: Parked dispatch passes --parked to swap-back
#   Regression: ParkFromStaging should destroy the pane, not return to work.
#   The swap-back call must include --parked when parked=True.
# ===========================================================================
@test("STG-LIVE12: parked swap-back receives --parked flag")
def _():
    import types
    real_sp = subprocess
    mock_sp = types.ModuleType("subprocess")
    mock_sp.DEVNULL = real_sp.DEVNULL
    mock_sp.PIPE = real_sp.PIPE

    def _mock_run(cmd, **kwargs):
        r = MagicMock()
        if cmd and isinstance(cmd, list):
            cmd_str = str(cmd[0])
            if 'dispatch-task' in cmd_str or cmd_str.endswith('.sh'):
                r.returncode = 0
                r.stdout = "STAGING_PANE_ID=%99\nLABEL=test-agent\nMIRROR_FIFO=/tmp/fake.fifo\nSTAGING_SESSION=work-staging-0\nSTAGING_SLOT=0\n"
                r.stderr = ""
                return r
            # Differentiate health check queries
            if cmd[0] == "tmux" and "display-message" in cmd:
                fmt = next((a for a in cmd if '#{' in a), '')
                r.returncode = 0
                if 'pane_dead' in fmt:
                    r.stdout = "0\n"  # pane alive
                elif 'session_name' in fmt:
                    r.stdout = "work-staging-0\n"  # correct session
                else:
                    r.stdout = "0\n"
                r.stderr = ""
                return r
        # Default for capture-pane etc
        r.returncode = 0
        r.stdout = "0\n"
        r.stderr = ""
        return r
    mock_sp.run = _mock_run
    mock_sp.Popen = real_sp.Popen

    # Task becomes terminal after a few polls → normal exit → swap-back in finally
    terminal_calls = [0]
    def _terminal(tid):
        terminal_calls[0] += 1
        return terminal_calls[0] >= 3
    is_task_terminal = _terminal

    swap_calls = []
    def _capture_swap(*a, **k):
        swap_calls.append(k)

    with tempfile.TemporaryDirectory() as td:
        script = _make_mock_dispatch(td, exit_code=0)
        _patched_execute(
            "T-test0012", "test-agent", script, td,
            is_task_terminal=is_task_terminal,
            mock_sp=mock_sp,
            swap_back=_capture_swap,
            parked=True)

    assert len(swap_calls) > 0, \
        f"swap-back should be called on normal exit"
    assert swap_calls[0].get('parked') is True, \
        f"swap-back should receive parked=True, got: {swap_calls[0]}"


@pytest.mark.parametrize("fn", [fn for _, fn in _CASES], ids=[name for name, _ in _CASES])
def test_case(fn):
    fn()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
