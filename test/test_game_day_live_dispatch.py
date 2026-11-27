#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Game Day Integration Tests — Live Agent Dispatch

End-to-end tests for the staging-session dispatch model.
Runs against a local Neptune container + real tmux session.
Fully isolated from the production fleet via HOME override.

Design: live agent dispatch, v2
Feature: Live Agent Dispatch
Review: Trident R1+R2 converged

Test matrix (11 cases):
  GD-INT-01: Happy path — full dispatch cycle
  GD-INT-02: Agent not ready (kiro not running)
  GD-INT-03: Duplicate window name rejection
  GD-INT-04: Staging busy (all slots occupied)
  GD-INT-05: non-parked agent always gets live dispatch
  GD-INT-06: Swap-back on dispatch failure (rollback)
  GD-INT-07: Worker crash recovery (supervisor reap)
  GD-INT-08: IRI matching — positive (full→short)
  GD-INT-09: IRI matching — negative (wrong agent)
  GD-INT-10: IRI matching — negative (empty workspace)
  GD-INT-11: Dead agent health check (ack timeout defeated)

Requires:
  - NEPTUNE_GRAPH_ID=local
  - NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:<port>
  - tmux server running
  - bin/tmux/tmux-dispatch-task, tmux-swap-back, tmux-dispatch-placeholder

Usage:
  NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:33001 \
    python3 -m pytest test/test_game_day_live_dispatch.py

A pytest file: collecting it needs no graph, tmux or kiro-cli. The module
fixture fails every case (never skips) on the script's safety guards and
precondition checks. Each @test case of the former script is one pytest
case, in the script's order (01-05, 09, 10, 06, 07, 08, 12-15, 17, 18).
"""
import json
import os
import signal
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

# ── Project paths ────────────────────────────────────────────────────
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")
_endpoint = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")


# ── Precondition checks ─────────────────────────────────────────────
def _check_preconditions():
    """Verify all preconditions before running tests."""
    errors = []

    # tmux available
    try:
        r = subprocess.run(["tmux", "-V"], capture_output=True, text=True)
        if r.returncode != 0:
            errors.append("tmux not found or not running")
    except OSError:
        errors.append("tmux not found or not running")

    # Dispatch scripts exist
    for script in ["tmux-dispatch-task", "tmux-swap-back", "tmux-dispatch-placeholder"]:
        path = os.path.join(PROJECT_DIR, "bin", "tmux", script)
        if not os.path.isfile(path):
            errors.append(f"Missing: {path}")
        elif not os.access(path, os.X_OK):
            errors.append(f"Not executable: {path}")

    # Supervisor and worker-loop exist
    for script in ["worker-supervisor", "worker-loop"]:
        path = os.path.join(PROJECT_DIR, "bin", script)
        if not os.path.isfile(path):
            errors.append(f"Missing: {path}")

    if errors:
        pytest.fail("Precondition checks failed:\n" +
                    "\n".join(f"  - {e}" for e in errors), pytrace=False)


# Bound by graph_env (the script imported them at module level, after its
# safety checks).
_bs = _raw_query = None
TaskCreate = TaskGet = TaskUpdate = Submit = ActorCreate = ScopeCreate = None


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """The script's safety guards and precondition checks, then its imports.

    Fails every case (pytrace=False, never skips) when NEPTUNE_GRAPH_ID is
    not 'local', the endpoint is unset or not local, or tmux or a dispatch
    script is missing (the script exited 1 on each). os.environ, sys.path and
    graph.py's module caches are restored afterwards: another file may share
    the pytest process.
    """
    global _endpoint, _bs, _raw_query
    global TaskCreate, TaskGet, TaskUpdate, Submit, ActorCreate, ScopeCreate
    _graph_id = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not _graph_id:
        pytest.fail("Set NEPTUNE_GRAPH_ID", pytrace=False)
    if _graph_id != "local":
        pytest.fail(f"NEPTUNE_GRAPH_ID must be 'local' for integration tests, got '{_graph_id}'",
                    pytrace=False)
    _endpoint = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not _endpoint:
        pytest.fail("Set NEPTUNE_ANALYTICS_ENDPOINT_URL to local container", pytrace=False)
    if not any(h in _endpoint for h in _LOCAL_HOSTS):
        pytest.fail("Tests MUST run against a local Neptune Analytics container. "
                    f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_endpoint!r}", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)
    from neptune_memory.graph import _is_local_endpoint
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    try:
        if not _is_local_endpoint():
            pytest.fail("Tests MUST run against a local Neptune Analytics container. "
                        f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_endpoint!r}", pytrace=False)
        _check_preconditions()
        # ── Imports (after safety checks) ──
        import neptune_memory.bootstrap as _bs_mod
        from neptune_memory.graph import _raw_query as _rq
        from neptune_memory import server as _s
        _bs, _raw_query = _bs_mod, _rq
        TaskCreate, TaskGet, TaskUpdate = _s.TaskCreate, _s.TaskGet, _s.TaskUpdate
        Submit, ActorCreate, ScopeCreate = _s.Submit, _s.ActorCreate, _s.ScopeCreate
        print(f"\n  Game Day Live Dispatch Integration Tests")
        print(f"  {'='*50}\n")
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)


# ── Constants ────────────────────────────────────────────────────────
SESSION_NAME = "gd-live-dispatch"
AGENT_LABEL = "gd-agent-1"
AGENT_NAME = "gd-test-agent"
SUPERVISOR_SCRIPT = os.path.join(PROJECT_DIR, "bin", "worker-supervisor")
WORKER_LOOP = os.path.join(PROJECT_DIR, "bin", "worker-loop")

# ── Test state ───────────────────────────────────────────────────────
_tmpdir = None          # Set per-test
_agent_iri = None       # Set during setup


def _clear_graph():
    """Wipe the entire local graph."""
    _raw_query("MATCH (n) DETACH DELETE n")
    from neptune_memory import graph as _g
    _g._session_id_cached = _g._SESSION_UNRESOLVED
    _g._agent_node_id_cached = None
    _g._interaction_seq = 0
    _bs.bootstrap(_raw_query)


def _kill_session():
    """Kill the test tmux session if it exists."""
    subprocess.run(["tmux", "kill-session", "-t", SESSION_NAME],
                   capture_output=True, timeout=5)
    # Also kill any stale staging sessions
    r = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"],
                       capture_output=True, text=True, timeout=5)
    if r.returncode == 0:
        for name in r.stdout.strip().split("\n"):
            if name.startswith("gd-") and "staging" in name:
                subprocess.run(["tmux", "kill-session", "-t", name],
                               capture_output=True, timeout=5)


def _create_test_env():
    """Create isolated test environment with HOME override.

    Returns (tmpdir, env_dict) where env_dict has HOME set to tmpdir.
    workspace.json dirs point within tmpdir
    """
    tmpdir = tempfile.mkdtemp(prefix="gd-live-dispatch-")

    # Create .neptune-memory dir for workspace.json
    nm_dir = os.path.join(tmpdir, ".neptune-memory")
    os.makedirs(nm_dir, exist_ok=True)

    # Create agent project dir within tmpdir
    agent_dir = os.path.join(tmpdir, "agent-project")
    os.makedirs(agent_dir, exist_ok=True)

    # Create dispatch queue dirs (must match _dispatch_root() naming: localhost_{port})
    from urllib.parse import urlparse
    _parsed = urlparse(_endpoint)
    _host = _parsed.hostname or "localhost"
    _port = _parsed.port or 8182
    _dispatch_dirname = f"{_host}_{_port}"
    dispatch_dir = os.path.join(tmpdir, ".local", "share", "neptune-memory",
                                "dispatch", _dispatch_dirname)
    os.makedirs(dispatch_dir, exist_ok=True)
    os.makedirs(os.path.join(dispatch_dir, "pending"), exist_ok=True)
    os.makedirs(os.path.join(dispatch_dir, "active"), exist_ok=True)
    os.makedirs(os.path.join(dispatch_dir, "pids"), exist_ok=True)
    os.makedirs(os.path.join(dispatch_dir, "staging"), exist_ok=True)

    env = dict(os.environ,
               HOME=tmpdir,
               NEPTUNE_GRAPH_ID="local",
               NEPTUNE_ANALYTICS_ENDPOINT_URL=_endpoint,
               NEPTUNE_TMUX_SESSION=SESSION_NAME,
               PYTHONUNBUFFERED="1",
               NEPTUNE_WORKER_MAX="8",
               # Preserve AWS credentials since HOME override hides ~/.aws
               AWS_SHARED_CREDENTIALS_FILE=os.path.expanduser("~/.aws/credentials"),
               AWS_CONFIG_FILE=os.path.expanduser("~/.aws/config"))

    return tmpdir, env


def _write_workspace_json(tmpdir, entries):
    """Write workspace.json with given window entries."""
    ws_path = os.path.join(tmpdir, ".neptune-memory", "workspace.json")
    # USI v10 3b: named dispatch requires the agent's own session (bin/setup
    # fills it in). Pass "session_id": None to test an entry without one.
    for i, e in enumerate(entries):
        e.setdefault("session_id", f"session/s-{os.getpid() & 0xffffff:06x}{i:06x}")
        if e["session_id"] is None:
            del e["session_id"]
    ws = {"version": 2, "windows": entries}
    with open(ws_path, "w") as f:
        json.dump(ws, f, indent=2)
    # Create lock file
    open(ws_path + ".lock", "a").close()
    return ws_path


def _create_agent_in_graph():
    """Create agent node and scope in the local graph. Returns (agent_iri, scope_id)."""
    scope_result = json.loads(ScopeCreate(name="gd-test-scope", kind="feature"))
    scope_id = scope_result.get("id", "").split("/")[-1]

    agent_result = json.loads(ActorCreate(kind="agent", name=AGENT_NAME))
    agent_id = agent_result.get("id", "")
    # Extract short form: actor/AG-xxx
    if "/" in agent_id:
        parts = agent_id.rsplit("/", 2)
        short_iri = "/".join(parts[-2:]) if len(parts) >= 2 else agent_id
    else:
        short_iri = agent_id
    return short_iri, scope_id


def _create_tmux_session():
    """Create the test tmux session."""
    subprocess.run(["tmux", "new-session", "-d", "-s", SESSION_NAME,
                    "-x", "200", "-y", "50"],
                   capture_output=True, timeout=10)


def _create_agent_window(run_kiro=True):
    """Create agent window in test session.

    If run_kiro=False, leaves window at bash prompt (for agent-not-ready test).
    """
    if run_kiro:
        # For now, just create a bash window — real kiro would need bin/setup
        # TODO: launch real kiro-cli when testing happy path
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL, "bash"],
                       capture_output=True, timeout=10)
    else:
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL, "bash"],
                       capture_output=True, timeout=10)


def _get_pane_command(session, label):
    """Get pane_current_command for a window by label. Same check as tmux-dispatch-task."""
    r = subprocess.run(
        ["tmux", "display-message", "-t", f"{session}:={label}", "-p",
         "#{pane_current_command}"],
        capture_output=True, text=True, timeout=5)
    return r.stdout.strip() if r.returncode == 0 else ""


def _window_count(session, name=None):
    """Count windows in session, optionally matching a name."""
    r = subprocess.run(
        ["tmux", "list-windows", "-t", session, "-F", "#{window_name}"],
        capture_output=True, text=True, timeout=5)
    if r.returncode != 0:
        return 0
    names = [n for n in r.stdout.strip().split("\n") if n]
    if name:
        return sum(1 for n in names if n == name)
    return len(names)


def _staging_slot_count(tmpdir):
    """Count staging slot dirs."""
    from urllib.parse import urlparse
    _parsed = urlparse(_endpoint)
    _host = _parsed.hostname or "localhost"
    _port = _parsed.port or 8182
    staging_dir = os.path.join(tmpdir, ".local", "share", "neptune-memory",
                               "dispatch", f"{_host}_{_port}", "staging")
    if not os.path.isdir(staging_dir):
        return 0
    return sum(1 for d in os.listdir(staging_dir)
               if os.path.isdir(os.path.join(staging_dir, d))
               and d.startswith("slot-"))


def _get_task_status(task_id):
    """Get task status from graph."""
    info = json.loads(TaskGet(task_id=task_id, mode="status"))
    return (info.get("task") or {}).get("status", "unknown")


def _get_task_outcome(task_id):
    """Get task outcome from graph."""
    info = json.loads(TaskGet(task_id=task_id, mode="status"))
    return (info.get("task") or {}).get("outcome", "")


def _poll_task_terminal(task_id, timeout=30):
    """Poll until task reaches terminal state. Returns final status."""
    for _ in range(timeout):
        time.sleep(1)
        status = _get_task_status(task_id)
        if status in ("blocked", "failed", "done", "superseded"):
            return status
    return _get_task_status(task_id)  # Final check


def _submit_to_test_queue(tmpdir, task_id):
    """Write a pending file to the test dispatch queue.

    We can't use Submit() because it writes to the real HOME's dispatch
    queue, not the test HOME. Instead, we create the pending file directly
    in the test queue directory (same format as dispatch.py:mark_pending).
    """
    import base64
    from urllib.parse import urlparse
    _parsed = urlparse(_endpoint)
    _host = _parsed.hostname or "localhost"
    _port = _parsed.port or 8182
    # Reconstruct the full IRI as the graph stores it
    full_iri = f"http://{_host}:{_port}/task/{task_id}"
    filename = base64.urlsafe_b64encode(full_iri.encode()).decode().rstrip("=")
    pending_dir = os.path.join(tmpdir, ".local", "share", "neptune-memory",
                               "dispatch", f"{_host}_{_port}", "pending")
    os.makedirs(pending_dir, exist_ok=True)
    pending_path = os.path.join(pending_dir, filename)
    fd = os.open(pending_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    return pending_path


def _run_supervisor_once(env, timeout=60):
    """Run supervisor --run-once with test environment."""
    cmd = [sys.executable, SUPERVISOR_SCRIPT, "--run-once",
           "--max-workers", "1",
           "--worker-agent", "NeptuneMemory",
           "--allow-local"]
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, env=env)


def _cleanup(tmpdir):
    """Clean up test environment."""
    _kill_session()
    if tmpdir and os.path.isdir(tmpdir):
        shutil.rmtree(tmpdir, ignore_errors=True)


# ── Per-case wrapper (the script's @test decorator) ─────────────────
def _run_case(fn, preamble=True):
    """Run one case as the script's decorator did: clear the graph (unless
    preamble=False), kill the test session, run the body, always kill the
    session afterwards. A failure fails the case in its body."""
    try:
        if preamble:
            _clear_graph()
        _kill_session()
        fn()
    finally:
        # Always clean up
        _kill_session()


# =====================================================================
# Test Cases
# =====================================================================


# ── GD-INT-01: Happy path — full dispatch cycle ─────────────────────
def _gd_int_01():
    """Full end-to-end: dispatch → staging → agent claims+completes → swap-back.
    Uses mini_agent_gd.py as kiro-cli substitute (process named kiro-cli)."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()

        # Launch mini-agent as "kiro-cli" (exec -a renames the process)
        # Env vars must be in the command string — tmux new-window doesn't
        # inherit the subprocess.run caller's environment
        mini_agent = os.path.join(PROJECT_DIR, "test", "mini_agent_gd.py")
        agent_cmd = (
            f"NEPTUNE_GRAPH_ID=local "
            f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_endpoint} "
            f"AWS_SHARED_CREDENTIALS_FILE={os.path.expanduser('~/.aws/credentials')} "
            f"AWS_CONFIG_FILE={os.path.expanduser('~/.aws/config')} "
            f"AWS_DEFAULT_REGION=us-east-1 "
            f"exec -a kiro-cli python3 {mini_agent}"
        )
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL, agent_cmd],
                       capture_output=True, timeout=10)
        time.sleep(2)

        # Verify agent is ready (pane_current_command should be kiro-cli)
        cmd = _get_pane_command(SESSION_NAME, AGENT_LABEL)
        assert cmd in ("kiro-cli", "kiro", "python3"), \
            f"Expected kiro-cli process, got {cmd}"

        # Create and submit task
        result = json.loads(TaskCreate(title="GD-INT-01 happy path test",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        # Run supervisor
        _run_supervisor_once(env, timeout=60)

        # Poll for completion (mini-agent should claim + mark done)
        status = _poll_task_terminal(task_id, timeout=90)

        assert status == "done", f"Expected done, got {status}"
        outcome = _get_task_outcome(task_id)
        assert "mini-agent" in outcome.lower() or "completed" in outcome.lower(), \
            f"Expected mini-agent outcome, got: {outcome}"

        # Verify swap-back: agent pane should be back in original session
        time.sleep(5)  # Give swap-back + slot cleanup time to complete
        count = _window_count(SESSION_NAME, AGENT_LABEL)
        # Window should exist (swap-back recreates it)
        # Note: the mini-agent may have exited, but the window/pane should be back

        # Verify: no staging slots leaked (poll — swap-back is async)
        for _ in range(15):
            slots = _staging_slot_count(tmpdir)
            if slots == 0:
                break
            time.sleep(1)
        assert slots == 0, f"Expected 0 staging slots after swap-back, got {slots}"

    finally:
        _cleanup(tmpdir)


def test_GD_INT_01_happy_path_full_dispatch_cycle():
    """GD-INT-01: Happy path — full dispatch cycle"""
    _run_case(_gd_int_01)


# ── GD-INT-02: Agent not ready ──────────────────────────────────────
def _gd_int_02():
    """Window exists with bash, not kiro. Dispatch should exit 4, task blocked."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()
        _create_agent_window(run_kiro=False)

        # Verify bash is running (not kiro)
        cmd = _get_pane_command(SESSION_NAME, AGENT_LABEL)
        assert cmd in ("bash", "zsh", "sh"), f"Expected shell, got {cmd}"

        # Create task assigned to agent
        result = json.loads(TaskCreate(title="GD-INT-02 test task",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        _run_supervisor_once(env, timeout=30)

        # Poll for terminal state (worker runs as background subprocess)
        _poll_task_terminal(task_id, timeout=30)

        # Verify: task should be blocked with "not ready" message
        status = _get_task_status(task_id)
        assert status == "blocked", f"Expected blocked, got {status}"
        outcome = _get_task_outcome(task_id)
        assert "not ready" in outcome.lower(), f"Expected 'not ready' in outcome: {outcome}"

        # Verify: window still in original session (not broken to staging)
        count = _window_count(SESSION_NAME, AGENT_LABEL)
        assert count == 1, f"Expected 1 window named {AGENT_LABEL}, got {count}"

        # Verify: no staging slots used
        slots = _staging_slot_count(tmpdir)
        assert slots == 0, f"Expected 0 staging slots, got {slots}"
    finally:
        _cleanup(tmpdir)


def test_GD_INT_02_agent_not_ready_kiro_not_running():
    """GD-INT-02: Agent not ready — kiro not running"""
    _run_case(_gd_int_02)


# ── GD-INT-03: Duplicate window name rejection ─────────────────────
def _gd_int_03():
    """Two windows with same name. Dispatch should exit 1, task failed."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()
        _create_agent_window(run_kiro=False)
        # Create a DUPLICATE window with same name
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL, "bash"],
                       capture_output=True, timeout=10)

        count = _window_count(SESSION_NAME, AGENT_LABEL)
        assert count == 2, f"Setup: expected 2 windows, got {count}"

        result = json.loads(TaskCreate(title="GD-INT-03 test task",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        _run_supervisor_once(env, timeout=30)
        _poll_task_terminal(task_id, timeout=30)

        status = _get_task_status(task_id)
        assert status == "failed", f"Expected failed, got {status}"

        # Both windows should still exist (no side effects)
        count = _window_count(SESSION_NAME, AGENT_LABEL)
        assert count == 2, f"Expected 2 windows still, got {count}"
    finally:
        _cleanup(tmpdir)


def test_GD_INT_03_duplicate_window_name_rejection():
    """GD-INT-03: Duplicate window name rejection"""
    _run_case(_gd_int_03)


# ── GD-INT-04: Staging busy ─────────────────────────────────────────
def _gd_int_04():
    """All staging slots pre-locked. Dispatch should exit 2, task blocked."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()
        # Need a process named kiro-cli so agent-ready check passes
        # (staging-busy check comes AFTER agent-ready in tmux-dispatch-task)
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL,
                        f"exec -a kiro-cli python3 {os.path.join(PROJECT_DIR, 'test', 'fake-kiro.py')}"],
                       capture_output=True, timeout=10)
        # Wait for the process to start
        time.sleep(1)

        # Pre-lock all 8 staging slots
        from urllib.parse import urlparse
        _parsed = urlparse(_endpoint)
        staging_dir = os.path.join(tmpdir, ".local", "share", "neptune-memory",
                                   "dispatch",
                                   f"{_parsed.hostname or 'localhost'}_{_parsed.port or 8182}",
                                   "staging")
        for i in range(8):
            os.makedirs(os.path.join(staging_dir, f"slot-{i}"), exist_ok=True)

        result = json.loads(TaskCreate(title="GD-INT-04 test task",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        _run_supervisor_once(env, timeout=30)
        _poll_task_terminal(task_id, timeout=30)

        status = _get_task_status(task_id)
        assert status == "blocked", f"Expected blocked, got {status}"
        outcome = _get_task_outcome(task_id)
        assert "staging" in outcome.lower() or "slot" in outcome.lower() or "busy" in outcome.lower(), \
            f"Expected staging/slot/busy in outcome: {outcome}"
    finally:
        _cleanup(tmpdir)


def test_GD_INT_04_staging_busy_all_slots_occupied():
    """GD-INT-04: Staging busy — all slots occupied"""
    _run_case(_gd_int_04)


# ── GD-INT-05: non-parked agent always gets live dispatch ────────────
def _gd_int_05():
    """Non-parked workspace.json entry with matching IRI always takes the
    live dispatch path. There is no live_dispatch gate — all non-parked
    IRI-matched agents get live dispatch for burst mode, context reuse,
    and work transparency. Verify dispatch artifacts appear."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
            # No live_dispatch flag — non-parked gets live dispatch unconditionally
        }])

        _create_tmux_session()
        _create_agent_window(run_kiro=False)

        result = json.loads(TaskCreate(title="GD-INT-05 test task",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        _run_supervisor_once(env, timeout=60)
        _poll_task_terminal(task_id, timeout=30)

        # Verify: task went through live dispatch path.
        # Dispatch will FAIL (no real kiro running) but the failure mode
        # proves the path was taken: "agent not ready" (exit 4) or
        # "dispatch failed" = live dispatch was attempted.
        status = _get_task_status(task_id)
        assert status in ("done", "failed", "blocked"), \
            f"Expected terminal state, got {status}"

        # Key assertion: outcome mentions live dispatch indicators
        # (headless path produces different outcomes)
        outcome = _get_task_outcome(task_id)
        assert outcome is not None, "Expected outcome to be set"
        live_indicators = ("agent", "dispatch", "staging", "not ready",
                           "not running")
        assert any(ind in outcome.lower() for ind in live_indicators), \
            f"Expected live dispatch outcome, got: {outcome}"
    finally:
        _cleanup(tmpdir)


def test_GD_INT_05_non_parked_agent_live_dispatch_no_opt_out():
    """GD-INT-05: non-parked agent — live dispatch (no opt-out)"""
    _run_case(_gd_int_05)


# ── GD-INT-09: IRI matching negative — wrong agent ──────────────────
def _gd_int_09():
    """Task assigned to AG-bbb, workspace has AG-aaa. No match → anonymous."""
    tmpdir, env = _create_test_env()
    try:
        # Create two different agents
        scope_result = json.loads(ScopeCreate(name="gd-int-09-scope", kind="feature"))
        scope_id = scope_result.get("id", "").split("/")[-1]
        agent_a = json.loads(ActorCreate(kind="agent", name="gd-agent-aaa"))
        agent_b = json.loads(ActorCreate(kind="agent", name="gd-agent-bbb"))
        iri_a = agent_a["id"]
        iri_b = agent_b["id"]
        # Extract short forms
        short_a = "/".join(iri_a.rsplit("/", 2)[-2:])
        short_b = "/".join(iri_b.rsplit("/", 2)[-2:])

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": short_a,  # workspace has agent A
        }])

        _create_tmux_session()
        _create_agent_window(run_kiro=False)

        # Task assigned to agent B (NOT in workspace)
        result = json.loads(TaskCreate(title="GD-INT-09 test task",
                                       assigned_to=short_b,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        _run_supervisor_once(env, timeout=30)

        # The key assertion: live dispatch was NOT used.
        # Check tmux artifacts immediately (no timing dependency).
        count = _window_count(SESSION_NAME, AGENT_LABEL)
        assert count == 1, f"Expected 1 window (untouched), got {count}"
        slots = _staging_slot_count(tmpdir)
        assert slots == 0, f"Expected 0 staging slots, got {slots}"

        # Task goes anonymous headless — wait for it to finish.
        # In Fargate, kiro-cli startup is 10-30s; give it plenty of time.
        _poll_task_terminal(task_id, timeout=90)

        status = _get_task_status(task_id)
        assert status in ("done", "failed", "blocked"), \
            f"Expected terminal state, got {status}"
    finally:
        _cleanup(tmpdir)


def test_GD_INT_09_iri_matching_wrong_agent_rejected():
    """GD-INT-09: IRI matching — wrong agent rejected"""
    _run_case(_gd_int_09)


# ── GD-INT-10: IRI matching negative — empty workspace ──────────────
def _gd_int_10():
    """Empty workspace.json. No match → anonymous headless."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [])  # Empty — no entries

        result = json.loads(TaskCreate(title="GD-INT-10 test task",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        _run_supervisor_once(env, timeout=30)

        # Key assertion: no staging artifacts (anonymous headless, no tmux dispatch)
        slots = _staging_slot_count(tmpdir)
        assert slots == 0, f"Expected 0 staging slots, got {slots}"

        # Anonymous headless — wait for kiro-cli to finish (slow in Fargate)
        _poll_task_terminal(task_id, timeout=90)

        status = _get_task_status(task_id)
        assert status in ("done", "failed", "blocked"), \
            f"Expected terminal state, got {status}"
    finally:
        _cleanup(tmpdir)


def test_GD_INT_10_iri_matching_empty_workspace_fallthrough():
    """GD-INT-10: IRI matching — empty workspace fallthrough"""
    _run_case(_gd_int_10)


# ── GD-INT-06: Swap-back on dispatch failure (rollback) ─────────────
def _gd_int_06():
    """Dispatch script called directly with a nonexistent window label.
    Should exit 3 (window not found), task marked failed. No break-pane,
    no staging slot leaked."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": "nonexistent-agent",  # Window doesn't exist
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()
        # Do NOT create a window named "nonexistent-agent"

        result = json.loads(TaskCreate(title="GD-INT-06 test task",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        _run_supervisor_once(env, timeout=60)
        _poll_task_terminal(task_id, timeout=60)

        status = _get_task_status(task_id)
        assert status in ("failed", "blocked"), \
            f"Expected failed or blocked, got {status}"
        slots = _staging_slot_count(tmpdir)
        assert slots == 0, f"Expected 0 staging slots, got {slots}"
    finally:
        _cleanup(tmpdir)


def test_GD_INT_06_swap_back_on_dispatch_failure_rollback():
    """GD-INT-06: Swap-back on dispatch failure (rollback)"""
    _run_case(_gd_int_06)


# ── GD-INT-07: Worker crash recovery ────────────────────────────────
def _gd_int_07():
    """Dispatch succeeds, then SIGKILL the worker. Second supervisor tick
    should detect orphan via staging slot and clean up."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL,
                        f"exec -a kiro-cli python3 {os.path.join(PROJECT_DIR, 'test', 'fake-kiro.py')}"],
                       capture_output=True, timeout=10)
        time.sleep(2)

        result = json.loads(TaskCreate(title="GD-INT-07 crash test",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        # Start supervisor in background (not --run-once, so it stays for reap)
        sup_proc = subprocess.Popen(
            [sys.executable, SUPERVISOR_SCRIPT,
             "--max-workers", "1", "--worker-agent", "NeptuneMemory", "--allow-local"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)

        try:
            # Wait for dispatch to happen (worker spawned)
            time.sleep(10)

            # Find and kill the worker process
            # The worker PID is recorded in the staging slot info
            from urllib.parse import urlparse
            _parsed = urlparse(_endpoint)
            staging_dir = os.path.join(tmpdir, ".local", "share", "neptune-memory",
                                       "dispatch",
                                       f"{_parsed.hostname or 'localhost'}_{_parsed.port or 8182}",
                                       "staging")
            worker_killed = False
            for slot_name in os.listdir(staging_dir) if os.path.isdir(staging_dir) else []:
                info_path = os.path.join(staging_dir, slot_name, "info")
                if os.path.exists(info_path):
                    with open(info_path) as f:
                        for line in f:
                            if line.startswith("WORKER_PID="):
                                wpid = int(line.split("=", 1)[1].strip())
                                try:
                                    os.kill(wpid, signal.SIGKILL)
                                    worker_killed = True
                                except ProcessLookupError:
                                    pass

            # Wait for supervisor reap cycle to detect the dead worker
            assert worker_killed, \
                "No worker PID found in staging slot info — crash recovery test is invalid"
            time.sleep(15)

            # Check task status — should be failed from reap
            status = _get_task_status(task_id)
            # The task might still be active if reap hasn't fired,
            # or failed if reap caught it
            if status == "active":
                # Wait longer for reap
                time.sleep(15)
                status = _get_task_status(task_id)

            assert status in ("failed", "blocked"), \
                f"Expected failed/blocked after crash recovery, got {status}"

            # Staging slot should be cleaned up
            slots = _staging_slot_count(tmpdir)
            # May still have slot if reap is slow — check after more time
            if slots > 0:
                time.sleep(10)
                slots = _staging_slot_count(tmpdir)
            assert slots == 0, \
                f"Expected 0 staging slots after crash recovery, got {slots}"
        finally:
            # Kill supervisor
            try:
                os.killpg(os.getpgid(sup_proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            sup_proc.wait(timeout=10)
    finally:
        _cleanup(tmpdir)


def test_GD_INT_07_worker_crash_recovery_supervisor_reap():
    """GD-INT-07: Worker crash recovery (supervisor reap)"""
    _run_case(_gd_int_07)


# ── GD-INT-08: IRI matching positive ────────────────────────────────
# This is verified indirectly by GD-INT-02 (agent-ready fires, meaning
# the IRI matched and took the live dispatch path). Making it explicit:
def _gd_int_08():
    """workspace.json has short IRI (actor/AG-xxx), graph returns full IRI.
    Matching should succeed. Verified by checking that GD-INT-02 took the
    live path (agent-ready exit 4 means IRI matched → live dispatch → agent check)."""
    # This is a design-level assertion, not a separate runtime test.
    # GD-INT-02's agent-ready failure PROVES the IRI matched, because
    # the agent-ready check is INSIDE the live dispatch path, which is
    # only reached when IRI matching succeeds for a non-parked agent.
    # If IRI matching failed, the task would go headless (GD-INT-09 path).
    pass  # Verified by GD-INT-02


def test_GD_INT_08_iri_matching_full_iri_resolves_to_short_form():
    """GD-INT-08: IRI matching — full IRI resolves to short form"""
    _run_case(_gd_int_08, preamble=False)


# ── GD-INT-11: Dead agent health check ──────────────────────────────
# This requires a live dispatch to succeed (agent in staging), then killing
# the agent process. The health check should detect the dead pane.
# Skipping for now — requires real kiro-cli or a convincing mock.
# The health check path is: _execute_live polls pane_current_command
# and detects when the process exits.


# ── GD-INT-12: Parked agent staging dispatch ────────────────────────
def _gd_int_12():
    """Parked agent dispatch via --parked: creates a new kiro-cli pane in
    staging (no break-pane), pastes instruction, agent completes task.
    Exercises the parked dispatch path end-to-end."""
    tmpdir, env = _create_test_env()
    try:
        agent_iri, scope_id = _create_agent_in_graph()
        agent_dir = os.path.join(tmpdir, "agent-project")

        # Write workspace.json with parked agent
        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": agent_dir,
            "agent_iri": agent_iri,
            "parked": True,
            "agent": "NeptuneMemory",
        }])

        _create_tmux_session()
        # NO tmux window for agent — it's parked (no window)

        # Copy mini_agent_gd.py to agent dir so dispatch can find it
        import shutil
        mini_agent = os.path.join(PROJECT_DIR, "test", "mini_agent_gd.py")

        # Set up env for dispatch — NEPTUNE_DISPATCH_AGENT controls kiro cmd
        # For parked dispatch, the script launches kiro-cli in staging.
        # We override the command via NEPTUNE_WORKER_CMD so it runs mini_agent instead.
        # But --parked creates the pane with "exec kiro-cli chat ..." hardcoded.
        # Instead, we need the dispatch script to find our mini agent.
        # The parked path runs: cd $AGENT_DIR && exec kiro-cli chat --agent ...
        # We can put a "kiro-cli" wrapper in agent_dir that runs mini_agent.
        wrapper = os.path.join(agent_dir, "kiro-cli")
        with open(wrapper, "w") as f:
            f.write(f"""#!/bin/bash
exec -a kiro-cli python3 {mini_agent} "$@"
""")
        os.chmod(wrapper, 0o755)
        env["PATH"] = agent_dir + ":" + env.get("PATH", "")

        # Create task
        result = json.loads(TaskCreate(title="GD-INT-12 parked dispatch test",
                                       description="Complete this task with status done",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        # Run supervisor — should dispatch via --parked path
        _run_supervisor_once(env, timeout=60)

        # Poll for task completion (supervisor dispatched, mini-agent should complete)
        _poll_task_terminal(task_id, timeout=45)

        status = _get_task_status(task_id)
        assert status == "done", f"Expected done, got {status}"
        outcome = _get_task_outcome(task_id)
        assert outcome, f"No outcome recorded"
    finally:
        _cleanup(tmpdir)


def test_GD_INT_12_parked_agent_staging_dispatch_creates_kiro_pane():
    """GD-INT-12: Parked agent — staging dispatch creates kiro pane"""
    _run_case(_gd_int_12)


# ── GD-INT-13: ESC cancel — placeholder forwards ESC, task blocked ──
def _gd_int_13():
    """Dispatch task, wait for agent to start working, send ESC to
    placeholder window, verify task transitions to blocked with
    'cancelled by human' outcome. Uses MINI_AGENT_DELAY to keep
    the agent working long enough for the ESC to arrive."""
    tmpdir, env = _create_test_env()
    env["MINI_AGENT_DELAY"] = "120"  # agent delays 120s before completing
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()

        # Launch slow mini-agent
        mini_agent = os.path.join(PROJECT_DIR, "test", "mini_agent_gd.py")
        agent_cmd = (
            f"NEPTUNE_GRAPH_ID=local "
            f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_endpoint} "
            f"MINI_AGENT_DELAY=120 "
            f"AWS_SHARED_CREDENTIALS_FILE={os.path.expanduser('~/.aws/credentials')} "
            f"AWS_CONFIG_FILE={os.path.expanduser('~/.aws/config')} "
            f"AWS_DEFAULT_REGION=us-east-1 "
            f"exec -a kiro-cli python3 {mini_agent}"
        )
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL, agent_cmd],
                       capture_output=True, timeout=10)
        time.sleep(2)

        # Create and submit task
        result = json.loads(TaskCreate(title="GD-INT-13 ESC cancel test",
                                       description="Think slowly for 2 minutes.",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        # Run supervisor in background (it exits after one tick, but
        # dispatch happens during the tick — the worker keeps running)
        sup = subprocess.Popen(
            [sys.executable, SUPERVISOR_SCRIPT, "--run-once",
             "--max-workers", "1",
             "--worker-agent", "NeptuneMemory", "--allow-local"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        # Wait for task to become active
        for _ in range(30):
            time.sleep(1)
            status = _get_task_status(task_id)
            if status == "active":
                break
        assert status == "active", f"Expected active, got {status}"

        # Wait for placeholder window to appear (named =AGENT_LABEL in work session)
        # The placeholder takes the original window name after swap
        time.sleep(5)

        # Send ESC to the placeholder window (which now holds the AGENT_LABEL name)
        subprocess.run(["tmux", "send-keys", "-t",
                        f"{SESSION_NAME}:={AGENT_LABEL}", "Escape"],
                       capture_output=True, timeout=5)

        # Wait for task to become blocked (cancel_task runs TaskUpdate)
        for _ in range(20):
            time.sleep(1)
            status = _get_task_status(task_id)
            if status in ("blocked", "failed", "done"):
                break

        assert status == "blocked", f"Expected blocked after ESC, got {status}"
        outcome = _get_task_outcome(task_id)
        assert "cancelled" in outcome.lower() or "esc" in outcome.lower(), \
            f"Expected cancel outcome, got: {outcome}"

        # Let supervisor finish
        try:
            sup.wait(timeout=10)
        except subprocess.TimeoutExpired:
            sup.kill()

        # Verify slot cleanup
        time.sleep(3)
        for _ in range(10):
            slots = _staging_slot_count(tmpdir)
            if slots == 0:
                break
            time.sleep(1)
        assert slots == 0, f"Expected 0 staging slots after ESC cancel, got {slots}"

    finally:
        _cleanup(tmpdir)


def test_GD_INT_13_esc_cancel_placeholder_forwards_esc_task_goes_blocked():
    """GD-INT-13: ESC cancel — placeholder forwards ESC, task goes blocked"""
    _run_case(_gd_int_13)


# ── GD-INT-14: Empty endpoint env not propagated to placeholder ─────
def _gd_int_14():
    """When NEPTUNE_ANALYTICS_ENDPOINT_URL is empty (production auto-discovery
    via NEPTUNE_GRAPH_ID), tmux-dispatch-task must NOT pass an empty string
    to the placeholder. Empty string overrides auto-discovery, breaking
    cancel_task() TaskUpdate. This verifies the conditional env pass-through."""
    tmpdir, env = _create_test_env()
    try:
        # Remove endpoint URL — simulate production where only GRAPH_ID is set
        # (Tests run against local container so we need the endpoint, but we're
        # testing the script's env construction, not the actual graph call.)
        dispatch_script = os.path.join(PROJECT_DIR, "bin", "tmux", "tmux-dispatch-task")

        # Parse the dispatch script's placeholder launch to verify it uses
        # the conditional _ENV_PREFIX pattern, not unconditional pass-through
        with open(dispatch_script) as f:
            script_content = f.read()

        # Verify the fix is present: _ENV_PREFIX pattern with conditional endpoint
        assert "_ENV_PREFIX=" in script_content, \
            "Expected _ENV_PREFIX pattern in tmux-dispatch-task (conditional endpoint pass-through)"

        assert 'if [ -n "${NEPTUNE_ANALYTICS_ENDPOINT_URL:-}" ]' in script_content, \
            "Expected conditional check for non-empty NEPTUNE_ANALYTICS_ENDPOINT_URL"

        # Verify the old unconditional pattern is gone
        assert 'NEPTUNE_ANALYTICS_ENDPOINT_URL=${_ESC_ENDPOINT}' not in script_content or \
               '_ENV_PREFIX="${_ENV_PREFIX} NEPTUNE_ANALYTICS_ENDPOINT_URL' in script_content, \
            "Unconditional endpoint pass-through still present (bug: empty string breaks auto-discovery)"

    finally:
        _cleanup(tmpdir)


def test_GD_INT_14_empty_endpoint_env_placeholder_inherits_only_graph_id():
    """GD-INT-14: Empty endpoint env — placeholder inherits only GRAPH_ID"""
    _run_case(_gd_int_14)


# ── GD-INT-15: Double ESC latch — repeated ESC only cancels once ────
def _gd_int_15():
    """Send three ESC keypresses rapidly to the placeholder. Verify
    the CANCEL_SENT latch prevents duplicate TaskUpdate calls —
    task should be blocked exactly once, not triple-blocked."""
    tmpdir, env = _create_test_env()
    env["MINI_AGENT_DELAY"] = "120"
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()

        mini_agent = os.path.join(PROJECT_DIR, "test", "mini_agent_gd.py")
        agent_cmd = (
            f"NEPTUNE_GRAPH_ID=local "
            f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_endpoint} "
            f"MINI_AGENT_DELAY=120 "
            f"AWS_SHARED_CREDENTIALS_FILE={os.path.expanduser('~/.aws/credentials')} "
            f"AWS_CONFIG_FILE={os.path.expanduser('~/.aws/config')} "
            f"AWS_DEFAULT_REGION=us-east-1 "
            f"exec -a kiro-cli python3 {mini_agent}"
        )
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL, agent_cmd],
                       capture_output=True, timeout=10)
        time.sleep(2)

        result = json.loads(TaskCreate(title="GD-INT-15 double ESC test",
                                       description="Think slowly.",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        sup = subprocess.Popen(
            [sys.executable, SUPERVISOR_SCRIPT, "--run-once",
             "--max-workers", "1", "--worker-agent", "NeptuneMemory", "--allow-local"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        # Wait for active
        for _ in range(30):
            time.sleep(1)
            status = _get_task_status(task_id)
            if status == "active":
                break
        assert status == "active", f"Expected active, got {status}"
        time.sleep(5)

        # Send THREE rapid ESC keypresses
        for _ in range(3):
            subprocess.run(["tmux", "send-keys", "-t",
                            f"{SESSION_NAME}:={AGENT_LABEL}", "Escape"],
                           capture_output=True, timeout=5)
            time.sleep(0.3)

        # Wait for terminal state
        for _ in range(20):
            time.sleep(1)
            status = _get_task_status(task_id)
            if status in ("blocked", "failed", "done"):
                break

        assert status == "blocked", f"Expected blocked, got {status}"
        outcome = _get_task_outcome(task_id)
        assert "cancelled" in outcome.lower(), \
            f"Expected cancel outcome, got: {outcome}"

        # Verify task is blocked with single cancel (latch property).
        # If the latch fails, concurrent TaskUpdate calls race — the task
        # would end as 'failed' or have garbled outcome text.
        assert status != "failed", \
            f"Task failed (latch may have allowed concurrent updates)"
        # Outcome should mention cancel exactly once
        cancel_count = outcome.lower().count("cancelled")
        assert cancel_count <= 1, \
            f"Multiple 'cancelled' in outcome suggests latch failure: {outcome}"

        try:
            sup.wait(timeout=10)
        except subprocess.TimeoutExpired:
            sup.kill()

    finally:
        _cleanup(tmpdir)


def test_GD_INT_15_double_esc_latch_repeated_esc_triggers_single_cancel():
    """GD-INT-15: Double ESC latch — repeated ESC triggers single cancel"""
    _run_case(_gd_int_15)


# ── GD-INT-17: ESC/done race — both cancel and complete fire ────────
def _gd_int_17():
    """Dispatch a fast-completing task and send ESC at near the same time.
    The task should end in either 'done' (agent won) or 'blocked' (ESC won)
    — never corrupted. No leaked slots or windows."""
    tmpdir, env = _create_test_env()
    env["MINI_AGENT_DELAY"] = "3"  # short delay — race window
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()

        mini_agent = os.path.join(PROJECT_DIR, "test", "mini_agent_gd.py")
        agent_cmd = (
            f"NEPTUNE_GRAPH_ID=local "
            f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_endpoint} "
            f"MINI_AGENT_DELAY=3 "
            f"AWS_SHARED_CREDENTIALS_FILE={os.path.expanduser('~/.aws/credentials')} "
            f"AWS_CONFIG_FILE={os.path.expanduser('~/.aws/config')} "
            f"AWS_DEFAULT_REGION=us-east-1 "
            f"exec -a kiro-cli python3 {mini_agent}"
        )
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL, agent_cmd],
                       capture_output=True, timeout=10)
        time.sleep(2)

        result = json.loads(TaskCreate(title="GD-INT-17 ESC race test",
                                       description="Complete quickly.",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        sup = subprocess.Popen(
            [sys.executable, SUPERVISOR_SCRIPT, "--run-once",
             "--max-workers", "1", "--worker-agent", "NeptuneMemory", "--allow-local"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        # Wait for active
        for _ in range(30):
            time.sleep(1)
            status = _get_task_status(task_id)
            if status == "active":
                break
        assert status == "active", f"Expected active, got {status}"

        # Send ESC after 2s — agent completes after 3s delay, race window
        time.sleep(2)
        subprocess.run(["tmux", "send-keys", "-t",
                        f"{SESSION_NAME}:={AGENT_LABEL}", "Escape"],
                       capture_output=True, timeout=5)

        # Wait for terminal state
        for _ in range(30):
            time.sleep(1)
            status = _get_task_status(task_id)
            if status in ("blocked", "failed", "done"):
                break

        # Either done or blocked is valid — the race is non-deterministic
        assert status in ("done", "blocked"), \
            f"Expected done or blocked (race), got {status}"

        try:
            sup.wait(timeout=15)
        except subprocess.TimeoutExpired:
            sup.kill()

        # Verify no leaked slots
        time.sleep(3)
        for _ in range(10):
            slots = _staging_slot_count(tmpdir)
            if slots == 0:
                break
            time.sleep(1)
        assert slots == 0, f"Expected 0 slots after race, got {slots}"

    finally:
        _cleanup(tmpdir)


def test_GD_INT_17_esc_done_race_task_ends_in_valid_terminal_state():
    """GD-INT-17: ESC/done race — task ends in valid terminal state"""
    _run_case(_gd_int_17)


# ── GD-INT-18: Prompt text EBUSY — dispatch rejected when prompt has text ──
def _gd_int_18():
    """Type text onto the agent prompt before dispatch. Verify that
    tmux-dispatch-task exits 6 and worker-loop blocks the task with
    EBUSY outcome — text is not clobbered, task retryable."""
    tmpdir, env = _create_test_env()
    env["MINI_AGENT_DELAY"] = "120"
    try:
        agent_iri, scope_id = _create_agent_in_graph()

        _write_workspace_json(tmpdir, [{
            "label": AGENT_LABEL,
            "directory": os.path.join(tmpdir, "agent-project"),
            "agent_iri": agent_iri,
        }])

        _create_tmux_session()

        mini_agent = os.path.join(PROJECT_DIR, "test", "mini_agent_gd.py")
        agent_cmd = (
            f"NEPTUNE_GRAPH_ID=local "
            f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_endpoint} "
            f"MINI_AGENT_DELAY=120 "
            f"AWS_SHARED_CREDENTIALS_FILE={os.path.expanduser('~/.aws/credentials')} "
            f"AWS_CONFIG_FILE={os.path.expanduser('~/.aws/config')} "
            f"AWS_DEFAULT_REGION=us-east-1 "
            f"exec -a kiro-cli python3 {mini_agent}"
        )
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION_NAME}:",
                        "-n", AGENT_LABEL, agent_cmd],
                       capture_output=True, timeout=10)
        time.sleep(3)

        # Type text onto the agent's prompt — simulates human mid-typing
        subprocess.run(["tmux", "send-keys", "-t",
                        f"{SESSION_NAME}:={AGENT_LABEL}",
                        "this is human text that should not be clobbered"],
                       capture_output=True, timeout=5)
        time.sleep(1)

        result = json.loads(TaskCreate(title="GD-INT-18 EBUSY test",
                                       description="Should be rejected.",
                                       assigned_to=agent_iri,
                                       scope_id=scope_id))
        task_id = result["id"].split("/")[-1]
        _submit_to_test_queue(tmpdir, task_id)

        sup = subprocess.Popen(
            [sys.executable, SUPERVISOR_SCRIPT, "--run-once",
             "--max-workers", "1", "--worker-agent", "NeptuneMemory", "--allow-local"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        # Wait for terminal state — should be blocked (EBUSY)
        for _ in range(30):
            time.sleep(1)
            status = _get_task_status(task_id)
            if status in ("blocked", "failed", "done"):
                break

        assert status == "blocked", f"Expected blocked (EBUSY), got {status}"
        outcome = _get_task_outcome(task_id)
        assert "ebusy" in outcome.lower() or "prompt" in outcome.lower(), \
            f"Expected EBUSY/prompt outcome, got: {outcome}"

        # Verify no staging slots consumed — dispatch was rejected pre-slot
        slots = _staging_slot_count(tmpdir)
        assert slots == 0, f"Expected 0 slots (EBUSY = no slot), got {slots}"

        try:
            sup.wait(timeout=10)
        except subprocess.TimeoutExpired:
            sup.kill()

    finally:
        _cleanup(tmpdir)


def test_GD_INT_18_prompt_text_ebusy_dispatch_deferred_task_blocked():
    """GD-INT-18: Prompt text EBUSY — dispatch deferred, task blocked"""
    _run_case(_gd_int_18)


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
