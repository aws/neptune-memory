# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stop hook session identity (USI 4c/4d; T-UNIT-08, T-UNIT-09).

Runs the REAL hooks/stop in a subprocess, local storage, isolated HOME,
no graph (F9).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STOP = ROOT / "hooks" / "stop"


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("NEPTUNE_GRAPH_ID", "NEPTUNE_MEMORY_SESSION_ID", "KIRO_SESSION_ID",
                        "NEPTUNE_MEMORY_AGENT", "NM_KIROCREW_DATA_DIR", "NM_KIROCREW_GATEWAY_PID")}
    env.update({"NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
                "NEPTUNE_MEMORY_EPISODE_DIR": str(tmp_path / "episodes"),
                "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path / "tool-events"),
                "TMUX": "", "TMUX_PANE": ""})
    env.update(extra)
    return env


def _run(tmp_path, env, kiro_sid="kiro-uuid-0000"):
    run = tmp_path / "run"
    ad = run / "neptune-memory-state" / "default"
    ad.mkdir(parents=True, exist_ok=True)
    # The prompt file of the payload's session, as hooks/userPromptSubmit names it.
    from neptune_memory import prompt_file
    (ad / prompt_file.file_name({"session_id": kiro_sid})).write_text(
        json.dumps({"prompt": "hello there"}))
    payload = {"cwd": str(run), "assistant_response": "general kenobi", "session_id": kiro_sid}
    r = subprocess.run([sys.executable, str(STOP)], input=json.dumps(payload),
                       capture_output=True, text=True, env=env, cwd=str(run), timeout=60)
    # Stop's episode_close() gzips the turn's file (mainline behavior) once a
    # graph client exists; count live and compressed episode files (RCA D2).
    eps = sorted(p.name.removesuffix(".gz") for p in (tmp_path / "episodes").rglob("*.jsonl*")) \
        if (tmp_path / "episodes").exists() else []
    return r, run, eps


def _state(run, value):
    d = run / "neptune-memory-state"
    d.mkdir(parents=True, exist_ok=True)
    (d / "session-id").write_text(value)


def test_stray_env_var_ignored_file_wins_and_not_overwritten(tmp_path):
    """there is no env channel. A stray legacy
    NEPTUNE_MEMORY_SESSION_ID is ignored; the payload cwd's file is used and
    never rewritten by the hook."""
    run = tmp_path / "run"
    _state(run, "session/s-f11e0001")
    r, run, eps = _run(tmp_path, _env(tmp_path, NEPTUNE_MEMORY_SESSION_ID="session/s-e0e00001"))
    assert r.returncode == 0, r.stderr
    assert eps and all("s-f11e0001" in e for e in eps), (eps, r.stderr)
    assert not any("s-e0e00001" in e for e in eps), eps
    assert (run / "neptune-memory-state" / "session-id").read_text() == "session/s-f11e0001"


def test_stray_env_var_alone_is_a_contract_violation(tmp_path):
    """No file + a stray env var: still a violation (env never supplies one)."""
    r, run, eps = _run(tmp_path, _env(tmp_path, NEPTUNE_MEMORY_SESSION_ID="session/s-e0e00002"))
    assert r.returncode == 0, r.stderr
    assert eps == []
    assert not (run / "neptune-memory-state" / "session-id").exists()


def test_disk_fallback(tmp_path):
    _state(tmp_path / "run", "session/s-9e2c0001")
    r, _, eps = _run(tmp_path, _env(tmp_path))
    assert r.returncode == 0 and eps and all("s-9e2c0001" in e for e in eps), (eps, r.stderr)


def test_contract_violation_writes_nothing_exits_zero(tmp_path):
    r, run, eps = _run(tmp_path, _env(tmp_path))
    assert r.returncode == 0, r.stderr
    assert eps == []
    assert not (run / "neptune-memory-state" / "session-id").exists()
    assert "run bin/setup" in r.stderr


def test_bad_agent_segment_never_fails_the_hook(tmp_path):
    """F5: NEPTUNE_MEMORY_AGENT=kiro-cli/alice -> 'default', exit 0."""
    _state(tmp_path / "run", "session/s-9e2c0002")
    r, _, eps = _run(tmp_path, _env(tmp_path, NEPTUNE_MEMORY_AGENT="kiro-cli/alice"))
    assert r.returncode == 0, r.stderr
    assert eps and all("s-9e2c0002" in e for e in eps)


def test_tooltrap_lookup_uses_nm_session_not_kiro_uuid(tmp_path):
    """T-UNIT-09: files keyed by the NM session are found; kiro's id is unused."""
    _state(tmp_path / "run", "session/s-4e123456")
    import platform
    from datetime import datetime, timezone
    d = (tmp_path / "tool-events" / "unknown" / os.environ.get("USER", "unknown")
         / platform.node().split(".")[0] / datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    d.mkdir(parents=True)
    f = d / "run_s-4e123456.jsonl"
    f.write_text(json.dumps({"ts": 1, "event": "postToolUse", "tool": "x", "input": {},
                             "output": "o", "session": "s-4e123456"}) + "\n")
    r, _, _ = _run(tmp_path, _env(tmp_path, NEPTUNE_MEMORY_USER_LOGIN=os.environ.get("USER", "unknown")),
                   kiro_sid="kiro-uuid-9999")
    assert r.returncode == 0, r.stderr
    assert not f.exists(), "NM-keyed tooltrap file was not consumed:\n" + r.stderr


def test_no_inline_resolver_in_stop_hook():
    src = STOP.read_text()
    assert "neptune_memory.session_identity" in src or "session_identity as _si" in src
    assert "KIRO_SESSION_ID" not in src
    assert '"session-id")' not in src, "stop hook must never write the session file"
