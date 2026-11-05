#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Supervisor end-to-end integration tests — NO MOCKS.

Runs bin/worker-supervisor as a real subprocess against the local test container.
Validates the full lifecycle: Submit → supervisor Claim → worker launch → status transitions.

Requires:
  - Local Neptune Analytics container running
  - NEPTUNE_ANALYTICS_ENDPOINT_URL and NEPTUNE_GRAPH_ID=local set

Test matrix:
  SUP01: Supervisor starts and completes a tick (no claimable tasks) — exit 0
  SUP02: Supervisor finds submitted task, Claims it, launches worker, task becomes active
  SUP03: Task with unsatisfied deps stays in backlog (not claimed), keeps its
         file, and is claimed once the dep is done (no re-Submit)
  SUP04: Supervisor phase_reap marks orphaned active tasks (no PID file) as failed
  SUP05: Supervisor ignores tasks bound to other hosts
  SUP06: Multiple submitted tasks — supervisor claims exactly one per --run-once tick
  SUP14: Concurrent workers' provenance writes (MERGE + conflict retry)
"""
import json
import re
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403
from _run_session import session_args  # noqa: E402  (USI 3a: claim's session)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from neptune_memory.server import TaskCreate, Submit, TaskGet, TaskUpdate, ScopeCreate, Claim
from neptune_memory.graph import _raw_query, _task_label_match
from neptune_memory.vocab import (
    MEMORY_STATUS, STATUS_BACKLOG, STATUS_ACTIVE,
    DCTERMS_MODIFIED, DCTERMS_REQUIRES,
)
from neptune_memory.dispatch import (
    list_pending, list_active, unlink_pending, unlink_active, find_pid, unlink_pid,
)

def _test_scope():
    return json.loads(ScopeCreate('test-scope-supervisor-e2e', kind='project'))['id']


def _clean_dispatch_queue():
    """Remove all pending/active/pid files from the dispatch queue.

    Called before each test to ensure isolation. Also kills any orphaned
    worker processes that were spawned BY THIS TEST (identified by PIDs
    in the test's dispatch queue — scoped by graph+port, never touches
    workers belonging to other agents or graphs).
    """
    import signal
    for task_iri in list_pending():
        unlink_pending(task_iri)
    for task_iri in list_active():
        unlink_active(task_iri)
        pid_info = find_pid(task_iri)
        if pid_info:
            pid, pid_path = pid_info
            # Kill the worker process if still running.
            # Safe: dispatch queue is scoped by host+port (dispatch.py
            # _dispatch_root), so these PIDs belong to THIS test's
            # Neptune endpoint only.
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            # Reap the zombie to release the PID and confirm death
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass  # Not our child — was spawned by supervisor subprocess
            unlink_pid(task_iri)
    # Wait for killed processes to fully release resources (TCP connections)
    import time
    time.sleep(0.3)

# Path to supervisor script
_SUPERVISOR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "bin", "worker-supervisor"
)

# Environment for subprocess — inherit test env
_ENV = dict(os.environ, PYTHONUNBUFFERED="1")

# Worker completion poll: _WORKER_POLL_ITERS × _WORKER_POLL_INTERVAL = 30s max.
# Workers are background Popen processes; startup (Python import + graph connect
# + TaskUpdate) takes 15-20s on a loaded machine.
_WORKER_POLL_ITERS = 60
_WORKER_POLL_INTERVAL = 0.5


def _run_supervisor(*extra_args, timeout=30) -> subprocess.CompletedProcess:
    """Run supervisor as subprocess with --run-once and return result.

    v4 supervisor uses dispatch queue directory for state — no runstate.json.
    """
    cmd = [sys.executable, _SUPERVISOR, "--run-once",
           "--max-workers", "1",
           "--worker-agent", "NeptuneMemory",
           # Deliberate local-container use — the exact carve-out the
           # supervisor's local-endpoint refusal (exit 2) exists for.
           "--allow-local"]
    cmd.extend(extra_args)
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, env=_ENV)


def _create_and_submit_task(title, deps=None):
    """Create a task and Submit() it. Returns task_id."""
    result = json.loads(TaskCreate(title=title, scope_id=_test_scope()))
    task_id = result["id"]
    if deps:
        from neptune_memory.graph import _store_edge
        for dep_id in deps:
            _store_edge(task_id, DCTERMS_REQUIRES, dep_id)
    submit_result = json.loads(Submit(task_id=task_id))
    assert "error" not in submit_result, f"Submit failed: {submit_result}"
    return task_id


def _get_task_status(task_id):
    """Get task status."""
    info = json.loads(TaskGet(task_id=task_id, brief=True))
    return (info.get("task") or {}).get("status", "unknown")


def _set_task_modified_old(task_id, seconds_ago=600):
    """Set task's modified timestamp to the past (to trigger stale detection).

    Uses datetime() function to match how production stores timestamps
    (server.py stores via datetime($ts) with _now() format).
    """
    past = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    past_str = past.strftime('%Y-%m-%dT%H:%M:%S.') + past.strftime('%f')[:3] + 'Z'
    _raw_query(
        f"MATCH (t {{id: $id}}) SET t.`{DCTERMS_MODIFIED}` = datetime($past)",
        {"id": task_id, "past": past_str})


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@test("SUP01: Supervisor starts, completes tick, exits 0 (no tasks)")
def _():
    _clean_dispatch_queue()
    result = _run_supervisor()
    assert result.returncode == 0, (
        f"Supervisor failed with rc={result.returncode}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}")
    assert "run-once: tick complete" in result.stdout, (
        f"Expected tick-complete message.\nstdout: {result.stdout}")


@test("SUP02: Supervisor claims submitted task — task becomes active")
def _():
    _clean_dispatch_queue()
    task_id = _create_and_submit_task("SUP02: test task for supervisor claim")

    # Verify task is in backlog before supervisor runs
    status = _get_task_status(task_id)
    assert status == "backlog", f"Expected backlog, got {status}"

    # Run supervisor
    result = _run_supervisor()
    assert result.returncode == 0, (
        f"Supervisor failed: rc={result.returncode}\n"
        f"stderr: {result.stderr}")

    # Task should now be active (Claim succeeded)
    status = _get_task_status(task_id)
    assert status == "active", (
        f"Expected active after supervisor claim, got {status}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}")

    # Verify supervisor output mentions the launch
    assert "launched worker" in result.stdout, (
        f"Expected 'launched worker' in output.\nstdout: {result.stdout}\nstderr: {result.stderr}")

    # Cleanup: mark task superseded (can always transition to superseded)
    TaskUpdate(task_id=task_id, status="superseded",
               outcome="SUP02 test complete")


@test("SUP03: Task with unsatisfied deps stays in backlog (not claimed)")
def _():
    _clean_dispatch_queue()
    # Create a dep task (NOT done — stays in backlog)
    dep_result = json.loads(TaskCreate(title="SUP03: dependency task (not done)",
                                       scope_id=_test_scope()))
    dep_id = dep_result["id"]

    # Create and submit the dependent task
    task_id = _create_and_submit_task(
        "SUP03: task with unsatisfied dep", deps=[dep_id])

    status = _get_task_status(task_id)
    assert status == "backlog", f"Expected backlog before supervisor, got {status}"

    # Run supervisor — should NOT claim (dep not done); the file is kept
    result = _run_supervisor()
    assert result.returncode == 0, f"Supervisor failed: {result.stderr}"

    # Task should STILL be in backlog (no status change)
    status = _get_task_status(task_id)
    assert status == "backlog", (
        f"Expected backlog (dep unsatisfied), got {status}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}")

    # No soft eviction: the waiting task keeps its file
    assert task_id in list_pending(), (
        "Waiting task's pending file was evicted")

    # Now complete the dep (backlog → active → done via internal path)
    # Submit + claim it first so we can mark done
    Submit(task_id=dep_id)
    from neptune_memory.server import Claim
    Claim(task_id=dep_id)
    TaskUpdate(task_id=dep_id, status="done", outcome="dep satisfied")

    # No re-Submit and no frontier expansion: the dependency poll sees the
    # dep final and claims the surviving file (DispatchGen_v2).

    # Run supervisor again — NOW it should claim
    result2 = _run_supervisor()
    assert result2.returncode == 0, f"Supervisor failed: {result2.stderr}"

    status = _get_task_status(task_id)
    assert status == "active", (
        f"Expected active after dep satisfied, got {status}\n"
        f"stdout: {result2.stdout}\nstderr: {result2.stderr}")

    # Cleanup
    TaskUpdate(task_id=task_id, status="superseded",
               outcome="SUP03 test complete")


@test("SUP04: Supervisor reaps orphaned active task with no PID file")
def _():
    _clean_dispatch_queue()
    # Simulate a crash between supervisor Claim+move_to_active and worker
    # launch: task is active in graph, active/ file exists, no pid/ file.
    task_id = _create_and_submit_task("SUP04: orphan with no pid file")
    from neptune_memory.server import Claim
    cr = json.loads(Claim(task_id=task_id))
    assert "error" not in cr, f"Claim failed: {cr}"

    status = _get_task_status(task_id)
    assert status == "active", f"Expected active after claim, got {status}"

    # Manually create the active/ file (normally done by supervisor's
    # move_to_active after Claim). Without this, phase_reap won't see it.
    from neptune_memory.dispatch import _dispatch_root, encode_task_iri
    root = _dispatch_root()
    active_dir = root / "active"
    active_dir.mkdir(parents=True, exist_ok=True)
    task_iri = json.loads(TaskGet(task_id=task_id, mode="status"))["task"]["id"]
    (active_dir / encode_task_iri(task_iri)).touch()

    # Run supervisor — phase_reap should detect no-pid orphan → mark failed
    result = _run_supervisor()
    assert result.returncode == 0, (
        f"Supervisor failed: rc={result.returncode}\nstderr: {result.stderr}")

    status = _get_task_status(task_id)
    assert status == "failed", (
        f"Expected failed (orphan reaped), got {status}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}")

    # Cleanup
    TaskUpdate(task_id=task_id, status="superseded",
               outcome="SUP04 test complete")


@test("SUP05: Supervisor only dispatches tasks in its pending/ queue")
def _():
    _clean_dispatch_queue()
    # Create a task but do NOT submit it (not in pending/)
    result = json.loads(TaskCreate(title="SUP05: task not in queue",
                                    scope_id=_test_scope()))
    task_id = result["id"]

    # Run supervisor — should NOT claim (not in pending/)
    result = _run_supervisor()
    assert result.returncode == 0, f"Supervisor failed: {result.stderr}"

    # Task should still be backlog (supervisor only processes pending/ files)
    status = _get_task_status(task_id)
    assert status == "backlog", (
        f"Expected backlog (task not in pending/), got {status}")

    # Cleanup
    TaskUpdate(task_id=task_id, status="superseded",
               outcome="SUP05 test - not in queue")


@test("SUP06: Multiple submitted tasks — run-once claims exactly one")
def _():
    _clean_dispatch_queue()
    t1 = _create_and_submit_task("SUP06: first task")
    t2 = _create_and_submit_task("SUP06: second task")

    # Run supervisor with max-workers=1 — should claim exactly one per tick
    result = _run_supervisor("--max-workers", "1")
    assert result.returncode == 0, f"Supervisor failed: {result.stderr}"

    s1 = _get_task_status(t1)
    s2 = _get_task_status(t2)

    active_count = sum(1 for s in [s1, s2] if s == "active")
    assert active_count == 1, (
        f"Expected exactly 1 active after run-once with max-workers=1, got {active_count} "
        f"(t1={s1}, t2={s2})\nstdout: {result.stdout}\nstderr: {result.stderr}")

    # Now run with max-workers=2 — should claim the remaining one
    # But first, clean stale pid files from the dead worker (reap marks as failed)
    _clean_dispatch_queue()
    # Re-submit the second task (first tick's worker is dead, task may be failed)
    # Actually: re-submit both unclaimed tasks. The claimed one's worker died so
    # reap will mark it failed. Let's just test that max-workers=2 claims both fresh.
    t3 = _create_and_submit_task("SUP06: third task")
    t4 = _create_and_submit_task("SUP06: fourth task")

    result2 = _run_supervisor("--max-workers", "2")
    assert result2.returncode == 0, f"Supervisor failed: {result2.stderr}"

    s3 = _get_task_status(t3)
    s4 = _get_task_status(t4)
    active_count = sum(1 for s in [s3, s4] if s == "active")
    assert active_count == 2, (
        f"Expected 2 active with max-workers=2, got {active_count} "
        f"(t3={s3}, t4={s4})\nstdout: {result2.stdout}\nstderr: {result2.stderr}")

    # Cleanup
    for tid in [t1, t2, t3, t4]:
        try:
            TaskUpdate(task_id=tid, status="superseded", outcome="SUP06 test")
        except Exception:
            pass


@test("SUP07: Full chain — Submit→supervisor Claim→worker-loop→task done")
def _():
    """Proper E2E: supervisor launches real worker-loop, worker-loop uses
    NEPTUNE_WORKER_CMD to run a test script that marks the task done.
    Proves: Submit → supervisor claim → worker-loop spawn → agent exec → task done."""
    import tempfile

    _clean_dispatch_queue()

    # Create a test "agent" script that marks the task done.
    # worker-loop passes the prompt as the last positional arg to NEPTUNE_WORKER_CMD.
    # The prompt contains the task ID (worker-loop builds it from TaskGet).
    worker_script = tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False,
        dir=os.path.dirname(os.path.abspath(__file__)))
    worker_script.write(f"""#!/usr/bin/env python3
\"\"\"Test worker — reads NEPTUNE_TASK_ID from env, marks task done.\"\"\"
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from neptune_memory.server import TaskUpdate

task_id = os.environ.get("NEPTUNE_TASK_ID")
if task_id:
    TaskUpdate(task_id=task_id, status="done", outcome="SUP07 test worker completed")
    print(f"[test-worker] marked {{task_id}} done")
else:
    print("[test-worker] ERROR: no NEPTUNE_TASK_ID", file=sys.stderr)
    sys.exit(1)
""")
    worker_script.close()
    os.chmod(worker_script.name, 0o755)

    try:
        task_id = _create_and_submit_task("SUP07: full chain e2e test")

        # Run supervisor — it launches worker-loop, which sees NEPTUNE_WORKER_CMD
        # and runs our test script instead of kiro-cli
        env = dict(_ENV, NEPTUNE_WORKER_CMD=f"{sys.executable} {worker_script.name}")
        cmd = [sys.executable, _SUPERVISOR, "--run-once",
               "--max-workers", "1",
               "--worker-agent", "NeptuneMemory",
               # Deliberate local-container use — the guard's carve-out.
               "--allow-local"]
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=30, env=env)
        assert result.returncode == 0, (
            f"Supervisor failed: rc={result.returncode}\n"
            f"stderr: {result.stderr}")
        assert "launched worker" in result.stdout, (
            f"Expected launch message.\nstdout: {result.stdout}")

        # Wait for worker-loop to complete (it runs as a background process)
        for _ in range(_WORKER_POLL_ITERS):
            time.sleep(_WORKER_POLL_INTERVAL)
            status = _get_task_status(task_id)
            if status == "done":
                break
        else:
            status = _get_task_status(task_id)

        assert status == "done", (
            f"Expected done after full chain, got {status}\n"
            f"supervisor stdout: {result.stdout}\n"
            f"supervisor stderr: {result.stderr}")
    finally:
        os.unlink(worker_script.name)


@test("SUP08: --worker-options with dashes passes through to worker-loop --cli-options")
def _():
    """Regression test: argparse must not reject --trust-all-tools as a separate flag.
    The supervisor must pass --cli-options=<value> (= syntax) to worker-loop."""
    import tempfile

    _clean_dispatch_queue()

    # Create a worker script that echoes the cli_options it received
    worker_script = tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False,
        dir=os.path.dirname(os.path.abspath(__file__)))
    worker_script.write(f"""#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from neptune_memory.server import TaskUpdate

task_id = os.environ.get("NEPTUNE_TASK_ID")
if task_id:
    TaskUpdate(task_id=task_id, status="done",
               outcome="SUP08 worker ran with cli_options visible")
""")
    worker_script.close()
    os.chmod(worker_script.name, 0o755)

    try:
        task_id = _create_and_submit_task("SUP08: worker-options passthrough test")

        # Run supervisor with --worker-options that starts with --
        env = dict(_ENV, NEPTUNE_WORKER_CMD=f"{sys.executable} {worker_script.name}")
        cmd = [sys.executable, _SUPERVISOR, "--run-once",
               "--max-workers", "1",
               "--worker-agent", "NeptuneMemory",
               "--worker-options=--trust-all-tools",
               "--allow-local"]
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=30, env=env)
        assert result.returncode == 0, (
            f"Supervisor failed: rc={result.returncode}\n"
            f"stderr: {result.stderr}")
        assert "launched worker" in result.stdout, (
            f"Expected launch message (worker-loop didn't crash on --cli-options).\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}")

        # Wait for completion
        for _ in range(_WORKER_POLL_ITERS):
            time.sleep(_WORKER_POLL_INTERVAL)
            status = _get_task_status(task_id)
            if status == "done":
                break

        assert status == "done", (
            f"Expected done (worker-loop started successfully with --cli-options), got {status}")
    finally:
        os.unlink(worker_script.name)


# ---------------------------------------------------------------------------
# Eviction tests (PendingProgress property — supervisor must clear stuck tasks)
# ---------------------------------------------------------------------------

@test("SUP09: Pending task with failed dep → blocked + evicted from pending")
def _():
    _clean_dispatch_queue()
    # Create a dep task and fail it
    dep_result = json.loads(TaskCreate(title="NM-test SUP09: dep (will fail)",
                                       scope_id=_test_scope()))
    dep_id = dep_result["id"]
    # Submit + Claim + Fail the dep
    Submit(task_id=dep_id)
    from neptune_memory.server import Claim
    Claim(task_id=dep_id)
    TaskUpdate(task_id=dep_id, status="failed", outcome="intentional failure")

    # Create and submit the dependent task
    task_id = _create_and_submit_task(
        "NM-test SUP09: task with failed dep", deps=[dep_id])

    # Verify it's in pending
    assert task_id in list_pending(), "Task should be in pending after Submit"
    status = _get_task_status(task_id)
    assert status == "backlog", f"Expected backlog, got {status}"

    # Run supervisor — should evict (dep is failed → block + unlink)
    result = _run_supervisor()
    assert result.returncode == 0, f"Supervisor failed: {result.stderr}"

    # Task should be blocked (dep permanently failed)
    status = _get_task_status(task_id)
    assert status == "blocked", (
        f"Expected blocked (dep failed), got {status}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}")

    # Task should be evicted from pending
    assert task_id not in list_pending(), (
        f"Task should be evicted from pending after blocking\n"
        f"stdout: {result.stdout}")


@test("SUP10: Pending task with not-yet-done dep → file kept, stays backlog; a re-Submit still works")
def _():
    _clean_dispatch_queue()
    # Create a dep task (stays in backlog — not done, not failed)
    dep_result = json.loads(TaskCreate(title="NM-test SUP10: dep (not done)",
                                       scope_id=_test_scope()))
    dep_id = dep_result["id"]

    # Create and submit the dependent task
    task_id = _create_and_submit_task(
        "NM-test SUP10: task with not-yet-done dep", deps=[dep_id])

    # Verify it's in pending
    assert task_id in list_pending(), "Task should be in pending after Submit"

    # Run supervisor — deps not satisfied, not failed: keep the file
    result = _run_supervisor()
    assert result.returncode == 0, f"Supervisor failed: {result.stderr}"

    # Task should STILL be in backlog (no status change — deps aren't failed)
    status = _get_task_status(task_id)
    assert status == "backlog", (
        f"Expected backlog (no status change), got {status}\n"
        f"stdout: {result.stdout}")

    # No soft eviction: the file stays
    assert task_id in list_pending(), (
        f"Waiting task's pending file was evicted\n"
        f"stdout: {result.stdout}")

    # Now complete the dep — frontier expansion should re-submit
    Submit(task_id=dep_id)
    from neptune_memory.server import Claim
    Claim(task_id=dep_id)
    TaskUpdate(task_id=dep_id, status="done", outcome="dep done")

    # Frontier expansion (simulated) re-submits a newer generation; the
    # supervisor drops the older file and claims the new one.
    Submit(task_id=task_id)
    assert task_id in list_pending(), "Task should be re-submitted after dep done"

    # Run supervisor again — NOW it should claim
    result2 = _run_supervisor()
    assert result2.returncode == 0, f"Supervisor failed: {result2.stderr}"

    status = _get_task_status(task_id)
    assert status == "active", (
        f"Expected active after dep satisfied + re-submit, got {status}\n"
        f"stdout: {result2.stdout}")


# ---------------------------------------------------------------------------
# SUP11: Supervisor produces structured log entries
# ---------------------------------------------------------------------------
@test("SUP11: supervisor produces structured log entries")
def test_supervisor_produces_log_entries():
    """SUP11: A supervisor tick writes parseable JSON to supervisor.jsonl."""
    import tempfile
    from pathlib import Path

    _clean_dispatch_queue()

    # Use a temporary HOME so we don't pollute the real log
    with tempfile.TemporaryDirectory() as tmp_home:
        log_dir = Path(tmp_home) / ".local" / "share" / "neptune-memory"
        log_dir.mkdir(parents=True)
        log_path = log_dir / "supervisor.jsonl"

        # The test path guard redirects the log; point it at this temp HOME.
        env = dict(_ENV, HOME=tmp_home, NEPTUNE_MEMORY_SUPERVISOR_LOG=str(log_path))
        cmd = [sys.executable, _SUPERVISOR, "--run-once",
               "--max-workers", "1", "--worker-agent", "NeptuneMemory",
               "--allow-local"]
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=30, env=env)
        assert result.returncode == 0, f"Supervisor failed: {result.stderr}"

        # Log file must exist and contain at least the "started" event
        assert log_path.exists(), "supervisor.jsonl was not created"

        lines = log_path.read_text().strip().split("\n")
        assert len(lines) >= 1, "No log entries written"

        # Every line must be valid JSON with ts and event fields
        for line in lines:
            entry = json.loads(line)
            assert "ts" in entry, f"Missing ts: {line}"
            assert "event" in entry, f"Missing event: {line}"

        # First entry should be "started"
        assert json.loads(lines[0])["event"] == "started"


# ── Worker-mode behaviour (replaces the mocked test_worker_supervisor.py) ──

_DONE_WORKER = """#!/usr/bin/env python3
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from neptune_memory.server import TaskUpdate
tid = os.environ.get("NEPTUNE_TASK_ID")
if tid:
    TaskUpdate(task_id=tid, status="done", outcome="SUP12 worker")
"""


def _timed_tick(worker_mode, n_tasks=7):
    """Submit n_tasks, run one real tick in worker_mode, return
    (elapsed seconds, launch count, task ids). Workers are a tiny script
    via NEPTUNE_WORKER_CMD (local-endpoint override) that marks done."""
    import tempfile
    _clean_dispatch_queue()
    script = tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False,
        dir=os.path.dirname(os.path.abspath(__file__)))
    script.write(_DONE_WORKER)
    script.close()
    try:
        tids = [_create_and_submit_task(f"SUP12 {worker_mode} #{i}")
                for i in range(n_tasks)]
        env = dict(_ENV, NEPTUNE_WORKER_CMD=f"{sys.executable} {script.name}")
        cmd = [sys.executable, _SUPERVISOR, "--run-once",
               "--max-workers", str(n_tasks + 3),
               "--worker-agent", "NeptuneMemory",
               f"--worker-mode={worker_mode}", "--allow-local"]
        t0 = time.monotonic()
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=120, env=env)
        elapsed = time.monotonic() - t0
        assert r.returncode == 0, f"rc={r.returncode}\n{r.stderr}"
        launches = r.stdout.count("launched worker")
        # Let workers finish so they don't leak into the next test.
        for _ in range(_WORKER_POLL_ITERS):
            if all(_get_task_status(t) == "done" for t in tids):
                break
            time.sleep(_WORKER_POLL_INTERVAL)
        return elapsed, launches, tids, r
    finally:
        os.unlink(script.name)


@test("SUP12: >5 launches in one tick — kiro throttles, strands does not")
def _():
    """Real supervisor, real graph, 7 tasks per tick. kiro sleeps 3s after
    launches 6 and 7 (>=6s added); strands skips the throttle."""
    k_elapsed, k_launches, k_tids, k_r = _timed_tick("kiro")
    s_elapsed, s_launches, s_tids, s_r = _timed_tick("strands")
    assert k_launches == 7, f"kiro launched {k_launches}\n{k_r.stdout}"
    assert s_launches == 7, f"strands launched {s_launches}\n{s_r.stdout}"
    # The throttle adds exactly 2 x 3 s (launches 6 and 7). The rest of a tick
    # (claims, graph reads, spawns) varies by ~1 s between ticks, so the
    # strands tick must be at least half the throttle faster, not the whole.
    assert k_elapsed >= 6.0, f"kiro tick {k_elapsed:.1f}s — throttle not applied"
    assert k_elapsed - s_elapsed >= 3.0, (
        f"strands tick {s_elapsed:.1f}s vs kiro {k_elapsed:.1f}s — "
        "strands appears throttled")
    for t in k_tids + s_tids:
        info = (json.loads(TaskGet(task_id=t, mode="status")).get("task") or {})
        assert info.get("status") == "done", \
            f"{t} {info.get('status')}: {info.get('outcome')!r}"


def _forked_supervisors(marker):
    """PIDs of worker-supervisor processes whose argv carries marker."""
    out = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            continue
        if any(a.endswith(b"worker-supervisor") for a in argv) \
                and marker.encode() in argv and b"--ensure-running" not in argv:
            out.append((int(pid), [a.decode() for a in argv if a]))
    return out


@test("SUP13: --ensure-running forks a supervisor that keeps --worker-mode")
def _():
    """Real cron entry point: the forked supervisor re-reads config.yaml,
    so the explicit mode must be on its argv for every backend."""
    import signal
    for mode in ("kiro", "strands"):
        _clean_dispatch_queue()
        marker = f"SUP13-{mode}-{os.getpid()}"
        cmd = [sys.executable, _SUPERVISOR, "--ensure-running",
               "--max-workers", "1", "--worker-agent", marker,
               f"--worker-mode={mode}", "--allow-local"]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=30, env=_ENV)
        assert r.returncode == 0, f"rc={r.returncode}\n{r.stderr}"
        found = []
        for _ in range(40):
            found = _forked_supervisors(marker)
            if found:
                break
            time.sleep(0.25)
        try:
            assert len(found) == 1, f"{mode}: forked supervisors {found}"
            assert f"--worker-mode={mode}" in found[0][1], found[0][1]
        finally:
            for pid, _argv in found:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            for _ in range(40):
                if not _forked_supervisors(marker):
                    break
                time.sleep(0.25)
            for pid, _argv in _forked_supervisors(marker):
                os.kill(pid, signal.SIGKILL)


@test("SUP14: every attempt of one worker run uses the claim's run session")
def _():
    """USI 3a: one session per worker run,
    minted in the claim transaction. Retries inside the run share it through
    the run dir's session file; the child env carries none.
    (Per-attempt sessions are
    a follow-up.)"""
    import tempfile
    task_id = json.loads(TaskCreate(title="SUP14 sessions per attempt",
                                    scope_id=_test_scope()))["id"]
    from neptune_memory.server import Claim
    Claim(task_id=task_id)
    rec = tempfile.NamedTemporaryFile(mode="w", suffix=".log", delete=False)
    rec.close()
    script = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False,
                                         dir=os.path.dirname(os.path.abspath(__file__)))
    # Exits 0 without finishing the task, so worker-loop retries.
    script.write(f"""import os
env = os.environ.get("NEPTUNE_MEMORY_SESSION_ID", "") or "-"
f = os.path.join(os.getcwd(), "neptune-memory-state", "session-id")
disk = open(f).read().strip() if os.path.exists(f) else ""
open({rec.name!r}, "a").write(env + " " + disk + "\\n")
""")
    script.close()
    try:
        env = dict(_ENV, NEPTUNE_WORKER_CMD=f"{sys.executable} {script.name}")
        # Precondition: the caller carries no session, so anything the child
        # sees in its env would have come from worker-loop.
        env.pop("NEPTUNE_MEMORY_SESSION_ID", None)
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(_SUPERVISOR), "worker-loop"),
                            "--task", task_id, *session_args(task_id)], env=env,
                           capture_output=True, text=True, timeout=180)
        rows = [l.split() for l in open(rec.name).read().splitlines() if l.strip()]
        assert len(rows) == 3, f"{len(rows)} attempts\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}"
        for row in rows:
            # The child env carries NO session; the run dir file holds it.
            assert len(row) == 2 and row[0] == "-", f"session leaked into child env: {row}"
            assert re.fullmatch(r".*session/s-[0-9a-f]{12}", row[1]), row
        claimed = session_args(task_id)[1]
        assert {row[1] for row in rows} == {claimed}, f"attempts must share {claimed}: {rows}"
    finally:
        os.unlink(script.name)
        os.unlink(rec.name)
        try:
            TaskUpdate(task_id=task_id, status="superseded", outcome="SUP14 test")
        except Exception:
            pass


@test("SUP15: worker-loop redacts secrets before they reach output.log")
def _():
    """A backend that prints AWS secrets (and exits non-zero, so the run dir
    is kept under runs/workers/<date>/<hour>/) leaves none of them in output.log."""
    import glob
    import tempfile
    key_id = "AKIA" + "SUP15TESTKEY0000"
    secret = "wJalrXUt" + "nFEMI/" + "K7MDENG/bPxRfiCYSUP15KEY"
    task_id = json.loads(TaskCreate(title="SUP15 redaction", scope_id=_test_scope()))["id"]
    from neptune_memory.server import Claim
    Claim(task_id=task_id)
    script = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False,
                                         dir=os.path.dirname(os.path.abspath(__file__)))
    script.write(f"""import sys
print("creds key={key_id}")
print("aws_secret_access_key = {secret}", file=sys.stderr)
print("SUP15 marker line")
sys.exit(3)
""")
    script.close()
    try:
        env = dict(_ENV, NEPTUNE_WORKER_CMD=f"{sys.executable} {script.name}")
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(_SUPERVISOR), "worker-loop"),
                            "--task", task_id, *session_args(task_id)], env=env,
                           capture_output=True, text=True,
                           timeout=120)
        root = os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "share",
                            "neptune-memory", "runs", "workers")
        short = task_id.rsplit("/", 1)[-1]
        logs = [os.path.join(d, "output.log")
                for d in glob.glob(os.path.join(root, "*", "*", "*"))
                if open(os.path.join(d, "task")).read().strip().endswith(short)]
        assert logs, f"no preserved run dir for {short}\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}"
        text = open(logs[0]).read()
        assert "SUP15 marker line" in text, text[-1500:]
        assert key_id not in text and secret not in text, text[-1500:]
        assert "aws_secret_access_key = [REDACTED]" in text, text[-1500:]
    finally:
        os.unlink(script.name)
        try:
            TaskUpdate(task_id=task_id, status="superseded", outcome="SUP15 test")
        except Exception:
            pass


@test("SUP16: invalid config.yaml — supervisor refuses (exit 2); cron mode reports it once")
def _():
    """Config policy: present-but-invalid is an error, never a hardcoded
    fallback. --ensure-running (cron, every minute, no redirect) must not
    repeat the same error every minute: it prints once per distinct error
    and keeps it in {dispatch_root}/config-error, cleared once fixed."""
    import shutil
    import tempfile
    home = tempfile.mkdtemp(prefix="nm-sup16-")
    nm_home = os.path.join(home, ".neptune-memory")
    os.makedirs(nm_home)
    cfg = os.path.join(nm_home, "config.yaml")
    env = dict(_ENV, HOME=home, NEPTUNE_MEMORY_HOME=nm_home)
    base = [sys.executable, _SUPERVISOR, "--max-workers", "1",
            "--worker-agent", "NeptuneMemory", "--allow-local"]
    try:
        with open(cfg, "w") as f:
            f.write("supervisor:\n  worker_command:\n")
        r = subprocess.run(base + ["--run-once"], env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 2, f"rc={r.returncode}\n{r.stdout}\n{r.stderr}"
        assert "worker_command is blank" in r.stderr, r.stderr

        r1 = subprocess.run(base + ["--ensure-running"], env=env, capture_output=True, text=True, timeout=60)
        r2 = subprocess.run(base + ["--ensure-running"], env=env, capture_output=True, text=True, timeout=60)
        assert r1.returncode == 2 and r2.returncode == 2, (r1.returncode, r2.returncode)
        # The --run-once above already recorded this exact error.
        assert "refusing to start" not in r1.stderr + r2.stderr, (r1.stderr, r2.stderr)
        with open(cfg, "w") as f:
            f.write("supervisor:\n  max_workers: zero\n")
        r3 = subprocess.run(base + ["--ensure-running"], env=env, capture_output=True, text=True, timeout=60)
        assert r3.returncode == 2 and "max_workers='zero'" in r3.stderr, r3.stderr
        markers = [os.path.join(dp, "config-error") for dp, _d, files in os.walk(home)
                   if "config-error" in files]
        assert len(markers) == 1 and "max_workers='zero'" in open(markers[0]).read(), markers

        with open(cfg, "w") as f:
            f.write("supervisor:\n  max_workers: 1\n")
        r4 = subprocess.run(base + ["--run-once"], env=env, capture_output=True, text=True, timeout=120)
        assert r4.returncode == 0, f"rc={r4.returncode}\n{r4.stderr[-1500:]}"
        assert not os.path.exists(markers[0]), "config-error marker not cleared after the fix"

        # No graph id -> no dispatch root to keep the marker in. Cron mode
        # must stay quiet (exit 2 still reports it); a direct start prints.
        with open(cfg, "w") as f:
            f.write("supervisor:\n  worker_command:\n")
        env_nogid = {k: v for k, v in env.items() if k != "NEPTUNE_GRAPH_ID"}
        r5 = subprocess.run(base + ["--ensure-running"], env=env_nogid, capture_output=True, text=True, timeout=60)
        assert r5.returncode == 2, f"rc={r5.returncode}\n{r5.stderr}"
        assert "refusing to start" not in r5.stderr, r5.stderr
        r6 = subprocess.run(base + ["--run-once"], env=env_nogid, capture_output=True, text=True, timeout=60)
        assert r6.returncode == 2 and "worker_command is blank" in r6.stderr, r6.stderr
    finally:
        shutil.rmtree(home, ignore_errors=True)


@test("SUP17: cancelling a stubborn worker never stalls the supervisor tick")
def _():
    """The worker's child ignores SIGTERM. TaskCancel -> the next tick sends
    SIGTERM and returns at once (the kill is advanced per tick, not waited
    out); worker-loop SIGKILLs its child after CHILD_TERM_GRACE_S and exits."""
    import re as _re2
    import tempfile
    from neptune_memory.server import TaskCancel
    _clean_dispatch_queue()
    script = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False,
                                         dir=os.path.dirname(os.path.abspath(__file__)))
    script.write("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                 "time.sleep(600)\n")
    script.close()
    try:
        task_id = _create_and_submit_task("SUP17 stubborn worker")
        env = dict(_ENV, NEPTUNE_WORKER_CMD=f"{sys.executable} {script.name}")
        cmd = [sys.executable, _SUPERVISOR, "--run-once", "--max-workers", "1",
               "--worker-agent", "NeptuneMemory", "--allow-local"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env)
        m = _re2.search(r"launched worker pid=(\d+)", r.stdout)
        assert m, f"no launch\n{r.stdout}\n{r.stderr}"
        wl_pid = int(m.group(1))
        time.sleep(3)
        TaskCancel(task_id=task_id)
        t0 = time.time()
        r2 = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
        tick = time.time() - t0
        assert r2.returncode == 0, r2.stderr[-1500:]
        grace = int(_re2.search(r"^CHILD_TERM_GRACE_S = (\d+)",
                                open(os.path.join(os.path.dirname(_SUPERVISOR), "worker-loop")).read(),
                                _re2.M).group(1))
        # Blocking on the kill would take the full child grace; a tick on a
        # loaded CI host can take well over 15 s without blocking (graph
        # round trips), so bound by half the grace instead.
        assert tick < grace / 2, f"supervisor tick blocked {tick:.0f}s on the kill (grace {grace}s)"
        def alive(pid):
            try:   # a zombie (reparented, unreaped) counts as exited
                return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
            except OSError:
                return False
        deadline = time.time() + grace + 20
        while time.time() < deadline and alive(wl_pid):
            time.sleep(1)
        if alive(wl_pid):
            diag = [f"r2 stdout: {r2.stdout[-1500:]}", f"r2 stderr: {r2.stderr[-1500:]}"]
            for f in ("status", "wchan", "stack"):
                try:
                    diag.append(f"/proc/{wl_pid}/{f}: " + open(f"/proc/{wl_pid}/{f}").read()[:800])
                except OSError as e:
                    diag.append(f"/proc/{wl_pid}/{f}: {e}")
            try:
                for t in os.listdir(f"/proc/{wl_pid}/task"):
                    diag.append(f"thread {t}: " + open(f"/proc/{wl_pid}/task/{t}/wchan").read())
            except OSError:
                pass
            try:
                kids = [p for p in os.listdir("/proc") if p.isdigit() and
                        open(f"/proc/{p}/stat").read().rsplit(")", 1)[1].split()[1] == str(wl_pid)]
                diag.append(f"children: {kids}")
            except OSError:
                pass
            log = os.environ.get("NEPTUNE_MEMORY_SUPERVISOR_LOG") or os.path.expanduser("~/.local/share/neptune-memory/supervisor.jsonl")
            if os.path.exists(log):
                diag.append("supervisor log: " + open(log).read()[-2000:])
            assert False, "worker-loop never exited\n" + "\n".join(diag)
    finally:
        os.unlink(script.name)
        _clean_dispatch_queue()



def _as_if_gen_aware_supervisor_ran():
    """Submit names .g<n> files only after a gen-aware supervisor has written
    supervisor.meta in this partition. Make that true before the first tick."""
    from neptune_memory.dispatch import _ensure_dirs, DISPATCH_GEN_MIN_VERSION
    meta = _ensure_dirs() / "supervisor.meta"
    try:
        if json.loads(meta.read_text()).get("version"):
            return
    except (OSError, ValueError):
        pass
    meta.write_text(json.dumps({"pid": 0, "version": DISPATCH_GEN_MIN_VERSION}))


@test("SUP18: TaskCancel returns at once and leaves pid/active to the supervisor")
def _():
    """TaskCancel judged the worker dead and unlinked its pid/ and
    active/ files itself, so the supervisor never killed it. Now TaskCancel
    only sets failed; the supervisor kills, then cleans up."""
    from neptune_memory.server import TaskCancel
    from neptune_memory.dispatch import accept, create_pid, is_active, list_pending_entries
    _clean_dispatch_queue()
    _as_if_gen_aware_supervisor_ran()
    task_id = _create_and_submit_task("SUP18 cancel ownership")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"],
                            start_new_session=True)
    try:
        gen = [g for i, g, _n in list_pending_entries() if i == task_id][0]
        claim = json.loads(Claim(task_id=task_id, gen=gen))
        assert "error" not in claim, claim
        assert accept(task_id, gen), "pending -> active rename failed"
        create_pid(task_id, proc.pid)
        t0 = time.time()
        r = json.loads(TaskCancel(task_id=task_id))
        assert time.time() - t0 < 5, "TaskCancel waited on the worker"
        assert r.get("cancelled") is True and r.get("status") == "failed", r
        assert "worker_terminated" not in r, r
        assert TaskGet(task_id=task_id, mode="status").find('"failed"') >= 0
        assert is_active(task_id), "TaskCancel unlinked active/"
        assert find_pid(task_id) is not None, "TaskCancel unlinked pid/"
        assert proc.poll() is None, "TaskCancel must not signal the worker"

        cmd = [sys.executable, _SUPERVISOR, "--run-once", "--max-workers", "1",
               "--worker-agent", "NeptuneMemory", "--allow-local"]
        deadline = time.time() + 60
        while time.time() < deadline and (is_active(task_id) or find_pid(task_id)):
            subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=_ENV)
            proc.poll()            # reap our own child so it is not a zombie
            time.sleep(0.5)
        assert proc.poll() is not None, "supervisor never stopped the worker"
        assert not is_active(task_id) and find_pid(task_id) is None, \
            "supervisor did not clean up pid/ + active/ after the kill"
    finally:
        if proc.poll() is None:
            proc.kill(); proc.wait()
        _clean_dispatch_queue()



def _run_once(extra_env=None):
    env = dict(_ENV, NEPTUNE_WORKER_CMD=f"{sys.executable} -c pass", **(extra_env or {}))
    cmd = [sys.executable, _SUPERVISOR, "--run-once", "--max-workers", "2",
           "--worker-agent", "NeptuneMemory", "--allow-local"]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)


@test("SUP19: the supervisor claims only the newest dispatch generation")
def _():
    """Two Submits queue g1 and g2. One tick launches g2 and drops g1
    (stale_gen) — never two workers, never a lost Submit."""
    from neptune_memory.dispatch import list_pending_entries
    _clean_dispatch_queue()
    _as_if_gen_aware_supervisor_ran()
    try:
        task_id = _create_and_submit_task("SUP19 newest generation")
        assert json.loads(Submit(task_id=task_id))["dispatch_gen"] == 2
        r = _run_once()
        assert r.returncode == 0, r.stderr[-1500:]
        assert r.stdout.count(f"launched worker pid=") == 1, r.stdout
        assert not [e for e in list_pending_entries() if e[0] == task_id], \
            "a pending generation survived the tick"
        st = json.loads(TaskGet(task_id=task_id, mode="status"))["task"]["status"]
        assert st in ("active", "done", "failed"), st
    finally:
        _clean_dispatch_queue()


@test("SUP20: a retried task waits for its old worker instead of running twice")
def _():
    """g1 is claimed and its worker lives on; the task is cancelled, retried
    and resubmitted (g2). While the old worker lives the supervisor must not
    launch g2 (the pid file holds it); once it is gone, g2 runs."""
    from neptune_memory.server import TaskCancel
    from neptune_memory.dispatch import accept, create_pid, list_pending_entries
    _clean_dispatch_queue()
    _as_if_gen_aware_supervisor_ran()
    task_id = _create_and_submit_task("SUP20 retry waits")
    import tempfile
    marker = os.path.join(tempfile.mkdtemp(prefix="sup20-"), "sigterm")
    # The old worker records any SIGTERM it gets (and survives it), so the
    # "never signalled" check below can actually fail.
    old = subprocess.Popen([sys.executable, "-c",
                            "import signal,sys,time\n"
                            "def h(*a): open(sys.argv[1], 'w').close()\n"
                            "signal.signal(signal.SIGTERM, h)\n"
                            "time.sleep(600)", marker],
                           start_new_session=True)
    try:
        assert "error" not in json.loads(Claim(task_id=task_id, gen=1))
        assert accept(task_id, 1)
        create_pid(task_id, old.pid)
        TaskUpdate(task_id=task_id, status="blocked", outcome="SUP20 interrupted")
        TaskUpdate(task_id=task_id, status="backlog")
        assert json.loads(Submit(task_id=task_id))["dispatch_gen"] == 2
        r = _run_once()
        assert r.returncode == 0, r.stderr[-1500:]
        assert "launched worker" not in r.stdout, f"launched beside a live worker\n{r.stdout}"
        assert [g for i, g, _n in list_pending_entries() if i == task_id] == [2]
        assert old.poll() is None and not os.path.exists(marker), \
            "the old worker of a backlog task was signalled"
        old.kill(); old.wait()
        r = _run_once()   # reconcile removes the dead worker's pid + active
        r2 = _run_once()  # then g2 is claimed
        assert "launched worker" in (r.stdout + r2.stdout), r.stdout + r2.stdout
    finally:
        if old.poll() is None:
            old.kill(); old.wait()
        _clean_dispatch_queue()

_PROVENANCE_PROBE = """
import importlib.machinery, importlib.util, os, sys
sys.path.insert(0, sys.argv[1])
loader = importlib.machinery.SourceFileLoader(
    "worker_loop", os.path.join(sys.argv[1], "bin", "worker-loop"))
spec = importlib.util.spec_from_loader("worker_loop", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)
mod._establish_provenance()
"""


@test("SUP14: concurrent workers' provenance writes never crash or duplicate the Person")
def _():
    """Every worker of a tick runs _establish_provenance at once (SUP12 saw a
    worker crash on ConflictException). N real processes, one fresh login:
    all exit 0, one Person node for that login, one actedOnBehalfOf edge."""
    import uuid
    from neptune_memory.vocab import PROV_ACTED_ON_BEHALF, PROV_PERSON, MEMORY_LOGIN
    login = f"sup14-{uuid.uuid4().hex[:8]}"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(_ENV, NEPTUNE_MEMORY_USER_LOGIN=login,
               NEPTUNE_MEMORY_AGENT_NAME=f"sup14-agent-{login}")
    procs = [subprocess.Popen([sys.executable, "-c", _PROVENANCE_PROBE, root],
                              env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
             for _ in range(8)]
    outs = [(p.wait(timeout=120), p.stderr.read()) for p in procs]
    bad = [err[-800:] for rc, err in outs if rc != 0]
    assert not bad, f"{len(bad)} of 8 provenance writers failed:\n" + "\n---\n".join(bad)
    persons = _raw_query(
        f"MATCH (p:`{PROV_PERSON}` {{`{MEMORY_LOGIN}`: $l}}) RETURN p.id AS id",
        {"l": login})
    assert len(persons) == 1, f"{len(persons)} Person nodes for {login}: {persons}"
    edges = _raw_query(
        f"MATCH (a)-[e:`{PROV_ACTED_ON_BEHALF}`]->(p {{id: $pid}}) RETURN count(e) AS n",
        {"pid": persons[0]["id"]})
    assert edges[0]["n"] == 1, f"{edges[0]['n']} actedOnBehalfOf edges to {login}"


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print(f"\n{'='*60}")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
    print(f"{'='*60}")

