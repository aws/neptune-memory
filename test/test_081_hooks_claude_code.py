#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Sandbox tests for NeptuneMemory hooks — Claude Code format.

Mirrors test_080_hooks_kiro_cli.py but uses Claude Code's hook input schema:
- Stop event uses `last_assistant_message` instead of `assistant_response`
- Event names are PascalCase: `UserPromptSubmit`, `Stop`
"""
import json, os, subprocess, sys, tempfile, shutil, time, uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRAPH_ID = os.environ["NEPTUNE_GRAPH_ID"]
SANDBOX = tempfile.mkdtemp(prefix="nm-hook-claude-test-")
MARKER = f"hook-claude-test-{os.getpid()}-{int(time.time())}"

def _run_hook(name, payload):
    """Run a hook as subprocess, return CompletedProcess.

    USI 4b/4f: hooks never invent a session. The launcher (bin/setup, tmux
    launch) writes {cwd}/neptune-memory-state/session-id; simulate that once
    per cwd (the file is the only session channel)."""
    from neptune_memory.session_identity import write_session_file
    cwd = payload.get("cwd")
    if cwd and not os.path.exists(os.path.join(cwd, "neptune-memory-state", "session-id")):
        os.makedirs(cwd, exist_ok=True)
        write_session_file(cwd, "session/s-" + uuid.uuid4().hex[:12])
    return subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "hooks", name)],
        input=json.dumps(payload),
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
             "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
             # bin/setup puts this in Claude Code's hook commands
             "NEPTUNE_MEMORY_CLIENT": "claude-code"})

def _prompt_file(cwd, session=None):
    """Where hooks/userPromptSubmit saves the prompt: one file per session."""
    agent = os.environ.get("NEPTUNE_MEMORY_AGENT", "default")
    name = f"last-prompt-{session}.json" if session else "last-prompt.json"
    return os.path.join(cwd, "neptune-memory-state", agent, name)

def _find_episodes(marker):
    return _raw_query(
        f'MATCH (e:`{MEMORY_VOCAB}Episode`) '
        f'WHERE e.`{DCTERMS}description` CONTAINS $m '
        f'RETURN e.id AS id, e.`{DCTERMS}description` AS desc, '
        f'e.`{MEMORY_VOCAB}agentResponse` AS resp',
        {"m": marker})

def _cleanup_episodes(marker):
    for row in _find_episodes(marker):
        _raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": row["id"]})

# ── UserPromptSubmit (Claude Code PascalCase) ─────────────────────────

@test("Claude: UserPromptSubmit saves prompt file")
def _():
    cwd = os.path.join(SANDBOX, "c1")
    m = f"{MARKER}-save"
    r = _run_hook("userPromptSubmit", {"hook_event_name": "UserPromptSubmit", "cwd": cwd, "prompt": m,
                                        "session_id": "test-session", "permission_mode": "bypassPermissions"})
    assert r.returncode == 0, f"Hook failed: {r.stderr}"
    pf = _prompt_file(cwd, "test-session")
    assert os.path.exists(pf), "Prompt file not created"
    with open(pf) as f:
        assert json.load(f)["prompt"] == m

# ── Stop (Claude Code: last_assistant_message) ────────────────────────

@test("Claude: stop hook creates episode with last_assistant_message")
def _():
    cwd = os.path.join(SANDBOX, "c2")
    m = f"{MARKER}-episode"
    _run_hook("userPromptSubmit", {"hook_event_name": "UserPromptSubmit", "cwd": cwd, "prompt": m})
    r = _run_hook("stop", {"hook_event_name": "Stop", "cwd": cwd, "last_assistant_message": f"resp-{m}",
                           "stop_hook_active": False})
    assert r.returncode == 0, f"Hook failed: {r.stderr}"
    rows = _find_episodes(m)
    assert len(rows) == 1, f"Expected 1 episode, got {len(rows)}"
    assert rows[0]["desc"] == m
    assert rows[0]["resp"] == f"resp-{m}"
    _cleanup_episodes(m)

@test("Claude: stop hook keeps a turn whose answer had no text, with a placeholder answer")
def _():
    # Claude Code sends no last_assistant_message when the last message had no text
    cwd = os.path.join(SANDBOX, "c3")
    m = f"{MARKER}-noresp"
    _run_hook("userPromptSubmit", {"hook_event_name": "UserPromptSubmit", "cwd": cwd, "prompt": m})
    r = _run_hook("stop", {"hook_event_name": "Stop", "cwd": cwd, "stop_hook_active": False})
    assert r.returncode == 0, f"Hook failed: {r.stderr}"
    rows = _find_episodes(m)
    assert len(rows) == 1, f"Expected 1 episode, got {len(rows)}"
    assert rows[0]["desc"] == m
    assert rows[0]["resp"] == "[The answer of this turn had no text.]"
    _cleanup_episodes(m)

@test("Claude: E2E prompt→response→episode cycle (Claude Code format)")
def _():
    cwd = os.path.join(SANDBOX, "c4")
    m = f"{MARKER}-e2e"
    _run_hook("userPromptSubmit", {"hook_event_name": "UserPromptSubmit", "cwd": cwd, "prompt": m,
                                    "session_id": "test-e2e", "transcript_path": "/tmp/fake.jsonl"})
    _run_hook("stop", {"hook_event_name": "Stop", "cwd": cwd, "last_assistant_message": f"resp-{m}",
                       "session_id": "test-e2e", "stop_hook_active": False})
    rows = _find_episodes(m)
    assert len(rows) == 1
    assert rows[0]["desc"] == m
    assert rows[0]["resp"] == f"resp-{m}"
    assert not os.path.exists(_prompt_file(cwd, "test-e2e")), "Stop did not consume the prompt file"
    _cleanup_episodes(m)

# ── Cleanup & Summary ──────────────────────────────────────────────────

shutil.rmtree(SANDBOX, ignore_errors=True)

p, f = _counts["pass"], _counts["fail"]
print(f"\n{'='*40}")
print()
w = len(f"Hook tests (Claude Code): {p} passed, {f} failed") + 4
print("┌" + "─" * w + "┐")
print(f"│  Hook tests (Claude Code): {p} passed, {f} failed  │")
print("└" + "─" * w + "┘")
if f:
    sys.exit(1)
