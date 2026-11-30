#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration test — parked agent session continuity via staging dispatch.

Verifies that sequential tasks dispatched to a parked agent share cumulative
session context (same process). Uses a token-holding mini agent:

  Task 1: instruction contains TOKEN=<random>. Agent stores in memory, marks done.
  Task 2: instruction says "recall token". Agent includes stored token in outcome.

If session continuity works: same process, token survives → task 2 outcome has it.
If cold restart: new process, token lost → task 2 outcome won't have it.

Requires: tmux, Neptune container (local). Does NOT require kiro-cli.

Usage:
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:PORT \
        python3 test/test_session_continuity.py

A pytest file: collecting it needs no graph and no tmux. The module fixture
fails every case (never skips) when the endpoint is not local or the graph
id is not 'local', skips when tmux reports an error (as the script did), and
then runs the script's setup. Each check() of the script is one case, in
order; SC-01..SC-04 share the dispatch results through module globals.
"""
import json, os, signal, subprocess, sys, tempfile, time, shutil, secrets

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

SESSION = "sc-integ"

#: Bound by graph_env / earlier cases (module globals in the script).
_graph_id = _endpoint = ""
TaskCreate = TaskGet = TaskUpdate = ActorCreate = ScopeCreate = Claim = None
SCOPE_ID = AGENT_IRI = TMPDIR = AGENT_DIR = None
pane_content = ""
agent_ready = False
TOKEN = None
DISPATCH_SCRIPT = SWAP_BACK_SCRIPT = None
dispatch_env = None
#: The module's own tmux socket directory: test/conftest.py gives every test
#: a fresh TMUX_TMPDIR, so a server the fixture starts is not the one a later
#: test's tmux calls (or the dispatch scripts) would reach.
TMUX_DIR = None
status1 = outcome1 = status2 = outcome2 = None
_failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name}: {detail}")
        _failures.append(f"{name}: {detail}")


def _assert_case():
    """Fail the current case if any of its check() calls failed."""
    bad = list(_failures)
    _failures.clear()
    if bad:
        pytest.fail("; ".join(bad), pytrace=False)


def _require_agent_ready():
    # The script exited after a failed SC-00 ("ABORT: agent not ready").
    if not agent_ready:
        pytest.fail("SC-00 failed: mini agent not ready, cannot continue", pytrace=False)


def _tmux_env():
    """os.environ with the module's tmux socket directory."""
    return {**os.environ, "TMUX_TMPDIR": TMUX_DIR} if TMUX_DIR else dict(os.environ)


def _cleanup():
    subprocess.run(["tmux", "kill-session", "-t", SESSION],
                   capture_output=True, timeout=10, env=_tmux_env())
    for i in range(8):
        subprocess.run(["tmux", "kill-session", "-t", f"{SESSION}-staging-{i}"],
                       capture_output=True, timeout=5, env=_tmux_env())

# ── Write the token-holding mini agent ───────────────────────────────
# This agent holds a token in memory across sequential task dispatches.
# It's pasted into a tmux pane and reads instructions from stdin.
MINI_AGENT_SC = '''\
#!/usr/bin/env python3
"""Token-holding mini agent for session continuity tests.

Stores TOKEN=xxx from task 1 description in memory. Returns it when
task 2 asks RECALL. Reads task description via TaskGet (real dispatch
path pastes "Execute task T-xxx", not the raw instruction).
"""
import json, os, re, sys, time
sys.path.insert(0, os.environ.get("NEPTUNE_PROJECT_ROOT", "."))
from neptune_memory.server import TaskUpdate, TaskGet

# Set process name in /proc/pid/comm (Linux only, best-effort)
try:
    import ctypes
    ctypes.CDLL("libc.so.6", use_errno=True).prctl(15, b"kiro-cli", 0, 0, 0)
except Exception:
    pass

_stored_token = None

def main():
    global _stored_token
    print("[sc-agent] ready", flush=True)
    print("\\u203a  ask a question or describe a task", flush=True)

    while True:
        try:
            line = input()
        except EOFError:
            break
        line = line.strip()
        if not line:
            continue

        print(f"[sc-agent] received: {line[:120]}", flush=True)
        match = re.search(r'(T-[0-9a-f]{8})', line)
        if not match:
            continue
        task_id = match.group(1)

        # Read task description from graph (real dispatch path)
        description = ""
        try:
            info = json.loads(TaskGet(task_id=task_id))
            description = (info.get("task") or {}).get("description", "")
            print(f"[sc-agent] task description: {description[:120]}", flush=True)
        except Exception as e:
            print(f"[sc-agent] TaskGet failed: {e}", flush=True)

        # Also check the pasted line itself (both paths work)
        combined = line + " " + description

        # Check for TOKEN= (task 1: store)
        tok_match = re.search(r'TOKEN=([A-Za-z0-9_-]+)', combined)
        if tok_match:
            _stored_token = tok_match.group(1)
            print(f"[sc-agent] stored token: {_stored_token}", flush=True)
            TaskUpdate(task_id=task_id, status="done",
                       outcome=f"Stored token {_stored_token}")
            print("\\u203a  ask a question or describe a task", flush=True)
            continue

        # Check for RECALL (task 2: return)
        if "RECALL" in combined.upper():
            if _stored_token:
                outcome = f"TOKEN={_stored_token}"
                print(f"[sc-agent] recalling: {outcome}", flush=True)
            else:
                outcome = "TOKEN=NONE (no token in memory — session continuity broken)"
                print(f"[sc-agent] no token stored!", flush=True)
            TaskUpdate(task_id=task_id, status="done", outcome=outcome)
            print("\\u203a  ask a question or describe a task", flush=True)
            continue

        # Default: just complete
        TaskUpdate(task_id=task_id, status="done",
                   outcome="Completed (no TOKEN or RECALL in instruction)")
        print("\\u203a  ask a question or describe a task", flush=True)

    print("[sc-agent] exiting", flush=True)

if __name__ == "__main__":
    main()
'''


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target and tmux, then run the script's setup: scope, agent,
    workspace.json, tmux session and the mini agent's window.

    os.environ, sys.path and graph.py's module caches are restored, the tmux
    sessions killed and the temp dir removed afterwards: another file may
    share the pytest process.
    """
    global _graph_id, _endpoint, TaskCreate, TaskGet, TaskUpdate, ActorCreate
    global ScopeCreate, Claim, SCOPE_ID, AGENT_IRI, TMPDIR, AGENT_DIR
    global pane_content, agent_ready, TOKEN, TMUX_DIR
    _endpoint = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not _endpoint or not any(h in _endpoint for h in _LOCAL_HOSTS):
        pytest.fail(f"test_session_continuity.py requires a local endpoint; got {_endpoint!r}",
                    pytrace=False)
    _graph_id = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not _graph_id:
        pytest.fail("Set NEPTUNE_GRAPH_ID", pytrace=False)
    if _graph_id != "local":
        pytest.fail(f"NEPTUNE_GRAPH_ID must be 'local', got '{_graph_id}'", pytrace=False)

    r = subprocess.run(["tmux", "-V"], capture_output=True)
    if r.returncode != 0:
        pytest.skip("tmux not available")

    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    try:
        import neptune_memory.bootstrap as _bs  # noqa: F401  (the script imported it)
        from neptune_memory import server as _s
        TaskCreate, TaskGet, TaskUpdate = _s.TaskCreate, _s.TaskGet, _s.TaskUpdate
        ActorCreate, ScopeCreate, Claim = _s.ActorCreate, _s.ScopeCreate, _s.Claim

        TMUX_DIR = tempfile.mkdtemp(prefix="sc-integ-tmux-")
        _cleanup()

        # ── Setup ────────────────────────────────────────────────────
        scope_result = json.loads(ScopeCreate(name="sc-integ-scope", kind="feature"))
        SCOPE_ID = scope_result.get("id", "").split("/")[-1]
        agent_result = json.loads(ActorCreate(kind="agent", name="sc-integ-agent"))
        agent_iri = agent_result.get("id", "")
        if "/" in agent_iri:
            parts = agent_iri.rsplit("/", 2)
            AGENT_IRI = "/".join(parts[-2:]) if len(parts) >= 2 else agent_iri
        else:
            AGENT_IRI = agent_iri

        TMPDIR = tempfile.mkdtemp(prefix="sc-integ-")
        AGENT_DIR = os.path.join(TMPDIR, "agent-project")
        os.makedirs(AGENT_DIR, exist_ok=True)

        # Write mini agent
        agent_script = os.path.join(AGENT_DIR, "sc_agent.py")
        with open(agent_script, "w") as f:
            f.write(MINI_AGENT_SC)
        os.chmod(agent_script, 0o755)

        # Write workspace.json with parked agent
        ws_path = os.path.join(TMPDIR, ".neptune-memory", "workspace.json")
        os.makedirs(os.path.dirname(ws_path), exist_ok=True)
        with open(ws_path, "w") as f:
            json.dump({"windows": [{
                "label": "sc-agent",
                "directory": AGENT_DIR,
                "agent_iri": AGENT_IRI,
                "parked": False,
                "agent": "NeptuneMemory",
            }]}, f)

        # Create tmux session
        subprocess.run(["tmux", "new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50"],
                       capture_output=True, timeout=10, env=_tmux_env())

        # Create a window with the mini agent running (simulating a live agent)
        agent_cmd = f"exec -a kiro-cli python3 {agent_script}"
        subprocess.run(
            ["tmux", "new-window", "-d", "-t", f"{SESSION}:", "-n", "sc-agent",
             f"cd {AGENT_DIR} && NEPTUNE_GRAPH_ID={_graph_id} "
             f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_endpoint} "
             f"NEPTUNE_PROJECT_ROOT={PROJECT_DIR} "
             f"{agent_cmd}"],
            capture_output=True, timeout=10, env=_tmux_env())

        # Wait for agent to be ready
        time.sleep(2)
        pane_content = subprocess.run(
            ["tmux", "capture-pane", "-t", f"{SESSION}:=sc-agent", "-p"],
            capture_output=True, text=True, timeout=5, env=_tmux_env()).stdout
        agent_ready = "›" in pane_content or "ready" in pane_content

        TOKEN = f"SCT-{secrets.token_hex(8)}"

        print(f"\n  Session Continuity Integration Tests")
        print(f"  {'='*50}\n")
        yield
    finally:
        _cleanup()
        if TMPDIR:
            shutil.rmtree(TMPDIR, ignore_errors=True)
        if TMUX_DIR:
            shutil.rmtree(TMUX_DIR, ignore_errors=True)
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)


def _dispatch_and_await(task_id, label, instruction_hint):
    """Dispatch via real tmux-dispatch-task, await completion, swap-back."""
    global DISPATCH_SCRIPT, SWAP_BACK_SCRIPT, dispatch_env
    if dispatch_env is None:
        DISPATCH_SCRIPT = os.path.join(PROJECT_DIR, "bin", "tmux", "tmux-dispatch-task")
        SWAP_BACK_SCRIPT = os.path.join(PROJECT_DIR, "bin", "tmux", "tmux-swap-back")
        dispatch_env = _tmux_env()
        dispatch_env.update({
            "NEPTUNE_GRAPH_ID": _graph_id,
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": _endpoint,
            "NEPTUNE_PROJECT_ROOT": PROJECT_DIR,
            "NEPTUNE_TMUX_SESSION": SESSION,
            "NEPTUNE_WORKER_PID": str(os.getpid()),
            "NEPTUNE_WORKER_MAX": "2",
        })

    # Claim task (backlog → active)
    Claim(task_id=task_id)

    # Dispatch via real script (live path — break-pane to staging)
    dr = subprocess.run(
        [DISPATCH_SCRIPT, "--label", label, "--task", task_id,
         "--session", SESSION],
        capture_output=True, text=True, timeout=30, env=dispatch_env)
    if dr.returncode != 0:
        return None, f"dispatch failed rc={dr.returncode}: {dr.stderr[:200]}"

    # Parse dispatch output
    staging_pane = staging_session = staging_slot = mirror_fifo = ""
    for line in dr.stdout.strip().split("\n"):
        if line.startswith("STAGING_PANE_ID="): staging_pane = line.split("=",1)[1]
        elif line.startswith("STAGING_SESSION="): staging_session = line.split("=",1)[1]
        elif line.startswith("STAGING_SLOT="): staging_slot = line.split("=",1)[1]
        elif line.startswith("MIRROR_FIFO="): mirror_fifo = line.split("=",1)[1]

    # Wait for task completion
    for _ in range(30):
        time.sleep(1)
        info = json.loads(TaskGet(task_id=task_id, mode="status"))
        status = (info.get("task") or {}).get("status", "")
        if status in ("done", "failed", "blocked"):
            break

    # Swap-back (return pane to work)
    if staging_pane:
        subprocess.run(
            [SWAP_BACK_SCRIPT,
             "--pane-id", staging_pane, "--label", label,
             "--session", SESSION,
             "--staging-session", staging_session or f"{SESSION}-staging-0",
             ] + (["--slot", staging_slot] if staging_slot else [])
              + (["--mirror-fifo", mirror_fifo] if mirror_fifo else []),
            capture_output=True, text=True, timeout=15, env=dispatch_env)

    outcome = (info.get("task") or {}).get("outcome", "")
    return status, outcome


def test_sc_00_mini_agent_started():
    check("SC-00: mini agent started",
          agent_ready,
          f"pane content: {pane_content[:100]}")
    _assert_case()


def test_sc_01_task_1_completed_store_token():
    global status1, outcome1
    _require_agent_ready()
    # ── Task 1: store token via real staging dispatch ────────────────
    r1 = json.loads(TaskCreate(
        title=f"SC-01: store token",
        description=f"Store TOKEN={TOKEN}",
        assigned_to=AGENT_IRI, scope_id=SCOPE_ID, priority="low"))
    task1_id = r1["id"].split("/")[-1]

    status1, outcome1 = _dispatch_and_await(task1_id, "sc-agent", "store")
    check("SC-01: task 1 completed (store token)",
          status1 == "done",
          f"status={status1} outcome={outcome1[:100]}")
    _assert_case()


def test_sc_02_task_1_outcome_confirms_token_stored():
    _require_agent_ready()
    if outcome1 is None:
        pytest.fail("SC-01 did not run its dispatch", pytrace=False)
    check("SC-02: task 1 outcome confirms token stored",
          TOKEN in (outcome1 or ""),
          f"outcome={outcome1[:100]}")
    _assert_case()


def test_sc_03_task_2_completed_recall_token():
    global status2, outcome2
    _require_agent_ready()
    if outcome1 is None:
        pytest.fail("SC-01 did not run its dispatch", pytrace=False)
    # ── Task 2: recall token via real staging dispatch ────────────────
    r2 = json.loads(TaskCreate(
        title=f"SC-03: recall token",
        description=f"RECALL the token from previous task",
        assigned_to=AGENT_IRI, scope_id=SCOPE_ID, priority="low"))
    task2_id = r2["id"].split("/")[-1]

    status2, outcome2 = _dispatch_and_await(task2_id, "sc-agent", "recall")
    check("SC-03: task 2 completed (recall token)",
          status2 == "done",
          f"status={status2} outcome={outcome2[:100]}")
    _assert_case()


def test_sc_04_task_2_outcome_contains_original_token():
    _require_agent_ready()
    if outcome2 is None:
        pytest.fail("SC-03 did not run its dispatch", pytrace=False)
    check("SC-04: task 2 outcome contains original token (session continuity)",
          TOKEN in (outcome2 or ""),
          f"Expected TOKEN={TOKEN} in outcome: {outcome2[:200]}")
    _assert_case()


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
