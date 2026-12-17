#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Real kiro-cli V3 canary: a parked named dispatch waits for the MCP
readiness marker before it sends the prompt.

Runs on the trusted-lane kiro shard. Built on test/_sess_integration.py:
a sandbox HOME with a private tmux server, an agent launched on V3
by tmux-window-create (bin/setup, `kiro-cli agent upgrade`, chat
--agent-engine v3) and parked; config.yaml supervisor.named_agent_engine is
v3; a task assigned to the agent is dispatched by the real worker-supervisor
(Claim + worker-loop + tmux-dispatch-task --parked, staging pane).

Checks, all on evidence the run leaves on disk:
  1. the dispatch launched kiro with --agent-engine v3 in the run dir;
  2. tmux-dispatch-task's readiness.jsonl has rc 0, engine v3, a measured
     MCP wait and the marker it matched (the marker wait ran and passed);
  3. that marker file is in <run dir>/neptune-memory-state/, so the
     staging-pane kiro started its neptune-memory server with cwd = the run
     dir (headless named dispatch, not just interactive), and its server and
     parent pids are the ones in the file;
  4. no dispatched user message is earlier than kiro's own neptune-memory
     mcp.connect.ok (from kiro's run logs) nor
     earlier than the marker file's mtime;
  5. the task ends done (the agent had its NeptuneMemory tools).
Prints the measured prompt and MCP waits.

Needs the Neptune sidecar (NEPTUNE_GRAPH_ID=local, local endpoint), kiro
auth and tmux.
"""
import glob
import json
import os
import secrets
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _sess_integration as S  # noqa: E402  (registers the cases; runs nothing)

CTX = "[13f V3 marker canary]"


def _v3_template():
    return (f"(export NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL={S.EP}"
            f" NEPTUNE_MEMORY_EPISODE_STORAGE=both && {S._setup_cmd(' --no-slack-bridge')};"
            f" kiro-cli agent upgrade .kiro/agents >/dev/null 2>&1;"
            f" kiro-cli chat --agent-engine v3 --agent ${{AGENT}} --trust-all-tools)")


def _set_named_engine_v3(sb):
    import yaml
    for p in {Path(sb.env()["NEPTUNE_MEMORY_HOME"]) / "config.yaml",
              sb.home / ".neptune-memory" / "config.yaml"}:
        doc = (yaml.safe_load(p.read_text()) if p.is_file() else None) or {}
        doc.setdefault("supervisor", {})["named_agent_engine"] = "v3"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(yaml.safe_dump(doc, sort_keys=False))
        os.chmod(p, 0o600)


def _ts(s):
    """ISO-8601 (kiro logs, messages.jsonl) -> epoch seconds, or None."""
    from datetime import datetime
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _user_messages_since(kiro_dir, t_start):
    out = []
    for f in glob.glob(str(kiro_dir / "sessions" / "*" / "sess_*" / "messages.jsonl")):
        for line in open(f, errors="replace"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if (ev.get("payload") or {}).get("type") == "user":
                t = _ts(ev.get("timestamp"))
                if t and t >= t_start:
                    out.append(t)
    return sorted(out)


def _connects_since(kiro_dir, t_start):
    out = []
    for f in glob.glob(str(kiro_dir / "logs" / "*" / "*.log")):
        for line in open(f, errors="replace"):
            if '"mcp.connect.ok"' in line and "neptune-memory" in line:
                try:
                    t = _ts(json.loads(line).get("timestamp"))
                except ValueError:
                    continue
                if t and t >= t_start:
                    out.append(t)
    return sorted(out)


def _canary():
    from neptune_memory.server import TaskCreate, TaskGet, ScopeCreate
    import signal
    import subprocess
    sb = S._kiro_sandbox()
    d = S._proj(sb, "p-13f")
    label = "V3M"
    agent = S._agent_iri(f"v3-marker-{secrets.token_hex(3)}")
    S._launch(sb, label, d, _v3_template())
    S._set_entry(sb, label, agent_iri=agent, agent="NeptuneMemory")
    S._wait_kiro_ready(sb, label)
    sb.run([str(S.BIN_TMUX / "tmux-window-park"), label], timeout=120)
    S.check(sb.entry(label).get("parked") is True, f"{CTX} tmux-window-park did not park")
    _set_named_engine_v3(sb)
    for m in (d / "neptune-memory-state").glob("mcp-ready.*"):
        print(f"    {CTX} marker from the interactive launch (stale for the dispatch): {m.name}")

    scope = json.loads(ScopeCreate(name=f"v3m-{secrets.token_hex(3)}", kind="feature"))["id"]
    task = json.loads(TaskCreate(
        title=f"13f V3 marker canary {label}", priority="low",
        scope_id=scope.rsplit("/", 1)[-1], assigned_to=agent,
        description="Mark this task done: call TaskUpdate with status 'done' and "
                    "outcome 'ok'. Do nothing else."))["id"]
    short = task.rsplit("/", 1)[-1]
    S._pending_file(sb, task)
    env = sb.env(NEPTUNE_GRAPH_ID="local", NEPTUNE_ANALYTICS_ENDPOINT_URL=S.EP,
                 NEPTUNE_TMUX_SESSION="work", NEPTUNE_WORKER_MAX="2")
    env["PATH"] = f"{S.BIN_TMUX}:{env['PATH']}"
    t_dispatch = time.time()
    log = open(sb.root / f"supervisor-{label}.log", "w")
    sup = subprocess.Popen(
        [S.PY, str(S.REPO / "bin" / "worker-supervisor"), "--max-workers", "2",
         "--worker-agent", "NeptuneMemory", "--worker-options=--trust-all-tools",
         "--allow-local"],
        env=env, stdout=log, stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    marker_seen = {}
    try:
        def _status():
            # Record live marker facts while the staging kiro runs.
            for m in (d / "neptune-memory-state").glob("mcp-ready.*"):
                if m.name not in marker_seen and m.stat().st_mtime >= t_dispatch:
                    try:
                        marker_seen[m.name] = (dict(l.split("=", 1) for l in m.read_text().split()),
                                               m.stat().st_mtime)
                    except (OSError, ValueError):
                        pass
            t = json.loads(TaskGet(task_id=task, mode="status")).get("task") or {}
            return t if t.get("status") in ("done", "failed", "blocked", "superseded") else None
        t = S._wait(_status, S.TURN_TIMEOUT, 2)
    finally:
        try:
            os.killpg(os.getpgid(sup.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        sup.wait(timeout=30)
        log.close()
    diag = f"\nsupervisor log tail:\n{S._supervisor_log(sb, label)}"

    # 1. V3 launch in the run dir
    argv = (sb.dump / "kiro-argv.log").read_text().splitlines()
    S.check(any(" :: chat" in l and "--agent-engine v3" in l and l.split(" :: ", 1)[0] == str(d)
                for l in argv[1:]), f"{CTX} no V3 dispatch launch in {d}: {argv}{diag}")
    S.check(not any(" :: chat" in l and "--agent-engine v2" in l for l in argv),
            f"{CTX} a V2 launch: {argv}")

    # 2. the marker wait ran and passed
    rl = sb.home / ".local" / "share" / "neptune-memory" / "dispatch" / "readiness.jsonl"
    recs = [json.loads(l) for l in rl.read_text().splitlines()] if rl.is_file() else []
    mine = [r for r in recs if r.get("task") == short]
    print(f"    {CTX} readiness records: {mine}")
    S.check(mine and mine[-1]["rc"] == 0 and mine[-1]["engine"] == "v3"
            and mine[-1]["mcp_s"] is not None and mine[-1]["marker"].startswith("mcp-ready."),
            f"{CTX} the V3 marker wait did not run and pass: {mine}{diag}")
    name = mine[-1]["marker"]

    # 3. cwd = run dir: the matched marker was written into this run dir
    S.check(name in marker_seen, f"{CTX} matched marker {name} not seen in "
            f"{d / 'neptune-memory-state'} (seen {sorted(marker_seen)}){diag}")
    fields, mtime = marker_seen[name]
    S.check(name == f"mcp-ready.{fields.get('server_pid')}", f"{CTX} {name}: {fields}")

    # 4. no prompt before the connect (kiro's own log) or before the marker
    kd = sb.home / ".kiro"
    users = _user_messages_since(kd, t_dispatch)
    connects = _connects_since(kd, t_dispatch)
    print(f"    {CTX} prompt wait {mine[-1]['prompt_s']} s, MCP wait {mine[-1]['mcp_s']} s; "
          f"first dispatched message {users[:1]}, neptune-memory mcp.connect.ok {connects[:1]}, "
          f"marker mtime {mtime:.3f}")
    S.check(users, f"{CTX} no dispatched user message in the V3 session{diag}")
    S.check(users[0] >= mtime, f"{CTX} prompt {users[0]:.3f} before the marker {mtime:.3f}")
    if connects:
        S.check(users[0] >= connects[0],
                f"{CTX} race: prompt {users[0]:.3f} < mcp.connect.ok {connects[0]:.3f}")
    else:
        print(f"    {CTX} kiro logged no neptune-memory mcp.connect.ok (its private log "
              f"format changed?); the marker comparison stands")

    # 5. the agent had its tools
    S.check(t and t.get("status") == "done", f"{CTX} task not done: {t}{diag}")
    print(f"    {CTX} PASS: V3 parked dispatch waited for {name} "
          f"(server {fields.get('server_pid')}, parent {fields.get('parent_pid')}) in the run dir")


KEY = "13f"
S.run_case("13f: real kiro V3 parked named dispatch waits for the MCP readiness marker", KEY)(
    S._graph_case(_canary))
CASES = [(name, fn) for name, key, fn in S.CASES if key == KEY]


@pytest.fixture(scope="module", autouse=True)
def sess_env():
    S._begin(only={KEY})
    # _begin gates only its own graph case keys; this canary writes to the
    # graph, so it checks the same preconditions (local sidecar, kiro, tmux)
    # and skips without them instead of using whatever graph the shell names.
    S._GRAPH_SKIP = S._graph_preconditions()
    try:
        yield
    finally:
        S._end()


@pytest.mark.parametrize("fn", [fn for _, fn in CASES], ids=[name for name, _ in CASES])
def test_gate(fn):
    if fn() == "SKIP":
        pytest.skip("the case's preconditions are not met here (see its output)")


def test_real_home_isolation():
    """Nothing the gate case ran wrote under the real HOME."""
    S._real_home_guard()


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases.
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
