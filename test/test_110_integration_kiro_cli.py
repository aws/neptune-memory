#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration test — kiro-cli: launch kiro-cli, verify hooks + MCP tool call.

ONE kiro-cli launch verifies:
1. Both hooks registered (userPromptSubmit + stop)
2. MCP server starts (--require-mcp-startup)
3. Graph MCP tool call succeeds (IBISCreateIssue creates a node)

Usage:
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:PORT \
        python3 test/test_110_integration_kiro_cli.py

A pytest file: collecting it needs no graph and no kiro-cli. The module
fixture fails every case (never skips) when the endpoint is not local or the
graph id is unset or a g- graph, and creates the shared sandbox. Each @test
case of the script is one pytest case, in the same order.
"""
import json, os, signal, subprocess, sys, tempfile, shutil, time

import pytest

# kiro-cli cold start on Fargate 4-vCPU takes 50-60s (8s locally).
# This is the budget for proc.communicate() — kiro may already be running.
# See also: test_token_tracking.py, test_111_tooltrap_integration.py.
KIRO_STARTUP_TIMEOUT = 120

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
#: Bound by graph_env.
GRAPH_ID = None
SANDBOX = None

MEMORY = "http://aws.amazon.com/neptune/memory/vocab#"

from _run_session import launcher_session  # noqa: E402  (USI 4b)


def _query(cypher, params=None):
    import boto3; from botocore.config import Config
    ckw = {}
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
    if ep: ckw["endpoint_url"] = ep
    c = boto3.Session(profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None, region_name="us-east-1").client("neptune-graph", config=Config(retries={"total_max_attempts": 1, "mode": "standard"}, read_timeout=None), **ckw)
    kw = {"graphIdentifier": GRAPH_ID, "queryString": cypher, "language": "OPEN_CYPHER"}
    if params: kw["parameters"] = params
    return json.loads(c.execute_query(**kw)["payload"].read()).get("results", [])

from _live_scope import ensure_live_scope  # noqa: E402  (IBIS nodes need a scope)

def _kill_tree(pid):
    try: os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError): pass

@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target, then create the sandbox every case shares.

    os.environ and sys.path are restored and the sandbox removed afterwards:
    another file may share the pytest process.
    """
    global GRAPH_ID, SANDBOX
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_110_integration_kiro_cli.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    GRAPH_ID = gid
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    SANDBOX = tempfile.mkdtemp(prefix="nm-integ-kiro-")
    try:
        yield
    finally:
        shutil.rmtree(SANDBOX, ignore_errors=True)
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path


MARKER = f"integ-kiro-{os.getpid()}-{int(time.time())}"

# ── Setup registers both hooks ─────────────────────────────────────────

def test_setup_registers_both_userpromptsubmit_and_stop_hooks():
    """Setup registers both userPromptSubmit and stop hooks"""
    subprocess.run(["python3", os.path.join(PROJECT_DIR, "bin", "setup"), "--target", SANDBOX, "--no-supervisor"],
                   capture_output=True, text=True,
                   env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
                                              "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"})
    with open(os.path.join(SANDBOX, ".kiro", "agents", "NeptuneMemory.json")) as f:
        agent = json.load(f)
    hooks = agent.get("hooks", {})
    assert "userPromptSubmit" in hooks, "userPromptSubmit hook missing"
    assert "stop" in hooks, "stop hook missing"

# ── Two-hook episode capture (subprocess, no kiro-cli) ─────────────────

def test_two_hook_episode_capture():
    """Two-hook episode capture: userPromptSubmit saves prompt, stop writes episode"""
    cwd = os.path.join(SANDBOX, "hook-test")
    os.makedirs(cwd, exist_ok=True)
    launcher_session(cwd)   # USI 4b: the launcher writes the session file
    prompt_file = os.path.join(cwd, "neptune-memory-state", "default", "last-prompt.json")

    # 1. userPromptSubmit saves prompt
    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")],
        input=json.dumps({"hook_event_name": "userPromptSubmit", "cwd": cwd, "prompt": MARKER}),
        capture_output=True, text=True, timeout=10,
        env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
                                              "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"})
    assert r.returncode == 0, f"userPromptSubmit failed: {r.stderr}"
    assert os.path.exists(prompt_file), "Prompt file not created"
    with open(prompt_file) as f:
        saved = json.load(f)
    assert saved["prompt"] == MARKER, f"Wrong prompt saved: {saved}"

    # 2. stop reads prompt + writes episode
    response_text = f"resp-{MARKER}"
    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "hooks", "stop")],
        input=json.dumps({"hook_event_name": "stop", "cwd": cwd, "assistant_response": response_text}),
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
                                              "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"})
    assert r.returncode == 0, f"stop hook failed: {r.stderr}"

    # 3. Prompt file consumed
    assert not os.path.exists(prompt_file), "Prompt file not consumed"

    # 4. Episode in graph with both prompt and response
    rows = _query(
        f"MATCH (e:`{MEMORY}Episode`) WHERE e.`http://purl.org/dc/terms/description` = $m "
        f"RETURN e.id AS id, e.`http://purl.org/dc/terms/description` AS description, "
        f"e.`{MEMORY}agentResponse` AS response",
        {"m": MARKER})
    assert len(rows) == 1, f"Expected 1 episode, got {len(rows)}"
    assert rows[0]["description"] == MARKER
    assert rows[0]["response"] == response_text

    # Cleanup
    _query("MATCH (n {id: $id}) DETACH DELETE n", {"id": rows[0]["id"]})

# ── kiro-cli launch: MCP tool call ────────────────────────────────────

def test_kiro_cli_mcp_starts_ibiscreateissue_writes_to_graph():
    """kiro-cli: MCP starts, IBISCreateIssue writes to graph"""
    proc = subprocess.Popen(
        ["kiro-cli", "chat", "--agent", "NeptuneMemory", "--no-interactive",
         "--trust-tools=IBISCreateIssue,GraphSearch,GraphQuery", "--require-mcp-startup",
         f"Call IBISCreateIssue with text '{MARKER}' and scope_id '{ensure_live_scope(_query)}'. "
         "Return the JSON result."],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=SANDBOX, preexec_fn=os.setsid)
    print(f"    PID={proc.pid}")
    try:
        stdout_bytes, stderr_bytes = proc.communicate(timeout=KIRO_STARTUP_TIMEOUT)
    except subprocess.TimeoutExpired:
        print(f"    Timeout — killing PID {proc.pid}")
        _kill_tree(proc.pid)
        stdout_bytes, stderr_bytes = proc.communicate(timeout=5)
        stderr_text = stderr_bytes.decode() if stderr_bytes else ""
        if stderr_text:
            print(f"    kiro-cli stderr (last 500): {stderr_text[-500:]}")

    stdout_text = stdout_bytes.decode() if stdout_bytes else ""
    rows = _query(
        "MATCH (n:`https://vocab.methodandstructure.com/ibis#Issue`) "
        "WHERE n.`http://purl.org/dc/terms/description` CONTAINS $m RETURN n.id AS id",
        {"m": MARKER})
    if not rows:
        print(f"    kiro-cli stdout (last 300): {stdout_text[-300:]}")
        stderr_text = stderr_bytes.decode() if stderr_bytes else ""
        if stderr_text:
            print(f"    kiro-cli stderr (last 500): {stderr_text[-500:]}")
    assert len(rows) >= 1, f"IBISCreateIssue didn't write to graph (marker: {MARKER})"
    print(f"    MCP tool: ✓ (issue {rows[0]['id']})")

    for row in rows:
        _query("MATCH (n {id: $id}) DETACH DELETE n", {"id": row["id"]})
    try: _kill_tree(proc.pid)
    except (ProcessLookupError, PermissionError): pass

# ── kiro-cli: hooks capture episode ───────────────────────────────────
# This test does its own sandbox deployment to be fully self-contained.
# It runs bin/setup, verifies the deploy, launches kiro-cli, and checks
# that the hooks captured the episode in the graph.

ECHO_MARKER = f"echo-{MARKER}"

def test_kiro_cli_hooks_capture_episode_with_prompt_and_response():
    """kiro-cli: hooks capture episode with prompt and response"""
    # 1. Sandbox deploy — run bin/setup with test graph env
    # The episode is read from the graph below, so the hooks must store it
    # there: the stop hook's default storage is local JSONL only.
    setup_env = {**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
                 "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}
    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "bin", "setup"), "--target", SANDBOX, "--no-supervisor"],
        capture_output=True, text=True, env=setup_env)
    assert r.returncode == 0, f"bin/setup failed: {r.stderr}"

    # 2. Verify agent config deployed with correct hooks
    agent_path = os.path.join(SANDBOX, ".kiro", "agents", "NeptuneMemory.json")
    assert os.path.exists(agent_path), "Agent config not deployed"
    with open(agent_path) as f:
        agent = json.load(f)
    hooks = agent.get("hooks", {})
    assert "userPromptSubmit" in hooks, "userPromptSubmit hook missing from deployed config"
    assert "stop" in hooks, "stop hook missing from deployed config"
    print(f"    Sandbox deployed: ✓")

    # 3. Launch kiro-cli — real turn through deployed agent
    prompt = f"Reply with exactly this phrase and nothing else: {ECHO_MARKER}"
    proc = subprocess.Popen(
        ["kiro-cli", "chat", "--agent", "NeptuneMemory", "--no-interactive",
         "--trust-tools=", "--require-mcp-startup", prompt],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=SANDBOX, env=setup_env, preexec_fn=os.setsid)
    print(f"    PID={proc.pid}")
    try:
        stdout_bytes, stderr_bytes = proc.communicate(timeout=KIRO_STARTUP_TIMEOUT)
    except subprocess.TimeoutExpired:
        print(f"    Timeout — killing PID {proc.pid}")
        _kill_tree(proc.pid)
        stdout_bytes, stderr_bytes = proc.communicate(timeout=5)
        stderr_text = stderr_bytes.decode() if stderr_bytes else ""
        if stderr_text:
            print(f"    kiro-cli stderr (last 500): {stderr_text[-500:]}")

    # 4. Verify episode captured in graph
    DCTERMS = "http://purl.org/dc/terms/"
    rows = _query(
        f"MATCH (e:`{MEMORY}Episode`) "
        f"WHERE e.`{DCTERMS}description` CONTAINS $m "
        f"RETURN e.id AS id, e.`{DCTERMS}description` AS prompt, "
        f"e.`{MEMORY}agentResponse` AS response",
        {"m": ECHO_MARKER})
    if not rows:
        stdout_text = stdout_bytes.decode() if stdout_bytes else ""
        print(f"    kiro-cli stdout (last 300): {stdout_text[-300:]}")
        stderr_text = stderr_bytes.decode() if stderr_bytes else ""
        if stderr_text:
            print(f"    kiro-cli stderr (last 500): {stderr_text[-500:]}")
    assert len(rows) >= 1, f"No episode captured for prompt containing '{ECHO_MARKER}'"
    assert rows[0]["prompt"] is not None, "Episode missing prompt"
    assert rows[0]["response"] is not None and len(rows[0]["response"]) > 0, "Episode missing response"
    print(f"    Episode captured: ✓ ({rows[0]['id']})")

    # Cleanup
    for row in rows:
        _query("MATCH (n {id: $id}) DETACH DELETE n", {"id": row["id"]})
    try: _kill_tree(proc.pid)
    except (ProcessLookupError, PermissionError): pass

# ── kiro-cli TUI: bell idle detection matches the real prompt ─────────
# bin/tmux/lib-pane-idle.sh reads a pane as idle only when kiro's input line
# is exactly its placeholder. If kiro rewords that prompt, no idle pane ever
# bells. Run the real check against a real interactive kiro-cli so the drift
# fails here.

def test_kiro_cli_tui_idle_prompt_reads_idle_to_lib_pane_idle():
    """kiro-cli TUI: idle prompt reads idle to lib-pane-idle.sh"""
    if shutil.which("tmux") is None:
        raise AssertionError("tmux not installed; this check needs a real TUI pane")
    lib = os.path.join(PROJECT_DIR, "bin", "tmux", "lib-pane-idle.sh")
    sess = f"nm-integ-tui-{os.getpid()}"
    # This test is a launcher: like every fleet launch it grants kiro's
    # workspace trust to its run directory first (features/v3-workspace-trust.md).
    # It also checks our record against real V3: a wrong record leaves the
    # pane at "Trust this workspace?" and the idle check below fails.
    rs = os.path.join(PROJECT_DIR, "bin", "tmux", "nm-run-state")
    # Writer and kiro must see the same policy home (design 6.3): the pane
    # inherits the tmux SERVER's environment, so pass HOME explicitly and
    # unset KIRO_HOME on both sides.
    home = os.environ.get("HOME") or os.path.expanduser("~")
    wenv = {k: v for k, v in os.environ.items() if k != "KIRO_HOME"}
    import importlib.machinery, importlib.util
    _ld = importlib.machinery.SourceFileLoader("_nm_rs_110", rs)
    _rsm = importlib.util.module_from_spec(importlib.util.spec_from_loader("_nm_rs_110", _ld))
    _ld.exec_module(_rsm)
    rec_dir = _rsm.trust_record_dir(_rsm._realpath_dir(SANDBOX), wenv)
    kiro_cmd = "exec env -u KIRO_HOME kiro-cli chat --v3 --agent NeptuneMemory --require-mcp-startup"

    def at_dialog(target):
        return subprocess.run(["bash", "-c", 'source "$1" && pane_at_trust_dialog "$2"',
                               "_", lib, target], capture_output=True, timeout=15).returncode == 0

    # Negative control (spec TR-O02/O03): kiro in a fresh dir with no record
    # must show the dialog; otherwise this kiro does not gate trust and the
    # trust assertion below proves nothing.
    ctl = tempfile.mkdtemp(prefix="nm-integ-trustctl-")
    ctl_sess = f"{sess}-ctl"
    gate = False
    try:
        subprocess.run(["tmux", "new-session", "-d", "-s", ctl_sess, "-x", "200", "-y", "50",
                        "-e", f"HOME={home}", "-c", ctl,
                        "exec env -u KIRO_HOME kiro-cli chat --v3"],
                       check=True, capture_output=True, timeout=10)
        end = time.time() + 60
        while time.time() < end and not gate:
            gate = at_dialog(f"{ctl_sess}:0.0")
            time.sleep(1)
    finally:
        r = subprocess.run(["tmux", "display-message", "-p", "-t", f"{ctl_sess}:0.0", "#{pane_pid}"],
                           capture_output=True, text=True, timeout=5)
        if r.stdout.strip().isdigit():
            _kill_tree(int(r.stdout.strip()))
        subprocess.run(["tmux", "kill-session", "-t", ctl_sess], capture_output=True, timeout=10)
        shutil.rmtree(_rsm.trust_record_dir(_rsm._realpath_dir(ctl), wenv), ignore_errors=True)
        shutil.rmtree(ctl, ignore_errors=True)
    if not gate:
        print("  !!! SKIP (trust assertion): kiro-cli --v3 showed no trust dialog in a fresh "
              "dir with no record; this kiro does not gate workspace trust, so the record "
              "is NOT verified against real kiro here !!!", flush=True)

    tr = subprocess.run([sys.executable, rs, "workspace-trust", "--dir", SANDBOX],
                        capture_output=True, text=True,
                        timeout=30, env=wenv)
    assert tr.returncode == 0, f"workspace-trust rc={tr.returncode}: {tr.stderr[-500:]}"
    subprocess.run(["tmux", "new-session", "-d", "-s", sess, "-x", "200", "-y", "50",
                    "-e", f"HOME={home}", "-c", SANDBOX, kiro_cmd],
                   check=True, capture_output=True, timeout=10)
    try:
        idle = False
        deadline = time.time() + KIRO_STARTUP_TIMEOUT
        dismissed = 0
        while time.time() < deadline:
            r = subprocess.run(["bash", "-c", 'source "$1" && _pane_is_idle "$2"',
                                "_", lib, f"{sess}:0.0"],
                               capture_output=True, timeout=15)
            if r.returncode == 0:
                idle = True
                break
            if gate and at_dialog(f"{sess}:0.0"):
                raise AssertionError("trust record not accepted by kiro: kiro-cli shows "
                                     f"'Trust this workspace?' for {SANDBOX} after "
                                     f"nm-run-state wrote {rec_dir}")
            # A fresh CI home gets kiro's one-time onboarding menus (V2 "Switch
            # to V3", V3 "upgrade agent configs") that fleet panes answered
            # long ago. Pick the menu's decline option; never the prompt.
            scr = subprocess.run(["tmux", "capture-pane", "-t", f"{sess}:0.0", "-p"],
                                 capture_output=True, text=True, timeout=5).stdout.splitlines()
            menu = [i for i, l in enumerate(scr) if l.strip().startswith("❯")]
            if menu and dismissed < 3:
                items = [l.strip().lstrip("❯").strip() for l in scr[menu[-1]:menu[-1] + 6] if l.strip()]
                pick = next((i for i, t in enumerate(items)
                             if t.startswith(("Not now", "Remind me later"))), None)
                if pick is not None:
                    subprocess.run(["tmux", "send-keys", "-t", f"{sess}:0.0"] + ["Down"] * pick + ["Enter"],
                                   capture_output=True, timeout=5)
                    dismissed += 1
                    time.sleep(2)
                    continue
            time.sleep(1)
        screen = subprocess.run(["tmux", "capture-pane", "-J", "-t", f"{sess}:0.0", "-p"],
                                capture_output=True, text=True, timeout=5).stdout
        tail = "\n".join(l for l in screen.splitlines() if l.strip())[-1200:]
        assert idle, ("kiro's idle prompt does not match _PANE_IDLE_PLACEHOLDER in "
                      f"lib-pane-idle.sh; screen:\n{tail}")
    finally:
        # kill-session only SIGHUPs kiro-cli; take its MCP children down too.
        r = subprocess.run(["tmux", "display-message", "-p", "-t", f"{sess}:0.0", "#{pane_pid}"],
                           capture_output=True, text=True, timeout=5)
        if r.stdout.strip().isdigit():
            _kill_tree(int(r.stdout.strip()))
        subprocess.run(["tmux", "kill-session", "-t", sess], capture_output=True, timeout=10)
        # The record is this test's own (a temp dir's hash): never leave it.
        shutil.rmtree(rec_dir, ignore_errors=True)

if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
