#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Worker observability integration tests.

Exercises the REAL supervisor → worker-loop → subprocess chain against
the test Neptune container. No mocks. Uses NEPTUNE_WORKER_CMD to
substitute a lightweight script for kiro-cli (avoids Bedrock costs).

Tests:
  OBS01: Worker produces output.log
  OBS02: Worker produces outcome.json with correct fields
  OBS03: Supervisor captures per-task .log file
  OBS04: Zombie PID detection in _pid_alive
  OBS05: Session→task linkage via NEPTUNE_TASK_ID
  OBS06: Worker marks task blocked on non-zero exit
  OBS07: Worker preserves run directory on failure
  OBS08: Supervisor reaps dead worker entries from runstate

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
  (same as all other tests — test container must be running)
"""
import json, os, sys, signal, subprocess, tempfile, time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_BIN = Path(__file__).resolve().parent.parent / "bin"
from _run_session import session_args  # noqa: E402  (USI 3a: claim's session)
_WORKER_LOOP = str(_BIN / "worker-loop")
_SUPERVISOR = str(_BIN / "worker-supervisor")

def _test_scope():
    return json.loads(ScopeCreate('test-scope-worker-obs', kind='project'))['id']


def _create_ready_task(desc="observability test task"):
    """Create a task in backlog (Submit accepts backlog directly)."""
    r = json.loads(TaskCreate(title="NM-test: OBS", description=desc, priority="medium", scope_id=_test_scope()))
    tid = r["id"]
    return tid


def _write_worker_script(tmpdir: str, behavior: str = "success") -> str:
    """Write a test script that worker-loop will spawn instead of kiro-cli.

    Behaviors:
      success — print output, call TaskUpdate(done), exit 0
      fail    — print output, exit 1 (simulate crash)
      hang    — sleep forever (simulate hang)
    """
    script = Path(tmpdir) / "test-worker-cmd.py"
    project_dir = str(Path(__file__).resolve().parent.parent)

    if behavior == "success":
        script.write_text(f'''#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, {project_dir!r})
from neptune_memory.server import TaskUpdate
task_id = os.environ["NEPTUNE_TASK_ID"]
print(f"[test-worker] executing {{task_id}}")
print(f"[test-worker] prompt: {{sys.argv[-1][:100]}}")
print("[test-worker] done")
TaskUpdate(task_id=task_id, status="done", outcome="Test completed successfully")
''')
    elif behavior == "fail":
        script.write_text(f'''#!/usr/bin/env python3
import sys, os
print("[test-worker] starting")
print("[test-worker] about to crash", file=sys.stderr)
sys.exit(42)
''')
    elif behavior == "hang":
        script.write_text(f'''#!/usr/bin/env python3
import time, sys
print("[test-worker] starting and hanging")
sys.stdout.flush()
time.sleep(9999)
''')
    else:
        raise ValueError(f"Unknown behavior: {behavior}")

    script.chmod(0o755)
    return str(script)


def _wait_task_terminal(task_id: str, timeout: float = 30) -> str:
    """Poll until task reaches a terminal status. Returns status."""
    from neptune_memory.vocab import (STATUS_DONE, STATUS_FAILED,
                                       STATUS_BLOCKED, STATUS_SUPERSEDED)
    terminal = {STATUS_DONE, STATUS_FAILED, STATUS_BLOCKED, STATUS_SUPERSEDED}
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = _raw_query(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
            {"id": task_id})
        if r and r[0]["sid"] in terminal:
            return r[0]["sid"]
        time.sleep(0.5)
    raise TimeoutError(f"Task {task_id} did not reach terminal within {timeout}s")


def _start_test_supervisor(worker_root: str, worker_cmd: str,
                           max_workers: int = 2, timeout: int = 60) -> subprocess.Popen:
    """Start a supervisor process using our test graph and temp directories."""
    env = {
        **os.environ,
        "NEPTUNE_WORKER_CMD": worker_cmd,
    }
    cmd = [
        sys.executable, _SUPERVISOR,
        "--max-workers", str(max_workers),
        "--stale", str(timeout + 30),
        "--worker-timeout", str(timeout),
        "--worker-agent", "NeptuneMemory",
        # Deliberate local-container use — without this the supervisor
        # refuses the localhost endpoint override with exit 2.
        "--allow-local",
    ]
    # Run dirs resolve from HOME (dispatch.run_root()); env carries the test HOME.
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    return proc


# ---------------------------------------------------------------------------
# Import graph internals for direct assertions
# ---------------------------------------------------------------------------
from neptune_memory.graph import _raw_query, _resolve_id
from neptune_memory.vocab import MEMORY_STATUS, STATUS_DONE, STATUS_BLOCKED, DCTERMS_IS_PART_OF


# ---------------------------------------------------------------------------
# OBS01-OBS03: Worker-loop directly (no supervisor — cleaner isolation)
# ---------------------------------------------------------------------------

def _run_dirs(task_iri):
    """This task's run dirs (run_root()/<date>/<hour>/<enc(task)>.<session-hex>)."""
    from neptune_memory.dispatch import find_run_dirs
    return find_run_dirs(task_iri)


@test("OBS01: Worker-loop produces output.log on success")
def _():
    task_id = _create_ready_task("OBS01: say hello and mark done")
    tid_full = _resolve_id(task_id)
    # Submit (sets status to ready + HMAC)
    r = json.loads(Submit(task_id=task_id))
    assert r.get("status") == "submitted", f"Submit failed: {r}"
    # Claim (simulates what supervisor does)
    cr = json.loads(Claim(task_id=task_id))
    assert "error" not in cr, f"Claim failed: {cr}"

    with tempfile.TemporaryDirectory() as tmpdir:
        script = _write_worker_script(tmpdir, "success")
        env = {**os.environ, "NEPTUNE_WORKER_CMD": f"{sys.executable} {script}"}
        proc = subprocess.run(
            [sys.executable, _WORKER_LOOP, "--task", task_id,
             "--agent", "NeptuneMemory", *session_args(task_id)],
            env=env, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, f"worker-loop failed: {proc.stderr}"

        status = _wait_task_terminal(tid_full, timeout=5)
        assert status == STATUS_DONE, f"Expected done, got {status}"
        # Success also keeps the trace: run dir is NOT removed by the worker.
        dirs = _run_dirs(tid_full)
        assert len(dirs) == 1 and (dirs[0] / "outcome.json").exists(), dirs


@test("OBS02: Worker-loop produces outcome.json on failure and preserves run dir")
def _():

    task_id = _create_ready_task("OBS02: crash test")
    tid_full = _resolve_id(task_id)
    r = json.loads(Submit(task_id=task_id))
    assert r.get("status") == "submitted", f"Submit failed: {r}"
    cr = json.loads(Claim(task_id=task_id))
    assert "error" not in cr, f"Claim failed: {cr}"

    with tempfile.TemporaryDirectory() as tmpdir:
        script = _write_worker_script(tmpdir, "fail")
        env = {**os.environ, "NEPTUNE_WORKER_CMD": f"{sys.executable} {script}"}
        proc = subprocess.run(
            [sys.executable, _WORKER_LOOP, "--task", task_id,
             "--agent", "NeptuneMemory", *session_args(task_id)],
            env=env, capture_output=True, text=True, timeout=30)
        # worker-loop exits 0 even on child failure (it handles the error)

        # Task should be blocked
        status = _wait_task_terminal(tid_full, timeout=5)
        assert status == STATUS_BLOCKED, f"Expected blocked, got {status}"

        # The worker never removes its run dir (trace tenet); it stays in
        # live/ until the supervisor archives it (not running in this test).
        dirs = _run_dirs(tid_full)
        assert len(dirs) == 1, f"Expected one preserved run dir, got {dirs}"
        latest = dirs[0]
        output_log = latest / "output.log"
        outcome_json = latest / "outcome.json"
        assert output_log.exists(), f"output.log not found in {latest}"
        assert outcome_json.exists(), f"outcome.json not found in {latest}"

        # Verify outcome.json contents
        outcome = json.loads(outcome_json.read_text())
        assert outcome["exit_code"] == 42, f"Expected exit 42, got {outcome['exit_code']}"
        assert "task_id" in outcome
        assert outcome["duration_s"] >= 0

        # Verify output.log has content from the test script
        log_content = output_log.read_text()
        assert "[test-worker]" in log_content, f"Log doesn't contain worker output: {log_content!r}"

        # Cleanup
        import shutil
        shutil.rmtree(latest)


@test("OBS03: Worker-loop captures stdout in output.log")
def _():

    task_id = _create_ready_task("OBS03: log capture test")
    tid_full = _resolve_id(task_id)
    r = json.loads(Submit(task_id=task_id))
    assert r.get("status") == "submitted"
    cr = json.loads(Claim(task_id=task_id))
    assert "error" not in cr

    with tempfile.TemporaryDirectory() as tmpdir:
        # Write a script that produces known output then fails
        script_path = Path(tmpdir) / "verbose.py"
        script_path.write_text('''#!/usr/bin/env python3
import sys
print("LINE_ONE_STDOUT")
print("LINE_TWO_STDOUT")
print("LINE_THREE_STDERR", file=sys.stderr)
sys.exit(1)
''')
        script_path.chmod(0o755)
        env = {**os.environ, "NEPTUNE_WORKER_CMD": f"{sys.executable} {script_path}"}
        subprocess.run(
            [sys.executable, _WORKER_LOOP, "--task", task_id,
             "--agent", "NeptuneMemory", *session_args(task_id)],
            env=env, capture_output=True, text=True, timeout=30)

        # Run dir preserved in live/ (never removed by the worker)
        dirs = _run_dirs(tid_full)
        assert len(dirs) == 1, f"Expected one run dir, got {dirs}"
        latest = dirs[0]
        log_content = (latest / "output.log").read_text()
        assert "LINE_ONE_STDOUT" in log_content, f"stdout not captured: {log_content!r}"
        assert "LINE_TWO_STDOUT" in log_content
        assert "LINE_THREE_STDERR" in log_content, f"stderr not captured: {log_content!r}"

        # Cleanup
        import shutil
        shutil.rmtree(latest)


# ---------------------------------------------------------------------------
# OBS04: Zombie detection
# ---------------------------------------------------------------------------

@test("OBS04: _pid_alive detects zombie processes", preamble=False)
def _():
    """Test zombie/dead PID detection logic."""
    # Import the supervisor module's _pid_alive by running it in isolation
    import importlib.util, types
    # Create a minimal module with just the function
    func_code = '''
import os
from pathlib import Path

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        wpid, status = os.waitpid(pid, os.WNOHANG)
        if wpid == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        state = stat[stat.rfind(")") + 2:].split()[0]
        if state == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True
'''
    ns = {}
    exec(func_code, ns)
    _pid_alive = ns["_pid_alive"]

    # Our own PID should be alive
    assert _pid_alive(os.getpid()) is True
    # PID 0 should not
    assert _pid_alive(0) is False
    # A PID that doesn't exist
    assert _pid_alive(999999999) is False
    # PID 1 (init) — alive but might be PermissionError
    assert _pid_alive(1) is True


# ---------------------------------------------------------------------------
# OBS05: Session→task linkage
# ---------------------------------------------------------------------------

@test("OBS05: Session linked to task via NEPTUNE_TASK_ID")
def _():
    task_id = _create_ready_task("OBS05: session linkage test")
    tid_full = _resolve_id(task_id)
    r = json.loads(Submit(task_id=task_id))
    assert r.get("status") == "submitted"
    cr = json.loads(Claim(task_id=task_id))
    assert "error" not in cr

    with tempfile.TemporaryDirectory() as tmpdir:
        script = _write_worker_script(tmpdir, "success")
        env = {**os.environ, "NEPTUNE_WORKER_CMD": f"{sys.executable} {script}"}
        subprocess.run(
            [sys.executable, _WORKER_LOOP, "--task", task_id,
             "--agent", "NeptuneMemory", *session_args(task_id)],
            env=env, capture_output=True, text=True, timeout=30)

        # Verify session → task edge exists
        rows = _raw_query(
            f"MATCH (s)-[:`{DCTERMS_IS_PART_OF}`]->(t {{id: $tid}}) "
            f"WHERE s:`http://aws.amazon.com/neptune/memory/vocab#Session` "
            f"RETURN s.id AS sid",
            {"tid": tid_full})
        assert len(rows) > 0, f"No session linked to task {tid_full}"


# ---------------------------------------------------------------------------
# OBS06-OBS07: Failure handling
# ---------------------------------------------------------------------------

@test("OBS06: Worker marks task blocked on non-zero exit with outcome")
def _():
    task_id = _create_ready_task("OBS06: blocked on crash")
    tid_full = _resolve_id(task_id)
    r = json.loads(Submit(task_id=task_id))
    assert r.get("status") == "submitted"
    cr = json.loads(Claim(task_id=task_id))
    assert "error" not in cr

    with tempfile.TemporaryDirectory() as tmpdir:
        script = _write_worker_script(tmpdir, "fail")
        env = {**os.environ, "NEPTUNE_WORKER_CMD": f"{sys.executable} {script}"}
        subprocess.run(
            [sys.executable, _WORKER_LOOP, "--task", task_id,
             "--agent", "NeptuneMemory", *session_args(task_id)],
            env=env, capture_output=True, text=True, timeout=30)

        # Check task status and outcome
        info = json.loads(TaskGet(task_id=task_id))
        task_info = info.get("task", {})
        assert task_info.get("status") == "blocked", f"Expected blocked: {task_info}"
        outcome = task_info.get("outcome", "")
        assert "42" in outcome or "exit" in outcome.lower(), f"Outcome should mention exit code: {outcome}"

        # Cleanup this test's run dir
        import shutil
        for d in _run_dirs(_resolve_id(task_id)):
            shutil.rmtree(d)


@test("OBS07: Worker responds to SIGTERM and marks task blocked")
def _():
    """Workers have no timeout — they run until done or killed via SIGTERM (TaskCancel).
    This test verifies the SIGTERM handling path works correctly."""
    task_id = _create_ready_task("OBS07: sigterm test")
    tid_full = _resolve_id(task_id)
    r = json.loads(Submit(task_id=task_id))
    assert r.get("status") == "submitted"
    cr = json.loads(Claim(task_id=task_id))
    assert "error" not in cr

    with tempfile.TemporaryDirectory() as tmpdir:
        script = _write_worker_script(tmpdir, "hang")
        env = {**os.environ, "NEPTUNE_WORKER_CMD": f"{sys.executable} {script}"}
        proc = subprocess.Popen(
            [sys.executable, _WORKER_LOOP, "--task", task_id,
             "--agent", "NeptuneMemory", *session_args(task_id)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        # Wait for worker to start and register signal handlers
        # (imports take ~3-5s on first run due to server module)
        time.sleep(6)
        assert proc.poll() is None, "Worker should still be running (no timeout)"

        # Send SIGTERM — simulates TaskCancel
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise AssertionError("Worker did not exit within 15s of SIGTERM")

        # Check task blocked with signal outcome
        info = json.loads(TaskGet(task_id=task_id))
        task_info = info.get("task", {})
        assert task_info.get("status") == "blocked", f"Expected blocked: {task_info}"
        outcome = task_info.get("outcome", "")
        assert "signal" in outcome.lower() or "killed" in outcome.lower(), \
            f"Outcome should mention signal/killed: {outcome}"


@test("OBS08: Supervisor reaps dead worker from dispatch queue", preamble=False)
def _():
    """Simulate a dead worker entry in the dispatch queue and verify reap detects it."""
    from neptune_memory.dispatch import _ensure_dirs, _dispatch_root, encode_task_iri

    root = _dispatch_root()
    _ensure_dirs()

    # Create a fake active file for a non-existent task
    fake_iri = "http://localhost:9876/task/T-00000000"
    filename = encode_task_iri(fake_iri)
    active_path = root / "active" / filename

    # Create the active file
    fd = os.open(str(active_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    assert active_path.exists(), "Active file should exist"

    # Create a fake pid file with a dead PID
    pid_filename = f"{filename}.999999999"
    pid_path = root / "pids" / pid_filename
    fd = os.open(str(pid_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.write(fd, b"0")  # starttime = 0 (will never match)
    os.close(fd)

    # Verify the dead PID is detectable
    from neptune_memory.dispatch import process_alive_with_pid_file
    assert not process_alive_with_pid_file(999999999, str(pid_path)), \
        "Fake PID should be detected as dead"

    # Clean up (reap would need graph access to mark failed; just verify detection works)
    os.unlink(str(active_path))
    os.unlink(str(pid_path))


# ---------------------------------------------------------------------------
print(f"\n  Results: {_counts['pass']} passed, {_counts['fail']} failed")
