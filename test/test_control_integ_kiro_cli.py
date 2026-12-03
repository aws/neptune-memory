# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""kiro-cli integration: a real kiro-cli loads, starts and hooks the launch contract.

Runs by default when kiro-cli is on PATH and logged in; skips otherwise. The
real HOME stays (kiro-cli needs it for its login) but nothing under it is
edited: the agent is a WORKSPACE agent in a temp project dir (kiro-cli finds
workspace agents only in ``<cwd>/.kiro/agents``), ``--project`` keeps every
adapter write inside that dir (skills included, and the global
``memory.mode`` is never touched by a project bind), and the control
registry, state and episode dirs are redirected by ``cc_env_real_home``. The
registered graph is ``local`` on a closed loopback port — no real graph is
ever contacted.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _control_env import cc_env_real_home  # noqa: E402,F401

from neptune_memory.control import registry  # noqa: E402

STEM = "nmccinteg"
TURN_TIMEOUT_S = 150


def _kiro() -> str:
    exe = shutil.which("kiro-cli")
    if not exe:
        pytest.skip("kiro-cli not on PATH")
    try:
        r = subprocess.run([exe, "whoami"], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"kiro-cli whoami failed: {exc}")
    if r.returncode != 0 or "Logged in" not in (r.stdout + r.stderr):
        pytest.skip("kiro-cli is not logged in")
    return exe


@pytest.fixture
def ws(cc_env_real_home, tmp_path):
    exe = _kiro()
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})
    w = tmp_path / "ws"
    agents = w / ".kiro" / "agents"
    agents.mkdir(parents=True)
    (agents / f"{STEM}.json").write_text(json.dumps(
        {"name": STEM, "description": "control-center integration agent", "tools": ["*"]}, indent=2) + "\n")
    r = cc_env_real_home.run_cli(["harness", "install", "kiro-cli", "--project", str(w), "--yes"])
    assert r.returncode == 0, r.stdout + r.stderr
    cc_env_real_home.exe = exe
    cc_env_real_home.ws = w
    cc_env_real_home.agent_file = agents / f"{STEM}.json"
    cc_env_real_home.launch_log = cc_env_real_home.state_dir / "neptune-memory" / "control" / "logs" / "launch.log"
    return cc_env_real_home


def _turn(env) -> subprocess.CompletedProcess:
    return subprocess.run(
        [env.exe, "chat", "--no-interactive", "--agent", STEM, "--require-mcp-startup", "reply with the word ok"],
        cwd=str(env.ws), env=env.env(), capture_output=True, text=True, timeout=TURN_TIMEOUT_S, check=False)


def _log(env) -> str:
    return env.launch_log.read_text() if env.launch_log.exists() else ""


def test_agent_validates_and_mcp_starts_through_the_launcher(ws):
    doc = json.loads(ws.agent_file.read_text())
    assert doc["mcpServers"]["neptune-memory"]["args"][:4] == ["mcp", "serve", "--harness", "kiro-cli"]
    v = subprocess.run([ws.exe, "agent", "validate", "--path", str(ws.agent_file)], capture_output=True,
                       text=True, timeout=60, check=False, env=ws.env(), cwd=str(ws.ws))
    assert v.returncode == 0, v.stdout + v.stderr

    r = _turn(ws)
    assert r.returncode == 0, (r.stdout + r.stderr)[-2000:]
    assert "mcp-serve harness=kiro-cli" in _log(ws)
    # Unbound directory: the hooks ran but did nothing at all (D-gate). The
    # launcher wrote only the USI session file the server needs to start.
    assert not (ws.ws / "neptune-memory").exists()
    state = ws.ws / "neptune-memory-state"
    assert sorted(p.name for p in state.iterdir()) == ["session-id"], sorted(state.rglob("*"))
    assert "internal error" not in _log(ws)


def test_bound_directory_runs_the_hooks_through_the_launcher(ws):
    registry.bind(ws.ws, "S-00001234", "local")
    r = _turn(ws)
    assert r.returncode == 0, (r.stdout + r.stderr)[-2000:]
    state = ws.ws / "neptune-memory-state" / STEM
    # The prompt hook writes last-prompt-<session>.json; the stop hook may consume it
    # once it has paired it with the response, so the agent's state dir is
    # the durable evidence that both ran under the launcher.
    assert state.is_dir(), f"no hook state in {ws.ws}; launch log:\n{_log(ws)[-2000:]}"
    # last-prompt.json (prompt hook) or the episode chain head the stop hook
    # writes after consuming it: either way the pair ran in this directory.
    assert any(state.glob("last-prompt*.json")) or (state / "chain-head-episode").exists(), \
        sorted(p.name for p in state.iterdir())
    assert "internal error" not in _log(ws)


if __name__ == "__main__":
    # test_all.py runs non-PYTEST suites as plain scripts: without this the
    # tests are only defined and the suite exits 0 having run nothing.
    sys.exit(pytest.main([__file__, "-v", "-rs", "-p", "no:cacheprovider"]))
