#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""IBIS scope placement on create, against the graph.

Counterpart of the graph-free test_ibis_scope_placement.py: the real
_store_jsonld / CypherBatch writes, read back from the graph.

  * Position / Argument / Evidence take ALL scopes of their anchor, never a
    non-scope isPartOf target and never only the first
  * Evidence listed in grounds/backing joins the argument's scopes
  * DecisionRecord scopes all five scaffold nodes; DecisionCreate inherits the
    rationale Issue's scopes
  * explicit scope_id replaces inheritance
  * no scope resolvable: scope_required and nothing is written

A pytest file: collecting it needs no graph. The module fixture fails the
cases (never skips) when the endpoint or graph id is not a local test graph,
and restores the environment afterwards. The graph is the CI test engine
(see test/README.md), cleared per test by the fresh_graph fixture.
"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from neptune_memory.vocab import (  # noqa: E402 — constants only, no graph
    DCTERMS_DESC, DCTERMS_IS_PART_OF, IBIS_ISSUE, IBIS_POSITION, MEMORY_CONTEXT_SCOPE,
    MEMORY_DECISION, MEMORY_EVIDENCE, MEMORY_INTERACTION, MEMORY_SESSION,
    SCOPE_KIND_LABELS,
)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")

# Bound by graph_env: the harness and the neptune_memory server module.
H = S = None


def _require_local_graph():
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_ibis_scope_placement_integ.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target, import the harness and server.

    The environment is restored afterwards: another file may share the
    pytest process.
    """
    global H, S
    _require_local_graph()
    saved = os.environ.copy()
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import harness as H
    import neptune_memory.server as S
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


@pytest.fixture
def fresh_graph():
    """The harness preamble: clear the graph and re-bootstrap."""
    H._preamble()


# ── Helpers ───────────────────────────────────────────────────────────

_SCOPE_LABELS = list(SCOPE_KIND_LABELS.values())


def scopes_of(node_id):
    rows = S._raw_query(
        f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE any(l IN labels(s) WHERE l IN $labels) RETURN s.id AS sid",
        {"id": S._resolve_id(node_id), "labels": _SCOPE_LABELS})
    return sorted(r["sid"] for r in rows)


def part_of_all(node_id):
    rows = S._raw_query(
        f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS sid",
        {"id": S._resolve_id(node_id)})
    return sorted(r["sid"] for r in rows)


def j(s):
    return json.loads(s)


def two_scopes():
    a = j(S.ScopeCreate(name="placement-a", kind="feature"))["id"]
    b = j(S.ScopeCreate(name="placement-b", kind="feature"))["id"]
    return S._resolve_id(a), S._resolve_id(b)


def test_position_inherits_all_issue_scopes_never_a_session_ispartof(fresh_graph):
    """Position inherits ALL Issue scopes, never a Session isPartOf target"""
    a, b = two_scopes()
    issue = j(S.IBISCreateIssue("placement: which?", scope_id=[a, b]))
    assert issue["scope_source"] == "explicit", issue
    # give the Issue a non-scope isPartOf target (a Session), as hooks do
    sess = S._resolve_id("session/s-0123456789ab")
    S._raw_query(f"MERGE (s:`{MEMORY_SESSION}` {{id: $s}})", {"s": sess})
    S._raw_query(f"MATCH (i {{id: $i}}), (s {{id: $s}}) MERGE (i)-[:`{DCTERMS_IS_PART_OF}`]->(s)",
                 {"i": issue["id"], "s": sess})
    pos = j(S.IBISAddPosition("placement: this", issue["id"]))
    assert pos["scope_source"] == "inherited", pos
    assert scopes_of(pos["id"]) == sorted([a, b])
    assert sess not in part_of_all(pos["id"]), part_of_all(pos["id"])
    H._assert_ia(pos["id"])


def test_argument_inherits_its_target_grounds_backing_evidence_joins(fresh_graph):
    """Argument inherits its target; grounds/backing Evidence joins its scopes"""
    a, b = two_scopes()
    issue = j(S.IBISCreateIssue("placement: args?", scope_id=a))
    pos = j(S.IBISAddPosition("p", issue["id"]))
    ev1 = j(S.IBISAddEvidence("unlinked evidence", scope_id=b))
    ev2 = j(S.IBISAddEvidence("backing evidence", scope_id=b))
    arg = j(S.IBISAddArgument("c", supports=pos["id"], grounds=[ev1["id"]],
                              backing=[ev2["id"]], warrant="w"))
    assert arg["scope_source"] == "inherited" and scopes_of(arg["id"]) == [a]
    assert scopes_of(ev1["id"]) == sorted([a, b]), scopes_of(ev1["id"])
    assert scopes_of(ev2["id"]) == sorted([a, b]), scopes_of(ev2["id"])
    sub = j(S.IBISAddArgument("rebuttal", opposes=arg["id"]))
    assert scopes_of(sub["id"]) == [a]


def test_evidence_with_argument_id_inherits_explicit_scope_id_replace(fresh_graph):
    """Evidence with argument_id inherits; explicit scope_id replaces inheritance"""
    a, b = two_scopes()
    issue = j(S.IBISCreateIssue("placement: ev?", scope_id=a))
    pos = j(S.IBISAddPosition("p", issue["id"]))
    arg = j(S.IBISAddArgument("c", supports=pos["id"]))
    ev = j(S.IBISAddEvidence("e", argument_id=arg["id"]))
    assert ev["scope_source"] == "inherited" and scopes_of(ev["id"]) == [a]
    pos2 = j(S.IBISAddPosition("p2", issue["id"], scope_id=b))
    assert pos2["scope_source"] == "explicit" and scopes_of(pos2["id"]) == [b]


def test_sub_issue_inherits_parent_scopes(fresh_graph):
    """Sub-issue inherits parent scopes"""
    a, b = two_scopes()
    parent = j(S.IBISCreateIssue("placement: parent?", scope_id=[a, b]))
    child = j(S.IBISCreateIssue("placement: child?", parent_issue=parent["id"]))
    assert child["scope_source"] == "inherited"
    assert scopes_of(child["id"]) == sorted([a, b])


def test_decisionrecord_scopes_all_five_scaffold_nodes(fresh_graph):
    """DecisionRecord scopes all five scaffold nodes"""
    a, b = two_scopes()
    d = j(S.DecisionRecord(question="placement: record?", answer="yes",
                           human_statement="placement test statement", scope_id=[a, b]))
    assert d["scope_source"] == "explicit", d
    for k in ("id", "scaffold_issue", "scaffold_position", "scaffold_argument",
              "scaffold_evidence"):
        assert scopes_of(d[k]) == sorted([a, b]), (k, scopes_of(d[k]))


def test_decisioncreate_inherits_the_rationale_issue_s_scopes(fresh_graph):
    """DecisionCreate inherits the rationale Issue's scopes"""
    a, b = two_scopes()
    issue = j(S.IBISCreateIssue("placement: create?", scope_id=[a, b]))
    pos = j(S.IBISAddPosition("p", issue["id"]))
    ev = j(S.IBISAddEvidence("e", scope_id=a))
    j(S.IBISAddArgument("c", supports=pos["id"], grounds=[ev["id"]], warrant="w"))
    j(S.IBISResolveIssue(issue["id"], pos["id"]))
    d = j(S.DecisionCreate(question="q", answer="a", rationale_issue=issue["id"]))
    assert d.get("scope_source") == "inherited", d
    assert scopes_of(d["id"]) == sorted([a, b])


def test_root_node_uses_the_active_scope_with_none_scope_required_and(fresh_graph):
    """Root node uses the active scope; with none, scope_required and nothing written"""
    H._preamble()
    r = j(S.IBISCreateIssue("placement: active scope?"))
    assert r["scope_source"] == "current" and scopes_of(r["id"]) == [H.TEST_ACTIVE_SCOPE]
    saved = S._current_scope_iri
    S._current_scope_iri = S._real_current_scope_iri
    old_env = os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    try:
        def counts():
            return {lbl: S._raw_query(f"MATCH (n:`{lbl}`) RETURN count(n) AS c")[0]["c"]
                    for lbl in (IBIS_ISSUE, MEMORY_EVIDENCE, MEMORY_DECISION,
                                MEMORY_INTERACTION)}
        before = counts()
        r = j(S.IBISCreateIssue("placement: nowhere?"))
        assert r.get("error") == "scope_required", r
        ev = j(S.IBISAddEvidence("nowhere"))
        assert ev.get("error") == "scope_required", ev
        d = j(S.DecisionRecord(question="placement: nowhere?", answer="no",
                               human_statement="no scope anywhere for this"))
        assert d.get("error") == "scope_required", d
        assert counts() == before, (before, counts())
    finally:
        S._current_scope_iri = saved
        if old_env is not None:
            os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = old_env


def test_unknown_or_non_scope_scope_id_is_not_found_and_writes_nothin(fresh_graph):
    """Unknown or non-scope scope_id is not_found and writes nothing"""
    r = j(S.IBISCreateIssue("placement: bad scope?", scope_id="S-deadbeef"))
    assert r.get("error") == "not_found", r
    rows = S._raw_query(f"MATCH (n:`{IBIS_ISSUE}`) WHERE n.`{DCTERMS_DESC}` = $t RETURN n.id AS id",
                        {"t": "placement: bad scope?"})
    assert not rows, rows


def test_a_session_id_as_scope_id_is_not_found_only_scope_nodes_are_s(fresh_graph):
    """A Session id as scope_id is not_found (only scope nodes are scopes)"""
    sess = S._resolve_id("session/s-0123456789ac")
    S._raw_query(f"MERGE (s:`{MEMORY_SESSION}` {{id: $s}})", {"s": sess})
    r = j(S.IBISCreateIssue("placement: session scope?", scope_id=sess))
    assert r.get("error") == "not_found", r


def test_decisionrecord_without_scope_id_uses_the_active_scope_on_all(fresh_graph):
    """DecisionRecord without scope_id uses the active scope on all five nodes"""
    d = j(S.DecisionRecord(question="placement: active?", answer="yes",
                           human_statement="placement active scope statement"))
    assert d.get("scope_source") == "current", d
    for k in ("id", "scaffold_issue", "scaffold_position", "scaffold_argument",
              "scaffold_evidence"):
        assert scopes_of(d[k]) == [H.TEST_ACTIVE_SCOPE], (k, scopes_of(d[k]))


def test_a_missing_anchor_is_not_found_and_writes_nothing(fresh_graph):
    """A missing anchor is not_found and writes nothing"""
    before = S._raw_query(f"MATCH (n:`{IBIS_POSITION}`) RETURN count(n) AS c")[0]["c"]
    r = j(S.IBISAddPosition("p", "issue/I-0badf00d"))
    assert r.get("error") == "not_found", r
    after = S._raw_query(f"MATCH (n:`{IBIS_POSITION}`) RETURN count(n) AS c")[0]["c"]
    assert before == after


def test_active_run_scope_places_a_root_node_in_every_scope_on_the_co(fresh_graph):
    """Active run scope places a root node in every scope on the contextScope chain"""
    # origin <- run2 <- run1, linked as ProcedureRun links a run to its target
    origin = S._resolve_id(j(S.ScopeCreate(name="placement-origin", kind="feature"))["id"])
    run2 = S._resolve_id(j(S.ScopeCreate(name="run:placement-outer:2026", kind="feature"))["id"])
    run1 = S._resolve_id(j(S.ScopeCreate(name="run:placement-inner:2026", kind="feature"))["id"])
    for a, b in ((run1, run2), (run2, origin)):
        S._raw_query(f"MATCH (a {{id: $a}}), (b {{id: $b}}) "
                   f"MERGE (a)-[:`{MEMORY_CONTEXT_SCOPE}`]->(b)", {"a": a, "b": b})
    saved = S._current_scope_iri
    S._current_scope_iri = S._real_current_scope_iri
    old_env = os.environ.get("NEPTUNE_MEMORY_SCOPE_ID")
    os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = run1.rsplit("/", 1)[-1]
    try:
        issue = j(S.IBISCreateIssue("placement: from a run?"))
        assert issue.get("scope_source") == "current", issue
        assert issue["scope_ids"] == [run1, run2, origin], issue["scope_ids"]
        assert scopes_of(issue["id"]) == sorted([run1, run2, origin]), scopes_of(issue["id"])
        # the thread follows: a Position copies all three
        pos = j(S.IBISAddPosition("p", issue["id"]))
        assert scopes_of(pos["id"]) == sorted([run1, run2, origin])
        # every scope-walk read from the run reaches the same origin
        assert {run1, run2, origin} <= S._resolve_walk_scopes(run1, "up")
        d = j(S.DecisionRecord(question="placement: run decision?", answer="yes",
                               human_statement="placement run scope statement"))
        for k in ("id", "scaffold_issue", "scaffold_position", "scaffold_argument",
                  "scaffold_evidence"):
            assert scopes_of(d[k]) == sorted([run1, run2, origin]), (k, scopes_of(d[k]))
        # a non-run active scope is not expanded
        os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = origin.rsplit("/", 1)[-1]
        plain = j(S.IBISCreateIssue("placement: plain scope?"))
        assert scopes_of(plain["id"]) == [origin], scopes_of(plain["id"])
    finally:
        S._current_scope_iri = saved
        if old_env is None:
            os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
        else:
            os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = old_env


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
