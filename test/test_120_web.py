# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for neptune_memory.web — faceted linked data browser.

Requires a local Neptune Analytics container. Tests MUST NOT run against
production graphs — there is no override. See test/README.md for setup.

Run via test_all.py or directly:
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
      python3 -m pytest test/test_120_web.py -v
"""
import os, re, sys
import pytest
from lxml import etree

# ── Safety guard: ONLY local containers allowed ───────────────────────────

_ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
_is_local_ep = _ep.startswith("http://localhost") or _ep.startswith("http://127.0.0.1") or _ep.startswith("http://[::1]")

if not _ep or not _is_local_ep:
    pytest.skip(
        "Tests MUST run against a local Neptune Analytics container. "
        "Use NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 NEPTUNE_GRAPH_ID=local",
        allow_module_level=True)


# ── Fixtures ──────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def graph_data():
    """Set up a known graph state for all web tests."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    _project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, _project_dir)

    import neptune_memory.graph as g
    import neptune_memory.bootstrap as bs
    from neptune_memory.graph import _query as q
    from neptune_memory.vocab import (
        MEMORY_TASK, MEMORY_PROJECT, MEMORY_FEATURE,
        IBIS_ISSUE, PROV_PERSON,
        DCTERMS_CREATED, DCTERMS_TITLE, DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_SUBJECT,
        MEMORY_STATUS, SKOS_PREF_LABEL, SKOS_NARROWER, RDFS_LABEL,
        SKOS_CONCEPT, SKOS_CONCEPT_SCHEME, SKOS_IN_SCHEME,
        STATUS_DONE, STATUS_ACTIVE, STATUS_BACKLOG, STATUS_OPEN,
        SCHEMA_NAME, FACET_DOMAIN,
    )

    # A file run earlier in this process (one pytest process covers every
    # file of a CI shard) can leave graph.py's client, endpoint and graph id
    # built from its own patched environment (_batch1_tests.py: test-graph at
    # localhost:9876). Rebuild them from this process's environment before
    # the wipe, so it and every query below reach this file's graph.
    g._client = None
    g._endpoint = None
    g._graph_id = None
    q("MATCH (n) DETACH DELETE n")
    g._session_id_cached = g._SESSION_UNRESOLVED
    g._agent_node_id_cached = None
    g._interaction_seq = 0
    bs.bootstrap(q)

    ep = g._graph_endpoint()

    # Scope hierarchy: Project -> Feature -> SubFeature
    project_id = f"{ep}/scope/S-test-project"
    feature_id = f"{ep}/scope/S-test-feature"
    sub_id = f"{ep}/scope/S-test-sub"

    q(f"CREATE (s:`{MEMORY_PROJECT}` {{id: $id, `{RDFS_LABEL}`: 'TestProject'}})", {"id": project_id})
    q(f"CREATE (s:`{MEMORY_FEATURE}` {{id: $id, `{RDFS_LABEL}`: 'TestFeature'}})", {"id": feature_id})
    q(f"CREATE (s:`{MEMORY_FEATURE}` {{id: $id, `{RDFS_LABEL}`: 'TestSubFeature'}})", {"id": sub_id})
    q(f"MATCH (p {{id: $pid}}), (c {{id: $cid}}) CREATE (p)-[:`{SKOS_NARROWER}`]->(c)",
      {"pid": project_id, "cid": feature_id})
    q(f"MATCH (p {{id: $pid}}), (c {{id: $cid}}) CREATE (p)-[:`{SKOS_NARROWER}`]->(c)",
      {"pid": feature_id, "cid": sub_id})

    # Tasks
    tasks = [
        (f"{ep}/task/T-web-001", "Task in project", project_id, STATUS_DONE),
        (f"{ep}/task/T-web-002", "Task in feature", feature_id, STATUS_ACTIVE),
        (f"{ep}/task/T-web-003", "Task in sub", sub_id, STATUS_BACKLOG),
        (f"{ep}/task/T-web-004", "Another in feature", feature_id, STATUS_DONE),
        (f"{ep}/task/T-web-005", "Third in feature", feature_id, STATUS_BACKLOG),
    ]
    for tid, title, scope, status in tasks:
        q(f"CREATE (t:`{MEMORY_TASK}` {{id: $id, `{DCTERMS_CREATED}`: datetime(), "
          f"`{DCTERMS_TITLE}`: $title}})", {"id": tid, "title": title})
        q(f"MATCH (t {{id: $tid}}), (s {{id: $sid}}) CREATE (t)-[:`{DCTERMS_IS_PART_OF}`]->(s)",
          {"tid": tid, "sid": scope})
        q(f"MATCH (t {{id: $tid}}), (st {{id: $status}}) CREATE (t)-[:`{MEMORY_STATUS}`]->(st)",
          {"tid": tid, "status": status})

    # Embed tasks for vector search
    from neptune_memory.graph import _embed_node
    for tid, title, _, _ in tasks:
        _embed_node(tid, title)

    # Issue
    issue_id = f"{ep}/issue/I-web-001"
    q(f"CREATE (i:`{IBIS_ISSUE}` {{id: $id, `{DCTERMS_CREATED}`: datetime(), "
      f"`{DCTERMS_DESC}`: 'How should we test?'}})", {"id": issue_id})
    q(f"MATCH (i {{id: $iid}}), (s {{id: $sid}}) CREATE (i)-[:`{DCTERMS_IS_PART_OF}`]->(s)",
      {"iid": issue_id, "sid": project_id})
    q(f"MATCH (i {{id: $iid}}), (st {{id: $status}}) CREATE (i)-[:`{MEMORY_STATUS}`]->(st)",
      {"iid": issue_id, "status": STATUS_OPEN})

    # Tag
    tag_scheme_id = FACET_DOMAIN
    q(f"CREATE (cs:`{SKOS_CONCEPT_SCHEME}` {{id: $id, `{RDFS_LABEL}`: 'domain'}})", {"id": tag_scheme_id})
    tag_id = f"{ep}/concept/CT-web-test"
    q(f"CREATE (c:`{SKOS_CONCEPT}` {{id: $id, `{SKOS_PREF_LABEL}`: 'testing'}})", {"id": tag_id})
    q(f"MATCH (c {{id: $cid}}), (cs {{id: $csid}}) CREATE (c)-[:`{SKOS_IN_SCHEME}`]->(cs)",
      {"cid": tag_id, "csid": tag_scheme_id})
    q(f"MATCH (t {{id: $tid}}), (c {{id: $cid}}) CREATE (t)-[:`{DCTERMS_SUBJECT}`]->(c)",
      {"tid": tasks[0][0], "cid": tag_id})
    q(f"MATCH (t {{id: $tid}}), (c {{id: $cid}}) CREATE (t)-[:`{DCTERMS_SUBJECT}`]->(c)",
      {"tid": tasks[1][0], "cid": tag_id})

    # Actor
    person_id = f"{ep}/actor/U-web-test"
    q(f"CREATE (p:`{PROV_PERSON}` {{id: $id, `{SCHEMA_NAME}`: 'Test User', "
      f"`{DCTERMS_CREATED}`: datetime()}})", {"id": person_id})

    return {
        "ep": ep,
        "project_id": project_id,
        "feature_id": feature_id,
        "sub_id": sub_id,
        "task_ids": [t[0] for t in tasks],
        "issue_id": issue_id,
        "person_id": person_id,
        "tag_id": tag_id,
    }


@pytest.fixture(scope="module")
def tc(graph_data):
    from fastapi.testclient import TestClient
    from neptune_memory.web import app
    return TestClient(app)


# ── Helpers ───────────────────────────────────────────────────────────────

XHTML_NS = {"x": "http://www.w3.org/1999/xhtml"}

def _parse(r):
    """Parse response as XHTML, fail on invalid XML."""
    assert r.status_code == 200, f"HTTP {r.status_code}: {r.text[:300]}"
    assert "xhtml" in r.headers.get("content-type", "")
    tree = etree.fromstring(r.text.encode("utf-8"))
    return tree

def _xpath(r, expr):
    return _parse(r).xpath(expr, namespaces=XHTML_NS)

def _text(r):
    """Get full text content for simple assertions."""
    assert r.status_code == 200
    return r.text


# ══════════════════════════════════════════════════════════════════════════
# LAYER 1: Query logic (direct function calls, no HTTP)
# ══════════════════════════════════════════════════════════════════════════

class TestQueryResults:
    """Test _results() — the core query engine."""

    def test_all_tasks(self, graph_data):
        from neptune_memory.web import _results
        from neptune_memory.vocab import MEMORY_TASK
        rows, has_next, total = _results(MEMORY_TASK)
        assert total == 5

    def test_filter_by_status(self, graph_data):
        from neptune_memory.web import _results
        from neptune_memory.vocab import MEMORY_TASK
        rows, _, total = _results(MEMORY_TASK, status="done")
        assert total == 2

    def test_filter_by_scope_recursive(self, graph_data):
        from neptune_memory.web import _results
        from neptune_memory.vocab import MEMORY_TASK
        rows, _, total = _results(MEMORY_TASK, scope=graph_data["project_id"])
        assert total == 5  # all tasks roll up

    def test_filter_by_leaf_scope(self, graph_data):
        from neptune_memory.web import _results
        from neptune_memory.vocab import MEMORY_TASK
        rows, _, total = _results(MEMORY_TASK, scope=graph_data["sub_id"])
        assert total == 1

    def test_filter_by_mid_scope(self, graph_data):
        from neptune_memory.web import _results
        from neptune_memory.vocab import MEMORY_TASK
        rows, _, total = _results(MEMORY_TASK, scope=graph_data["feature_id"])
        assert total == 4  # feature + sub

    def test_combined_filters(self, graph_data):
        from neptune_memory.web import _results
        from neptune_memory.vocab import MEMORY_TASK
        rows, _, total = _results(MEMORY_TASK, status="done", scope=graph_data["feature_id"])
        assert total == 1

    def test_filter_by_tag(self, graph_data):
        from neptune_memory.web import _results
        from neptune_memory.vocab import MEMORY_TASK
        rows, _, total = _results(MEMORY_TASK, tag="testing")
        assert total == 2

    def test_pagination(self, graph_data):
        from neptune_memory.web import _results
        from neptune_memory.vocab import MEMORY_TASK
        rows, has_next, total = _results(MEMORY_TASK, limit=2)
        assert len(rows) == 2
        assert has_next is True
        assert total == 5


class TestQueryFacets:
    """Test _facet_data() — facet counts and independence."""

    def test_type_counts(self, graph_data):
        from neptune_memory.web import _facet_data
        from neptune_memory.vocab import MEMORY_TASK
        fd = _facet_data()
        assert fd["type_counts"].get(MEMORY_TASK, 0) == 5

    def test_status_counts_survive_status_filter(self, graph_data):
        from neptune_memory.web import _facet_data
        from neptune_memory.vocab import MEMORY_TASK
        fd = _facet_data(MEMORY_TASK, status="done")
        # Filtering by "done" must still show other statuses with correct counts
        assert "backlog" in fd["status_counts"]
        assert "active" in fd["status_counts"]

    def test_scope_counts_recursive(self, graph_data):
        from neptune_memory.web import _facet_data
        from neptune_memory.vocab import MEMORY_TASK
        fd = _facet_data(MEMORY_TASK)
        assert fd["scope_counts"][graph_data["project_id"]][1] == 5

    def test_scope_counts_survive_scope_filter(self, graph_data):
        from neptune_memory.web import _facet_data
        fd = _facet_data(scope=graph_data["project_id"])
        # Filtering by project scope must still show scope counts
        assert fd["scope_counts"][graph_data["project_id"]][1] >= 1

    def test_tag_counts_survive_tag_filter(self, graph_data):
        from neptune_memory.web import _facet_data
        fd = _facet_data(tag="testing")
        # Should still show the "testing" tag with count 2
        found = False
        for scheme_id, (scheme_name, tags) in fd["tag_counts"].items():
            for label, count in tags:
                if label == "testing":
                    assert count == 2
                    found = True
        assert found, "Tag 'testing' not found in tag_counts"

    def test_tree_edges_complete(self, graph_data):
        from neptune_memory.graph import _query
        from neptune_memory.vocab import SKOS_NARROWER
        from neptune_memory.web import _facet_data
        rows = _query(f"MATCH (p)-[:`{SKOS_NARROWER}`]->(c) RETURN count(*) AS cnt")
        fd = _facet_data()
        tree_edges = sum(len(kids) for kids in fd["tree_edges"].values())
        assert tree_edges == rows[0]["cnt"]


# ══════════════════════════════════════════════════════════════════════════
# LAYER 2: Rendering (XHTML via HTTP, parsed with lxml)
# ══════════════════════════════════════════════════════════════════════════

class TestRendering:
    """Test that the XHTML output reflects the data correctly."""

    # ── Landing page structure ────────────────────────────────────────────

    def test_landing_has_search_form(self, tc):
        nodes = _xpath(tc.get("/"), ".//x:input[@name='q']")
        assert len(nodes) == 1

    def test_landing_has_facets(self, tc):
        nodes = _xpath(tc.get("/"), ".//x:details")
        assert len(nodes) >= 4  # Type, Status, Scope, Tags

    def test_landing_shows_results(self, tc):
        nodes = _xpath(tc.get("/"), ".//x:ul[@class='rl']/x:li")
        assert len(nodes) > 0

    # ── Type filtering renders correctly ──────────────────────────────────

    def test_type_filter_shows_correct_count(self, tc):
        r = tc.get("/", params={"type": "memory:Task"})
        assert "5 total" in _text(r)

    def test_type_filter_shows_items(self, tc):
        nodes = _xpath(tc.get("/", params={"type": "memory:Task"}), ".//x:ul[@class='rl']/x:li")
        assert len(nodes) == 5

    def test_unknown_type_400(self, tc):
        r = tc.get("/", params={"type": "garbage:Foo"})
        assert r.status_code == 400

    # ── Status filtering renders correctly ────────────────────────────────

    def test_status_filter_count(self, tc):
        r = tc.get("/", params={"type": "memory:Task", "status": "done"})
        assert "2 total" in _text(r)

    def test_active_status_highlighted(self, tc):
        r = tc.get("/", params={"type": "memory:Task", "status": "done"})
        assert 'class="active"' in _text(r)

    # ── Scope filtering renders correctly ─────────────────────────────────

    def test_scope_filter_recursive_count(self, tc, graph_data):
        r = tc.get("/", params={"type": "memory:Task", "scope": graph_data["project_id"]})
        assert "5 total" in _text(r)

    def test_scope_expands_when_selected(self, tc, graph_data):
        r = tc.get("/", params={"scope": graph_data["project_id"]})
        assert "TestFeature" in _text(r)

    def test_scope_children_members_format(self, tc):
        r = tc.get("/", params={"type": "memory:Task"})
        assert re.search(r'\(\d+/\d+\)', _text(r))

    # ── Pagination renders correctly ──────────────────────────────────────

    def test_pagination_next_link(self, tc):
        r = tc.get("/", params={"type": "memory:Task", "limit": 2})
        assert "Next" in _text(r)

    def test_pagination_preserves_filters(self, tc):
        r = tc.get("/", params={"type": "memory:Task", "status": "backlog", "limit": 1})
        assert "status=backlog" in _text(r)

    def test_pagination_beyond_total(self, tc):
        r = tc.get("/", params={"type": "memory:Task", "offset": 9999})
        assert "showing none" in _text(r)

    # ── Search renders correctly ──────────────────────────────────────────

    def test_search_shows_results(self, tc):
        r = tc.get("/", params={"q": "task"})
        text = _text(r)
        assert "Search:" in text
        # Embedded nodes should produce results
        nodes = _xpath(r, ".//x:ul[@class='rl']/x:li")
        assert len(nodes) > 0, "Vector search returned no results (embeddings missing?)"

    # ── Entity page ───────────────────────────────────────────────────────

    def test_entity_shows_title(self, tc, graph_data):
        r = tc.get("/entity", params={"iri": graph_data["task_ids"][0]})
        assert "Task in project" in _text(r)

    def test_entity_has_type_badge_link(self, tc, graph_data):
        r = tc.get("/entity", params={"iri": graph_data["task_ids"][0]})
        assert "/?type=" in _text(r)

    def test_entity_shows_relationships(self, tc, graph_data):
        r = tc.get("/entity", params={"iri": graph_data["task_ids"][0]})
        text = _text(r)
        assert "Relationships" in text
        assert "TestProject" in text  # isPartOf target

    def test_entity_404(self, tc, graph_data):
        r = tc.get("/entity", params={"iri": f"{graph_data['ep']}/task/T-nonexistent"})
        assert r.status_code == 404

    def test_entity_invalid_iri(self, tc):
        r = tc.get("/entity", params={"iri": "not-a-uri"})
        assert r.status_code == 400

    # ── SKOS navigation ───────────────────────────────────────────────────

    def test_skos_concept_dereferenceable(self, tc, graph_data):
        from neptune_memory.vocab import STATUS_BACKLOG
        r = tc.get("/entity", params={"iri": STATUS_BACKLOG})
        assert r.status_code == 200
        assert "Concept" in _text(r)

    def test_skos_scheme_dereferenceable(self, tc, graph_data):
        from neptune_memory.vocab import FACET_DOMAIN
        r = tc.get("/entity", params={"iri": FACET_DOMAIN})
        assert r.status_code == 200
        assert "ConceptScheme" in _text(r)

    # ── XHTML validity across filter combos ───────────────────────────────

    def test_filtered_xhtml_valid(self, tc, graph_data):
        for p in [
            {"type": "memory:Task", "status": "done"},
            {"type": "memory:Task", "scope": graph_data["project_id"]},
            {"type": "ibis:Issue", "status": "open"},
            {"type": "memory:Task", "tag": "testing"},
        ]:
            _parse(tc.get("/", params=p))  # fails on invalid XML

    def test_all_types_200(self, tc):
        from neptune_memory.web import _TYPE_GROUPS, _compact_iri
        for _, types in _TYPE_GROUPS:
            for lbl, iri in types:
                r = tc.get("/", params={"type": _compact_iri(iri)})
                assert r.status_code == 200


# ══════════════════════════════════════════════════════════════════════════
# LAYER 3: Security & regression
# ══════════════════════════════════════════════════════════════════════════

class TestSecurity:
    def test_security_headers(self, tc):
        r = tc.get("/")
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert "default-src 'none'" in r.headers["content-security-policy"]

    def test_json_conneg_returns_xhtml(self, tc):
        """Regression: JSON content negotiation must NOT return JSON."""
        r = tc.get("/", headers={"Accept": "application/json"})
        assert "xhtml" in r.headers.get("content-type", "")

    def test_entity_json_conneg_returns_xhtml(self, tc, graph_data):
        """Regression: entity route must not serve JSON-LD."""
        r = tc.get("/entity", params={"iri": graph_data["task_ids"][0]},
                   headers={"Accept": "application/ld+json"})
        assert "xhtml" in r.headers.get("content-type", "")


# ── Health ────────────────────────────────────────────────────────────────

def test_health(tc):
    assert tc.get("/health").text == "ok"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
