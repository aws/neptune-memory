#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration test — tooltrap: tool call capture as ToolAction Resources.

Tests the full pipeline: kiro-cli hooks → JSONL → stop hook → S3 + graph.
Verifies ToolAction nodes, chains (precededBy), chainHead, provenance,
and storage-mode gating (local vs both).

Requires kiro-cli with kiro_auth (shard 10) and Neptune sidecar.

Usage:
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:<port> \
        python3 -m pytest test/test_111_tooltrap_integration.py

A pytest file: collecting it needs no graph and no kiro-cli. Each @test case
of the former script is one pytest case, in the script's order. The module
fixture fails every case (never skips) when the endpoint or graph id is not a
local test graph, then deploys the shared sandbox.
"""
import json, os, signal, subprocess, sys, tempfile, shutil, time, glob, gzip
from datetime import datetime, timezone

import pytest

# kiro-cli cold start on Fargate 4-vCPU takes 50-60s (8s locally).
# This is the budget for proc.communicate() — kiro may already be running.
# See also: test_110_integration_kiro_cli.py, test_token_tracking.py.
KIRO_STARTUP_TIMEOUT = 120

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from neptune_memory.prompt_file import file_name as _prompt_file_name  # noqa: E402
#: The kiro-cli session id in T3.3/T3.4's stop input: it names the saved prompt
#: file, never the NeptuneMemory session (that comes from the run folder).
_KIRO_SID = "kiro-own-session-ignored"
#: Bound by graph_env (the script read it at import and exited when unset).
GRAPH_ID = None

MEMORY = "http://aws.amazon.com/neptune/memory/vocab#"
DCTERMS = "http://purl.org/dc/terms/"
PROV = "http://www.w3.org/ns/prov#"

from _live_scope import ensure_live_scope  # noqa: E402  (IBIS nodes need a scope)

def _query(cypher, params=None):
    import boto3; from botocore.config import Config
    ckw = {}
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
    if ep: ckw["endpoint_url"] = ep
    c = boto3.Session(
        profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None,
        region_name="us-east-1"
    ).client("neptune-graph",
             config=Config(retries={"total_max_attempts": 1, "mode": "standard"},
                           read_timeout=None), **ckw)
    kw = {"graphIdentifier": GRAPH_ID, "queryString": cypher, "language": "OPEN_CYPHER"}
    if params: kw["parameters"] = params
    return json.loads(c.execute_query(**kw)["payload"].read()).get("results", [])


def _kill_tree(pid):
    try: os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError): pass


def _cleanup_marker(marker):
    """Delete all graph nodes whose description or title contains marker."""
    for label in [f"{MEMORY}Episode", f"{MEMORY}ToolAction",
                  "https://vocab.methodandstructure.com/ibis#Issue"]:
        rows = _query(
            f"MATCH (n:`{label}`) "
            f"WHERE n.`{DCTERMS}description` CONTAINS $m "
            f"   OR n.`{DCTERMS}title` CONTAINS $m "
            f"RETURN n.id AS id", {"m": marker})
        for row in rows:
            _query("MATCH (n {id: $id}) DETACH DELETE n", {"id": row["id"]})


def _run_kiro(sandbox, prompt, trust_tools, env_override=None, timeout=KIRO_STARTUP_TIMEOUT):
    """Launch kiro-cli headlessly, return (stdout, stderr, returncode)."""
    env = {**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}
    if env_override:
        env.update(env_override)
    proc = subprocess.Popen(
        ["kiro-cli", "chat", "--agent", "NeptuneMemory", "--no-interactive",
         f"--trust-tools={trust_tools}", "--require-mcp-startup", prompt],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=sandbox, preexec_fn=os.setsid, env=env)
    try:
        stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        stdout_bytes, stderr_bytes = proc.communicate(timeout=5)
    finally:
        try: _kill_tree(proc.pid)
        except (ProcessLookupError, PermissionError): pass
    return (stdout_bytes.decode() if stdout_bytes else "",
            stderr_bytes.decode() if stderr_bytes else "",
            proc.returncode)


def _deploy_sandbox(sandbox):
    """Run bin/setup into sandbox directory."""
    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "bin", "setup"), "--target", sandbox, "--no-supervisor"],  # no cron/supervisor
        capture_output=True, text=True,
        env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
             "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"})
    assert r.returncode == 0, f"bin/setup failed: {r.stderr}"


def _wait_for_graph(marker, label, timeout=15, field="title"):
    """Poll graph for a node containing marker. Returns rows."""
    prop = f"{DCTERMS}{field}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = _query(
            f"MATCH (n:`{label}`) WHERE n.`{prop}` CONTAINS $m "
            f"RETURN n.id AS id", {"m": marker})
        if rows:
            return rows
        time.sleep(1)
    return []


# ── Sandbox setup ──────────────────────────────────────────────────────

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

# Bound by graph_env (the script set them at import).
SANDBOX = MARKER = None


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target is a local test graph, then run the script's setup:
    bin/setup into the shared sandbox. Every case fails (never skips) when
    the guard or the deploy fails, as the script stopped before any case.

    The sandbox is removed, and os.environ, sys.path and graph.py's module
    caches are restored afterwards: another file may share the pytest process.
    """
    global GRAPH_ID, SANDBOX, MARKER
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_111_tooltrap_integration.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    GRAPH_ID = gid
    SANDBOX = tempfile.mkdtemp(prefix="nm-tooltrap-integ-")
    MARKER = f"tooltrap-integ-{os.getpid()}-{int(time.time())}"
    print(f"Sandbox: {SANDBOX}")
    print(f"Marker: {MARKER}")
    try:
        try:
            _deploy_sandbox(SANDBOX)
        except AssertionError as e:
            pytest.fail(str(e), pytrace=False)

        # Verify tooltrap hooks registered
        with open(os.path.join(SANDBOX, ".kiro", "agents", "NeptuneMemory.json")) as f:
            agent = json.load(f)
        hooks = agent.get("hooks", {})
        has_tooltrap = any("tooltrap" in h.get("command", "").lower()
                            for phase in ("preToolUse", "postToolUse")
                            for h in hooks.get(phase, []))
        print(f"Tooltrap hooks registered: {has_tooltrap}")
        yield
    finally:
        shutil.rmtree(SANDBOX, ignore_errors=True)
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)


# ═══════════════════════════════════════════════════════════════════════
# Tier 1: Critical path — single tool, multi-tool chain, local mode
# ═══════════════════════════════════════════════════════════════════════

def test_T1_1_single_mcp_tool_call_creates_toolaction_in_graph_both_mode():
    # Old case: 'T1.1: Single MCP tool call creates ToolAction in graph (both mode)'
    marker = f"{MARKER}-t1-single"
    prompt = (f"Call IBISCreateIssue with text='{marker}' and scope_id='{ensure_live_scope(_query)}'. "
              f"Return only the issue ID, nothing else.")
    stdout, stderr, rc = _run_kiro(
        SANDBOX, prompt, "IBISCreateIssue,GraphSearch,GraphQuery",
        timeout=KIRO_STARTUP_TIMEOUT)

    # The stop hook should have created an Episode + ToolAction(s)
    time.sleep(3)  # allow stop hook to complete

    # Find ToolActions for this marker's episode
    rows = _query(
        f"MATCH (ep:`{MEMORY}Episode`) "
        f"WHERE ep.`{DCTERMS}description` CONTAINS $m "
        f"MATCH (ta:`{MEMORY}ToolAction`)-[:`{DCTERMS}isPartOf`]->(ep) "
        f"RETURN ta.id AS ta_id, ta.`{DCTERMS}title` AS tool, "
        f"       ep.id AS ep_id",
        {"m": marker})

    assert len(rows) >= 1, (
        f"No ToolActions found for episode with marker '{marker}'. kiro rc={rc}. "
        f"kiro stdout: {stdout[-200:]!r} kiro stderr: {stderr[-1500:]!r}")

    # At least one should be IBISCreateIssue
    tools = [r["tool"] for r in rows]
    has_issue_tool = any("IBISCreateIssue" in (t or "") for t in tools)
    assert has_issue_tool, f"No IBISCreateIssue ToolAction found. Tools: {tools}"

    print(f"    {len(rows)} ToolAction(s): {tools}")
    _cleanup_marker(marker)


def test_T1_2_multi_tool_chain_precededby_chainhead_both_mode():
    # Old case: 'T1.2: Multi-tool chain — precededBy + chainHead (both mode)'
    marker = f"{MARKER}-t1-chain"
    prompt = (f"First call ServerVersion. "
              f"Then call IBISCreateIssue with text='{marker}' and scope_id='{ensure_live_scope(_query)}'. "
              f"Return both results.")
    stdout, stderr, rc = _run_kiro(
        SANDBOX, prompt, "ServerVersion,IBISCreateIssue,GraphSearch,GraphQuery",
        timeout=KIRO_STARTUP_TIMEOUT)

    time.sleep(3)

    # Find ToolActions linked to this episode
    rows = _query(
        f"MATCH (ep:`{MEMORY}Episode`) "
        f"WHERE ep.`{DCTERMS}description` CONTAINS $m "
        f"MATCH (ta:`{MEMORY}ToolAction`)-[:`{DCTERMS}isPartOf`]->(ep) "
        f"OPTIONAL MATCH (ta)-[:`{MEMORY}precededBy`]->(prev) "
        f"RETURN ta.id AS ta_id, ta.`{DCTERMS}title` AS tool, "
        f"       prev.id AS prev_id "
        f"ORDER BY ta.`{DCTERMS}created`",
        {"m": marker})

    assert len(rows) >= 2, (
        f"Expected ≥2 ToolActions, got {len(rows)}. kiro rc={rc}. "
        f"kiro stdout: {stdout[-200:]!r} kiro stderr: {stderr[-1500:]!r}")

    # Verify chain: at least one TA has a precededBy edge
    has_chain = any(r["prev_id"] is not None for r in rows)
    assert has_chain, "No precededBy edges found — chain broken"

    # Verify chainHead on Episode
    ep_rows = _query(
        f"MATCH (ep:`{MEMORY}Episode`) "
        f"WHERE ep.`{DCTERMS}description` CONTAINS $m "
        f"MATCH (ep)-[:`{MEMORY}chainHead`]->(head) "
        f"RETURN head.id AS head_id",
        {"m": marker})
    assert len(ep_rows) == 1, f"Expected 1 chainHead, got {len(ep_rows)}"

    tools = [r["tool"] for r in rows]
    print(f"    {len(rows)} ToolActions: {tools}")
    print(f"    Chain: {sum(1 for r in rows if r['prev_id'])} precededBy edges")
    print(f"    ChainHead: {ep_rows[0]['head_id'].split('/')[-1]}")
    _cleanup_marker(marker)


def test_T1_3_local_mode_no_toolactions_in_graph():
    # Old case: 'T1.3: Local mode — no ToolActions in graph'
    marker = f"{MARKER}-t1-local"
    prompt = (f"Call ServerVersion. Report the version. "
              f"Include '{marker}' in your response.")

    # Deploy fresh sandbox with local mode
    local_sandbox = tempfile.mkdtemp(prefix="nm-tooltrap-local-")
    subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "bin", "setup"),
         "--target", local_sandbox, "--no-supervisor"],
        capture_output=True, text=True,
        env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
             "NEPTUNE_MEMORY_EPISODE_STORAGE": "local"})

    # No ToolActions should exist — query by time window starting AFTER
    # we launch the local-mode kiro (not 60s ago, which catches T1.2's
    # ServerVersion ToolAction from the previous both-mode test).
    _t13_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    stdout, stderr, rc = _run_kiro(
        local_sandbox, prompt, "ServerVersion",
        env_override={"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"})

    time.sleep(3)

    rows = _query(
        f"MATCH (ta:`{MEMORY}ToolAction`) "
        f"WHERE ta.`{DCTERMS}created` > $since "
        f"RETURN ta.id AS id",
        {"since": _t13_start})
    # Also verify no Episode was created in graph
    ep_rows = _query(
        f"MATCH (ep:`{MEMORY}Episode`) "
        f"WHERE ep.`{DCTERMS}created` > $since "
        f"AND ep.`{DCTERMS}description` CONTAINS $m "
        f"RETURN ep.id AS id",
        {"since": _t13_start, "m": marker})
    assert len(ep_rows) == 0, (
        f"Local mode should not create Episodes in graph, found {len(ep_rows)}")
    assert len(rows) == 0, (
        f"Local mode should not create ToolActions, found {len(rows)}")

    # Check that local episode file exists
    episode_dir = os.path.join(
        os.path.expanduser("~"), ".local", "share", "neptune-memory", "episodes")
    local_eps = glob.glob(os.path.join(episode_dir, "**", "*.jsonl*"), recursive=True)
    # Filter to recent files (last 60 seconds)
    recent = [f for f in local_eps
              if os.path.getmtime(f) > time.time() - 60]
    # At least one should be from our sandbox
    print(f"    No graph ToolActions: ✓")
    print(f"    Recent local episodes: {len(recent)}")

    shutil.rmtree(local_sandbox, ignore_errors=True)
    _cleanup_marker(marker)


# ═══════════════════════════════════════════════════════════════════════
# Tier 2: Multi-episode stitching
# ═══════════════════════════════════════════════════════════════════════

def test_T2_1_two_turns_episode_precededby_chain_independent_toolaction_chains():
    # Old case: 'T2.1: Two turns — Episode precededBy chain, independent ToolAction chains'
    marker1 = f"{MARKER}-t2-ep1"
    marker2 = f"{MARKER}-t2-ep2"

    # Turn 1
    prompt1 = (f"Call IBISCreateIssue with text='{marker1}' and scope_id='{ensure_live_scope(_query)}'. "
               f"Return only the issue ID.")
    stdout1, _, _ = _run_kiro(
        SANDBOX, prompt1, "IBISCreateIssue,GraphSearch,GraphQuery",
        timeout=KIRO_STARTUP_TIMEOUT)
    time.sleep(3)

    # Turn 2 (same sandbox = same session state)
    prompt2 = (f"Call IBISCreateIssue with text='{marker2}' and scope_id='{ensure_live_scope(_query)}'. "
               f"Return only the issue ID.")
    stdout2, _, _ = _run_kiro(
        SANDBOX, prompt2, "IBISCreateIssue,GraphSearch,GraphQuery",
        timeout=KIRO_STARTUP_TIMEOUT)
    time.sleep(3)

    # Find both Episodes
    ep_rows = _query(
        f"MATCH (ep:`{MEMORY}Episode`) "
        f"WHERE ep.`{DCTERMS}description` CONTAINS $m1 "
        f"   OR ep.`{DCTERMS}description` CONTAINS $m2 "
        f"OPTIONAL MATCH (ep)-[:`{MEMORY}precededBy`]->(prev_ep:`{MEMORY}Episode`) "
        f"RETURN ep.id AS id, ep.`{DCTERMS}description` AS desc, "
        f"       ep.`{DCTERMS}created` AS created, prev_ep.id AS prev_ep "
        f"ORDER BY ep.`{DCTERMS}created`",
        {"m1": marker1, "m2": marker2})

    assert len(ep_rows) >= 2, (
        f"Expected ≥2 Episodes, got {len(ep_rows)}. "
        f"stdout1: {stdout1[-100:]}, stdout2: {stdout2[-100:]}")

    # Each Episode should have its own ToolAction(s)
    for ep in ep_rows:
        ta_rows = _query(
            f"MATCH (ta:`{MEMORY}ToolAction`)"
            f"-[:`{DCTERMS}isPartOf`]->(ep {{id: $eid}}) "
            f"RETURN ta.id AS id, ta.`{DCTERMS}title` AS tool",
            {"eid": ep["id"]})
        marker_label = "ep1" if marker1 in (ep["desc"] or "") else "ep2"
        print(f"    {marker_label}: {len(ta_rows)} ToolAction(s)")

    # Check Episode chain (precededBy) — second episode should link to first
    # Note: this only works if both turns share the same session
    chained = [r for r in ep_rows if r["prev_ep"] is not None]
    if chained:
        print(f"    Episode chain: ✓ ({len(chained)} precededBy edges)")
    else:
        print(f"    Episode chain: no precededBy (may be different sessions)")

    _cleanup_marker(marker1)
    _cleanup_marker(marker2)


from _run_session import launcher_session  # noqa: E402  (USI 4b)
# ═══════════════════════════════════════════════════════════════════════
# Tier 3: Subprocess hook tests (no kiro-cli needed)
# ═══════════════════════════════════════════════════════════════════════

def test_T3_1_tooltrap_py_writes_jsonl_on_posttooluse_event():
    # Old case: 'T3.1: tooltrap.py writes JSONL on postToolUse event'
    marker = f"{MARKER}-t3-jsonl"
    # USI 4a: keyed by NeptuneMemory's session (the cwd's state file),
    # never the hook JSON's.
    session_id = "s-" + f"{os.getpid():012x}"
    tool_events_dir = tempfile.mkdtemp(prefix="nm-tooltrap-events-")
    run_dir = tempfile.mkdtemp(prefix="nm-tooltrap-run-")
    from neptune_memory.session_identity import write_session_file
    write_session_file(run_dir, f"session/{session_id}")

    event = {
        "hook_event_name": "postToolUse",
        "session_id": "kiro-own-session-ignored",
        "tool_name": f"TestTool-{marker}",
        "tool_input": {"query": marker},
        "tool_response": {"result": "ok"},
    }

    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "hooks", "tooltrap.py")],
        input=json.dumps(event),
        capture_output=True, text=True, timeout=10,
        cwd=run_dir,
        env={**os.environ,
             "NEPTUNE_GRAPH_ID": GRAPH_ID,
             "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": tool_events_dir})

    assert r.returncode == 0, f"tooltrap.py failed: {r.stderr}"

    # Find JSONL file
    jsonl_files = glob.glob(os.path.join(tool_events_dir, "**", "*.jsonl"),
                            recursive=True)
    assert len(jsonl_files) >= 1, (
        f"No JSONL files created in {tool_events_dir}. "
        f"stderr: {r.stderr}")

    # Verify content
    with open(jsonl_files[0]) as f:
        entry = json.loads(f.readline())
    assert entry["tool"] == f"TestTool-{marker}"
    assert entry["event"] == "postToolUse"
    assert entry["session"].rsplit("/", 1)[-1] == session_id, entry["session"]
    assert "output" in entry

    print(f"    JSONL written: {os.path.basename(jsonl_files[0])}")
    shutil.rmtree(tool_events_dir, ignore_errors=True)
    shutil.rmtree(run_dir, ignore_errors=True)


def test_T3_2_tooltrap_py_writes_nothing_without_a_neptunememory_session():
    # Old case: 'T3.2: tooltrap.py writes nothing without a NeptuneMemory session'
    event = {
        "hook_event_name": "postToolUse",
        "tool_name": "SomeTestTool",
        "tool_input": {},
        "tool_response": {"result": "ok"},
    }
    tool_events_dir = tempfile.mkdtemp(prefix="nm-tooltrap-nosession-")
    event["session_id"] = "kiro-own-session"   # must NOT be used (mutant H1)

    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "hooks", "tooltrap.py")],
        input=json.dumps(event),
        capture_output=True, text=True, timeout=10,
        cwd=tool_events_dir,        # no neptune-memory-state/ here -> no disk session
        env={**os.environ,
             # A stray legacy env var is IGNORED (file only).
             "NEPTUNE_MEMORY_SESSION_ID": "session/s-e0e000000003",
             "NEPTUNE_GRAPH_ID": GRAPH_ID,
             "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": tool_events_dir})

    assert r.returncode == 0, f"tooltrap.py should exit 0: {r.stderr}"

    jsonl_files = glob.glob(os.path.join(tool_events_dir, "**", "*.jsonl"),
                            recursive=True)
    assert len(jsonl_files) == 0, (
        f"Should not write JSONL without session_id, found {len(jsonl_files)}")

    print(f"    No JSONL written (correct): ✓")
    shutil.rmtree(tool_events_dir, ignore_errors=True)


def test_T3_3_stop_hook_creates_toolactions_from_jsonl_subprocess():
    # Old case: 'T3.3: stop hook creates ToolActions from JSONL (subprocess)'
    marker = f"{MARKER}-t3-stop"
    tool_events_dir = tempfile.mkdtemp(prefix="nm-tooltrap-stop-")
    cwd = tempfile.mkdtemp(prefix="nm-tooltrap-stop-cwd-")
    # USI 4a/4b: tooltrap keys JSONL by NeptuneMemory's session, which the
    # stop hook resolves from the launcher's file in cwd.
    session_id = launcher_session(cwd)
    prompt_dir = os.path.join(cwd, "neptune-memory-state", "default")
    os.makedirs(prompt_dir, exist_ok=True)

    # Write prompt file (simulates userPromptSubmit hook: named by the client's
    # session id in the hook input, which the stop event below sends too)
    prompt_data = {"prompt": f"test-prompt-{marker}", "context": []}
    with open(os.path.join(prompt_dir, _prompt_file_name({"session_id": _KIRO_SID})), "w") as f:
        json.dump(prompt_data, f)

    # Write JSONL files (simulates tooltrap.py)
    date_dir = os.path.join(tool_events_dir, GRAPH_ID, "testuser",
                            "testhost", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    os.makedirs(date_dir, exist_ok=True)
    safe_session = session_id[:32]
    jsonl_path = os.path.join(date_dir, f"testcwd_{safe_session}.jsonl")

    ts_base = int(time.time() * 1000)
    events = [
        {"ts": ts_base, "event": "postToolUse",
         "tool": f"Tool1-{marker}", "input": {"q": "a"},
         "output": {"success": True, "result": "ok1"},
         "session": session_id, "cwd": cwd},
        {"ts": ts_base + 1000, "event": "postToolUse",
         "tool": f"Tool2-{marker}", "input": {"q": "b"},
         "output": {"success": True, "result": "ok2"},
         "session": session_id, "cwd": cwd},
    ]
    with open(jsonl_path, "w") as f:
        for evt in events:
            f.write(json.dumps(evt) + "\n")

    # Invoke stop hook
    stop_event = {
        "hook_event_name": "stop",
        "cwd": cwd,
        "assistant_response": f"response-{marker}",
        "session_id": _KIRO_SID,
    }
    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "hooks", "stop")],
        input=json.dumps(stop_event),
        capture_output=True, text=True, timeout=30,
        env={**os.environ,
             "NEPTUNE_GRAPH_ID": GRAPH_ID,
             "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
             "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": tool_events_dir})

    assert r.returncode == 0, f"stop hook failed (rc={r.returncode}): {r.stderr}"

    # Verify ToolActions in graph
    ta_rows = _query(
        f"MATCH (ep:`{MEMORY}Episode`) "
        f"WHERE ep.`{DCTERMS}description` CONTAINS $m "
        f"MATCH (ta:`{MEMORY}ToolAction`)-[:`{DCTERMS}isPartOf`]->(ep) "
        f"OPTIONAL MATCH (ta)-[:`{MEMORY}precededBy`]->(prev) "
        f"RETURN ta.id AS id, ta.`{DCTERMS}title` AS tool, prev.id AS prev_id "
        f"ORDER BY ta.`{DCTERMS}created`",
        {"m": marker})

    assert len(ta_rows) >= 2, (
        f"Expected ≥2 ToolActions, got {len(ta_rows)}. "
        f"stderr: {r.stderr[-300:]}")

    # Verify chain
    has_chain = any(r["prev_id"] is not None for r in ta_rows)
    assert has_chain, "No precededBy chain found"

    # Verify JSONL consumed
    assert not os.path.exists(jsonl_path), "JSONL not consumed after staging"

    tools = [r["tool"] for r in ta_rows]
    print(f"    {len(ta_rows)} ToolActions: {tools}")
    print(f"    Chain: ✓, JSONL consumed: ✓")

    _cleanup_marker(marker)
    shutil.rmtree(tool_events_dir, ignore_errors=True)
    shutil.rmtree(cwd, ignore_errors=True)


def test_T3_4_wasgeneratedby_provenance_on_toolactions():
    # Old case: 'T3.4: wasGeneratedBy provenance on ToolActions'
    marker = f"{MARKER}-t3-prov"
    tool_events_dir = tempfile.mkdtemp(prefix="nm-tooltrap-prov-")
    cwd = tempfile.mkdtemp(prefix="nm-tooltrap-prov-cwd-")
    session_id = launcher_session(cwd)   # USI 4a/4b (see T3.3)
    prompt_dir = os.path.join(cwd, "neptune-memory-state", "default")
    os.makedirs(prompt_dir, exist_ok=True)

    with open(os.path.join(prompt_dir, _prompt_file_name({"session_id": _KIRO_SID})), "w") as f:
        json.dump({"prompt": f"prov-{marker}", "context": []}, f)

    # Write one tool event
    date_dir = os.path.join(tool_events_dir, GRAPH_ID, "testuser",
                            "testhost", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    os.makedirs(date_dir, exist_ok=True)
    jsonl_path = os.path.join(date_dir, f"testcwd_{session_id[:32]}.jsonl")
    with open(jsonl_path, "w") as f:
        f.write(json.dumps({
            "ts": int(time.time() * 1000), "event": "postToolUse",
            "tool": f"ProvTool-{marker}", "input": {},
            "output": {"ok": True}, "session": session_id, "cwd": cwd,
        }) + "\n")

    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "hooks", "stop")],
        input=json.dumps({"hook_event_name": "stop", "cwd": cwd,
                          "assistant_response": f"resp-{marker}",
                          "session_id": _KIRO_SID}),
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
             "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
             "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": tool_events_dir})

    assert r.returncode == 0, f"stop hook failed: {r.stderr}"

    # Verify wasGeneratedBy
    rows = _query(
        f"MATCH (ep:`{MEMORY}Episode`) "
        f"WHERE ep.`{DCTERMS}description` CONTAINS $m "
        f"MATCH (ta:`{MEMORY}ToolAction`)-[:`{DCTERMS}isPartOf`]->(ep) "
        f"OPTIONAL MATCH (ta)-[:`{PROV}wasGeneratedBy`]->(int) "
        f"RETURN ta.id AS ta_id, int.id AS int_id",
        {"m": marker})

    assert len(rows) >= 1, f"No ToolActions found"
    assert rows[0]["int_id"] is not None, (
        "ToolAction missing wasGeneratedBy→Interaction provenance edge")

    print(f"    wasGeneratedBy: ✓ → {rows[0]['int_id'].split('/')[-1]}")
    _cleanup_marker(marker)
    shutil.rmtree(tool_events_dir, ignore_errors=True)
    shutil.rmtree(cwd, ignore_errors=True)


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
