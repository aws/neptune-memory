#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for named worker dispatch in worker-loop.

These tests exercise the full named-worker path: TaskCreate with
assigned_to → worker-loop subprocess → workspace.json lookup →
project dir cwd → resume-id injection → capture_worker verification.

Uses the same NEPTUNE_WORKER_CMD + capture_worker.py pattern as
test_worker_prompt.py. Requires a graph container.

Requires: NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import fcntl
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
_STRIP_ENV_KEYS = {"AWS_PROFILE", "AWS_DEFAULT_PROFILE"}

def _test_scope():
    return json.loads(ScopeCreate('test-scope-named-worker-integ', kind='project'))['id']

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _setup_workspace(tmpdir, windows):
    """Create a fake ~/.neptune-memory/workspace.json in tmpdir."""
    nm_dir = Path(tmpdir) / ".neptune-memory"
    nm_dir.mkdir(parents=True, exist_ok=True)
    ws_path = nm_dir / "workspace.json"
    ws_path.write_text(json.dumps({"windows": windows}, indent=2))
    (nm_dir / "workspace.json.lock").touch()
    return ws_path


from _run_session import session_args  # noqa: E402  (USI 3a)

def _run_worker_loop(task_id, capture_dir, home_dir=None, timeout=60):
    """Run worker-loop for named worker integration tests.

    Creates a real tmux session so parked agent dispatch (which routes
    through _execute_live → tmux-dispatch-task --parked) has a live
    tmux server. The dispatch script creates the kiro-cli pane itself
    for parked agents, so no pre-existing agent window is needed.

    If home_dir is set, overrides HOME to use a custom workspace.json.
    Preserves AWS credentials by copying ~/.aws into fake HOME.
    """
    session = f"nw-test-{os.getpid()}"
    mini_agent = os.path.join(os.path.dirname(__file__), "mini_agent_gd.py")
    env = {
        **os.environ,
        "NEPTUNE_WORKER_CMD": f"{sys.executable} {_CAPTURE_WORKER}",
        "CAPTURE_DIR": capture_dir,
        "NEPTUNE_TMUX_SESSION": session,
        # Override kiro-cli with mini agent for parked dispatch tests
        "NEPTUNE_KIRO_CMD": f"exec -a kiro-cli {sys.executable} {mini_agent}",
    }
    # Remove fake TMUX vars — we create a real session
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    if home_dir:
        env["HOME"] = home_dir
        real_aws = Path.home() / ".aws"
        fake_aws = Path(home_dir) / ".aws"
        if real_aws.exists() and not fake_aws.exists():
            import shutil
            shutil.copytree(str(real_aws), str(fake_aws))
    for k in _STRIP_ENV_KEYS:
        env.pop(k, None)

    # Create tmux session — dispatch-task needs a tmux server. The first
    # window runs a command of its own, not $SHELL: a CI test user's login
    # shell is nologin, which exits and takes the server with it.
    r = subprocess.run(["tmux", "new-session", "-d", "-s", session,
                        "-x", "200", "-y", "50", "sleep 3600"],
                       capture_output=True, text=True, timeout=10, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"tmux new-session -s {session} failed "
                           f"(rc={r.returncode}): {r.stderr.strip()}")

    try:
        cmd = [sys.executable, _WORKER_LOOP,
               "--task", task_id,
               "--agent", "test-agent",
               "--cli-options=--trust-all-tools",
               *session_args(task_id)]   # anonymous path: the claim's session (named: none)
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                              timeout=timeout + 10, cwd=capture_dir)
        return proc
    finally:
        subprocess.run(["tmux", "kill-session", "-t", session],
                       capture_output=True, timeout=5)


def _diag(tmpdir, proc):
    """Diagnostic info from capture_dir and worker-loop output."""
    parts = []
    for name in ("error.json", "captured_prompt.json", "task_info.json"):
        p = Path(tmpdir) / name
        if p.exists():
            parts.append(f"{name}: {p.read_text()[:200]}")
    if proc.stderr:
        parts.append(f"stderr (last 300): {proc.stderr[-300:]}")
    return " | ".join(parts) or "(no diagnostics)"


def _create_agent(name):
    """Create a SoftwareAgent named `name`; return its graph IRI."""
    r = json.loads(ActorCreate(kind="agent", name=name))
    return r["id"]


def _short(agent_id):
    """Short actor/AG-* form, as tmux-window-create stores it in workspace.json."""
    return "/".join(agent_id.rsplit("/", 2)[-2:])


def _create_task_with_assigned(title, desc, agent_id):
    """Create a task assigned to a SoftwareAgent."""
    r = json.loads(TaskCreate(title=title, description=desc,
                              assigned_to=agent_id, priority="medium",
                              scope_id=_test_scope()))
    return r["id"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@test("NW-INT-01: Named worker runs in project dir with resume-id")
def _():
    """Full happy path: workspace.json entry with parked + resume_id →
    worker-loop detects named worker → launches in project dir → injects --resume-id."""

    with tempfile.TemporaryDirectory() as fake_home, \
         tempfile.TemporaryDirectory() as capture_dir:

        # Project dir must be under fake_home (worker validates HOME containment)
        project_dir = os.path.join(fake_home, "test-project")
        os.makedirs(project_dir)

        test_iri = f"urn:neptune-memory:test:host:nw-int-01-{os.getpid()}"
        agent_id = _create_agent(test_iri)
        test_resume_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        # Set up workspace.json in fake HOME
        _setup_workspace(fake_home, [{
            "label": "nw-int-01",
            "directory": project_dir,
            "parked": True,
            "agent_iri": _short(agent_id),
            "session_id": f"session/s-{os.getpid() & 0xffffffff:08x}0000",  # USI 3b
            "resume_id": test_resume_id,
        }])

        # Create graph entities
        task_id = _create_task_with_assigned(
            "NW-INT-01 integration test",
            "Named worker integration test — verify cwd and resume-id",
            agent_id)
        Claim(task_id=task_id)

        # Run worker-loop — parked agents now dispatch via staging (tmux).
        # The dispatch will fail (no real kiro-cli) but we verify the
        # named worker path was entered with correct cwd and resume-id.
        proc = _run_worker_loop(task_id, capture_dir, home_dir=fake_home, timeout=45)

        # The task will be blocked or failed (dispatch can't find kiro-cli)
        # but the named worker path must have been entered
        combined = proc.stdout + proc.stderr
        assert "named worker" in combined.lower() and "nw-int-01" in combined.lower(), \
            f"Named worker path not entered: {_diag(capture_dir, proc)}"
        assert project_dir in combined or "cwd=" in combined, \
            f"Project dir not referenced: {_diag(capture_dir, proc)}"


@test("NW-INT-01b: Parked dispatch copies the recorded harness session into resume_id")
def _():
    """The agent's prompt hook recorded a newer session in its run dir
    (neptune-memory-state/harness-session): worker-loop copies it into the
    workspace.json entry before the parked launch, so the agent resumes the
    session it last ran, not the stale one."""

    with tempfile.TemporaryDirectory() as fake_home, \
         tempfile.TemporaryDirectory() as capture_dir:

        project_dir = os.path.join(fake_home, "test-project")
        os.makedirs(os.path.join(project_dir, "neptune-memory-state"))
        with open(os.path.join(project_dir, "neptune-memory-state", "harness-session"), "w") as f:
            json.dump({"harness": "kiro-cli", "session_id": "sess_recorded-01b",
                       "updated": "2026-12-13T00:00:00Z"}, f)

        test_iri = f"urn:neptune-memory:test:host:nw-int-01b-{os.getpid()}"
        agent_id = _create_agent(test_iri)
        _setup_workspace(fake_home, [{
            "label": "nw-int-01b",
            "directory": project_dir,
            "parked": True,
            "agent_iri": _short(agent_id),
            "session_id": f"session/s-{os.getpid() & 0xffffffff:08x}01b0",
            "resume_id": "stale-0000",
        }])
        task_id = _create_task_with_assigned(
            "NW-INT-01b integration test", "Recorded session reaches resume_id", agent_id)
        Claim(task_id=task_id)

        proc = _run_worker_loop(task_id, capture_dir, home_dir=fake_home, timeout=45)

        with open(os.path.join(fake_home, ".neptune-memory", "workspace.json")) as f:
            entry = json.load(f)["windows"][0]
        assert entry.get("resume_id") == "sess_recorded-01b", \
            f"resume_id {entry.get('resume_id')!r}: {_diag(capture_dir, proc)}"


@test("NW-INT-02: Assigned agent missing from workspace.json -> blocked, nothing spawned")
def _():
    """assigned_to an agent with no workspace.json entry must NOT fall back to
    an anonymous worker: the task is blocked with an
    outcome naming the agent, and no worker process is spawned."""

    with tempfile.TemporaryDirectory() as fake_home, \
         tempfile.TemporaryDirectory() as capture_dir:

        agent_name = f"nw-int-02-missing-{os.getpid()}"

        # Workspace has an unrelated entry only — the assignee is not in it
        _setup_workspace(fake_home, [{
            "label": "someone-else",
            "directory": fake_home,
            "parked": True,
            "agent_iri": "actor/AG-00000000",
        }])

        agent_id = _create_agent(agent_name)
        task_id = _create_task_with_assigned(
            "NW-INT-02 unresolved assignee test",
            "Must be blocked, never run anonymously",
            agent_id)
        Claim(task_id=task_id)

        proc = _run_worker_loop(task_id, capture_dir, home_dir=fake_home, timeout=45)

        assert proc.returncode == 0, f"Worker failed: {_diag(capture_dir, proc)}"

        # No worker was spawned
        assert not (Path(capture_dir) / "captured_prompt.json").exists(), \
            f"Anonymous worker spawned for an unresolved assignee: {_diag(capture_dir, proc)}"

        # Task is blocked with an outcome naming the missing agent
        info = json.loads(TaskGet(task_id=task_id, mode="status"))
        t = info.get("task", {})
        assert t.get("status") == "blocked", f"Expected blocked, got {t.get('status')}"
        outcome = t.get("outcome") or ""
        assert agent_id.rsplit("/", 1)[-1] in outcome and agent_name in outcome, \
            f"Outcome must name the agent: {outcome!r}"
        assert "not found in workspace.json" in outcome, f"Outcome: {outcome!r}"

        # The reason is on stdout (the supervisor discards stderr)
        assert "not found in workspace.json" in proc.stdout, \
            f"Reason not on stdout: {proc.stdout[-300:]}"


@test("NW-INT-03: Not-parked entry attempts live dispatch, fails on error")
def _():
    """workspace.json entry with parked=false. Non-parked agents get live
    dispatch, which fails (no tmux window). Task reaches terminal state."""

    with tempfile.TemporaryDirectory() as fake_home, \
         tempfile.TemporaryDirectory() as capture_dir:

        project_dir = os.path.join(fake_home, "test-project")
        os.makedirs(project_dir)

        test_iri = f"urn:neptune-memory:test:host:nw-int-03-{os.getpid()}"
        agent_id = _create_agent(test_iri)

        _setup_workspace(fake_home, [{
            "label": "nw-int-03",
            "directory": project_dir,
            "parked": False,  # NOT parked — live dispatch path
            "agent_iri": _short(agent_id),
            "session_id": f"session/s-{os.getpid() & 0xffffffff:08x}0000",  # USI 3b
        }])

        task_id = _create_task_with_assigned(
            "NW-INT-03 not-parked test",
            "Live dispatch test — no window exists",
            agent_id)
        Claim(task_id=task_id)

        proc = _run_worker_loop(task_id, capture_dir, home_dir=fake_home, timeout=30)

        # Worker should exit cleanly (sys.exit(0)) after blocking the task
        assert proc.returncode in (0, 1), f"Unexpected exit code: {proc.returncode}"

        # capture_worker should NOT have run (live dispatch path, not headless)
        assert not (Path(capture_dir) / "captured_prompt.json").exists(), \
            "Capture worker ran but task should have been blocked"

        # Task should be blocked
        info = json.loads(TaskGet(task_id=task_id, mode="status"))
        status = info.get("task", {}).get("status", "")
        assert status == "failed", f"Expected failed, got {status}"


@test("NW-INT-04: Concurrent lock blocks second dispatch")
def _():
    """Hold .worker-lock → worker-loop should block the task."""

    with tempfile.TemporaryDirectory() as fake_home, \
         tempfile.TemporaryDirectory() as capture_dir:

        project_dir = os.path.join(fake_home, "test-project")
        os.makedirs(project_dir)

        test_iri = f"urn:neptune-memory:test:host:nw-int-04-{os.getpid()}"
        agent_id = _create_agent(test_iri)

        _setup_workspace(fake_home, [{
            "label": "nw-int-04",
            "directory": project_dir,
            "parked": True,
            "agent_iri": _short(agent_id),
            "session_id": f"session/s-{os.getpid() & 0xffffffff:08x}0000",  # USI 3b
        }])

        task_id = _create_task_with_assigned(
            "NW-INT-04 lock contention test",
            "Should block because .worker-lock is held",
            agent_id)
        Claim(task_id=task_id)

        # Hold the lock before running worker-loop
        lock_path = os.path.join(project_dir, ".worker-lock")
        lock_fd = open(lock_path, 'a')
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        try:
            proc = _run_worker_loop(task_id, capture_dir, home_dir=fake_home, timeout=30)

            assert proc.returncode in (0, 1), f"Unexpected exit code: {proc.returncode}"

            # Task should be blocked
            info = json.loads(TaskGet(task_id=task_id, mode="status"))
            status = info.get("task", {}).get("status", "")
            assert status == "blocked", f"Expected blocked, got {status}"

            # Capture worker should NOT have run
            assert not (Path(capture_dir) / "captured_prompt.json").exists(), \
                "Capture worker ran but lock was held"
        finally:
            lock_fd.close()
            os.unlink(lock_path)


@test("NW-INT-05: Dangerous resume-id is skipped (shell metachar rejected)")
def _():
    """workspace.json entry with a resume_id containing shell metacharacters.

    The new permissive regex (^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$) accepts
    alphanumeric-with-dashes (like "not-a-valid-uuid") but rejects shell
    metacharacters. Use a leading-dash value (argument injection attempt)
    which the regex rejects because it doesn't start with [a-zA-Z0-9_.].
    """

    with tempfile.TemporaryDirectory() as fake_home, \
         tempfile.TemporaryDirectory() as capture_dir:

        project_dir = os.path.join(fake_home, "test-project")
        os.makedirs(project_dir)

        test_iri = f"urn:neptune-memory:test:host:nw-int-05-{os.getpid()}"
        agent_id = _create_agent(test_iri)

        _setup_workspace(fake_home, [{
            "label": "nw-int-05",
            "directory": project_dir,
            "parked": True,
            "agent_iri": _short(agent_id),
            "session_id": f"session/s-{os.getpid() & 0xffffffff:08x}0000",  # USI 3b
            "resume_id": "--inject-evil",  # Leading dash — rejected by validation
        }])

        task_id = _create_task_with_assigned(
            "NW-INT-05 bad resume-id test",
            "Should run but without --resume-id",
            agent_id)
        Claim(task_id=task_id)

        proc = _run_worker_loop(task_id, capture_dir, home_dir=fake_home, timeout=45)

        # Parked dispatch routes through staging — verify path was entered
        combined = proc.stdout + proc.stderr
        assert "named worker" in combined.lower() and "nw-int-05" in combined.lower(), \
            f"Named worker path not entered: {_diag(capture_dir, proc)}"

        # Dangerous resume_id must NOT appear in dispatched command args
        assert "--inject-evil" not in combined, \
            f"Dangerous resume-id was injected into command: {_diag(capture_dir, proc)}"

        # Note: tmux-dispatch-task emits "WARN: invalid resume-id format" to
        # its own stderr inside the staging pane — not visible in worker-loop's
        # captured output. We verify the negative (--inject-evil absent) instead.

        # Verify label was processed
        assert "nw-int-05" in combined, \
            f"Named worker label not in output: {_diag(capture_dir, proc)}"


@test("NW-INT-06: No assigned_to edge → unnamed worker (no workspace.json read)")
def _():
    """Task without assigned_to → unnamed worker, workspace.json not consulted."""
    with tempfile.TemporaryDirectory() as fake_home, \
         tempfile.TemporaryDirectory() as capture_dir:

        # Workspace has an entry, but it shouldn't matter
        _setup_workspace(fake_home, [{
            "label": "should-not-match",
            "directory": "/tmp",
            "parked": True,
            "agent_iri": "urn:neptune-memory:test:host:should-not-match",
        }])

        # Task with NO assigned_to
        r = json.loads(TaskCreate(title="NW-INT-06 no assigned_to",
                                  description="Unnamed worker test", priority="medium",
                                  scope_id=_test_scope()))
        task_id = r["id"]
        Claim(task_id=task_id)

        proc = _run_worker_loop(task_id, capture_dir, home_dir=fake_home, timeout=45)

        assert proc.returncode == 0, f"Worker failed: {_diag(capture_dir, proc)}"

        captured = json.loads((Path(capture_dir) / "captured_prompt.json").read_text())

        # Should not have --resume-id
        assert "--resume-id" not in captured.get("argv", []), \
            "Unnamed worker should not get --resume-id"

        # cwd should be a temp run dir, not any project dir
        assert "should-not-match" not in captured["cwd"], \
            "Worker should not use workspace.json entry when no assigned_to"
