# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hooks and AgentRuns: the prompt hook saves the pane's run with the prompt
(scope order: worker env, pane, folder), the stop hook pins that run, and the
hook output stays under Claude Code's limit. Real hooks in a subprocess, no
graph (F9), isolated HOME.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PROMPT_HOOK = ROOT / "hooks" / "userPromptSubmit"
STOP_HOOK = ROOT / "hooks" / "stop"

from neptune_memory import agent_runs as ar  # noqa: E402
from neptune_memory import prompt_file  # noqa: E402

SID = "session/s-abc123def456"
RUN = "https://g.example/agent-run/AR-11111111"


def _env(tmp_path, **extra):
    drop = ("NEPTUNE_GRAPH_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_SCOPE_ID",
            "KIRO_SESSION_ID", "NEPTUNE_MEMORY_AGENT", "NEPTUNE_MEMORY_PROJECT_DIR") + ar.SURFACE_ENV_VARS
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update({"HOME": str(tmp_path / "home"),
                "NEPTUNE_MEMORY_HOME": str(tmp_path / "home" / ".neptune-memory"),
                "NEPTUNE_MEMORY_AGENT_RUN_DIR": str(tmp_path / "ptr"),
                "NEPTUNE_MEMORY_PANE_DIR": str(tmp_path / "panes"),
                "NEPTUNE_MEMORY_SURFACE_ID": "pane-A",
                "NEPTUNE_MEMORY_CLIENT": "claude-code",
                "NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
                "NEPTUNE_MEMORY_EPISODE_DIR": str(tmp_path / "episodes"),
                "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path / "tool-events")})
    env.update(extra)
    (tmp_path / "home").mkdir(exist_ok=True)
    return env


def _project(tmp_path, folder_scope="S-aaaaaaaaaaaa"):
    run = tmp_path / "run"
    d = run / "neptune-memory-state"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    (d / "session-id").write_text(SID)
    (d / "scope-id").write_text(folder_scope + "\n")
    os.chmod(d / "scope-id", 0o600)
    return run


def _bind_pane(tmp_path, env, scope="scope/S-bbbbbbbbbbbb"):
    """Bind pane-A the way AgentAssume does, using the same module and dirs."""
    old = {k: os.environ.get(k) for k in env if k.startswith("NEPTUNE_MEMORY_")}
    os.environ.update({k: env[k] for k in old if env.get(k)})
    try:
        ar.write_binding("agent", "actor/AG-0a1b2c3d")
        ar.write_binding("scope", scope)
        ar.write_binding("model", "m1")
        ar.set_active_run_id(RUN, session=SID)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _prompt(run, env, text="hello"):
    payload = {"cwd": str(run), "prompt": text, "session_id": "claude-sess-1"}
    r = subprocess.run([sys.executable, str(PROMPT_HOOK)], input=json.dumps(payload),
                       capture_output=True, text=True, env=env, cwd=str(run), timeout=60)
    saved = None
    for p in (run / "neptune-memory-state").rglob("*"):
        if p.is_file() and p.name not in ("session-id", "scope-id", "steering-state.json"):
            try:
                data = json.loads(p.read_text())
            except ValueError:
                continue
            if isinstance(data, dict) and "prompt" in data:
                saved = data
    return r, saved


def test_prompt_record_carries_the_panes_run_and_scope(tmp_path):
    run = _project(tmp_path)
    env = _env(tmp_path)
    _bind_pane(tmp_path, env)
    r, saved = _prompt(run, env)
    assert r.returncode == 0, r.stderr
    assert saved is not None, r.stderr
    assert saved["scope_id"] == "scope/S-bbbbbbbbbbbb"          # pane beats the folder file
    assert saved["agent_run"] == RUN
    assert saved["bound_agent"] == "actor/AG-0a1b2c3d" and saved["bound_model"] == "m1"
    assert saved["bound_scope"] == "scope/S-bbbbbbbbbbbb" and saved["harness"] == "claude-code"


def test_worker_env_scope_beats_the_pane(tmp_path):
    run = _project(tmp_path)
    env = _env(tmp_path, NEPTUNE_MEMORY_SCOPE_ID="S-cccccccccccc")
    _bind_pane(tmp_path, env)
    _, saved = _prompt(run, env)
    assert saved["scope_id"] == "scope/S-cccccccccccc"


def test_unbound_pane_uses_folder_scope_and_adds_no_keys(tmp_path):
    run = _project(tmp_path)
    r, saved = _prompt(run, _env(tmp_path))
    assert saved["scope_id"] == "scope/S-aaaaaaaaaaaa"
    assert not any(k in saved for k in ("agent_run", "bound_agent", "bound_scope", "bound_model", "harness"))


def test_second_pane_in_same_folder_is_not_affected(tmp_path):
    run = _project(tmp_path)
    env_a = _env(tmp_path)
    _bind_pane(tmp_path, env_a)
    env_b = _env(tmp_path, NEPTUNE_MEMORY_SURFACE_ID="pane-B")
    _, saved = _prompt(run, env_b)
    assert saved["scope_id"] == "scope/S-aaaaaaaaaaaa" and "agent_run" not in saved


def test_hook_output_stays_under_claude_code_limit(tmp_path):
    run = _project(tmp_path)
    env = _env(tmp_path)
    _bind_pane(tmp_path, env)
    r, _ = _prompt(run, env, text="x" * 5000)
    assert len(r.stdout) < 10000


def test_continuation_record_keeps_run(tmp_path):
    run = _project(tmp_path)
    env = _env(tmp_path)
    _bind_pane(tmp_path, env)
    _prompt(run, env, "first")
    _, saved = _prompt(run, env, "second")
    assert saved["newest"] == "second" and saved["agent_run"] == RUN


def test_stop_hook_pins_the_run_from_the_prompt_record():
    """The stop hook reads agent_run from its saved record and pins it
    (graph.pin_agent_run) once the session is pinned; writes still verify the
    run is open."""
    src = STOP_HOOK.read_text()
    assert 'saved.get("agent_run")' in src and "pin_agent_run" in src
    assert src.index("_pin_session_id(nm_short)") < src.index("_pin_agent_run(_saved_run)")
