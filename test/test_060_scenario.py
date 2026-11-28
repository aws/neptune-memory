#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Scenario test: Building an Authentication Service.

Exercises all APIs through a realistic 8-phase software development workflow.
Two agents, multiple sessions, architectural decisions, debugging, ORR, handoff.

Runs against a deployed NeptuneMemory MCP server via the MCP client protocol.
Requires: NEPTUNE_GRAPH_ID, running graph backend.

A pytest file: collecting it needs no graph and no MCP server. The module
fixture fails every case (never skips) when the endpoint is not local or the
graph id is unset or a g- graph; it then starts the MCP server over stdio on
a background event loop, clears and bootstraps the graph, and clears it
again at teardown. Each @test case of the script is one pytest case, in the
script's order; cases share ids through the module-global IDS, as before.
"""
import asyncio, json, os, sys, threading
import logging; logging.getLogger("botocore").setLevel(logging.WARNING)

import pytest

_project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _project_dir not in sys.path:
    sys.path.insert(0, _project_dir)
from neptune_memory.vocab import *  # noqa: F403 — namespace constants
_server_path = os.path.join(_project_dir, "bin", "mcp-server")

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

#: Bound by graph_env.
IRI_BASE = None
IDS = {}

# ── MCP client helpers ────────────────────────────────────────────────

_session = None
_loop: asyncio.AbstractEventLoop = None

def _call(tool: str, args: dict = None) -> dict:
    """Call an MCP tool, return parsed JSON."""
    fut = asyncio.run_coroutine_threadsafe(_session.call_tool(tool, args or {}), _loop)
    result = fut.result(timeout=60)
    text = result.content[0].text if result.content else ""
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        print(f"ERROR: {tool} returned: {text}", file=sys.stderr, flush=True)
        raise RuntimeError(f"{tool} returned non-JSON")

def _call_text(tool: str, args: dict = None) -> str:
    """Call an MCP tool, return raw text."""
    fut = asyncio.run_coroutine_threadsafe(_session.call_tool(tool, args or {}), _loop)
    result = fut.result(timeout=60)
    return result.content[0].text if result.content else ""

def _raw_query(cypher, params=None):
    """Direct graph query via GraphQuery tool."""
    args = {"cypher": cypher}
    if params:
        args["params"] = params
    r = _call("GraphQuery", args)
    return r.get("results", [])

# ── Bootstrap ─────────────────────────────────────────────────────────

def _preamble():
    """Clear graph and bootstrap via direct server import (not MCP)."""
    import neptune_memory.server as _srv
    import neptune_memory.bootstrap as _bs
    _srv._raw_query("MATCH (n) DETACH DELETE n")
    _srv._raw_query("MATCH (n) RETURN count(n) AS c")
    _bs.bootstrap(_srv._raw_query)


def _serve(ready, stop, errors):
    """Run the MCP client session on this thread's own event loop until stop."""
    global _session, _loop
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client, StdioServerParameters

    async def main():
        global _session, _loop
        _loop = asyncio.get_running_loop()
        env = dict(os.environ)
        # sys.executable, not "python3": the interpreter running the tests has
        # the package's dependencies; PATH's python3 may not (the trusted
        # shard's child PATH is fixed and holds no venv).
        server_params = StdioServerParameters(
            command=sys.executable, args=[_server_path], env=env)
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                _session = session
                ready.set()
                while not stop.is_set():
                    await asyncio.sleep(0.1)
    try:
        asyncio.run(main())
    except BaseException as e:  # reported to the fixture
        errors.append(e)
    finally:
        ready.set()


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target, start the MCP server, run the preamble.

    At teardown the graph is cleared (as the script's finally did), the MCP
    session closed, and os.environ, sys.path and graph.py's module caches
    restored: another file may share the pytest process.
    """
    global IRI_BASE, _session, _loop
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_060_scenario.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _graph
    saved_caches = {k: getattr(_graph, k) for k in _GRAPH_CACHES if hasattr(_graph, k)}
    if not _graph._is_local_endpoint():
        pytest.fail("Tests MUST run against a local Neptune Analytics container.",
                    pytrace=False)
    ready, stop, errors = threading.Event(), threading.Event(), []
    th = threading.Thread(target=_serve, args=(ready, stop, errors), daemon=True)
    started = False
    try:
        IRI_BASE = _graph._graph_endpoint()
        th.start()
        started = True
        # The old script waited without a limit; a server that never finishes
        # initialize must fail the file, not hang the shard.
        if not ready.wait(timeout=120):
            raise RuntimeError("MCP server did not initialize within 120 s")
        if errors or _session is None:
            raise RuntimeError(f"MCP server did not start: {errors!r}")
        try:
            _preamble()
            yield
        finally:
            _raw_query("MATCH (n) DETACH DELETE n")
    finally:
        stop.set()
        if started:
            th.join(timeout=30)
        _session = _loop = None
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_graph, k, v)

# ═══════════════════════════════════════════════════════════════════════
# Phase 1: Project Setup
# ═══════════════════════════════════════════════════════════════════════


def test_1_1_scopecreate_project():
    """1.1 ScopeCreate project"""
    r = _call("ScopeCreate", {"name": "AuthService", "kind": "project"})
    IDS["S1"] = r["id"]

def test_1_2_scopecreate_feature_scopeaddchild_nested():
    """1.2 ScopeCreate feature + ScopeAddChild (nested)"""
    r = _call("ScopeCreate", {"name": "API Design", "kind": "feature"})
    IDS["S2"] = r["id"]
    _call("ScopeAddChild", {"parent": IDS["S1"], "child": IDS["S2"]})

def test_1_3_scopelist_finds_project():
    """1.3 ScopeList finds project"""
    r = _call("ScopeList", {"kind": "project"})
    ids = [s["id"] for s in r["scopes"]]
    assert IDS["S1"] in ids

def test_1_4_decisionrecord_for_constraints():
    """1.4 DecisionRecord for constraints"""
    r = _call("DecisionRecord", {"question": "Security requirements?",
                                  "answer": "TLS required, p99 < 200ms",
                                  "human_statement": "We decided all endpoints must use TLS and latency p99 must be under 200ms",
                                  "scope_id": IDS["S1"]})
    IDS["D1"] = r["id"]

def test_1_5_constraintadd_with_verification():
    """1.5 ConstraintAdd with verification"""
    r = _call("ConstraintAdd", {"text": "All endpoints must use TLS",
                                 "source_decision": IDS["D1"], "scope_id": IDS["S1"],
                                 "verifiable": True, "verification_method": "curl --insecure should fail"})
    IDS["C1"] = r["id"]

def test_1_6_constraintadd_second():
    """1.6 ConstraintAdd second"""
    r = _call("ConstraintAdd", {"text": "Latency p99 < 200ms",
                                 "source_decision": IDS["D1"], "scope_id": IDS["S1"]})
    IDS["C2"] = r["id"]

def test_1_7_constraintlist():
    """1.7 ConstraintList"""
    r = _call("ConstraintList", {"scope_id": IDS["S1"]})
    assert r["constraints"]

def test_1_8_taskcreate():
    """1.8 TaskCreate"""
    r = _call("TaskCreate", {"title": "Design auth API", "priority": "high", "scope_id": IDS["S1"]})
    IDS["T1"] = r["id"]

def test_1_9_tasklist_scoped():
    """1.9 TaskList scoped"""
    r = _call("TaskList", {"scope_id": IDS["S1"]})
    assert r["count"] >= 1
    assert any(t["id"] == IDS["T1"] for t in r["tasks"])

# ═══════════════════════════════════════════════════════════════════════
# Phase 2: Architectural Decision (IBIS)
# ═══════════════════════════════════════════════════════════════════════


def test_2_1_ibiscreateissue():
    """2.1 IBISCreateIssue"""
    r = _call("IBISCreateIssue", {"text": "JWT or session cookies for auth?",
                                  "scope_id": IDS["S1"]})
    IDS["I1"] = r["id"]

def test_2_2_scopeaddmember_issue_to_project():
    """2.2 ScopeAddMember issue to project"""
    r = _call("ScopeAddMember", {"scope": IDS["S1"], "entity": IDS["I1"]})
    assert "id" not in r and "error" not in r

def test_2_3_ibisaddposition_jwt():
    """2.3 IBISAddPosition (JWT)"""
    r = _call("IBISAddPosition", {"text": "JWT — stateless, scalable", "addresses": IDS["I1"]})
    IDS["P1"] = r["id"]

def test_2_4_ibisaddposition_cookies():
    """2.4 IBISAddPosition (cookies)"""
    r = _call("IBISAddPosition", {"text": "Session cookies — simpler, httpOnly", "addresses": IDS["I1"]})
    IDS["P2"] = r["id"]

def test_2_5_ibisaddargument_with_warrant():
    """2.5 IBISAddArgument with warrant"""
    r = _call("IBISAddArgument", {
        "claim": "JWT eliminates session store",
        "supports": IDS["P1"],
        "warrant": "Stateless = no Redis/DB for sessions"})
    IDS["A1"] = r["id"]

def test_2_6_ibisaddargument_opposing():
    """2.6 IBISAddArgument opposing"""
    r = _call("IBISAddArgument", {
        "claim": "Cookies are vulnerable to CSRF without SameSite",
        "opposes": IDS["P2"]})
    IDS["A2"] = r["id"]

def test_2_7_ibisaddevidence():
    """2.7 IBISAddEvidence"""
    r = _call("IBISAddEvidence", {
        "summary": "OWASP JWT Security Cheat Sheet",
        "uri": "https://cheatsheetseries.owasp.org/cheatsheets/JSON_Web_Token_for_Java_Cheat_Sheet.html",
        "scope_id": IDS["S1"]})
    IDS["EV1"] = r["id"]

def test_2_8_ibisaddargument_with_evidence_grounds():
    """2.8 IBISAddArgument with evidence grounds"""
    r = _call("IBISAddArgument", {
        "claim": "JWT is the industry standard for API auth",
        "supports": IDS["P1"],
        "warrant": "Industry-standard solutions have proven security and tooling support",
        "grounds": [IDS["EV1"]]})
    IDS["A3"] = r["id"]

def test_2_9_ibisgetissue_full_detail():
    """2.9 IBISGetIssue full detail"""
    r = _call("IBISGetIssue", {"issue_id": IDS["I1"]})
    assert "JWT" in str(r)

def test_2_10_ibisresolveissue_adopts_jwt():
    """2.10 IBISResolveIssue adopts JWT"""
    r = _call("IBISResolveIssue", {"issue_id": IDS["I1"], "adopted_position": IDS["P1"]})
    assert r.get("adopted") == IDS["P1"]

def test_2_11_decisioncreate_linked_to_ibis_rationale():
    """2.11 DecisionCreate linked to IBIS rationale"""
    r = _call("DecisionCreate", {
        "question": "JWT or session cookies?",
        "answer": "JWT — stateless, scalable",
        "rationale_issue": IDS["I1"],
        "scope_id": IDS["S1"]})
    IDS["D1"] = r["id"]

def test_2_12_taskupdate_done():
    """2.12 TaskUpdate done"""
    _call("Submit", {"task_id": IDS["T1"]})
    _call("Claim", {"task_id": IDS["T1"]})
    r = _call("TaskUpdate", {"task_id": IDS["T1"], "status": "done"})
    assert "id" not in r and "error" not in r

def test_2_13_ibislistissues_scoped():
    """2.13 IBISListIssues scoped"""
    r = _call("IBISListIssues", {"scope_id": IDS["S1"]})
    assert any(i["id"] == IDS["I1"] for i in r["issues"])

def test_2_14_ibistraceissues():
    """2.14 IBISTraceIssues"""
    r = _call("IBISTraceIssues", {"issue_ids": [IDS["I1"]]})
    assert r["count"] > 0, f"Expected interactions for issue, got count={r['count']}"

# ═══════════════════════════════════════════════════════════════════════
# Phase 3: Implementation & Episodic Memory
# ═══════════════════════════════════════════════════════════════════════


def test_3_1_episodecreate_with_metadata():
    """3.1 EpisodeCreate with metadata"""
    r = _call("EpisodeCreate", {
        "human_input": "Implement JWT signing",
        "agent_response": "Created jwt_utils.py with RS256 signing and verification",
        "tools_used": "fs_write,execute_bash",
        "files_modified": "src/jwt_utils.py",
        "scope_id": IDS["S1"]})
    IDS["EP1"] = r["id"]

def test_3_2_episodecreate_linked_to_issue():
    """3.2 EpisodeCreate linked to issue"""
    r = _call("EpisodeCreate", {
        "human_input": "Add token refresh endpoint",
        "agent_response": "Added refresh_token() with 7-day sliding window expiry",
        "scope_id": IDS["S1"],
        "related_issues": [IDS["I1"]]})
    IDS["EP2"] = r["id"]

def test_3_3_tagcreate_domain_tag():
    """3.3 TagCreate domain tag"""
    r = _call("TagCreate", {"label": "authentication", "facet": "domain"})
    IDS["TAG1"] = r["id"]

def test_3_4_tagcreate_hierarchical():
    """3.4 TagCreate hierarchical"""
    r = _call("TagCreate", {"label": "jwt", "facet": "domain", "broader": "authentication"})
    IDS["TAG2"] = r["id"]

def test_3_5_procedurecreate_with_code():
    """3.5 ProcedureCreate with code"""
    r = _call("ProcedureCreate", {
        "title": "JWT RS256 signing",
        "body": "import jwt\ndef sign(payload, key):\n  return jwt.encode(payload, key, algorithm='RS256')",
        "format": "text/x-python",
        "executable": True,
        "tags": ["jwt", "authentication"],
        "scope_id": IDS["S1"]})
    IDS["PROC1"] = r["id"]
    IDS["PROC1_V1"] = r["version_id"]

def test_3_6_resourcecreate():
    """3.6 ResourceCreate"""
    r = _call("ResourceCreate", {
        "uri": "file://src/jwt_utils.py",
        "title": "JWT utilities",
        "tags": ["jwt"],
        "scope_id": IDS["S1"]})
    IDS["RES1"] = r["id"]

def test_3_6b_resourcecreate_with_format_stores_dcterms_format():
    """3.6b ResourceCreate with format stores dcterms:format"""
    r = _call("ResourceCreate", {
        "source": "https://internal.example.com/auth-design.md",
        "format": "text/markdown",
        "title": "Auth Design Doc",
        "scope_id": IDS["S1"]})
    assert r.get("id"), f"should return resource ID, got: {r}"
    rows = _raw_query(
        "MATCH (n {id: $id}) RETURN n.`" + DCTERMS_SOURCE + "` AS src, "
        "n.`" + DCTERMS_FORMAT + "` AS fmt",
        {"id": r["id"]})
    assert rows[0]["src"] == "https://internal.example.com/auth-design.md"
    assert rows[0]["fmt"] == "text/markdown", f"expected format text/markdown, got: {rows[0]['fmt']}"

def test_3_6c_resourcecreate_mutual_exclusion_source_content_body_error():
    """3.6c ResourceCreate mutual exclusion: source + content_body → error"""
    r = _call("ResourceCreate", {
        "source": "https://example.com/doc",
        "content_body": "conflict",
        "title": "Should Fail"})
    assert r.get("error"), f"expected error, got: {r}"

def test_3_6d_resourcecreate_source_only_bookmark_no_upload():
    """3.6d ResourceCreate source-only → bookmark (no upload)"""
    r = _call("ResourceCreate", {
        "source": "https://docs.example.com/design-doc",
        "title": "SDK Release Process"})
    assert r.get("id")
    rows = _raw_query(
        "MATCH (n {id: $id}) RETURN n.`" + DCTERMS_SOURCE + "` AS src",
        {"id": r["id"]})
    src = rows[0]["src"] if rows else ""
    from urllib.parse import urlparse
    assert urlparse(str(src)).hostname == "docs.example.com", \
        f"expected the bookmark URL in source, got: {src}"
    assert "s3://" not in str(src), "bookmark should NOT upload to S3"

def test_3_6e_resourcecreate_error_no_params_error():
    """3.6e ResourceCreate error: no params → error"""
    r = _call("ResourceCreate", {"title": "Empty"})
    assert r.get("error"), f"expected error, got: {r}"

def test_3_6f_resourcecreate_error_copy_to_s3_without_source_error():
    """3.6f ResourceCreate error: copy_to_s3 without source → error"""
    r = _call("ResourceCreate", {"copy_to_s3": True, "content_body": "x"})
    assert r.get("error"), f"expected error, got: {r}"

# ═══════════════════════════════════════════════════════════════════════
# Phase 4: Debugging & Versioning
# ═══════════════════════════════════════════════════════════════════════


def test_4_1_episodecreate_debug_session():
    """4.1 EpisodeCreate debug session"""
    r = _call("EpisodeCreate", {
        "human_input": "Token verification fails with 'invalid signature'",
        "agent_response": "The public key was PEM-encoded but jwt.decode expects raw bytes. Fixed by reading key file.",
        "tools_used": "execute_bash,grep"})
    IDS["EP3"] = r["id"]

def test_4_2_procedureupdate_creates_v2():
    """4.2 ProcedureUpdate creates v2"""
    cur = _call("ProcedureGet", {"procedure_id": IDS["PROC1"],
                                 "include_body": False})["current_version"]
    assert cur == 1, cur
    r = _call("ProcedureUpdate", {
        "procedure_id": IDS["PROC1"], "expected_version": cur,
        "body": "import jwt\ndef sign(payload, key_path):\n  with open(key_path) as f:\n    key = f.read()\n  return jwt.encode(payload, key, algorithm='RS256')"})
    assert r["version_id"].endswith("/v/2")
    assert r["prev_version_id"] == IDS["PROC1_V1"]
    IDS["PROC1_V2"] = r["version_id"]

def test_4_2b_procedureupdate_over_mcp_without_expected_version_is_rejected():
    """4.2b ProcedureUpdate over MCP without expected_version is rejected"""
    t = _call_text("ProcedureUpdate", {"procedure_id": IDS["PROC1"], "body": "blind"})
    assert "expected_version" in t, t
    cur = _call("ProcedureGet", {"procedure_id": IDS["PROC1"],
                                 "include_body": False})["current_version"]
    assert cur == 2, f"blind write must not create a version: {cur}"

def test_4_3_annotationcreate_on_procedure():
    """4.3 AnnotationCreate on procedure"""
    r = _call("AnnotationCreate", {
        "target_id": IDS["PROC1"], "rating": 3,
        "comment": "Works but key loading is fragile",
        "context": "local dev"})
    IDS["ANN1"] = r["id"]

# ═══════════════════════════════════════════════════════════════════════
# Phase 5: Agent Handoff & Search
# ═══════════════════════════════════════════════════════════════════════


def test_5_1_graphsearch_decisions_procedures():
    """5.1 GraphSearch decisions+procedures"""
    r = _call("GraphSearch", {"query": "JWT authentication", "types": ["decision", "procedure"]})
    assert r.get("results"), "Should find JWT-related results"

def test_5_2_graphsearch_episodes():
    """5.2 GraphSearch episodes"""
    r = _call("GraphSearch", {"query": "token verification bug", "types": ["episode"]})
    assert "results" in r or "matches" in r

def test_5_3_tagsearch():
    """5.3 TagSearch"""
    r = _call("TagSearch", {"query": "auth", "facet": "domain"})
    assert r["count"] >= 1

def test_5_4_graphsearch_scoped_temporal():
    """5.4 GraphSearch scoped + temporal"""
    r = _call("GraphSearch", {"query": "auth", "scope_id": IDS["S1"], "since": "2020-01-01T00:00:00Z"})
    assert "results" in r or "matches" in r

def test_5_5_ibislistissues_open_in_scope():
    """5.5 IBISListIssues open in scope"""
    r = _call("IBISListIssues", {"scope_id": IDS["S1"]})
    assert isinstance(r.get("issues"), list)

def test_5_6_scopegetissues():
    """5.6 ScopeGetIssues"""
    r = _call("ScopeGetIssues", {"scope_id": IDS["S1"]})
    assert isinstance(r.get("issues"), list)

# ═══════════════════════════════════════════════════════════════════════
# Phase 6: ORR Decision with Override
# ═══════════════════════════════════════════════════════════════════════


def test_6_1_ibiscreateissue_sub_issue():
    """6.1 IBISCreateIssue sub-issue"""
    r = _call("IBISCreateIssue", {"text": "Is AuthService ready for production?", "parent_issue": IDS["I1"]})
    IDS["I2"] = r["id"]

def test_6_2_decisionrecord_with_override_approval():
    """6.2 DecisionRecord with override + approval"""
    r = _call("DecisionRecord", {
        "question": "Ship with p99 at 250ms?",
        "answer": "Yes — approved exception",
        "human_statement": "Tech lead approved shipping with elevated latency as a temporary exception",
        "approved_by": "tech-lead",
        "overrides": IDS["C2"],
        "scope_id": IDS["S1"]})
    IDS["D2"] = r["id"]

def test_6_3_decisionupdate_outcome():
    """6.3 DecisionUpdate outcome"""
    r = _call("DecisionUpdate", {
        "decision_id": IDS["D2"], "expected_version": 0,  # never versioned
        "outcome": "Shipped successfully, p99 dropped to 180ms after warmup",
        "status": "upheld"})
    # Metadata-only response carries the decision id (parity with
    # ConstraintUpdate; additive change in 2.36.0).
    assert "error" not in r, r
    assert r.get("id", "").endswith(IDS["D2"].rsplit("/", 1)[-1]), r

def test_6_4_decisionrecord_with_precedent():
    """6.4 DecisionRecord with precedent"""
    r = _call("DecisionRecord", {
        "question": "Add rate limiting?",
        "answer": "Yes, 100 req/s per user",
        "human_statement": "Following our auth decision precedent, we should add rate limiting at 100 req/s per user",
        "precedent": IDS["D1"], "scope_id": IDS["S1"]})
    IDS["D3"] = r["id"]
    edges = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{MEMORY}precededBy`]->(p) RETURN p.id AS pid",
        {"did": IDS["D3"]})
    assert edges[0]["pid"] == IDS["D1"]

# ═══════════════════════════════════════════════════════════════════════
# Phase 7: Metacognitive Analysis
# ═══════════════════════════════════════════════════════════════════════


def test_7_1_mcacritique():
    """7.1 MCACritique"""
    r = _call("MCACritique")
    assert "unanswered" in r, f"MCACritique missing 'unanswered' key: {list(r.keys())}"
    assert "conflicted" in r
    assert "unsupported" in r
    assert "summary" in r

def test_7_2_consultexpert():
    """7.2 ConsultExpert"""
    r = _call_text("ConsultExpert", {"problem": "Should we add OAuth2 support or keep simple JWT?"})
    assert r and len(r) > 10

# ═══════════════════════════════════════════════════════════════════════
# Phase 8: Open-world & Workload
# ═══════════════════════════════════════════════════════════════════════


def test_8_1_createentity_with_custom_type():
    """8.1 CreateEntity with custom type"""
    r = _call("CreateEntity", {"jsonld": json.dumps({
        "@type": "memory:Resource",
        "title": "AuthService API spec",
        "source": "https://example.com/auth-api.yaml"})})
    assert r["id"].startswith(f"{IRI_BASE}/resource/R-")

def test_8_2_createentity_with_custom_context():
    """8.2 CreateEntity with custom context"""
    r = _call("CreateEntity", {"jsonld": json.dumps({
        "@context": {"sec": "https://example.org/security#"},
        "@type": "ibis:Issue",
        "description": "How to handle token rotation?",
        "status": "open",
        "sec:threatLevel": "medium"})})
    assert r["id"].startswith(f"{IRI_BASE}/issue/I-")

def test_9_1_assign_blocking_issue_to_focus_scope():
    """9.1 Assign blocking issue to focus scope"""
    focus = _call("ScopeCreate", {"name": "scenario-focus", "kind": "focus"})
    IDS["focus"] = focus["id"]
    r = _call("ScopeAddMember", {"scope": focus["id"], "entity": IDS["I1"]})
    assert "id" not in r and "error" not in r

def test_9_2_graphquery_count_auth_decisions():
    """9.2 GraphQuery: count auth decisions"""
    r = _call("GraphQuery", {
        "cypher": f"MATCH (d:`{MEMORY}Decision`) WHERE d.`{MEMORY}question` CONTAINS 'JWT' RETURN count(d) AS c"})
    assert r["count"] == 1 and r["results"][0]["c"] > 0, f"Expected JWT decisions, got {r['results']}"

# ═══════════════════════════════════════════════════════════════════════
# Phase 9: Task DAG Workflow (depends_on, parent_task, TaskGet, phase template)
# ═══════════════════════════════════════════════════════════════════════


def test_9_3_taskcreate_with_depends_on_creates_dependency_chain():
    """9.3 TaskCreate with depends_on creates dependency chain"""
    t1 = _call("TaskCreate", {"title": "DAG: design auth", "scope_id": IDS["S1"]})
    IDS["DAG1"] = t1["id"]
    t2 = _call("TaskCreate", {"title": "DAG: implement auth", "scope_id": IDS["S1"],
                               "depends_on": [t1["id"]]})
    IDS["DAG2"] = t2["id"]
    assert "error" not in t2

def test_9_4_taskcreate_with_parent_task_creates_subtask():
    """9.4 TaskCreate with parent_task creates subtask"""
    parent = _call("TaskCreate", {"title": "DAG: auth epic", "scope_id": IDS["S1"]})
    IDS["DAG_PARENT"] = parent["id"]
    child = _call("TaskCreate", {"title": "DAG: auth subtask", "scope_id": IDS["S1"],
                                  "parent_task": parent["id"]})
    IDS["DAG_CHILD"] = child["id"]
    assert "error" not in child

def test_9_5_taskget_returns_full_info_package_children_constraints():
    """9.5 TaskGet returns full info package (children + constraints)"""
    r = _call("TaskGet", {"task_id": IDS["DAG_PARENT"]})
    assert "task" in r, f"TaskGet missing 'task' key: {list(r.keys())}"
    assert "children" in r, f"TaskGet missing 'children': {list(r.keys())}"
    assert any(c["id"] == IDS["DAG_CHILD"] for c in r["children"])

def test_9_6_taskget_brief_true_omits_children_and_constraints():
    """9.6 TaskGet brief=True omits children and constraints"""
    r = _call("TaskGet", {"task_id": IDS["DAG_PARENT"], "brief": True})
    assert "task" in r
    assert "children" not in r
    assert "constraints" not in r

def test_9_7_tasklist_brief_true_shows_dependency_edges():
    """9.7 TaskList brief=True shows dependency edges"""
    r = _call("TaskList", {"scope_id": IDS["S1"], "brief": True})
    dag2 = next((t for t in r["tasks"] if t.get("id") == IDS["DAG2"]), None)
    assert dag2, f"DAG2 not in brief list"
    assert "requires" in dag2, f"brief mode missing 'requires': {list(dag2.keys())}"
    assert IDS["DAG1"] in [dep if isinstance(dep, str) else dep.get("id") for dep in dag2["requires"]]

def test_9_8_phase_template_8_phase_chain_with_depends_on():
    """9.8 Phase template: 8-phase chain with depends_on"""
    scope = _call("ScopeCreate", {"name": "scenario-phases", "kind": "project"})
    IDS["PHASE_SCOPE"] = scope["id"]
    root = _call("TaskCreate", {"title": "Workflow: scenario", "scope_id": scope["id"]})
    IDS["PHASE_ROOT"] = root["id"]
    phases = ["DEFINE", "CHARACTERIZE", "DESIGN", "SPECIFY",
              "DECOMPOSE", "RED", "GREEN", "INTEGRATE"]
    prev_id = None
    phase_ids = []
    for phase in phases:
        kwargs = {"title": f"Phase: {phase}", "scope_id": scope["id"],
                  "parent_task": root["id"]}
        if prev_id:
            kwargs["depends_on"] = [prev_id]
        t = _call("TaskCreate", kwargs)
        assert "error" not in t, f"Failed to create {phase}: {t}"
        phase_ids.append(t["id"])
        prev_id = t["id"]
    IDS["PHASE_IDS"] = phase_ids
    # Verify root has 8 children
    r = _call("TaskGet", {"task_id": root["id"]})
    assert len(r.get("children", [])) == 8, f"Expected 8 children, got {len(r.get('children', []))}"

def test_9_9_taskupdate_superseded_verify_dag_integrity():
    """9.9 TaskUpdate superseded + verify DAG integrity"""
    # Mark first task as superseded (spiral-back)
    r = _call("TaskUpdate", {"task_id": IDS["DAG1"], "status": "superseded"})
    assert "error" not in r
    # Verify the dependent task still exists and has its dependency
    r = _call("TaskGet", {"task_id": IDS["DAG2"]})
    assert r["task"]["id"] == IDS["DAG2"]


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
