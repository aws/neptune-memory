#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for _execute_live (live agent dispatch in worker-loop).

Tests the dispatch + poll loop logic with mock tmux-dispatch-task script
and mock graph calls. No graph container, no tmux session needed.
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

_BIN = Path(__file__).resolve().parent.parent / "bin"

# ---------------------------------------------------------------------------
# Helper: create a mock dispatch script
# ---------------------------------------------------------------------------

def _make_mock_dispatch(tmpdir: str, exit_code: int = 0, stderr: str = "") -> str:
    """Create a mock tmux-dispatch-task that returns a fixed exit code."""
    script = os.path.join(tmpdir, "tmux-dispatch-task")
    with open(script, "w") as f:
        f.write("#!/bin/bash\n")
        if stderr:
            f.write(f'echo "{stderr}" >&2\n')
        if exit_code == 0:
            f.write('echo "STAGING_PANE_ID=%99"\n')
            f.write('echo "LABEL=test-agent"\n')
            f.write('echo "STAGING_SLOT=0"\n')
            f.write('echo "STAGING_SESSION=work-staging-0"\n')
            f.write('echo "MIRROR_FIFO=/tmp/tmux-dispatch-mirror-test/pipe.fifo"\n')
            f.write('echo "Dispatched T-test1234 to test-agent"\n')
        f.write(f"exit {exit_code}\n")
    os.chmod(script, 0o755)
    return script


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


# ---------------------------------------------------------------------------
# Shared patch context: mock all external dependencies of live_dispatch
# ---------------------------------------------------------------------------

def _run_execute_live(task_id, label, script, tmpdir,
                      is_task_terminal=None,
                      task_update=None,
                      task_get=None,
                      graph_query=None,
                      log_metric=None,
                      is_shutdown=None,
                      mock_sp=None,
                      poll_interval=1):
    """Run _execute_live with all dependencies patched.

    Sets up unittest.mock.patch for all live_dispatch externals and
    calls _execute_live with the provided (or default) mocks.
    """
    if is_task_terminal is None:
        is_task_terminal = MagicMock(return_value=False)
    if task_update is None:
        task_update = MagicMock()
    if task_get is None:
        task_get = MagicMock(return_value='{"task": {"status": "active"}}')
    if graph_query is None:
        graph_query = MagicMock(return_value='{"results": []}')
    if log_metric is None:
        log_metric = MagicMock()
    if is_shutdown is None:
        is_shutdown = lambda: False
    if mock_sp is None:
        mock_sp = _make_mock_subprocess()

    with patch.object(_ld, 'TaskUpdate', task_update), \
         patch.object(_ld, 'TaskGet', task_get), \
         patch.object(_ld, 'GraphQuery', graph_query), \
         patch.object(_ld, '_is_task_terminal', is_task_terminal), \
         patch.object(_ld, '_sp', mock_sp), \
         patch.object(_ld, 'LIVE_POLL_INTERVAL', poll_interval):
        _ld._execute_live(task_id, label, script, tmpdir,
                          is_shutdown=is_shutdown, log_metric=log_metric)

    return task_update


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

print("Dispatch outcomes:")

@test("LIVE01: successful dispatch + immediate terminal → normal exit")
def _():
    task_update = MagicMock()
    with tempfile.TemporaryDirectory() as tmpdir:
        script = _make_mock_dispatch(tmpdir, exit_code=0)
        _run_execute_live("task/T-test1234", "test-agent", script, tmpdir,
                          is_task_terminal=MagicMock(return_value=True),
                          task_update=task_update,
                          poll_interval=1)
        assert not task_update.called, f"TaskUpdate called: {task_update.call_args_list}"


@test("LIVE02: dispatch returns exit 2 (staging busy) → task blocked")
def _():
    task_update = MagicMock()
    with tempfile.TemporaryDirectory() as tmpdir:
        script = _make_mock_dispatch(tmpdir, exit_code=2, stderr="prompt busy")
        _run_execute_live("task/T-test1234", "test-agent", script, tmpdir,
                          task_update=task_update)
        task_update.assert_called_once()
        args = task_update.call_args
        assert args[1]['status'] == 'blocked', f"Expected blocked, got {args}"
        assert 'staging slots busy' in args[1].get('outcome', '').lower()


@test("LIVE03: dispatch returns exit 3 (window not found) → task failed")
def _():
    task_update = MagicMock()
    with tempfile.TemporaryDirectory() as tmpdir:
        script = _make_mock_dispatch(tmpdir, exit_code=3, stderr="window not found")
        _run_execute_live("task/T-test1234", "test-agent", script, tmpdir,
                          task_update=task_update)
        task_update.assert_called_once()
        args = task_update.call_args
        assert args[1]['status'] == 'failed'


@test("LIVE04: dispatch returns exit 1 (error) → task failed")
def _():
    task_update = MagicMock()
    with tempfile.TemporaryDirectory() as tmpdir:
        script = _make_mock_dispatch(tmpdir, exit_code=1, stderr="general error")
        _run_execute_live("task/T-test1234", "test-agent", script, tmpdir,
                          task_update=task_update)
        task_update.assert_called_once()
        args = task_update.call_args
        assert args[1]['status'] == 'failed'


print("\nAck timeout:")

print("\nSIGTERM handling:")

@test("LIVE07: _shutdown flag during poll → exits quickly")
def _():
    task_update = MagicMock()
    task_get = MagicMock(return_value='{"task": {"status": "active"}}')
    with tempfile.TemporaryDirectory() as tmpdir:
        script = _make_mock_dispatch(tmpdir, exit_code=0)
        start = time.time()
        _run_execute_live("task/T-test1234", "test-agent", script, tmpdir,
                          task_update=task_update,
                          task_get=task_get,
                          is_shutdown=lambda: True,
                          poll_interval=1)
        elapsed = time.time() - start
        assert elapsed < 3, f"Took too long on shutdown: {elapsed}s"


@pytest.mark.parametrize("fn", [fn for _, fn in _CASES], ids=[name for name, _ in _CASES])
def test_case(fn):
    fn()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
