# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Contract: the KiroCrew MCP shim starts the REAL NeptuneMemory MCP server.

USI made ``{cwd}/neptune-memory-state/session-id`` a launch requirement of the
MCP server. The KiroCrew shim exec'd the server without writing one, so every
KiroCrew session lost its NeptuneMemory tools, and CI stayed green: the app
suite's shim tests exec a stub server that never checks the session file.

This test runs the real shim against the real ``bin/mcp-server`` and does a
real MCP handshake, so a launcher-contract change on the server side fails
here. It needs no gateway-shaped host and no graph (``graph_id`` is
``local``; ``tools/list`` touches no graph), so it lives under ``test/`` and
runs in an ordinary Fargate shard, not in the KiroCrew app suite.

Both launches start from ONE shared directory, as every KiroCrew dashboard
session's server does (the gateway workspace): each must get its own session
and nothing may be written to the shared directory.

The server is started through a two-line wrapper that execs ``bin/mcp-server``
with this test's interpreter, because the CI image has no ``.venv`` for
``bin/neptune-memory-mcp`` to find. The shim and the server code are the real
ones; only the interpreter lookup is bypassed.

@module test_kirocrew_shim_real_server
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SHIM = REPO / "integrations" / "kirocrew" / "bin" / "nm-kirocrew-mcp-shim"
SERVER = REPO / "bin" / "mcp-server"
HANDSHAKE_TIMEOUT_S = 90

_REQUESTS = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize",
     "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "shim-contract-test", "version": "0"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
]


@pytest.fixture
def host(tmp_path):
    """A throwaway KiroCrew-shaped host: data dir, HOME, shared workspace."""
    workspace = tmp_path / "workspace"
    data = tmp_path / "data"
    home = tmp_path / "home"
    for d in (workspace, data, home):
        d.mkdir()
    (data / "config.json").write_text(json.dumps({"graph_id": "local"}), encoding="utf-8")
    server = tmp_path / "neptune-memory-mcp"
    server.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{SERVER}" "$@"\n', encoding="utf-8")
    server.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "TMPDIR": str(tmp_path),
        "NM_KIROCREW_DATA_DIR": str(data),
        "NM_NEPTUNE_MEMORY_MCP": str(server),
        "NEPTUNE_MEMORY_HOME": str(REPO),
        "PYTHONPATH": str(REPO),
    }
    return workspace, data, env


def _list_tools(workspace: Path, env: dict) -> tuple[list[str], str]:
    """Launch the shim in ``workspace``, handshake, return (tool names, stderr)."""
    proc = subprocess.Popen(
        [sys.executable, str(SHIM)], cwd=workspace, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    killer = threading.Timer(HANDSHAKE_TIMEOUT_S, proc.kill)
    killer.start()
    tools: list[str] = []
    try:
        for req in _REQUESTS:
            proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:
            msg = json.loads(line)  # a non-JSON stdout line breaks the MCP stream
            if msg.get("id") == 2:
                tools = [t["name"] for t in msg["result"]["tools"]]
                break
    finally:
        killer.cancel()
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        err = proc.stderr.read()
    return tools, err


def test_the_shim_starts_the_real_server_with_its_own_session_per_launch(host):
    workspace, data, env = host
    first, err1 = _list_tools(workspace, env)
    second, err2 = _list_tools(workspace, env)

    # The server served tools at all: a missing session file makes it exit
    # before answering, which is the outage this test exists for.
    assert first, f"no tools/list answer through the shim:\n{err1[-3000:]}"
    assert second, f"no tools/list answer through the shim:\n{err2[-3000:]}"
    assert "TaskCreate" in first and set(first) == set(second)

    # Two launches from one shared directory: two sessions, nothing shared.
    sids = sorted(
        (d / "neptune-memory-state" / "session-id").read_text(encoding="utf-8").strip()
        for d in (data / "mcp-run").iterdir()
        if d.is_dir()  # the run root also holds the shims' .lock file
    )
    assert len(sids) == 2 and sids[0] != sids[1], sids
    assert all(s.startswith("session/s-") for s in sids), sids
    assert not (workspace / "neptune-memory-state").exists()
