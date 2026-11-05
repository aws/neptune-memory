#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration test: worker-loop prompt size under ARG_MAX.

Creates a task with a large description (50KB), runs worker-loop with a
NEPTUNE_WORKER_CMD that captures the prompt arg, then verifies:
1. The worker did NOT crash with E2BIG / "Argument list too long"
2. The prompt passed to the worker is short (<2KB) — just the task ID reference
3. The worker can still read the full task description via TaskGet
4. The task reaches terminal state (done, not blocked)

This is the regression test for the ARG_MAX crash reported from 7:DDL where
ProcedureRun tasks with large procedure bodies (~25KB) + constraints (~30KB)
exceeded the OS limit for execve() arguments.

Requires: NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

_BIN = Path(__file__).resolve().parent.parent / "bin"
_WORKER_LOOP = str(_BIN / "worker-loop")
_CAPTURE_WORKER = str(Path(__file__).resolve().parent / "capture_worker.py")

def _test_scope():
    return json.loads(ScopeCreate('test-scope-worker-prompt', kind='project'))['id']

# Keys to strip from env (don't pass prod creds to child)
_STRIP_ENV_KEYS = {"AWS_PROFILE", "AWS_DEFAULT_PROFILE"}


from _run_session import session_args  # noqa: E402  (USI 3a)

def _run_worker_loop(task_id: str, capture_dir: str, timeout: int = 60):
    """Run worker-loop with NEPTUNE_WORKER_CMD pointing to capture_worker.py."""
    worker_cmd = f"{sys.executable} {_CAPTURE_WORKER}"
    env = {
        **os.environ,
        "NEPTUNE_WORKER_CMD": worker_cmd,
        "CAPTURE_DIR": capture_dir,
        "TMUX_PANE": "%99",
        "TMUX": "/tmp/tmux-test/default,12345,0",
    }
    for k in _STRIP_ENV_KEYS:
        env.pop(k, None)
    cmd = [sys.executable, _WORKER_LOOP,
           "--task", task_id,
           "--agent", "test-agent",
           "--cli-options=--trust-all-tools", *session_args(task_id)]

    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          timeout=timeout + 10, cwd=capture_dir)
    return proc


def _diag(tmpdir, proc):
    """Collect diagnostic info from capture_dir and worker-loop output.

    capture_worker.py writes diagnostics to CAPTURE_DIR. worker-loop
    redirects the child's stdout/stderr to its own output.log (not to
    proc.stderr). So we check both the capture_dir files AND the
    worker-loop run dir for output.log.
    """
    parts = []
    # Check error.json from capture_worker.py
    error_path = Path(tmpdir) / "error.json"
    if error_path.exists():
        parts.append(f"error.json: {error_path.read_text()}")
    # List files in capture_dir
    files = list(Path(tmpdir).glob("*.json"))
    parts.append(f"capture_dir files: {[f.name for f in files]}")
    # Find worker-loop's output.log (child stdout/stderr goes here)
    for log in Path(tmpdir).rglob("output.log"):
        content = log.read_text()
        parts.append(f"output.log (last 300): {content[-300:]}")
    # worker-loop's own stderr (limited)
    if proc.stderr:
        parts.append(f"worker-loop stderr (last 200): {proc.stderr[-200:]}")
    return " | ".join(parts)


def _get_task_status(task_id):
    """Get the current status of a task."""
    info = json.loads(TaskGet(task_id=task_id))
    return info.get("task", {}).get("status", "unknown")


def _create_and_claim(title, description):
    """Create a task and claim it (mirrors what supervisor does before worker-loop)."""
    r = json.loads(TaskCreate(title=title, description=description, priority="medium", scope_id=_test_scope()))
    task_id = r["id"]
    Claim(task_id=task_id)
    return task_id


@test("ARG_MAX-01: Large task description does not crash worker spawn")
def _():
    # Create a task with 50KB description (simulates realistic ProcedureRun payload:
    # ~25KB procedure body + ~30KB constraints = ~55KB total)
    large_desc = "X" * 50_000
    task_id = _create_and_claim(
        "ARG_MAX integration test",
        f"Echo this back: {large_desc}"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        proc = _run_worker_loop(task_id, tmpdir, timeout=45)

        # Check for error.json first (diagnostic from capture_worker.py)
        error_path = Path(tmpdir) / "error.json"
        if error_path.exists():
            error_info = json.loads(error_path.read_text())
            assert False, f"capture_worker.py error: {error_info}"

        # Worker MUST NOT crash with E2BIG
        assert "Argument list too long" not in proc.stderr, \
            f"Worker crashed with ARG_MAX: {_diag(tmpdir, proc)}"
        assert proc.returncode == 0, \
            f"Worker exited {proc.returncode}: {_diag(tmpdir, proc)}"

        # Read captured prompt
        captured_path = Path(tmpdir) / "captured_prompt.json"
        assert captured_path.exists(), \
            f"capture_worker.py didn't run: {_diag(tmpdir, proc)}"
        captured = json.loads(captured_path.read_text())

        # Prompt MUST be short — just task_id reference, not inlined description
        assert captured["prompt_len"] < 2048, \
            f"Prompt too large ({captured['prompt_len']} bytes) — description is being inlined!"
        assert "XXXXX" not in captured["prompt"], \
            "Prompt contains task description content — should only have task_id"
        assert task_id.split("/")[-1] in captured["prompt"], \
            f"Prompt doesn't contain task_id {task_id}"

        # Worker should have read the full description via TaskGet
        task_info_path = Path(tmpdir) / "task_info.json"
        assert task_info_path.exists(), \
            f"Worker couldn't read task via TaskGet: {_diag(tmpdir, proc)}"
        task_info = json.loads(task_info_path.read_text())
        assert task_info["desc_len"] >= 50_000, \
            f"Worker couldn't read full description via TaskGet (got {task_info['desc_len']} bytes)"

        # Task MUST reach 'done' status (not blocked from failed TaskUpdate)
        status = _get_task_status(task_id)
        assert "done" in status, \
            f"Task should be done but is '{status}' — TaskUpdate likely failed"


@test("ARG_MAX-02: Prompt instructs worker to call TaskGet")
def _():
    task_id = _create_and_claim(
        "ARG_MAX TaskGet instruction test",
        "Simple task for prompt verification"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        proc = _run_worker_loop(task_id, tmpdir, timeout=45)



        # Check for error.json first (diagnostic from capture_worker.py)
        error_path = Path(tmpdir) / "error.json"
        if error_path.exists():
            error_info = json.loads(error_path.read_text())
            assert False, f"capture_worker.py error: {error_info}"

        assert proc.returncode == 0, \
            f"Worker failed: {_diag(tmpdir, proc)}"

        captured = json.loads((Path(tmpdir) / "captured_prompt.json").read_text())
        prompt = captured["prompt"]

        # Must instruct the agent to read its task
        assert "TaskGet" in prompt, "Prompt must instruct worker to call TaskGet"
        assert task_id.split("/")[-1] in prompt, "Prompt must contain the task_id"

        # Must include precondition check
        assert "PRECONDITION" in prompt, "Prompt must include precondition check"
        assert "BLOCK" in prompt, "Precondition check must instruct agent to block on missing resources"


@test("ARG_MAX-03: Retry prompt is short and includes precondition check")
def _():
    """Verify the retry (attempt > 1) prompt also excludes descriptions
    and includes the PRECONDITION CHECK. Reads _build_prompt source to
    verify structure without executing it (avoids import complexity)."""
    import ast as _ast
    wl_path = str(Path(__file__).resolve().parent.parent / "bin" / "worker-loop")
    with open(wl_path) as f:
        source = f.read()

    # Find the retry branch: the else-block of _build_prompt's attempt check.
    # Parse rather than regex-match, so the check survives statements placed
    # before the branch's `return` (2.41.22 computes the retry wording first).
    fn = next(n for n in _ast.walk(_ast.parse(source))
              if isinstance(n, _ast.FunctionDef) and n.name == "_build_prompt")
    branch = next((n for n in _ast.walk(fn) if isinstance(n, _ast.If) and n.orelse), None)
    assert branch, "Could not find retry branch in _build_prompt"
    retry_source = "\n".join(_ast.get_source_segment(source, n) for n in branch.orelse)

    # Must NOT inline task description
    assert "Task description:" not in retry_source, \
        "Retry prompt still inlines task description"
    assert "{desc}" not in retry_source, \
        "Retry prompt still references desc variable"

    # Must instruct agent to read task
    assert "TaskGet" in retry_source, \
        "Retry prompt must instruct agent to call TaskGet"

    # Must include precondition check
    assert "PRECONDITION" in retry_source, \
        "Retry prompt must include precondition check"

    # Must indicate retry
    assert "RETRY" in retry_source, \
        "Retry prompt must indicate it's a retry"

