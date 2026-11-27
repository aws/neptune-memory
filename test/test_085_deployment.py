#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deployment verification tests — bin/setup sandbox.

Verifies that bin/setup --target produces a correct, complete deployment:
- All 9 agent configs (1 primary + 8 subagents)
- Correct tool scoping per role
- No hooks on subagents
- Hook paths point at deployed copy
- Graph id baked into each per-agent MCP env (kiro-cli 2.26+ passes MCP servers only that env)
- _deploy_package copies correct files
- Steering and skills deployed
- publish-starter-kit dry-run produces correct order

A pytest file: collecting it needs no graph. Each @test case of the former
script is one pytest case, in the script's order. The module fixture fails
every case (never skips) when the endpoint or graph id is not a local test
graph, then runs bin/setup into the sandbox the cases read.
"""
import json, os, subprocess, sys, tempfile

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

# Bound by deploy_env (the script set these at import): the graph id, the
# sandbox bin/setup deployed to and that run's CompletedProcess.
GRAPH_ID = SANDBOX = AGENT_DIR = DEPLOY_DIR = r = None
DEPLOYED_EDITION = None
EXPECTED_EDITION_DOCS = []


@pytest.fixture(scope="module", autouse=True)
def deploy_env():
    """Check the target is a local test graph, then run the script's setup:
    bin/setup --target into a sandbox (it bootstraps the graph). Every case
    fails (never skips) when the guard or the deploy fails.

    The sandbox is removed, and os.environ, sys.path and graph.py's module
    caches are restored afterwards: another file may share the pytest process.
    """
    global GRAPH_ID, SANDBOX, AGENT_DIR, DEPLOY_DIR, r, DEPLOYED_EDITION, EXPECTED_EDITION_DOCS
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_085_deployment.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    GRAPH_ID = os.environ.get("NEPTUNE_GRAPH_ID", "local")
    SANDBOX = tempfile.mkdtemp(prefix="nm-deploy-test-")
    try:
        r = subprocess.run(
            ["python3", os.path.join(PROJECT_DIR, "bin", "setup"), "--target", SANDBOX, "--graph-id", GRAPH_ID,
             "--no-supervisor"],  # never install cron / start a supervisor
            capture_output=True, text=True,
            env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID})
        if r.returncode != 0:
            pytest.fail(f"Setup failed:\n{r.stdout}\n{r.stderr}", pytrace=False)
        AGENT_DIR = os.path.join(SANDBOX, ".kiro", "agents")
        DEPLOY_DIR = os.path.join(SANDBOX, "neptune-memory")
        DEPLOYED_EDITION = _deployed_edition()
        #: The edition's own docs are in the deploy only when it deployed that
        #: edition (the overlay stages them for amazon only, T149).
        EXPECTED_EDITION_DOCS = EDITION_DOCS if DEPLOYED_EDITION == "amazon" else []
        yield
    finally:
        import shutil
        shutil.rmtree(SANDBOX, ignore_errors=True)
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)


def _edition_deploy_names():
    """(docs, skill names) the tree's deploy overlay adds, if it has one.

    An internal tree's edition/deploy_overlay.py adds its own docs and
    on-demand skills to a deploy (E6); the public tree has no overlay and adds
    none. Read from the overlay, so this file names nothing of the edition's.
    """
    path = os.path.join(PROJECT_DIR, "edition", "deploy_overlay.py")
    if not os.path.isfile(path):
        return [], []
    import importlib.util
    spec = importlib.util.spec_from_file_location("_nm_test_deploy_overlay", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return list(getattr(mod, "DOCS", ())), [n for _, n, _ in getattr(mod, "STEERING_SKILLS", ())]


EDITION_DOCS, EDITION_SKILLS = _edition_deploy_names()


def _deployed_edition():
    """Edition setup stamped into the deploy (bin/setup _deployed_edition_of)."""
    import importlib.machinery
    import importlib.util as _ilu
    loader = importlib.machinery.SourceFileLoader(
        "nm_setup_edition", os.path.join(PROJECT_DIR, "bin", "setup"))
    spec = _ilu.spec_from_loader("nm_setup_edition", loader)
    mod = _ilu.module_from_spec(spec)
    loader.exec_module(mod)
    return mod._deployed_edition_of(DEPLOY_DIR)



# ── Package deployment ─────────────────────────────────────────────────

def test_01_deploy_package_neptune_memory_directory_exists():
    # Old case: '_deploy_package: neptune-memory/ directory exists'
    assert os.path.isdir(DEPLOY_DIR), f"Missing {DEPLOY_DIR}"

def test_02_deploy_package_contains_bin_neptune_memory_hooks_resources():
    # Old case: '_deploy_package: contains bin/, neptune_memory/, hooks/, resources/'
    for d in ["bin", "neptune_memory", "hooks", "resources"]:
        path = os.path.join(DEPLOY_DIR, d)
        assert os.path.isdir(path), f"Missing deployed dir: {d}"

def test_03_deploy_package_contains_skill_sources_and_pyproject_toml():
    # Old case: '_deploy_package: contains skill sources and pyproject.toml'
    for f in ["ARCHITECTURE.md", "OPERATIONS.md",
              "CRITICAL-THINKING.md", "pyproject.toml"] + EXPECTED_EDITION_DOCS:
        path = os.path.join(DEPLOY_DIR, f)
        assert os.path.isfile(path), f"Missing deployed file: {f}"

def test_04_deploy_package_the_edition_s_docs_are_deployed_for_that_edition_only():
    # Old case: "_deploy_package: the edition's docs are deployed for that edition only"
    """T149: an edition's own docs (the internal tree's credential guidance
    among them) come from its deploy overlay, staged for that edition only.
    A public deploy (no overlay, or the oss edition) has none of them, and
    no deployed top-level file is missing from the source tree."""
    core_docs = {"ARCHITECTURE.md", "OPERATIONS.md", "CRITICAL-THINKING.md"}
    expected = core_docs | (set(EDITION_DOCS) if DEPLOYED_EDITION == "amazon" else set())
    deployed = {f for f in os.listdir(DEPLOY_DIR)
                if f.endswith(".md") and os.path.isfile(os.path.join(DEPLOY_DIR, f))}
    assert deployed == expected, \
        f"edition {DEPLOYED_EDITION}: deployed docs {sorted(deployed)}, expected {sorted(expected)}"

def test_05_edition_host_setup_only_a_tree_with_a_deploy_overlay_sets_one_up():
    # Old case: 'edition host setup: only a tree with a deploy overlay sets one up'
    """T151: bin/setup runs the tree's deploy overlay host setup
    (install_host) for the edition it deployed. A public tree has no
    overlay, so its run leaves HOME as it found it; an internal tree's
    amazon run sets up what the overlay names, which its own suite checks
    (edition/test/test_internal_install.py)."""
    import importlib.util
    overlay_path = os.path.join(PROJECT_DIR, "edition", "deploy_overlay.py")
    if not os.path.isfile(overlay_path):
        assert "host setup" not in r.stdout + r.stderr, r.stdout[-1500:]
        return
    spec = importlib.util.spec_from_file_location("_nm_085_overlay", overlay_path)
    ov = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ov)
    if not hasattr(ov, "install_host") or DEPLOYED_EDITION != "amazon":
        return
    home = os.path.expanduser("~")
    link = os.path.join(home, ov.GH_GATED_LINK)
    steer = os.path.join(home, ov.HOST_STEERING_DST)
    assert os.path.islink(link), f"no {link}:\n{r.stdout[-1500:]}"
    assert os.path.realpath(link) == os.path.realpath(
        os.path.join(PROJECT_DIR, ov.GH_GATED)), os.path.realpath(link)
    with open(steer, "rb") as a, open(os.path.join(PROJECT_DIR, ov.HOST_STEERING), "rb") as b:
        assert a.read() == b.read(), steer

def test_06_deploy_package_no_pycache_or_pyc_files():
    # Old case: '_deploy_package: no __pycache__ or .pyc files'
    for root, dirs, files in os.walk(DEPLOY_DIR):
        assert "__pycache__" not in dirs, f"__pycache__ found in {root}"
        for f in files:
            assert not f.endswith(".pyc"), f".pyc found: {os.path.join(root, f)}"

def test_07_deploy_package_no_test_directory_deployed():
    # Old case: '_deploy_package: no test/ directory deployed'
    assert not os.path.exists(os.path.join(DEPLOY_DIR, "test")), "test/ should not be deployed"

def test_08_deploy_package_no_git_directory_deployed():
    # Old case: '_deploy_package: no .git directory deployed'
    assert not os.path.exists(os.path.join(DEPLOY_DIR, ".git")), ".git should not be deployed"

# ── Skills ─────────────────────────────────────────────────────────────

def test_09_skills_architecture_operations_and_the_edition_s_deployed_with_valid_frontmatter():
    # Old case: "skills: architecture, operations and the edition's deployed with valid frontmatter"
    import re
    skills_dir = os.path.join(SANDBOX, ".kiro", "steering", "neptune-memory", "skills")
    for name in ["neptune-memory-architecture"] + EDITION_SKILLS + [
                 "neptune-memory-operations",
                 "neptune-memory-procedure-authoring", "neptune-memory-room-management",
                 "agent-fleet-management", "neptune-memory-telemetry"]:
        path = os.path.join(skills_dir, name, "SKILL.md")
        assert os.path.isfile(path), f"Missing deployed skill: {name}"
        with open(path) as f:
            content = f.read()
        # Parse the frontmatter block structurally (stdlib-only, no YAML dep):
        # delimited block, key: value lines, exact name, quoted non-empty
        # description without embedded quotes (mirrors _deploy_skill's invariant).
        m = re.match(r"\A---\n(.*?)\n---\n", content, re.DOTALL)
        assert m, f"{name}: missing or unterminated frontmatter block"
        fields = {}
        for line in m.group(1).splitlines():
            km = re.match(r"^([A-Za-z_][\w-]*):\s(.*)$", line)
            assert km, f"{name}: malformed frontmatter line: {line!r}"
            fields[km.group(1)] = km.group(2)
        assert fields.get("name") == name, \
            f"{name}: frontmatter name mismatch: {fields.get('name')!r}"
        desc = fields.get("description", "")
        assert re.fullmatch(r'"[^"]+"', desc), \
            f"{name}: description not a non-empty quoted string: {desc!r}"

# ── Agent configs ──────────────────────────────────────────────────────

EXPECTED_AGENTS = [
    "NeptuneMemory",
    "NeptuneMemoryOrchestrator",
    "NeptuneMemoryReviewer",
    "NeptuneMemoryImplementer",
    "NeptuneMemoryResearcher",
    "NeptuneMemoryExplorer",
    "NeptuneMemoryBuilder",
    "NeptuneMemoryLibrarian",
    "NeptuneMemoryWriter",
]

AGENTS_WITH_HOOKS = {"NeptuneMemory", "NeptuneMemoryOrchestrator"}

def test_10_all_9_agent_configs_exist():
    # Old case: 'All 9 agent configs exist'
    for name in EXPECTED_AGENTS:
        path = os.path.join(AGENT_DIR, f"{name}.json")
        assert os.path.isfile(path), f"Missing agent config: {name}.json"

def test_11_primary_agent_neptunememory_json_has_hooks():
    # Old case: 'Primary agent (NeptuneMemory.json) has hooks'
    with open(os.path.join(AGENT_DIR, "NeptuneMemory.json")) as f:
        agent = json.load(f)
    hooks = agent.get("hooks", {})
    assert "userPromptSubmit" in hooks, "Missing userPromptSubmit hook"
    assert "stop" in hooks, "Missing stop hook"

def test_12_subagent_configs_have_no_hooks_except_orchestrator():
    # Old case: 'Subagent configs have NO hooks (except Orchestrator)'
    for name in EXPECTED_AGENTS:
        if name in AGENTS_WITH_HOOKS:
            continue
        with open(os.path.join(AGENT_DIR, f"{name}.json")) as f:
            agent = json.load(f)
        assert "hooks" not in agent, f"{name} should not have hooks, got: {list(agent.get('hooks', {}).keys())}"

def test_13_hook_paths_point_at_deployed_copy_not_source():
    # Old case: 'Hook paths point at deployed copy (not source)'
    with open(os.path.join(AGENT_DIR, "NeptuneMemory.json")) as f:
        agent = json.load(f)
    for event in ["userPromptSubmit", "stop"]:
        cmd = agent["hooks"][event][0]["command"]
        assert DEPLOY_DIR in cmd or "neptune-memory/hooks" in cmd, \
            f"{event} hook doesn't reference deployed copy: {cmd}"
        assert PROJECT_DIR not in cmd or DEPLOY_DIR in cmd, \
            f"{event} hook references source dir: {cmd}"

def test_14_mcp_server_args_point_at_deployed_bin_mcp_server():
    # Old case: 'MCP server args point at deployed bin/mcp-server'
    with open(os.path.join(AGENT_DIR, "NeptuneMemory.json")) as f:
        agent = json.load(f)
    srv = agent["mcpServers"]["neptune-memory"]
    server_path = srv["args"][0]
    assert "neptune-memory/bin/mcp-server" in server_path, f"Server path wrong: {server_path}"
    assert os.path.isfile(server_path), f"Server script doesn't exist: {server_path}"

# ── Former rule: Graph identity NOT in configs ─────────────────────────

# ── Graph identity IN per-agent config, NOT in global ────
#: kiro-cli >=2.26 requires env block propagation.

def test_15_neptune_graph_id_in_per_agent_config_env_kiro_cli_2_26():
    # Old case: 'NEPTUNE_GRAPH_ID in per-agent config env (kiro-cli >=2.26)'
    """Per-agent configs MUST have NEPTUNE_GRAPH_ID when graph_id was provided to install()."""
    for name in EXPECTED_AGENTS:
        with open(os.path.join(AGENT_DIR, f"{name}.json")) as f:
            agent = json.load(f)
        env = agent.get("mcpServers", {}).get("neptune-memory", {}).get("env", {})
        assert "NEPTUNE_GRAPH_ID" in env, f"{name} missing NEPTUNE_GRAPH_ID in env"
        # AWS_DEFAULT_REGION should still not be in env (not a required var)
        assert "AWS_DEFAULT_REGION" not in env, f"{name} has AWS_DEFAULT_REGION in env"


def test_16_global_config_has_env_vars_no_stripping():
    # Old case: 'Global config has env vars (no stripping)'
    """Global config (~/.kiro/agents/) keeps all env vars from per-agent config.

    Stripping was removed: workspace-local configs take precedence (kiro-cli
    "Agent conflict — Using workspace version"), and the test harness has a
    3-layer guard against running tests on production.
    """
    global_dir = os.path.expanduser("~/.kiro/agents")
    global_path = os.path.join(global_dir, "NeptuneMemory.json")
    if not os.path.exists(global_path):
        return  # global install not run — skip
    with open(global_path) as f:
        agent = json.load(f)
    env = agent.get("mcpServers", {}).get("neptune-memory", {}).get("env", {})
    assert "NEPTUNE_GRAPH_ID" in env, "Global config missing NEPTUNE_GRAPH_ID — server will crash"

# ── MCP server startup guard ──────────────────────────────────────────

def test_17_startup_credential_check_hard_fails_without_neptune_graph_id():
    # Old case: '_startup_credential_check hard-fails without NEPTUNE_GRAPH_ID'
    """MCP server MUST refuse to start if NEPTUNE_GRAPH_ID is missing."""
    saved = os.environ.pop("NEPTUNE_GRAPH_ID", None)
    try:
        from neptune_memory.server import _startup_credential_check
        try:
            _startup_credential_check()
            assert False, "Expected RuntimeError — server started without NEPTUNE_GRAPH_ID"
        except RuntimeError as e:
            assert "NEPTUNE_GRAPH_ID" in str(e), f"Wrong error message: {e}"
    finally:
        if saved is not None:
            os.environ["NEPTUNE_GRAPH_ID"] = saved


def test_18_startup_credential_check_passes_with_neptune_graph_id_local():
    # Old case: '_startup_credential_check passes with NEPTUNE_GRAPH_ID=local'
    """NEPTUNE_GRAPH_ID=local should pass without calling _validate_credentials."""
    saved = os.environ.get("NEPTUNE_GRAPH_ID")
    os.environ["NEPTUNE_GRAPH_ID"] = "local"
    try:
        from neptune_memory.server import _startup_credential_check
        _startup_credential_check()  # Should not raise
    finally:
        if saved is not None:
            os.environ["NEPTUNE_GRAPH_ID"] = saved
        else:
            os.environ.pop("NEPTUNE_GRAPH_ID", None)


def test_19_startup_credential_check_rejects_whitespace_only_neptune_graph_id():
    # Old case: '_startup_credential_check rejects whitespace-only NEPTUNE_GRAPH_ID'
    """Whitespace-only NEPTUNE_GRAPH_ID must be treated as missing (.strip())."""
    saved = os.environ.get("NEPTUNE_GRAPH_ID")
    os.environ["NEPTUNE_GRAPH_ID"] = "   "
    try:
        from neptune_memory.server import _startup_credential_check
        raised = False
        try:
            _startup_credential_check()
        except RuntimeError:
            raised = True
        assert raised, "Whitespace-only NEPTUNE_GRAPH_ID should raise RuntimeError"
    finally:
        if saved is not None:
            os.environ["NEPTUNE_GRAPH_ID"] = saved
        else:
            os.environ.pop("NEPTUNE_GRAPH_ID", None)


# ── Global config launch viability ─────────────────────────────────────
# global config must carry enough env to start the
# MCP server. _install_global_agents must NOT strip NEPTUNE_GRAPH_ID.

def test_20_global_config_install_global_agents_preserves_env_block():
    # Old case: 'global config: _install_global_agents preserves env block'
    """_install_global_agents must NOT strip NEPTUNE_GRAPH_ID or endpoint URL.

    Stripping was removed: workspace-local configs take precedence
    (kiro-cli "Agent conflict — Using workspace version"), and the test harness
    has a 3-layer guard against running tests on production.

    This test calls _install_global_agents on a temp directory and verifies
    the output config has all env vars from the per-agent source config.
    """
    import shutil
    import importlib.machinery
    import importlib.util as _ilu
    loader = importlib.machinery.SourceFileLoader(
        "nm_setup", os.path.join(PROJECT_DIR, "bin", "setup"))
    spec = _ilu.spec_from_loader("nm_setup", loader,
                                  origin=os.path.join(PROJECT_DIR, "bin", "setup"))
    setup_mod = _ilu.module_from_spec(spec)
    setup_mod.__file__ = os.path.join(PROJECT_DIR, "bin", "setup")
    loader.exec_module(setup_mod)
    _install_global_agents = setup_mod._install_global_agents

    # Use a dedicated temp dir with separate source and HOME directories
    # so _install_global_agents actually COPIES (not reads back the same file).
    with tempfile.TemporaryDirectory(prefix="nm-global-test-") as tmpdir:
        src_dir = os.path.join(tmpdir, "src")
        home_dir = os.path.join(tmpdir, "home")
        src_agent_dir = os.path.join(src_dir, ".kiro", "agents")
        os.makedirs(src_agent_dir)
        # Copy per-agent config from sandbox as the source
        per_agent_path = os.path.join(AGENT_DIR, "NeptuneMemory.json")
        shutil.copy2(per_agent_path, os.path.join(src_agent_dir, "NeptuneMemory.json"))

        saved_home = os.environ.get("HOME")
        os.environ["HOME"] = home_dir
        try:
            names = _install_global_agents(src_dir)
        finally:
            if saved_home is not None:
                os.environ["HOME"] = saved_home
            else:
                os.environ.pop("HOME", None)

        assert "NeptuneMemory" in names, f"Expected NeptuneMemory in installed names, got {names}"

        # Read the output global config — it must be in HOME, not src
        global_path = os.path.join(home_dir, ".kiro", "agents", "NeptuneMemory.json")
        assert os.path.isfile(global_path), f"Global config not written to {global_path}"
        with open(global_path) as f:
            global_cfg = json.load(f)
        env = global_cfg.get("mcpServers", {}).get("neptune-memory", {}).get("env", {})

        # Core assertion: NEPTUNE_GRAPH_ID NOT stripped
        assert "NEPTUNE_GRAPH_ID" in env, \
            "Global config missing NEPTUNE_GRAPH_ID — _install_global_agents is stripping env"
        # If endpoint URL was in source, it must survive too
        with open(per_agent_path) as f:
            src_env = json.load(f).get("mcpServers", {}).get("neptune-memory", {}).get("env", {})
        if "NEPTUNE_ANALYTICS_ENDPOINT_URL" in src_env:
            assert "NEPTUNE_ANALYTICS_ENDPOINT_URL" in env, \
                "Global config stripped NEPTUNE_ANALYTICS_ENDPOINT_URL"

    # Also verify the env block enables a server start (functional check)
    with open(per_agent_path) as f:
        agent = json.load(f)
    env = agent.get("mcpServers", {}).get("neptune-memory", {}).get("env", {})
    assert "NEPTUNE_GRAPH_ID" in env, "Per-agent config missing NEPTUNE_GRAPH_ID"
    saved = {}
    all_keys = set(env.keys())
    all_keys.update(("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL",
                     "AWS_PROFILE", "NEPTUNE_MEMORY_AGENT_NAME"))
    for var in all_keys:
        saved[var] = os.environ.pop(var, None)
    for k, v in env.items():
        os.environ[k] = v
    try:
        from neptune_memory.server import _startup_credential_check
        _startup_credential_check()
    finally:
        for k in env:
            os.environ.pop(k, None)
        for var, val in saved.items():
            if val is not None:
                os.environ[var] = val


# ── Dispatch env-write ─────────────────────────────────────────────────
# tmux-dispatch-task writes env vars into agent config.

def test_21_dispatch_env_write_injects_neptune_graph_id_into_agent_config():
    # Old case: 'dispatch env-write: injects NEPTUNE_GRAPH_ID into agent config'
    """The inline Python in tmux-dispatch-task must write NEPTUNE_GRAPH_ID
    into the agent config's mcpServers.neptune-memory.env block.

    Extracts the same logic the bash heredoc uses and verifies:
    - NEPTUNE_GRAPH_ID is written when set in os.environ
    - The output is valid JSON (atomic replace)
    - Pre-existing env keys are preserved
    """
    with tempfile.TemporaryDirectory(prefix="nm-dispatch-env-") as tmpdir:
        agent_dir = os.path.join(tmpdir, ".kiro", "agents")
        os.makedirs(agent_dir)
        config_path = os.path.join(agent_dir, "NeptuneMemory.json")

        # Minimal agent config with an existing env block including a stale endpoint
        seed_config = {
            "name": "NeptuneMemory",
            "mcpServers": {
                "neptune-memory": {
                    "command": "python3",
                    "args": ["/opt/bin/mcp-server"],
                    "env": {
                        "EXISTING_KEY": "keep-me",
                        "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9876",
                    },
                }
            }
        }
        with open(config_path, "w") as f:
            json.dump(seed_config, f, indent=2)

        # Run the same Python logic tmux-dispatch-task uses
        saved = {k: os.environ.get(k) for k in [
            "NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL",
            "NEPTUNE_MEMORY_AWS_PROFILE", "NEPTUNE_MEMORY_AGENT_NAME", "AWS_PROFILE"]}
        os.environ["NEPTUNE_GRAPH_ID"] = "g-test-dispatch"
        os.environ.pop("NEPTUNE_ANALYTICS_ENDPOINT_URL", None)
        os.environ.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)
        os.environ.pop("NEPTUNE_MEMORY_AGENT_NAME", None)
        try:
            # Inline Python logic from tmux-dispatch-task (extracted verbatim)
            import tempfile as _tf
            p = config_path
            with open(p) as f:
                cfg = json.load(f)
            srv = cfg.get("mcpServers", {}).get("neptune-memory")
            assert srv is not None, "No neptune-memory server in config"
            env = srv.setdefault("env", {})
            changed = False
            for k, v in [("NEPTUNE_GRAPH_ID", os.environ.get("NEPTUNE_GRAPH_ID", "")),
                         ("NEPTUNE_ANALYTICS_ENDPOINT_URL", os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")),
                         ("AWS_PROFILE", os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE", "") or os.environ.get("AWS_PROFILE", "")),
                         ("NEPTUNE_MEMORY_AGENT_NAME", os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", ""))]:
                if v and env.get(k) != v:
                    env[k] = v
                    changed = True
            # Clean stale endpoint URL (matches tmux-dispatch-task)
            if not os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL") and "NEPTUNE_ANALYTICS_ENDPOINT_URL" in env:
                del env["NEPTUNE_ANALYTICS_ENDPOINT_URL"]
                changed = True
            assert changed, "Expected env to change"
            d = os.path.dirname(p)
            fd, tmp = _tf.mkstemp(dir=d, suffix=".json")
            with os.fdopen(fd, "w") as f:
                json.dump(cfg, f, indent=2)
                f.write("\n")
            os.replace(tmp, p)
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
                else:
                    os.environ.pop(k, None)

        # Verify the output
        with open(config_path) as f:
            result = json.load(f)  # Must be valid JSON (atomic replace)
        env = result["mcpServers"]["neptune-memory"]["env"]
        assert env.get("NEPTUNE_GRAPH_ID") == "g-test-dispatch", \
            f"NEPTUNE_GRAPH_ID not written: {env}"
        assert env.get("EXISTING_KEY") == "keep-me", \
            f"Pre-existing key clobbered: {env}"
        assert "NEPTUNE_ANALYTICS_ENDPOINT_URL" not in env, \
            f"Stale endpoint URL should be cleaned when env var is unset: {env}"


def test_22_dispatch_env_write_graph_id_guard_rejects_unset_neptune_graph_id():
    # Old case: 'dispatch env-write: GRAPH_ID guard rejects unset NEPTUNE_GRAPH_ID'
    """tmux-dispatch-task must exit 1 when NEPTUNE_GRAPH_ID is unset.

    The guard prevents dispatching to a parked agent whose MCP server
    would crash immediately on startup.
    """
    dispatch_script = os.path.join(PROJECT_DIR, "bin", "tmux", "tmux-dispatch-task")
    if not os.path.isfile(dispatch_script):
        assert False, f"dispatch script not found: {dispatch_script}"

    # Build env WITHOUT NEPTUNE_GRAPH_ID
    env = os.environ.copy()
    env.pop("NEPTUNE_GRAPH_ID", None)
    env.pop("NEPTUNE_ANALYTICS_ENDPOINT_URL", None)

    r = subprocess.run(
        ["bash", dispatch_script, "--parked", "--agent-dir", "/tmp",
         "--label", "test", "--task", "T-00000000"],
        capture_output=True, text=True, env=env, timeout=10)
    assert r.returncode == 1, \
        f"Expected exit 1 without NEPTUNE_GRAPH_ID, got {r.returncode}; stderr: {r.stderr[:200]}"
    assert "NEPTUNE_GRAPH_ID" in r.stderr, \
        f"Error message should mention NEPTUNE_GRAPH_ID: {r.stderr[:200]}"


# ── Worker supervisor: NM_WORKER_COMMAND propagation ───────────────────
# _launch_worker must pass NM_WORKER_COMMAND to child env.

def test_23_launch_worker_propagates_nm_worker_command_strands_to_worker_env():
    # Old case: '_launch_worker propagates NM_WORKER_COMMAND=strands to worker env'
    """_launch_worker must set NM_WORKER_COMMAND in the subprocess env
    so worker-loop selects the correct execution mode (kiro vs strands).
    """
    from unittest.mock import patch, MagicMock
    import importlib.machinery
    import importlib.util as _ilu

    loader = importlib.machinery.SourceFileLoader(
        "worker_supervisor",
        os.path.join(PROJECT_DIR, "bin", "worker-supervisor"))
    spec = _ilu.spec_from_loader("worker_supervisor", loader,
                                  origin=os.path.join(PROJECT_DIR, "bin", "worker-supervisor"))
    mod = _ilu.module_from_spec(spec)
    mod.__file__ = os.path.join(PROJECT_DIR, "bin", "worker-supervisor")
    with patch.dict("sys.modules", {
        "neptune_memory.dispatch": MagicMock(
            _dispatch_root=MagicMock(),
            _ensure_dirs=MagicMock(),
        ),
        "neptune_memory.graph": MagicMock(),
        "neptune_memory.server": MagicMock(),
        "neptune_memory.vocab": MagicMock(
            MEMORY_STATUS="memory:status",
            MEMORY_CLAIMED_AT="memory:claimed_at",
            DCTERMS_MODIFIED="dcterms:modified",
            DCTERMS_REQUIRES="dcterms:requires",
            STATUS_ACTIVE="active", STATUS_BACKLOG="backlog",
            STATUS_DONE="done", STATUS_FAILED="failed",
            STATUS_SUPERSEDED="superseded", STATUS_BLOCKED="blocked",
            SKOS_CONCEPT="skos:Concept",
        ),
    }):
        loader.exec_module(mod)

    captured_env = {}

    def fake_popen(cmd, env=None, **kwargs):
        captured_env.update(env or {})
        m = MagicMock()
        m.pid = 99999
        return m

    with patch.object(mod.subprocess, "Popen", side_effect=fake_popen):
        mod._launch_worker("task/T-00008002", "NeptuneMemory",
                           "--trust-all-tools", worker_mode="strands")

    assert captured_env.get("NM_WORKER_COMMAND") == "strands", \
        f"Expected NM_WORKER_COMMAND=strands, got: {captured_env.get('NM_WORKER_COMMAND')!r}"


def test_24_launch_worker_propagates_nm_worker_command_kiro_by_default():
    # Old case: '_launch_worker propagates NM_WORKER_COMMAND=kiro by default'
    """Default worker_mode='kiro' must also be propagated."""
    from unittest.mock import patch, MagicMock
    import importlib.machinery
    import importlib.util as _ilu

    loader = importlib.machinery.SourceFileLoader(
        "worker_supervisor_k",
        os.path.join(PROJECT_DIR, "bin", "worker-supervisor"))
    spec = _ilu.spec_from_loader("worker_supervisor_k", loader,
                                  origin=os.path.join(PROJECT_DIR, "bin", "worker-supervisor"))
    mod = _ilu.module_from_spec(spec)
    mod.__file__ = os.path.join(PROJECT_DIR, "bin", "worker-supervisor")
    with patch.dict("sys.modules", {
        "neptune_memory.dispatch": MagicMock(
            _dispatch_root=MagicMock(),
            _ensure_dirs=MagicMock(),
        ),
        "neptune_memory.graph": MagicMock(),
        "neptune_memory.server": MagicMock(),
        "neptune_memory.vocab": MagicMock(
            MEMORY_STATUS="memory:status",
            MEMORY_CLAIMED_AT="memory:claimed_at",
            DCTERMS_MODIFIED="dcterms:modified",
            DCTERMS_REQUIRES="dcterms:requires",
            STATUS_ACTIVE="active", STATUS_BACKLOG="backlog",
            STATUS_DONE="done", STATUS_FAILED="failed",
            STATUS_SUPERSEDED="superseded", STATUS_BLOCKED="blocked",
            SKOS_CONCEPT="skos:Concept",
        ),
    }):
        loader.exec_module(mod)

    captured_env = {}

    def fake_popen(cmd, env=None, **kwargs):
        captured_env.update(env or {})
        m = MagicMock()
        m.pid = 99998
        return m

    with patch.object(mod.subprocess, "Popen", side_effect=fake_popen):
        mod._launch_worker("task/T-00008002", "NeptuneMemory",
                           "--trust-all-tools", worker_mode="kiro")

    assert captured_env.get("NM_WORKER_COMMAND") == "kiro", \
        f"Expected NM_WORKER_COMMAND=kiro, got: {captured_env.get('NM_WORKER_COMMAND')!r}"


# ── Resume-id format validation ────────────────────────────────────────
# resume-id regex in tmux-agent-stop/start must accept new formats.

def test_25_resume_id_regex_captures_cli_prefixed_format():
    # Old case: 'resume-id regex: captures cli_ prefixed format'
    """The resume-id capture regex must match cli_XXXXXXXX-..._main format.

    tmux-agent-stop uses: grep -oP '(?<=--resume-id )[a-zA-Z0-9_.][a-zA-Z0-9_.-]*'
    tmux-agent-start validates: ^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$
    """
    import re
    # Capture regex (from tmux-agent-stop grep -oP)
    CAPTURE_RE = re.compile(r'(?<=--resume-id )[a-zA-Z0-9_.][a-zA-Z0-9_.-]*')
    # Validation regex (from tmux-agent-start)
    VALID_RE = re.compile(r'^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$')

    # cli_ format (kiro-cli >=2.26)
    cli_id = "cli_12345678-abcd-ef01-2345-678901234567_main"
    m = CAPTURE_RE.search(f"Resume with: kiro-cli --resume-id {cli_id}")
    assert m, f"Capture regex failed to match cli_ format"
    assert m.group(0) == cli_id, f"Captured {m.group(0)!r} != expected {cli_id!r}"
    assert VALID_RE.match(cli_id), f"Validation regex rejected cli_ format"


def test_26_resume_id_regex_captures_sess_prefixed_format():
    # Old case: 'resume-id regex: captures sess_ prefixed format'
    """The resume-id capture regex must match sess_XXXXXXXX-... format."""
    import re
    CAPTURE_RE = re.compile(r'(?<=--resume-id )[a-zA-Z0-9_.][a-zA-Z0-9_.-]*')
    VALID_RE = re.compile(r'^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$')

    sess_id = "sess_12345678-abcd-ef01-2345-678901234567"
    m = CAPTURE_RE.search(f"Resume with: kiro-cli --resume-id {sess_id}")
    assert m, f"Capture regex failed to match sess_ format"
    assert m.group(0) == sess_id, f"Captured {m.group(0)!r} != expected {sess_id!r}"
    assert VALID_RE.match(sess_id), f"Validation regex rejected sess_ format"


def test_27_resume_id_regex_captures_bare_uuid_format_legacy():
    # Old case: 'resume-id regex: captures bare UUID format (legacy)'
    """Legacy bare UUID format must still match."""
    import re
    CAPTURE_RE = re.compile(r'(?<=--resume-id )[a-zA-Z0-9_.][a-zA-Z0-9_.-]*')
    VALID_RE = re.compile(r'^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$')

    bare_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    m = CAPTURE_RE.search(f"Resume with: kiro-cli --resume-id {bare_uuid}")
    assert m, f"Capture regex failed to match bare UUID"
    assert m.group(0) == bare_uuid
    assert VALID_RE.match(bare_uuid)


def test_28_resume_id_regex_rejects_shell_metacharacters():
    # Old case: 'resume-id regex: rejects shell metacharacters'
    """Resume-id containing shell metacharacters must be rejected by validation.

    The safety concern is argument injection: a resume-id
    like ';rm -rf /' or '--inject evil' must never pass validation.
    """
    import re
    VALID_RE = re.compile(r'^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$')

    dangerous = [
        ";rm -rf /",         # shell injection
        "--inject evil",     # argument injection (leading dash)
        "$(whoami)",         # command substitution
        "foo bar",           # space
        "a\nb",              # newline
        "`id`",              # backtick
    ]
    for bad in dangerous:
        assert not VALID_RE.match(bad), \
            f"Validation regex accepted dangerous resume-id: {bad!r}"


# ── Credential session file path ───────────────────────────────────────
# An edition's credential session file (EditionContext.credential_session,
# T148) must not hard-fail startup. The public build has none; these cases
# give the process a synthetic one. The internal edition's own session file
# is covered by edition/test/test_companion_credentials.py.

_SESSION = {"path_part": ".example-session", "child_env": ("EXAMPLE_BROKER_URL",),
            "refresh_needs": "EXAMPLE_BROKER_URL"}


def _stub_companion():
    """The core's stub companion module (test/edition_contract/)."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "edition_contract", "stub_companion.py")
    spec = importlib.util.spec_from_file_location(
        "edition_contract_stub_companion", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _with_session_edition(fn):
    """Run fn with _SESSION as this process's edition's session file."""
    from neptune_memory import plugins

    class _Ctx(plugins.DefaultEditionContext):
        credential_session = _SESSION

    with _stub_companion().installed(_Ctx()):
        return fn()


def test_29_session_file_credential_session_in_use_detects_the_edition_s_session_file():
    # Old case: "session file: _credential_session_in_use detects the edition's session file"
    """Detection keys on AWS_SHARED_CREDENTIALS_FILE having the edition's
    path_part as a directory component; the public build has none."""
    from neptune_memory.graph import _credential_session_in_use
    saved = os.environ.get("AWS_SHARED_CREDENTIALS_FILE")
    os.environ["AWS_SHARED_CREDENTIALS_FILE"] = "/home/user/.example-session/abc123/credentials"
    try:
        assert _with_session_edition(_credential_session_in_use), "Should detect the session file"
    finally:
        if saved is not None:
            os.environ["AWS_SHARED_CREDENTIALS_FILE"] = saved
        else:
            os.environ.pop("AWS_SHARED_CREDENTIALS_FILE", None)


def test_30_session_file_validate_credentials_does_not_hard_fail_on_an_empty_session_file():
    # Old case: 'session file: _validate_credentials does not hard-fail on an empty session file'
    """With the edition's session file in use, missing/expired credentials at
    startup are normal (the file is filled mid-session).

    _validate_credentials must log a warning and return, not raise.
    This simulates that state: AWS_SHARED_CREDENTIALS_FILE points at
    an empty file, AWS_PROFILE cleared, NEPTUNE_GRAPH_ID set.
    """
    saved_cred_file = os.environ.get("AWS_SHARED_CREDENTIALS_FILE")
    saved_profile = os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE")
    saved_graph = os.environ.get("NEPTUNE_GRAPH_ID")
    # An empty session credentials file (nothing filled in yet)
    base_dir = tempfile.mkdtemp(prefix="session-file-test-")
    session_dir = os.path.join(base_dir, ".example-session", "abc")
    os.makedirs(session_dir)
    session_creds = os.path.join(session_dir, "credentials")
    with open(session_creds, "w") as f:
        f.write("")
    os.environ["AWS_SHARED_CREDENTIALS_FILE"] = session_creds
    os.environ.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)
    os.environ["NEPTUNE_GRAPH_ID"] = "g-session-test"
    try:
        from neptune_memory.graph import _validate_credentials
        # Must not raise: startup with an empty session file is normal
        _with_session_edition(_validate_credentials)
    finally:
        if saved_cred_file is not None:
            os.environ["AWS_SHARED_CREDENTIALS_FILE"] = saved_cred_file
        else:
            os.environ.pop("AWS_SHARED_CREDENTIALS_FILE", None)
        if saved_profile is not None:
            os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = saved_profile
        if saved_graph is not None:
            os.environ["NEPTUNE_GRAPH_ID"] = saved_graph
        else:
            os.environ.pop("NEPTUNE_GRAPH_ID", None)
        import shutil
        shutil.rmtree(base_dir, ignore_errors=True)


def test_31_session_file_get_profile_returns_none_while_the_session_file_is_in_use():
    # Old case: 'session file: _get_profile returns None while the session file is in use'
    """The session file's credentials are in [default]: NEPTUNE_MEMORY_AWS_PROFILE
    is ignored then, and honoured in the public build."""
    from neptune_memory.graph import _get_profile
    saved_cred_file = os.environ.get("AWS_SHARED_CREDENTIALS_FILE")
    saved_profile = os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE")
    os.environ["AWS_SHARED_CREDENTIALS_FILE"] = "/home/user/.example-session/test/credentials"
    os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = "neptune-memory"
    try:
        result = _with_session_edition(_get_profile)
        assert result is None, f"Expected None with the session file in use, got {result!r}"
    finally:
        if saved_cred_file is not None:
            os.environ["AWS_SHARED_CREDENTIALS_FILE"] = saved_cred_file
        else:
            os.environ.pop("AWS_SHARED_CREDENTIALS_FILE", None)
        if saved_profile is not None:
            os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = saved_profile
        else:
            os.environ.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)


# ── Role-based tool scoping ────────────────────────────────────────────

def test_32_neptunememoryreviewer_has_ibis_tools_but_not_taskcreate():
    # Old case: 'NeptuneMemoryReviewer has IBIS tools but NOT TaskCreate'
    with open(os.path.join(AGENT_DIR, "NeptuneMemoryReviewer.json")) as f:
        agent = json.load(f)
    tools = agent.get("tools", [])
    tool_names = " ".join(tools)
    assert "IBISCreateIssue" in tool_names, f"Reviewer missing IBISCreateIssue"
    assert "IBISAddPosition" in tool_names, f"Reviewer missing IBISAddPosition"
    assert "TaskCreate" not in tool_names, f"Reviewer should NOT have TaskCreate"

def test_33_neptunememoryimplementer_has_taskcreate_but_not_ibiscreateissue():
    # Old case: 'NeptuneMemoryImplementer has TaskCreate but NOT IBISCreateIssue'
    with open(os.path.join(AGENT_DIR, "NeptuneMemoryImplementer.json")) as f:
        agent = json.load(f)
    tools = agent.get("tools", [])
    tool_names = " ".join(tools)
    assert "TaskCreate" in tool_names, f"Implementer missing TaskCreate"
    assert "IBISCreateIssue" not in tool_names, f"Implementer should NOT have IBISCreateIssue"

def test_34_neptunememorybuilder_has_no_neptune_memory_tools_general_purpose():
    # Old case: 'NeptuneMemoryBuilder has NO neptune-memory tools (general-purpose)'
    with open(os.path.join(AGENT_DIR, "NeptuneMemoryBuilder.json")) as f:
        agent = json.load(f)
    tools = agent.get("tools", [])
    nm_tools = [t for t in tools if "@neptune-memory/" in t]
    assert len(nm_tools) == 0, f"Builder should have no NM tools, got: {nm_tools}"

def test_35_all_subagents_have_a_description_field():
    # Old case: 'All subagents have a description field'
    for name in EXPECTED_AGENTS[1:]:
        with open(os.path.join(AGENT_DIR, f"{name}.json")) as f:
            agent = json.load(f)
        assert agent.get("description"), f"{name} missing description"

# ── publish-starter-kit dry-run ────────────────────────────────────────

def test_36_publish_starter_kit_dry_run_succeeds_and_produces_correct_order():
    # Old case: 'publish-starter-kit --dry-run succeeds and produces correct order'
    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "bin", "publish-starter-kit"), "--dry-run", "--scope-id", "S-test"],
        capture_output=True, text=True, cwd=PROJECT_DIR,
        env={**os.environ, "PYTHONPATH": PROJECT_DIR})
    assert r.returncode == 0, f"Dry-run failed: {r.stderr}"
    # Parse the "Publication order" section — lines like "  1. TP-0010-project-entry.md (leaf)"
    import re
    filenames = re.findall(r"^\s+\d+\.\s+(\S+\.md)\s+\(", r.stdout, re.MULTILINE)
    assert "TP-0010-project-entry.md" in filenames, f"Missing TP-0010-project-entry.md in order: {filenames}"
    assert "TP-0400-decompose.md" in filenames, f"Missing TP-0400-decompose.md in order: {filenames}"
    # Validate actual dependency relationships (from {{PROC:...}} references)
    idx_610 = filenames.index("TP-0610-phase-review.md")
    idx_500 = filenames.index("TP-0500-red.md")
    idx_510 = filenames.index("TP-0510-green.md")
    idx_330 = filenames.index("TP-0330-specify-bench.md")
    assert idx_610 < idx_500, f"TP-0610 must come before TP-0500: {filenames}"
    assert idx_610 < idx_510, f"TP-0610 must come before TP-0510: {filenames}"
    assert idx_330 < idx_510, f"TP-0330 must come before TP-0510: {filenames}"
    assert filenames[-1] == "TP-0100-ard-workflow.md", f"Last should be TP-0100-ard-workflow.md, got {filenames[-1]}"

def test_37_publish_starter_kit_dry_run_publishes_15_files_no_readme():
    # Old case: 'publish-starter-kit --dry-run publishes 15 files (no README)'
    r = subprocess.run(
        ["python3", os.path.join(PROJECT_DIR, "bin", "publish-starter-kit"), "--dry-run", "--scope-id", "S-test"],
        capture_output=True, text=True, cwd=PROJECT_DIR,
        env={**os.environ, "PYTHONPATH": PROJECT_DIR})
    import re
    m = re.search(r"Publication order \((\d+) files\)", r.stdout)
    assert m, f"Expected 'Publication order (N files)' in output, got: {r.stdout[:300]}"
    count = int(m.group(1))
    assert count == 15, f"Expected 15 procedure files, got {count}"

def test_38_publish_starter_kit_dry_run_is_idempotent_second_run_same_output():
    # Old case: 'publish-starter-kit --dry-run is idempotent (second run same output)'
    cmd = ["python3", os.path.join(PROJECT_DIR, "bin", "publish-starter-kit"), "--dry-run", "--scope-id", "S-test"]
    env = {**os.environ, "PYTHONPATH": PROJECT_DIR}
    r1 = subprocess.run(cmd, capture_output=True, text=True, cwd=PROJECT_DIR, env=env)
    r2 = subprocess.run(cmd, capture_output=True, text=True, cwd=PROJECT_DIR, env=env)
    assert r1.returncode == 0, f"First run failed: {r1.stderr}"
    assert r2.returncode == 0, f"Second run failed: {r2.stderr}"
    assert r1.stdout == r2.stdout, "Dry-run output differs between runs (not idempotent)"

def test_39_publish_starter_kit_constraints_only_dry_run_is_idempotent_no_duplicates():
    # Old case: 'publish-starter-kit --constraints-only --dry-run is idempotent (no duplicates)'
    cmd = ["python3", os.path.join(PROJECT_DIR, "bin", "publish-starter-kit"), "--dry-run", "--scope-id", "S-test", "--constraints-only"]
    env = {**os.environ, "PYTHONPATH": PROJECT_DIR}
    r1 = subprocess.run(cmd, capture_output=True, text=True, cwd=PROJECT_DIR, env=env)
    r2 = subprocess.run(cmd, capture_output=True, text=True, cwd=PROJECT_DIR, env=env)
    assert r1.returncode == 0, f"First run failed: {r1.stderr}"
    assert r2.returncode == 0, f"Second run failed: {r2.stderr}"
    assert r1.stdout == r2.stdout, "Constraint dry-run output differs between runs (not idempotent)"

def test_40_starter_kit_constraints_use_tc_nnnn_prefix():
    # Old case: 'starter-kit constraints use TC-NNNN prefix'
    constraints_dir = os.path.join(PROJECT_DIR, "features", "starter-kits", "trident-ard", "constraints")
    import re
    files = [f for f in sorted(os.listdir(constraints_dir)) if f.endswith(".md")]
    assert len(files) >= 10, f"Expected at least 10 constraint files, got {len(files)}"
    for f in files:
        assert re.match(r"TC-\d{4}-", f), f"Constraint file {f} doesn't match TC-NNNN- pattern"

def test_41_starter_kit_procedures_use_tp_nnnn_prefix():
    # Old case: 'starter-kit procedures use TP-NNNN prefix'
    procedures_dir = os.path.join(PROJECT_DIR, "features", "starter-kits", "trident-ard", "procedures")
    import re
    files = [f for f in sorted(os.listdir(procedures_dir)) if f.endswith(".md") and f != "README.md"]
    assert len(files) >= 15, f"Expected at least 15 procedure files, got {len(files)}"
    for f in files:
        assert re.match(r"TP-\d{4}-", f), f"Procedure file {f} doesn't match TP-NNNN- pattern"

def test_42_no_old_style_numeric_filenames_remain_in_procedures():
    # Old case: 'No old-style numeric filenames remain in procedures/'
    procedures_dir = os.path.join(PROJECT_DIR, "features", "starter-kits", "trident-ard", "procedures")
    import re
    files = [f for f in os.listdir(procedures_dir) if f.endswith(".md") and f != "README.md"]
    old_style = [f for f in files if re.match(r"^\d+-", f)]
    assert not old_style, f"Old-style filenames still present: {old_style}"

def test_43_no_stale_proc_nn_references_in_procedure_files():
    # Old case: 'No stale {{PROC:./NN-...}} references in procedure files'
    import re
    procedures_dir = os.path.join(PROJECT_DIR, "features", "starter-kits", "trident-ard", "procedures")
    for f in os.listdir(procedures_dir):
        if not f.endswith(".md"):
            continue
        content = open(os.path.join(procedures_dir, f)).read()
        old_refs = re.findall(r"\{\{PROC:\./\d+-", content)
        assert not old_refs, f"{f} has stale old-style PROC refs: {old_refs}"

def test_44_no_self_referencing_proc_self_md_must_use_self_instead():
    # Old case: 'No self-referencing {{PROC:./self.md}} — must use {{SELF}} instead'
    import re
    procedures_dir = os.path.join(PROJECT_DIR, "features", "starter-kits", "trident-ard", "procedures")
    for f in os.listdir(procedures_dir):
        if not f.endswith(".md"):
            continue
        content = open(os.path.join(procedures_dir, f)).read()
        self_refs = re.findall(r"\{\{PROC:\./(" + re.escape(f) + r")\}\}", content)
        assert not self_refs, f"{f} has self-referencing PROC (use {{{{SELF}}}} instead): {self_refs}"

def test_45_setup_an_invalid_config_yaml_fails_setup_and_is_left_untouched():
    # Old case: 'setup: an invalid config.yaml fails setup and is left untouched'
    """Config policy: present-but-invalid is an error. setup used to load {}
    for a malformed file and rewrite it with defaults (user's file lost)."""
    import shutil
    nm_home = tempfile.mkdtemp(prefix="nm-badcfg-")
    target = tempfile.mkdtemp(prefix="nm-badcfg-target-")
    cfg = os.path.join(nm_home, "config.yaml")
    bad = "supervisor:\n  worker_command: strandz\n  max_workers: 9\n"
    with open(cfg, "w") as f:
        f.write(bad)
    try:
        r = subprocess.run(
            ["python3", os.path.join(PROJECT_DIR, "bin", "setup"), "--target", target,
             "--graph-id", GRAPH_ID, "--no-supervisor"],
            capture_output=True, text=True,
            env={**os.environ, "NEPTUNE_GRAPH_ID": GRAPH_ID, "NEPTUNE_MEMORY_HOME": nm_home})
        assert r.returncode == 1, f"rc={r.returncode}\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}"
        assert "worker_command='strandz'" in r.stderr, r.stderr[-1500:]
        assert open(cfg).read() == bad, "setup rewrote the invalid config.yaml"
    finally:
        shutil.rmtree(nm_home, ignore_errors=True)
        shutil.rmtree(target, ignore_errors=True)

if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
