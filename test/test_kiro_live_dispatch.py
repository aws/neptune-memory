#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration test — kiro-cli live dispatch: real kiro-cli agent in tmux.

Tests the full dispatch path with a real kiro-cli process:
1. Launch kiro-cli in a tmux pane (interactive, with MCP)
2. Dispatch task via supervisor → staging pool → paste instruction
3. Verify agent Claims, executes, and marks done
4. Verify mirror output visible in placeholder
5. Verify swap-back returns pane to work session
6. Verify ESC cancel marks blocked and agent handles it

Requires: tmux, Neptune container (local), kiro-cli binary, kiro auth token.

Usage (a pytest file; the __main__ block runs pytest on it):
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:PORT \
        python3 test/test_kiro_live_dispatch.py

The tmux / kiro-cli / script preconditions and the kiro-cli startup are a
module fixture: when they are not met both cases are reported SKIPPED (0
executed, which the R12 lane check fails on a lane that provides them).

Shard: 11 (needs_tmux + needs_neptune + supervisor + kiro_auth)
"""
import json, os, signal, subprocess, sys, tempfile, time, shutil

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_DIR)

# ── Safety: local graph only ────────────────────────────────────────
_graph_id = os.environ.get("NEPTUNE_GRAPH_ID", "")


def _fatal(msg):
    """A hard stop (exit 1), not a skip, before anything touches a graph."""
    print(f"FATAL: {msg}")
    if __name__ == "__main__":
        sys.exit(1)
    pytest.exit(msg, returncode=1)


if not _graph_id:
    _fatal("Set NEPTUNE_GRAPH_ID")
if _graph_id != "local":
    _fatal(f"NEPTUNE_GRAPH_ID must be 'local', got '{_graph_id}'")
_endpoint = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not _endpoint:
    _fatal("Set NEPTUNE_ANALYTICS_ENDPOINT_URL")

# ── Preconditions ───────────────────────────────────────────────────
def _check():
    errors = []
    r = subprocess.run(["tmux", "-V"], capture_output=True)
    if r.returncode != 0: errors.append("tmux not available")
    r = subprocess.run(["kiro-cli", "--version"], capture_output=True)
    if r.returncode != 0: errors.append("kiro-cli not available")
    for s in ["tmux-dispatch-task", "tmux-swap-back", "tmux-dispatch-placeholder"]:
        p = os.path.join(PROJECT_DIR, "bin", "tmux", s)
        if not os.access(p, os.X_OK): errors.append(f"Missing/not executable: {p}")
    if errors:
        print("SKIP: preconditions not met:")
        for e in errors: print(f"  - {e}")
        pytest.skip("preconditions not met: " + "; ".join(errors))  # Skip, not fail

import neptune_memory.bootstrap as _bs
from neptune_memory.server import (
    TaskCreate, TaskGet, TaskUpdate, ActorCreate, ScopeCreate,
)

# ── Constants ───────────────────────────────────────────────────────
SESSION = "kiro-live-integ"
AGENT_LABEL = "kiro-integ-agent"
PASS = FAIL = 0

def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        print(f"  ✓ {name}"); PASS += 1
    else:
        print(f"  ✗ {name}: {detail}"); FAIL += 1

#: The module's own tmux socket directory: test/conftest.py gives every test
#: a fresh TMUX_TMPDIR, so the server the fixture starts (with kiro-cli in it)
#: would not be the one a case's tmux calls or the supervisor reach.
TMUX_DIR = tempfile.mkdtemp(prefix="kiro-live-tmux-")
#: Seconds kiro-cli may take to reach its prompt (Fargate cold start is 50-60s).
KIRO_READY_TIMEOUT = 120


def _tmux_env():
    """os.environ with the module's tmux socket directory."""
    return {**os.environ, "TMUX_TMPDIR": TMUX_DIR}


def _cleanup():
    subprocess.run(["tmux", "kill-session", "-t", SESSION],
                   capture_output=True, timeout=10, env=_tmux_env())

def _submit_to_test_queue(task_id):
    """Write pending file to test dispatch queue (HOME=TMPDIR)."""
    import base64
    from urllib.parse import urlparse
    _parsed = urlparse(_endpoint)
    _host = _parsed.hostname or "localhost"
    _port = _parsed.port or 8182
    full_iri = f"http://{_host}:{_port}/task/{task_id}"
    filename = base64.urlsafe_b64encode(full_iri.encode()).decode().rstrip("=")
    pending_dir = os.path.join(TMPDIR, ".local", "share", "neptune-memory",
                               "dispatch", f"{_host}_{_port}", "pending")
    os.makedirs(pending_dir, exist_ok=True)
    fd = os.open(os.path.join(pending_dir, filename),
                 os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    # Clean staging sessions
    for i in range(8):
        subprocess.run(["tmux", "kill-session", "-t", f"{SESSION}-staging-{i}"],
                       capture_output=True, timeout=5, env=_tmux_env())

@pytest.fixture(scope="module", autouse=True)
def kiro_session():
    """Preconditions, graph actors, the tmux session and a started kiro-cli."""
    global TMPDIR, AGENT_DIR, ENV, SCOPE_ID, AGENT_IRI, sup_env
    _check()

    # ── Setup ───────────────────────────────────────────────────────────
    _cleanup()  # Clean any prior state

    scope_result = json.loads(ScopeCreate(name="kiro-integ-scope", kind="feature"))
    SCOPE_ID = scope_result.get("id", "").split("/")[-1]
    agent_result = json.loads(ActorCreate(kind="agent", name="kiro-integ-test-agent"))
    agent_iri = agent_result.get("id", "")
    if "/" in agent_iri:
        parts = agent_iri.rsplit("/", 2)
        AGENT_IRI = "/".join(parts[-2:]) if len(parts) >= 2 else agent_iri
    else:
        AGENT_IRI = agent_iri

    # Create tmux session and agent window
    subprocess.run(["tmux", "new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50"],
                   capture_output=True, timeout=10, env=_tmux_env())

    # Create workspace.json for supervisor
    TMPDIR = tempfile.mkdtemp(prefix="kiro-integ-")
    AGENT_DIR = os.path.join(TMPDIR, "agent-project")
    os.makedirs(AGENT_DIR, exist_ok=True)

    ws_path = os.path.join(TMPDIR, ".neptune-memory", "workspace.json")
    os.makedirs(os.path.dirname(ws_path), exist_ok=True)
    # The tasks are assigned to this agent, so the supervisor's named-agent
    # path (USI v10 3b, bin/worker-supervisor _lookup_named_session) needs the
    # entry's own session_id; without one it blocks the task with "has no
    # session_id in workspace.json". bin/setup fills it in on a real fleet;
    # here it is a fresh id in the launcher form (session_identity.
    # mint_session_id), as test_game_day_live_dispatch's _write_workspace_json.
    from neptune_memory.session_identity import mint_session_id
    with open(ws_path, "w") as f:
        json.dump({"windows": [{
            "label": AGENT_LABEL,
            "directory": AGENT_DIR,
            "agent_iri": AGENT_IRI,
            "session_id": mint_session_id(),
        }]}, f)

    # Environment for supervisor/worker
    ENV = _tmux_env()
    ENV["HOME"] = TMPDIR
    ENV["NEPTUNE_TMUX_SESSION"] = SESSION
    ENV["NEPTUNE_WORKER_MAX"] = "2"

    # Launch kiro-cli in the agent pane
    # Use --agent NeptuneMemory --trust-all-tools --require-mcp-startup
    # The agent will sit at a prompt, receive dispatched tasks via paste
    # Like every fleet launch, grant kiro's workspace trust to the run
    # directory first (features/v3-workspace-trust.md): without the record
    # kiro-cli V3 stops at "Trust this workspace?". Writer and kiro see the
    # same HOME, with KIRO_HOME unset on both sides (as test_110 does).
    home = os.environ.get("HOME") or os.path.expanduser("~")
    wenv = {k: v for k, v in os.environ.items() if k != "KIRO_HOME"}
    tr = subprocess.run([sys.executable, os.path.join(PROJECT_DIR, "bin", "tmux", "nm-run-state"),
                         "workspace-trust", "--dir", AGENT_DIR],
                        capture_output=True, text=True, timeout=30, env=wenv)
    assert tr.returncode == 0, f"workspace-trust rc={tr.returncode}: {tr.stderr[-500:]}"
    # Deploy the NeptuneMemory agent into the run directory, as every fleet
    # launch does (test_rooms_kiro_live's KIRO_CMD): without it `--agent
    # NeptuneMemory` has no config or MCP server to start.
    st = subprocess.run([sys.executable, os.path.join(PROJECT_DIR, "bin", "setup"),
                         "--graph-id", "local", "--no-slack-bridge", "--no-supervisor"],
                        cwd=AGENT_DIR, capture_output=True, text=True, timeout=300,
                        env={**wenv, "NEPTUNE_GRAPH_ID": _graph_id,
                             "NEPTUNE_ANALYTICS_ENDPOINT_URL": _endpoint})
    assert st.returncode == 0, f"bin/setup rc={st.returncode}: {(st.stderr or st.stdout)[-1500:]}"
    subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:", "-n", AGENT_LABEL,
                    "-e", f"HOME={home}",
                    f"cd {AGENT_DIR} && exec env -u KIRO_HOME kiro-cli chat --agent NeptuneMemory "
                    f"--trust-all-tools --require-mcp-startup"],
                   capture_output=True, timeout=10, env=_tmux_env())

    # Wait for kiro-cli to start (MCP server init)
    print("  Waiting for kiro-cli MCP startup...")
    kiro_ready = False
    cap_out = ""
    for i in range(KIRO_READY_TIMEOUT):
        time.sleep(1)
        r = subprocess.run(["tmux", "display-message", "-t", f"{SESSION}:={AGENT_LABEL}",
                            "-p", "#{pane_current_command}"],
                           capture_output=True, text=True, timeout=5, env=_tmux_env())
        cmd = r.stdout.strip()
        cap = subprocess.run(["tmux", "capture-pane", "-t", f"{SESSION}:={AGENT_LABEL}",
                              "-p", "-S", "-30"],
                             capture_output=True, text=True, timeout=5, env=_tmux_env())
        cap_out = cap.stdout
        full = subprocess.run(["tmux", "capture-pane", "-t", f"{SESSION}:={AGENT_LABEL}", "-p"],
                              capture_output=True, text=True, timeout=5, env=_tmux_env()).stdout
        # First launch in a fresh HOME: kiro-cli V2's V3 ease-in prompt and its
        # --trust-all-tools confirmation block the start until answered (as
        # test_rooms_kiro_live's wait_ready does: "Don't ask again" / "Yes,
        # and don't ask again", the third option, persist in HOME).
        if "Switch to V3 today" in full or "Yes, and don't ask again" in full:
            for k in ("Down", "Down", "Enter"):
                subprocess.run(["tmux", "send-keys", "-t", f"{SESSION}:={AGENT_LABEL}", k],
                               capture_output=True, timeout=5, env=_tmux_env())
                time.sleep(0.5)
            time.sleep(3)
            continue
        if cmd == "kiro-cli" and ("›" in cap_out or "ask a question" in cap_out):
            kiro_ready = True
            print(f"  kiro-cli ready ({i+1}s)")
            break
    if not kiro_ready:
        print(f"  SKIP: kiro-cli did not start within {KIRO_READY_TIMEOUT}s; pane:\n{cap_out[-1500:]}")
        _cleanup()
        shutil.rmtree(TMPDIR, ignore_errors=True)
        # The pane goes in the skip reason: pytest drops a skipped test's
        # captured output, so a print here never reaches the shard log.
        pytest.skip(f"kiro-cli did not start within {KIRO_READY_TIMEOUT}s; pane: "
                    + " | ".join(l for l in cap_out.splitlines() if l.strip())[-1200:])

    # Environment for the supervisor, shared by both cases
    sup_env = ENV.copy()
    sup_env["PATH"] = os.path.join(PROJECT_DIR, "bin", "tmux") + ":" + sup_env.get("PATH", "")

    print(f"\n  Kiro Live Dispatch Integration Tests")
    print(f"  {'='*50}\n")

    yield

    # ── Cleanup ─────────────────────────────────────────────────────────
    _cleanup()
    shutil.rmtree(TMPDIR, ignore_errors=True)
    shutil.rmtree(TMUX_DIR, ignore_errors=True)

    print(f"\n  {'='*50}")
    print(f"  Results: {PASS} passed, {FAIL} failed")
    print(f"  {'='*50}\n")


def _start_supervisor(tag):
    """Start bin/worker-supervisor; its stdout and stderr go to a file.

    --allow-local: the endpoint is a local container by rule (the module
    guard above), and without the flag the supervisor refuses to start
    (exit 2, bin/worker-supervisor _refuse_local_endpoint), as every other
    live dispatch test passes it. The output goes to a file, not a pipe
    nobody reads: a full pipe would stall the supervisor, and a startup
    refusal must reach the shard log (_supervisor_diag).
    """
    out_path = os.path.join(TMPDIR, f"supervisor-{tag}.out")
    out = open(out_path, "wb")
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.join(PROJECT_DIR, "bin", "worker-supervisor"),
             "--max-workers", "2", "--worker-agent", "NeptuneMemory",
             "--worker-options=--trust-all-tools", "--allow-local"],
            env=sup_env, stdout=out, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid)
    finally:
        out.close()  # the child holds its own descriptor
    return proc, out_path


def _is_telemetry(line):
    """True for an EMF telemetry record (a JSON object with "_aws")."""
    line = line.strip()
    if not line.startswith("{"):
        return False
    try:
        return "_aws" in json.loads(line)
    except ValueError:
        return False


def _supervisor_diag(proc, out_path, limit=60):
    """Print the supervisor's exit code, output and decision log tail.

    Called when a case fails, so the cause (a startup refusal, a blocked
    named dispatch, a launch error) is in the failure output instead of
    only "status stays backlog". EMF telemetry lines are dropped.
    """
    print(f"  [supervisor] returncode={proc.poll()}")
    try:
        with open(out_path, errors="replace") as f:
            lines = [l.rstrip() for l in f if l.strip() and not _is_telemetry(l)]
    except OSError as e:
        lines = [f"(output unreadable: {e})"]
    print(f"  [supervisor] output ({len(lines)} lines, last {limit}):")
    for l in lines[-limit:]:
        print(f"    {l}")
    # The supervisor's structured log: its override, else under its HOME
    # (TMPDIR), as bin/worker-supervisor _SUPERVISOR_LOG resolves it.
    log = (sup_env.get("NEPTUNE_MEMORY_SUPERVISOR_LOG")
           or os.path.join(TMPDIR, ".local", "share", "neptune-memory", "supervisor.jsonl"))
    try:
        with open(log, errors="replace") as f:
            events = [l.rstrip() for l in f if l.strip()]
    except OSError:
        events = []
    print(f"  [supervisor] {log} (last {min(limit, len(events))} of {len(events)}):")
    for l in events[-limit:]:
        print(f"    {l[:400]}")


def _stop_supervisor(proc):
    """SIGTERM the supervisor's process group; SIGKILL it after 10 s."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError): pass
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            continue


def _failures_during(case):
    """Run ``case`` and return how many check() failures it added."""
    before = FAIL
    case()
    return FAIL - before


def test_kld_happy_path():
    """KLD-01/02: dispatch -> kiro executes -> done, pane returns."""
    def case():
        global FAIL
        # ── KLD-01: Happy path — dispatch → kiro executes → done ───────────
        print("Happy path:")
        sup_proc = sup_out = None
        try:
            result = json.loads(TaskCreate(
                title="KLD-01: report current date",
                description="Run the `date` command and report the output. That is the entire task.",
                assigned_to=AGENT_IRI, scope_id=SCOPE_ID, priority="low"))
            task_id = result["id"].split("/")[-1]

            # Submit via test dispatch queue (can't use Submit() — it writes to real HOME)
            _submit_to_test_queue(task_id)

            # Launch supervisor for one tick
            failed_before = FAIL
            sup_proc, sup_out = _start_supervisor("kld01")

            # Poll for completion (up to 120s — kiro needs time to think)
            done = False
            for i in range(60):
                time.sleep(2)
                info = json.loads(TaskGet(task_id=task_id, mode="status"))
                status = (info.get("task") or {}).get("status", "")
                if status in ("done", "failed", "blocked"):
                    done = True
                    break

            outcome = (info.get("task") or {}).get("outcome", "")
            check("KLD-01: kiro-cli dispatched task completes",
                  done and status == "done",
                  f"status={status} outcome={outcome[:100]}")

            # Verify pane returned to work session
            pane_session = subprocess.run(
                ["tmux", "display-message", "-t", f"{SESSION}:={AGENT_LABEL}",
                 "-p", "#{session_name}"],
                capture_output=True, text=True, timeout=5, env=_tmux_env()).stdout.strip()
            check("KLD-02: pane returned to work session after completion",
                  pane_session == SESSION,
                  f"pane session={pane_session}")

            if FAIL > failed_before:
                _supervisor_diag(sup_proc, sup_out)
            # Kill supervisor
            _stop_supervisor(sup_proc)

        except Exception as e:
            print(f"  ✗ KLD-01/02: exception: {e}")
            FAIL += 2
            if sup_proc is not None:
                _supervisor_diag(sup_proc, sup_out)
                _stop_supervisor(sup_proc)

    assert _failures_during(case) == 0


def test_kld_esc_cancel():
    """KLD-03/04: dispatch -> ESC -> blocked."""
    def case():
        global FAIL
        # ── KLD-03: ESC cancel — dispatch → ESC → blocked ──────────────────
        print("\nESC cancel:")
        sup_proc = sup_out = None
        try:
            result = json.loads(TaskCreate(
                title="KLD-03: sleep 60 (ESC cancel test)",
                description="Sleep for 60 seconds. This task will be cancelled by ESC during execution.",
                assigned_to=AGENT_IRI, scope_id=SCOPE_ID, priority="low"))
            task_id_cancel = result["id"].split("/")[-1]

            # Restart supervisor
            failed_before = FAIL
            sup_proc, sup_out = _start_supervisor("kld03")

            _submit_to_test_queue(task_id_cancel)

            # Wait for dispatch (pane moves to staging)
            dispatched = False
            for i in range(30):
                time.sleep(1)
                ps = subprocess.run(
                    ["tmux", "display-message", "-t", f"{SESSION}:={AGENT_LABEL}",
                     "-p", "#{session_name}"],
                    capture_output=True, text=True, timeout=5, env=_tmux_env())
                if ps.returncode == 0 and ps.stdout.strip() != SESSION:
                    dispatched = True
                    break
                # Check if placeholder appeared (same label in work session)
                cap = subprocess.run(
                    ["tmux", "capture-pane", "-t", f"{SESSION}:={AGENT_LABEL}", "-p"],
                    capture_output=True, text=True, timeout=5, env=_tmux_env())
                if "[dispatch]" in cap.stdout:
                    dispatched = True
                    break

            if dispatched:
                # Wait a moment for agent to start working, then send ESC
                time.sleep(3)
                subprocess.run(["tmux", "send-keys", "-t", f"{SESSION}:={AGENT_LABEL}", "Escape"],
                               capture_output=True, timeout=5, env=_tmux_env())

                # Poll for blocked status
                cancelled = False
                for i in range(20):
                    time.sleep(1)
                    info = json.loads(TaskGet(task_id=task_id_cancel, mode="status"))
                    status = (info.get("task") or {}).get("status", "")
                    if status == "blocked":
                        cancelled = True
                        break

                outcome = (info.get("task") or {}).get("outcome", "")
                check("KLD-03: ESC cancel marks task blocked",
                      cancelled,
                      f"status={status} outcome={outcome[:100]}")
                check("KLD-04: cancel outcome mentions human/ESC",
                      "cancelled" in outcome.lower() or "esc" in outcome.lower(),
                      f"outcome={outcome[:100]}")
            else:
                print(f"  ✗ KLD-03: dispatch did not occur within 30s")
                print(f"  ✗ KLD-04: (skipped — dispatch failed)")
                FAIL += 2

            if FAIL > failed_before:
                _supervisor_diag(sup_proc, sup_out)
            # Kill supervisor
            _stop_supervisor(sup_proc)

        except Exception as e:
            print(f"  ✗ KLD-03/04: exception: {e}")
            FAIL += 2
            if sup_proc is not None:
                _supervisor_diag(sup_proc, sup_out)
                _stop_supervisor(sup_proc)

    assert _failures_during(case) == 0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
