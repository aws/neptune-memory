# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Anonymous workers use the supervisor's own agent config.

From 09-30 to 10-06 every anonymous worker loaded the GLOBAL
~/.kiro/agents/NeptuneMemory.json, which pointed at a partial install whose
MCP server died on import; kiro-cli ran on without NeptuneMemory tools.
worker-loop now copies <install>/.kiro/agents/<agent>.json into the run dir.

Tests call the REAL _stage_agent_config from bin/worker-loop, and (where
kiro-cli is installed) launch REAL kiro-cli in a run dir whose HOME holds a
poisoned global config, checking the staged workspace config wins.
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKER_LOOP = ROOT / "bin" / "worker-loop"


@pytest.fixture(scope="module")
def wl():
    loader = importlib.machinery.SourceFileLoader("worker_loop_mod", str(WORKER_LOOP))
    spec = importlib.util.spec_from_loader("worker_loop_mod", loader, origin=str(WORKER_LOOP))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(WORKER_LOOP)
    sys.modules["worker_loop_mod"] = mod
    loader.exec_module(mod)
    return mod


def _install(tmp_path, server_exists=True, name="NeptuneMemory"):
    inst = tmp_path / "install"
    (inst / ".kiro" / "agents").mkdir(parents=True)
    server = inst / "neptune-memory" / "bin" / "mcp-server"
    if server_exists:
        server.parent.mkdir(parents=True)
        server.write_text("#!/bin/sh\n")
    cfg = {"name": name, "mcpServers": {"neptune-memory": {"command": "python3",
                                                           "args": [str(server)]}},
           "tools": ["@builtin", "@neptune-memory"], "allowedTools": ["@neptune-memory"]}
    (inst / ".kiro" / "agents" / f"{name}.json").write_text(json.dumps(cfg))
    return inst, cfg


def test_stages_install_config_into_run_dir(wl, tmp_path):
    inst, cfg = _install(tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    dst = wl._stage_agent_config("NeptuneMemory", run, install_dir=inst)
    assert dst == run / ".kiro" / "agents" / "NeptuneMemory.json"
    assert json.loads(dst.read_text()) == cfg


@pytest.mark.parametrize("engine,kept", [("v2", False), ("v3", True), (None, True)])
def test_permissions_block_shaped_per_engine(wl, tmp_path, engine, kept):
    """V2 skips a workspace config with permissions; V3 needs it."""
    inst, cfg = _install(tmp_path)
    cfg["permissions"] = {"rules": []}
    (inst / ".kiro" / "agents" / "NeptuneMemory.json").write_text(json.dumps(cfg))
    run = tmp_path / "run"
    run.mkdir()
    staged = json.loads(wl._stage_agent_config("NeptuneMemory", run, install_dir=inst,
                                               engine=engine).read_text())
    assert ("permissions" in staged) is kept
    src = json.loads((inst / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
    assert "permissions" in src  # the install's own file is never modified


def test_default_install_dir_is_this_checkout(wl):
    assert wl._INSTALL_DIR == ROOT


@pytest.mark.parametrize("case", ["missing_config", "corrupt_config", "missing_server", "bad_name"])
def test_unusable_config_raises(wl, tmp_path, case):
    run = tmp_path / "run"
    run.mkdir()
    agent = "NeptuneMemory"
    if case == "missing_config":
        inst = tmp_path / "empty"
        inst.mkdir()
    elif case == "corrupt_config":
        inst, _ = _install(tmp_path)
        (inst / ".kiro" / "agents" / "NeptuneMemory.json").write_text("{not json")
    elif case == "missing_server":
        inst, _ = _install(tmp_path, server_exists=False)
    else:
        inst, _ = _install(tmp_path)
        agent = "../NeptuneMemory"
    with pytest.raises(wl.AgentConfigError):
        wl._stage_agent_config(agent, run, install_dir=inst)
    assert not (run / ".kiro" / "agents" / "NeptuneMemory.json").exists()


def test_execute_task_fails_task_when_config_unusable(wl, tmp_path, monkeypatch):
    """execute_task marks the task failed with the reason, never launches kiro-cli.

    Graph calls (TaskGet/TaskUpdate) are external here; a recorder stands in.
    """
    calls = []
    monkeypatch.setattr(wl, "_INSTALL_DIR", tmp_path / "no-install")
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: calls.append(kw) or "{}")
    monkeypatch.setattr(wl, "_is_task_terminal", lambda t: False)
    monkeypatch.setattr(wl, "_build_prompt", lambda t, a, after_crash=False: "prompt")
    monkeypatch.setattr(wl, "_run_dir", tmp_path / "run")
    (tmp_path / "run").mkdir()
    monkeypatch.delenv("NEPTUNE_WORKER_CMD", raising=False)
    monkeypatch.setenv("NM_WORKER_COMMAND", "kiro")
    launched = []
    _real_popen = wl.subprocess.Popen

    def _popen(cmd, *a, **k):
        if any("nm-run-state" in str(c) for c in (cmd if isinstance(cmd, (list, tuple)) else [cmd])):
            return _real_popen(cmd, *a, **k)  # the session-file writer is not a launch
        launched.append(cmd)
        raise AssertionError("launched")

    monkeypatch.setattr(wl.subprocess, "Popen", _popen)
    wl.execute_task("task/T-test", agent="NeptuneMemory",
                    task_data={"title": "t", "description": "d"},
                    session_id="session/s-0123456789ab")
    assert launched == []
    assert calls and calls[-1]["status"] == "failed", calls
    assert "agent config" in calls[-1]["outcome"]
    assert wl._dispatch_result == "failed"



def test_execute_task_saves_the_prompt_for_its_own_agent(wl, tmp_path, monkeypatch):
    """The prompt is saved for the agent the task runs, so the folder is the
    one that agent's Stop reads (_stop_hook_agent of that agent)."""
    agent = "NeptuneMemoryBuilder"
    inst, _ = _install(tmp_path, name=agent)
    monkeypatch.setattr(wl, "_INSTALL_DIR", inst)
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: "{}")
    monkeypatch.setattr(wl, "_is_task_terminal", lambda t: False)
    monkeypatch.setattr(wl, "_build_prompt", lambda t, a, after_crash=False: "the prompt")
    import neptune_memory.graph as _graph
    monkeypatch.setattr(_graph, "_query_read", lambda *a, **k: [])  # the task's scope: none
    monkeypatch.setattr(wl, "_run_dir", tmp_path / "run")
    (tmp_path / "run").mkdir()
    monkeypatch.delenv("NEPTUNE_WORKER_CMD", raising=False)
    monkeypatch.setenv("NM_WORKER_COMMAND", "kiro")
    saved = []
    real_save = wl._save_worker_prompt

    def _save(run_dir, agent_name, prompt, task_id, install_dir=None):
        saved.append((run_dir, agent_name, prompt, task_id))
        return real_save(run_dir, agent_name, prompt, task_id, install_dir)

    monkeypatch.setattr(wl, "_save_worker_prompt", _save)
    _real_popen = wl.subprocess.Popen

    def _popen(cmd, *a, **k):
        if any("nm-run-state" in str(c) for c in (cmd if isinstance(cmd, (list, tuple)) else [cmd])):
            return _real_popen(cmd, *a, **k)  # the session-file writer is not a launch
        raise OSError("no CLI in this test")

    monkeypatch.setattr(wl.subprocess, "Popen", _popen)
    try:
        wl.execute_task("task/T-test", agent=agent,
                        task_data={"title": "t", "description": "d"},
                        session_id="session/s-0123456789ab")
    except OSError:
        pass
    assert saved and saved[0] == (tmp_path / "run", agent, "the prompt", "task/T-test"), saved

def _kiro_has_engine_flag():
    kiro = shutil.which("kiro-cli")
    if not kiro:
        return False
    try:
        out = subprocess.run([kiro, "chat", "--help"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "--agent-engine" in out.stdout


@pytest.mark.skipif(not _kiro_has_engine_flag(), reason="needs kiro-cli with --agent-engine")
@pytest.mark.parametrize("engine", ["v2", "v3"])
def test_staged_config_beats_poisoned_global_config(wl, tmp_path, engine):
    """Real kiro-cli: global config's MCP server is broken; the staged one is used."""
    home = tmp_path / "home"
    (home / ".kiro" / "agents").mkdir(parents=True)
    (home / ".kiro" / "agents" / "NeptuneMemory.json").write_text(json.dumps({
        "name": "NeptuneMemory", "description": "POISONED GLOBAL",
        "permissions": {"rules": []},  # as bin/setup and kiro's upgrade write it
        "mcpServers": {"neptune-memory": {"command": "/nonexistent/python",
                                          "args": ["/nonexistent/mcp-server"]}},
        "tools": ["@builtin", "@neptune-memory"]}))
    inst = tmp_path / "install"
    (inst / ".kiro" / "agents").mkdir(parents=True)
    marker = tmp_path / "staged-hook-ran"
    hook = inst / "hook.sh"
    hook.write_text(f"#!/bin/sh\ncat >/dev/null\ntouch {marker}\n")
    hook.chmod(0o755)
    server = inst / "mcp-server"
    server.write_text("#!/bin/sh\n")
    (inst / ".kiro" / "agents" / "NeptuneMemory.json").write_text(json.dumps({
        "name": "NeptuneMemory", "description": "STAGED",
        "mcpServers": {"neptune-memory": {"command": "python3", "args": [str(server)]}},
        "tools": ["@builtin"], "permissions": {"rules": []},
        "hooks": {"userPromptSubmit": [{"command": str(hook)}]}}))
    run = tmp_path / "run"
    run.mkdir()
    wl._stage_agent_config("NeptuneMemory", run, install_dir=inst, engine=engine)
    env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    # kiro-cli login data lives in the REAL XDG data dir (conftest captures it)
    env["XDG_DATA_HOME"] = os.environ.get("NM_TEST_REAL_XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    try:
        r = subprocess.run(["kiro-cli", "chat", "--no-interactive", "--trust-all-tools",
                            "--agent-engine", engine, "--agent", "NeptuneMemory",
                            "reply with the single word PONG"],
                           cwd=str(run), env=env, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired as e:
        # Say what kiro printed before it stalled, not just that it did.
        out = "".join(b.decode(errors="replace") if isinstance(b, bytes) else (b or "")
                      for b in (e.stdout, e.stderr))
        pytest.fail(f"kiro-cli chat ({engine}) did not finish in {e.timeout}s; "
                    f"hook marker written: {marker.exists()}; output:\n{out[-3000:]}")
    if "ModelRegistryAccessDeniedError" in (r.stdout + r.stderr):
        # Environment, not code: this kiro account (Fargate CI's KIRO_API_KEY)
        # has no model access on this engine, so kiro aborts before any hook.
        pytest.skip(f"kiro account has no model access for engine {engine} (ModelRegistryAccessDeniedError)")
    assert marker.exists(), "staged workspace config was not used:\n" + (r.stdout + r.stderr)[-3000:]
