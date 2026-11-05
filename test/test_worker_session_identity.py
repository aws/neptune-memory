# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Worker session identity (USI design 3a/3b; T-UNIT-04, T-UNIT-17, T-SESS-14 core).

Drives the REAL bin/worker-loop execute_task / _dispatch_named_worker with the
graph and the child process stubbed (no graph, no kiro; F9).
Model: StagingPoolId_v1 MintWorker, AnonSessionInRunDir, NamedLink,
NamedTaskNoWorkerSession.
"""
import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKER_LOOP = ROOT / "bin" / "worker-loop"
sys.path.insert(0, str(ROOT))
from neptune_memory import session_identity as si  # noqa: E402


@pytest.fixture
def wl(monkeypatch):
    # Precondition: no stray session in the caller's env, so a session in the
    # child env could only come from worker-loop (it must add none).
    for k in ("NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_GRAPH_ID", "NEPTUNE_WORKER_CMD"):
        monkeypatch.delenv(k, raising=False)
    loader = importlib.machinery.SourceFileLoader("worker_loop_si", str(WORKER_LOOP))
    spec = importlib.util.spec_from_loader("worker_loop_si", loader, origin=str(WORKER_LOOP))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(WORKER_LOOP)
    sys.modules["worker_loop_si"] = mod
    loader.exec_module(mod)
    return mod


class _Spawned(Exception):
    pass


def _install(tmp_path):
    inst = tmp_path / "install"
    (inst / ".kiro" / "agents").mkdir(parents=True)
    server = inst / "mcp-server"
    server.write_text("#!/bin/sh\n")
    (inst / ".kiro" / "agents" / "NeptuneMemory.json").write_text(json.dumps({
        "name": "NeptuneMemory",
        "mcpServers": {"neptune-memory": {"command": "python3", "args": [str(server)],
                                          "env": {"NEPTUNE_GRAPH_ID": "g-x"}}}}))
    return inst


def _run_anon(wl, tmp_path, monkeypatch, env_agent=None, session_id=None):
    session_id = session_id or si.mint_session_id()   # the claim's run session
    """Run execute_task up to the spawn; return (spawn env, run dir)."""
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(wl, "_run_dir", run)
    monkeypatch.setattr(wl, "_INSTALL_DIR", _install(tmp_path))
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: "{}")
    monkeypatch.setattr(wl, "_is_task_terminal", lambda t: False)
    monkeypatch.setattr(wl, "_build_prompt", lambda t, a, after_crash=False: "prompt")
    monkeypatch.setenv("NM_WORKER_COMMAND", "kiro")
    monkeypatch.setenv("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli/alice")  # live supervisor value shape
    if env_agent:
        monkeypatch.setenv("NEPTUNE_MEMORY_AGENT", env_agent)
    seen = {}
    _real_popen = wl.subprocess.Popen

    def popen(cmd, *a, **k):
        if any("nm-run-state" in str(c) for c in (cmd if isinstance(cmd, (list, tuple)) else [cmd])):
            return _real_popen(cmd, *a, **k)  # the session-file writer, not the spawn
        f = run / "neptune-memory-state" / "session-id"
        seen["env"] = k.get("env")
        seen["file_at_spawn"] = f.read_text().strip() if f.exists() else None
        raise _Spawned()

    monkeypatch.setattr(wl.subprocess, "Popen", popen)
    with pytest.raises(_Spawned):
        wl.execute_task("task/T-anon0001", agent="NeptuneMemory",
                        task_data={"title": "t", "description": "d"},
                        session_id=session_id)
    return seen, run


def test_anon_worker_writes_claim_session_into_run_dir_before_spawn(wl, tmp_path, monkeypatch):
    seen, run = _run_anon(wl, tmp_path, monkeypatch)
    sid = seen["file_at_spawn"]                               # written BEFORE Popen
    assert si.valid_session_id(sid) and sid.startswith("session/s-") and len(si.short_id(sid)) == 14
    assert "NEPTUNE_MEMORY_SESSION_ID" not in seen["env"]     # file only
    assert "NEPTUNE_MEMORY_AGENT" not in seen["env"]          # F5
    assert not any("/" in p.name or p.name == "kiro-cli" for p in run.rglob("*"))


def test_inherited_agent_var_is_not_passed(wl, tmp_path, monkeypatch):
    seen, _ = _run_anon(wl, tmp_path, monkeypatch, env_agent="kiro-cli/alice")
    assert "NEPTUNE_MEMORY_AGENT" not in seen["env"]


def test_per_run_config_carries_task_but_no_session(wl, tmp_path, monkeypatch):
    """T-UNIT-17 (v10.1): the config env block carries the task,
    never the session; the MCP server reads the run dir's file."""
    home_cfg = Path.home() / ".kiro" / "agents" / "NeptuneMemory.json"
    before = home_cfg.read_text() if home_cfg.exists() else None
    seen, run = _run_anon(wl, tmp_path, monkeypatch)
    cfg = json.loads((run / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
    env = cfg["mcpServers"]["neptune-memory"]["env"]
    assert not any("SESSION" in k for k in env), env
    assert si.valid_session_id(seen["file_at_spawn"])
    assert env["NEPTUNE_TASK_ID"] == "task/T-anon0001"
    assert env["NEPTUNE_GRAPH_ID"] == "g-x"                   # existing entries kept
    assert (home_cfg.read_text() if home_cfg.exists() else None) == before  # global untouched


def test_each_worker_process_gets_its_own_session(wl, tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    s1, _ = _run_anon(wl, tmp_path / "a", monkeypatch)
    s2, _ = _run_anon(wl, tmp_path / "b", monkeypatch)
    assert s1["file_at_spawn"] and s1["file_at_spawn"] != s2["file_at_spawn"]


def test_supervisor_provided_session_used_instead_of_minting(wl, tmp_path, monkeypatch):
    """USI v10 design 3a/3c: Claim mints session; worker-loop uses it, never mints.

    T-UNIT-17 complement: when --session is provided (the v10 normal path),
    the state file carries the Claim-provided session, not a locally-minted
    one; neither the worker env nor the per-run config carries it (v10.1).
    """
    claim_sid = "session/s-c1a1a0010001"
    seen, run = _run_anon(wl, tmp_path, monkeypatch, session_id=claim_sid)
    # The state file carries the supervisor-provided session exactly
    assert seen["file_at_spawn"] == claim_sid
    # The worker env carries none
    assert "NEPTUNE_MEMORY_SESSION_ID" not in seen["env"]
    # The per-run agent config carries none either
    cfg = json.loads((run / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
    env = cfg["mcpServers"]["neptune-memory"]["env"]
    assert not any("SESSION" in k for k in env), env
    assert env["NEPTUNE_TASK_ID"] == "task/T-anon0001"


def test_unwritable_session_file_blocks_task_without_spawn(wl, tmp_path, monkeypatch):
    """An unsafe path or I/O error is retryable once fixed: blocked, not
    failed (AutoSDE r9); nothing is spawned."""
    run = tmp_path / "run"
    run.mkdir()
    (run / "neptune-memory-state").symlink_to(tmp_path)        # unsafe: refused
    calls = []
    monkeypatch.setattr(wl, "_run_dir", run)
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: calls.append(kw) or "{}")
    monkeypatch.setattr(wl.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawned")))
    wl.execute_task("task/T-anon0002", agent="NeptuneMemory", task_data={"title": "t"},
                    session_id="session/s-0123456789ab")
    assert calls[-1]["status"] == "blocked" and "session file" in calls[-1]["outcome"]
    assert wl._dispatch_result == "blocked"


def test_malformed_run_session_for_file_fails_task_without_spawn(wl, tmp_path, monkeypatch):
    """A launcher id the state file refuses (loose host form, not 8/12 hex)
    is a contract violation: failed, nothing spawned, no file."""
    run = tmp_path / "run"
    run.mkdir()
    calls = []
    monkeypatch.setattr(wl, "_run_dir", run)
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: calls.append(kw) or "{}")
    monkeypatch.setattr(wl.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawned")))
    wl.execute_task("task/T-anon0004", agent="NeptuneMemory", task_data={"title": "t"},
                    session_id="session/s-NotHex1234")
    assert calls[-1]["status"] == "failed" and "session file" in calls[-1]["outcome"]
    assert not (run / "neptune-memory-state" / "session-id").exists()


def test_missing_run_session_blocks_task_without_spawn(wl, tmp_path, monkeypatch):
    """no --session -> blocked, never a second mint."""
    run = tmp_path / "run"
    run.mkdir()
    calls = []
    monkeypatch.setattr(wl, "_run_dir", run)
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: calls.append(kw) or "{}")
    monkeypatch.setattr(wl.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawned")))
    for bad in (None, "", "not-a-session"):
        calls.clear()
        wl.execute_task("task/T-anon0003", agent="NeptuneMemory", task_data={"title": "t"},
                        session_id=bad)
        assert calls[-1]["status"] == "blocked" and "run session" in calls[-1]["outcome"], bad
        assert wl._dispatch_result == "blocked"
        assert not (run / "neptune-memory-state" / "session-id").exists()


# ── named dispatch (3b) ───────────────────────────────────────────────

class _AfterLink(Exception):
    pass


def _named(wl, tmp_path, monkeypatch, entry_extra):
    proj = tmp_path / "proj"
    proj.mkdir()
    entry = {"label": "agentx", "directory": str(proj), **entry_extra}  # live (not parked)
    calls, links, minted = [], [], []
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: calls.append(kw) or "{}")
    monkeypatch.setattr(wl, "_validate_project_dir", lambda d: str(proj))
    monkeypatch.setattr(wl, "_telem", lambda *a, **k: None)
    monkeypatch.setattr(wl, "_establish_provenance", lambda: (_ for _ in ()).throw(_AfterLink()))
    import neptune_memory.graph as g
    monkeypatch.setattr(g, "_link_session_to_task", lambda s, t: links.append((s, t)) or True)
    monkeypatch.setattr(g, "_resolve_id", lambda x: "https://g/" + x)
    monkeypatch.setattr(si, "mint_session_id", lambda: minted.append(1) or "session/s-mint0000")
    return entry, calls, links, minted


def test_named_dispatch_links_agent_session_never_mints(wl, tmp_path, monkeypatch):
    entry, calls, links, minted = _named(wl, tmp_path, monkeypatch,
                                         {"session_id": "session/s-agent001"})
    with pytest.raises(_AfterLink):        # link happens before the agent is engaged
        wl._dispatch_named_worker("task/T-named001", "agentx", entry)
    assert links == [("https://g/session/s-agent001", "https://g/task/T-named001")]
    assert not minted and not calls


@pytest.mark.parametrize("extra", [{}, {"session_id": "not-a-session"}])
def test_named_dispatch_without_valid_session_blocks(wl, tmp_path, monkeypatch, extra):
    entry, calls, links, _ = _named(wl, tmp_path, monkeypatch, extra)
    with pytest.raises(SystemExit):
        wl._dispatch_named_worker("task/T-named002", "agentx", entry)
    assert not links
    assert calls[-1]["status"] == "blocked" and "session_id" in calls[-1]["outcome"]



# --- Run dir only on the anonymous path (design 3a, NonAnonStateUntouched) ---

def _drive_main(wl, monkeypatch, tmp_path, assigned):
    """Run the REAL main() with the graph stubbed; stop at the dispatch point."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    task = "https://g/task/T-rundir01"
    brief = {"task": {"assigned_to": assigned}}
    monkeypatch.setattr(wl, "TaskGet", lambda **k: json.dumps(brief))
    monkeypatch.setattr(wl, "TaskUpdate", lambda **k: "{}")
    monkeypatch.setattr(wl, "_resolve_assignment",
                        lambda iri, name: (("agent-x", {"directory": str(tmp_path)}, None)
                                           if iri else (None, None, None)))

    def _named(*a, **k):
        raise SystemExit(0)

    def _anon(*a, **k):
        raise _Spawned()
    monkeypatch.setattr(wl, "_dispatch_named_worker", _named)
    monkeypatch.setattr(wl, "_effective_worker_cmd_override", lambda: "x")
    monkeypatch.setattr(wl, "_establish_provenance", lambda: None)
    monkeypatch.setattr(wl, "execute_task", _anon)
    monkeypatch.setattr(wl, "_is_task_terminal", lambda t: True)
    monkeypatch.setattr(sys, "argv", ["worker-loop", "--task", task,
                                      "--session", "session/s-0123456789ab"])
    try:
        wl.main()
    except SystemExit:
        pass
    from neptune_memory import dispatch
    root = dispatch.run_root()
    return sorted(p for p in root.rglob("*") if p.is_dir()) if root.exists() else []


def test_named_dispatch_creates_no_run_dir(wl, monkeypatch, tmp_path):
    dirs = _drive_main(wl, monkeypatch, tmp_path,
                       [{"id": "actor/AG-1", "name": "agent-x"}])
    assert dirs == []
    assert wl._run_dir is None


def test_anonymous_dispatch_creates_run_dir(wl, monkeypatch, tmp_path):
    _drive_main(wl, monkeypatch, tmp_path, [])
    assert wl._run_dir is not None and wl._run_dir.is_dir()
    assert wl._run_dir.name.endswith(".0123456789ab")
    assert (wl._run_dir / "task").read_text() == "https://g/task/T-rundir01"


def test_missing_session_blocks_and_names_supervisor_restart(wl, tmp_path, monkeypatch):
    """USI r16 MUST 2: no --session (a 2.41.18 supervisor) blocks the task,
    never mints, and the outcome names the fix."""
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(wl, "_run_dir", run)
    monkeypatch.setattr(wl, "_INSTALL_DIR", _install(tmp_path))
    calls, minted = [], []
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: calls.append(kw) or "{}")
    monkeypatch.setattr(wl, "_is_task_terminal", lambda t: False)
    monkeypatch.setattr(wl, "_build_prompt", lambda t, a, after_crash=False: "prompt")
    monkeypatch.setattr(si, "mint_session_id", lambda: minted.append(1) or "session/s-mint0000")
    monkeypatch.setattr(wl.subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(_Spawned()))
    wl.execute_task("task/T-nosess01", agent="NeptuneMemory",
                    task_data={"title": "t", "description": "d"}, session_id=None)
    assert not minted
    assert calls[-1]["status"] == "blocked"
    assert calls[-1]["outcome"] == wl.MISSING_SESSION_OUTCOME
    assert ("supervisor predates USI 2.41.19: restart the supervisor, then retry"
            in calls[-1]["outcome"])
