# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Claude Code integration: a real ``claude`` registers, connects and hooks the launch contract.

Runs by default when ``claude`` is on PATH and can answer a turn; skips
otherwise. HOME and ``CLAUDE_CONFIG_DIR`` are temp dirs (``cc_env``), so the
live ``~/.claude.json`` / ``~/.claude/`` are never read or written (measured:
Claude Code honors ``CLAUDE_CONFIG_DIR`` for both). The registered graph is
``local`` on a closed loopback port — no real graph is ever contacted.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _control_env import cc_env  # noqa: E402,F401

from neptune_memory.control import registry  # noqa: E402

TURN_TIMEOUT_S = 150


@pytest.fixture
def cl(cc_env, tmp_path):
    exe = shutil.which("claude")
    if not exe:
        pytest.skip("claude not on PATH")
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})
    r = cc_env.run_cli(["harness", "install", "claude-code", "--yes"])
    assert r.returncode == 0, r.stdout + r.stderr
    cc_env.exe = exe
    return cc_env


def _turn(env, cwd: Path) -> subprocess.CompletedProcess:
    r = subprocess.run([env.exe, "-p", "reply with the word ok"], cwd=str(cwd), env=env.env(),
                       capture_output=True, text=True, timeout=TURN_TIMEOUT_S, check=False)
    if r.returncode != 0 and any(s in (r.stdout + r.stderr).lower()
                                 for s in ("log in", "login", "credential", "unauthor", "expired")):
        pytest.skip(f"claude cannot run a turn here: {(r.stdout + r.stderr).strip()[-200:]}")
    return r


def test_mcp_server_connects(cl):
    r = subprocess.run([cl.exe, "mcp", "get", "neptune-memory"], env=cl.env(), capture_output=True, text=True,
                       timeout=120, check=False, cwd=str(cl.home))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Connected" in r.stdout, r.stdout
    assert "mcp serve --harness claude-code" in r.stdout


def test_hooks_run_only_in_a_bound_project(cl, tmp_path):
    bound = tmp_path / "bound"
    unbound = tmp_path / "unbound"
    bound.mkdir()
    unbound.mkdir()
    registry.bind(bound, "S-00001234", "local")

    r = _turn(cl, bound)
    assert r.returncode == 0, (r.stdout + r.stderr)[-2000:]
    state = bound / "neptune-memory-state"
    dirs = sorted(p.name for p in state.iterdir()) if state.is_dir() else []
    assert any(d.startswith("claude-") for d in dirs), f"no per-session hook state: {dirs}"

    r = _turn(cl, unbound)
    assert r.returncode == 0, (r.stdout + r.stderr)[-2000:]
    # Unbound: no hook ran, so no hook state; the launcher wrote only the
    # USI session file the MCP server needs to start (no prompt text).
    assert not (unbound / "neptune-memory").exists()
    ustate = unbound / "neptune-memory-state"
    assert sorted(p.name for p in ustate.iterdir()) == ["session-id"], sorted(ustate.rglob("*"))
    log = cl.state_dir / "neptune-memory" / "control" / "logs" / "launch.log"
    assert "internal error" not in (log.read_text() if log.exists() else "")


if __name__ == "__main__":
    # test_all.py runs non-PYTEST suites as plain scripts: without this the
    # tests are only defined and the suite exits 0 having run nothing.
    sys.exit(pytest.main([__file__, "-v", "-rs", "-p", "no:cacheprovider"]))
