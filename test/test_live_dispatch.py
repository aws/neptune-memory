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


@test("LIVE08: dispatch returns exit 5 → blocked, outcome carries the script's stderr")
def _():
    calls = []
    err = ("[dispatch] waiting for parked agent prompt...\n"
           "--- pane %7 screen (last 200 lines) ---\n"
           "⠧ Launching...\n"
           "Error: parked agent not ready after 60s — MCP startup timeout\n")
    dr = subprocess.CompletedProcess(["tmux-dispatch-task"], 5, "", err)
    with patch.object(_ld, "TaskUpdate", lambda **kw: calls.append(kw)):
        assert _ld._handle_dispatch_exit_code(dr, "T-00000005", "LB") is False
    assert len(calls) == 1 and calls[0]["status"] == "blocked", calls
    out = calls[0]["outcome"]
    first, _, rest = out.partition("\n")
    assert first == "Agent 'LB' starting — MCP not ready yet, retry shortly", out
    assert rest.startswith("--- dispatch stderr ---\n"), out
    assert "⠧ Launching..." in rest and rest.endswith("MCP startup timeout"), out
    # No stderr: the outcome is the one line it always was.
    calls.clear()
    dr = subprocess.CompletedProcess(["tmux-dispatch-task"], 5, "", "")
    with patch.object(_ld, "TaskUpdate", lambda **kw: calls.append(kw)):
        _ld._handle_dispatch_exit_code(dr, "T-00000005", "LB")
    assert calls[0]["outcome"] == "Agent 'LB' starting — MCP not ready yet, retry shortly"


@test("LIVE09: exit 5 outcome keeps the end of a long stderr, capped")
def _():
    err = "x" * 40000 + "\nError: parked agent not ready after 60s — MCP startup timeout"
    out = _ld._rc5_outcome("LB", err)
    body = out.split("\n--- dispatch stderr ---\n", 1)[1]
    note, _, kept = body.partition("\n")
    assert len(kept) == _ld._RC5_STDERR_CAP, len(kept)
    assert note == f"[first {len(err) - _ld._RC5_STDERR_CAP} chars left out]", note
    assert kept.endswith("MCP startup timeout")


def _diag_harness(tmp, pane_alive):
    """Run the dispatch script's ready-timeout-diag block (sourced alone)
    against a fake tmux on PATH and a fake kiro-cli process whose HOME holds
    a kiro-cli 3 log directory. Returns (stdout, the process's pid)."""
    src = (_BIN / "tmux" / "tmux-dispatch-task").read_text()
    block = (src.split("# >>> ready-timeout-diag", 1)[1].split("\n", 1)[1]
             .split("# <<< ready-timeout-diag", 1)[0])
    tmp = Path(tmp)
    home = tmp / "home"
    fakebin = tmp / "bin"
    fakebin.mkdir()
    screen = "\n".join([f"line {i}" for i in range(300)] + ["é" * 600, "⠧ Launching..."])
    (tmp / "screen.txt").write_text(screen + "\n")
    alive = "1" if pane_alive else "0"
    (fakebin / "tmux").write_text(f"""#!/bin/bash
case "$*" in
  *capture-pane*) cat {tmp}/screen.txt ;;
  *display-message*)
    [ "{alive}" = 1 ] || {{ echo "can't find pane" >&2; exit 1; }}
    case "$*" in *pane_dead*) echo "dead=0 dead_status= cmd=kiro-cli" ;; *) echo "%7" ;; esac ;;
  *) exit 1 ;;
esac
""")
    (fakebin / "tmux").chmod(0o755)
    # The fake kiro-cli: a shell with one child, started with the fake HOME.
    proc = subprocess.Popen(["bash", "-c", "sleep 30 & wait"],
                            env={**os.environ, "HOME": str(home),
                                 "XDG_RUNTIME_DIR": str(tmp / "xdg")})
    try:
        logdir = home / ".kiro" / "logs" / f"20261130T000000000-{proc.pid}"
        logdir.mkdir(parents=True)
        (logdir / "kiro.log").write_text("".join(f'{{"n":{i}}}\n' for i in range(100)))
        (logdir / "mcp.log").write_text('{"message":"mcp.connect.pending"}\n')
        since = int(time.time()) - 5
        time.sleep(0.2)  # let bash start its child
        pid = str(proc.pid) if pane_alive else ""
        sh = (f"set -euo pipefail\nLABEL=LB\n{block}\n"
              f'ready_timeout_diag %7 "{pid}" {since}\n')
        # The script's own HOME differs from the pane's when the pane is
        # alive: the log root must come from the pane's environment.
        r = subprocess.run(["bash", "-c", sh], capture_output=True, timeout=30,
                           env={**os.environ, "PATH": f"{fakebin}:{os.environ['PATH']}",
                                "HOME": str(tmp / "otherhome") if pane_alive else str(home)})
    finally:
        proc.kill()
        proc.wait()
    assert r.returncode == 0, r.stderr
    return r.stdout.decode("utf-8"), proc.pid  # strict decode, as the worker does


@test("LIVE10: ready-timeout diagnostics dump the pane, processes and kiro-cli logs, capped")
def _():
    with tempfile.TemporaryDirectory() as tmp:
        out, pid = _diag_harness(tmp, pane_alive=True)
    assert "--- ready-timeout diagnostics for 'LB': pane %7" in out, out
    assert "pane state: dead=0" in out, out
    screen = out.split("screen (last 200 lines) ---\n", 1)[1].split("\nprocesses", 1)[0]
    assert "⠧ Launching..." in screen and "line 299" in screen, screen
    assert "line 50\n" not in screen, screen          # only the last 200 lines
    assert len(screen) <= 7001, len(screen)           # char cap (+ newline)
    assert "é" * 400 in screen and "é" * 401 not in screen  # lines cut to 400 chars
    assert f"{pid} " in out.split("processes", 1)[1].split("\n", 1)[0], out
    # The log dir is found under the pane's HOME (its environment), by pid.
    assert f"20261130T000000000-{pid}/kiro.log (last 40 lines)" in out, out
    assert '{"n":99}' in out and '{"n":59}' not in out, out
    assert "mcp.connect.pending" in out, out
    assert out.rstrip().endswith("--- end of ready-timeout diagnostics ---"), out


@test("LIVE11: ready-timeout diagnostics when the pane is already gone")
def _():
    with tempfile.TemporaryDirectory() as tmp:
        out, pid = _diag_harness(tmp, pane_alive=False)
    assert "pane %7 no longer exists" in out, out
    assert "processes" not in out, out
    # No pid: the newest log directory changed since the launch.
    assert f"20261130T000000000-{pid}/kiro.log (last 40 lines)" in out, out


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
