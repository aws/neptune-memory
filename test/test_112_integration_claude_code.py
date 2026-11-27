#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration test — Claude Code: install the Claude Code target, run `claude -p`,
verify the hooks, the MCP tool call and the agent name.

The Claude Code twin of test_110_integration_kiro_cli.py. One sandbox install
(`bin/setup --target-type claude`) and two `claude -p --agent NeptuneMemory`
runs verify:
1. Setup writes the agent with its UserPromptSubmit and Stop hooks, and the
   project MCP server (.mcp.json) with NEPTUNE_MEMORY_AGENT_NAME=claude-code.
2. The MCP server starts and IBISCreateIssue writes to the graph; the audit
   entry for the call names claude-code as the caller.
   The Stop hook stages the turn's tool calls as ToolAction nodes.
3. The hooks capture the turn as an episode with prompt and response.

Claude Code calls Amazon Bedrock with the AWS credentials it finds (the
Fargate task role in CI). NM_CLAUDE_BEDROCK_REGION (default us-west-2) is the
Bedrock region. NM_CLAUDE_MODEL, when set, is passed as --model (a family
name such as opus, or a Bedrock model id); unset lets Claude Code pick its
own default model.

Usage:
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:<PORT> \
        python3 -m pytest test/test_112_integration_claude_code.py

A pytest file: collecting it needs no graph and no claude. The module fixture
fails every case (never skips) when the endpoint or graph id is not a local
test graph, or when the claude CLI is missing (this file runs only on
needs_claude shards). The three cases run in the script's order and share the
sandbox the first one installs.
"""
import gzip, json, os, signal, subprocess, sys, tempfile, shutil, time
from pathlib import Path

import pytest
import yaml

# Budget for one `claude -p` run. On Fargate the whole test (setup and both
# runs) takes about 27 s; kiro-cli alone needs 50-60 s to start there (test_110).
CLAUDE_TIMEOUT = 240

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)
_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")
# Bound by graph_env (the script set them at import time).
GRAPH_ID = CLAUDE = None
MODEL = os.environ.get("NM_CLAUDE_MODEL", "")
AGENT_IDENTITY = "claude-code"  # bin/setup CLAUDE_AGENT_IDENTITY

MEMORY = "http://aws.amazon.com/neptune/memory/vocab#"
DCTERMS = "http://purl.org/dc/terms/"

def _query(cypher, params=None):
    import boto3; from botocore.config import Config
    ckw = {}
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
    if ep: ckw["endpoint_url"] = ep
    c = boto3.Session(profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None, region_name="us-east-1").client("neptune-graph", config=Config(retries={"total_max_attempts": 1, "mode": "standard"}, read_timeout=None), **ckw)
    kw = {"graphIdentifier": GRAPH_ID, "queryString": cypher, "language": "OPEN_CYPHER"}
    if params: kw["parameters"] = params
    return json.loads(c.execute_query(**kw)["payload"].read()).get("results", [])

def _kill_group(pgid, sig=signal.SIGTERM):
    """Signal claude's process group (it runs in a session of its own, so the
    group id is its pid), including an MCP server or hook still running after
    claude exits. SIGTERM lets the server close its audit file."""
    try: os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError): pass

SANDBOX = CLAUDE_CONFIG = AUDIT_DIR = LOCAL_DIR = TMUX_DIR = None
BASE_ENV = SETUP_ENV = RUN_ENV = None
MARKER = f"integ-claude-{os.getpid()}-{int(time.time())}"


def _make_sandbox():
    """The script's import-time setup: temp folders and the run environments."""
    global SANDBOX, CLAUDE_CONFIG, AUDIT_DIR, LOCAL_DIR, TMUX_DIR
    global BASE_ENV, SETUP_ENV, RUN_ENV
    SANDBOX = tempfile.mkdtemp(prefix="nm-integ-claude-")
    # Claude Code runs the hooks of a project agent (<SANDBOX>/.claude/agents) only
    # in a folder the user has trusted, and `claude -p` cannot show the trust
    # prompt. A user accepts the prompt once; the test writes the same trust entry
    # into a Claude Code config folder of its own (CLAUDE_CONFIG_DIR), so the
    # caller's ~/.claude.json is not touched.
    CLAUDE_CONFIG = tempfile.mkdtemp(prefix="nm-integ-claude-config-")
    Path(CLAUDE_CONFIG, ".claude.json").write_text(json.dumps(
        {"projects": {os.path.realpath(SANDBOX): {"hasTrustDialogAccepted": True}}}))
    # The audit log, episodes, tool events and token log of the `claude` runs go
    # to temp folders, and their hooks send episodes to a socket where no daemon
    # listens. HOME is the caller's, as in test_110: setup adds its defaults to
    # ~/.neptune-memory/config.yaml, and the hooks write graph-health.json,
    # steering-audit.jsonl and telemetry under HOME, as any session does.
    AUDIT_DIR = tempfile.mkdtemp(prefix="nm-integ-claude-audit-")
    LOCAL_DIR = tempfile.mkdtemp(prefix="nm-integ-claude-local-")
    # tmux: a folder of the test's own, with no server in it (see BASE_ENV).
    TMUX_DIR = tempfile.mkdtemp(prefix="nm-integ-claude-tmux-")

    # The agent name must come from setup's default, not from the caller's shell.
    # No TMUX or TMUX_PANE, and TMUX_TMPDIR names the test's own folder (as the
    # conftest fixture _no_real_tmux_server does for the pytest suites): run from a
    # tmux pane, the hooks would otherwise reach the caller's tmux server (the turn
    # owner, the pane colour, the bell), with TMUX unset too through the PID walk
    # on the default socket. The folder must exist: tmux ignores a missing one.
    BASE_ENV = {k: v for k, v in os.environ.items()
                if k not in ("NEPTUNE_MEMORY_AGENT_NAME", "TMUX", "TMUX_PANE")}
    BASE_ENV.update({"NEPTUNE_GRAPH_ID": GRAPH_ID, "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
                     "TMUX_TMPDIR": TMUX_DIR,
                     "CLAUDE_CONFIG_DIR": CLAUDE_CONFIG, "NEPTUNE_MEMORY_AUDIT_DIR": AUDIT_DIR,
                     # For setup's `claude mcp` calls too, not only for `claude -p`:
                     # no update check and no non-essential traffic.
                     "DISABLE_AUTOUPDATER": "1", "DISABLE_UPDATES": "1",
                     "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    # Setup also runs the caller's episode-index daemon (one per user). It bakes
    # NEPTUNE_MEMORY_EPISODE_DIR and NEPTUNE_MEMORY_EPISODE_INDEX_SOCK into the
    # daemon's systemd or launchd unit, and restarts the daemon when that changes
    # the unit. So setup gets none of the temp folders, and NO_SYSTEMD/NO_LAUNCHD
    # keep it off the caller's unit. When no daemon answers on the caller's
    # socket, setup still starts one there (from the checkout's .venv) without a
    # supervisor, as setup does on a host without systemd or launchd. That daemon
    # keeps running after this test, with SETUP_ENV as its environment.
    SETUP_ENV = {**BASE_ENV, "NEPTUNE_MEMORY_NO_SYSTEMD": "1", "NEPTUNE_MEMORY_NO_LAUNCHD": "1"}
    RUN_ENV = {**BASE_ENV,
               "NEPTUNE_MEMORY_EPISODE_DIR": os.path.join(LOCAL_DIR, "episodes"),
               "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": os.path.join(LOCAL_DIR, "tool-events"),
               "XDG_STATE_HOME": os.path.join(LOCAL_DIR, "state"),
               "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": os.path.join(LOCAL_DIR, "no-daemon.sock")}


def _cleanup():
    for d in (SANDBOX, CLAUDE_CONFIG, AUDIT_DIR, LOCAL_DIR, TMUX_DIR):
        if d:
            shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target and the claude CLI, then make the sandbox.

    Fails (never skips): this file runs only on needs_claude shards, where the
    script failed too when claude was missing. os.environ, sys.path and
    graph.py's module caches are restored and the temp folders removed
    afterwards: another file may share the pytest process.
    """
    global GRAPH_ID, CLAUDE
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_112_integration_claude_code.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    claude = shutil.which("claude")
    if not claude:
        pytest.fail("claude CLI not on PATH (the CI image has it at /usr/local/bin/claude)",
                    pytrace=False)
    GRAPH_ID, CLAUDE = gid, claude
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    if HERE not in sys.path:
        sys.path.insert(0, HERE)   # _live_scope
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    try:
        _make_sandbox()
        yield
    finally:
        _cleanup()
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)


#: Claude Code's built-in tools, all switched off: the turns need none of them.
#: A tool named here is not offered to the model at all, in subagents too.
#: Names this Claude Code does not have are accepted and ignored, so the list
#: also covers older and newer releases; _check_tools fails the test when a
#: release offers a tool that is not on it.
CLAUDE_BUILTIN_TOOLS = [
    "Agent", "AskUserQuestion", "Bash", "BashOutput", "CronCreate", "CronDelete",
    "CronList", "Edit", "EnterPlanMode", "EnterWorktree", "ExitPlanMode",
    "ExitWorktree", "Glob", "Grep", "KillShell", "LS", "LSP", "ListAgents",
    "ListMcpResourcesTool", "Monitor", "MultiEdit", "NotebookEdit", "NotebookRead",
    "PowerShell", "Read", "ReadMcpResourceDirTool", "ReadMcpResourceTool",
    "ReportFindings", "ScheduleWakeup", "SendMessage", "Skill", "Task", "TaskCreate",
    "TaskGet", "TaskList", "TaskStop", "TaskUpdate", "TodoWrite", "ToolSearch",
    "WebFetch", "WebSearch", "Workflow", "Write",
]
_MCP_PREFIX = "mcp__neptune-memory__"

def _run_claude(prompt, allowed_tools=""):
    """One `claude -p` turn through the sandbox's NeptuneMemory agent.

    Locked down: no built-in tool is offered, and dontAsk denies every tool
    call not in allowed_tools (only NeptuneMemory MCP tools are left to ask
    for). The hooks and the MCP server run as usual."""
    env = {**RUN_ENV,
           "CLAUDE_CODE_USE_BEDROCK": "1",
           "AWS_REGION": os.environ.get("NM_CLAUDE_BEDROCK_REGION", "us-west-2")}
    cmd = [CLAUDE, "-p", "--agent", "NeptuneMemory",
           "--output-format", "stream-json", "--verbose",
           "--permission-mode", "dontAsk"]
    if MODEL:
        cmd += ["--model", MODEL]
    if allowed_tools:
        cmd += ["--allowedTools", allowed_tools]
    cmd += ["--disallowedTools", *CLAUDE_BUILTIN_TOOLS]
    # The prompt goes on stdin: --allowedTools and --disallowedTools take every
    # argument after them, so a prompt on the command line would be read as
    # one more tool name.
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=SANDBOX, env=env, start_new_session=True)
    print(f"    PID={proc.pid}")
    try:
        out, err = proc.communicate(input=prompt.encode(), timeout=CLAUDE_TIMEOUT)
    except subprocess.TimeoutExpired:
        print(f"    Timeout — killing PID {proc.pid}")
        _kill_group(proc.pid, signal.SIGKILL)
        out, err = proc.communicate(timeout=5)
    except BaseException:
        _kill_group(proc.pid, signal.SIGKILL)
        raise
    _kill_group(proc.pid)
    return proc.returncode, (out or b"").decode(), (err or b"").decode()

def _events(out):
    """The stream-json events of a run (one JSON object per line)."""
    events = []
    for line in out.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    return events

def _check_tools(out):
    """The run offered the model no tool but NeptuneMemory's MCP tools, in dontAsk."""
    init = next((e for e in _events(out)
                 if e.get("type") == "system" and e.get("subtype") == "init"), None)
    assert init is not None, "no init event in claude's stream-json output"
    # No list is no check: fail rather than pass a run whose tools are unknown.
    assert isinstance(init.get("tools"), list), "claude's init event has no tools list"
    extra = sorted(t for t in init["tools"] if not t.startswith(_MCP_PREFIX))
    assert not extra, (f"claude offered tools outside {_MCP_PREFIX}*: {extra}; "
                       "add them to CLAUDE_BUILTIN_TOOLS")
    assert init.get("permissionMode") == "dontAsk", init.get("permissionMode")

def _show(out, err):
    result = next((e.get("result") for e in reversed(_events(out))
                   if e.get("type") == "result"), None)
    print(f"    claude result (last 300): {str(result if result is not None else out)[-300:]}")
    if err:
        print(f"    claude stderr (last 500): {err[-500:]}")

def _delete_run(node_ids):
    """Delete what the run wrote: the nodes, the Sessions they belong to with
    their Interactions (graph.py _create_interaction_deferred), and the S3
    objects behind the nodes' content (S3 tiering, staged tool calls)."""
    ids = sorted({i for i in node_ids if i})
    if not ids:
        return
    sessions = [r["id"] for r in _query(
        f"MATCH (n)-[:`http://www.w3.org/ns/prov#wasGeneratedBy`]->(:`{MEMORY}Interaction`)"
        f"-[:`{DCTERMS}isPartOf`]->(s:`{MEMORY}Session`) WHERE n.id IN $ids "
        f"RETURN DISTINCT s.id AS id", {"ids": ids})]
    uris = [u for r in _query(
        f"MATCH (n) WHERE n.id IN $ids "
        f"RETURN n.`{DCTERMS}source` AS a, n.`{MEMORY}agentResponseUri` AS b", {"ids": ids})
        for u in (r.get("a"), r.get("b")) if isinstance(u, str) and u.startswith("s3://")]
    _query("MATCH (n) WHERE n.id IN $ids DETACH DELETE n", {"ids": ids})
    if sessions:
        _query(f"MATCH (i:`{MEMORY}Interaction`)-[:`{DCTERMS}isPartOf`]->(s:`{MEMORY}Session`) "
               f"WHERE s.id IN $sids DETACH DELETE i", {"sids": sessions})
        _query(f"MATCH (s:`{MEMORY}Session`) WHERE s.id IN $sids DETACH DELETE s",
               {"sids": sessions})
    if uris:
        import boto3
        s3 = boto3.Session(profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None,
                           region_name="us-east-1").client("s3")
        for uri in uris:
            bucket, _, key = uri[len("s3://"):].partition("/")
            s3.delete_object(Bucket=bucket, Key=key)

# ── Setup writes the Claude Code agent and the MCP server ──────────────────

def test_setup_writes_claude_code_agent_with_hooks_and_mcp_server_as_claude_code():
    """Setup writes the Claude Code agent with its hooks and the MCP server as claude-code"""
    r = subprocess.run(
        [sys.executable, os.path.join(PROJECT_DIR, "bin", "setup"), "--target", SANDBOX,
         "--target-type", "claude", "--graph-id", GRAPH_ID,
         "--no-supervisor", "--no-slack-bridge"],
        capture_output=True, text=True, env=SETUP_ENV, timeout=300)
    assert r.returncode == 0, f"bin/setup failed: {(r.stderr or r.stdout)[-500:]}"
    text = Path(SANDBOX, ".claude", "agents", "NeptuneMemory.md").read_text()
    front = yaml.safe_load(text.split("---\n", 2)[1])
    hooks = front.get("hooks") or {}
    assert "UserPromptSubmit" in hooks, "UserPromptSubmit hook missing"
    assert "Stop" in hooks, "Stop hook missing"
    server = json.loads(Path(SANDBOX, ".mcp.json").read_text())["mcpServers"]["neptune-memory"]
    assert server["env"]["NEPTUNE_GRAPH_ID"] == GRAPH_ID, server["env"]
    assert server["env"]["NEPTUNE_MEMORY_AGENT_NAME"] == AGENT_IDENTITY, server["env"]

# ── claude -p: MCP tool call ──────────────────────────────────────────

def _audit_entries(op, marker):
    """Local audit entries (neptune_memory/audit.py) for `op` whose request has `marker`.

    Both .jsonl and .jsonl.gz are read: the server compresses its .jsonl
    when it exits.
    """
    texts = []
    for p in Path(AUDIT_DIR).rglob("*.jsonl*"):
        try:
            if p.name.endswith(".jsonl"):
                texts.append(p.read_text(errors="replace"))
            elif p.name.endswith(".jsonl.gz"):
                with gzip.open(p, "rt", errors="replace") as f:
                    texts.append(f.read())
        except (OSError, EOFError):
            continue  # compressed and removed while being read
    found = []
    for text in texts:
        for line in text.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("op") == op and marker in json.dumps(entry.get("req")):
                found.append(entry)
    return found

def test_claude_mcp_starts_ibiscreateissue_writes_to_graph_as_claude_code():
    """claude: MCP starts, IBISCreateIssue writes to graph as claude-code"""
    from _live_scope import ensure_live_scope  # IBIS nodes need a scope
    code, out, err = _run_claude(
        f"Call the IBISCreateIssue tool with text '{MARKER}' and scope_id "
        f"'{ensure_live_scope(_query)}'. Return the JSON result.",
        allowed_tools="mcp__neptune-memory__IBISCreateIssue")
    rows, actions = [], []
    try:
        _check_tools(out)
        rows = _query(
            "MATCH (n:`https://vocab.methodandstructure.com/ibis#Issue`) "
            f"WHERE n.`{DCTERMS}description` CONTAINS $m RETURN n.id AS id",
            {"m": MARKER})
        actions = _query(
            f"MATCH (ep:`{MEMORY}Episode`) WHERE ep.`{DCTERMS}description` CONTAINS $m "
            f"OPTIONAL MATCH (ta:`{MEMORY}ToolAction`)-[:`{DCTERMS}isPartOf`]->(ep) "
            f"RETURN ep.id AS ep, ta.id AS ta, ta.`{DCTERMS}title` AS tool",
            {"m": MARKER})
        assert len(rows) >= 1, \
            f"IBISCreateIssue didn't write to graph (marker: {MARKER}, exit {code})"
        print(f"    MCP tool: ✓ (issue {rows[0]['id']})")
        entries = _audit_entries("IBISCreateIssue", MARKER)
        assert entries, "no audit entry for the IBISCreateIssue call"
        callers = sorted({e.get("caller") for e in entries})
        assert callers == [AGENT_IDENTITY], f"audit caller {callers}, want {AGENT_IDENTITY}"
        tools = [a["tool"] for a in actions if a.get("ta")]
        assert any("IBISCreateIssue" in (t or "") for t in tools), \
            f"no IBISCreateIssue ToolAction staged for the turn (tools: {tools})"
    except Exception:
        _show(out, err)
        raise
    finally:
        _delete_run([r["id"] for r in rows]
                    + [a.get(k) for a in actions for k in ("ep", "ta")])

# ── claude -p: hooks capture episode ──────────────────────────────────

ECHO_MARKER = f"echo-{MARKER}"

def test_claude_hooks_capture_episode_with_prompt_and_response():
    """claude: hooks capture episode with prompt and response"""
    code, out, err = _run_claude(
        f"Reply with exactly this phrase and nothing else: {ECHO_MARKER}")
    rows = []
    try:
        _check_tools(out)
        rows = _query(
            f"MATCH (e:`{MEMORY}Episode`) "
            f"WHERE e.`{DCTERMS}description` CONTAINS $m "
            f"OPTIONAL MATCH (ta:`{MEMORY}ToolAction`)-[:`{DCTERMS}isPartOf`]->(e) "
            f"RETURN e.id AS id, e.`{MEMORY}agentResponse` AS response, ta.id AS ta",
            {"m": ECHO_MARKER})
        assert len(rows) >= 1, \
            f"No episode captured for prompt containing '{ECHO_MARKER}' (exit {code})"
        assert rows[0]["response"], "Episode missing response"
        print(f"    Episode captured: ✓ ({rows[0]['id']})")
    except Exception:
        _show(out, err)
        raise
    finally:
        _delete_run([r.get(k) for r in rows for k in ("id", "ta")])

if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
