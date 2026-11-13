#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Scenario test: Building an Authentication Service.

Exercises all APIs through a realistic 8-phase software development workflow.
Two agents, multiple sessions, architectural decisions, debugging, ORR, handoff.

Runs against a deployed NeptuneMemory MCP server via the MCP client protocol.
Requires: NEPTUNE_GRAPH_ID, running graph backend.
"""
import asyncio, json, os, sys
import logging; logging.getLogger("botocore").setLevel(logging.WARNING)

from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters

if not os.environ.get("NEPTUNE_GRAPH_ID"):
    print("ERROR: Set NEPTUNE_GRAPH_ID to your test graph. See test/README.md")
    sys.exit(1)

_project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _project_dir)
from neptune_memory.graph import _is_local_endpoint
if not _is_local_endpoint():
    print("FATAL: Tests MUST run against a local Neptune Analytics container.")
    sys.exit(1)
from neptune_memory.vocab import *  # noqa: F403 — namespace constants
_server_path = os.path.join(_project_dir, "bin", "mcp-server")
import neptune_memory.graph as _graph
IRI_BASE = _graph._graph_endpoint()

PASS = FAIL = 0
IDS = {}

# ── MCP client helpers ────────────────────────────────────────────────

_session: ClientSession = None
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

def test(name):
    def decorator(fn):
        global PASS, FAIL
        try:
            fn()
            print(f"  ✓ {name}")
            PASS += 1
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            import traceback; traceback.print_exc()
            FAIL += 1
    return decorator

# ── Bootstrap ─────────────────────────────────────────────────────────

def _preamble():
    """Clear graph and bootstrap via direct server import (not MCP)."""
    import neptune_memory.server as _srv
    import neptune_memory.bootstrap as _bs
    _srv._raw_query("MATCH (n) DETACH DELETE n")
    _srv._raw_query("MATCH (n) RETURN count(n) AS c")
    _bs.bootstrap(_srv._raw_query)

# ═══════════════════════════════════════════════════════════════════════
# Phase 1: Project Setup
# ═══════════════════════════════════════════════════════════════════════

def phase1():
    print("\n── Phase 1: Project Setup ──")

    @test("1.1 ScopeCreate project")
    def _():
        r = _call("ScopeCreate", {"name": "AuthService", "kind": "project"})
        IDS["S1"] = r["id"]

    @test("1.2 ScopeCreate feature + ScopeAddChild (nested)")
    def _():
        r = _call("ScopeCreate", {"name": "API Design", "kind": "feature"})
        IDS["S2"] = r["id"]
        _call("ScopeAddChild", {"parent": IDS["S1"], "child": IDS["S2"]})

    @test("1.3 ScopeList finds project")
    def _():
        r = _call("ScopeList", {"kind": "project"})
        ids = [s["id"] for s in r["scopes"]]
        assert IDS["S1"] in ids

    @test("1.4 DecisionRecord for constraints")
    def _():
        r = _call("DecisionRecord", {"question": "Security requirements?",
                                      "answer": "TLS required, p99 < 200ms",
                                      "human_statement": "We decided all endpoints must use TLS and latency p99 must be under 200ms",
                                      "scope_id": IDS["S1"]})
        IDS["D1"] = r["id"]

    @test("1.5 ConstraintAdd with verification")
    def _():
        r = _call("ConstraintAdd", {"text": "All endpoints must use TLS",
                                     "source_decision": IDS["D1"], "scope_id": IDS["S1"],
                                     "verifiable": True, "verification_method": "curl --insecure should fail"})
        IDS["C1"] = r["id"]

    @test("1.6 ConstraintAdd second")
    def _():
        r = _call("ConstraintAdd", {"text": "Latency p99 < 200ms",
                                     "source_decision": IDS["D1"], "scope_id": IDS["S1"]})
        IDS["C2"] = r["id"]

    @test("1.7 ConstraintList")
    def _():
        r = _call("ConstraintList", {"scope_id": IDS["S1"]})
        assert r["constraints"]

    @test("1.8 TaskCreate")
    def _():
        r = _call("TaskCreate", {"title": "Design auth API", "priority": "high", "scope_id": IDS["S1"]})
        IDS["T1"] = r["id"]

    @test("1.9 TaskList scoped")
    def _():
        r = _call("TaskList", {"scope_id": IDS["S1"]})
        assert r["count"] >= 1
        assert any(t["id"] == IDS["T1"] for t in r["tasks"])

# ═══════════════════════════════════════════════════════════════════════
# Phase 2: Architectural Decision (IBIS)
# ═══════════════════════════════════════════════════════════════════════

def phase2():
    print("\n── Phase 2: Architectural Decision ──")

    @test("2.1 IBISCreateIssue")
    def _():
        r = _call("IBISCreateIssue", {"text": "JWT or session cookies for auth?",
                                      "scope_id": IDS["S1"]})
        IDS["I1"] = r["id"]

    @test("2.2 ScopeAddMember issue to project")
    def _():
        r = _call("ScopeAddMember", {"scope": IDS["S1"], "entity": IDS["I1"]})
        assert "id" not in r and "error" not in r

    @test("2.3 IBISAddPosition (JWT)")
    def _():
        r = _call("IBISAddPosition", {"text": "JWT — stateless, scalable", "addresses": IDS["I1"]})
        IDS["P1"] = r["id"]

    @test("2.4 IBISAddPosition (cookies)")
    def _():
        r = _call("IBISAddPosition", {"text": "Session cookies — simpler, httpOnly", "addresses": IDS["I1"]})
        IDS["P2"] = r["id"]

    @test("2.5 IBISAddArgument with warrant")
    def _():
        r = _call("IBISAddArgument", {
            "claim": "JWT eliminates session store",
            "supports": IDS["P1"],
            "warrant": "Stateless = no Redis/DB for sessions"})
        IDS["A1"] = r["id"]

    @test("2.6 IBISAddArgument opposing")
    def _():
        r = _call("IBISAddArgument", {
            "claim": "Cookies are vulnerable to CSRF without SameSite",
            "opposes": IDS["P2"]})
        IDS["A2"] = r["id"]

    @test("2.7 IBISAddEvidence")
    def _():
        r = _call("IBISAddEvidence", {
            "summary": "OWASP JWT Security Cheat Sheet",
            "uri": "https://cheatsheetseries.owasp.org/cheatsheets/JSON_Web_Token_for_Java_Cheat_Sheet.html",
            "scope_id": IDS["S1"]})
        IDS["EV1"] = r["id"]

    @test("2.8 IBISAddArgument with evidence grounds")
    def _():
        r = _call("IBISAddArgument", {
            "claim": "JWT is the industry standard for API auth",
            "supports": IDS["P1"],
            "warrant": "Industry-standard solutions have proven security and tooling support",
            "grounds": [IDS["EV1"]]})
        IDS["A3"] = r["id"]

    @test("2.9 IBISGetIssue full detail")
    def _():
        r = _call("IBISGetIssue", {"issue_id": IDS["I1"]})
        assert "JWT" in str(r)

    @test("2.10 IBISResolveIssue adopts JWT")
    def _():
        r = _call("IBISResolveIssue", {"issue_id": IDS["I1"], "adopted_position": IDS["P1"]})
        assert r.get("adopted") == IDS["P1"]

    @test("2.11 DecisionCreate linked to IBIS rationale")
    def _():
        r = _call("DecisionCreate", {
            "question": "JWT or session cookies?",
            "answer": "JWT — stateless, scalable",
            "rationale_issue": IDS["I1"],
            "scope_id": IDS["S1"]})
        IDS["D1"] = r["id"]

    @test("2.12 TaskUpdate done")
    def _():
        _call("Submit", {"task_id": IDS["T1"]})
        _call("Claim", {"task_id": IDS["T1"]})
        r = _call("TaskUpdate", {"task_id": IDS["T1"], "status": "done"})
        assert "id" not in r and "error" not in r

    @test("2.13 IBISListIssues scoped")
    def _():
        r = _call("IBISListIssues", {"scope_id": IDS["S1"]})
        assert any(i["id"] == IDS["I1"] for i in r["issues"])

    @test("2.14 IBISTraceIssues")
    def _():
        r = _call("IBISTraceIssues", {"issue_ids": [IDS["I1"]]})
        assert r["count"] > 0, f"Expected interactions for issue, got count={r['count']}"

# ═══════════════════════════════════════════════════════════════════════
# Phase 3: Implementation & Episodic Memory
# ═══════════════════════════════════════════════════════════════════════

def phase3():
    print("\n── Phase 3: Implementation ──")

    @test("3.1 EpisodeCreate with metadata")
    def _():
        r = _call("EpisodeCreate", {
            "human_input": "Implement JWT signing",
            "agent_response": "Created jwt_utils.py with RS256 signing and verification",
            "tools_used": "fs_write,execute_bash",
            "files_modified": "src/jwt_utils.py",
            "scope_id": IDS["S1"]})
        IDS["EP1"] = r["id"]

    @test("3.2 EpisodeCreate linked to issue")
    def _():
        r = _call("EpisodeCreate", {
            "human_input": "Add token refresh endpoint",
            "agent_response": "Added refresh_token() with 7-day sliding window expiry",
            "scope_id": IDS["S1"],
            "related_issues": [IDS["I1"]]})
        IDS["EP2"] = r["id"]

    @test("3.3 TagCreate domain tag")
    def _():
        r = _call("TagCreate", {"label": "authentication", "facet": "domain"})
        IDS["TAG1"] = r["id"]

    @test("3.4 TagCreate hierarchical")
    def _():
        r = _call("TagCreate", {"label": "jwt", "facet": "domain", "broader": "authentication"})
        IDS["TAG2"] = r["id"]

    @test("3.5 ProcedureCreate with code")
    def _():
        r = _call("ProcedureCreate", {
            "title": "JWT RS256 signing",
            "body": "import jwt\ndef sign(payload, key):\n  return jwt.encode(payload, key, algorithm='RS256')",
            "format": "text/x-python",
            "executable": True,
            "tags": ["jwt", "authentication"],
            "scope_id": IDS["S1"]})
        IDS["PROC1"] = r["id"]
        IDS["PROC1_V1"] = r["version_id"]

    @test("3.6 ResourceCreate")
    def _():
        r = _call("ResourceCreate", {
            "uri": "file://src/jwt_utils.py",
            "title": "JWT utilities",
            "tags": ["jwt"],
            "scope_id": IDS["S1"]})
        IDS["RES1"] = r["id"]

    @test("3.6b ResourceCreate with format stores dcterms:format")
    def _():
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

    @test("3.6c ResourceCreate mutual exclusion: source + content_body → error")
    def _():
        r = _call("ResourceCreate", {
            "source": "https://example.com/doc",
            "content_body": "conflict",
            "title": "Should Fail"})
        assert r.get("error"), f"expected error, got: {r}"

    @test("3.6d ResourceCreate source-only → bookmark (no upload)")
    def _():
        r = _call("ResourceCreate", {
            "source": "https://docs.example.com/design-doc",
            "title": "SDK Release Process"})
        assert r.get("id")
        rows = _raw_query(
            "MATCH (n {id: $id}) RETURN n.`" + DCTERMS_SOURCE + "` AS src",
            {"id": r["id"]})
        src = rows[0]["src"] if rows else ""
        assert "docs.example.com" in src, f"expected the bookmark URL in source, got: {src}"
        assert "s3://" not in str(src), "bookmark should NOT upload to S3"

    @test("3.6e ResourceCreate error: no params → error")
    def _():
        r = _call("ResourceCreate", {"title": "Empty"})
        assert r.get("error"), f"expected error, got: {r}"

    @test("3.6f ResourceCreate error: copy_to_s3 without source → error")
    def _():
        r = _call("ResourceCreate", {"copy_to_s3": True, "content_body": "x"})
        assert r.get("error"), f"expected error, got: {r}"

# ═══════════════════════════════════════════════════════════════════════
# Phase 4: Debugging & Versioning
# ═══════════════════════════════════════════════════════════════════════

def phase4():
    print("\n── Phase 4: Debugging ──")

    @test("4.1 EpisodeCreate debug session")
    def _():
        r = _call("EpisodeCreate", {
            "human_input": "Token verification fails with 'invalid signature'",
            "agent_response": "The public key was PEM-encoded but jwt.decode expects raw bytes. Fixed by reading key file.",
            "tools_used": "execute_bash,grep"})
        IDS["EP3"] = r["id"]

    @test("4.2 ProcedureUpdate creates v2")
    def _():
        cur = _call("ProcedureGet", {"procedure_id": IDS["PROC1"],
                                     "include_body": False})["current_version"]
        assert cur == 1, cur
        r = _call("ProcedureUpdate", {
            "procedure_id": IDS["PROC1"], "expected_version": cur,
            "body": "import jwt\ndef sign(payload, key_path):\n  with open(key_path) as f:\n    key = f.read()\n  return jwt.encode(payload, key, algorithm='RS256')"})
        assert r["version_id"].endswith("/v/2")
        assert r["prev_version_id"] == IDS["PROC1_V1"]
        IDS["PROC1_V2"] = r["version_id"]

    @test("4.2b ProcedureUpdate over MCP without expected_version is rejected")
    def _():
        t = _call_text("ProcedureUpdate", {"procedure_id": IDS["PROC1"], "body": "blind"})
        assert "expected_version" in t, t
        cur = _call("ProcedureGet", {"procedure_id": IDS["PROC1"],
                                     "include_body": False})["current_version"]
        assert cur == 2, f"blind write must not create a version: {cur}"

    @test("4.3 AnnotationCreate on procedure")
    def _():
        r = _call("AnnotationCreate", {
            "target_id": IDS["PROC1"], "rating": 3,
            "comment": "Works but key loading is fragile",
            "context": "local dev"})
        IDS["ANN1"] = r["id"]

# ═══════════════════════════════════════════════════════════════════════
# Phase 5: Agent Handoff & Search
# ═══════════════════════════════════════════════════════════════════════

def phase5():
    print("\n── Phase 5: Agent Handoff ──")

    @test("5.1 GraphSearch decisions+procedures")
    def _():
        r = _call("GraphSearch", {"query": "JWT authentication", "types": ["decision", "procedure"]})
        assert r.get("results"), "Should find JWT-related results"

    @test("5.2 GraphSearch episodes")
    def _():
        r = _call("GraphSearch", {"query": "token verification bug", "types": ["episode"]})
        assert "results" in r or "matches" in r

    @test("5.3 TagSearch")
    def _():
        r = _call("TagSearch", {"query": "auth", "facet": "domain"})
        assert r["count"] >= 1

    @test("5.4 GraphSearch scoped + temporal")
    def _():
        r = _call("GraphSearch", {"query": "auth", "scope_id": IDS["S1"], "since": "2020-01-01T00:00:00Z"})
        assert "results" in r or "matches" in r

    @test("5.5 IBISListIssues open in scope")
    def _():
        r = _call("IBISListIssues", {"scope_id": IDS["S1"]})
        assert isinstance(r.get("issues"), list)

    @test("5.6 ScopeGetIssues")
    def _():
        r = _call("ScopeGetIssues", {"scope_id": IDS["S1"]})
        assert isinstance(r.get("issues"), list)

# ═══════════════════════════════════════════════════════════════════════
# Phase 6: ORR Decision with Override
# ═══════════════════════════════════════════════════════════════════════

def phase6():
    print("\n── Phase 6: ORR ──")

    @test("6.1 IBISCreateIssue sub-issue")
    def _():
        r = _call("IBISCreateIssue", {"text": "Is AuthService ready for production?", "parent_issue": IDS["I1"]})
        IDS["I2"] = r["id"]

    @test("6.2 DecisionRecord with override + approval")
    def _():
        r = _call("DecisionRecord", {
            "question": "Ship with p99 at 250ms?",
            "answer": "Yes — approved exception",
            "human_statement": "Tech lead approved shipping with elevated latency as a temporary exception",
            "approved_by": "tech-lead",
            "overrides": IDS["C2"],
            "scope_id": IDS["S1"]})
        IDS["D2"] = r["id"]

    @test("6.3 DecisionUpdate outcome")
    def _():
        r = _call("DecisionUpdate", {
            "decision_id": IDS["D2"], "expected_version": 0,  # never versioned
            "outcome": "Shipped successfully, p99 dropped to 180ms after warmup",
            "status": "upheld"})
        # Metadata-only response carries the decision id (parity with
        # ConstraintUpdate; additive change in 2.36.0).
        assert "error" not in r, r
        assert r.get("id", "").endswith(IDS["D2"].rsplit("/", 1)[-1]), r

    @test("6.4 DecisionRecord with precedent")
    def _():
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

def phase7():
    print("\n── Phase 7: MCA ──")

    @test("7.1 MCACritique")
    def _():
        r = _call("MCACritique")
        assert "unanswered" in r, f"MCACritique missing 'unanswered' key: {list(r.keys())}"
        assert "conflicted" in r
        assert "unsupported" in r
        assert "summary" in r

    @test("7.2 ConsultExpert")
    def _():
        r = _call_text("ConsultExpert", {"problem": "Should we add OAuth2 support or keep simple JWT?"})
        assert r and len(r) > 10

# ═══════════════════════════════════════════════════════════════════════
# Phase 8: Open-world & Workload
# ═══════════════════════════════════════════════════════════════════════

def phase8():
    print("\n── Phase 8: Open-world & Workload ──")

    @test("8.1 CreateEntity with custom type")
    def _():
        r = _call("CreateEntity", {"jsonld": json.dumps({
            "@type": "memory:Resource",
            "title": "AuthService API spec",
            "source": "https://example.com/auth-api.yaml"})})
        assert r["id"].startswith(f"{IRI_BASE}/resource/R-")

    @test("8.2 CreateEntity with custom context")
    def _():
        r = _call("CreateEntity", {"jsonld": json.dumps({
            "@context": {"sec": "https://example.org/security#"},
            "@type": "ibis:Issue",
            "description": "How to handle token rotation?",
            "status": "open",
            "sec:threatLevel": "medium"})})
        assert r["id"].startswith(f"{IRI_BASE}/issue/I-")

    @test("9.1 Assign blocking issue to focus scope")
    def _():
        focus = _call("ScopeCreate", {"name": "scenario-focus", "kind": "focus"})
        IDS["focus"] = focus["id"]
        r = _call("ScopeAddMember", {"scope": focus["id"], "entity": IDS["I1"]})
        assert "id" not in r and "error" not in r

    @test("9.2 GraphQuery: count auth decisions")
    def _():
        r = _call("GraphQuery", {
            "cypher": f"MATCH (d:`{MEMORY}Decision`) WHERE d.`{MEMORY}question` CONTAINS 'JWT' RETURN count(d) AS c"})
        assert r["count"] == 1 and r["results"][0]["c"] > 0, f"Expected JWT decisions, got {r['results']}"

# ═══════════════════════════════════════════════════════════════════════
# Phase 9: Task DAG Workflow (depends_on, parent_task, TaskGet, phase template)
# ═══════════════════════════════════════════════════════════════════════

def phase9():
    print("\n── Phase 9: Task DAG Workflow ──")

    @test("9.3 TaskCreate with depends_on creates dependency chain")
    def _():
        t1 = _call("TaskCreate", {"title": "DAG: design auth", "scope_id": IDS["S1"]})
        IDS["DAG1"] = t1["id"]
        t2 = _call("TaskCreate", {"title": "DAG: implement auth", "scope_id": IDS["S1"],
                                   "depends_on": [t1["id"]]})
        IDS["DAG2"] = t2["id"]
        assert "error" not in t2

    @test("9.4 TaskCreate with parent_task creates subtask")
    def _():
        parent = _call("TaskCreate", {"title": "DAG: auth epic", "scope_id": IDS["S1"]})
        IDS["DAG_PARENT"] = parent["id"]
        child = _call("TaskCreate", {"title": "DAG: auth subtask", "scope_id": IDS["S1"],
                                      "parent_task": parent["id"]})
        IDS["DAG_CHILD"] = child["id"]
        assert "error" not in child

    @test("9.5 TaskGet returns full info package (children + constraints)")
    def _():
        r = _call("TaskGet", {"task_id": IDS["DAG_PARENT"]})
        assert "task" in r, f"TaskGet missing 'task' key: {list(r.keys())}"
        assert "children" in r, f"TaskGet missing 'children': {list(r.keys())}"
        assert any(c["id"] == IDS["DAG_CHILD"] for c in r["children"])

    @test("9.6 TaskGet brief=True omits children and constraints")
    def _():
        r = _call("TaskGet", {"task_id": IDS["DAG_PARENT"], "brief": True})
        assert "task" in r
        assert "children" not in r
        assert "constraints" not in r

    @test("9.7 TaskList brief=True shows dependency edges")
    def _():
        r = _call("TaskList", {"scope_id": IDS["S1"], "brief": True})
        dag2 = next((t for t in r["tasks"] if t.get("id") == IDS["DAG2"]), None)
        assert dag2, f"DAG2 not in brief list"
        assert "requires" in dag2, f"brief mode missing 'requires': {list(dag2.keys())}"
        assert IDS["DAG1"] in [dep if isinstance(dep, str) else dep.get("id") for dep in dag2["requires"]]

    @test("9.8 Phase template: 8-phase chain with depends_on")
    def _():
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

    @test("9.9 TaskUpdate superseded + verify DAG integrity")
    def _():
        # Mark first task as superseded (spiral-back)
        r = _call("TaskUpdate", {"task_id": IDS["DAG1"], "status": "superseded"})
        assert "error" not in r
        # Verify the dependent task still exists and has its dependency
        r = _call("TaskGet", {"task_id": IDS["DAG2"]})
        assert r["task"]["id"] == IDS["DAG2"]

# ═══════════════════════════════════════════════════════════════════════
# Main — launch MCP server and run all phases
# ═══════════════════════════════════════════════════════════════════════

async def _run():
    global _session, _loop
    _loop = asyncio.get_event_loop()
    env = dict(os.environ)
    server_params = StdioServerParameters(
        command="python3", args=[_server_path], env=env)

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            _session = session

            # Run sync test code in a thread so _call() can use loop.run_until_complete
            def _run_phases():
                try:
                    _preamble()
                    phase1()
                    phase2()
                    phase3()
                    phase4()
                    phase5()
                    phase6()
                    phase7()
                    phase8()
                    phase9()
                finally:
                    _raw_query("MATCH (n) DETACH DELETE n")

            await asyncio.get_event_loop().run_in_executor(None, _run_phases)

    print(f"\n{'='*50}")
    w = len(f"Scenario: {PASS} passed, {FAIL} failed") + 4
    print("┌" + "─" * w + "┐")
    print(f"│  Scenario: {PASS} passed, {FAIL} failed  │")
    print("└" + "─" * w + "┘")
    if FAIL:
        sys.exit(1)

if __name__ == "__main__":
    asyncio.run(_run())
