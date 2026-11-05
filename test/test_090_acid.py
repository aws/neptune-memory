#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ACID transaction tests for Neptune Analytics openCypher.

Documents and regression-guards the Cypher chaining patterns used by
CypherBatch.  Each test verifies a specific atomicity guarantee that
the batch accumulator depends on.
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

def _test_scope():
    return json.loads(ScopeCreate('test-scope-acid', kind='project'))['id']

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _acid_clear():
    """Remove all acid-test nodes."""
    _raw_query("MATCH (n) WHERE n.id STARTS WITH 'acid-test-' DETACH DELETE n")

def _acid_setup(*nodes):
    """Create simple test nodes by id."""
    for nid in nodes:
        _raw_query("CREATE (n {id: $id})", {"id": nid})

# ---------------------------------------------------------------------------
# CypherBatch unit tests (in-memory, no graph needed)
# ---------------------------------------------------------------------------

@test("CypherBatch: empty batch returns empty list", preamble=False)
def _():
    from neptune_memory.graph import CypherBatch
    b = CypherBatch()
    assert len(b) == 0
    assert b.build() == ("", {})

@test("CypherBatch: single statement passes through", preamble=False)
def _():
    from neptune_memory.graph import CypherBatch
    b = CypherBatch()
    b.add("CREATE (n {id: $nid})", {"nid": "test-1"})
    cypher, params = b.build()
    assert "$nid_0" in cypher, f"Param should be namespaced: {cypher}"
    assert "nid_0" in params, f"Params should be namespaced: {params}"
    assert params["nid_0"] == "test-1"

@test("CypherBatch: two statements joined with WITH 1 AS _", preamble=False)
def _():
    from neptune_memory.graph import CypherBatch
    b = CypherBatch()
    b.add("CREATE (a {id: $nid})", {"nid": "a"})
    b.add("CREATE (b {id: $nid})", {"nid": "b"})
    cypher, params = b.build()
    assert "WITH 1 AS _" in cypher, f"Should chain with WITH: {cypher}"
    assert params["nid_0"] == "a"
    assert params["nid_1"] == "b"
    assert "$nid_0" in cypher and "$nid_1" in cypher

@test("CypherBatch: parameter namespacing avoids substring collision", preamble=False)
def _():
    """$s must not corrupt $src when both exist."""
    from neptune_memory.graph import CypherBatch
    b = CypherBatch()
    b.add("MATCH (a {id: $s}), (b {id: $src}) RETURN a, b", {"s": "short", "src": "source"})
    cypher, params = b.build()
    assert "$s_0" in cypher, f"$s should be namespaced: {cypher}"
    assert "$src_0" in cypher, f"$src should be namespaced: {cypher}"
    # Verify $src_0 is intact (not corrupted to $s_0rc_0)
    assert "$s_0rc" not in cypher, f"Substring collision detected: {cypher}"
    assert params["s_0"] == "short"
    assert params["src_0"] == "source"

@test("CypherBatch: no-param statements work", preamble=False)
def _():
    from neptune_memory.graph import CypherBatch
    b = CypherBatch()
    b.add("MATCH (n) RETURN count(n)")
    b.add("MATCH (m) RETURN count(m)")
    cypher, params = b.build()
    assert "WITH 1 AS _" in cypher
    assert params == {}

@test("CypherBatch: execute runs against graph", preamble=False)
def _():
    _acid_clear()
    from neptune_memory.graph import CypherBatch
    b = CypherBatch()
    b.add("CREATE (a {id: $nid})", {"nid": "acid-test-batch-a"})
    b.add("CREATE (b {id: $nid})", {"nid": "acid-test-batch-b"})
    b.execute()
    rows = _raw_query("MATCH (n) WHERE n.id STARTS WITH 'acid-test-batch-' RETURN n.id AS id ORDER BY n.id")
    assert len(rows) == 2, f"Expected 2 nodes: {rows}"
    assert rows[0]["id"] == "acid-test-batch-a"
    assert rows[1]["id"] == "acid-test-batch-b"
    _acid_clear()

# ---------------------------------------------------------------------------
# WITH 1 AS _ chaining
# ---------------------------------------------------------------------------

@test("ACID: WITH 1 AS _ chains independent MATCH/SET blocks", preamble=False)
def _():
    _acid_clear()
    _acid_setup("acid-test-a", "acid-test-b")
    _raw_query(
        "MATCH (a {id: $a}) SET a.flag = 'yes' "
        "WITH 1 AS _ "
        "MATCH (b {id: $b}) SET b.flag = 'yes' "
        "RETURN 'ok' AS result",
        {"a": "acid-test-a", "b": "acid-test-b"})
    rows = _raw_query(
        "MATCH (n) WHERE n.id IN ['acid-test-a','acid-test-b'] "
        "RETURN n.id AS id, n.flag AS flag ORDER BY n.id")
    assert len(rows) == 2, f"Expected 2 nodes, got {len(rows)}"
    assert rows[0]["flag"] == "yes" and rows[1]["flag"] == "yes", f"Both flags should be 'yes': {rows}"
    _acid_clear()

@test("ACID: WITH * carries variables forward", preamble=False)
def _():
    _acid_clear()
    _acid_setup("acid-test-a", "acid-test-b")
    _raw_query(
        "MATCH (a {id: $a}) SET a.flag = 'yes' "
        "WITH * "
        "MATCH (b {id: $b}) SET b.flag = 'yes' "
        "RETURN a.id AS aid",
        {"a": "acid-test-a", "b": "acid-test-b"})
    rows = _raw_query(
        "MATCH (n) WHERE n.id IN ['acid-test-a','acid-test-b'] "
        "RETURN n.flag AS flag")
    assert all(r["flag"] == "yes" for r in rows), f"Both flags should be 'yes': {rows}"
    _acid_clear()

# ---------------------------------------------------------------------------
# Compound CREATE + edges (single query)
# ---------------------------------------------------------------------------

@test("ACID: compound CREATE node + CREATE edges is atomic", preamble=False)
def _():
    _acid_clear()
    _acid_setup("acid-test-a", "acid-test-b")
    r = _raw_query(
        "MATCH (a {id: $a}), (b {id: $b}) "
        "CREATE (c {id: 'acid-test-c'}) "
        "CREATE (c)-[:LINKS]->(a) "
        "CREATE (c)-[:LINKS]->(b) "
        "RETURN c.id AS id",
        {"a": "acid-test-a", "b": "acid-test-b"})
    assert len(r) == 1 and r[0]["id"] == "acid-test-c"
    edges = _raw_query("MATCH ({id: 'acid-test-c'})-[:LINKS]->(t) RETURN t.id AS tid ORDER BY t.id")
    assert [e["tid"] for e in edges] == ["acid-test-a", "acid-test-b"], f"Expected 2 edges: {edges}"
    _acid_clear()

# ---------------------------------------------------------------------------
# MATCH miss = no writes (atomic existence check)
# ---------------------------------------------------------------------------

@test("ACID: MATCH miss prevents all writes in query", preamble=False)
def _():
    _acid_clear()
    _acid_setup("acid-test-a")
    r = _raw_query(
        "MATCH (a {id: $a}), (x {id: $x}) "
        "CREATE (d {id: 'acid-test-d'}) "
        "CREATE (d)-[:LINKS]->(a) "
        "RETURN d.id AS id",
        {"a": "acid-test-a", "x": "NONEXISTENT"})
    assert r == [], f"Should return empty when MATCH misses: {r}"
    check = _raw_query("MATCH (d {id: 'acid-test-d'}) RETURN d.id AS id")
    assert check == [], f"Node should NOT exist when MATCH missed: {check}"
    _acid_clear()

# ---------------------------------------------------------------------------
# Atomic DELETE + CREATE (status swap pattern)
# ---------------------------------------------------------------------------

@test("ACID: DELETE + CREATE in same query swaps atomically", preamble=False)
def _():
    _acid_clear()
    _acid_setup("acid-test-entity", "acid-test-status-old", "acid-test-status-new")
    _raw_query(
        "MATCH (e {id: $e}), (s {id: $s}) CREATE (e)-[:STATUS]->(s)",
        {"e": "acid-test-entity", "s": "acid-test-status-old"})
    # Atomic swap
    _raw_query(
        "MATCH (e {id: $e})-[r:STATUS]->() DELETE r "
        "WITH e "
        "MATCH (s {id: $s}) CREATE (e)-[:STATUS]->(s) "
        "RETURN 'ok' AS result",
        {"e": "acid-test-entity", "s": "acid-test-status-new"})
    edges = _raw_query("MATCH ({id: 'acid-test-entity'})-[:STATUS]->(s) RETURN s.id AS sid")
    assert len(edges) == 1, f"Should have exactly 1 status edge: {edges}"
    assert edges[0]["sid"] == "acid-test-status-new", f"Should point to new status: {edges}"
    _acid_clear()

# ---------------------------------------------------------------------------
# MERGE + DELETE + CREATE (full _set_status pattern)
# ---------------------------------------------------------------------------

@test("ACID: MERGE + DELETE + CREATE in one query (set_status pattern)", preamble=False)
def _():
    _acid_clear()
    _acid_setup("acid-test-entity")
    # Create initial status edge
    _raw_query(
        "MATCH (e {id: $e}) "
        "CREATE (s {id: 'acid-test-status-1'}) "
        "CREATE (e)-[:STATUS]->(s)",
        {"e": "acid-test-entity"})
    # Atomic: MERGE new concept + DELETE old edge + CREATE new edge
    _raw_query(
        "MERGE (concept {id: $cid}) ON CREATE SET concept.label = $lbl "
        "WITH concept "
        "MATCH (e {id: $e})-[old:STATUS]->() DELETE old "
        "WITH e, concept "
        "CREATE (e)-[:STATUS]->(concept) "
        "RETURN concept.id AS cid",
        {"cid": "acid-test-status-2", "lbl": "active", "e": "acid-test-entity"})
    edges = _raw_query("MATCH ({id: 'acid-test-entity'})-[:STATUS]->(s) RETURN s.id AS sid")
    assert len(edges) == 1, f"Should have exactly 1 status edge: {edges}"
    assert edges[0]["sid"] == "acid-test-status-2", f"Should point to new concept: {edges}"
    _acid_clear()

# ---------------------------------------------------------------------------
# Cross-chain visibility (nodes created earlier visible to later MATCH)
# ---------------------------------------------------------------------------

@test("ACID: nodes created in earlier chain visible to later MATCH via WITH 1 AS _", preamble=False)
def _():
    _acid_clear()
    r = _raw_query(
        "CREATE (x {id: 'acid-test-x'}) "
        "WITH 1 AS _ "
        "CREATE (y {id: 'acid-test-y'}) "
        "WITH 1 AS _ "
        "MATCH (x2 {id: 'acid-test-x'}), (y2 {id: 'acid-test-y'}) "
        "CREATE (x2)-[:KNOWS]->(y2) "
        "RETURN x2.id AS xid, y2.id AS yid")
    assert len(r) == 1, f"Should return 1 row: {r}"
    assert r[0]["xid"] == "acid-test-x" and r[0]["yid"] == "acid-test-y"
    edges = _raw_query("MATCH ({id: 'acid-test-x'})-[:KNOWS]->({id: 'acid-test-y'}) RETURN count(*) AS c")
    assert edges[0]["c"] == 1, f"Edge should exist: {edges}"
    _acid_clear()

# ---------------------------------------------------------------------------
# Parameter namespacing (CypherBatch correctness)
# ---------------------------------------------------------------------------

@test("ACID: namespaced parameters don't collide across fragments", preamble=False)
def _():
    """Simulates what CypherBatch does: two fragments both using $src/$tgt,
    namespaced to $src_0/$tgt_0 and $src_1/$tgt_1."""
    _acid_clear()
    _acid_setup("acid-test-a", "acid-test-b", "acid-test-c", "acid-test-d")
    # Two independent edge creations with namespaced params
    r = _raw_query(
        "MATCH (a {id: $src_0}), (b {id: $tgt_0}) CREATE (a)-[:LINK]->(b) "
        "WITH 1 AS _ "
        "MATCH (c {id: $src_1}), (d {id: $tgt_1}) CREATE (c)-[:LINK]->(d) ",
        {"src_0": "acid-test-a", "tgt_0": "acid-test-b",
         "src_1": "acid-test-c", "tgt_1": "acid-test-d"})
    e1 = _raw_query("MATCH ({id: 'acid-test-a'})-[:LINK]->({id: 'acid-test-b'}) RETURN count(*) AS c")
    e2 = _raw_query("MATCH ({id: 'acid-test-c'})-[:LINK]->({id: 'acid-test-d'}) RETURN count(*) AS c")
    assert e1[0]["c"] == 1, f"First edge should exist: {e1}"
    assert e2[0]["c"] == 1, f"Second edge should exist: {e2}"
    _acid_clear()

# ---------------------------------------------------------------------------
# Full IRI labels and edge types in compound queries
# ---------------------------------------------------------------------------

@test("ACID: full IRI labels and edge types work in compound queries", preamble=False)
def _():
    _acid_clear()
    r = _raw_query(
        f"CREATE (n:`{MEMORY}Episode` {{id: 'acid-test-ep'}}) "
        f"WITH 1 AS _ "
        f"CREATE (m:`{MEMORY}Session` {{id: 'acid-test-sess'}}) "
        f"WITH 1 AS _ "
        f"MATCH (e {{id: 'acid-test-ep'}}), (s {{id: 'acid-test-sess'}}) "
        f"CREATE (e)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"RETURN e.id AS eid, s.id AS sid")
    assert len(r) == 1
    assert r[0]["eid"] == "acid-test-ep"
    edge = _raw_query(
        f"MATCH ({{id: 'acid-test-ep'}})-[:`{DCTERMS_IS_PART_OF}`]->({{id: 'acid-test-sess'}}) "
        f"RETURN count(*) AS c")
    assert edge[0]["c"] == 1, f"Edge with full IRI type should exist: {edge}"
    _acid_clear()

# ---------------------------------------------------------------------------
# Parameterized edge properties (replacing string interpolation)
# ---------------------------------------------------------------------------

@test("ACID: edge properties via parameters not string interpolation", preamble=False)
def _():
    """Validates that edge properties can be set via parameterized ON CREATE SET,
    replacing the current fragile string interpolation in _store_edge."""
    _acid_clear()
    _acid_setup("acid-test-a", "acid-test-b")
    _raw_query(
        "MATCH (a {id: $src}), (b {id: $tgt}) "
        "MERGE (a)-[r:EDGE]->(b) ON CREATE SET r.created = datetime($ts) "
        "RETURN r.created AS ts",
        {"src": "acid-test-a", "tgt": "acid-test-b", "ts": "2026-04-06T19:00:00Z"})
    edges = _raw_query(
        "MATCH ({id: 'acid-test-a'})-[r:EDGE]->({id: 'acid-test-b'}) "
        "RETURN r.created AS ts")
    assert len(edges) == 1, f"Edge should exist: {edges}"
    assert "2026-04-06" in str(edges[0]["ts"]), f"Timestamp should be set: {edges}"
    _acid_clear()

# ---------------------------------------------------------------------------
# _set_status atomic swap (Phase 2)
# ---------------------------------------------------------------------------

@test("ACID: _set_status produces exactly one status edge", preamble=True)
def _():
    """After _set_status, entity should have exactly one memory:status edge."""
    r = json.loads(IBISCreateIssue(text="status test"))
    nid = r["id"]
    # Initial status is 'open'
    edges = _raw_query(
        f"MATCH (n {{id: $nid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"nid": nid})
    assert len(edges) == 1, f"Should have 1 status edge after create: {edges}"
    # Change status
    _set_status(nid, "resolved")
    edges = _raw_query(
        f"MATCH (n {{id: $nid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"nid": nid})
    assert len(edges) == 1, f"Should have exactly 1 status edge after update: {edges}"
    assert "status-resolved" in edges[0]["sid"], f"Should point to resolved: {edges}"

@test("ACID: _set_status is atomic (single query)", preamble=True)
def _():
    """_set_status should execute as a single Cypher query, not 3 separate ones."""
    from neptune_memory.graph import _echo_ops
    r = json.loads(IBISCreateIssue(text="atomic status test"))
    nid = r["id"]
    _echo_ops.clear()
    _set_status(nid, "resolved")
    # Count queries that touched status — should be exactly 1
    status_queries = [q for q in _echo_ops if "status" in q.lower() or "STATUS" in q]
    assert len(status_queries) == 1, (
        f"_set_status should be 1 atomic query, got {len(status_queries)}: {status_queries}")

# ---------------------------------------------------------------------------
# ProcedureUpdate atomic version swap (Phase 3)
# ---------------------------------------------------------------------------

@test("ACID: ProcedureUpdate version swap is atomic", preamble=True)
def _():
    """The version swap (remove old latest-version, create new version node,
    link predecessor, set new latest-version) must be a single write query."""
    r = json.loads(ProcedureCreate(title="atomic proc", body="v1 body", tags=["test"]))
    pid = r["id"]
    r2 = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v2 body", echo=True))
    # Echo is in the response — count WRITE queries that touch latest-version
    # and contain DELETE (the swap). The read query and ProcedureCreate's
    # initial latest-version edge are excluded.
    echo = r2.get("echo", [])
    swap_queries = [q for q in echo if "latest-version" in q and "DELETE" in q]
    assert len(swap_queries) == 1, (
        f"Version swap should be 1 atomic query with DELETE+CREATE, got {len(swap_queries)}: {swap_queries}")

@test("ACID: ProcedureUpdate preserves version chain integrity", preamble=True)
def _():
    """After two updates, version chain should be v1 ← v2 ← v3 with
    exactly one latest-version edge pointing to v3."""
    r = json.loads(ProcedureCreate(title="chain test", body="v1"))
    pid = r["id"]
    r2 = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v2"))
    r3 = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v3"))
    # Exactly one latest-version edge
    latest = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) RETURN v.id AS vid",
        {"pid": pid})
    assert len(latest) == 1, f"Should have exactly 1 latest-version: {latest}"
    assert latest[0]["vid"] == r3["version_id"], f"Should point to v3: {latest}"
    # v3 → v2 predecessor
    pred = _raw_query(
        f"MATCH (v {{id: $vid}})-[:`{IANA_PRED_VER}`]->(p) RETURN p.id AS pid",
        {"vid": r3["version_id"]})
    assert len(pred) == 1 and pred[0]["pid"] == r2["version_id"], f"v3 should chain to v2: {pred}"

# ---------------------------------------------------------------------------
# _store_jsonld atomic (Phase 4)
# ---------------------------------------------------------------------------

@test("ACID: _store_jsonld node+provenance+edges in single query", preamble=True)
def _():
    """_store_jsonld should create node, provenance edge, and ref prop edges
    in a single Cypher query (excluding the pre-flight interaction and
    duplicate-ID check)."""
    # Create an issue to use as a ref prop target
    issue = json.loads(IBISCreateIssue(text="ref target"))
    # Create a position that references the issue (ref prop: ibis:responds-to)
    r = json.loads(IBISAddPosition(text="test pos", addresses=issue["id"], echo=True))
    echo = r.get("echo", [])
    # The _store_jsonld write should be ONE query containing both CREATE node
    # and the responds-to edge. Filter to queries that CREATE a Position node.
    pos_writes = [q for q in echo if "Position" in q and "CREATE" in q]
    assert len(pos_writes) == 1, (
        f"_store_jsonld should be 1 atomic query for node+edges, got {len(pos_writes)}: {pos_writes}")
    # Verify the provenance edge is in the same query
    assert "wasGeneratedBy" in pos_writes[0] or PROV_GENERATED_BY in pos_writes[0], (
        f"Provenance edge should be in same query: {pos_writes[0][:200]}")

@test("ACID: _store_jsonld with @reverse in single query", preamble=True)
def _():
    """@reverse edges should also be in the same atomic query."""
    # A valid reverse edge: the existing Position responds-to the new Issue.
    # (The old doc made an Issue respond-to a Position, which the rooms
    # reference-target domain/range checks now correctly reject.)
    seed = json.loads(IBISCreateIssue(text="reverse seed"))
    pos = json.loads(IBISAddPosition(addresses=seed["id"], text="reverse pos"))
    doc_json = json.dumps({
        "@type": "ibis:Issue",
        "description": "test reverse",
        "@reverse": {"ibis:responds-to": pos["id"]}
    })
    r = json.loads(CreateEntity(jsonld=doc_json, echo=True))
    assert "error" not in r, r
    echo = r.get("echo", [])
    # Count write queries that create the Issue. Since the room-create fix the
    # Interaction CREATE is inside the same atomic batch, so filtering on
    # "Interaction" would drop the one query we are counting.
    writes = [q for q in echo if "CREATE" in q and "ibis#Issue" in q]
    assert len(writes) == 1, (
        f"_store_jsonld with @reverse should be 1 write query, got {len(writes)}: {writes}")

# ---------------------------------------------------------------------------
# TaskUpdate atomic assignee swap (Phase 5)
# ---------------------------------------------------------------------------

@test("ACID: TaskUpdate assignee swap is atomic", preamble=True)
def _():
    """Reassigning a task should delete old + create new assigned_to atomically."""
    alice = json.loads(ActorCreate(name="Alice", kind="person", login="alice"))
    bob = json.loads(ActorCreate(name="Bob", kind="person", login="bob"))
    t = json.loads(TaskCreate(title="swap test", priority="high", assigned_to=alice["id"], scope_id=_test_scope()))
    tid = t["id"]
    TaskUpdate(task_id=tid, assigned_to=bob["id"])
    # Verify exactly one assigned_to edge exists (atomic swap, not accumulation)
    edges = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{MEMORY_ASSIGNED_TO}`]->(a) RETURN a.id AS aid",
        {"tid": tid})
    assert len(edges) == 1, f"Should have exactly 1 assignee: {edges}"
    assert edges[0]["aid"] == bob["id"], f"Assignee should be bob, got {edges[0]['aid']}"

# ---------------------------------------------------------------------------
# _resolve_tags atomic replace (Phase 5)
# ---------------------------------------------------------------------------

@test("ACID: _resolve_tags replace is atomic", preamble=True)
def _():
    """Tag replacement should delete old + create new subject edges atomically."""
    r = json.loads(ProcedureCreate(title="tag test", body="body", tags=["old-tag"]))
    pid = r["id"]
    r2 = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), tags=["new-tag-a", "new-tag-b"], echo=True))
    echo = r2.get("echo", [])
    # The tag replace should have a single query that DELETEs old subject edges
    # and the new subject edge CREATEs should not have a gap where entity has no tags
    subject_deletes = [q for q in echo if "subject" in q and "DELETE" in q]
    subject_creates = [q for q in echo if "subject" in q and ("CREATE" in q or "MERGE" in q)]
    # Delete and first create should be in the same query (atomic)
    if subject_deletes:
        assert any("CREATE" in q or "MERGE" in q for q in subject_deletes), (
            f"Tag delete should be in same query as create. Deletes: {subject_deletes}, Creates: {subject_creates}")
    # Verify old tag is gone and new tags exist
    edges = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{DCTERMS_SUBJECT}`]->(c) RETURN c.`{SKOS_PREF_LABEL}` AS label",
        {"pid": pid})
    labels = sorted([e["label"] for e in edges])
    assert labels == ["new-tag-a", "new-tag-b"], f"Should have only new tags: {labels}"

# ---------------------------------------------------------------------------
# IBISResolveIssue atomic position status (Phase 5b — H9)
# ---------------------------------------------------------------------------

@test("ACID: IBISResolveIssue sets all position statuses atomically", preamble=True)
def _():
    """When resolving an issue with an adopted position, all position status
    changes (adopted + rejected) must happen in a single CypherBatch, not N
    separate _set_status calls. Verified by checking all positions have correct
    status after resolve — a partial batch failure would leave some in 'exploring'."""
    issue = json.loads(IBISCreateIssue(text="resolve test"))
    iid = issue["id"]
    p1 = json.loads(IBISAddPosition(addresses=iid, text="option A"))
    p2 = json.loads(IBISAddPosition(addresses=iid, text="option B"))
    p3 = json.loads(IBISAddPosition(addresses=iid, text="option C"))
    r = json.loads(IBISResolveIssue(issue_id=iid, adopted_position=p1["id"]))
    assert r["adopted"] == p1["id"]
    assert set(r["rejected"]) == {p2["id"], p3["id"]}
    # Verify all positions have correct status (atomic batch, not N separate calls)
    for pid, expected in [(p1["id"], "adopted"), (p2["id"], "rejected"), (p3["id"], "rejected")]:
        rows = _raw_query(f"MATCH (p {{id: $pid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{RDFS_LABEL}` AS lbl", {"pid": pid})
        assert rows and rows[0]["lbl"] == expected, f"Position {pid} should be {expected}, got {rows}"

# ---------------------------------------------------------------------------
# _store_edge atomic validate+create (Phase 5b — H12)
# ---------------------------------------------------------------------------

@test("ACID: _store_edge validation and creation in same query", preamble=True)
def _():
    """_store_edge with validate=True should check both nodes' existence in one
    query (not separate src + tgt checks), then create the edge."""
    issue = json.loads(IBISCreateIssue(text="edge test"))
    iid = issue["id"]
    pos = json.loads(IBISAddPosition(addresses=iid, text="edge pos"))
    pid = pos["id"]
    # Clear echo, then do a validated _store_edge
    from neptune_memory.graph import _store_edge, _echo_ops
    _echo_ops.clear()
    _store_edge(pid, DCTERMS_SUBJECT, iid, validate=True, merge=True)
    echo = list(_echo_ops)
    # Should be 2 queries max (1 validate-both + 1 MERGE), not 3 (validate src + validate tgt + MERGE)
    assert len(echo) <= 2, (
        f"_store_edge(validate=True) should be ≤2 queries, got {len(echo)}: {echo}")

# ---------------------------------------------------------------------------
# edge_props parameterization
# ---------------------------------------------------------------------------

@test("ACID: ScopeAddMember edge timestamp is parameterized", preamble=True)
def _():
    """ScopeAddMember edge should have a dcterms:created timestamp property."""
    scope = json.loads(ScopeCreate(name="edge-props-test", kind="project"))
    sid = scope["id"]
    issue = json.loads(IBISCreateIssue(text="edge props test"))
    iid = issue["id"]
    ScopeAddMember(scope=sid, entity=iid)
    # Verify the isPartOf edge has a created timestamp
    rows = _raw_query(
        f"MATCH (e {{id: $eid}})-[r:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
        f"RETURN r.`{DCTERMS_CREATED}` AS ts",
        {"eid": iid, "sid": sid})
    assert rows and rows[0]["ts"], f"isPartOf edge should have created timestamp: {rows}"

# ---------------------------------------------------------------------------
# ProcedureUpdate version provenance (provenance audit fix)
# ---------------------------------------------------------------------------

@test("ACID: ProcedureVersion has prov:wasGeneratedBy edge", preamble=True)
def _():
    """New ProcedureVersion nodes must have provenance linking to an Interaction."""
    r = json.loads(ProcedureCreate(title="prov proc", body="v1 body"))
    pid = r["id"]
    r2 = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v2 body"))
    vid = r2["version_id"]
    rows = _raw_query(
        f"MATCH (v {{id: $vid}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"vid": vid})
    assert len(rows) == 1, f"ProcedureVersion should have wasGeneratedBy edge, got {len(rows)}"

# ---------------------------------------------------------------------------
# FocusGet duplicate prevention (H8)
# ---------------------------------------------------------------------------

@test("ACID: FocusGet uses deterministic ID and MERGE", preamble=True)
def _():
    """FocusGet for same (user, scope) must always produce exactly one Focus node,
    even when called multiple times."""
    scope = json.loads(ScopeCreate(name="h8-project", kind="project"))
    sid = scope["id"]
    json.loads(ActorCreate(name="Alice", kind="person", login="alice-h8"))
    f1 = json.loads(FocusGet(scope_id=sid, user="alice-h8"))
    f2 = json.loads(FocusGet(scope_id=sid, user="alice-h8"))
    assert f1["id"] == f2["id"], f"FocusGet should return same ID: {f1['id']} != {f2['id']}"
    # Verify only one focus node for this (user, scope)
    rows = _raw_query(
        f"MATCH (s {{id: $sid}})-[:`{SKOS_NARROWER}`]->(f:`{MEMORY_FOCUS}`)"
        f"-[:`{PROV_ATTRIBUTED_TO}`]->(p {{`{MEMORY_LOGIN}`: 'alice-h8'}}) "
        f"RETURN f.id AS fid",
        {"sid": sid})
    assert len(rows) == 1, f"Should have exactly 1 focus node, got {len(rows)}: {rows}"

@test("ACID: FocusGet deterministic ID is human-readable", preamble=True)
def _():
    """Focus ID should contain scope and person identifiers for debuggability."""
    scope = json.loads(ScopeCreate(name="h8-readable", kind="project"))
    sid = scope["id"]
    alice = json.loads(ActorCreate(name="Alice", kind="person", login="alice-h8r"))
    f = json.loads(FocusGet(scope_id=sid, user="alice-h8r"))
    fid = f["id"]
    # ID should contain /focus/ and the person's local ID
    assert "/focus/" in fid, f"Focus ID should contain /focus/: {fid}"
    person_local = alice["id"].rsplit("/", 1)[-1]
    assert person_local in fid, f"Focus ID should contain person local ID {person_local}: {fid}"
