#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Worker retry and metrics integration tests.

Exercises the worker-loop retry logic: if an agent exits without marking
a task terminal, worker-loop retries up to MAX_ATTEMPTS before marking blocked.
Also verifies metrics JSONL logging and env var isolation.

Tests:
  RET01: Agent completes on attempt 1 → done, metrics logged
  RET02: Agent ignores task on attempt 1, completes on attempt 2
  RET03: Agent exhausts all 3 attempts → task marked blocked
  RET04: Agent crashes (non-zero exit) → task blocked immediately (no retry)
  RET05: Metrics JSONL written with atomic O_APPEND (correct events)
  RET06: NEPTUNE_WORKER_MODE=1 and NEPTUNE_TASK_TITLE set in child env
  RET07: TMUX_PANE and TMUX still in child env (not stripped)

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION

A pytest file: collecting it needs no graph. The module fixture fails every
case (never skips) when the endpoint or graph id is not a local test graph,
then imports the harness and binds its names here.
"""
import json, os, sys, subprocess, tempfile, time, shutil
from pathlib import Path

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

_BIN = Path(__file__).resolve().parent.parent / "bin"
from _run_session import session_args  # noqa: E402  (USI 3a: claim's session)
_WORKER_LOOP = str(_BIN / "worker-loop")
_PROJECT_DIR = str(Path(__file__).resolve().parent.parent)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")

# Module-level scope for TaskCreate calls; bound by graph_env.
_ret_scope = _ret_scope_id = None


# The harness names the cases use, bound by graph_env (the old star
# import bound them at import). Declared here so ruff's F821 check sees them.
_HARNESS_NAMES = ("Claim", "DCTERMS_IS_PART_OF", "DCTERMS_TITLE", "IRI_BASE", "MEMORY",
    "MEMORY_STATUS", "MEMORY_TASK", "ScopeCreate", "Submit", "TaskCreate", "_raw_query")
(Claim, DCTERMS_IS_PART_OF, DCTERMS_TITLE, IRI_BASE, MEMORY, MEMORY_STATUS, MEMORY_TASK,
    ScopeCreate, Submit, TaskCreate, _raw_query) = (None,) * len(_HARNESS_NAMES)


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target is a local test graph, import the harness, bind its
    names in this module (as the old star import did) and create the
    module scope. os.environ is restored afterwards: another file may share
    the pytest process."""
    global _ret_scope, _ret_scope_id
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_037_worker_retry.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved = os.environ.copy()
    import harness
    g = globals()
    for n in _HARNESS_NAMES:
        g[n] = getattr(harness, n)
    try:
        _ret_scope = json.loads(ScopeCreate('test-scope-worker-retry', kind='project'))
        _ret_scope_id = _ret_scope['id']
        yield
    finally:
        for n in _HARNESS_NAMES:
            g[n] = None
        os.environ.clear()
        os.environ.update(saved)

# Worker-loop subprocesses need the AWS profile for Bedrock (embeddings in TaskGet/TaskUpdate)
_STRIP_ENV_KEYS = []  # Don't strip anything — subprocess needs same creds as harness


def _create_ready_task(title="Retry Test", desc="retry test task"):
    """Create a task, submit, and claim — returns task_id."""
    r = json.loads(TaskCreate(title=f"NM-test: {title}", description=desc, priority="medium", scope_id=_ret_scope_id))
    tid = r["id"]
    Submit(task_id=tid)
    # Claim it so worker-loop can execute
    Claim(task_id=tid)
    return tid


def _write_worker_script(tmpdir: str, behavior: str) -> str:
    """Write a test script that worker-loop will spawn instead of kiro-cli.

    Behaviors:
      complete_first  — calls TaskUpdate(done) on first invocation
      complete_second — ignores on first call, completes on second
      never_complete  — always exits 0 without calling TaskUpdate
      crash           — exits with code 42
      dump_env        — dumps env vars to a file and exits 0 (no TaskUpdate)
    """
    script = Path(tmpdir) / "test-worker-cmd.py"

    if behavior == "complete_first":
        script.write_text(f'''#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, {_PROJECT_DIR!r})
from neptune_memory.server import TaskUpdate
task_id = os.environ["NEPTUNE_TASK_ID"]
print(f"[test] completing {{task_id}}")
TaskUpdate(task_id=task_id, status="done", outcome="Completed on first attempt")
''')
    elif behavior == "complete_second":
        # Uses a marker file to track attempts
        marker = Path(tmpdir) / "attempt_marker"
        script.write_text(f'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
sys.path.insert(0, {_PROJECT_DIR!r})
from neptune_memory.server import TaskUpdate
task_id = os.environ["NEPTUNE_TASK_ID"]
marker = Path({str(marker)!r})
if marker.exists():
    print("[test] second attempt — completing")
    TaskUpdate(task_id=task_id, status="done", outcome="Completed on second attempt")
else:
    print("[test] first attempt — ignoring, will not complete")
    marker.write_text("1")
''')
    elif behavior == "never_complete":
        script.write_text('''#!/usr/bin/env python3
import sys
print("[test] exiting without completing task")
sys.exit(0)
''')
    elif behavior == "crash":
        script.write_text('''#!/usr/bin/env python3
import sys
print("[test] crashing")
sys.exit(42)
''')
    elif behavior == "dump_env":
        env_dump_path = Path(tmpdir) / "env_dump.json"
        script.write_text(f'''#!/usr/bin/env python3
import json, os
with open({str(env_dump_path)!r}, "w") as f:
    json.dump(dict(os.environ), f)
print("[test] env dumped")
''')
    else:
        raise ValueError(f"Unknown behavior: {behavior}")

    script.chmod(0o755)
    return f"{sys.executable} {script}"


def _run_worker_loop(task_id: str, worker_cmd: str, tmpdir: str, timeout: int = 30):
    """Run worker-loop with NEPTUNE_WORKER_CMD override."""
    env = {
        **os.environ,
        "NEPTUNE_WORKER_CMD": worker_cmd,
        "TMUX_PANE": "%99",
        "TMUX": "/tmp/tmux-test/default,12345,0",
    }
    # Worker-loop talks to same local container — doesn't need prod profile
    for k in _STRIP_ENV_KEYS:
        env.pop(k, None)
    cmd = [sys.executable, _WORKER_LOOP,
           "--task", task_id,
           "--agent", "test-agent",
           "--cli-options=--trust-all-tools", *session_args(task_id)]

    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          timeout=timeout + 10, cwd=tmpdir)
    return proc


def _get_task_status(task_id):
    """Return the short status name for a task."""
    rows = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"id": task_id})
    if rows:
        return rows[0]["sid"].split("#")[-1]
    return None


def _get_task_outcome(task_id):
    """Return the outcome property."""
    rows = _raw_query(
        f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY}outcome` AS outcome",
        {"id": task_id})
    if rows:
        return rows[0].get("outcome")
    return None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_RET01_complete_first_attempt():
    """Agent completes on attempt 1 → task done, metrics logged."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="RET01")
        cmd = _write_worker_script(tmpdir, "complete_first")
        proc = _run_worker_loop(tid, cmd, tmpdir)

        assert proc.returncode == 0, f"worker-loop failed: {proc.stderr}"
        status = _get_task_status(tid)
        assert status == "status-done", f"Expected done, got {status}"
        outcome = _get_task_outcome(tid)
        assert "first attempt" in (outcome or ""), f"Unexpected outcome: {outcome}"

        # Check metrics via process output (metrics file uses Path.home() in subprocess)
        assert "task completed on attempt 1" in proc.stdout or "final status=done" in proc.stdout, \
            f"Missing completion log: {proc.stdout}"

    print("  RET01 PASS: agent completes on first attempt")


def test_RET02_complete_second_attempt():
    """Agent ignores on attempt 1, completes on attempt 2."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="RET02")
        cmd = _write_worker_script(tmpdir, "complete_second")
        proc = _run_worker_loop(tid, cmd, tmpdir)

        assert proc.returncode == 0, f"worker-loop failed: {proc.stderr}"
        status = _get_task_status(tid)
        assert status == "status-done", f"Expected done, got {status}"
        outcome = _get_task_outcome(tid)
        assert "second attempt" in (outcome or ""), f"Unexpected outcome: {outcome}"
        assert "RETRY" in proc.stdout or "retrying" in proc.stdout, \
            f"Missing retry log: {proc.stdout}"

    print("  RET02 PASS: agent completes on second attempt after retry")


def test_RET03_exhaust_all_attempts():
    """Agent never completes → task marked blocked after MAX_ATTEMPTS."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="RET03")
        cmd = _write_worker_script(tmpdir, "never_complete")
        proc = _run_worker_loop(tid, cmd, tmpdir)

        # Worker-loop should still exit 0 (it handled the situation)
        # but the task should be blocked
        status = _get_task_status(tid)
        assert status == "status-blocked", f"Expected blocked, got {status}"
        outcome = _get_task_outcome(tid)
        assert "3 times" in (outcome or "") or "without completing" in (outcome or ""), \
            f"Unexpected outcome: {outcome}"
        assert "failed to complete task after" in proc.stdout, \
            f"Missing exhaustion log: {proc.stdout}"

    print("  RET03 PASS: task blocked after 3 failed attempts")


def test_RET04_crash_no_retry():
    """Agent crashes (non-zero exit) → task blocked immediately, no retry."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="RET04")
        cmd = _write_worker_script(tmpdir, "crash")
        proc = _run_worker_loop(tid, cmd, tmpdir)

        status = _get_task_status(tid)
        assert status == "status-blocked", f"Expected blocked, got {status}"
        outcome = _get_task_outcome(tid)
        assert "exit" in (outcome or "").lower() or "code" in (outcome or "").lower(), \
            f"Unexpected outcome: {outcome}"
        # Should NOT have retried
        assert "RETRY" not in proc.stdout and "attempt 2" not in proc.stdout, \
            f"Should not retry on crash: {proc.stdout}"

    print("  RET04 PASS: crash → blocked immediately, no retry")


def test_RET05_metrics_logged():
    """Metrics JSONL contains correct events."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create metrics dir in tmpdir (subprocess will use this HOME)
        env_home = tmpdir
        metrics_dir = Path(env_home) / ".local" / "share" / "neptune-memory"
        metrics_dir.mkdir(parents=True)
        # The subprocess's HOME is tmpdir: copy the AWS files it would read
        # there, where this HOME has them. Credentials from the environment
        # (the CI shard's container endpoint, or exported keys) reach it
        # through env below either way; a per-test HOME has no ~/.aws.
        aws_dir = Path(env_home) / ".aws"
        aws_dir.mkdir()
        for name in ("credentials", "config"):
            src = Path.home() / ".aws" / name
            if src.is_file():
                shutil.copy(src, aws_dir / name)

        tid = _create_ready_task(title="RET05")
        cmd = _write_worker_script(tmpdir, "complete_first")

        env = {
            **os.environ,
            "NEPTUNE_WORKER_CMD": cmd,
            "HOME": env_home,
            # The test path guard redirects metrics; point it at this temp HOME.
            "NEPTUNE_MEMORY_WORKER_METRICS": str(metrics_dir / "worker-metrics.jsonl"),
            "TMUX_PANE": "%99",
            "TMUX": "/tmp/tmux-test/default,12345,0",
        }
        for k in _STRIP_ENV_KEYS:
            env.pop(k, None)
        cmd_list = [sys.executable, _WORKER_LOOP,
                    "--task", tid,
                    "--agent", "test-agent",
                    "--cli-options=--trust-all-tools", *session_args(tid)]
        proc = subprocess.run(cmd_list, env=env, capture_output=True, text=True,
                              timeout=40, cwd=tmpdir)

        assert proc.returncode == 0, f"worker-loop failed: {proc.stderr}\n{proc.stdout}"

        mpath = metrics_dir / "worker-metrics.jsonl"
        assert mpath.exists(), f"Metrics file not created at {mpath}\nstdout: {proc.stdout}"
        lines = mpath.read_text().strip().split("\n")
        events = [json.loads(l) for l in lines]

        event_types = [e["event"] for e in events]
        assert "attempt_start" in event_types, f"Missing attempt_start: {event_types}"
        assert "attempt_complete" in event_types, f"Missing attempt_complete: {event_types}"

        # Check attempt_complete has correct fields
        complete_event = next(e for e in events if e["event"] == "attempt_complete")
        assert complete_event["attempt"] == 1
        assert complete_event["status"] == "done"
        assert "duration_s" in complete_event

    print("  RET05 PASS: metrics JSONL correctly logged")


def test_RET06_worker_env_vars():
    """NEPTUNE_WORKER_MODE=1 and NEPTUNE_TASK_TITLE set in child env."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="RET06 Env Test", desc="Check env vars are set")
        cmd = _write_worker_script(tmpdir, "dump_env")
        proc = _run_worker_loop(tid, cmd, tmpdir)

        # Task won't be completed (dump_env doesn't call TaskUpdate)
        # but we can check the env dump file
        env_dump = Path(tmpdir) / "env_dump.json"
        assert env_dump.exists(), f"env_dump.json not created: {proc.stdout}\n{proc.stderr}"

        env_data = json.loads(env_dump.read_text())
        assert env_data.get("NEPTUNE_WORKER_MODE") == "1", \
            f"NEPTUNE_WORKER_MODE not set: {env_data.get('NEPTUNE_WORKER_MODE')}"
        assert env_data.get("NEPTUNE_TASK_ID") == tid, \
            f"NEPTUNE_TASK_ID mismatch: {env_data.get('NEPTUNE_TASK_ID')}"
        assert "NEPTUNE_TASK_TITLE" in env_data, \
            f"NEPTUNE_TASK_TITLE not set in env"
        assert "RET06" in env_data.get("NEPTUNE_TASK_TITLE", ""), \
            f"NEPTUNE_TASK_TITLE wrong: {env_data.get('NEPTUNE_TASK_TITLE')}"
        assert "NEPTUNE_MEMORY_SCOPE_ID" in env_data, \
            f"NEPTUNE_MEMORY_SCOPE_ID not set in worker env"
        assert "/scope/" in env_data.get("NEPTUNE_MEMORY_SCOPE_ID", ""), \
            f"NEPTUNE_MEMORY_SCOPE_ID not a scope IRI: {env_data.get('NEPTUNE_MEMORY_SCOPE_ID')}"

    print("  RET06 PASS: worker env vars correctly set")


def test_RET07_tmux_env_preserved():
    """TMUX_PANE and TMUX are still passed through to child (for hook routing)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tid = _create_ready_task(title="RET07 TMUX", desc="Check TMUX vars preserved")
        cmd = _write_worker_script(tmpdir, "dump_env")
        proc = _run_worker_loop(tid, cmd, tmpdir)

        env_dump = Path(tmpdir) / "env_dump.json"
        assert env_dump.exists(), f"env_dump.json not created"

        env_data = json.loads(env_dump.read_text())
        assert env_data.get("TMUX_PANE") == "%99", \
            f"TMUX_PANE not preserved: {env_data.get('TMUX_PANE')}"
        assert "tmux-test" in env_data.get("TMUX", ""), \
            f"TMUX not preserved: {env_data.get('TMUX')}"

    print("  RET07 PASS: TMUX env vars preserved for hooks")


def test_RET08_legacy_task_scope_fallback():
    """Legacy task without memory:scope_id property falls back to edge query."""
    import uuid
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create a scope for the edge
        scope = json.loads(ScopeCreate('test-scope-ret08', kind='project'))
        scope_id = scope['id']

        # Create a task via raw graph insertion — has scope EDGE but no scope_id PROPERTY
        task_id = f"{IRI_BASE}/task/T-{uuid.uuid4().hex[:8]}"
        _raw_query(
            f"CREATE (t:`{MEMORY_TASK}` {{id: $id, `{DCTERMS_TITLE}`: 'RET08 Legacy Task'}}) "
            f"WITH t "
            f"MATCH (s {{id: $sid}}) CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
            f"WITH t "
            f"MATCH (sc {{id: $scid}}) CREATE (t)-[:`{DCTERMS_IS_PART_OF}`]->(sc)",
            {"id": task_id, "sid": f"{MEMORY}status-backlog", "scid": scope_id})

        # Submit and claim so worker-loop can pick it up
        Submit(task_id=task_id)
        Claim(task_id=task_id)

        cmd = _write_worker_script(tmpdir, "dump_env")
        proc = _run_worker_loop(task_id, cmd, tmpdir)

        # Worker should have run the script (not blocked) — check env dump
        env_dump = Path(tmpdir) / "env_dump.json"
        assert env_dump.exists(), \
            f"env_dump.json not created — worker should have run via edge fallback"

        env_data = json.loads(env_dump.read_text())
        assert env_data.get("NEPTUNE_MEMORY_SCOPE_ID") == scope_id, \
            f"NEPTUNE_MEMORY_SCOPE_ID should be set via edge fallback: {env_data.get('NEPTUNE_MEMORY_SCOPE_ID')}"

    print("  RET08 PASS: legacy task uses scope edge fallback")


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
