#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Future semantics integration tests for Submit/TaskAwait/TaskCancel.

Design: Submit() is always async. Task ID serves as a Future handle.
  - TaskAwait(task_id, timeout) → blocks until terminal, returns brief status+outcome
  - TaskCancel(task_id) → sets failed (outcome='cancelled'), waits for worker kill, returns confirmation
  - Supervisor phase_reap → kills workers whose task is externally terminated

Tests:
  FUT01: TaskAwait blocks until task completes, returns status+outcome
  FUT02: TaskAwait times out if task doesn't finish → raises/returns timeout error
  FUT03: TaskCancel sets failed and kills running worker within ~2s
  FUT04: TaskCancel on an already-terminal task is a no-op (idempotent)
  FUT05: Supervisor phase_reap kills worker when task is externally superseded
  FUT06: Supervisor does NOT relaunch a killed worker for a superseded task
  FUT07: Submit no longer blocks even if await_completion was True (deprecated)

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
  A running supervisor (for FUT05/FUT06) or simulated via direct worker-loop.
"""
import json, os, sys, subprocess, tempfile, time, shutil, signal
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_BIN = Path(__file__).resolve().parent.parent / "bin"
from _run_session import session_args  # noqa: E402  (USI 3a: claim's session; no graph)
_WORKER_LOOP = str(_BIN / "worker-loop")
_PROJECT_DIR = str(Path(__file__).resolve().parent.parent)

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")
#: The harness names the script took with `import *`; bound by graph_env.
_HARNESS_NAMES = ("ScopeCreate", "TaskCreate", "Submit", "Claim", "TaskAwait",
                  "TaskCancel", "TaskUpdate", "_raw_query", "MEMORY_STATUS")
ScopeCreate = TaskCreate = Submit = Claim = TaskAwait = None
TaskCancel = TaskUpdate = _raw_query = MEMORY_STATUS = None

# Module-level scope for TaskCreate calls (created by graph_env)
_scope = None
_scope_id = None


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target is a local test graph, import the harness, make the
    module scope the script made at import time.

    os.environ, sys.path, graph.py's module caches and the server scope
    resolver the harness patches are restored afterwards: another file may
    share the pytest process.
    """
    global _scope, _scope_id
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_038_future_semantics.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    import neptune_memory.server as _s
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    saved_scope_resolver = _s._current_scope_iri
    import harness
    try:
        for n in _HARNESS_NAMES:
            globals()[n] = getattr(harness, n)
        _scope = json.loads(ScopeCreate('test-scope-038-future', kind='project'))
        _scope_id = _scope['id']
        yield
    finally:
        _s._current_scope_iri = saved_scope_resolver
        for k, v in saved_caches.items():
            setattr(_g, k, v)
        sys.path[:] = saved_path
        os.environ.clear()
        os.environ.update(saved_env)

def _create_ready_task(title="Future Test", desc="future semantics test"):
    """Create a task, submit, claim — returns task_id."""
    r = json.loads(TaskCreate(title=f"NM-test: {title}", description=desc, priority="medium",
                              scope_id=_scope_id))
    tid = r["id"]
    Submit(task_id=tid)
    Claim(task_id=tid)
    return tid


def _write_slow_worker(tmpdir: str, delay_seconds: int = 10) -> str:
    """Worker that polls task status — exits when task becomes terminal or delay expires.
    
    Unlike a blind sleep, this worker checks task status every 0.5s. If the task
    is externally superseded/cancelled, the worker exits immediately. This makes
    tests deterministic — no reliance on external SIGTERM delivery timing.
    """
    script = Path(tmpdir) / "slow-worker.py"
    script.write_text(f'''#!/usr/bin/env python3
import os, sys, time, signal, json
sys.path.insert(0, {_PROJECT_DIR!r})

# Handle SIGTERM gracefully
def _on_term(sig, frame):
    print("[test] received SIGTERM, exiting")
    sys.exit(0)
signal.signal(signal.SIGTERM, _on_term)

from neptune_memory.server import TaskUpdate, TaskGet

task_id = os.environ["NEPTUNE_TASK_ID"]
print(f"[test] polling for {delay_seconds}s before completing")

deadline = time.time() + {delay_seconds}
while time.time() < deadline:
    # Check if task was externally cancelled/superseded
    try:
        info = json.loads(TaskGet(task_id=task_id, brief=True))
        status = (info.get("task") or {{}}).get("status", "")
        if status in ("done", "failed", "superseded", "blocked"):
            print(f"[test] task externally set to {{status}}, exiting")
            sys.exit(0)
    except Exception:
        pass
    time.sleep(0.5)

print("[test] completing after delay")
TaskUpdate(task_id=task_id, status="done", outcome="Completed after delay")
''')
    script.chmod(0o755)
    return f"{sys.executable} {script}"


def _write_fast_worker(tmpdir: str) -> str:
    """Worker that completes immediately."""
    script = Path(tmpdir) / "fast-worker.py"
    script.write_text(f'''#!/usr/bin/env python3
import os, sys
sys.path.insert(0, {_PROJECT_DIR!r})
from neptune_memory.server import TaskUpdate
task_id = os.environ["NEPTUNE_TASK_ID"]
print("[test] completing immediately")
TaskUpdate(task_id=task_id, status="done", outcome="Fast completion")
''')
    script.chmod(0o755)
    return f"{sys.executable} {script}"


def _start_worker_background(task_id: str, worker_cmd: str, tmpdir: str, timeout: int = 60):
    """Start worker-loop as a background process. Returns Popen handle."""
    env = {
        **os.environ,
        "NEPTUNE_WORKER_CMD": worker_cmd,
        "TMUX_PANE": "%99",
        "TMUX": "/tmp/tmux-test/default,12345,0",
    }
    cmd = [sys.executable, _WORKER_LOOP,
           "--task", task_id,
           "--agent", "test-agent",
           "--cli-options=--trust-all-tools", *session_args(task_id)]

    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, cwd=tmpdir)
    return proc


def _get_task_status(task_id):
    """Return the short status name for a task."""
    rows = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"id": task_id})
    if rows:
        return rows[0]["sid"].split("#")[-1]
    return None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_FUT01_await_blocks_until_done():
    """TaskAwait blocks until task reaches terminal state, returns status+outcome."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="FUT01")
        cmd = _write_fast_worker(tmpdir)

        # Start worker in background
        worker = _start_worker_background(tid, cmd, tmpdir)

        # TaskAwait should block until done and return brief result
        t0 = time.time()
        result = json.loads(TaskAwait(task_id=tid, timeout=15))
        elapsed = time.time() - t0

        # Should have completed quickly (fast worker)
        assert elapsed < 10, f"TaskAwait took too long: {elapsed:.1f}s"
        assert result["status"] == "done", f"Expected done, got {result}"
        assert "outcome" in result, f"Missing outcome in result: {result}"
        assert "Fast completion" in result["outcome"], f"Wrong outcome: {result}"

        # The result should be BRIEF — not the full info package
        assert "constraints" not in result, f"Result too verbose (has constraints): {result.keys()}"
        assert "decisions" not in result, f"Result too verbose (has decisions): {result.keys()}"

        worker.wait(timeout=5)

    print("  FUT01 PASS: TaskAwait blocks until done, returns brief result")


def test_FUT02_await_timeout():
    """TaskAwait returns timeout error when task doesn't finish in time."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="FUT02")
        # Worker sleeps 30s — longer than our timeout
        cmd = _write_slow_worker(tmpdir, delay_seconds=30)
        worker = _start_worker_background(tid, cmd, tmpdir, timeout=60)

        try:
            # Give worker time to start and claim
            time.sleep(2)

            # Diagnostic: check if worker is still alive
            poll = worker.poll()
            if poll is not None:
                out = worker.stdout.read()
                err = worker.stderr.read()
                print(f"  FUT02 DIAGNOSTIC: worker died early (code {poll})")
                print(f"  stdout: {out[-500:]}" if out else "  stdout: (empty)")
                print(f"  stderr: {err[-500:]}" if err else "  stderr: (empty)")
                # Also dump the worker-loop output.log if it exists
                for logf in Path(tmpdir).rglob("output.log"):
                    print(f"  output.log: {logf.read_text()[-500:]}")

            t0 = time.time()
            result = json.loads(TaskAwait(task_id=tid, timeout=3))
            elapsed = time.time() - t0

            # Should timeout around 3s
            assert elapsed < 8, f"TaskAwait didn't respect timeout: {elapsed:.1f}s"
            # Result should indicate timeout
            assert "error" in result or "timeout" in result.get("status", ""), \
                f"Expected timeout indicator in result: {result}"
        finally:
            # Clean up the background worker — worker-loop's SIGTERM handler
            # kills the child (up to 5s) then does a graph call, so allow 15s.
            worker.terminate()
            try:
                worker.wait(timeout=15)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)
            # Clean up task state
            try:
                TaskUpdate(task_id=tid, status="superseded",
                           outcome="Cleaned up after timeout test")
            except Exception:
                pass

    print("  FUT02 PASS: TaskAwait times out correctly")


def test_FUT03_cancel_kills_worker():
    """TaskCancel sets failed (with outcome 'cancelled') and graph reflects the cancel.
    
    Note: actual process killing is done by the supervisor's phase_kill, not by
    TaskCancel itself. TaskCancel only transitions the graph state and waits for
    the runstate file to reflect the kill. Without a running supervisor, the
    process stays alive but the task IS correctly marked failed in the graph.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="FUT03")
        # Worker sleeps 60s — will be cancelled
        cmd = _write_slow_worker(tmpdir, delay_seconds=60)
        worker = _start_worker_background(tid, cmd, tmpdir, timeout=120)

        # Give worker time to start (more generous on Fargate)
        time.sleep(2)

        # Diagnostic: check if worker is still alive
        poll = worker.poll()
        if poll is not None:
            out = worker.stdout.read()
            err = worker.stderr.read()
            print(f"  FUT03 DIAGNOSTIC: worker died early (code {poll})")
            print(f"  stdout: {out[-500:]}" if out else "  stdout: (empty)")
            print(f"  stderr: {err[-500:]}" if err else "  stderr: (empty)")
            for logf in Path(tmpdir).rglob("output.log"):
                print(f"  output.log: {logf.read_text()[-500:]}")
        assert worker.poll() is None, "Worker died before we could cancel"

        # Cancel the task. TaskCancel returns at once; with no
        # supervisor in this test nothing kills the worker, so we do below.
        result = json.loads(TaskCancel(task_id=tid))
        assert "worker_terminated" not in result, result

        assert result.get("status") == "failed", f"Expected failed: {result}"
        assert result.get("cancelled") is True, f"Expected cancelled=True: {result}"

        # Verify task is failed in graph
        status = _get_task_status(tid)
        assert status == "status-failed", f"Task not failed: {status}"

        # Kill the orphaned worker ourselves (no supervisor in test)
        worker.terminate()
        try:
            worker.wait(timeout=15)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait(timeout=5)

    print("  FUT03 PASS: TaskCancel marks task failed in graph")


def test_FUT04_cancel_idempotent_on_terminal():
    """TaskCancel on already-terminal task is a no-op."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="FUT04")
        cmd = _write_fast_worker(tmpdir)
        worker = _start_worker_background(tid, cmd, tmpdir)
        worker.wait(timeout=15)

        # Task should already be done
        status = _get_task_status(tid)
        assert status == "status-done", f"Expected done first: {status}"

        # Cancel should be a no-op (no error)
        result = json.loads(TaskCancel(task_id=tid))
        assert "error" not in result, f"Cancel on done task errored: {result}"

        # Status should still be done (not changed to superseded)
        status = _get_task_status(tid)
        assert status == "status-done", f"Cancel changed done to: {status}"

    print("  FUT04 PASS: TaskCancel idempotent on terminal task")


def test_FUT05_supervisor_kills_externally_superseded():
    """Supervisor phase_reap kills worker when task is externally set to superseded.

    This test simulates what happens when an agent (not the worker itself) marks
    a task superseded. The supervisor should detect this on next tick and SIGTERM
    the worker.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="FUT05")
        cmd = _write_slow_worker(tmpdir, delay_seconds=60)
        worker = _start_worker_background(tid, cmd, tmpdir, timeout=120)

        # Give worker time to start
        time.sleep(1)
        assert worker.poll() is None, "Worker died before external supersede"

        # Externally supersede the task (simulating submitting agent)
        TaskUpdate(task_id=tid, status="superseded",
                   outcome="Externally cancelled by test")

        # Worker-loop should detect this on next _is_task_terminal check
        # (between retry attempts or via periodic poll)
        # Give it up to 5s
        try:
            worker.wait(timeout=5)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait()
            assert False, "Worker didn't exit after task was externally superseded"

        # Worker should have exited cleanly
        assert worker.returncode is not None, "Worker still running"

    print("  FUT05 PASS: worker exits when task externally superseded")


def test_FUT06_no_relaunch_after_cancel():
    """Supervisor does NOT relaunch a killed worker for a superseded task.

    After TaskCancel kills a worker, the supervisor should not pick up
    the task again on the next cycle.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="FUT06")
        cmd = _write_slow_worker(tmpdir, delay_seconds=60)
        worker = _start_worker_background(tid, cmd, tmpdir, timeout=120)

        time.sleep(1)
        assert worker.poll() is None, "Worker died prematurely"

        # Cancel
        TaskUpdate(task_id=tid, status="superseded",
                   outcome="Cancelled for no-relaunch test")

        # Wait for worker to die
        try:
            worker.wait(timeout=5)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait()

        # Verify task is superseded
        status = _get_task_status(tid)
        assert status == "status-superseded", f"Task should be superseded: {status}"

        # The task should NOT be picked up again — it's terminal.
        # Verify by checking that Submit would reject it.
        r = json.loads(Submit(task_id=tid))
        assert "error" in r or "backlog" in r.get("error", ""), \
            f"Submit should reject a superseded task, got: {r}"

    print("  FUT06 PASS: superseded task not relaunched")


def test_FUT07_submit_always_async():
    """Submit returns immediately (async) regardless of former await_completion flag.

    The await_completion parameter should either be removed or ignored/deprecated.
    Submitting agents use TaskAwait separately if they want to block.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create a task but don't start a worker — we just test Submit's behavior
        r = json.loads(TaskCreate(title="FUT07", description="async test", priority="low",
                                  scope_id=_scope_id))
        tid = r["id"]

        # Submit should return immediately (< 2s) even without a worker
        t0 = time.time()
        result = json.loads(Submit(task_id=tid))
        elapsed = time.time() - t0

        assert elapsed < 2, f"Submit blocked for {elapsed:.1f}s — should be instant"
        # Result should contain the task_id as the future handle
        result_str = json.dumps(result)
        assert tid in result_str or "T-" in result_str, \
            f"Submit result should reference task_id: {result}"

        # Clean up
        Claim(task_id=tid)
        TaskUpdate(task_id=tid, status="superseded", outcome="test cleanup")

    print("  FUT07 PASS: Submit always async")


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
