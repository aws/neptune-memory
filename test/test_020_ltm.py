#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for MCP tools in mcp-server.

Tests run against a Neptune Analytics graph.
Set NEPTUNE_GRAPH_ID to your test graph. See test/README.md.
"""
import contextlib, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

# ── Scope helper (TaskCreate requires scope_id or parent_task) ─────────
def _test_scope():
    """Create a throwaway scope for tests that just need a scope_id."""
    return json.loads(ScopeCreate('test-020-scope', kind='project'))['id']

@contextlib.contextmanager
def _graph_episodes():
    """Write episodes to the graph for a test that reads them back from it.

    The default NEPTUNE_MEMORY_EPISODE_STORAGE is local (JSONL only), so a
    test that queries the graph for an episode must not depend on the
    caller's environment."""
    saved = os.environ.get("NEPTUNE_MEMORY_EPISODE_STORAGE")
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "graph"
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("NEPTUNE_MEMORY_EPISODE_STORAGE", None)
        else:
            os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = saved

# ── Test 0: Verify bin/setup bootstrapped correctly (no preamble) ──────

@test("Setup: graph bootstrapped with GraphVersion and StatusScheme", preamble=False)
def _():
    result = bs.verify(_raw_query)
    assert result["graph_version"] == bs.GRAPH_VERSION_ID
    assert result["status_count"] >= 14
    _clear()

# ── Test 1: Verify preamble re-bootstraps after clear ──────────────────

@test("Preamble: re-bootstraps correctly after clear")
def _():
    # Preamble already ran (clear + bootstrap). Just verify.
    result = bs.verify(_raw_query)
    assert result["graph_version"] == bs.GRAPH_VERSION_ID
    assert result["status_count"] == 15

# ── EpisodeCreate ──────────────────────────────────────────────────────

@test("EpisodeCreate basic")
def _():
    with _graph_episodes():
        r = json.loads(EpisodeCreate("hello", "world"))
    assert r["id"].startswith(f"{IRI_BASE}/episode/E-")
    assert r["session_id"]
    assert r["created"]
    _assert_ia(r["id"])

@test("EpisodeCreate with all params")
def _():
    with _graph_episodes():
        r = json.loads(EpisodeCreate("q", "a", summary="sum", tools_used="grep,fs_read",
                                      files_modified="a.py,b.py", related_issues=[]))
    rows = _raw_query(f"MATCH (e {{id: $eid}}) RETURN e.`{DCTERMS}abstract` AS abs, e.`{MEMORY_VOCAB}tools_used` AS tools, e.`{MEMORY_VOCAB}files_modified` AS files",
                       {"eid": r["id"]})
    assert rows[0]["abs"] == "sum"
    assert rows[0]["tools"] == "grep,fs_read"
    assert rows[0]["files"] == "a.py,b.py"
    _assert_ia(r["id"])

@test("EpisodeCreate secrets redaction")
def _():
    with _graph_episodes():
        r = json.loads(EpisodeCreate("key is AKIAIOSFODNN7EXAMPLE", "ok"))
    assert r.get("redacted"), "Should have redaction warnings"
    rows = _raw_query(f"MATCH (e {{id: $eid}}) RETURN e.`{DCTERMS}description` AS text", {"eid": r["id"]})
    assert "REDACTED" in rows[0]["text"]
    _assert_ia(r["id"])

@test("EpisodeCreate scope edge")
def _():
    scope = json.loads(ScopeCreate("ep-scope-test", kind="project"))
    with _graph_episodes():
        r = json.loads(EpisodeCreate("q", "a", scope_id=scope["id"]))
    edges = _raw_query(f"MATCH (e {{id: $eid}})-[:`{DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS sid", {"eid": r["id"]})
    sids = {e["sid"] for e in edges}
    assert scope["id"] in sids, f"Scope {scope['id']} not in isPartOf targets: {sids}"

@test("EpisodeGet graph path: full fields, scope, not found")
def _():
    import tempfile
    saved = {k: os.environ.get(k) for k in ("NEPTUNE_MEMORY_EPISODE_STORAGE", "NEPTUNE_MEMORY_EPISODE_DIR")}
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "graph"
    os.environ["NEPTUNE_MEMORY_EPISODE_DIR"] = tempfile.mkdtemp()   # no local copy: graph path only
    try:
        scope = json.loads(ScopeCreate("ep-get-scope", kind="project"))
        r = json.loads(EpisodeCreate("question text", "answer text", scope_id=scope["id"]))
        for form in (r["id"], "episode/" + r["id"].split("/")[-1], r["id"].split("/")[-1]):
            g = json.loads(EpisodeGet(form))
            assert g["found_in"] == "graph", g
            assert g["id"] == r["id"]
            assert g["description"] == "question text"
            assert g["agent_response"] == "answer text"
            assert g["scope_id"] == scope["id"], g
        assert json.loads(EpisodeGet("E-00000000"))["error"] == "not_found"
        assert json.loads(EpisodeGet("../E-00000000"))["error"] == "invalid_episode_id"
        assert json.loads(EpisodeGet(r["id"], max_chars=0))["error"] == "invalid_max_chars"
        capped = json.loads(EpisodeGet(r["id"], max_chars=3))
        assert capped["description"] == "que" and capped["description_length"] == 13
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

@test("EpisodeGet: a possibly cut pre-2.45 local copy reads the graph instead")
def _():
    import tempfile
    from neptune_memory import episodes
    saved = {k: os.environ.get(k) for k in ("NEPTUNE_MEMORY_EPISODE_STORAGE", "NEPTUNE_MEMORY_EPISODE_DIR")}
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "graph"
    base = tempfile.mkdtemp()
    os.environ["NEPTUNE_MEMORY_EPISODE_DIR"] = base
    try:
        full_q = "q" * 2500
        r = json.loads(EpisodeCreate(full_q, "answer text"))
        # A local record as a pre-2.45.0 hook wrote it: the prompt cut at 2000.
        d = os.path.join(base, episodes._safe_component(os.environ["NEPTUNE_GRAPH_ID"]),
                         episodes._safe_component(os.environ.get("NEPTUNE_MEMORY_USER_LOGIN",
                                                                 os.environ.get("USER", "unknown"))),
                         episodes._safe_component(episodes._HOST), "2026-10-01")
        os.makedirs(d)
        with open(os.path.join(d, "old_s-1.jsonl"), "w") as f:
            f.write(json.dumps({"@id": r["id"], "dcterms:description": full_q[:2000],
                                "memory:agentResponse": "answer text"}) + "\n")
        assert episodes.episode_get(r["id"])["dcterms:description"] == full_q[:2000]
        g = json.loads(EpisodeGet(r["id"]))
        assert g["found_in"] == "local" and g["text_from_graph"] == ["description"], g
        assert g["description"] == full_q and "possibly_truncated" not in g
        assert g["agent_response"] == "answer text"
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

@test("EpisodeCreate provenance edge")
def _():
    issue = json.loads(IBISCreateIssue("Episode subject test"))
    with _graph_episodes():
        r = json.loads(EpisodeCreate("q", "a", related_issues=[issue["id"]]))
    edges = _raw_query(f"MATCH (e {{id: $eid}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid", {"eid": r["id"]})
    assert edges, "Should have provenance edge"
    # G2: verify dcterms:subject direction is Episode→Issue
    subj = _raw_query(f"MATCH (e {{id: $eid}})-[:`{DCTERMS_SUBJECT}`]->(i {{id: $iid}}) RETURN i.id AS iid",
                      {"eid": r["id"], "iid": issue["id"]})
    assert subj, "dcterms:subject should be Episode→Issue"
    _assert_ia(r["id"])

# ── DecisionRecord / DecisionCreate / DecisionUpdate ───────────────────

@test("DecisionRecord basic")
def _():
    r = json.loads(DecisionRecord(question="use X or Y?", answer="use X",
                                   human_statement="We should use X because it is simpler"))
    assert r["id"].startswith(f"{IRI_BASE}/decision/D-")
    rows = _raw_query(f"MATCH (d {{id: $did}}) RETURN d.`{MEMORY_VOCAB}question` AS q, d.`{MEMORY_VOCAB}answer` AS a",
                       {"did": r["id"]})
    assert rows[0]["q"] == "use X or Y?"
    assert rows[0]["a"] == "use X"
    # Status is an edge to SKOS Concept
    sedges = _raw_query(f"MATCH (d {{id: $did}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid", {"did": r["id"]})
    assert sedges[0]["sid"] == f"{MEMORY_VOCAB}status-active"
    _assert_ia(r["id"])

@test("DecisionCreate with rationale issue")
def _():
    # Build a complete IBIS chain: Issue → Position → Argument (with warrant) → Evidence → Resolve
    ir = IBISCreateIssue("test issue for decision")
    iid = json.loads(ir)["id"]
    pos = json.loads(IBISAddPosition("The chosen answer", iid))
    ev = json.loads(IBISAddEvidence("Supporting data for the decision"))
    json.loads(IBISAddArgument("This is the best approach", supports=pos["id"],
                               warrant="Evidence supports this conclusion",
                               grounds=[ev["id"]]))
    json.loads(IBISResolveIssue(iid, adopted_position=pos["id"]))
    r = json.loads(DecisionCreate("q?", "a", rationale_issue=iid))
    edges = _raw_query(f"MATCH (d {{id: $did}})-[:`{MEMORY_RATIONALE_IN}`]->(i) RETURN i.id AS iid", {"did": r["id"]})
    assert edges and edges[0]["iid"] == iid
    _assert_ia(r["id"])
    _raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": iid})

@test("DecisionRecord with precedent")
def _():
    r1 = json.loads(DecisionRecord(question="first?", answer="yes",
                                    human_statement="Yes we should do the first thing"))
    r2 = json.loads(DecisionRecord(question="second?", answer="also yes",
                                    human_statement="Also yes for the second decision",
                                    precedent=r1["id"]))
    edges = _raw_query(f"MATCH (d {{id: $did}})-[:`{MEMORY_PRECEDED_BY}`]->(p) RETURN p.id AS pid", {"did": r2["id"]})
    assert edges and edges[0]["pid"] == r1["id"]
    _assert_ia(r2["id"])

@test("DecisionRecord with override")
def _():
    dec_for_cn = _quick_decision("Deploy policy?", "No Friday deploys")
    cr = ConstraintAdd("no deploys on Friday", source_decision=dec_for_cn)
    cid = json.loads(cr)["id"]
    r = json.loads(DecisionRecord(question="deploy now?", answer="yes",
                                   human_statement="Manager approved the Friday deploy exception",
                                   approved_by="manager", overrides=cid))
    rows = _raw_query(f"MATCH (d {{id: $did}}) RETURN d.`{MEMORY_VOCAB}approvedBy` AS ab", {"did": r["id"]})
    assert rows[0]["ab"] == "manager"
    edges = _raw_query(f"MATCH (d {{id: $did}})-[:`{MEMORY_OVERRIDES}`]->(c) RETURN c.id AS cid", {"did": r["id"]})
    assert edges
    _assert_ia(r["id"])
    _raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": cid})

@test("DecisionUpdate outcome")
def _():
    r = json.loads(DecisionRecord(question="q?", answer="a",
                                   human_statement="Decided to go with option A"))
    json.loads(DecisionUpdate(r["id"], outcome="worked great", status="upheld",
                              expected_version=0))
    rows = _raw_query(f"MATCH (d {{id: $did}}) RETURN d.`{MEMORY_VOCAB}outcome` AS o",
                       {"did": r["id"]})
    assert rows[0]["o"] == "worked great"
    sedges = _raw_query(f"MATCH (d {{id: $did}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid", {"did": r["id"]})
    assert sedges[0]["sid"] == f"{MEMORY_VOCAB}status-upheld"
    _assert_ia(r["id"])

# ── ProcedureCreate / ProcedureUpdate ──────────────────────────────────

@test("ProcedureCreate basic")
def _():
    r = json.loads(ProcedureCreate("my proc", "echo hello"))
    assert r["id"].startswith(f"{IRI_BASE}/procedure/PR-")
    assert r["version_id"].endswith("/v/1")
    rows = _raw_query(f"MATCH (p {{id: $pid}}) RETURN p.`{DCTERMS}title` AS t", {"pid": r["id"]})
    assert rows[0]["t"] == "my proc"
    _assert_ia(r["id"])

@test("ProcedureCreate with format and tags")
def _():
    r = json.loads(ProcedureCreate("shell proc", "#!/bin/bash\necho hi", format="text/x-sh",
                                    tags=["devops", "shell"]))
    assert len(r["tags_resolved"]) == 2
    vrows = _raw_query(f"MATCH (v {{id: $vid}}) RETURN v.`{DCTERMS}format` AS fmt",
                        {"vid": r["version_id"]})
    assert vrows[0]["fmt"] == "text/x-sh"
    # Note: executable is deprecated and no longer stored by ProcedureCreate
    _assert_ia(r["id"])
    _assert_ia(r["version_id"], expect_provenance=False)

@test("ProcedureCreate version chain")
def _():
    r = json.loads(ProcedureCreate("versioned", "v1 body"))
    # latest-version edge exists
    edges = _raw_query(f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) RETURN v.id AS vid", {"pid": r["id"]})
    assert edges and edges[0]["vid"] == r["version_id"]
    # version-history edge exists
    edges = _raw_query(f"MATCH (v {{id: $vid}})-[:`{IANA_VER_HISTORY}`]->(p) RETURN p.id AS pid", {"vid": r["version_id"]})
    assert edges and edges[0]["pid"] == r["id"]
    _assert_ia(r["id"])
    _assert_ia(r["version_id"], expect_provenance=False)

@test("ProcedureCreate secrets redaction")
def _():
    r = json.loads(ProcedureCreate("secret proc", "key=AKIAIOSFODNN7EXAMPLE"))
    assert r.get("redacted")
    _assert_ia(r["id"])

@test("ProcedureUpdate creates new version")
def _():
    r1 = json.loads(ProcedureCreate("updatable", "v1"))
    r2 = json.loads(ProcedureUpdate(r1["id"], body="v2 body", expected_version=1))
    assert r2["version_id"].endswith("/v/2")
    assert r2["prev_version_id"] == r1["version_id"]
    # latest-version now points to v2
    edges = _raw_query(f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) RETURN v.id AS vid", {"pid": r1["id"]})
    assert edges[0]["vid"] == r2["version_id"]
    # predecessor-version edge
    edges = _raw_query(f"MATCH (v {{id: $vid}})-[:`{IANA_PRED_VER}`]->(old) RETURN old.id AS oid", {"vid": r2["version_id"]})
    assert edges[0]["oid"] == r1["version_id"]
    _assert_ia(r1["id"])

@test("ProcedureUpdate title only (no new version)")
def _():
    r1 = json.loads(ProcedureCreate("old title", "body"))
    r2 = json.loads(ProcedureUpdate(r1["id"], title="new title", expected_version=1))
    assert "version_id" not in r2  # no new version
    rows = _raw_query(f"MATCH (p {{id: $pid}}) RETURN p.`{DCTERMS}title` AS t", {"pid": r1["id"]})
    assert rows[0]["t"] == "new title"
    _assert_ia(r1["id"])

@test("ProcedureUpdate status")
def _():
    r1 = json.loads(ProcedureCreate("dep", "body"))
    json.loads(ProcedureUpdate(r1["id"], status="deprecated", expected_version=1))
    sedges = _raw_query(f"MATCH (p {{id: $pid}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid", {"pid": r1["id"]})
    assert sedges[0]["sid"] == f"{MEMORY_VOCAB}status-deprecated"
    _assert_ia(r1["id"])

@test("ProcedureUpdate expected_version match succeeds")
def _():
    r1 = json.loads(ProcedureCreate("ev-match", "v1 body"))
    r2 = json.loads(ProcedureUpdate(r1["id"], body="v2 body", expected_version=1))
    assert "/v/2" in r2["version_id"]

@test("ProcedureUpdate expected_version mismatch fails with version_conflict")
def _():
    r1 = json.loads(ProcedureCreate("ev-mismatch", "v1 body"))
    json.loads(ProcedureUpdate(r1["id"], expected_version=cv(r1["id"]), body="v2 body"))  # now at v/2
    r3 = json.loads(ProcedureUpdate(r1["id"], body="v3 body", expected_version=1))
    assert "error" in r3, f"Expected error response, got: {r3}"
    assert "version_conflict" in r3["error"], f"Expected version_conflict, got: {r3['error']}"
    assert "expected v/1" in r3["error"]
    assert "current is v/2" in r3["error"]

@test("ProcedureUpdate rejects a missing/negative expected_version and writes nothing")
def _():
    r1 = json.loads(ProcedureCreate("ev-omit", "v1 body"))
    pid = r1["id"]
    # Missing required parameter: a TypeError (direct call) or the tool's
    # error envelope — never a write.
    try:
        r0 = json.loads(ProcedureUpdate(pid, body="v2 body"))
        assert "error" in r0 and "expected_version" in r0["error"], r0
    except TypeError as e:
        assert "expected_version" in str(e), e
    for bad in (-1, None):
        r = json.loads(ProcedureUpdate(pid, expected_version=bad, body="v2 body"))
        assert "error" in r and "expected_version is required" in r["error"], (bad, r)
    assert cv(pid) == 1, "a rejected call must not create a version"

@test("ProcedureUpdate expected_version on metadata-only update")
def _():
    r1 = json.loads(ProcedureCreate("ev-meta", "v1 body"))
    # Title update with correct expected_version should succeed
    r_ok = json.loads(ProcedureUpdate(r1["id"], title="new title", expected_version=1))
    assert "error" not in r_ok, f"Expected success, got: {r_ok}"
    # Title update with wrong expected_version should fail
    r_bad = json.loads(ProcedureUpdate(r1["id"], title="bad title", expected_version=99))
    assert "error" in r_bad, f"Expected error, got: {r_bad}"
    assert "version_conflict" in r_bad["error"]

@test("ProcedureUpdate metadata-only after advance: current version lands, stale conflicts")
def _():
    r1 = json.loads(ProcedureCreate("ev-meta-omit", "v1 body"))
    pid = r1["id"]
    r2 = json.loads(ProcedureUpdate(pid, expected_version=1, body="v2 body"))
    assert "/v/2" in r2["version_id"] and r2["current_version"] == 2, r2
    r3 = json.loads(ProcedureUpdate(pid, expected_version=r2["current_version"], body="v3 body"))
    assert "/v/3" in r3["version_id"] and r3["current_version"] == 3, r3
    assert json.loads(ProcedureGet(pid))["current_version"] == 3
    # Metadata-only update at the CURRENT version must succeed and LAND.
    r_meta = json.loads(ProcedureUpdate(pid, expected_version=3, title="renamed", status="deprecated"))
    assert "error" not in r_meta, f"metadata at current version must not conflict: {r_meta}"
    assert r_meta["current_version"] == 3, r_meta
    assert "version_id" not in r_meta, "metadata-only must not create a version"
    rows = _raw_query(f"MATCH (p {{id: $pid}}) RETURN p.`{DCTERMS}title` AS t", {"pid": pid})
    assert rows[0]["t"] == "renamed", f"title not persisted: {rows}"
    sedges = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid",
        {"pid": pid})
    assert sedges[0]["sid"] == f"{MEMORY_VOCAB}status-deprecated", \
        f"status not flipped: {sedges}"
    # An EXPLICIT stale expected_version on the metadata path still conflicts.
    r_bad = json.loads(ProcedureUpdate(pid, title="nope", expected_version=1))
    assert "error" in r_bad and "version_conflict" in r_bad["error"], \
        f"explicit stale expected_version must still conflict: {r_bad}"

@test("ProcedureUpdate expected_version=0 on unversioned procedure (orphaned concept)")
def _():
    # Create procedure (has v/1), then delete its version node to simulate orphaned state
    r1 = json.loads(ProcedureCreate("ev-unver", "v1 body"))
    pid = r1["id"]
    vid = r1["version_id"]
    # Remove the version node and latest-version edge (simulate orphaned concept)
    _raw_query(f"MATCH (v {{id: $vid}}) DETACH DELETE v", {"vid": vid})
    # expected_version=0 means "I expect no versions exist" — should succeed
    r2 = json.loads(ProcedureUpdate(pid, body="new body", expected_version=0))
    assert "error" not in r2, f"Expected success on unversioned with expected_version=0, got: {r2}"
    assert "/v/" in r2["version_id"]
    # expected_version=1 on orphaned should fail
    r3 = json.loads(ProcedureCreate("ev-unver2", "v1 body"))
    pid3 = r3["id"]
    vid3 = r3["version_id"]
    _raw_query(f"MATCH (v {{id: $vid}}) DETACH DELETE v", {"vid": vid3})
    r_bad = json.loads(ProcedureUpdate(pid3, body="bad body", expected_version=1))
    assert "error" in r_bad, f"Expected error, got: {r_bad}"
    assert "version_conflict" in r_bad["error"]


# ── ProcedureUpdate tag wiring (D2 atomic tags) ───────────────────────

def _proc_get_tags(pid):
    """Get sorted tag labels for a procedure."""
    from neptune_memory.vocab import DCTERMS_SUBJECT, SKOS_PREF_LABEL
    rows = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{DCTERMS_SUBJECT}`]->(c) "
        f"RETURN c.`{SKOS_PREF_LABEL}` AS lbl",
        {"pid": pid})
    return sorted([r["lbl"] for r in rows])


@test("ProcedureUpdate: body + tags atomically replaces tags")
def _():
    r1 = json.loads(ProcedureCreate("tag-body", "v1 body", tags=["old-tag"]))
    pid = r1["id"]
    assert _proc_get_tags(pid) == ["old-tag"]
    r2 = json.loads(ProcedureUpdate(pid, body="v2 body", tags=["new-a", "new-b"],
                                    expected_version=1))
    assert "error" not in r2, f"Expected success: {r2}"
    assert _proc_get_tags(pid) == ["new-a", "new-b"]


@test("ProcedureUpdate: metadata-only + tags (with expected_version)")
def _():
    r1 = json.loads(ProcedureCreate("tag-meta", "v1 body", tags=["keep-old"]))
    pid = r1["id"]
    r2 = json.loads(ProcedureUpdate(pid, title="new title", tags=["replaced"],
                                    expected_version=1))
    assert "error" not in r2, f"Expected success: {r2}"
    assert _proc_get_tags(pid) == ["replaced"]


@test("ProcedureUpdate: unguarded path + tags (no expected_version)")
def _():
    r1 = json.loads(ProcedureCreate("tag-unguard", "v1 body", tags=["original"]))
    pid = r1["id"]
    r2 = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), title="t2", tags=["unguarded-tag"]))
    assert "error" not in r2, f"Expected success: {r2}"
    assert _proc_get_tags(pid) == ["unguarded-tag"]


@test("ProcedureUpdate: tags=[] clears all tags")
def _():
    r1 = json.loads(ProcedureCreate("tag-clear", "v1 body", tags=["to-clear"]))
    pid = r1["id"]
    assert _proc_get_tags(pid) == ["to-clear"]
    r2 = json.loads(ProcedureUpdate(pid, body="v2 body", tags=[],
                                    expected_version=1))
    assert "error" not in r2, f"Expected success: {r2}"
    assert _proc_get_tags(pid) == []


# ── ResourceCreate ─────────────────────────────────────────────────────

@test("ResourceCreate basic")
def _():
    r = json.loads(ResourceCreate("file:///tmp/test.md", title="Test Doc", types=["memory:DesignDoc"], validate=False))
    assert r["id"].startswith(f"{IRI_BASE}/resource/R-")
    rows = _raw_query(f"MATCH (r {{id: $rid}}) RETURN r.`{DCTERMS}title` AS t, r.`{DCTERMS}source` AS s, labels(r) AS lbls",
                       {"rid": r["id"]})
    assert rows[0]["t"] == "Test Doc"
    assert rows[0]["s"] == "file:///tmp/test.md"
    assert f"{MEMORY}Resource" in rows[0]["lbls"], "Should have Resource label"
    assert f"{MEMORY}DesignDoc" in rows[0]["lbls"], "Should have DesignDoc type label"
    _assert_ia(r["id"])

@test("ResourceCreate with tags")
def _():
    r = json.loads(ResourceCreate("https://example.com", tags=["testing", "docs"]))
    assert len(r["tags_resolved"]) == 2
    _assert_ia(r["id"])

@test("ResourceCreate default title from URI")
def _():
    r = json.loads(ResourceCreate("file:///path/to/README.md"))
    rows = _raw_query(f"MATCH (r {{id: $rid}}) RETURN r.`{DCTERMS}title` AS t", {"rid": r["id"]})
    assert rows[0]["t"] == "README.md"
    _assert_ia(r["id"])

# ── AnnotationCreate ───────────────────────────────────────────────────

@test("AnnotationCreate basic")
def _():
    pr = json.loads(ProcedureCreate("target", "body"))
    r = json.loads(AnnotationCreate(pr["id"], 4, comment="good"))
    assert r["id"].startswith(f"{IRI_BASE}/annotation/AN-")
    assert r["new_avg_rating"] == 4.0
    # Check edge
    edges = _raw_query(f"MATCH (a {{id: $aid}})-[:`{OA_HAS_TARGET}`]->(t) RETURN t.id AS tid", {"aid": r["id"]})
    assert edges[0]["tid"] == pr["id"]
    _assert_ia(pr["id"])

@test("AnnotationCreate rating clamped 1-5")
def _():
    pr = json.loads(ProcedureCreate("target", "body"))
    r = json.loads(AnnotationCreate(pr["id"], 10))
    rows = _raw_query(f"MATCH (a {{id: $aid}}) RETURN a.`{SCHEMA}ratingValue` AS rv", {"aid": r["id"]})
    assert rows[0]["rv"] == 5
    _assert_ia(pr["id"])

@test("AnnotationCreate average rating")
def _():
    pr = json.loads(ProcedureCreate("target", "body"))
    json.loads(AnnotationCreate(pr["id"], 2))
    r = json.loads(AnnotationCreate(pr["id"], 4))
    assert r["new_avg_rating"] == 3.0
    _assert_ia(pr["id"])

@test("AnnotationCreate with context")
def _():
    pr = json.loads(ProcedureCreate("target", "body"))
    r = json.loads(AnnotationCreate(pr["id"], 5, comment="Ran in prod, worked great", context="prod deploy"))
    rows = _raw_query(f"MATCH (a {{id: $aid}}) RETURN a.`{MEMORY_VOCAB}context` AS ctx, a.`{OA}bodyValue` AS cmt",
                       {"aid": r["id"]})
    assert rows[0]["ctx"] == "prod deploy"
    assert "prod" in rows[0]["cmt"]
    _assert_ia(pr["id"])

# ── TagCreate / TagSearch ──────────────────────────────────────────────

@test("TagCreate new tag")
def _():
    r = json.loads(TagCreate("test-tag", "domain"))
    assert r["is_new"] == True
    assert r["id"].startswith(f"{IRI_BASE}/concept/CT-")

@test("TagCreate: facet scheme uses rdfs:label not dcterms:title")
def _():
    json.loads(TagCreate("label-check", "domain"))
    rows = _raw_query(
        f"MATCH (s:`{SKOS_CONCEPT_SCHEME}` {{id: $sid}}) RETURN s.`{RDFS_LABEL}` AS lbl",
        {"sid": FACET_DOMAIN})
    assert rows and rows[0]["lbl"] is not None, "ConceptScheme should have rdfs:label"

@test("TagCreate duplicate detection")
def _():
    r1 = json.loads(TagCreate("dup-tag", "domain"))
    r2 = json.loads(TagCreate("dup-tag", "domain"))
    assert r2["is_new"] == False
    assert r2["id"] == r1["id"]

@test("TagCreate invalid facet")
def _():
    r = json.loads(TagCreate("bad", "invalid-facet"))
    assert "error" in r

@test("TagCreate with broader")
def _():
    json.loads(TagCreate("parent-tag", "domain"))
    r = json.loads(TagCreate("child-tag", "domain", broader="parent-tag"))
    edges = _raw_query(f"MATCH (p)-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN p.`{SKOS}prefLabel` AS pl", {"cid": r["id"]})
    assert edges and edges[0]["pl"] == "parent-tag"
    broader = _raw_query(f"MATCH (c {{id: $cid}})-[:`{SKOS}broader`]->() RETURN count(*) AS cnt", {"cid": r["id"]})
    assert broader[0]["cnt"] == 0, "skos:broader must not be written"

@test("TagSearch by facet")
def _():
    json.loads(TagCreate("search-me", "task-type"))
    r = json.loads(TagSearch(facet="task-type"))
    d = json.loads(r) if isinstance(r, str) else r
    assert d["count"] >= 1
    assert any(c["label"] == "search-me" for c in d["concepts"])

@test("TagSearch by prefix")
def _():
    json.loads(TagCreate("prefix-alpha", "domain"))
    json.loads(TagCreate("prefix-beta", "domain"))
    r = json.loads(TagSearch(query="prefix-"))
    d = json.loads(r) if isinstance(r, str) else r
    assert d["count"] >= 2

@test("TagSearch all")
def _():
    json.loads(TagCreate("all-test", "domain"))
    r = json.loads(TagSearch())
    d = json.loads(r) if isinstance(r, str) else r
    assert d["count"] >= 1

@test("TagCreate: cross-facet independence (same label, different facets → different nodes)")
def _():
    r1 = json.loads(TagCreate("cross-facet-tag", "domain"))
    r2 = json.loads(TagCreate("cross-facet-tag", "task-type"))
    assert r1["id"] != r2["id"], "Same label in different facets must produce different concepts"
    # Both should be new
    assert r1["is_new"] == True
    assert r2["is_new"] == True
    # Verify they're in different schemes
    rows1 = _raw_query(
        f"MATCH (c {{id: $cid}})-[:`{SKOS_IN_SCHEME}`]->(s) RETURN s.id AS sid",
        {"cid": r1["id"]})
    rows2 = _raw_query(
        f"MATCH (c {{id: $cid}})-[:`{SKOS_IN_SCHEME}`]->(s) RETURN s.id AS sid",
        {"cid": r2["id"]})
    assert rows1[0]["sid"] != rows2[0]["sid"], "Concepts must be in different schemes"

@test("TagCreate: normalization collapsing (case, whitespace, hyphens)")
def _():
    r1 = json.loads(TagCreate("Normalize Me", "domain"))
    r2 = json.loads(TagCreate("normalize-me", "domain"))
    r3 = json.loads(TagCreate("  NORMALIZE ME  ", "domain"))
    assert r1["id"] == r2["id"] == r3["id"], \
        f"All normalizations should produce same concept: {r1['id']}, {r2['id']}, {r3['id']}"
    assert r2["is_new"] == False
    assert r3["is_new"] == False

@test("TagCreate: legacy random-ID backward compat (Phase 1 finds existing)")
def _():
    # Simulate a pre-existing tag with a random CT- ID (legacy behavior)
    legacy_cid = _concept_id()  # random ID, not deterministic
    _query_write(
        f"CREATE (c:`{SKOS_CONCEPT}` {{id: $cid, `{SKOS_PREF_LABEL}`: 'legacy-random-tag', "
        f"`{SKOS_ALT_LABEL}`: '', `{DCTERMS_CREATED}`: datetime($ts)}})",
        {"cid": legacy_cid, "ts": _now()})
    _query_write(
        f"MATCH (c {{id: $cid}}), (s:`{SKOS_CONCEPT_SCHEME}` {{id: $sid}}) "
        f"CREATE (c)-[:`{SKOS_IN_SCHEME}`]->(s)",
        {"cid": legacy_cid, "sid": FACET_DOMAIN})
    # Now call TagCreate with the same label — should find the legacy concept
    r = json.loads(TagCreate("legacy-random-tag", "domain"))
    assert r["id"] == legacy_cid, f"Should return legacy concept {legacy_cid}, got {r['id']}"
    assert r["is_new"] == False
    # Verify no duplicate was created
    count = _raw_query(
        f"MATCH (c:`{SKOS_CONCEPT}`) WHERE c.`{SKOS_PREF_LABEL}` = 'legacy-random-tag' "
        f"RETURN count(c) AS cnt")
    assert count[0]["cnt"] == 1, f"Should be exactly 1 concept, found {count[0]['cnt']}"

@test("TagCreate: deterministic ID stability (same label+facet → same ID)")
def _():
    r1 = json.loads(TagCreate("stable-id-test", "domain"))
    cid1 = r1["id"]
    # The deterministic ID should be reproducible from the function directly
    from neptune_memory.graph import _deterministic_concept_id
    expected = _deterministic_concept_id("stable-id-test", FACET_DOMAIN)
    assert cid1 == expected, f"TagCreate ID {cid1} != deterministic {expected}"

# ── GraphSearch extensions ─────────────────────────────────────────────

@test("GraphSearch type filter")
def _():
    json.loads(DecisionRecord(question="searchable decision?", answer="yes",
                               human_statement="Yes we decided on the searchable option"))
    r = json.loads(GraphSearch("searchable decision", types=["decision"]))
    d = json.loads(r) if isinstance(r, str) else r
    results = d.get("results", [])
    assert results, "GraphSearch should return at least one result"
    for result in results:
        assert "Decision" in result["type"] or "decision" in result["type"].lower()

@test("GraphSearch time filter")
def _():
    with _graph_episodes():
        json.loads(EpisodeCreate("temporal test", "response"))
    r = json.loads(GraphSearch("temporal test", since="2020-01-01T00:00:00Z"))
    d = json.loads(r) if isinstance(r, str) else r
    assert d.get("results")  # should find it (created after 2020)

# ── _redact_secrets ────────────────────────────────────────────────────

@test("_redact_secrets catches AWS keys")
def _():
    text, warnings = _redact_secrets("key=AKIAIOSFODNN7EXAMPLE")
    assert "REDACTED" in text
    assert len(warnings) > 0

@test("_redact_secrets passes clean text")
def _():
    text, warnings = _redact_secrets("just normal text here")
    assert text == "just normal text here"
    assert len(warnings) == 0

@test("_redact_secrets handles empty string")
def _():
    text, warnings = _redact_secrets("")
    assert text == ""
    assert len(warnings) == 0

# ── _resolve_tags ─────────────────────────────────────────────────────

@test("_resolve_tags creates new tags")
def _():
    import uuid as _uuid
    suffix = _uuid.uuid4().hex[:6]
    r = json.loads(ProcedureCreate("tag-target", "body"))
    resolved = _resolve_tags([f"new-tag-{suffix}-1", f"new-tag-{suffix}-2"], r["id"])
    assert len(resolved) == 2
    assert all(t["is_new"] for t in resolved)

@test("_resolve_tags reuses existing tags")
def _():
    json.loads(TagCreate("existing-tag", "domain"))
    r = json.loads(ProcedureCreate("tag-target", "body"))
    resolved = _resolve_tags(["existing-tag"], r["id"])
    assert len(resolved) == 1
    assert not resolved[0]["is_new"]

# ── IBIS Tools ─────────────────────────────────────────────────────────

@test("IBISCreateIssue basic")
def _():
    r = json.loads(IBISCreateIssue("Should we use JWT or sessions?"))
    assert r["id"].startswith(f"{IRI_BASE}/issue/I-")
    assert r["description"] == "Should we use JWT or sessions?"
    _assert_ia(r["id"])

@test("IBISCreateIssue with parent")
def _():
    parent = json.loads(IBISCreateIssue("Parent issue"))
    child = json.loads(IBISCreateIssue("Child issue", parent_issue=parent["id"]))
    assert child["id"].startswith(f"{IRI_BASE}/issue/I-")
    # G2: ibis:specializes goes child→parent (IBIS spec: child specializes parent)
    edges = _raw_query(f"MATCH (c {{id: $cid}})-[:`{IBIS_SPECIALIZES}`]->(p {{id: $pid}}) RETURN p.id AS pid",
                       {"cid": child["id"], "pid": parent["id"]})
    assert edges, "Child issue should have ibis:specializes edge to parent"
    # Must NOT use skos:narrower for IBIS issue hierarchy
    wrong = _raw_query(f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN c.id AS cid",
                       {"pid": parent["id"], "cid": child["id"]})
    assert not wrong, "Issue hierarchy must use ibis:specializes, not skos:narrower"

@test("IBISAddPosition basic")
def _():
    issue = json.loads(IBISCreateIssue("Test issue for position"))
    r = json.loads(IBISAddPosition("Use JWT", issue["id"]))
    assert r["id"].startswith(f"{IRI_BASE}/position/P-")
    _assert_ia(r["id"])
    # Verify ibis:responds-to edge: Position→Issue
    edges = _raw_query(
        f"MATCH (p {{id: $pid}})-[r:`{IBIS_RESPONDS_TO}`]->(i {{id: $iid}}) RETURN type(r) AS t",
        {"pid": r["id"], "iid": issue["id"]})
    assert len(edges) == 1, f"Expected responds-to edge, got {len(edges)}"

@test("IBISAddArgument supports")
def _():
    issue = json.loads(IBISCreateIssue("Arg test issue"))
    pos = json.loads(IBISAddPosition("Option A", issue["id"]))
    r = json.loads(IBISAddArgument("Stateless is better", supports=pos["id"]))
    assert r["id"].startswith(f"{IRI_BASE}/argument/A-")
    # G2: verify ibis:supports direction is Argument→Position
    edges = _raw_query(f"MATCH (a {{id: $aid}})-[:`{IBIS_SUPPORTS}`]->(p {{id: $pid}}) RETURN p.id AS pid",
                       {"aid": r["id"], "pid": pos["id"]})
    assert edges, "ibis:supports should be Argument→Position"
    # G2: verify ibis:opposes direction is Argument→Position
    r2 = json.loads(IBISAddArgument("Complexity cost", opposes=pos["id"]))
    edges2 = _raw_query(f"MATCH (a {{id: $aid}})-[:`{IBIS_OPPOSES}`]->(p {{id: $pid}}) RETURN p.id AS pid",
                        {"aid": r2["id"], "pid": pos["id"]})
    assert edges2, "ibis:opposes should be Argument→Position"
    _assert_ia(issue["id"])

@test("IBISAddEvidence basic")
def _():
    r = json.loads(IBISAddEvidence("Benchmark shows 2x throughput"))
    assert r["id"].startswith(f"{IRI_BASE}/evidence/EV-")
    # No types param → only memory:Evidence label
    rows = _raw_query(f"MATCH (e {{id: $eid}}) RETURN labels(e) AS lbls", {"eid": r["id"]})
    assert f"{MEMORY}Evidence" in rows[0]["lbls"], "Should have Evidence label"
    assert len(rows[0]["lbls"]) == 1, "No additional types → single label"
    # G2: verify memory:grounds direction is Evidence→Argument
    issue = json.loads(IBISCreateIssue("Grounds direction test"))
    pos = json.loads(IBISAddPosition("Option X", issue["id"]))
    arg = json.loads(IBISAddArgument("Perf matters", supports=pos["id"], grounds=[r["id"]]))
    edges = _raw_query(f"MATCH (e {{id: $eid}})-[:`{MEMORY_GROUNDS}`]->(a {{id: $aid}}) RETURN a.id AS aid",
                       {"eid": r["id"], "aid": arg["id"]})
    assert edges, "memory:grounds should be Evidence→Argument"
    _assert_ia(r["id"])

@test("IBISAddEvidence with argument_id creates grounds edge")
def _():
    issue = json.loads(IBISCreateIssue("Evidence linking test"))
    pos = json.loads(IBISAddPosition("Option A", issue["id"]))
    arg = json.loads(IBISAddArgument("Claim X", supports=pos["id"]))
    ev = json.loads(IBISAddEvidence("Load test data", argument_id=arg["id"]))
    edges = _raw_query(f"MATCH (e {{id: $eid}})-[:`{MEMORY_GROUNDS}`]->(a {{id: $aid}}) RETURN a.id AS aid",
                       {"eid": ev["id"], "aid": arg["id"]})
    assert edges, "Should create memory:grounds edge Evidence→Argument"

@test("IBISAddEvidence with argument_id and edge_type=backs")
def _():
    issue = json.loads(IBISCreateIssue("Backing test"))
    pos = json.loads(IBISAddPosition("Option B", issue["id"]))
    arg = json.loads(IBISAddArgument("Claim Y", supports=pos["id"], warrant="Because X implies Y"))
    ev = json.loads(IBISAddEvidence("RFC reference", argument_id=arg["id"], edge_type="backs"))
    edges = _raw_query(f"MATCH (e {{id: $eid}})-[:`{MEMORY_BACKS}`]->(a {{id: $aid}}) RETURN a.id AS aid",
                       {"eid": ev["id"], "aid": arg["id"]})
    assert edges, "Should create memory:backs edge Evidence→Argument"

@test("IBISAddEvidence edge_type without argument_id errors")
def _():
    r = json.loads(IBISAddEvidence("Orphan with edge_type", edge_type="backs"))
    assert "error" in r, "edge_type without argument_id should error"

@test("IBISAddEvidence invalid edge_type errors")
def _():
    issue = json.loads(IBISCreateIssue("Invalid edge_type test"))
    pos = json.loads(IBISAddPosition("Opt", issue["id"]))
    arg = json.loads(IBISAddArgument("C", supports=pos["id"]))
    r = json.loads(IBISAddEvidence("Data", argument_id=arg["id"], edge_type="supports"))
    assert "error" in r, "Only grounds/backs allowed"

@test("IBISAddEvidence nonexistent argument_id errors")
def _():
    r = json.loads(IBISAddEvidence("Data", argument_id="argument/A-00000000"))
    assert "error" in r, "Nonexistent argument should error"

@test("IBISAddEvidence with types adds additional labels")
def _():
    r = json.loads(IBISAddEvidence("Benchmark data", types=["memory:DataEvidence"]))
    rows = _raw_query(f"MATCH (e {{id: $eid}}) RETURN labels(e) AS lbls", {"eid": r["id"]})
    assert f"{MEMORY}Evidence" in rows[0]["lbls"], "Primary type always present"
    assert f"{MEMORY}DataEvidence" in rows[0]["lbls"], "Additional type applied as label"

@test("IBISAddEvidence with open-world type")
def _():
    r = json.loads(IBISAddEvidence("Lab result", types=["memory:LabResult"], validate=False))
    rows = _raw_query(f"MATCH (e {{id: $eid}}) RETURN labels(e) AS lbls", {"eid": r["id"]})
    assert f"{MEMORY}Evidence" in rows[0]["lbls"]
    assert f"{MEMORY}LabResult" in rows[0]["lbls"], "Open-world type applied"

@test("ResourceCreate with types adds additional labels")
def _():
    r = json.loads(ResourceCreate("file:///tmp/test.csv", types=["memory:Spreadsheet"], validate=False))
    rows = _raw_query(f"MATCH (r {{id: $rid}}) RETURN labels(r) AS lbls", {"rid": r["id"]})
    assert f"{MEMORY}Resource" in rows[0]["lbls"]
    assert f"{MEMORY}Spreadsheet" in rows[0]["lbls"], "Open-world type applied"

@test("IBISGetIssue returns detail")
def _():
    issue = json.loads(IBISCreateIssue("Detail test"))
    pos = json.loads(IBISAddPosition("Answer", issue["id"]))
    r = json.loads(IBISGetIssue(issue["id"]))
    assert r["id"] == issue["id"]
    assert len(r["positions"]) >= 1
    _assert_ia(issue["id"])

@test("IBISListIssues returns open issues")
def _():
    json.loads(IBISCreateIssue("List test issue"))
    r = json.loads(IBISListIssues(status="open"))
    assert r["count"] > 0

@test("IBISResolveIssue adopts position")
def _():
    issue = json.loads(IBISCreateIssue("Resolve test"))
    pos = json.loads(IBISAddPosition("The answer", issue["id"]))
    r = json.loads(IBISResolveIssue(issue["id"], adopted_position=pos["id"]))
    assert r["adopted"] == pos["id"]
    assert r["rejected"] == []
    _assert_ia(issue["id"])

# ── Status as SKOS edge ───────────────────────────────────────────────

@test("Status: IBISCreateIssue creates status edge to vocab Concept")
def _():
    r = json.loads(IBISCreateIssue("Status edge test"))
    edges = _raw_query(f"MATCH (n {{id: $id}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid, labels(s)[0] AS lbl",
                       {"id": r["id"]})
    assert edges, "Issue should have status edge"
    assert edges[0]["sid"] == f"{MEMORY_VOCAB}status-open", f"Expected memory:status-open, got {edges[0]['sid']}"
    assert edges[0]["lbl"] == f"{SKOS}Concept"
    _assert_ia(r["id"])

@test("Status: IBISResolveIssue changes status edge")
def _():
    issue = json.loads(IBISCreateIssue("Status resolve test"))
    pos = json.loads(IBISAddPosition("Answer", issue["id"]))
    IBISResolveIssue(issue["id"], adopted_position=pos["id"])
    edges = _raw_query(f"MATCH (n {{id: $id}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid",
                       {"id": issue["id"]})
    assert edges[0]["sid"] == f"{MEMORY_VOCAB}status-resolved"
    # Position should be adopted
    pedges = _raw_query(f"MATCH (n {{id: $id}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid",
                        {"id": pos["id"]})
    assert pedges[0]["sid"] == f"{MEMORY_VOCAB}status-adopted"
    _assert_ia(issue["id"])

@test("Status: TaskCreate creates status edge")
def _():
    r = json.loads(TaskCreate("Status task test", scope_id=_test_scope()))
    edges = _raw_query(f"MATCH (n {{id: $id}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid",
                       {"id": r["id"]})
    assert edges, "Task should have status edge"
    assert edges[0]["sid"] == f"{MEMORY_VOCAB}status-backlog"
    _assert_ia(r["id"])

@test("Status: TaskUpdate changes status edge")
def _():
    r = json.loads(TaskCreate("Status update test", scope_id=_test_scope()))
    Submit(task_id=r["id"])
    Claim(task_id=r["id"])
    edges = _raw_query(f"MATCH (n {{id: $id}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid",
                       {"id": r["id"]})
    assert edges[0]["sid"] == f"{MEMORY_VOCAB}status-active"
    _assert_ia(r["id"])

@test("Status: concepts are in vocabulary namespace, not graph base")
def _():
    r = json.loads(IBISCreateIssue("Vocab namespace test"))
    edges = _raw_query(f"MATCH (n {{id: $id}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid",
                       {"id": r["id"]})
    sid = edges[0]["sid"]
    assert sid.startswith(MEMORY_VOCAB), \
        f"Status concept should be in vocab namespace, got {sid}"
    assert not sid.startswith(IRI_BASE), \
        f"Status concept should NOT be in graph base namespace"
    _assert_ia(r["id"])

@test("IBISTraceIssues returns interactions")
def _():
    issue = json.loads(IBISCreateIssue("Trace test"))
    r = json.loads(IBISTraceIssues([issue["id"]]))
    assert "interactions" in r
    # The issue was just created, so there should be at least one interaction
    # (the IBISCreateIssue call itself generates provenance)
    assert r["count"] >= 1, f"Expected at least 1 interaction, got {r['count']}"
    _assert_ia(issue["id"])

@test("ConstraintAdd basic")
def _():
    dec = json.loads(DecisionRecord(question="Testing policy?", answer="Must test",
                                    human_statement="All APIs must be tested per policy"))
    r = json.loads(ConstraintAdd("All APIs must be tested", source_decision=dec["id"]))
    assert r["id"].startswith(f"{IRI_BASE}/constraint/CN-")
    # G2: verify prov:wasDerivedFrom direction is Constraint→Decision
    edges = _raw_query(f"MATCH (c {{id: $cid}})-[:`{PROV}wasDerivedFrom`]->(d {{id: $did}}) RETURN d.id AS did",
                       {"cid": r["id"], "did": dec["id"]})
    assert edges, "prov:wasDerivedFrom should be Constraint→Decision"
    _assert_ia(r["id"])

@test("ConstraintList returns constraints")
def _():
    _dec_id = _quick_decision()
    json.loads(ConstraintAdd("Test constraint", source_decision=_dec_id))
    r = json.loads(ConstraintList())
    assert r["count"] > 0

@test("Preamble: scope hierarchy bootstrapped")
def _():
    # memory:Scope class-representative node exists
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.id AS id", {"id": f"{MEMORY}Scope"})
    assert rows, "memory:Scope class-representative node should exist"
    # 9 rdfs:subClassOf edges to memory:Scope
    edges = _raw_query(
        f"MATCH (sub)-[:`{RDFS_SUB_CLASS_OF}`]->(root {{id: $rid}}) RETURN sub.id AS id",
        {"rid": f"{MEMORY}Scope"})
    ids = {r["id"] for r in edges}
    expected = {
        f"{MEMORY}Project", f"{MEMORY}Workspace", f"{MEMORY}Feature",
        f"{MEMORY}Component", f"{MEMORY}Focus", f"{MEMORY}Initiative",
        f"{MEMORY}Epic", f"{MEMORY}Sprint", f"{MEMORY}Milestone",
    }
    assert expected == ids, f"Expected {expected}, got {ids}"

@test("ScopeCreate basic")
def _():
    r = json.loads(ScopeCreate("test-project", kind="project"))
    assert r["id"].startswith(f"{IRI_BASE}/scope/S-")
    # kind is encoded in the label, not stored as a property
    rows = _raw_query(f"MATCH (s {{id: $sid}}) RETURN labels(s) AS lbls, s.`{MEMORY}kind` AS k",
                       {"sid": r["id"]})
    assert f"{MEMORY}Project" in rows[0]["lbls"], "Project scope should have memory:Project label"
    assert rows[0]["k"] is None, "memory:kind property should not exist — kind is a label"
    _assert_ia(r["id"])

@test("ScopeCreate new kinds")
def _():
    new_kinds = {
        "initiative": f"{MEMORY}Initiative",
        "epic":       f"{MEMORY}Epic",
        "sprint":     f"{MEMORY}Sprint",
        "milestone":  f"{MEMORY}Milestone",
    }
    for kind, expected_label in new_kinds.items():
        r = json.loads(ScopeCreate(f"test-{kind}", kind=kind))
        assert r["id"].startswith(f"{IRI_BASE}/scope/S-"), f"{kind} should get scope ID"
        rows = _raw_query(f"MATCH (s {{id: $sid}}) RETURN labels(s) AS lbls", {"sid": r["id"]})
        assert expected_label in rows[0]["lbls"], f"{kind} should have {expected_label} label"

@test("ScopeCreate kind is required")
def _():
    try:
        ScopeCreate("no-kind")
        assert False, "Should require kind"
    except TypeError:
        pass  # missing required argument

@test("ScopeList returns new kinds")
def _():
    json.loads(ScopeCreate("list-sprint", kind="sprint"))
    r = json.loads(ScopeList(kind="sprint"))
    sprints = [s for s in r["scopes"] if s.get("name") == "list-sprint"]
    assert sprints, "ScopeList(kind='sprint') should find sprint scopes"
    assert sprints[0]["kind"] == "sprint"

@test("ScopeList returns scopes")
def _():
    json.loads(ScopeCreate("list-test-scope", kind="project"))
    r = json.loads(ScopeList())
    assert r["count"] > 0
    # kind should be derived from label, present in results
    scopes = r["scopes"]
    proj = [s for s in scopes if s.get("name") == "list-test-scope"]
    assert proj, "Should find the created scope"
    assert proj[0]["kind"] == "project", "kind should be derived from label"

@test("ScopeAddMember links entity to scope")
def _():
    scope = json.loads(ScopeCreate("assign-test", kind="project"))
    issue = json.loads(IBISCreateIssue("Scoped issue"))
    r = json.loads(ScopeAddMember(scope["id"], issue["id"]))
    assert r == {}, f"Confirmation should be empty: {r}"
    edges = _raw_query(f"MATCH (e {{id: $eid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id AS sid",
                       {"eid": issue["id"], "sid": scope["id"]})
    assert edges, "ScopeAddMember should create isPartOf edge"
    _assert_ia(scope["id"])

@test("ScopeRemoveMember removes edge")
def _():
    scope = json.loads(ScopeCreate("unassign-test", kind="project"))
    issue = json.loads(IBISCreateIssue("Unassign issue"))
    ScopeAddMember(scope["id"], issue["id"])
    r = json.loads(ScopeRemoveMember(scope["id"], issue["id"]))
    assert r == {}, f"Confirmation should be empty: {r}"
    edges = _raw_query(f"MATCH (e {{id: $eid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id AS sid",
                       {"eid": issue["id"], "sid": scope["id"]})
    assert not edges, "ScopeRemoveMember should remove isPartOf edge"
    _assert_ia(scope["id"])

@test("ScopeGetIssues returns scoped issues")
def _():
    scope = json.loads(ScopeCreate("getissues-test", kind="project"))
    issue = json.loads(IBISCreateIssue("Scoped issue 2"))
    json.loads(ScopeAddMember(scope["id"], issue["id"]))
    r = json.loads(ScopeGetIssues(scope["id"]))
    assert r["count"] >= 1
    _assert_ia(scope["id"])

@test("TaskCreate basic")
def _():
    issue = json.loads(IBISCreateIssue("Task implements test"))
    r = json.loads(TaskCreate("Implement auth module", implements=issue["id"], scope_id=_test_scope()))
    assert r["id"].startswith(f"{IRI_BASE}/task/T-")
    # G2: verify memory:implements direction is Task→Issue
    edges = _raw_query(f"MATCH (t {{id: $tid}})-[:`{MEMORY_IMPLEMENTS}`]->(i {{id: $iid}}) RETURN i.id AS iid",
                       {"tid": r["id"], "iid": issue["id"]})
    assert edges, "memory:implements should be Task→Issue"
    _assert_ia(r["id"])

@test("TaskCreate with types adds Bug label")
def _():
    r = json.loads(TaskCreate("Fix login crash", types=["memory:Bug"], scope_id=_test_scope()))
    assert "error" not in r
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN labels(n) AS lbls", {"id": r["id"]})
    assert f"{MEMORY}Task" in rows[0]["lbls"], "should have Task label"
    assert f"{MEMORY}Bug" in rows[0]["lbls"], "should have Bug label"

@test("Preamble: Bug subclass of Task bootstrapped")
def _():
    edges = _raw_query(
        f"MATCH (c {{id: $c}})-[:`{RDFS_SUB_CLASS_OF}`]->(p {{id: $p}}) RETURN c.id AS id",
        {"c": f"{MEMORY}Bug", "p": f"{MEMORY}Task"})
    assert edges, "memory:Bug rdfs:subClassOf memory:Task should exist"

@test("TaskUpdate status")
def _():
    task = json.loads(TaskCreate("Update test task", scope_id=_test_scope()))
    Submit(task_id=task["id"])
    r = json.loads(Claim(task_id=task["id"]))
    assert "error" not in r, f"Claim failed: {r}"
    _assert_ia(task["id"])

@test("TaskList returns tasks")
def _():
    json.loads(TaskCreate("List test task", scope_id=_test_scope()))
    r = json.loads(TaskList())
    assert r["count"] > 0
    assert "has_more" in r

@test("TaskList: has_more with limit=1")
def _():
    _sid = _test_scope()
    json.loads(TaskCreate("has_more test A", scope_id=_sid))
    json.loads(TaskCreate("has_more test B", scope_id=_sid))
    r = json.loads(TaskList(limit=1))
    assert r["count"] == 1
    assert r["has_more"] is True
    r2 = json.loads(TaskList(limit=1000))
    assert r2["has_more"] is False

@test("MCACritique returns report")
def _():
    r = json.loads(MCACritique())
    assert "summary" in r

@test("ConsultExpert without a caller scope queues nothing")
def _():
    import tempfile
    old = os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    cwd = os.getcwd()
    os.chdir(tempfile.mkdtemp())   # no neptune-memory-state/scope-id fallback
    try:
        r = json.loads(ConsultExpert("Should we use microservices or monolith?"))
    finally:
        os.chdir(cwd)
        if old is not None:
            os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = old
    assert r.get("error") == "no_scope" and "task_id" not in r, r

# ── JSON-LD Core ───────────────────────────────────────────────────────

@test("_expand_term: full IRI passes through")
def _():
    assert _expand_term("http://example.org/foo") == "http://example.org/foo"
    assert _expand_term(f"{MEMORY_VOCAB}Episode") == f"{MEMORY_VOCAB}Episode"

@test("_expand_term: prefix:localName expands")
def _():
    assert _expand_term("ibis:Issue") == f"{IBIS}Issue"
    assert _expand_term("memory:Decision") == f"{MEMORY_VOCAB}Decision"
    assert _expand_term("prov:wasGeneratedBy") == f"{PROV}wasGeneratedBy"

@test("_expand_term: unknown prefix passes through")
def _():
    assert _expand_term("foo:Bar") == "foo:Bar"

@test("_store_jsonld: creates node with type and id")
def _():
    doc = {"@type": "ibis:Issue", "description": "JSON-LD core test issue", "status": "open"}
    result = _store_jsonld(doc, validate=False)
    assert result["id"].startswith(f"{IRI_BASE}/issue/I-")
    assert result["type"] == IBIS_ISSUE
    # Verify in graph
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS}description` AS t, labels(n)[0] AS l",
                      {"id": result["id"]})
    assert rows[0]["t"] == "JSON-LD core test issue"
    assert rows[0]["l"] == IBIS_ISSUE

@test("_store_jsonld: accepts explicit @id")
def _():
    explicit_id = _issue_id()
    doc = {"@type": "ibis:Issue", "@id": explicit_id, "description": "Explicit ID test", "status": "open"}
    result = _store_jsonld(doc, validate=False)
    assert result["id"] == explicit_id

@test("_store_jsonld: accepts localName as @id")
def _():
    local = _id("I-")
    doc = {"@type": "ibis:Issue", "id": local, "description": "LocalName ID test", "status": "open"}
    result = _store_jsonld(doc, validate=False)
    assert result["id"] == _iri("issue", local)

@test("_store_jsonld: id key does not create spurious @id property (B6)")
def _():
    local = _id("I-")
    doc = {"@type": "ibis:Issue", "id": local, "description": "B6 test", "status": "open"}
    result = _store_jsonld(doc, validate=False)
    # Node should have id (full IRI) but no @id property
    rows = _raw_query("MATCH (n {id: $id}) RETURN keys(n) AS ks", {"id": result["id"]})
    assert "@id" not in rows[0]["ks"], f"Spurious @id property on node: {rows[0]['ks']}"

@test("_store_jsonld: id key with @type does not leak raw local name (B6)")
def _():
    local = _id("I-")
    doc = {"@type": "ibis:Issue", "id": local, "description": "B6 leak test", "status": "open"}
    result = _store_jsonld(doc, validate=False)
    # No property on the node should contain the raw local name as a value
    rows = _raw_query("MATCH (n {id: $id}) RETURN properties(n) AS p", {"id": result["id"]})
    props = rows[0]["p"]
    for k, v in props.items():
        if k == "id":
            continue  # id is the resolved IRI, that's fine
        assert v != local, f"Raw local name leaked into property {k}: {v}"

@test("_store_jsonld: reference property creates edge")
def _():
    issue = _store_jsonld({"@type": "ibis:Issue", "description": "Edge test issue", "status": "open"}, validate=False)
    pos = _store_jsonld({"@type": "ibis:Position", "description": "Edge test pos",
                         "ibis:responds-to": issue["id"], "status": "exploring"}, validate=False)
    # Edge should be ibis:responds-to from position to issue (IBIS spec: Position→Issue)
    edges = _raw_query(
        "MATCH (p {id: $pid})-[r]->(i {id: $iid}) RETURN type(r) AS t",
        {"pid": pos["id"], "iid": issue["id"]})
    assert any(e["t"] == f"{IBIS}responds-to" for e in edges)

@test("_store_jsonld: controlled vocab value expanded")
def _():
    doc = {"@type": "ibis:Issue", "description": "Vocab test", "status": "open",
           "@context": {"priority": f"{MEMORY_VOCAB}priority",
                        "high": f"{MEMORY_VOCAB}PriorityHigh"},
           "priority": "high"}
    result = _store_jsonld(doc, validate=False)
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{MEMORY_VOCAB}priority` AS p", {"id": result["id"]})
    assert rows[0]["p"] == f"{MEMORY_VOCAB}PriorityHigh"

@test("_store_jsonld: provenance chain created")
def _():
    result = _store_jsonld({"@type": "ibis:Issue", "description": "Prov test", "status": "open"}, validate=False)
    edges = _raw_query(
        f"MATCH (n {{id: $id}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"id": result["id"]})
    assert len(edges) >= 1
    assert "int-" in edges[0]["iid"]  # full IRI contains int- local name

@test("_store_jsonld: custom properties stored")
def _():
    doc = {"@type": "memory:Decision", "question": "Test?", "answer": "Yes",
           "confidence": 0.95, "reviewer": "alice"}
    result = _store_jsonld(doc, validate=False)
    rows = _raw_query("MATCH (n {id: $id}) RETURN n.confidence AS c, n.reviewer AS r",
                      {"id": result["id"]})
    assert rows[0]["c"] == 0.95
    assert rows[0]["r"] == "alice"

@test("_store_jsonld: @reverse creates inbound edge")
def _():
    # Create a Position first
    pos = _store_jsonld({"@type": "ibis:Position", "description": "Reverse test position", "status": "exploring"}, validate=False)
    # Create an Issue with @reverse — declares that the existing Position responds to THIS issue
    # JSON-LD @reverse: {"ibis:responds-to": pos_id} means (pos)-[:responds-to]->(this_issue)
    issue = _store_jsonld({
        "@type": "ibis:Issue", "description": "Reverse test issue",
        "@reverse": {"ibis:responds-to": pos["id"]},
        "status": "open"}, validate=False)
    # Verify edge: Position→Issue (correct IBIS direction, created via @reverse)
    edges = _raw_query(
        f"MATCH (p {{id: $pid}})-[r:`{IBIS}responds-to`]->(i {{id: $iid}}) RETURN type(r) AS t",
        {"pid": pos["id"], "iid": issue["id"]})
    assert len(edges) == 1, f"Expected 1 edge Position→Issue, got {len(edges)}"
    # Verify NO edge in wrong direction
    wrong = _raw_query(
        f"MATCH (i {{id: $iid}})-[r:`{IBIS}responds-to`]->(p {{id: $pid}}) RETURN type(r) AS t",
        {"iid": issue["id"], "pid": pos["id"]})
    assert len(wrong) == 0, "Should not have Issue→Position edge"

@test("CreateEntity tool: basic JSON-LD")
def _():
    r = json.loads(CreateEntity(json.dumps({
        "@type": "memory:Resource",
        "title": "CreateEntity test",
        "source": "https://example.com/doc"
    })))
    assert r["id"].startswith(f"{IRI_BASE}/resource/R-")
    _assert_ia(r["id"])

@test("CreateEntity tool: with custom context")
def _():
    r = json.loads(CreateEntity(json.dumps({
        "@context": {"pole": "http://example.org/pole#"},
        "@type": "ibis:Issue",
        "description": "POLE test",
        "pole:entityType": "Event"
    })))
    rows = _raw_query("MATCH (n {id: $id}) RETURN n.`http://example.org/pole#entityType` AS pe",
                      {"id": r["id"]})
    assert rows[0]["pe"] == "Event"
    _assert_ia(r["id"])

# ── Closed-world validation tests ──────────────────────────────────────

@test("validate: unknown type accepted (open world)")
def _():
    result = _store_jsonld({"@type": "memory:Bogus", "description": "open world"}, validate=True)
    assert result["id"], "Unknown type should be accepted — open world"
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN labels(n) AS lbls", {"id": result["id"]})
    assert f"{MEMORY}Bogus" in rows[0]["lbls"]

@test("validate: unknown property rejected")
def _():
    try:
        _store_jsonld({"@type": "ibis:Issue", "description": "ok", "bogus_field": "nope"}, validate=True)
        assert False, "Should have raised"
    except GraphError as e:
        assert "not allowed" in str(e)

@test("validate: unknown property via core prefix rejected")
def _():
    try:
        _store_jsonld({"@type": "ibis:Issue", "description": "ok",
                       "memory:bogusField": "nope"}, validate=True)
        assert False, "Should have raised"
    except GraphError as e:
        assert "not allowed" in str(e)

@test("validate: known type+properties pass with validate=True")
def _():
    result = _store_jsonld({"@type": "ibis:Issue", "description": "Valid doc"}, validate=True)
    assert result["id"].startswith(f"{IRI_BASE}/issue/I-")

@test("validate: user @context keys pass through")
def _():
    result = _store_jsonld({
        "@type": "ibis:Issue", "description": "User ext",
        "@context": {"custom": "http://example.org/custom#"},
        "custom:field": "value"
    }, validate=True)
    assert result["id"].startswith(f"{IRI_BASE}/issue/I-")

@test("validate: @reverse unknown edge rejected")
def _():
    pos = _store_jsonld({"@type": "ibis:Position", "description": "rev test"}, validate=False)
    try:
        _store_jsonld({
            "@type": "ibis:Issue", "description": "rev test",
            "@reverse": {"memory:bogusEdge": pos["id"]}
        }, validate=True)
        assert False, "Should have raised"
    except GraphError as e:
        assert "Unknown reverse edge" in str(e)

@test("validate: validate=False suppresses all checks")
def _():
    result = _store_jsonld({"@type": "memory:Bogus", "description": "anything", "x": 1}, validate=False)
    assert result["id"]  # stored without error

@test("validate: ResourceCreate sets status active")
def _():
    r = json.loads(ResourceCreate(uri="https://example.com/doc"))
    edges = _raw_query(f"MATCH (n {{id: $id}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid",
                       {"id": r["id"]})
    assert len(edges) == 1
    assert edges[0]["sid"] == f"{MEMORY_VOCAB}status-active"

@test("validate: CreateEntity with status stores as property, not edge")
def _():
    r = json.loads(CreateEntity(json.dumps({
        "@type": "ibis:Issue", "description": "CE status test", "status": "open"
    }), validate=False))
    # CreateEntity is pure JSON-LD POST — status is a bare property, not an edge
    edges = _raw_query(f"MATCH (n {{id: $id}})-[:`{MEMORY_VOCAB}status`]->(s) RETURN s.id AS sid",
                       {"id": r["id"]})
    assert len(edges) == 0, "CreateEntity should NOT create status edges"
    rows = _raw_query("MATCH (n {id: $id}) RETURN n.status AS s", {"id": r["id"]})
    assert rows[0]["s"] == "open"

@test("validate: cross-type property rejected")
def _():
    # 'question' is allowed on Decision but not on Issue
    try:
        _store_jsonld({"@type": "ibis:Issue", "description": "ok", "question": "nope"}, validate=True)
        assert False, "Should have raised"
    except GraphError as e:
        assert "not allowed" in str(e)

@test("validate: known edge passes with validate=True")
def _():
    issue = _store_jsonld({"@type": "ibis:Issue", "description": "edge pass test"}, validate=True)
    pos = _store_jsonld({"@type": "ibis:Position", "description": "edge pass pos",
                         "ibis:responds-to": issue["id"]}, validate=True)
    edges = _raw_query(
        f"MATCH (p {{id: $pid}})-[r:`{IBIS_RESPONDS_TO}`]->(i {{id: $iid}}) RETURN type(r) AS t",
        {"pid": pos["id"], "iid": issue["id"]})
    assert len(edges) == 1

@test("validate: CreateEntity with unknown type accepted (open world)")
def _():
    r = json.loads(CreateEntity(json.dumps({"@type": "memory:Bogus", "description": "open world"})))
    assert "id" in r, "Unknown type should be accepted — open world"
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN labels(n) AS lbls", {"id": r["id"]})
    assert f"{MEMORY}Bogus" in rows[0]["lbls"]

@test("validate: type key is @type alias even when @type present")
def _():
    # "type" is always "@type" per JSON-LD context — silently skipped, not stored as property
    result = _store_jsonld({"@type": "ibis:Issue", "description": "ok", "type": "extra"}, validate=True)
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{MEMORY}type` AS t", {"id": result["id"]})
    assert rows[0]["t"] is None  # "type" was NOT stored as memory:type

@test("validate: type key accepted as @type alias when @type absent")
def _():
    result = _store_jsonld({"type": "ibis:Issue", "description": "alias test"}, validate=False)
    assert result["type"] == IBIS_ISSUE

@test("validate: user prefix:key passes through")
def _():
    result = _store_jsonld({
        "@type": "ibis:Issue", "description": "prefix test",
        "@context": {"ext": "http://example.org/ext#"},
        "ext:priority": "high", "ext:reviewer": "alice"
    }, validate=True)
    rows = _raw_query("MATCH (n {id: $id}) RETURN n.`http://example.org/ext#priority` AS p",
                      {"id": result["id"]})
    assert rows[0]["p"] == "high"

# ── Cross-cutting coverage ─────────────────────────────────────────────

@test("GraphVersion: _check_graph_versions passes with correct version")
def _():
    _server_module._gv_cache = None  # clear cache
    # Seed the required version
    _raw_query(f"MERGE (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) SET gv.status = $s",
               {"id": REQUIRED_GRAPH_VERSION, "s": GV_ACTIVE})
    _check_graph_versions()  # should not raise
    # Cleanup
    _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) DELETE gv",
               {"id": REQUIRED_GRAPH_VERSION})
    _server_module._gv_cache = None

@test("GraphVersion: _check_graph_versions raises on wrong version")
def _():
    _server_module._gv_cache = None
    _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) DETACH DELETE gv")
    _raw_query(f"CREATE (gv:`{MEMORY_GRAPH_VERSION}` {{id: 'test-gv-old', status: '{GV_ACTIVE}'}})")
    try:
        _check_graph_versions()
        assert False, "Should have raised RuntimeError"
    except RuntimeError as e:
        assert "migration" in str(e).lower(), f"Missing migration instructions: {e}"
        assert REQUIRED_GRAPH_VERSION in str(e)
    finally:
        _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) DETACH DELETE gv")
        _server_module._gv_cache = None

@test("GraphVersion: _check_graph_versions rejects unbootstrapped graph")
def _():
    _server_module._gv_cache = None
    _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) DETACH DELETE gv")
    try:
        _check_graph_versions()
        assert False, "Should have raised RuntimeError"
    except RuntimeError as e:
        assert "no schema version" in str(e).lower()
    _server_module._gv_cache = None

@test("GraphVersion: _check_graph_versions rejects multiple active versions")
def _():
    _server_module._gv_cache = None
    _raw_query(f"CREATE (gv:`{MEMORY_GRAPH_VERSION}` {{id: 'http://example.com/GV-other', status: '{GV_ACTIVE}'}})")
    try:
        _check_graph_versions()
        assert False, "Should have raised RuntimeError"
    except RuntimeError as e:
        assert "multiple" in str(e).lower(), f"Should mention multiple versions: {e}"
    finally:
        _raw_query("MATCH (gv {id: 'http://example.com/GV-other'}) DETACH DELETE gv")
        _server_module._gv_cache = None

@test("GraphVersion: expand status allows operation")
def _():
    _server_module._gv_cache = None
    _raw_query(f"CREATE (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id, status: $s}})",
               {"id": REQUIRED_GRAPH_VERSION, "s": GV_EXPAND})
    _check_graph_versions()  # expand should be accepted
    _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) DETACH DELETE gv")
    _server_module._gv_cache = None

@test("GraphVersion: cache respects TTL")
def _():
    _server_module._gv_cache = None
    _raw_query(f"CREATE (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id, status: $s}})",
               {"id": REQUIRED_GRAPH_VERSION, "s": GV_ACTIVE})
    _check_graph_versions()
    assert _server_module._gv_cache is not None
    cached = _server_module._gv_cache
    _check_graph_versions()  # should use cache
    assert _server_module._gv_cache is cached  # same object
    _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) DETACH DELETE gv")
    _server_module._gv_cache = None

@test("GraphVersion: version IRI is in memory namespace, status values are plain strings")
def _():
    assert REQUIRED_GRAPH_VERSION.startswith(MEMORY_VOCAB)
    assert GV_ACTIVE == "active"
    assert GV_EXPAND == "expand"

# ── SKOS Status Concept Bootstrap ──────────────────────────────────────
# (Covered by bootstrap gate at top of file)

# ── Server Instructions ────────────────────────────────────────────────

@test("Server instructions loaded from MCP_API_GUIDE.md")
def _():
    text = _load_instructions()
    assert "NeptuneMemory" in text
    assert "ScopeAddMember" in text

@test("GraphVersion: bootstrap into empty graph")
def _():
    _server_module._gv_cache = None
    _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) DETACH DELETE gv")
    # Case 1: empty graph — should create
    bs.bootstrap(_raw_query)
    rows = _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) RETURN gv.status AS s",
                      {"id": REQUIRED_GRAPH_VERSION})
    assert rows, "GraphVersion node should exist after bootstrap"
    assert rows[0]["s"] == "active"
    # Case 2: already present — idempotent
    bs.bootstrap(_raw_query)
    count = _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) RETURN count(gv) AS c",
                       {"id": REQUIRED_GRAPH_VERSION})
    assert count[0]["c"] == 1, "Bootstrap should be idempotent"

@test("GraphVersion: bootstrap refuses when different version exists")
def _():
    _server_module._gv_cache = None
    _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) DETACH DELETE gv")
    # Seed a foreign version
    _raw_query(f"CREATE (gv:`{MEMORY_GRAPH_VERSION}` {{id: 'http://example.com/GV-future-v99', status: 'active'}})")
    try:
        bs.bootstrap(_raw_query)
        assert False, "Should have raised RuntimeError"
    except RuntimeError as e:
        assert "migration" in str(e).lower(), f"Should mention migration, got: {e}"
    # Our version should NOT have been created
    rows = _raw_query(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) RETURN gv.id AS id",
                      {"id": REQUIRED_GRAPH_VERSION})
    assert not rows, "Should not create our version when foreign version exists"

@test("_store_jsonld: missing @type raises GraphError")
def _():
    try:
        _store_jsonld({"description": "no type"}, validate=False)
        assert False, "Should have raised"
    except GraphError as e:
        assert "@type" in str(e)

@test("_store_jsonld: empty doc raises GraphError")
def _():
    try:
        _store_jsonld({}, validate=False)
        assert False, "Should have raised"
    except GraphError:
        pass

@test("CreateEntity: malformed JSON returns error")
def _():
    try:
        CreateEntity("not json")
        assert False, "Should have raised"
    except json.JSONDecodeError:
        pass

@test("IBISAddArgument: no supports or opposes returns error")
def _():
    r = json.loads(IBISAddArgument("claim without target"))
    assert "error" in r

@test("ScopeCreate: invalid kind returns error")
def _():
    r = json.loads(ScopeCreate("bad", kind="galaxy"))
    assert "error" in r

@test("Status: unknown status value returns error")
def _():
    r = json.loads(TaskCreate(title="status test", scope_id=_test_scope()))
    r2 = json.loads(TaskUpdate(task_id=r["id"], status="bogus"))
    assert "error" in r2, f"Unknown status should error: {r2}"
    assert "bogus" in r2["error"]

@test("JSON-LD: all create tools return @context")
def _():
    _dec_id = _quick_decision()
    _sid = _test_scope()
    for tool, args, kwargs in [
        (IBISCreateIssue, ("ctx test",), {}),
        (DecisionRecord, (), {}),
        (TaskCreate, ("ctx task",), {"scope_id": _sid}),
        (ConstraintAdd, ("ctx constraint", _dec_id), {}),
        (ResourceCreate, ("https://example.com",), {}),
    ]:
        if tool == DecisionRecord:
            r = json.loads(tool(question="ctx q?", answer="ctx a",
                                human_statement="Context test decision statement"))
        else:
            r = json.loads(tool(*args, **kwargs))
        assert "@context" in r, f"{tool.__name__} missing @context"
        assert r["@context"].get("id") == "@id", f"{tool.__name__} @context missing id→@id"

@test("JSON-LD: all create tools include @base in @context")
def _():
    _sid = _test_scope()
    for tool, args, kwargs in [
        (IBISCreateIssue, ("base test",), {}),
        (DecisionRecord, (), {"question": "base q?", "answer": "base a",
                              "human_statement": "Base test decision statement"}),
        (TaskCreate, ("base task",), {"scope_id": _sid}),
        (ScopeCreate, ("base scope",), {"kind": "project"}),
    ]:
        r = json.loads(tool(*args, **kwargs))
        ctx = r["@context"]
        assert "@base" in ctx, f"{tool.__name__} @context missing @base"
        assert ctx["@base"].startswith("http://") or ctx["@base"].startswith("https://"), f"{tool.__name__} @base not a URI: {ctx['@base']}"

@test("JSON-LD: @context includes type as @type alias")
def _():
    r = json.loads(IBISCreateIssue("type alias test"))
    assert r["@context"].get("type") == "@type"

@test("validate: type-only doc (no @type) uses type key as @type")
def _():
    # {"type": "memory:Bogus"} — "type" is an alias for @type per @context
    # Open-world: unknown type accepted, node created with that label
    result = _store_jsonld({"type": "memory:Bogus", "description": "x"}, validate=True)
    assert result["id"], "type key as @type alias should work"
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN labels(n) AS lbls", {"id": result["id"]})
    assert f"{MEMORY}Bogus" in rows[0]["lbls"]

@test("Provenance: session ID is full IRI")
def _():
    r = json.loads(IBISCreateIssue("session iri test"))
    sid = _get_session_id()
    assert sid.startswith(f"{IRI_BASE}/session/s-"), f"session ID not a full IRI: {sid}"

@test("Provenance: interaction ID is full IRI")
def _():
    result = _store_jsonld({"@type": "ibis:Issue", "description": "int iri test"}, validate=False)
    iid = result["interaction"]
    assert iid.startswith(f"{IRI_BASE}/interaction/int-"), f"interaction ID not a full IRI: {iid}"

@test("IBISListIssues: scope_id + status combined filter")
def _():
    scope = json.loads(ScopeCreate("combo-scope", kind="project"))
    i1 = json.loads(IBISCreateIssue("combo open", status="open"))
    i2 = json.loads(IBISCreateIssue("combo resolved", status="open"))
    # Resolve i2: add a position and adopt it
    p = json.loads(IBISAddPosition("answer", i2["id"]))
    IBISResolveIssue(i2["id"], adopted_position=p["id"])
    ScopeAddMember(scope["id"], i1["id"])
    ScopeAddMember(scope["id"], i2["id"])
    # Filter: scope + open — should return only i1
    r = json.loads(IBISListIssues(status="open", scope_id=scope["id"]))
    ids = [x["id"] for x in r["issues"]]
    assert i1["id"] in ids, "open issue missing from scope+status filter"
    assert i2["id"] not in ids, "resolved issue should be excluded by scope+status filter"

@test("_store_jsonld: list @type uses first element as label and applies all labels")
def _():
    result = _store_jsonld({"@type": ["ibis:Issue", "memory:Evidence"], "description": "multi-type"}, validate=False)
    assert result["type"] == IBIS_ISSUE, f"expected first type as label, got {result['type']}"
    # Both labels should be on the node
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN labels(n) AS lbls", {"id": result["id"]})
    assert IBIS_ISSUE in rows[0]["lbls"], "Should have ibis:Issue label"
    assert f"{MEMORY}Evidence" in rows[0]["lbls"], "Should have memory:Evidence label"

@test("IRI: all create tools return valid IRIs")
def _():
    _dec_id = _quick_decision()
    _sid = _test_scope()
    for tool, args, kwargs, prefix in [
        (IBISCreateIssue, ("iri test",), {}, f"{IRI_BASE}/issue/I-"),
        (DecisionRecord, (), {}, f"{IRI_BASE}/decision/D-"),
        (TaskCreate, ("iri task",), {"scope_id": _sid}, f"{IRI_BASE}/task/T-"),
        (ConstraintAdd, ("iri cn", _dec_id), {}, f"{IRI_BASE}/constraint/CN-"),
        (ResourceCreate, ("https://x.com",), {}, f"{IRI_BASE}/resource/R-"),
    ]:
        if tool == DecisionRecord:
            r = json.loads(tool(question="iri q?", answer="iri a",
                                human_statement="IRI test decision statement"))
        else:
            r = json.loads(tool(*args, **kwargs))
        assert r["id"].startswith(prefix), f"{tool.__name__}: {r['id']} doesn't start with {prefix}"

@test("_resolve_id: localName to IRI")
def _():
    assert _resolve_id("I-00008000") == f"{IRI_BASE}/issue/I-00008000"
    assert _resolve_id("T-00008027") == f"{IRI_BASE}/task/T-00008027"
    assert _resolve_id("E-00008010") == f"{IRI_BASE}/episode/E-00008010"

@test("_resolve_id: type/localName to IRI")
def _():
    assert _resolve_id("task/T-00008011") == f"{IRI_BASE}/task/T-00008011"
    assert _resolve_id("scope/S-00008008") == f"{IRI_BASE}/scope/S-00008008"
    assert _resolve_id("procedure/PR-00008003") == f"{IRI_BASE}/procedure/PR-00008003"
    assert _resolve_id("issue/I-00008000") == f"{IRI_BASE}/issue/I-00008000"
    assert _resolve_id("actor/U-abc12345") == f"{IRI_BASE}/actor/U-abc12345"
    assert _resolve_id("actor/AG-abc12345") == f"{IRI_BASE}/actor/AG-abc12345"
    assert _resolve_id("session/s-abc12345") == f"{IRI_BASE}/session/s-abc12345"
    # path form and bare form produce identical IRIs
    assert _resolve_id("task/T-00008011") == _resolve_id("T-00008011")
    # unknown type path raises GraphError
    try:
        _resolve_id("bogus/X-abc12345")
        assert False, "Should have raised GraphError"
    except GraphError as e:
        assert "bogus/X-abc12345" in str(e)
        assert "Valid prefixes" in str(e)

@test("_resolve_id: full IRI passes through")
def _():
    iri = f"{IRI_BASE}/issue/I-00008000"
    assert _resolve_id(iri) == iri

@test("_resolve_id: prefix:name expands")
def _():
    assert _resolve_id("ibis:Issue") == f"{IBIS}Issue"

@test("Provenance: DecisionRecord has interaction edge")
def _():
    r = json.loads(DecisionRecord(question="prov test?", answer="yes",
                                   human_statement="Provenance test decision statement"))
    edges = _raw_query(
        f"MATCH (n {{id: $id}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"id": r["id"]})
    assert len(edges) >= 1
    _assert_ia(r["id"])

@test("Provenance: TaskCreate has interaction edge")
def _():
    r = json.loads(TaskCreate("prov task", scope_id=_test_scope()))
    edges = _raw_query(
        f"MATCH (n {{id: $id}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"id": r["id"]})
    assert len(edges) >= 1
    _assert_ia(r["id"])

@test("Scope: TaskCreate with scope creates edge")
def _():
    scope = json.loads(ScopeCreate("task-scope-test", kind="project"))
    task = json.loads(TaskCreate("scoped task", scope_id=scope["id"]))
    edges = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id AS sid",
        {"tid": task["id"], "sid": scope["id"]})
    assert len(edges) >= 1
    _assert_ia(scope["id"])

@test("Scope: TaskCreate sets isPartOf edge to scope")
def _():
    scope = json.loads(ScopeCreate("task-scope-prop-test", kind="project"))
    task = json.loads(TaskCreate("scoped prop task", scope_id=scope["id"]))
    # Verify isPartOf edge exists (edge is sole authority, no property)
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id AS scope_id",
        {"tid": task["id"], "sid": scope["id"]})
    assert rows, f"isPartOf edge to scope not found"
    assert rows[0]["scope_id"] == scope["id"], \
        f"isPartOf target mismatch: {rows[0]['scope_id']} != {scope['id']}"

@test("Scope: TaskCreate short-form scope_id resolves to full IRI edge")
def _():
    scope = json.loads(ScopeCreate("task-scope-shortform-test", kind="project"))
    full_iri = scope["id"]
    # Extract short form: "scope/S-xxx" → "S-xxx"
    short_form = full_iri.rsplit("/", 1)[-1]
    task = json.loads(TaskCreate("short-form scope task", scope_id=short_form))
    # Edge target must be the full IRI, not the short form
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE s.id CONTAINS '/scope/' RETURN s.id AS scope_id",
        {"tid": task["id"]})
    assert rows, "isPartOf edge to scope not found"
    assert rows[0]["scope_id"] == full_iri, \
        f"isPartOf target should be full IRI {full_iri}, got: {rows[0]['scope_id']}"

@test("Scope: TaskCreate with parent_task inherits scope edge")
def _():
    scope = json.loads(ScopeCreate("task-inherit-prop-test", kind="project"))
    parent = json.loads(TaskCreate("parent task", scope_id=scope["id"]))
    child = json.loads(TaskCreate("child task", parent_task=parent["id"]))
    # Child should inherit scope via isPartOf edge from parent
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE s.id CONTAINS '/scope/' RETURN s.id AS scope_id",
        {"tid": child["id"]})
    assert rows, "Child task has no isPartOf edge to scope"
    assert rows[0]["scope_id"] == scope["id"], \
        f"Child memory:scope_id should match parent scope: {rows[0]['scope_id']} != {scope['id']}"

@test("Scope: TaskCreate without scope_id or parent_task returns error")
def _():
    r = json.loads(TaskCreate("scopeless task"))
    assert "error" in r, "TaskCreate without scope_id should error"
    assert "scope_id is required" in r["error"]

@test("Scope: DecisionRecord with scope creates edge")
def _():
    scope = json.loads(ScopeCreate("dec-scope-test", kind="project"))
    dec = json.loads(DecisionRecord(question="scoped q?", answer="a",
                                     human_statement="Scoped decision test statement",
                                     scope_id=scope["id"]))
    edges = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id AS sid",
        {"did": dec["id"], "sid": scope["id"]})
    assert len(edges) >= 1
    _assert_ia(scope["id"])

# ── Workload Management ────────────────────────────────────────────────

@test("Workload: create focus scope, assign items, query by scope")
def _():
    focus = json.loads(ScopeCreate("agent-focus", kind="focus"))
    t1 = json.loads(TaskCreate("Review auth module", scope_id=focus["id"]))
    t2 = json.loads(TaskCreate("Fix CI pipeline", scope_id=focus["id"]))
    ScopeAddMember(focus["id"], t1["id"])
    ScopeAddMember(focus["id"], t2["id"])
    items = _raw_query(f"MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN n.id AS id",
                       {"sid": focus["id"]})
    assert len(items) == 2
    _assert_ia(focus["id"])

@test("Workload: remove member from focus")
def _():
    focus = json.loads(ScopeCreate("unassign-focus", kind="focus"))
    task = json.loads(TaskCreate("Temp task", scope_id=focus["id"]))
    ScopeAddMember(focus["id"], task["id"])
    ScopeRemoveMember(focus["id"], task["id"])
    items = _raw_query(f"MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN n.id AS id",
                       {"sid": focus["id"]})
    assert len(items) == 0
    _assert_ia(focus["id"])

@test("Workload: focus scope under project via ScopeAddChild")
def _():
    proj = json.loads(ScopeCreate("wl-project", kind="project"))
    focus = json.loads(ScopeCreate("wl-focus", kind="focus"))
    ScopeAddChild(proj["id"], focus["id"])
    edges = _raw_query(f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN c.id AS cid",
                       {"pid": proj["id"], "cid": focus["id"]})
    assert edges, "Focus should be narrower child of project"
    # G5: skos:broader must never be written (narrower is canonical direction)
    broader = _raw_query(f"MATCH (c {{id: $cid}})-[:`{SKOS}broader`]->(p {{id: $pid}}) RETURN p.id AS pid",
                         {"cid": focus["id"], "pid": proj["id"]})
    assert not broader, "skos:broader must not be written — use narrower only"
    _assert_ia(proj["id"])

@test("ScopeRemoveChild removes narrower edge")
def _():
    proj = json.loads(ScopeCreate("rc-parent", kind="project"))
    feat = json.loads(ScopeCreate("rc-child", kind="feature"))
    ScopeAddChild(proj["id"], feat["id"])
    edges = _raw_query(f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN c",
                       {"pid": proj["id"], "cid": feat["id"]})
    assert edges, "precondition: narrower edge exists"
    r = json.loads(ScopeRemoveChild(proj["id"], feat["id"]))
    assert r == {}, f"Confirmation should be empty: {r}"
    gone = _raw_query(f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN c",
                      {"pid": proj["id"], "cid": feat["id"]})
    assert not gone, "ScopeRemoveChild should remove narrower edge"

# ── GraphQuery ─────────────────────────────────────────────────────────

@test("GraphQuery: basic read")
def _():
    r = json.loads(GraphQuery("RETURN 1 + 1 AS x"))
    assert r["results"][0]["x"] == 2
    assert r["count"] == 1

@test("GraphQuery: with params")
def _():
    issue = json.loads(IBISCreateIssue("GQ param test"))
    r = json.loads(GraphQuery(f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS}description` AS t",
                              {"id": issue["id"]}))
    assert r["results"][0]["t"] == "GQ param test"
    _assert_ia(issue["id"])

@test("GraphQuery: returns @context")
def _():
    r = json.loads(GraphQuery("RETURN 1 AS x"))
    assert "@context" in r
    ctx = r["@context"]
    # @base always present
    assert "@base" in ctx
    # id and type only present when referenced in response body
    # Namespace prefixes only present when referenced in response body
    assert "bestRating" not in ctx, "bestRating should be pruned (not in response)"
    # Verify pruning includes keys from response data
    r2 = json.loads(GraphQuery(f"MATCH (n) RETURN n.`{DCTERMS}title` AS title LIMIT 1"))
    assert "title" in r2["@context"], "title should be in context when in response"


# ── @context: minimal and complete ──────────────────────────────────────

def _assert_context_minimal(r: dict, tool_name: str):
    """Every non-@base entry in @context must be referenced in the response body."""
    ctx = r.get("@context", {})
    body_json = json.dumps({k: v for k, v in r.items() if k != "@context"})
    for key in ctx:
        if key.startswith("@"):
            continue
        # Prefix keys (end with # or /) are referenced if any value uses them as prefix:name
        ctx_val = ctx[key]
        is_prefix = isinstance(ctx_val, str) and (ctx_val.endswith("#") or ctx_val.endswith("/"))
        if is_prefix:
            assert f'"{key}:' in body_json or f"'{key}:" in body_json, (
                f"{tool_name}: @context prefix '{key}' not referenced in response body")
        elif key in ("id", "type"):
            pass  # always included by design
        else:
            assert key in r or any(key in json.dumps(v) for v in r.values() if isinstance(v, (dict, list))), (
                f"{tool_name}: @context key '{key}' not referenced in response body")


def _assert_context_complete(r: dict, tool_name: str):
    """Every non-@ key in the response body must have a mapping in @context
    (either directly or via a prefix that's in @context).
    Operational keys (warnings, redacted, tags_resolved) are exempt —
    they are server-side metadata, not linked data properties."""
    ctx = r.get("@context", {})
    # Operational keys: ephemeral server messages, not entity properties
    exempt = {"echo", "warning", "warnings", "redacted", "tags_resolved"}
    prefixes = {k for k, v in ctx.items()
                if not k.startswith("@") and isinstance(v, str) and (v.endswith("#") or v.endswith("/"))}
    for key in r:
        if key.startswith("@") or key in exempt:
            continue
        if key in ctx:
            continue
        if ":" in key and key.split(":")[0] in prefixes:
            continue
        assert False, (
            f"{tool_name}: response key '{key}' has no mapping in @context. "
            f"Context keys: {sorted(k for k in ctx if not k.startswith('@'))}")


@test("JSON-LD: @context is COMPLETE — every response key has a mapping")
def _():
    """Create one entity per tool category and verify @context completeness."""
    tools_and_results = [
        ("IBISCreateIssue", json.loads(IBISCreateIssue("completeness test"))),
        ("IBISAddPosition", None),  # needs issue id
        ("TaskCreate", json.loads(TaskCreate("completeness task", scope_id=_test_scope()))),
        ("DecisionRecord", json.loads(DecisionRecord(question="test?", answer="yes",
                                                      human_statement="Completeness test decision statement"))),
        ("EpisodeCreate", json.loads(EpisodeCreate("human", "agent"))),
        ("ScopeCreate", json.loads(ScopeCreate("completeness-scope", kind="project"))),
        ("ProcedureCreate", json.loads(ProcedureCreate(title="completeness proc", body="body"))),
    ]
    issue_id = tools_and_results[0][1]["id"]
    tools_and_results[1] = ("IBISAddPosition",
                            json.loads(IBISAddPosition("completeness pos", addresses=issue_id)))
    for tool_name, r in tools_and_results:
        _assert_context_complete(r, tool_name)


@test("JSON-LD: @context is MINIMAL — no unreferenced entries")
def _():
    """Verify @context doesn't include keys/prefixes not used in the response."""
    r = json.loads(IBISCreateIssue("minimality test"))
    _assert_context_minimal(r, "IBISCreateIssue")
    r2 = json.loads(TaskCreate("minimality task", scope_id=_test_scope()))
    _assert_context_minimal(r2, "TaskCreate")

# ── Use cases: Workload Management ──────────────────────────────────────

@test("UC: Agent creates focus scope, assigns blockers, queries workload")
def _():
    proj = json.loads(ScopeCreate("uc-wl-project", kind="project"))
    focus = json.loads(ScopeCreate("uc-agent-focus", kind="focus"))
    ScopeAddChild(proj["id"], focus["id"])
    t1 = json.loads(TaskCreate("Deploy auth", scope_id=proj["id"]))
    t2 = json.loads(TaskCreate("Write docs", scope_id=proj["id"]))
    ScopeAddMember(focus["id"], t1["id"])
    ScopeAddMember(focus["id"], t2["id"])
    # Query focus items
    items = _raw_query(f"MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}) RETURN n.id AS id, n.`{DCTERMS}title` AS title",
                       {"fid": focus["id"]})
    assert len(items) == 2
    _assert_ia(proj["id"])

@test("UC: Complete task, remove from focus")
def _():
    focus = json.loads(ScopeCreate("uc-done-focus", kind="focus"))
    task = json.loads(TaskCreate("Temp blocker", scope_id=focus["id"]))
    ScopeAddMember(focus["id"], task["id"])
    Submit(task_id=task["id"])
    Claim(task_id=task["id"])
    TaskUpdate(task["id"], status="done")
    ScopeRemoveMember(focus["id"], task["id"])
    items = _raw_query(f"MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}) RETURN n.id AS id",
                       {"fid": focus["id"]})
    assert len(items) == 0
    _assert_ia(focus["id"])

# ── Use cases: GraphQuery (openCypher over RDF) ───────────────────────

@test("UC: GraphQuery IRI-labeled traversal")
def _():
    issue = json.loads(IBISCreateIssue("GQ traversal test"))
    pos = json.loads(IBISAddPosition("Use Neptune", addresses=issue["id"]))
    # Traverse Position→Issue via IRI edge type (IBIS spec direction)
    r = json.loads(GraphQuery(
        f"MATCH (p)-[:`{IBIS_RESPONDS_TO}`]->(i {{id: $iid}}) "
        f"RETURN p.`{DCTERMS}description` AS t",
        {"iid": issue["id"]}))
    assert r["results"][0]["t"] == "Use Neptune"
    _assert_ia(issue["id"])

@test("UC: GraphQuery aggregation — count by type")
def _():
    r = json.loads(GraphQuery(
        "MATCH (n) WITH labels(n)[0] AS lbl "
        "RETURN lbl, count(*) AS cnt ORDER BY cnt DESC LIMIT 5"))
    assert r["count"] >= 1
    assert "lbl" in r["results"][0]

# ── Echo (graph operations) ────────────────────────────────────────────

@test("echo: ScopeAddMember confirmation includes echo when echo=True")
def _():
    scope = json.loads(ScopeCreate("echo-test", kind="project"))
    issue = json.loads(IBISCreateIssue("Echo issue"))
    r = json.loads(ScopeAddMember(scope["id"], issue["id"], echo=True))
    assert "echo" in r, f"Confirmation tools should include echo when requested: {r}"
    assert isinstance(r["echo"], list)
    assert len(r["echo"]) > 0, "Should have at least one Cypher op"
    assert set(r.keys()) == {"@context", "echo"}, f"Echo confirmation should only have @context and echo: {set(r.keys())}"

@test("echo: suppressed with echo=False")
def _():
    r = json.loads(IBISCreateIssue("No echo test", echo=False))
    assert "echo" not in r, "echo should be suppressed"

@test("echo: absent by default (no echo parameter)")
def _():
    r = json.loads(IBISCreateIssue("Default echo test"))
    assert "echo" not in r, "echo should be absent by default"

@test("echo: _set_status shows status edge")
def _():
    r = json.loads(IBISCreateIssue("Status echo test", echo=True))
    assert "echo" in r
    assert any("status" in op for op in r["echo"])

@test("echo: EpisodeCreate includes echo")
def _():
    r = json.loads(EpisodeCreate("test input", "test response", echo=True))
    assert "echo" in r

@test("echo: embedding vectors replaced with [...] in echo")
def _():
    r = json.loads(EpisodeCreate("echo vector test", "response", echo=True))
    assert "echo" in r
    for op in r["echo"]:
        assert "0.0" not in op or len(op) < 500, \
            f"Echo contains raw embedding ({len(op)} chars): {op[:80]}..."
        if "vectors" in op:
            assert "[...]" in op, f"Vector op should use [...]: {op[:80]}..."

# ── Validate (vocabulary validation) ───────────────────────────────────

@test("validate: near-match status errors with warning")
def _():
    # "Open" is close to "open" — should error (unknown) with a warning
    r = json.loads(IBISCreateIssue("Validate test", status="Open"))
    assert "error" in r, f"Near-match status should error: {r}"

@test("validate: disabled with validate=False")
def _():
    r = json.loads(IBISCreateIssue("No validate test", status="Open", validate=False))
    assert not r.get("warnings")

# ── Test gaps: status and edge invariants ───────────────────────────────

@test("TaskList: status filter returns only matching tasks")
def _():
    _sid = _test_scope()
    t1 = json.loads(TaskCreate("TL filter active", scope_id=_sid))
    Submit(task_id=t1["id"])
    Claim(task_id=t1["id"])
    t2 = json.loads(TaskCreate("TL filter done", scope_id=_sid))
    Submit(task_id=t2["id"])
    Claim(task_id=t2["id"])
    TaskUpdate(t2["id"], status="done")
    r = json.loads(TaskList(status="active"))
    ids = {t["id"] for t in r.get("tasks", [])}
    assert t1["id"] in ids
    assert t2["id"] not in ids

@test("TaskList: CBD includes status and edges")
def _():
    scope = json.loads(ScopeCreate("tl-cbd-scope", kind="project"))
    parent = json.loads(TaskCreate("TL-CBD parent", scope_id=scope["id"]))
    child = json.loads(TaskCreate("TL-CBD child", parent_task=parent["id"]))
    r = json.loads(TaskList())
    child_desc = next((t for t in r["tasks"] if t["id"] == child["id"]), None)
    assert child_desc, "child should be in list"
    assert "status" in child_desc, "CBD should include status"
    assert "edges" in child_desc, "CBD should include edges"
    part_of = child_desc["edges"].get("isPartOf", child_desc["edges"].get("dcterms:isPartOf", []))
    assert any(e["id"] == parent["id"] for e in part_of), "should show parent in edges"

@test("TaskGet: returns task with children")
def _():
    scope = json.loads(ScopeCreate("tg-children-scope", kind="project"))
    parent = json.loads(TaskCreate("TG parent", scope_id=scope["id"]))
    c1 = json.loads(TaskCreate("TG child 1", parent_task=parent["id"]))
    c2 = json.loads(TaskCreate("TG child 2", parent_task=parent["id"]))
    r = json.loads(TaskGet(parent["id"]))
    assert "task" in r
    assert r["task"]["id"] == parent["id"]
    assert "children" in r, "should include children"
    child_ids = {c["id"] for c in r["children"]}
    assert c1["id"] in child_ids
    assert c2["id"] in child_ids

@test("TaskGet: include_children=False omits children")
def _():
    scope = json.loads(ScopeCreate("tg-nochildren-scope", kind="project"))
    parent = json.loads(TaskCreate("TG no-children parent", scope_id=scope["id"]))
    json.loads(TaskCreate("TG no-children child", parent_task=parent["id"]))
    r = json.loads(TaskGet(parent["id"], include_children=False))
    assert "task" in r
    assert "children" not in r

@test("TaskGet: nonexistent task raises error")
def _():
    r = json.loads(TaskGet("T-nonexistent"))
    assert "error" in r

@test("TaskGet: CBD includes dependency edges from depends_on")
def _():
    scope = json.loads(ScopeCreate("tg-dep-edge-scope", kind="project"))
    dep = json.loads(TaskCreate("TG dep target", scope_id=scope["id"]))
    t = json.loads(TaskCreate("TG dep source", depends_on=[dep["id"]], scope_id=scope["id"]))
    r = json.loads(TaskGet(t["id"]))
    edges = r["task"].get("edges", {})
    assert "requires" in edges, f"expected requires in edges, got {list(edges.keys())}"

@test("TaskCreate depends_on creates dcterms:requires edges")
def _():
    _sid = _test_scope()
    dep1 = json.loads(TaskCreate("Dep task 1", scope_id=_sid))
    dep2 = json.loads(TaskCreate("Dep task 2", scope_id=_sid))
    t = json.loads(TaskCreate("Dependent task", depends_on=[dep1["id"], dep2["id"]], scope_id=_sid))
    assert "error" not in t
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_REQUIRES}`]->(d) RETURN d.id AS did",
        {"tid": t["id"]})
    dep_ids = {r["did"] for r in rows}
    assert dep1["id"] in dep_ids, "should require dep1"
    assert dep2["id"] in dep_ids, "should require dep2"

@test("TaskCreate parent_task creates dcterms:isPartOf edge to parent")
def _():
    scope = json.loads(ScopeCreate("parent-edge-scope", kind="project"))
    parent = json.loads(TaskCreate("Parent task", scope_id=scope["id"]))
    child = json.loads(TaskCreate("Child task", parent_task=parent["id"]))
    assert "error" not in child
    rows = _raw_query(
        f"MATCH (c {{id: $cid}})-[:`{DCTERMS_IS_PART_OF}`]->(p:`{MEMORY}Task` {{id: $pid}}) RETURN p.id AS pid",
        {"cid": child["id"], "pid": parent["id"]})
    assert rows, "child should have isPartOf edge to parent task"

@test("TaskCreate: subtask inherits parent's scope when scope_id omitted")
def _():
    scope = json.loads(ScopeCreate("inherit-scope", kind="project"))
    parent = json.loads(TaskCreate("Inherit parent", scope_id=scope["id"]))
    child = json.loads(TaskCreate("Inherit child", parent_task=parent["id"]))
    assert "error" not in child, f"Should succeed: {child}"
    # Verify child has scope edge
    rows = _raw_query(
        f"MATCH (c {{id: $cid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id",
        {"cid": child["id"], "sid": scope["id"]})
    assert rows, "child should inherit parent's scope"

@test("TaskCreate: subtask with parent_task but no scope errors if parent has no scope")
def _():
    # Create scopeless parent via direct graph insertion (bypasses TaskCreate scope_id requirement)
    import uuid as _uuid
    parent_id = f"{IRI_BASE}/task/T-{_uuid.uuid4().hex[:8]}"
    _raw_query(
        f"CREATE (t:`{MEMORY_TASK}` {{id: $id, `{DCTERMS_TITLE}`: 'Scopeless parent'}}) "
        f"WITH t MATCH (s {{id: $sid}}) CREATE (t)-[:`{MEMORY_STATUS}`]->(s)",
        {"id": parent_id, "sid": STATUS_BACKLOG})
    r = json.loads(TaskCreate("Orphan child", parent_task=parent_id))
    assert "error" in r, f"Should error when parent has no scope: {r}"
    assert "no scope" in r["error"].lower(), f"Error should mention scope: {r['error']}"

@test("TaskCreate: subtask with explicit scope_id does not inherit")
def _():
    s1 = json.loads(ScopeCreate("explicit-s1", kind="project"))
    s2 = json.loads(ScopeCreate("explicit-s2", kind="feature"))
    parent = json.loads(TaskCreate("Explicit parent", scope_id=s1["id"]))
    child = json.loads(TaskCreate("Explicit child", parent_task=parent["id"], scope_id=s2["id"]))
    assert "error" not in child
    # Child should be in s2, not s1
    rows = _raw_query(
        f"MATCH (c {{id: $cid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id",
        {"cid": child["id"], "sid": s2["id"]})
    assert rows, "child should be in explicitly provided scope"
    # Negative: child should NOT be in parent's scope
    rows2 = _raw_query(
        f"MATCH (c {{id: $cid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id",
        {"cid": child["id"], "sid": s1["id"]})
    assert not rows2, "child should NOT inherit parent's scope when scope_id is explicit"

@test("TaskUpdate: non-existent task returns error")
def _():
    r = json.loads(TaskUpdate("T-nonexistent", status="active"))
    assert "error" in r, f"Should error on non-existent task: {r}"
    assert "not found" in r["error"].lower()

@test("TaskUpdate: invalid status for task domain returns error")
def _():
    t = json.loads(TaskCreate("Status domain test", scope_id=_test_scope()))
    r = json.loads(TaskUpdate(t["id"], status="open"))
    assert "error" in r, f"Should reject non-task status: {r}"
    assert "invalid task status" in r["error"].lower()

@test("TaskCreate: dep==parent rejected as scheduling deadlock")
def _():
    scope = json.loads(ScopeCreate("deadlock-scope", kind="project"))
    p = json.loads(TaskCreate("Deadlock parent", scope_id=scope["id"]))
    r = json.loads(TaskCreate("Deadlock child", parent_task=p["id"], depends_on=[p["id"]]))
    assert "error" in r, f"Should reject dep==parent: {r}"
    assert "deadlock" in r["error"].lower()

@test("TaskCreate: parent_task must be a Task node")
def _():
    scope = json.loads(ScopeCreate("wrong-type-parent", kind="project"))
    r = json.loads(TaskCreate("Bad parent type", parent_task=scope["id"]))
    assert "error" in r, f"Should reject non-Task parent: {r}"
    assert "not a task" in r["error"].lower()

@test("TaskCreate: dep→parent cycle detected")
def _():
    scope = json.loads(ScopeCreate("dep-parent-cycle", kind="project"))
    a = json.loads(TaskCreate("Cycle A", scope_id=scope["id"]))
    b = json.loads(TaskCreate("Cycle B", scope_id=scope["id"], depends_on=[a["id"]]))
    # B requires A. Creating C with parent_task=A and depends_on=[B] means B→A is reachable
    r = json.loads(TaskCreate("Cycle C", parent_task=a["id"], depends_on=[b["id"]]))
    assert "error" in r, f"Should detect dep→parent cycle: {r}"
    assert "cycle" in r["error"].lower()

@test("TaskUpdate superseded status accepted")
def _():
    t = json.loads(TaskCreate("Supersede me", scope_id=_test_scope()))
    r = json.loads(TaskUpdate(t["id"], status="superseded"))
    assert r == {}, f"Should accept superseded: {r}"


@test("ScopeGetIssues: status filter returns only matching issues")
def _():
    scope = json.loads(ScopeCreate("sgi-filter-test", kind="project"))
    i1 = json.loads(IBISCreateIssue("SGI open"))
    i2 = json.loads(IBISCreateIssue("SGI resolved"))
    p = json.loads(IBISAddPosition("SGI answer", i2["id"]))
    ScopeAddMember(scope["id"], i1["id"])
    ScopeAddMember(scope["id"], i2["id"])
    IBISResolveIssue(i2["id"], adopted_position=p["id"])
    r = json.loads(ScopeGetIssues(scope["id"], status="open"))
    ids = {i["id"] for i in r.get("issues", [])}
    assert i1["id"] in ids
    assert i2["id"] not in ids

@test("_resolve_status: unknown value raises GraphError")
def _():
    try:
        _resolve_status("custom-workflow-state")
        assert False, "Should have raised GraphError"
    except GraphError as e:
        assert "custom-workflow-state" in str(e)

@test("_set_status: exactly one status edge after update")
def _():
    issue = json.loads(IBISCreateIssue("Edge count test"))
    _set_status(issue["id"], "open")
    _set_status(issue["id"], "resolved")
    edges = _raw_query(f"MATCH (n {{id: $nid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
                       {"nid": issue["id"]})
    assert len(edges) == 1, f"Expected 1 status edge, got {len(edges)}"
    assert edges[0]["sid"] == STATUS_RESOLVED
    _assert_ia(issue["id"])

@test("IBISResolveIssue: non-adopted positions get rejected status")
def _():
    issue = json.loads(IBISCreateIssue("Reject test"))
    p1 = json.loads(IBISAddPosition("Option A", addresses=issue["id"]))
    p2 = json.loads(IBISAddPosition("Option B", addresses=issue["id"]))
    r = json.loads(IBISResolveIssue(issue["id"], adopted_position=p1["id"]))
    assert r["adopted"] == p1["id"]
    assert p2["id"] in r["rejected"]
    # Verify rejected
    e2 = _raw_query(f"MATCH (p {{id: $pid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
                    {"pid": p2["id"]})
    assert e2 and e2[0]["sid"] == STATUS_REJECTED
    _assert_ia(issue["id"])

@test("IBISAddPosition: default status is exploring")
def _():
    issue = json.loads(IBISCreateIssue("Default status test"))
    pos = json.loads(IBISAddPosition("Some option", addresses=issue["id"]))
    edges = _raw_query(f"MATCH (p {{id: $pid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
                       {"pid": pos["id"]})
    assert edges and edges[0]["sid"] == STATUS_EXPLORING
    _assert_ia(issue["id"])

@test("IBISResolveIssue: nonexistent issue raises error")
def _():
    r = json.loads(IBISResolveIssue("I-00000000", adopted_position="P-00000000"))
    assert "error" in r, "Should reject nonexistent issue"

@test("IBISResolveIssue: nonexistent adopted_position raises error")
def _():
    issue = json.loads(IBISCreateIssue("Position guard test"))
    r = json.loads(IBISResolveIssue(issue["id"], adopted_position="P-00000000"))
    assert "error" in r, "Should reject nonexistent position"

@test("TaskGet: brief=True returns only CBD, no constraints/decisions")
def _():
    scope = json.loads(ScopeCreate("tg-brief-scope", kind="project"))
    t = json.loads(TaskCreate("TG brief test", scope_id=scope["id"]))
    _dec_id = _quick_decision()
    json.loads(ConstraintAdd("TG brief constraint", source_decision=_dec_id, scope_id=scope["id"]))
    r = json.loads(TaskGet(t["id"], brief=True))
    assert "task" in r
    assert "constraints" not in r, "brief should omit constraints"
    assert "decisions" not in r, "brief should omit decisions"
    assert "children" not in r, "brief should omit children"

@test("TaskGet: default returns scope-chain constraints")
def _():
    scope = json.loads(ScopeCreate("tg-info-scope", kind="project"))
    t = json.loads(TaskCreate("TG info test", scope_id=scope["id"]))
    _dec_id = _quick_decision()
    json.loads(ConstraintAdd("TG info constraint alpha", source_decision=_dec_id, scope_id=scope["id"]))
    json.loads(ConstraintAdd("TG info constraint beta", source_decision=_dec_id, scope_id=scope["id"]))
    r = json.loads(TaskGet(t["id"]))
    assert "constraints" in r, f"expected constraints in result, got {list(r.keys())}"
    texts = {c["text"] for c in r["constraints"]}
    assert "TG info constraint alpha" in texts
    assert "TG info constraint beta" in texts

@test("TaskGet: default returns scope decisions")
def _():
    scope = json.loads(ScopeCreate("tg-dec-scope", kind="project"))
    t = json.loads(TaskCreate("TG dec test", scope_id=scope["id"]))
    json.loads(DecisionRecord(question="TG dec question?", answer="TG dec answer",
                               human_statement="TaskGet scope decisions test statement",
                               scope_id=scope["id"]))
    r = json.loads(TaskGet(t["id"]))
    assert "decisions" in r, f"expected decisions in result, got {list(r.keys())}"
    assert any(d.get("answer") == "TG dec answer" for d in r["decisions"])

@test("TaskList: brief=True returns compact format")
def _():
    scope = json.loads(ScopeCreate("tl-brief-scope", kind="project"))
    dep = json.loads(TaskCreate("TL brief dep", scope_id=scope["id"]))
    t = json.loads(TaskCreate("TL brief main", scope_id=scope["id"], depends_on=[dep["id"]]))
    r = json.loads(TaskList(scope_id=scope["id"], brief=True))
    assert r["count"] >= 2
    titles = {task.get("title") for task in r["tasks"]}
    assert "TL brief main" in titles
    # Brief tasks should have requires list, not full CBD edges
    main = [task for task in r["tasks"] if task.get("title") == "TL brief main"][0]
    assert "requires" in main, f"brief should include requires, got {list(main.keys())}"

@test("TaskGet: rejects non-Task node (e.g. Issue ID)")
def _():
    issue = json.loads(IBISCreateIssue("TG type guard test"))
    r = json.loads(TaskGet(issue["id"]))
    assert "error" in r, "should reject Issue ID"

@test("TaskGet: scope-chain inherits parent scope constraints")
def _():
    parent = json.loads(ScopeCreate("tg-parent-scope", kind="project"))
    child = json.loads(ScopeCreate("tg-child-scope", kind="feature"))
    json.loads(ScopeAddChild(parent["id"], child["id"]))
    _dec_id = _quick_decision()
    json.loads(ConstraintAdd("TG parent constraint", source_decision=_dec_id, scope_id=parent["id"]))
    t = json.loads(TaskCreate("TG chain test", scope_id=child["id"]))
    r = json.loads(TaskGet(t["id"]))
    assert "constraints" in r, f"expected constraints from parent scope, got {list(r.keys())}"
    texts = {c["text"] for c in r["constraints"]}
    assert "TG parent constraint" in texts, f"parent constraint missing, got {texts}"

@test("TaskGet: task in empty scope returns no constraints or decisions")
def _():
    t = json.loads(TaskCreate("TG no-scope test", scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"]))
    assert "task" in r
    assert "constraints" not in r, "task in empty scope should have no constraints"
    assert "decisions" not in r, "task in empty scope should have no decisions"

@test("TaskList: brief=True includes status")
def _():
    scope = json.loads(ScopeCreate("tl-brief-status", kind="project"))
    t = json.loads(TaskCreate("TL brief status test", scope_id=scope["id"]))
    r = json.loads(TaskList(scope_id=scope["id"], brief=True))
    task = [x for x in r["tasks"] if x.get("title") == "TL brief status test"][0]
    assert task.get("status") is not None, f"brief should include status, got {task}"

@test("TaskGet: no children returns result without children key")
def _():
    t = json.loads(TaskCreate("TG no children leaf", scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"]))
    assert "task" in r
    assert "children" not in r, "leaf task should have no children key"

@test("TaskGet: task in two scopes gets constraints from both")
def _():
    s1 = json.loads(ScopeCreate("tg-multi-s1", kind="project"))
    s2 = json.loads(ScopeCreate("tg-multi-s2", kind="feature"))
    t = json.loads(TaskCreate("TG multi-scope", scope_id=s1["id"]))
    json.loads(ScopeAddMember(s2["id"], t["id"]))
    _dec_id = _quick_decision()
    json.loads(ConstraintAdd("TG multi constraint A", source_decision=_dec_id, scope_id=s1["id"]))
    json.loads(ConstraintAdd("TG multi constraint B", source_decision=_dec_id, scope_id=s2["id"]))
    r = json.loads(TaskGet(t["id"]))
    assert "constraints" in r
    texts = {c["text"] for c in r["constraints"]}
    assert "TG multi constraint A" in texts, f"missing s1 constraint, got {texts}"
    assert "TG multi constraint B" in texts, f"missing s2 constraint, got {texts}"

@test("TaskCreate: depends_on with nonexistent target returns error")
def _():
    r = json.loads(TaskCreate("TG bad dep", depends_on=["T-nonexistent"], scope_id=_test_scope()))
    assert "error" in r, "should reject nonexistent dependency target"

@test("TaskCreate: parent_task with nonexistent target returns error")
def _():
    r = json.loads(TaskCreate("TG bad parent", parent_task="T-nonexistent"))
    assert "error" in r, "should reject nonexistent parent task"

@test("TaskCreate: atomicity — no orphan node when depends_on target is invalid")
def _():
    _sid = _test_scope()
    good = json.loads(TaskCreate("Atomicity dep", scope_id=_sid))
    r = json.loads(TaskCreate("Atomicity test", depends_on=[good["id"], "T-nonexistent"], scope_id=_sid))
    assert "error" in r, "should fail when any target is invalid"
    # Verify no orphan node was created
    rows = _raw_query(
        f"MATCH (t:`{MEMORY}Task`) WHERE t.`{DCTERMS}title` = 'Atomicity test' RETURN t.id",
        {})
    assert not rows, "no task node should exist after failed creation"

@test("TaskCreate: cycle detection — self-referencing requires chain rejected")
def _():
    # Create A→B→C chain, then try to create D that depends on C
    # where C already requires B requires A. No cycle possible with new node.
    # But if we manually create a cycle in existing graph, TaskCreate should detect it.
    _sid = _test_scope()
    a = json.loads(TaskCreate("Cycle A", scope_id=_sid))
    b = json.loads(TaskCreate("Cycle B", depends_on=[a["id"]], scope_id=_sid))
    c = json.loads(TaskCreate("Cycle C", depends_on=[b["id"]], scope_id=_sid))
    # Manually create a cycle: A requires C (making A→B→C→A)
    _raw_query(
        f"MATCH (a {{id: $aid}}), (c {{id: $cid}}) CREATE (a)-[:`{DCTERMS_REQUIRES}`]->(c)",
        {"aid": a["id"], "cid": c["id"]})
    # Now creating a task that depends on A should detect the cycle in A's chain
    r = json.loads(TaskCreate("Cycle D", depends_on=[a["id"]], scope_id=_sid))
    assert "error" in r, f"should detect cycle in dependency chain: {r}"
    assert "ycle" in r.get("error", "").lower() or "cycle" in r.get("error", "").lower(), \
        f"error should mention cycle: {r['error']}"

@test("TaskList: brief=True task without deps has empty requires list")
def _():
    scope = json.loads(ScopeCreate("tl-brief-nodep", kind="project"))
    t = json.loads(TaskCreate("TL brief no deps", scope_id=scope["id"]))
    r = json.loads(TaskList(scope_id=scope["id"], brief=True))
    task = [x for x in r["tasks"] if x.get("title") == "TL brief no deps"][0]
    assert task.get("requires") == [], f"no-dep task should have empty requires, got {task.get('requires')}"

@test("TaskList: returns tasks ordered by priority")
def _():
    scope = json.loads(ScopeCreate("tl-order-scope", kind="project"))
    json.loads(TaskCreate("TL low", priority="low", scope_id=scope["id"]))
    json.loads(TaskCreate("TL critical", priority="critical", scope_id=scope["id"]))
    json.loads(TaskCreate("TL high", priority="high", scope_id=scope["id"]))
    r = json.loads(TaskList(scope_id=scope["id"]))
    titles = [t.get("properties", {}).get("memory:priority") or t.get("priority") for t in r["tasks"]]
    # critical < high < low
    assert titles.index("critical") < titles.index("high"), f"critical should come before high: {titles}"
    assert titles.index("high") < titles.index("low"), f"high should come before low: {titles}"

@test("TaskList: combined scope_id + status filter")
def _():
    scope = json.loads(ScopeCreate("tl-combo-scope", kind="project"))
    t1 = json.loads(TaskCreate("TL combo active", scope_id=scope["id"]))
    t2 = json.loads(TaskCreate("TL combo done", scope_id=scope["id"]))
    Submit(task_id=t1["id"])
    json.loads(Claim(task_id=t1["id"]))
    Submit(task_id=t2["id"])
    json.loads(Claim(task_id=t2["id"]))
    json.loads(TaskUpdate(t2["id"], status="done"))
    r = json.loads(TaskList(scope_id=scope["id"], status="active"))
    titles = {t.get("properties", {}).get("dcterms:title", t.get("title")) for t in r["tasks"]}
    assert "TL combo active" in titles
    assert "TL combo done" not in titles

# ── Phase Template Pattern ──────────────────────────────────────────────

PHASES = ["DEFINE", "CHARACTERIZE", "DESIGN", "SPECIFY",
          "DECOMPOSE", "RED", "GREEN", "INTEGRATE"]

@test("Phase template: creates 8 chained phase tasks under root")
def _():
    scope = json.loads(ScopeCreate("phase-tmpl-project", kind="project"))
    root = json.loads(TaskCreate("Workflow: phase-tmpl-project", scope_id=scope["id"]))
    prev_id = None
    phase_ids = []
    for phase in PHASES:
        deps = [prev_id] if prev_id else None
        t = json.loads(TaskCreate(f"Phase: {phase}", scope_id=scope["id"],
                                  parent_task=root["id"], depends_on=deps))
        assert "error" not in t, f"Failed to create {phase}: {t}"
        phase_ids.append(t["id"])
        prev_id = t["id"]
    # Verify root has 8 children
    r = json.loads(TaskGet(root["id"]))
    assert "children" in r, f"root should have children, got {list(r.keys())}"
    assert len(r["children"]) == 8, f"expected 8 children, got {len(r['children'])}"

@test("Phase template: brief list shows requires chain")
def _():
    scope = json.loads(ScopeCreate("phase-brief-project", kind="project"))
    root = json.loads(TaskCreate("Workflow: phase-brief-project", scope_id=scope["id"]))
    prev_id = None
    phase_ids = []
    for phase in PHASES:
        deps = [prev_id] if prev_id else None
        t = json.loads(TaskCreate(f"Phase: {phase}", scope_id=scope["id"],
                                  parent_task=root["id"], depends_on=deps))
        phase_ids.append(t["id"])
        prev_id = t["id"]
    r = json.loads(TaskList(scope_id=scope["id"], brief=True))
    tasks_by_id = {t["id"]: t for t in r["tasks"]}
    # DEFINE (first) should have empty requires
    define_task = tasks_by_id[phase_ids[0]]
    assert define_task.get("requires") == [], f"DEFINE should have no deps, got {define_task.get('requires')}"
    # Each subsequent phase should require the previous
    for i in range(1, len(PHASES)):
        task = tasks_by_id[phase_ids[i]]
        req_ids = [req["id"] if isinstance(req, dict) else req for req in task.get("requires", [])]
        assert phase_ids[i-1] in req_ids, f"{PHASES[i]} should require {PHASES[i-1]}, got {req_ids}"

@test("Phase template: only DEFINE is ready-to-execute")
def _():
    scope = json.loads(ScopeCreate("phase-ready-project", kind="project"))
    root = json.loads(TaskCreate("Workflow: phase-ready-project", scope_id=scope["id"]))
    prev_id = None
    phase_ids = []
    for phase in PHASES:
        deps = [prev_id] if prev_id else None
        t = json.loads(TaskCreate(f"Phase: {phase}", scope_id=scope["id"],
                                  parent_task=root["id"], depends_on=deps))
        phase_ids.append(t["id"])
        prev_id = t["id"]
    # Query for ready tasks with no unsatisfied deps
    # Use OPTIONAL MATCH + collect() pattern (Neptune Analytics doesn't support NOT EXISTS subquery)
    # A dep is satisfied if its status is done OR superseded
    rows = _raw_query(
        f"MATCH (t:`{MEMORY}Task`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $scope}}) "
        f"OPTIONAL MATCH (t)-[:`{DCTERMS_REQUIRES}`]->(dep:`{MEMORY}Task`) "
        f"WHERE NOT (dep)-[:`{MEMORY_STATUS}`]->({{id: $done}}) "
        f"  AND NOT (dep)-[:`{MEMORY_STATUS}`]->({{id: $superseded}}) "
        f"WITH t, collect(dep) AS unsatisfied "
        f"WHERE size(unsatisfied) = 0 "
        f"RETURN t.id AS tid",
        {"scope": scope["id"], "done": STATUS_DONE, "superseded": STATUS_SUPERSEDED})
    ready_ids = {r["tid"] for r in rows}
    # Only DEFINE and the root workflow task should be ready
    assert phase_ids[0] in ready_ids, f"DEFINE should be ready, ready={ready_ids}"
    for i in range(1, len(PHASES)):
        assert phase_ids[i] not in ready_ids, f"{PHASES[i]} should NOT be ready, ready={ready_ids}"

@test("Phase template: marking DEFINE done unlocks CHARACTERIZE")
def _():
    scope = json.loads(ScopeCreate("phase-unlock-project", kind="project"))
    root = json.loads(TaskCreate("Workflow: phase-unlock-project", scope_id=scope["id"]))
    prev_id = None
    phase_ids = []
    for phase in PHASES:
        deps = [prev_id] if prev_id else None
        t = json.loads(TaskCreate(f"Phase: {phase}", scope_id=scope["id"],
                                  parent_task=root["id"], depends_on=deps))
        phase_ids.append(t["id"])
        prev_id = t["id"]
    # Mark DEFINE as done
    Submit(task_id=phase_ids[0])
    Claim(task_id=phase_ids[0])
    json.loads(TaskUpdate(phase_ids[0], status="done"))
    # Query ready-to-execute tasks (same pattern as previous test)
    rows = _raw_query(
        f"MATCH (t:`{MEMORY}Task`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $scope}}) "
        f"OPTIONAL MATCH (t)-[:`{DCTERMS_REQUIRES}`]->(dep:`{MEMORY}Task`) "
        f"WHERE NOT (dep)-[:`{MEMORY_STATUS}`]->({{id: $done}}) "
        f"  AND NOT (dep)-[:`{MEMORY_STATUS}`]->({{id: $superseded}}) "
        f"WITH t, collect(dep) AS unsatisfied "
        f"WHERE size(unsatisfied) = 0 "
        f"RETURN t.id AS tid",
        {"scope": scope["id"], "done": STATUS_DONE, "superseded": STATUS_SUPERSEDED})
    ready_ids = {r["tid"] for r in rows}
    # CHARACTERIZE should now be ready (its only dep DEFINE is done)
    assert phase_ids[1] in ready_ids, f"CHARACTERIZE should be ready after DEFINE done, ready={ready_ids}"
    # DESIGN should still NOT be ready (CHARACTERIZE not done)
    assert phase_ids[2] not in ready_ids, f"DESIGN should NOT be ready, ready={ready_ids}"

# ── ResourceGet ─────────────────────────────────────────────────────────

@test("ResourceGet: returns metadata for bookmark resource")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/design.pdf",
                                  title="RG Design Doc",
                                  summary="Architecture overview",
                                  format="application/pdf",
                                  tags=["architecture"]))
    result = json.loads(ResourceGet(resource_id=r["id"]))
    assert result["title"] == "RG Design Doc"
    assert result["source"] == "https://example.com/design.pdf"
    assert result.get("format") == "application/pdf"
    assert result.get("description") == "Architecture overview"
    assert "created" in result
    assert "architecture" in result.get("tags", [])

@test("ResourceGet: accepts short ID (R-xxx)")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/short.md", title="RG Short"))
    short_id = r["id"].rsplit("/", 1)[-1]  # R-00008010
    result = json.loads(ResourceGet(resource_id=short_id))
    assert result["title"] == "RG Short"
    assert result["id"] == r["id"]

@test("ResourceGet: accepts path form (resource/R-xxx)")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/path.md", title="RG Path"))
    path_form = "/".join(r["id"].rsplit("/", 2)[-2:])  # resource/R-xxx
    result = json.loads(ResourceGet(resource_id=path_form))
    assert result["title"] == "RG Path"
    assert result["id"] == r["id"]

@test("ResourceGet: nonexistent resource returns error")
def _():
    result = json.loads(ResourceGet(resource_id="R-00000000"))
    assert "error" in result

@test("ResourceGet: returns status")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/active.md", title="RG Active"))
    result = json.loads(ResourceGet(resource_id=r["id"]))
    assert result.get("status") == "active"

@test("ResourceGet: returns scope when scoped")
def _():
    scope = json.loads(ScopeCreate("rg-scope-test", kind="project"))
    r = json.loads(ResourceCreate(source="https://example.com/scoped.md",
                                  title="RG Scoped", scope_id=scope["id"]))
    result = json.loads(ResourceGet(resource_id=r["id"]))
    assert result.get("scope") == scope["id"]

@test("ResourceGet: include_content=False does not return content")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/nocontent.md", title="RG NoContent"))
    result = json.loads(ResourceGet(resource_id=r["id"], include_content=False))
    assert "content" not in result

@test("ResourceGet: include_content=True skips non-S3 sources")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/external.pdf", title="RG External"))
    result = json.loads(ResourceGet(resource_id=r["id"], include_content=True))
    assert "content" not in result
    assert result["source"] == "https://example.com/external.pdf"

# ── Summary ────────────────────────────────────────────────────────────

p, f = _counts["pass"], _counts["fail"]
print(f"\n{'='*40}")
print()
w = len(f"Unit tests: {p} passed, {f} failed") + 4
print("┌" + "─" * w + "┐")
print(f"│  Unit tests: {p} passed, {f} failed  │")
print("└" + "─" * w + "┘")
if f:
    sys.exit(1)
