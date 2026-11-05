#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Atomic CypherBatch commit tests — deferred API.

Tests the _store_jsonld_deferred, _create_task_deferred,
_store_edge_deferred, _set_status_deferred, _create_interaction_deferred,
and write_task_dag_atomic functions.
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.graph import (
    CypherBatch, _store_jsonld_deferred, _store_edge_deferred,
    _set_status_deferred, _create_interaction_deferred,
    _create_task_deferred, write_task_dag_atomic,
    _task_id, _iri, _id, _resolve_id, _query, _raw_query,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cleanup(ids):
    """Remove test nodes."""
    if ids:
        _raw_query("UNWIND $ids AS i MATCH (n {id: i}) DETACH DELETE n", {"ids": ids})


# ---------------------------------------------------------------------------
# Unit tests (no graph)
# ---------------------------------------------------------------------------

@test("Deferred: _set_status_deferred uses MERGE for concept (self-healing)", preamble=False)
def _():
    batch = CypherBatch()
    _set_status_deferred(batch, "some-node-id", "backlog")
    cypher, _ = batch.build()
    assert "MERGE" in cypher, "Should use MERGE for status concept"
    assert "ON CREATE SET" in cypher, "Should set label on first create"


@test("Deferred: _store_jsonld_deferred builds batch without executing", preamble=False)
def _():
    batch = CypherBatch()
    node_id = _task_id()
    iid = _iri("interaction", _id("int-"))
    doc = {"@type": "memory:Task", "title": "test", "priority": "medium"}
    result = _store_jsonld_deferred(doc, batch, node_id=node_id, interaction_id=iid)
    assert result["id"] == node_id
    # Exactly: CREATE node (1) + prov edge (1) + embed (1) = 3
    assert len(batch) == 3, f"Expected exactly 3 statements, got {len(batch)}"
    cypher, params = batch.build()
    assert "CREATE" in cypher
    assert node_id in params.values()


@test("Deferred: _store_edge_deferred adds MERGE statement", preamble=False)
def _():
    batch = CypherBatch()
    _store_edge_deferred(batch, "src-id", "http://example.org/edge", "tgt-id")
    assert len(batch) == 1, f"Expected exactly 1 statement, got {len(batch)}"
    cypher, params = batch.build()
    assert "MERGE" in cypher
    assert "src-id" in params.values()
    assert "tgt-id" in params.values()


@test("Deferred: _set_status_deferred adds MERGE+CREATE for status", preamble=False)
def _():
    batch = CypherBatch()
    _set_status_deferred(batch, "some-node-id", "backlog")
    assert len(batch) == 1, f"Expected exactly 1 statement, got {len(batch)}"
    cypher, params = batch.build()
    assert "MERGE" in cypher
    assert "CREATE" in cypher
    assert "ON CREATE SET" in cypher
    assert "backlog" in str(params.values()).lower() or "status-backlog" in str(params.values())


@test("Deferred: _create_task_deferred composes all sub-operations", preamble=False)
def _():
    batch = CypherBatch()
    node_id = _task_id()
    iid = _iri("interaction", _id("int-"))
    dep_id = _task_id()
    parent_id = _task_id()

    _create_task_deferred(
        batch, node_id=node_id, interaction_id=iid,
        title="Test task", description="A test",
        scope_id="scope/S-0000f002", priority="high",
        depends_on=[dep_id], parent_task=parent_id)

    # Exactly: CREATE node (1) + prov edge (1) + scope edge (1) + embed (1)
    #         + dep edge (1) + parent edge (1) + status (1) = 7
    assert len(batch) == 7, f"Expected exactly 7 statements, got {len(batch)}"


@test("Deferred: _store_jsonld_deferred validate=True rejects bad properties", preamble=False)
def _():
    from neptune_memory.graph import GraphError as GE
    batch = CypherBatch()
    node_id = _task_id()
    iid = _iri("interaction", _id("int-"))
    doc = {"@type": "memory:Task", "title": "test", "bogus_property": "bad"}
    try:
        _store_jsonld_deferred(doc, batch, node_id=node_id,
                               interaction_id=iid, validate=True)
        assert False, "Should have raised on invalid property"
    except GE as e:
        assert "Validation failed" in str(e)
    # Batch should be empty — nothing added
    assert len(batch) == 0, f"Batch should be empty after validation failure, got {len(batch)}"


# ---------------------------------------------------------------------------
# Integration tests (require graph)
# ---------------------------------------------------------------------------

@test("Atomic: write_task_dag_atomic creates 3-task DAG in one transaction")
def _():
    # Create a test scope
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    scope_id = _iri("scope", _gen_id("S-"))
    rq(f"CREATE (n:`{MEMORY}Scope`:`{MEMORY}Feature` {{id: $id, `{RDFS}label`: 'test-scope'}})",
       {"id": scope_id})

    tasks = [
        {"ref": "root", "title": "Root task", "priority": "high",
         "depends_on": []},
        {"ref": "child1", "title": "Child 1", "priority": "medium",
         "depends_on": ["root"], "parent": "root"},
        {"ref": "child2", "title": "Child 2", "priority": "medium",
         "depends_on": ["child1"], "parent": "root"},
    ]

    root_id, count = write_task_dag_atomic(tasks, scope_id)

    assert count == 3, f"Expected 3 tasks, got {count}"
    assert root_id is not None

    # Verify root has children (isPartOf edges pointing TO root)
    children = _raw_query(
        f"MATCH (c)-[:`{DCTERMS}isPartOf`]->(p {{id: $pid}}) "
        f"WHERE c.id CONTAINS '/task/' RETURN c.id AS id",
        {"pid": root_id})
    assert len(children) == 2, f"Expected 2 children, got {len(children)}"

    # child2 depends on child1 (not parent, so not filtered out)
    child1_id = None
    for c in children:
        # Find child1 by checking who has no requires edges
        deps_of_c = _raw_query(
            f"MATCH (n {{id: $id}})-[:`{DCTERMS}requires`]->(d) RETURN d.id AS did",
            {"id": c["id"]})
        if not deps_of_c:
            child1_id = c["id"]
    assert child1_id is not None, "Should find child1 (no deps)"

    # The other child should depend on child1
    child2_deps = _raw_query(
        f"MATCH (c)-[:`{DCTERMS}requires`]->(d {{id: $did}}) "
        f"WHERE c.id CONTAINS '/task/' AND c.id <> $did RETURN c.id AS id",
        {"did": child1_id})
    assert len(child2_deps) == 1, f"Expected child2 to depend on child1, got {len(child2_deps)}"

    # Verify status edges
    statuses = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{MEMORY}status`]->(s) RETURN s.id AS sid",
        {"id": root_id})
    assert len(statuses) == 1, f"Expected 1 status edge, got {len(statuses)}"
    assert "backlog" in statuses[0]["sid"]

    # Verify provenance — all share one interaction
    provs = _raw_query(
        f"MATCH (c)-[:`{DCTERMS}isPartOf`]->(p {{id: $pid}}) "
        f"WHERE c.id CONTAINS '/task/' "
        f"WITH c MATCH (c)-[:`{PROV}wasGeneratedBy`]->(i) RETURN i.id AS iid",
        {"pid": root_id})
    iids = set(r["iid"] for r in provs)
    assert len(iids) == 1, f"Expected shared interaction, got {len(iids)} distinct"

    # Cleanup
    all_ids = [root_id] + [r["id"] for r in children] + [scope_id]
    iid = list(iids)[0]
    _cleanup(all_ids + [iid])


@test("Atomic: collision retry regenerates IDs")
def _():
    # Create a test scope
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    scope_id = _iri("scope", _gen_id("S-"))
    rq(f"CREATE (n:`{MEMORY}Scope`:`{MEMORY}Feature` {{id: $id, `{RDFS}label`: 'collision-scope'}})",
       {"id": scope_id})

    # Pre-create a node whose ID we'll force into the first build attempt
    import neptune_memory.graph as g
    original_id = g._id
    collider = _task_id()
    _raw_query("CREATE (n {id: $id})", {"id": collider})

    root_id = None
    # Force ALL _id calls in first build to return the collider's local name,
    # then revert to real IDs for retry. This guarantees the task ID collides.
    attempt_count = [0]
    collider_local = collider.rsplit("/", 1)[-1]

    def patched_id(prefix):
        if attempt_count[0] == 0:
            # First attempt: return colliding local name for task IDs
            if prefix == "T-":
                return collider_local
        return original_id(prefix)

    # Patch the collision check to track attempts
    original_query = g._query
    def tracking_query(cypher, params=None, **kwargs):
        if "UNWIND" in cypher and "MATCH (n {id: i})" in cypher:
            # This is the collision check query
            result = original_query(cypher, params, **kwargs)
            if result:
                attempt_count[0] += 1  # Collision found, will retry
            return result
        return original_query(cypher, params, **kwargs)

    g._id = patched_id
    g._query = tracking_query
    try:
        tasks = [{"ref": "only", "title": "Collision test", "depends_on": []}]
        root_id, count = write_task_dag_atomic(tasks, scope_id)
        assert count == 1
        assert root_id != collider, "Should have retried with fresh ID"
        assert attempt_count[0] >= 1, "Should have detected at least one collision"
    finally:
        g._id = original_id
        g._query = original_query
        _raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": collider})
        if root_id:
            _raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": root_id})
        _raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": scope_id})


@test("Atomic: mid-batch failure rolls back all nodes (ACID)")
def _():
    """Inject a statement that references a nonexistent node type constraint,
    causing Neptune to reject the batch. Verify zero nodes were created."""
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq, GraphError as GE
    scope_id = _iri("scope", _gen_id("S-"))
    rq(f"CREATE (n:`{MEMORY}Scope`:`{MEMORY}Feature` {{id: $id, `{RDFS}label`: 'rollback-scope'}})",
       {"id": scope_id})

    # Build a batch manually with a poison statement
    batch = CypherBatch()
    task_id = _task_id()
    # Valid: create a task node
    batch.add(
        f"CREATE (n:`{MEMORY}Task` {{id: $nid, `{DCTERMS}title`: 'should-not-exist'}})",
        {"nid": task_id})
    # Poison: invalid Cypher that will cause Neptune to reject the entire request
    batch.add("INVALID CYPHER THAT DOES NOT PARSE !!!", {})

    try:
        batch.execute()
        assert False, "Should have raised an error"
    except Exception:
        pass  # Expected — Neptune rejects malformed Cypher

    # Verify the task node was NOT created (ACID rollback)
    rows = _raw_query("MATCH (n {id: $id}) RETURN n.id AS id", {"id": task_id})
    assert len(rows) == 0, f"ACID violation: node {task_id} exists after failed batch"

    # Cleanup
    _raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": scope_id})


@test("Atomic: embed_deferred stores vector in graph")
def _():
    """Verify that embed_deferred actually persists a vector."""
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    node_id = _iri("task", _gen_id("T-"))

    # Create a node with an embedding via deferred batch
    batch = CypherBatch()
    batch.add(f"CREATE (n:`{MEMORY}Task` {{id: $nid}})", {"nid": node_id})
    batch.embed_deferred(node_id, "test embedding content for vector verification")
    # embed_deferred uses WITH (not RETURN) — it cannot be the last statement.
    # Add a trailing SET to satisfy Neptune's "must end with update clause" rule.
    batch.add(f"MATCH (n {{id: $nid}}) SET n.`{DCTERMS}modified` = datetime()", {"nid": node_id})
    batch.execute()

    # Verify vector exists via neptune.algo.vectors.get
    rows = _raw_query(
        "MATCH (n {id: $id}) "
        "CALL neptune.algo.vectors.get(n) YIELD embedding "
        "RETURN size(embedding) AS dim",
        {"id": node_id})
    assert len(rows) == 1, f"Expected vector on node, got {len(rows)} rows"
    assert rows[0]["dim"] == 1024, f"Expected 1024-dim vector, got {rows[0]['dim']}"

    # Cleanup
    _raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": node_id})


@test("Atomic: cycle detection raises GraphError", preamble=False)
def _():
    tasks = [
        {"ref": "a", "title": "A", "depends_on": ["b"]},
        {"ref": "b", "title": "B", "depends_on": ["a"]},
    ]
    try:
        write_task_dag_atomic(tasks, "scope/S-0000f002")
        assert False, "Should have raised GraphError for cycle"
    except Exception as e:
        assert "Cycle detected" in str(e), f"Expected cycle error, got: {e}"


@test("Atomic: unknown depends_on ref raises GraphError", preamble=False)
def _():
    from neptune_memory.graph import GraphError as GE
    tasks = [{"ref": "a", "title": "A", "depends_on": ["nonexistent"]}]
    try:
        write_task_dag_atomic(tasks, "scope/S-x")
        assert False, "Should have raised for unknown ref"
    except GE as e:
        assert "nonexistent" in str(e) and "not in the task list" in str(e)


@test("Atomic: unknown parent ref raises GraphError", preamble=False)
def _():
    from neptune_memory.graph import GraphError as GE
    tasks = [{"ref": "a", "title": "A", "depends_on": [], "parent": "ghost"}]
    try:
        write_task_dag_atomic(tasks, "scope/S-x")
        assert False, "Should have raised for unknown parent"
    except GE as e:
        assert "ghost" in str(e) and "not in the task list" in str(e)


@test("Atomic: empty task list raises GraphError", preamble=False)
def _():
    from neptune_memory.graph import GraphError as GE
    try:
        write_task_dag_atomic([], "scope/S-0000f002")
        assert False, "Should have raised on empty list"
    except GE as e:
        assert "empty" in str(e).lower(), f"Expected 'empty' in error, got: {e}"


@test("Atomic: nonexistent scope raises GraphError")
def _():
    tasks = [{"ref": "t1", "title": "Test", "depends_on": []}]
    try:
        write_task_dag_atomic(tasks, "scope/S-00000000")
        assert False, "Should have raised GraphError for missing scope"
    except Exception as e:
        assert "not found" in str(e).lower(), f"Expected 'not found', got: {e}"


@test("Atomic: write_task_dag_atomic with no session (non-agent process)")
def _():
    # No session: _create_interaction_deferred returns None, which must not
    # count in the post-commit check (same as DecisionRecord).
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    import neptune_memory.graph as _g
    scope_id = _iri("scope", _gen_id("S-"))
    rq(f"CREATE (n:`{MEMORY}Scope`:`{MEMORY}Feature` {{id: $id, `{RDFS}label`: 'test-scope'}})",
       {"id": scope_id})
    orig = _g._get_session_id
    _g._get_session_id = lambda: None
    try:
        root_id, count = write_task_dag_atomic(
            [{"ref": "only", "title": "No-session DAG", "depends_on": []}], scope_id)
    finally:
        _g._get_session_id = orig
    assert count == 1 and root_id
    assert rq("MATCH (n {id: $id}) RETURN n.id AS id", {"id": root_id})
    _cleanup([root_id, scope_id])


@test("Atomic: single-task DAG (degenerate case)")
def _():
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    scope_id = _iri("scope", _gen_id("S-"))
    rq(f"CREATE (n:`{MEMORY}Scope`:`{MEMORY}Feature` {{id: $id, `{RDFS}label`: 'single-scope'}})",
       {"id": scope_id})

    tasks = [{"ref": "solo", "title": "Only task", "depends_on": []}]
    root_id, count = write_task_dag_atomic(tasks, scope_id)

    assert count == 1
    assert root_id is not None

    # Verify it exists with status
    rows = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{MEMORY}status`]->(s) RETURN s.id AS sid",
        {"id": root_id})
    assert len(rows) == 1
    assert "backlog" in rows[0]["sid"]

    # Verify scope edge
    scope_edges = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{DCTERMS}isPartOf`]->(s {{id: $sid}}) RETURN s.id",
        {"id": root_id, "sid": scope_id})
    assert len(scope_edges) == 1

    # No deps, no parent edges
    deps = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{DCTERMS}requires`]->(d) RETURN d.id",
        {"id": root_id})
    assert len(deps) == 0

    _cleanup([root_id, scope_id])


# ---------------------------------------------------------------------------
