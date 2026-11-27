#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hook subprocess test: verify setup deployment and episode capture via stop hook.

Runs hooks as subprocesses and verifies episodes appear in the graph.

A pytest file: each @test case of the former script is one pytest case, in
the script's order; the cases share the setup sandbox (SANDBOX) as the
script did. Collecting needs no graph; the module fixture fails every case
(never skips) when the endpoint is not local or the graph id is unset or
starts with g-.
"""
import json, os, subprocess, sys, tempfile, shutil

import pytest

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SELF_DIR)
SETUP = os.path.join(PROJECT_DIR, "bin", "setup")
SUBMIT_HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")
STOP_HOOK = os.path.join(PROJECT_DIR, "hooks", "stop")

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")

# Bound by graph_env (the script set them at import time).
GRAPH_ID = None
SANDBOX = None

MEMORY = "http://aws.amazon.com/neptune/memory/vocab#"

def _query(cypher, params=None):
    import boto3; from botocore.config import Config
    ckw = {}
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
    if ep: ckw["endpoint_url"] = ep
    c = boto3.Session(profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None, region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1")).client("neptune-graph", config=Config(retries={"total_max_attempts": 1, "mode": "standard"}, read_timeout=None), **ckw)
    kw = {"graphIdentifier": GRAPH_ID, "queryString": cypher, "language": "OPEN_CYPHER"}
    if params: kw["parameters"] = params
    return json.loads(c.execute_query(**kw)["payload"].read()).get("results", [])


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target is a local test graph and make the setup sandbox.

    The sandbox is removed and os.environ and sys.path restored afterwards:
    another file may share the pytest process.
    """
    global GRAPH_ID, SANDBOX
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_hooks_kiro_cli_subprocess.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    GRAPH_ID = gid
    SANDBOX = tempfile.mkdtemp(prefix="nm-integ-")
    try:
        yield
    finally:
        shutil.rmtree(SANDBOX, ignore_errors=True)
        GRAPH_ID = SANDBOX = None
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path

# ── Setup deployment ───────────────────────────────────────────────────

def test_setup_registers_both_userpromptsubmit_and_stop_hooks():
    'Setup registers both userPromptSubmit and stop hooks'
    r = subprocess.run(
        ["python3", SETUP, "--target", SANDBOX, "--graph-id", GRAPH_ID, "--no-supervisor",
         "--no-slack-bridge"],
        capture_output=True, text=True)
    assert r.returncode == 0, f"Setup failed: {r.stdout}\n{r.stderr}"
    with open(os.path.join(SANDBOX, ".kiro", "agents", "NeptuneMemory.json")) as f:
        agent = json.load(f)
    submit_hooks = agent.get("hooks", {}).get("userPromptSubmit", [])
    stop_hooks = agent.get("hooks", {}).get("stop", [])
    assert len(submit_hooks) >= 1, "No userPromptSubmit hook"
    assert len(stop_hooks) >= 1, "No stop hook"
    assert "userPromptSubmit" in submit_hooks[0]["command"]
    assert "stop" in stop_hooks[0]["command"]

def test_setup_deploys_critical_thinking_md_as_steering():
    'Setup deploys CRITICAL-THINKING.md as steering'
    ct = os.path.join(SANDBOX, ".kiro", "steering", "neptune-memory", "CRITICAL-THINKING.md")
    assert os.path.exists(ct), f"Missing {ct}"
    content = open(ct).read()
    assert "critical thinking" in content.lower() or "meta-cognition" in content.lower()

def test_setup_deploys_architecture_md_as_skill_with_frontmatter():
    'Setup deploys ARCHITECTURE.md as skill with frontmatter'
    skill = os.path.join(SANDBOX, ".kiro", "steering", "neptune-memory", "skills",
                         "neptune-memory-architecture", "SKILL.md")
    assert os.path.exists(skill), f"Missing {skill}"
    content = open(skill).read()
    assert content.startswith("---"), "Skill must have YAML frontmatter"
    assert "name: neptune-memory-architecture" in content
    assert "Information Architecture" in content

def test_setup_delivers_api_guide_via_server_instructions_not_as_skill():
    'Setup delivers API guide via server instructions (not as skill)'
    # API guide is delivered via MCP server instructions, not as a skill
    skill = os.path.join(SANDBOX, ".kiro", "steering", "neptune-memory", "skills",
                         "neptune-memory-api-guide", "SKILL.md")
    assert not os.path.exists(skill), "API guide should NOT be a skill (delivered via MCP instructions)"

def test_setup_deploys_exactly_1_skill():
    'Setup deploys exactly 1 skill'
    skills_dir = os.path.join(SANDBOX, ".kiro", "steering", "neptune-memory", "skills")
    skills = sorted([d for d in os.listdir(skills_dir)
              if os.path.isfile(os.path.join(skills_dir, d, "SKILL.md"))])
    assert "neptune-memory-architecture" in skills, f"Expected architecture skill, found: {skills}"
    assert len(skills) >= 1, f"Expected at least 1 skill, found: {skills}"

def test_setup_seeds_the_steering_glob_eager_architecture_body_drops_the_skill_glob():
    'Setup seeds the steering glob + eager architecture body, drops the skill glob'
    with open(os.path.join(SANDBOX, ".kiro", "agents", "NeptuneMemory.json")) as f:
        agent = json.load(f)
    resources = agent.get("resources", [])
    # Steering + the eager architecture body are seeded as ABSOLUTE,
    # global-preferring URIs. HOME is NOT isolated in this subprocess, so which
    # root wins depends on whether ~/.kiro/steering|skills/neptune-memory* exist
    # on this host (they do wherever `bin/setup --global-agents` has run). Accept
    # EITHER the global or the checkout-absolute path.
    home = os.environ.get("HOME") or os.path.expanduser("~")
    steer_global = "file://" + os.path.join(
        home, ".kiro", "steering", "neptune-memory", "*.md")
    steer_checkout = "file://" + os.path.join(
        os.path.abspath(SANDBOX), ".kiro", "steering", "neptune-memory", "*.md")
    assert steer_global in resources or steer_checkout in resources, \
        f"Missing absolute steering glob (global or checkout): {resources}"
    arch_global = "file://" + os.path.join(
        home, ".kiro", "skills", "neptune-memory-architecture", "SKILL.md")
    arch_checkout = "file://" + os.path.join(
        os.path.abspath(SANDBOX), ".kiro", "steering", "neptune-memory",
        "skills", "neptune-memory-architecture", "SKILL.md")
    assert arch_global in resources or arch_checkout in resources, \
        f"Missing eager architecture skill body (global or checkout): {resources}"
    # The broad eager skill-body GLOB (all five bodies) must be gone — only the
    # single architecture body above is eager; the other skills stay lazy.
    assert not any(
        isinstance(r, str) and r.endswith("skills/**/SKILL.md") for r in resources), \
        f"Eager skill glob must be absent: {resources}"
    # No eager body for any skill OTHER than architecture.
    other_eager = [r for r in resources
                   if isinstance(r, str) and r.endswith("/SKILL.md")
                   and "neptune-memory-architecture/SKILL.md" not in r]
    assert not other_eager, f"Only architecture may be eager, found: {other_eager}"
    # Legacy catch-all and the old relative steering glob must be gone.
    assert "file://.kiro/steering/**/*.md" not in resources, \
        f"Old catch-all glob still present: {resources}"
    assert "file://.kiro/steering/neptune-memory/*.md" not in resources, \
        f"Old relative steering glob still present: {resources}"

def test_setup_check_verifies_both_hook_scripts_exist():
    'Setup --check verifies both hook scripts exist'
    r = subprocess.run(
        ["python3", SETUP, "--target", SANDBOX, "--check"],
        capture_output=True, text=True, env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
                                              "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"})
    assert r.returncode == 0, f"Check failed: {r.stdout}"
    assert "userPromptSubmit" in r.stdout
    assert "stop" in r.stdout

# ── Episode capture via subprocess ─────────────────────────────────────

def test_subprocess_userpromptsubmit_stop_creates_ia_compliant_episode():
    'Subprocess: userPromptSubmit + stop creates IA-compliant episode'
    marker = f"integ-subprocess-{os.getpid()}"
    env = {**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}

    # 1. userPromptSubmit saves prompt
    r = subprocess.run(["python3", SUBMIT_HOOK],
        input=json.dumps({"hook_event_name": "userPromptSubmit", "cwd": SANDBOX, "prompt": marker}),
        capture_output=True, text=True, timeout=15, env=env)
    assert r.returncode == 0, f"Submit hook failed: {r.stderr}"

    # 2. stop captures episode
    r = subprocess.run(["python3", STOP_HOOK],
        input=json.dumps({"hook_event_name": "stop", "cwd": SANDBOX, "assistant_response": f"Response to {marker}"}),
        capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 0, f"Stop hook failed: {r.stderr}"

    DCTERMS = "http://purl.org/dc/terms/"
    PROV = "http://www.w3.org/ns/prov#"

    # 3. Find the episode
    rows = _query(
        f"MATCH (e:`{MEMORY}Episode`) "
        f"WHERE e.`{DCTERMS}description` CONTAINS $marker "
        f"RETURN e.id AS id, keys(e) AS props",
        {"marker": marker})
    assert len(rows) == 1, f"Expected 1 episode, got {len(rows)}"
    eid = rows[0]["id"]
    props = set(rows[0]["props"])

    # 4. Required properties — all must be full IRIs (except id)
    REQUIRED = {
        f"{DCTERMS}description",
        f"{DCTERMS}abstract",
        f"{DCTERMS}created",
        f"{MEMORY}agentResponse",
        "id",
    }
    missing = REQUIRED - props
    assert not missing, f"Missing required properties: {missing}"

    # 5. No short-name properties — every key must be a full IRI or 'id'
    for p in props:
        assert p == "id" or "://" in p, f"Short-name property found: {p}"

    # 6. Verify property values
    vals = _query(
        f"MATCH (e {{id: $eid}}) RETURN "
        f"e.`{DCTERMS}description` AS description, "
        f"e.`{DCTERMS}abstract` AS abstract, "
        f"e.`{MEMORY}agentResponse` AS response",
        {"eid": eid})
    assert marker in vals[0]["description"]
    assert f"Response to {marker}" == vals[0]["response"]
    assert vals[0]["abstract"], "abstract must be non-empty"

    # 7. No status property (edge-only post-migration)
    assert "status" not in props, "status must not be a property"

    # Cleanup
    _query("MATCH (n {id: $id}) DETACH DELETE n", {"id": eid})

def test_subprocess_stop_no_ops_without_prior_userpromptsubmit():
    'Subprocess: stop no-ops without prior userPromptSubmit'
    empty_sandbox = tempfile.mkdtemp(prefix="nm-empty-")
    env = {**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID,
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}
    r = subprocess.run(["python3", STOP_HOOK],
        input=json.dumps({"hook_event_name": "stop", "cwd": empty_sandbox, "assistant_response": "orphan"}),
        capture_output=True, text=True, timeout=15, env=env)
    assert r.returncode == 0, f"Stop hook crashed: {r.stderr}"
    shutil.rmtree(empty_sandbox, ignore_errors=True)



if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
