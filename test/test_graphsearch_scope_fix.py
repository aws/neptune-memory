#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test for the GraphSearch scope_id list/keyword path fix.

Bug: The list path applied LIMIT to Cypher before scope post-filtering.
Fix: scope, tag, and since/until filters are pushed into Cypher.

All tests create their own fixture data — no dependence on pre-existing
graph contents.
"""
import json, os, sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

# Bound by graph_env (collecting this file needs no graph).
GraphSearch = ScopeCreate = ActorCreate = ScopeAddMember = None
_query_write = _resolve_id = None
DCTERMS_IS_PART_OF = DCTERMS_CREATED = PROV_SOFTWARE_AGENT = SCHEMA_NAME = None


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target is a local test graph, then bind the server tools.

    os.environ, sys.path and graph.py's module caches are restored
    afterwards: another file may share the pytest process.
    """
    global GraphSearch, ScopeCreate, ActorCreate, ScopeAddMember
    global _query_write, _resolve_id
    global DCTERMS_IS_PART_OF, DCTERMS_CREATED, PROV_SOFTWARE_AGENT, SCHEMA_NAME
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"NEPTUNE_ANALYTICS_ENDPOINT_URL must be a local endpoint, got: {ep!r}",
                    pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    from neptune_memory.server import (
        GraphSearch, ScopeCreate, ActorCreate, ScopeAddMember
    )
    from neptune_memory.graph import _query_write, _resolve_id
    from neptune_memory.vocab import (
        DCTERMS_IS_PART_OF, DCTERMS_CREATED, PROV_SOFTWARE_AGENT, SCHEMA_NAME,
    )
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)

def test_scope_pushdown_vector_path():
    """Vector path + scope filter returns only in-scope results."""
    scope = json.loads(ScopeCreate(name="test-vec-scope", kind="feature",
                                    echo=False, validate=False))
    scope_id = scope["id"].split("/")[-1]

    agent = json.loads(ActorCreate(kind="agent", name="test-vec-scope-agent",
                                    echo=False, validate=False))
    agent_full = agent["id"]

    json.loads(ScopeAddMember(scope=scope_id, entity=agent_full.split("/")[-1],
                               echo=False, validate=False))

    result = json.loads(GraphSearch("vec scope agent", types=["agent"],
                                     scope_id=scope_id, limit=5,
                                     echo=False, validate=False))
    found = any(agent_full in r.get("id", "") for r in result.get("results", []))
    assert found, (
        f"Agent not found via vector+scope. Method: {result.get('method')}, "
        f"count: {len(result.get('results', []))}"
    )
    print(f"  ✓ Vector + scope: agent found (method={result.get('method')})")


def test_list_path_scope_pushdown():
    """List path: scope filter pushed into Cypher, not post-filtered.

    Creates a SoftwareAgent via raw Cypher (no embedding) so the vector
    path cannot find it. With a short query that yields no keywords,
    GraphSearch falls through to the list path. The scope push-down in
    the list path Cypher must find the non-embedded agent.
    """
    scope = json.loads(ScopeCreate(name="test-list-scope", kind="feature",
                                    echo=False, validate=False))
    scope_iri = _resolve_id(scope["id"].split("/")[-1])
    scope_id = scope["id"].split("/")[-1]

    # Create agent via raw Cypher — no embedding, invisible to vector search
    unique = os.urandom(4).hex()
    agent_name = f"list-noembedding-{unique}"
    agent_id = f"actor/AG-{unique}"
    agent_iri = _resolve_id(f"AG-{unique}")
    _query_write(
        f"CREATE (a:`{PROV_SOFTWARE_AGENT}` {{id: $id, `{SCHEMA_NAME}`: $name, "
        f"`{DCTERMS_CREATED}`: datetime()}})",
        {"id": agent_iri, "name": agent_name})
    _query_write(
        f"MATCH (a {{id: $aid}}), (s {{id: $sid}}) "
        f"CREATE (a)-[:`{DCTERMS_IS_PART_OF}`]->(s)",
        {"aid": agent_iri, "sid": scope_iri})

    # Short query "x" — all words ≤2 chars, filtered out → list path
    result = json.loads(GraphSearch("x", types=["agent"],
                                     scope_id=scope_id, limit=5,
                                     echo=False, validate=False))
    method = result.get("method", "")
    found = any(agent_iri in r.get("id", "") for r in result.get("results", []))

    # The non-embedded agent is invisible to vector search, so only the
    # list path can find it.  Assert both the path and the result.
    assert method == "list", (
        f"Expected list path, got method={method}. "
        f"The non-embedded agent should only be reachable via the list-path scope push-down."
    )
    assert found, (
        f"Non-embedded agent {agent_id} not found in scope {scope_id}. "
        f"Method: {method}, count: {len(result.get('results', []))}. "
        f"This means the list-path scope push-down is broken."
    )
    print(f"  ✓ List path scope push-down: non-embedded agent found (method={method})")


def test_keyword_search_finds_agents():
    """Keyword fallback includes SoftwareAgent in search_targets."""
    unique = os.urandom(4).hex()
    agent = json.loads(ActorCreate(kind="agent", name=f"kwtest-{unique}-reviewer",
                                    echo=False, validate=False))
    agent_full = agent["id"]

    result = json.loads(GraphSearch(f"kwtest-{unique}", types=["agent"],
                                     limit=5, echo=False, validate=False))
    found = any(agent_full in r.get("id", "") for r in result.get("results", []))
    assert found, (
        f"Uniquely named agent not found. Method: {result.get('method')}, "
        f"results: {len(result.get('results', []))}"
    )
    print(f"  ✓ Agent discoverable by name (method={result.get('method')})")


def test_keyword_scope_pushdown():
    """Keyword path with scope: scope filter pushed into Cypher."""
    scope = json.loads(ScopeCreate(name="test-kw-scope", kind="feature",
                                    echo=False, validate=False))
    scope_id = scope["id"].split("/")[-1]

    unique = os.urandom(4).hex()
    agent = json.loads(ActorCreate(kind="agent", name=f"kwscope-{unique}-expert",
                                    echo=False, validate=False))
    agent_full = agent["id"]

    json.loads(ScopeAddMember(scope=scope_id, entity=agent_full.split("/")[-1],
                               echo=False, validate=False))

    result = json.loads(GraphSearch(f"kwscope-{unique}", types=["agent"],
                                     scope_id=scope_id, limit=5,
                                     echo=False, validate=False))
    found = any(agent_full in r.get("id", "") for r in result.get("results", []))
    assert found, (
        f"Agent not found in scoped keyword search. "
        f"Method: {result.get('method')}, count: {len(result.get('results', []))}"
    )
    print(f"  ✓ Keyword + scope: agent found (method={result.get('method')})")


def test_label_validation():
    """Type labels with injection characters are rejected."""
    result = json.loads(GraphSearch("test", types=["bad`label"],
                                     echo=False, validate=False))
    assert "error" in result or "Invalid IRI" in str(result), (
        f"Expected rejection of backtick in type label, got: {result}"
    )
    print(f"  ✓ Backtick in type label rejected")


def test_scope_exclusion():
    """Out-of-scope entities MUST NOT appear in scoped results."""
    scope = json.loads(ScopeCreate(name="test-excl-scope", kind="feature",
                                    echo=False, validate=False))
    scope_id = scope["id"].split("/")[-1]

    unique = os.urandom(4).hex()

    # Agent A: IN scope
    agent_in = json.loads(ActorCreate(kind="agent", name=f"excl-{unique}-inscope",
                                       echo=False, validate=False))
    agent_in_full = agent_in["id"]
    json.loads(ScopeAddMember(scope=scope_id, entity=agent_in_full.split("/")[-1],
                               echo=False, validate=False))

    # Agent B: NOT in scope (exists in graph but not added to scope)
    agent_out = json.loads(ActorCreate(kind="agent", name=f"excl-{unique}-outscope",
                                        echo=False, validate=False))
    agent_out_full = agent_out["id"]

    # Search with scope — should find in-scope agent, exclude out-of-scope agent
    result = json.loads(GraphSearch(f"excl-{unique}", types=["agent"],
                                     scope_id=scope_id, limit=5,
                                     echo=False, validate=False))
    result_ids = [r.get("id", "") for r in result.get("results", [])]
    found_in = any(agent_in_full in rid for rid in result_ids)
    found_out = any(agent_out_full in rid for rid in result_ids)
    assert found_in, (
        f"In-scope agent {agent_in_full} missing from scoped results. "
        f"Method: {result.get('method')}, count: {len(result.get('results', []))}"
    )
    assert not found_out, (
        f"Out-of-scope agent {agent_out_full} leaked through scope filter. "
        f"Method: {result.get('method')}, results: {result_ids}"
    )
    print(f"  ✓ Scope exclusion: in-scope found, out-of-scope excluded (method={result.get('method')})")


def test_multi_type_has_more_and_dedup():
    """List-mode with multiple types: has_more computed on deduped merged set.

    Bug: each type label fetched limit+1 independently.
    With N types, combined results reached N*(limit+1), giving
    has_more=True even when each type had fewer than limit results.
    Also, a node with multiple labels appeared once per matching label.
    """
    scope = json.loads(ScopeCreate(name="test-multi-type", kind="feature",
                                    echo=False, validate=False))
    scope_iri = _resolve_id(scope["id"].split("/")[-1])
    scope_id = scope["id"].split("/")[-1]

    unique = os.urandom(4).hex()

    # Create 3 agents in scope (fewer than limit=10)
    agent_iris = []
    for i in range(3):
        agent_name = f"multitype-{unique}-{i}"
        agent_iri = _resolve_id(f"AG-mt{unique}{i}")
        _query_write(
            f"CREATE (a:`{PROV_SOFTWARE_AGENT}` {{id: $id, `{SCHEMA_NAME}`: $name, "
            f"`{DCTERMS_CREATED}`: datetime()}})",
            {"id": agent_iri, "name": agent_name})
        _query_write(
            f"MATCH (a {{id: $aid}}), (s {{id: $sid}}) "
            f"CREATE (a)-[:`{DCTERMS_IS_PART_OF}`]->(s)",
            {"aid": agent_iri, "sid": scope_iri})
        agent_iris.append(agent_iri)

    # Short query "x" — all words ≤2 chars, filtered out → list path
    result = json.loads(GraphSearch("x", types=["agent", "prov:SoftwareAgent"],
                                     scope_id=scope_id, limit=10,
                                     echo=False, validate=False))
    method = result.get("method", "")
    results = result.get("results", [])
    has_more = result.get("has_more", None)

    assert method == "list", f"Expected list path, got {method}"

    # Dedup: each agent should appear at most once
    result_ids = [r["id"] for r in results]
    assert len(result_ids) == len(set(result_ids)), (
        f"Duplicate IDs in multi-type results: {result_ids}"
    )

    # has_more must be False — only 3 agents, limit=10
    assert has_more is False, (
        f"has_more should be False (3 agents, limit=10), got {has_more}. "
        f"Result count: {len(results)}"
    )

    # All 3 agents should be present
    for iri in agent_iris:
        assert any(iri in r.get("id", "") for r in results), (
            f"Agent {iri} missing from multi-type results"
        )

    print(f"  ✓ Multi-type list: dedup correct, has_more=False ({len(results)} results)")



if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
