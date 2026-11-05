#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Subprocess integration tests for userPromptSubmit hook.

These tests run the actual hook as a subprocess (the way kiro-cli does),
pipe JSON to stdin, and verify stdout, stderr, audit log, and state files.

Requires a running test container (reads port from .ci-port).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SELF_DIR)
HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")

# Container setup — prefer env var (Fargate sets this), fall back to .ci-port (local dev)
ENDPOINT = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not ENDPOINT:
    PORT_FILE = os.path.join(PROJECT_DIR, ".ci-port")
    if os.path.isfile(PORT_FILE):
        PORT = open(PORT_FILE).read().strip()
        ENDPOINT = f"http://localhost:{PORT}"
if not ENDPOINT:
    print("SKIP: no NEPTUNE_ANALYTICS_ENDPOINT_URL and no .ci-port file")
    sys.exit(0)


REAL_HOME = os.path.expanduser("~")

# Ensure neptune_memory is importable for fixture creation
sys.path.insert(0, PROJECT_DIR)
sys.path.insert(0, SELF_DIR)


def _make_test_home():
    """Create an isolated temp HOME for hook subprocess tests.

    Does NOT symlink ~/.aws — instead, _make_env passes AWS credentials
    via environment variables to avoid credential exposure in temp dirs.
    """
    return tempfile.mkdtemp(prefix="steer-test-home-")


from _run_session import launcher_session  # noqa: E402  (USI 4b)
def _make_env(cwd, home):
    """Build env for hook subprocess. USI 4b: the session comes from the
    launcher's file in ``cwd`` (written here once), never the test process."""
    launcher_session(cwd)
    env = os.environ.copy()
    env["NEPTUNE_GRAPH_ID"] = "local"
    env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = ENDPOINT
    env["NEPTUNE_MEMORY_S3_BUCKET"] = "neptune-memory-local"
    env["NEPTUNE_MEMORY_AGENT"] = "test-hook"
    env["NEPTUNE_MEMORY_MCA_FILE_DROP"] = "1"  # the MCA file-drop tests need it
    env["HOME"] = home
    env["AWS_DEFAULT_REGION"] = "us-east-1"
    # Remove scope override — _run_hook writes the run dir's scope-id file
    env.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    # Remove AWS profile — use credentials from env or default chain
    env.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)
    # Not a worker run, not this agent's tmux turn (bell owner)
    for key in ("NEPTUNE_TASK_ID", "TMUX", "TMUX_PANE", "NEPTUNE_MEMORY_BELL"):
        env.pop(key, None)
    # Preserve AWS credential env vars from the parent process
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    # Point AWS config at real HOME's .aws if cred env vars aren't set
    if "AWS_ACCESS_KEY_ID" not in env:
        real_creds = os.path.join(REAL_HOME, ".aws", "credentials")
        real_config = os.path.join(REAL_HOME, ".aws", "config")
        if os.path.isfile(real_creds):
            env["AWS_SHARED_CREDENTIALS_FILE"] = real_creds
        if os.path.isfile(real_config):
            env["AWS_CONFIG_FILE"] = real_config
    return env


def _run_hook(prompt, cwd, scope_id=None, home=None):
    """Run the hook subprocess and return (stdout, stderr, returncode).

    If scope_id is given, writes it to the run dir's
    neptune-memory-state/scope-id (the hooks' per-agent scope source).
    """
    if home is None:
        home = _make_test_home()

    if scope_id:
        from _run_state import write_scope_id
        write_scope_id(cwd, scope_id if "/" in scope_id else f"scope/{scope_id}")

    env = _make_env(cwd, home)

    hook_input = json.dumps({
        "hook_event_name": "userPromptSubmit",
        "cwd": cwd,
        "prompt": prompt,
    })

    result = subprocess.run(
        [sys.executable, HOOK],
        input=hook_input,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    return result.stdout, result.stderr, result.returncode


def _enable_mca(home):
    """Opt in to MCA via the temp HOME's config.yaml (default is off)."""
    d = os.path.join(home, ".neptune-memory")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "config.yaml"), "w") as f:
        f.write("mca:\n  enabled: true\n")


def _audit_file_for(home):
    """Return the audit file path for a given HOME."""
    return os.path.join(home, ".local", "share", "neptune-memory", "steering-audit.jsonl")


def _read_audit(home):
    """Read all entries from the audit log."""
    path = _audit_file_for(home)
    if not os.path.isfile(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def _parse_result(result):
    """Parse server function result (may be string or MCP TextContent)."""
    text = result[0].text if hasattr(result[0], 'text') else result
    return json.loads(text)


def _create_steering_rule(scope_id, trigger, action):
    """Create a steering rule in the test container via the MCP server."""
    os.environ["NEPTUNE_GRAPH_ID"] = "local"
    os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = ENDPOINT
    os.environ["NEPTUNE_MEMORY_S3_BUCKET"] = "neptune-memory-local"
    os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
    from neptune_memory.server import SteeringRuleCreate
    result = SteeringRuleCreate(
        trigger=trigger,
        action=action,
        scope_id=scope_id,
        validate=False,
    )
    return result


def _create_scope(name):
    """Create a scope in the test container."""
    from neptune_memory.server import ScopeCreate
    result = ScopeCreate(name=name, kind="project", validate=False)
    parsed = _parse_result(result)
    # Return the short ID (S-xxx) not the full IRI
    full_id = parsed["id"]
    return full_id.rsplit("/", 1)[-1] if "/" in full_id else full_id


def _create_constraint(scope_id, text):
    """Create a constraint in the test container."""
    from neptune_memory.server import DecisionRecord, ConstraintAdd
    dec = DecisionRecord(
        question="Test constraint source?",
        answer="Yes",
        human_statement="This is needed for testing constraint injection",
        scope_id=scope_id,
        validate=False,
    )
    dec_id = _parse_result(dec)["id"]
    result = ConstraintAdd(
        text=text,
        source_decision=dec_id,
        scope_id=scope_id,
        validate=False,
    )
    return result


# ── Setup: create scope and steering rule ──
def main():
    global scope_id, passed, failed

        # Mock S3 upload — local container has no S3 bucket
    import unittest.mock as _um
    _s3_patch = _um.patch(
        "neptune_memory.graph._upload_resource_to_s3",
        return_value="s3://mock-bucket/mock-key"
    )
    _s3_patch.start()

    print("Setting up test fixtures...")
    scope_id = _create_scope(f"hook-subprocess-test-{int(time.time())}")
    _create_steering_rule(scope_id, "deploy the service to production", "Check the deployment checklist before proceeding.")
    _create_constraint(scope_id, "All deployments MUST pass smoke tests before promotion.")
    print(f"  Scope: {scope_id}")
    print()

    passed = 0
    failed = 0


    def _test(name, fn):
        global passed, failed
        try:
            fn()
            print(f"  ✓ {name}")
            passed += 1
        except Exception as exc:
            print(f"  ✗ {name}: {exc}")
            failed += 1


    # ── Test 1: Hook subprocess fires steering rules ──

    def test_hook_subprocess_fires_steering():
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                stdout, stderr, rc = _run_hook(
                    "deploy the service to production now",
                    cwd, scope_id=scope_id, home=home,
                )

                assert rc == 0, f"Hook exited with {rc}: {stderr}"
                assert "steering" in stdout.lower() or "deploy" in stdout.lower(), \
                    f"No steering output in stdout: {stdout[:200]}"
                assert "steering fired" in stderr.lower(), \
                    f"Expected 'steering fired' in stderr: {stderr[:200]}"
        finally:
            shutil.rmtree(home, ignore_errors=True)


    _test("Hook subprocess fires steering rules", test_hook_subprocess_fires_steering)


    # ── Test 2: Hook subprocess produces audit log ──

    def test_hook_subprocess_audit_log():
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                _run_hook(
                    "deploy the service to production now",
                    cwd, scope_id=scope_id, home=home,
                )

                entries = _read_audit(home)
                assert len(entries) >= 1, "Audit log is empty"

                entry = entries[-1]
                assert "ts" in entry, "Audit entry missing ts"
                assert "turn" in entry, "Audit entry missing turn"
                assert "event" in entry, "Audit entry missing event"
                assert entry["event"] in ("match", "miss", "error"), f"Unknown event: {entry['event']}"

                if entry["event"] == "match":
                    assert "rules" in entry, "Match event missing rules"
                    assert "elapsed_ms" in entry, "Match event missing elapsed_ms"
                    assert "candidates" in entry, "Match event missing candidates"
                    assert "cooldown_skips" in entry, "Match event missing cooldown_skips"
                    assert "fired" in entry, "Match event missing fired"
                    assert isinstance(entry["rules"], list), "rules should be a list"
                    if entry["rules"]:
                        rule = entry["rules"][0]
                        assert "id" in rule, "Rule missing id"
                        assert "score" in rule, "Rule missing score"
        finally:
            shutil.rmtree(home, ignore_errors=True)


    _test("Hook subprocess produces audit log with correct fields", test_hook_subprocess_audit_log)


    # ── Test 3: Audit log records miss events ──

    def test_hook_audit_miss():
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                _run_hook(
                    "what is the airspeed velocity of an unladen swallow",
                    cwd, scope_id=scope_id, home=home,
                )

                entries = _read_audit(home)
                assert len(entries) >= 1, "Audit log empty for miss"
                entry = entries[-1]
                assert entry["event"] == "miss", f"Expected miss event, got {entry['event']}"
        finally:
            shutil.rmtree(home, ignore_errors=True)


    _test("Audit log records miss events", test_hook_audit_miss)


    # ── Test 4: Constraint dedup — first turn injects, second suppresses ──

    def test_constraint_dedup():
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                # Turn 1: should inject constraints
                stdout1, _, _ = _run_hook(
                    "what tasks are pending",
                    cwd, scope_id=scope_id, home=home,
                )

                # Turn 2: same constraints, same hash — should be suppressed by cooldown
                stdout2, _, _ = _run_hook(
                    "list the open issues",
                    cwd, scope_id=scope_id, home=home,
                )

                assert "CN-" in stdout1, \
                    f"Turn 1 should inject constraints: {stdout1[:200]}"
                assert "CN-" not in stdout2, \
                    f"Turn 2 should suppress constraints (cooldown): {stdout2[:200]}"

                # Verify state file
                state_file = os.path.join(cwd, "neptune-memory-state", "test-hook", "steering-state.json")
                assert os.path.isfile(state_file), "State file not created"
                with open(state_file) as f:
                    state = json.load(f)
                assert state["turn"] == 2, f"Expected turn 2, got {state['turn']}"
                assert "constraints_turn" in state, "State missing constraints_turn"
                assert "constraints_hash" in state, "State missing constraints_hash"
                assert state["constraints_turn"] == 1, \
                    f"Constraints should have been injected on turn 1, got {state['constraints_turn']}"
        finally:
            shutil.rmtree(home, ignore_errors=True)


    _test("Constraint dedup: first turn injects, second suppresses", test_constraint_dedup)


    # ── Test 5: State file persists across turns ──

    def test_state_persistence():
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                for i in range(3):
                    _run_hook(f"turn {i}", cwd, scope_id=scope_id, home=home)

                state_file = os.path.join(cwd, "neptune-memory-state", "test-hook", "steering-state.json")
                with open(state_file) as f:
                    state = json.load(f)

                assert state["turn"] == 3, f"Expected turn 3, got {state['turn']}"
                assert "last_fired" in state, "State missing last_fired"
        finally:
            shutil.rmtree(home, ignore_errors=True)


    _test("State file persists across turns", test_state_persistence)


    # ── Test 6: Steering error path — bad endpoint ──

    def test_steering_error_path():
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                env = _make_env(cwd, home)
                env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = "http://localhost:1"

                # Give the run dir a scope (the hooks' per-agent source)
                from _run_state import write_scope_id
                write_scope_id(cwd, scope_id if "/" in scope_id else f"scope/{scope_id}")

                hook_input = json.dumps({
                    "hook_event_name": "userPromptSubmit",
                    "cwd": cwd,
                    "prompt": "deploy the service",
                })

                result = subprocess.run(
                    [sys.executable, HOOK],
                    input=hook_input,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )

                assert result.returncode == 0, f"Hook crashed on bad endpoint: rc={result.returncode}"

                entries = _read_audit(home)
                assert entries, \
                    f"Expected at least one audit entry on bad endpoint, got none"
                entry = entries[-1]
                # match_steering catches graph errors internally,
                # so the audit may show "miss" (graceful) or "error"
                assert entry["event"] in ("error", "miss"), \
                    f"Expected error or miss event, got {entry['event']}"
                # A bad endpoint must still surface the failure
                if entry["event"] == "miss":
                    assert "steering_error" in entry or "mca_error" in entry, \
                        f"miss on bad endpoint should carry an error field: {entry}"
        finally:
            shutil.rmtree(home, ignore_errors=True)


    _test("Steering error path: bad endpoint doesn't crash hook", test_steering_error_path)


    # ── Test 7: No graph ID — steering section skipped entirely ──

    def test_no_graph_id_skips_steering():
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                env = _make_env(cwd, home)
                del env["NEPTUNE_GRAPH_ID"]
                env.pop("NEPTUNE_ANALYTICS_ENDPOINT_URL", None)

                hook_input = json.dumps({
                    "hook_event_name": "userPromptSubmit",
                    "cwd": cwd,
                    "prompt": "deploy the service",
                })

                result = subprocess.run(
                    [sys.executable, HOOK],
                    input=hook_input,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )

                assert result.returncode == 0, f"Hook crashed without graph ID"
                assert "steering" not in result.stdout.lower(), \
                    "Steering should not fire without NEPTUNE_GRAPH_ID"

                entries = _read_audit(home)
                assert len(entries) == 0, \
                    "Audit log should be empty when graph ID is missing"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("No graph ID: steering skipped, no audit log", test_no_graph_id_skips_steering)

    # ── Test 8: MCA file-drop injection ──

    def test_mca_file_drop_injection():
        home = _make_test_home()
        _enable_mca(home)  # MCA is off by default
        try:
            with tempfile.TemporaryDirectory() as cwd:
                # Write MCA injection file
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                mca_file = os.path.join(agent_dir, "mca-injection.md")
                with open(mca_file, "w") as f:
                    f.write("Re-read design docs at /path/to/design.md\n"
                            "Check constraint CN-0000c0de before modifying IA")

                stdout, stderr, rc = _run_hook(
                    "continue working on the implementation",
                    cwd, scope_id=scope_id, home=home,
                )

                assert rc == 0, f"Hook crashed: rc={rc}"
                assert "MCA-file:" in stdout, f"MCA injection not in stdout: {stdout[:300]}"
                assert "Re-read design docs" in stdout, f"MCA content not injected: {stdout[:300]}"
                assert "CN-0000c0de" in stdout, f"MCA content missing constraint ref: {stdout[:300]}"
                assert "STEERING" in stdout, "MCA should appear inside STEERING block"

                # File should be renamed to .injected
                assert not os.path.isfile(mca_file), "mca-injection.md should be renamed"
                assert os.path.isfile(mca_file + ".injected"), "mca-injection.md.injected should exist"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA file-drop injection: file content injected and renamed", test_mca_file_drop_injection)

    def test_mca_file_drop_not_injected_when_disabled():
        """MCA off (no config.yaml) → the start hook's MCA path does not run:
        a dropped reflection stays put and is not injected."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                drop = os.path.join(agent_dir, "mca-injection.md")
                with open(drop, "w") as f:
                    f.write("DISABLED-MCA-SENTINEL reflection")
                out, err, rc = _run_hook("anything", cwd, scope_id=scope_id, home=home)
                assert rc == 0, err[:300]
                assert "DISABLED-MCA-SENTINEL" not in out, out[:500]
                assert os.path.exists(drop), "file consumed while MCA disabled"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA disabled: start hook does not inject a dropped reflection",
          test_mca_file_drop_not_injected_when_disabled)

    # ── Test 9: MCA file-drop — no re-injection after rename ──

    def test_mca_file_drop_no_reinjection():
        home = _make_test_home()
        _enable_mca(home)  # MCA is off by default
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                mca_file = os.path.join(agent_dir, "mca-injection.md")
                with open(mca_file, "w") as f:
                    f.write("One-shot reflection content")

                # Turn 1: should inject
                stdout1, _, _ = _run_hook("turn 1", cwd, scope_id=scope_id, home=home)
                assert "MCA-file:" in stdout1, "Turn 1 should inject MCA content"

                # Turn 2: file was renamed, should NOT inject
                stdout2, _, _ = _run_hook("turn 2", cwd, scope_id=scope_id, home=home)
                assert "MCA-file:" not in stdout2, "Turn 2 should not re-inject MCA content"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA file-drop: no re-injection after file renamed", test_mca_file_drop_no_reinjection)

    # ── Test 10: MCA file-drop — empty file ignored ──

    def test_mca_file_drop_empty():
        home = _make_test_home()
        _enable_mca(home)  # MCA is off by default
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                mca_file = os.path.join(agent_dir, "mca-injection.md")
                with open(mca_file, "w") as f:
                    f.write("   \n  \n  ")  # whitespace only

                stdout, _, rc = _run_hook("turn 1", cwd, scope_id=scope_id, home=home)
                assert rc == 0, f"Hook crashed on empty MCA file"
                assert "MCA-file:" not in stdout, "Empty MCA file should not produce injection"
                # File should still be renamed
                assert os.path.isfile(mca_file + ".injected"), \
                    "Empty MCA file should still be renamed"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA file-drop: empty/whitespace file ignored", test_mca_file_drop_empty)

    # ── Test 11: MCA file-drop — symlink rejected ──

    def test_mca_file_drop_symlink_rejected():
        home = _make_test_home()
        _enable_mca(home)  # MCA is off by default
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                mca_file = os.path.join(agent_dir, "mca-injection.md")
                # Create a symlink to /etc/passwd (should be rejected)
                target = os.path.join(agent_dir, "legit-file.md")
                with open(target, "w") as f:
                    f.write("should not be injected via symlink")
                os.symlink(target, mca_file)

                stdout, _, rc = _run_hook("turn 1", cwd, scope_id=scope_id, home=home)
                assert rc == 0, "Hook should not crash on symlink"
                assert "MCA-file:" not in stdout, "Symlink MCA file should be rejected"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA file-drop: symlink rejected", test_mca_file_drop_symlink_rejected)

    # ── Test 12: MCA task-based injection — pending task poll ──

    def _as_critic_run(task_iri):
        """Bind this test process's session to the task, as the worker's
        session is bound in production, so the Resources it then creates
        carry the provenance the injection gate requires."""
        import neptune_memory.graph as _g
        sid = _g._get_session_id()
        assert sid, "test process has no session"
        # Same call and id form the worker uses (graph._get_session_id path).
        assert _g._link_session_to_task(sid, _g._resolve_id(task_iri)), \
            "session->task link failed"

    def test_mca_task_poll():
        """Simulate the two-hook flow: create a task + Resource,
        write task ID to state, run the start hook, verify injection."""
        from neptune_memory.server import ResourceCreate, TaskCreate
        home = _make_test_home()
        _enable_mca(home)  # MCA is off by default
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)

                # The critic task, and this session bound to it as its run
                task_result = json.loads(TaskCreate(
                    title="MCA: reflection test task",
                    scope_id=scope_id))
                task_id = task_result.get("id", "")
                assert task_id, f"TaskCreate failed: {task_result}"
                short_task_id = task_id.rsplit("/", 1)[-1]
                _as_critic_run(task_id)

                # Create a Resource tagged mca-injection (by that run)
                res_result = json.loads(ResourceCreate(
                    title="Test MCA reflection",
                    content_body="You are anchoring on your initial hypothesis. "
                                "Consider the alternative: the crash is in the "
                                "DurabilitySystem reconnection lifecycle.",
                    tags=["mca-injection"],
                    scope_id=scope_id))
                resource_id = res_result.get("id", "").rsplit("/", 1)[-1]
                assert resource_id.startswith("R-"), f"Bad resource ID: {resource_id}"

                # Claim and complete the task with resource ID as outcome
                from neptune_memory.server import Claim, TaskUpdate as TU
                Claim(task_id=short_task_id)
                TU(task_id=short_task_id, status="done",
                   outcome=resource_id)

                # Write state file with pending task (keyed by procedure ID)
                mca_state = {
                    "mca_pending": {
                        "PR-test": {
                            "task_id": short_task_id,
                            "submitted_at": "2026-01-01T00:00:00Z",
                        }
                    },
                    "mca_injected": [],
                }
                state_file = os.path.join(agent_dir, "mca-state.json")
                with open(state_file, "w") as f:
                    json.dump(mca_state, f)

                # Run the start hook — should poll the task and inject
                stdout, stderr, rc = _run_hook(
                    "continue working",
                    cwd, scope_id=scope_id, home=home,
                )

                assert rc == 0, f"Hook crashed: rc={rc}, stderr={stderr[:200]}"
                assert resource_id in stdout, \
                    f"Resource ID not in injection: {stdout[:300]}"
                assert "MCA reflection" in stdout, \
                    f"Reflection title not injected: {stdout[:300]}"

                # Verify state was updated — pending cleared, injected recorded
                with open(state_file) as f:
                    updated_state = json.load(f)
                pending = updated_state.get("mca_pending", {})
                assert "PR-test" not in pending, \
                    f"PR-test should be cleared from mca_pending: {updated_state}"
                assert resource_id in updated_state.get("mca_injected", []), \
                    f"Resource not in mca_injected: {updated_state}"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA task-based injection: poll done task, inject Resource content",
          test_mca_task_poll)

    def test_mca_task_poll_drops_reflection_from_another_run():
        """A correctly tagged Resource NOT created by a session of the cited
        task is not injected (contrib-r22 security M1, real graph)."""
        from neptune_memory.server import ResourceCreate, TaskCreate, Claim
        from neptune_memory.server import TaskUpdate as TU
        home = _make_test_home()
        _enable_mca(home)
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                rid = json.loads(ResourceCreate(
                    title="Foreign MCA reflection", content_body="Injected text.",
                    tags=["mca-injection"], scope_id=scope_id))["id"].rsplit("/", 1)[-1]
                tid = json.loads(TaskCreate(
                    title="MCA: foreign-citation task", scope_id=scope_id))["id"].rsplit("/", 1)[-1]
                Claim(task_id=tid)
                TU(task_id=tid, status="done", outcome=rid)  # cites it, never ran it
                with open(os.path.join(agent_dir, "mca-state.json"), "w") as f:
                    json.dump({"mca_pending": {"PR-foreign": {
                        "task_id": tid, "submitted_at": "2026-01-01T00:00:00Z"}},
                        "mca_injected": []}, f)
                stdout, stderr, rc = _run_hook("continue", cwd, scope_id=scope_id, home=home)
                assert rc == 0, stderr[:300]
                assert rid not in stdout, f"foreign reflection injected: {stdout[:400]}"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA injection: reflection from another run is dropped",
          test_mca_task_poll_drops_reflection_from_another_run)

    def _install_mca_proc(home):
        """Install the shipped MCA procedure file where bin/setup puts it."""
        from neptune_memory.global_procedures import (
            install_global_procedures, MCA_GROUP, MCA_PROCEDURE_FILES, procedure_id)
        root = os.path.join(home, ".neptune-memory", "procedures")
        res = install_global_procedures(PROJECT_DIR, root=root)
        assert all(not a.startswith("error") for _, a in res), res
        return procedure_id(MCA_PROCEDURE_FILES[0]), os.path.join(
            root, MCA_GROUP, MCA_PROCEDURE_FILES[0])

    def _prestage(agent_dir, n=2):
        """Stage n prior episodes; the stop hook stages the 3rd (MIN_EPISODES)."""
        from neptune_memory.mca import stage_episode
        for i in range(n):
            stage_episode(os.path.join(agent_dir, "mca-recent"),
                          f"E-prior{i:03d}", f"prior prompt {i}",
                          f"prior response {i}", scope_id)

    # ── Test 13: MCA producer — stop hook submits task ──

    def test_mca_producer():
        """Stop hook reads the MCA procedure file, submits tasks,
        records in keyed mca_pending state with wall-clock timestamp."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)

                # The MCA procedure file, installed as bin/setup does
                proc_id, proc_path = _install_mca_proc(home)

                # Write saved prompt (stop hook reads it)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "fix the caching bug"}, f)

                # Empty MCA state (no pending, no cooldowns)
                mca_state_file = os.path.join(agent_dir, "mca-state.json")
                with open(mca_state_file, "w") as f:
                    json.dump({}, f)

                # MCA is off by default (unpublished default) — opt in.
                _enable_mca(home)
                _prestage(agent_dir)

                stop_hook = os.path.join(PROJECT_DIR, "hooks", "stop")
                stop_input = json.dumps({
                    "hook_event_name": "stop",
                    "cwd": cwd,
                    "assistant_response": "I fixed the bug in the caching layer.",
                })

                stop_env = _make_env(cwd, home)
                # No NEPTUNE_MEMORY_AGENT_IRI: submission must not need it
                # (design §9.4 — it was empty in every observed hook run).
                stop_env.pop("NEPTUNE_MEMORY_AGENT_IRI", None)
                stop_env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "graph"
                stop_env["NEPTUNE_MEMORY_SCOPE_ID"] = \
                    f"{ENDPOINT}/scope/{scope_id}" if not scope_id.startswith("http") else scope_id

                stop_result = subprocess.run(
                    [sys.executable, stop_hook],
                    input=stop_input,
                    capture_output=True, text=True,
                    env=stop_env, timeout=30,
                )
                assert stop_result.returncode == 0, \
                    f"Stop hook crashed: {stop_result.stderr[:300]}"

                # Verify: MCA task was submitted (in mca-state.json, keyed format)
                with open(mca_state_file) as f:
                    mca_state = json.load(f)

                mca_pending = mca_state.get("mca_pending", {})
                assert proc_id in mca_pending, \
                    f"Stop hook did not submit MCA task for {proc_id}. " \
                    f"State: {mca_state}. Stderr: {stop_result.stderr[:500]}"

                entry = mca_pending[proc_id]
                mca_task = entry.get("task_id", "")
                assert mca_task, f"No task_id in pending entry: {entry}"
                assert "submitted_at" in entry, \
                    f"No submitted_at timestamp: {entry}"

                # Verify: task exists in the graph
                from neptune_memory.server import TaskGet
                short_id = mca_task.rsplit("/", 1)[-1] if "/" in mca_task else mca_task
                task_json = json.loads(TaskGet(task_id=short_id, mode="status"))
                task = task_json.get("task", {})
                assert task.get("status") in ("backlog", "active"), \
                    f"MCA task not in expected state: {task}"
                full = json.dumps(json.loads(TaskGet(task_id=short_id)))
                assert ("Critics: domain_expert, formal_spec, "
                        "ibis_connections.") in full, \
                    f"task description lacks the Critics line: {full[:800]}"
                assert proc_path in full, \
                    f"task description lacks the procedure file path: {full[:800]}"

                # Verify: cooldown recorded
                cooldowns = mca_state.get("mca_cooldowns", {})
                assert proc_id in cooldowns, \
                    f"Cooldown not recorded for {proc_id}: {mca_state}"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA producer: stop hook submits task to graph",
          test_mca_producer)


    def _run_stop(cwd, home, response, extra_env=None):
        stop_env = _make_env(cwd, home)
        stop_env.pop("NEPTUNE_MEMORY_AGENT_IRI", None)
        stop_env["NEPTUNE_MEMORY_SCOPE_ID"] = \
            f"{ENDPOINT}/scope/{scope_id}" if not scope_id.startswith("http") else scope_id
        stop_env.update(extra_env or {})
        return subprocess.run(
            [sys.executable, os.path.join(PROJECT_DIR, "hooks", "stop")],
            input=json.dumps({"hook_event_name": "stop", "cwd": cwd,
                              "assistant_response": response}),
            capture_output=True, text=True, env=stop_env, timeout=60)

    def test_mca_producer_missing_procedure_file_is_telemetry_error():
        """No installed procedure file: nothing submitted, and an
        MCAProcedureUnavailable error is recorded (never a silent skip)."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                _enable_mca(home)
                _prestage(agent_dir)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "fix the caching bug"}, f)
                tel = os.path.join(home, "telemetry-out")
                r = _run_stop(cwd, home, "I fixed the caching bug.",
                              {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                               "NEPTUNE_MEMORY_TELEMETRY_DIR": tel})
                assert r.returncode == 0, f"Stop hook crashed: {r.stderr[:300]}"
                state_file = os.path.join(agent_dir, "mca-state.json")
                st = json.load(open(state_file)) if os.path.exists(state_file) else {}
                assert not st.get("mca_pending"), f"submitted without a file: {st}"
                recs = []
                for dp, _, fs in os.walk(tel):
                    for fn in fs:
                        if fn.endswith(".jsonl"):
                            for ln in open(os.path.join(dp, fn)):
                                try:
                                    r = json.loads(ln)
                                except ValueError:
                                    continue
                                if r.get("Tool") == "MCAProcedureUnavailable":
                                    recs.append(r)
                assert recs, f"no MCAProcedureUnavailable telemetry under {tel}"
                # Named by full URI, not a bare file name.
                assert recs[0]["procedure"].startswith("file:///"), recs[0]
                assert recs[0]["procedure"].endswith("/mca/MCACriticProc.md")
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA producer: missing procedure file is a telemetry error",
          test_mca_producer_missing_procedure_file_is_telemetry_error)

    def test_mca_producer_non_utf8_procedure_file_is_telemetry_error():
        """An installed procedure file that is not UTF-8: nothing submitted,
        MCAProcedureUnavailable recorded (not swallowed by the generic
        handler)."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                _, path = _install_mca_proc(home)
                with open(path, "wb") as f:
                    f.write(b"\xff\xfe bad")
                _enable_mca(home)
                _prestage(agent_dir)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "fix the caching bug"}, f)
                tel = os.path.join(home, "telemetry-out")
                r = _run_stop(cwd, home, "I fixed the caching bug.",
                              {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                               "NEPTUNE_MEMORY_TELEMETRY_DIR": tel})
                assert r.returncode == 0, f"Stop hook crashed: {r.stderr[:300]}"
                st_file = os.path.join(agent_dir, "mca-state.json")
                st = json.load(open(st_file)) if os.path.exists(st_file) else {}
                assert not st.get("mca_pending"), f"submitted from a bad file: {st}"
                hits = [ln for dp, _, fs in os.walk(tel) for fn in fs
                        if fn.endswith(".jsonl")
                        for ln in open(os.path.join(dp, fn))
                        if '"MCAProcedureUnavailable"' in ln]
                assert hits, f"no MCAProcedureUnavailable telemetry under {tel}"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA producer: non-UTF-8 procedure file is a telemetry error",
          test_mca_producer_non_utf8_procedure_file_is_telemetry_error)

    def test_mca_producer_killed_before_submit_persists_cooldown_and_pending():
        """Write-ahead (contrib-r22 consistency M1): the hook dies hard inside
        Submit (os._exit, like a timeout SIGKILL: no finally). The cooldown
        and the pending entry for the created task are already on disk, so
        the next turn neither resubmits nor leaks the task."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                pid, _ = _install_mca_proc(home)
                _enable_mca(home)
                _prestage(agent_dir)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "fix the caching bug"}, f)
                shim = os.path.join(home, "shim")
                os.makedirs(shim)
                with open(os.path.join(shim, "sitecustomize.py"), "w") as f:
                    f.write("import os, sys\n"
                            "sys.path.insert(0, %r)\n"
                            "import neptune_memory.server as _s\n"
                            "_s.Submit = lambda **kw: os._exit(9)\n" % PROJECT_DIR)
                r = _run_stop(cwd, home, "I fixed the caching bug.",
                              {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                               "PYTHONPATH": shim})
                assert r.returncode == 9, f"shim did not fire: rc={r.returncode} {r.stderr[-300:]}"
                st = json.load(open(os.path.join(agent_dir, "mca-state.json")))
                assert pid in st.get("mca_cooldowns", {}), st
                entry = st.get("mca_pending", {}).get(pid)
                assert entry and entry.get("task_id"), st
                assert entry["procedure_uri"].startswith("file:///")
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA producer: killed inside Submit keeps cooldown + pending on disk",
          test_mca_producer_killed_before_submit_persists_cooldown_and_pending)

    def test_mca_producer_needs_min_episodes():
        """MCA on, one staged episode (< MIN_EPISODES=3): no task submitted,
        no cooldown consumed."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                _install_mca_proc(home)
                _enable_mca(home)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "fix the caching bug"}, f)
                r = _run_stop(cwd, home, "I fixed the caching bug.",
                              {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"})
                assert r.returncode == 0, f"Stop hook crashed: {r.stderr[:300]}"
                staged = os.listdir(os.path.join(agent_dir, "mca-recent"))
                assert len(staged) == 1, f"expected 1 staged episode: {staged}"
                state_file = os.path.join(agent_dir, "mca-state.json")
                st = json.load(open(state_file)) if os.path.exists(state_file) else {}
                assert not st.get("mca_pending"), f"submitted below MIN_EPISODES: {st}"
                assert not st.get("mca_cooldowns"), f"cooldown consumed: {st}"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA producer: below MIN_EPISODES submits nothing",
          test_mca_producer_needs_min_episodes)

    # ── Test 13b: MCA off by default — stop hook submits nothing ──

    def test_mca_producer_off_by_default():
        """No config.yaml → mca.enabled is false (unpublished default):
        the stop hook must not submit an MCA task or stage episodes."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                _install_mca_proc(home)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "fix the caching bug"}, f)
                r = _run_stop(cwd, home, "I fixed the caching bug.",
                              {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"})
                assert r.returncode == 0, f"Stop hook crashed: {r.stderr[:300]}"
                state_file = os.path.join(agent_dir, "mca-state.json")
                pending = {}
                if os.path.exists(state_file):
                    pending = json.load(open(state_file)).get("mca_pending", {})
                assert not pending, f"MCA submitted while disabled: {pending}"
                assert not os.path.exists(os.path.join(agent_dir, "mca-recent")), \
                    "episodes staged while MCA disabled"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA producer: off by default submits nothing",
          test_mca_producer_off_by_default)

    def test_mca_producer_min_turns_counts_every_turn():
        """Legacy .mca-tempo.json min_turns_between=2, cooldown 0: the first
        stop counts a turn and submits nothing; the second submits. Turns are
        counted since the last submission, not after the cooldown."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                pid, _ = _install_mca_proc(home)
                _enable_mca(home)
                with open(os.path.join(home, ".neptune-memory", ".mca-tempo.json"), "w") as f:
                    json.dump({"cooldown_seconds": 0, "min_turns_between": 2}, f)
                _prestage(agent_dir)
                state_file = os.path.join(agent_dir, "mca-state.json")

                def stop():
                    with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                        json.dump({"prompt": "fix the caching bug"}, f)
                    r = _run_stop(cwd, home, "I fixed the caching bug.",
                                  {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"})
                    assert r.returncode == 0, f"Stop hook crashed: {r.stderr[:300]}"
                    return json.load(open(state_file)), r.stderr

                st, err = stop()
                assert pid not in st.get("mca_pending", {}), f"submitted on turn 1: {st}"
                assert st.get("mca_turn_counts", {}).get(pid) == 1, (st, err[-500:])
                st, err = stop()
                assert pid in st.get("mca_pending", {}), \
                    f"not submitted on turn 2: {st}. Stderr: {err[-500:]}"
                assert st["mca_turn_counts"][pid] == 0
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA producer: min_turns_between counts every turn",
          test_mca_producer_min_turns_counts_every_turn)

    def test_mca_producer_invalid_config_fails_closed():
        """enabled: 1 is not a boolean → ConfigError → MCA disabled, logged."""
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                d = os.path.join(home, ".neptune-memory")
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, "config.yaml"), "w") as f:
                    f.write("mca:\n  enabled: 1\n")
                _install_mca_proc(home)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "fix the caching bug"}, f)
                r = _run_stop(cwd, home, "I fixed the caching bug.",
                              {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"})
                assert r.returncode == 0, f"Stop hook crashed: {r.stderr[:300]}"
                # Off the agent's context (hook stderr): the reason goes to
                # the diagnostics log and the stop HookExecution record.
                assert "MCA disabled" not in r.stderr, r.stderr[-500:]
                diag = os.path.join(home, ".local", "share", "neptune-memory",
                                    "hook-diagnostics.log")
                assert os.path.exists(diag) and \
                    "MCA disabled" in open(diag).read(), \
                    f"no diagnostics log entry. Stderr: {r.stderr[-500:]}"
                state_file = os.path.join(agent_dir, "mca-state.json")
                pending = (json.load(open(state_file)).get("mca_pending", {})
                           if os.path.exists(state_file) else {})
                assert not pending, f"MCA submitted on invalid config: {pending}"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA producer: invalid config fails closed",
          test_mca_producer_invalid_config_fails_closed)

    # ── Test 13b2: injected ids recorded as prov:used ──

    def test_stop_records_injected_as_prov_used():
        """Graph mode: ids the start hook recorded in last-prompt.json become
        prov:used edges from the Episode; unknown ids are skipped."""
        from neptune_memory.server import ResourceCreate
        from neptune_memory.graph import _query as _q
        rid = json.loads(ResourceCreate(
            title="prov:used target", content_body="x",
            tags=["mca-injection", "mca-P"], scope_id=scope_id))["id"].rsplit("/", 1)[-1]
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "check this",
                               "injected": [rid, rid, "R-0000dead",
                                            "../etc", 7]}, f)
                # Own telemetry dir: the shard runner sets one for the run.
                tel = os.path.join(home, "telemetry-probe")
                os.makedirs(tel, exist_ok=True)
                r = _run_stop(cwd, home, "Checked.",
                              {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                               "NEPTUNE_MEMORY_TELEMETRY_DIR": tel})
                assert r.returncode == 0, f"Stop hook crashed: {r.stderr[:300]}"
                rows = _q(
                    "MATCH (e)-[:`http://www.w3.org/ns/prov#used`]->(t) "
                    "WHERE t.id ENDS WITH $rid RETURN e.id AS eid", {"rid": "/" + rid})
                assert len(rows) == 1, f"expected one prov:used edge: {rows}"
                # injected_used counts edges actually merged: the duplicate
                # counts once, unknown and malformed ids not at all.
                used = []
                for root, _d, files in os.walk(tel):
                    for fn in files:
                        if fn.endswith(".jsonl"):
                            for line in open(os.path.join(root, fn)):
                                try:
                                    rec = json.loads(line)
                                except ValueError:
                                    continue
                                if (rec.get("Tool") == "HookExecution"
                                        and rec.get("hook_name") == "stop"
                                        and "injected_used" in rec):
                                    used.append(rec["injected_used"])
                assert used == [1], f"injected_used telemetry: {used}"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("Stop hook: injected ids recorded as prov:used",
          test_stop_records_injected_as_prov_used)

    # ── Test 13c: output-matched steering — stop writes, next start injects ──

    def test_output_steering_cross_turn():
        """Real stop hook matches agent OUTPUT against a steering rule and
        writes the pending file; the next real start hook injects it and
        deletes the file. Off by default — opted in via config.yaml."""
        trigger = ("this test failure is pre-existing and flaky, "
                   "not caused by our change")
        _create_steering_rule(scope_id, trigger,
                              "Claims a failure is pre-existing need evidence on mainline.")
        home = _make_test_home()
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)
                with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
                    json.dump({"prompt": "why did CI fail?"}, f)
                with open(os.path.join(agent_dir, "steering-state.json"), "w") as f:
                    json.dump({"turn": 1, "last_fired": {}}, f)
                d = os.path.join(home, ".neptune-memory")
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, "config.yaml"), "w") as f:
                    f.write("output_steering:\n  enabled: true\n")

                r = _run_stop(cwd, home, trigger)
                assert r.returncode == 0, f"Stop hook crashed: {r.stderr[:300]}"
                pending = os.path.join(agent_dir, "output-steering-pending.json")
                assert os.path.exists(pending), \
                    f"stop hook wrote no pending file. Stderr: {r.stderr[-800:]}"
                fired = json.load(open(pending))
                rule_ids = [e["rule"] for e in fired]
                assert fired and all(e["source"] == "output" for e in fired), fired

                out, err, rc = _run_hook("next prompt", cwd, scope_id=scope_id, home=home)
                assert rc == 0, err[:300]
                assert any(rid in out for rid in rule_ids), \
                    f"start hook did not inject {rule_ids}: {out[:800]}"
                assert not os.path.exists(pending), "pending file not consumed"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("Output steering: stop matches output, next start injects",
          test_output_steering_cross_turn)

    # ── Test 14: MCA consumer + feedback — start hook injects, feedback closes loop ──

    def test_mca_consumer_feedback():
        """Start hook polls done task, injects Resource content,
        SteeringFeedback closes the loop."""
        from neptune_memory.server import (
            ResourceCreate, TaskCreate, SteeringFeedback,
        )
        from neptune_memory.server import Claim, TaskUpdate as TU
        home = _make_test_home()
        _enable_mca(home)  # MCA is off by default
        try:
            with tempfile.TemporaryDirectory() as cwd:
                agent_dir = os.path.join(cwd, "neptune-memory-state", "test-hook")
                os.makedirs(agent_dir, exist_ok=True)

                # A done critic task, run by this session, citing its Resource
                tr = json.loads(TaskCreate(
                    title="MCA: consumer test task", scope_id=scope_id))
                tid = tr["id"].rsplit("/", 1)[-1]
                _as_critic_run(tr["id"])
                res = json.loads(ResourceCreate(
                    title="Test MCA reflection (consumer)",
                    content_body="Warning: you are anchoring on the "
                                 "caching hypothesis.",
                    tags=["mca-injection"],
                    scope_id=scope_id))
                rid = res["id"].rsplit("/", 1)[-1]
                Claim(task_id=tid)
                TU(task_id=tid, status="done", outcome=rid)

                # Write MCA state with pending task (keyed format)
                mca_state_file = os.path.join(agent_dir, "mca-state.json")
                with open(mca_state_file, "w") as f:
                    json.dump({
                        "mca_pending": {
                            "PR-consumer-test": {
                                "task_id": tid,
                                "submitted_at": "2026-01-01T00:00:00Z",
                            }
                        },
                        "mca_injected": [],
                    }, f)

                # Run start hook — should poll task, inject Resource
                stdout, stderr, rc = _run_hook(
                    "continue working on caching",
                    cwd, scope_id=scope_id, home=home,
                )
                assert rc == 0, f"Start hook crashed: {stderr[:300]}"
                assert rid in stdout, \
                    f"Resource ID not injected: {stdout[:400]}"
                assert "MCA reflection" in stdout, \
                    f"Reflection title missing: {stdout[:400]}"
                assert "STEERING" in stdout, \
                    "MCA injection should be in STEERING block"

                # Verify state: pending cleared, injected recorded
                with open(mca_state_file) as f:
                    final_state = json.load(f)
                pending = final_state.get("mca_pending", {})
                assert "PR-consumer-test" not in pending, \
                    f"PR-consumer-test should be cleared from mca_pending: {final_state}"
                assert rid in final_state.get("mca_injected", []), \
                    f"Resource not in mca_injected: {final_state}"

                # Close feedback loop
                fb_result = json.loads(SteeringFeedback(
                    target_id=rid, signal="aha",
                    reason="Realized I was anchoring"))
                assert "error" not in fb_result, \
                    f"SteeringFeedback failed: {fb_result}"
                assert fb_result.get("signal") == "aha", \
                    f"Wrong signal: {fb_result}"
        finally:
            shutil.rmtree(home, ignore_errors=True)

    _test("MCA consumer + feedback: start injects Resource, aha closes loop",
          test_mca_consumer_feedback)

    # ── Summary ──

    print()
    print(f"  Results: {passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
