# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Design G8: parked named dispatch passes the kiro-cli engine explicitly.

The engine comes from config.yaml ``supervisor.named_agent_engine`` (v2|v3,
default v2 2026-10-11; V3 hosts set v3, decision 28). worker-loop passes it to
``tmux-dispatch-task --parked`` as NEPTUNE_DISPATCH_ENGINE; the script refuses
to launch without a valid value, and puts ``--agent-engine <e>`` on the
kiro-cli command line.
"""
import importlib
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DISPATCH = REPO / "bin" / "tmux" / "tmux-dispatch-task"
WORKER_LOOP = REPO / "bin" / "worker-loop"


@pytest.fixture
def cfgmod(tmp_path, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", str(tmp_path))
    import neptune_memory.config as c
    c = importlib.reload(c)
    yield c, tmp_path
    monkeypatch.delenv("NEPTUNE_MEMORY_HOME")
    importlib.reload(c)


def test_default_is_v2(cfgmod):
    """Default stays v2 (USI V2 pin, decision 17). A V3 host must set v3: a V2
    launch cannot resume a V3 conversation (live fire F3, decision 28)."""
    c, _ = cfgmod
    assert c.get_supervisor_config()["named_agent_engine"] == "v2"


@pytest.mark.parametrize("val", ["v2", "v3"])
def test_valid_values_accepted(cfgmod, val):
    c, home = cfgmod
    (home / "config.yaml").write_text(f"supervisor:\n  named_agent_engine: {val}\n")
    assert c.get_supervisor_config()["named_agent_engine"] == val


@pytest.mark.parametrize("val", ["v1", "V3", "kiro-v3", "''"])
def test_invalid_value_rejected(cfgmod, val):
    c, home = cfgmod
    (home / "config.yaml").write_text(f"supervisor:\n  named_agent_engine: {val}\n")
    with pytest.raises(c.ConfigError, match="named_agent_engine"):
        c.get_supervisor_config()


def _run_parked(tmp_path, engine):
    env = {k: v for k, v in os.environ.items() if not k.startswith("NEPTUNE_DISPATCH_")}
    env.update(NEPTUNE_GRAPH_ID="local", HOME=str(tmp_path))
    if engine is not None:
        env["NEPTUNE_DISPATCH_ENGINE"] = engine
    return subprocess.run(
        ["bash", str(DISPATCH), "--parked", "--agent-dir", str(tmp_path),
         "--label", "t", "--task", "T-00000000"],
        capture_output=True, text=True, env=env, timeout=20)


@pytest.mark.parametrize("engine", [None, "", "v1", "kiro-v2"])
def test_parked_dispatch_refuses_without_valid_engine(tmp_path, engine):
    r = _run_parked(tmp_path, engine)
    assert r.returncode == 1, r.stderr
    assert "NEPTUNE_DISPATCH_ENGINE must be v2 or v3" in r.stderr


def test_parked_launch_command_carries_engine():
    src = DISPATCH.read_text()
    assert "exec kiro-cli chat --agent ${_ESC_AGENT_NAME} --agent-engine ${_DISPATCH_ENGINE}" in src
    # the guard runs before any launch
    assert src.index('case "$_DISPATCH_ENGINE" in') < src.index("exec kiro-cli chat")


def test_worker_loop_passes_config_engine():
    src = WORKER_LOOP.read_text()
    assert 'os.environ["NEPTUNE_DISPATCH_ENGINE"] = _engine' in src
    assert 'get_supervisor_config()["named_agent_engine"]' in src


def test_parked_dispatch_without_session_refuses_before_side_effects(tmp_path):
    """AutoSDE r11: with a valid engine but no NEPTUNE_DISPATCH_SESSION_ID the
    parked dispatch is refused up front: no staging slot, no run-dir state."""
    r = _run_parked(tmp_path, "v2")
    assert r.returncode == 1, r.stderr
    assert "no NEPTUNE_DISPATCH_SESSION_ID" in r.stderr
    made = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert not made, f"side effects before the refusal: {made}"
