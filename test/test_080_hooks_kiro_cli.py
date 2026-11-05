#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Sandbox tests for NeptuneMemory hooks — userPromptSubmit + stop.

Runs hooks as subprocesses against a deployed sandbox, verifies graph state.
"""
import json, os, subprocess, sys, tempfile, shutil, time, uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRAPH_ID = os.environ["NEPTUNE_GRAPH_ID"]
SANDBOX = tempfile.mkdtemp(prefix="nm-hook-test-")
MARKER = f"hook-test-{os.getpid()}-{int(time.time())}"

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
        # No KIRO_SESSION_ID from the runner: these payloads carry no
        # session id, so the hooks use the folder's last-prompt.json.
        env={**{k: v for k, v in os.environ.items() if k != "KIRO_SESSION_ID"},
             "NEPTUNE_GRAPH_ID": GRAPH_ID,
             "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"})

def _prompt_file(cwd):
    return os.path.join(cwd, "neptune-memory-state", "default", "last-prompt.json")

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

# ── userPromptSubmit ───────────────────────────────────────────────────

@test("userPromptSubmit saves prompt file")
def _():
    cwd = os.path.join(SANDBOX, "t1")
    m = f"{MARKER}-save"
    r = _run_hook("userPromptSubmit", {"hook_event_name": "userPromptSubmit", "cwd": cwd, "prompt": m})
    assert r.returncode == 0, f"Hook failed: {r.stderr}"
    pf = _prompt_file(cwd)
    assert os.path.exists(pf), "Prompt file not created"
    with open(pf) as f:
        assert json.load(f)["prompt"] == m

@test("userPromptSubmit no-ops with empty prompt")
def _():
    cwd = os.path.join(SANDBOX, "t2")
    r = _run_hook("userPromptSubmit", {"hook_event_name": "userPromptSubmit", "cwd": cwd, "prompt": ""})
    assert r.returncode == 0
    assert not os.path.exists(_prompt_file(cwd)), "Should not create file for empty prompt"

# ── stop hook ──────────────────────────────────────────────────────────

@test("stop hook creates episode with prompt and response")
def _():
    cwd = os.path.join(SANDBOX, "t3")
    m = f"{MARKER}-episode"
    _run_hook("userPromptSubmit", {"hook_event_name": "userPromptSubmit", "cwd": cwd, "prompt": m})
    r = _run_hook("stop", {"hook_event_name": "stop", "cwd": cwd, "assistant_response": f"resp-{m}"})
    assert r.returncode == 0, f"Hook failed: {r.stderr}"
    rows = _find_episodes(m)
    assert len(rows) == 1, f"Expected 1 episode, got {len(rows)}"
    assert rows[0]["desc"] == m
    assert rows[0]["resp"] == f"resp-{m}"
    _cleanup_episodes(m)

@test("stop hook consumes prompt file")
def _():
    cwd = os.path.join(SANDBOX, "t4")
    m = f"{MARKER}-consume"
    _run_hook("userPromptSubmit", {"hook_event_name": "userPromptSubmit", "cwd": cwd, "prompt": m})
    assert os.path.exists(_prompt_file(cwd))
    _run_hook("stop", {"hook_event_name": "stop", "cwd": cwd, "assistant_response": f"resp-{m}"})
    assert not os.path.exists(_prompt_file(cwd)), "Prompt file not consumed"
    _cleanup_episodes(m)

@test("stop hook no-ops without prompt file")
def _():
    cwd = os.path.join(SANDBOX, "t5")
    m = f"{MARKER}-noprompt"
    r = _run_hook("stop", {"hook_event_name": "stop", "cwd": cwd, "assistant_response": m})
    assert r.returncode == 0
    assert len(_find_episodes(m)) == 0, "Should not create episode without prompt"

@test("stop hook no-ops without assistant_response")
def _():
    cwd = os.path.join(SANDBOX, "t6")
    m = f"{MARKER}-noresp"
    _run_hook("userPromptSubmit", {"hook_event_name": "userPromptSubmit", "cwd": cwd, "prompt": m})
    r = _run_hook("stop", {"hook_event_name": "stop", "cwd": cwd})
    assert r.returncode == 0
    assert len(_find_episodes(m)) == 0, "Should not create episode without response"

@test("E2E: full prompt→response→episode cycle")
def _():
    cwd = os.path.join(SANDBOX, "t7")
    m = f"{MARKER}-e2e"
    _run_hook("userPromptSubmit", {"hook_event_name": "userPromptSubmit", "cwd": cwd, "prompt": m})
    _run_hook("stop", {"hook_event_name": "stop", "cwd": cwd, "assistant_response": f"resp-{m}"})
    rows = _find_episodes(m)
    assert len(rows) == 1
    assert rows[0]["desc"] == m
    assert rows[0]["resp"] == f"resp-{m}"
    assert not os.path.exists(_prompt_file(cwd))
    _cleanup_episodes(m)

# ── Cleanup & Summary ──────────────────────────────────────────────────

shutil.rmtree(SANDBOX, ignore_errors=True)

p, f = _counts["pass"], _counts["fail"]
print(f"\n{'='*40}")
print()
w = len(f"Hook tests: {p} passed, {f} failed") + 4
print("┌" + "─" * w + "┐")
print(f"│  Hook tests: {p} passed, {f} failed  │")
print("└" + "─" * w + "┘")
if f:
    sys.exit(1)
