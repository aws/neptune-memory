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
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

_SCOPE_LABELS = list(SCOPE_KIND_LABELS.values())


def scopes_of(node_id):
    rows = _raw_query(
        f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE any(l IN labels(s) WHERE l IN $labels) RETURN s.id AS sid",
        {"id": _resolve_id(node_id), "labels": _SCOPE_LABELS})
    return sorted(r["sid"] for r in rows)


def part_of_all(node_id):
    rows = _raw_query(
        f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS sid",
        {"id": _resolve_id(node_id)})
    return sorted(r["sid"] for r in rows)


def j(s):
    return json.loads(s)


def two_scopes():
    a = j(ScopeCreate(name="placement-a", kind="feature"))["id"]
    b = j(ScopeCreate(name="placement-b", kind="feature"))["id"]
    return _resolve_id(a), _resolve_id(b)


@test("Position inherits ALL Issue scopes, never a Session isPartOf target")
def _():
    a, b = two_scopes()
    issue = j(IBISCreateIssue("placement: which?", scope_id=[a, b]))
    assert issue["scope_source"] == "explicit", issue
    # give the Issue a non-scope isPartOf target (a Session), as hooks do
    sess = _resolve_id("session/s-0123456789ab")
    _raw_query(f"MERGE (s:`{MEMORY_SESSION}` {{id: $s}})", {"s": sess})
    _raw_query(f"MATCH (i {{id: $i}}), (s {{id: $s}}) MERGE (i)-[:`{DCTERMS_IS_PART_OF}`]->(s)",
               {"i": issue["id"], "s": sess})
    pos = j(IBISAddPosition("placement: this", issue["id"]))
    assert pos["scope_source"] == "inherited", pos
    assert scopes_of(pos["id"]) == sorted([a, b])
    assert sess not in part_of_all(pos["id"]), part_of_all(pos["id"])
    _assert_ia(pos["id"])


@test("Argument inherits its target; grounds/backing Evidence joins its scopes")
def _():
    a, b = two_scopes()
    issue = j(IBISCreateIssue("placement: args?", scope_id=a))
    pos = j(IBISAddPosition("p", issue["id"]))
    ev1 = j(IBISAddEvidence("unlinked evidence", scope_id=b))
    ev2 = j(IBISAddEvidence("backing evidence", scope_id=b))
    arg = j(IBISAddArgument("c", supports=pos["id"], grounds=[ev1["id"]],
                            backing=[ev2["id"]], warrant="w"))
    assert arg["scope_source"] == "inherited" and scopes_of(arg["id"]) == [a]
    assert scopes_of(ev1["id"]) == sorted([a, b]), scopes_of(ev1["id"])
    assert scopes_of(ev2["id"]) == sorted([a, b]), scopes_of(ev2["id"])
    sub = j(IBISAddArgument("rebuttal", opposes=arg["id"]))
    assert scopes_of(sub["id"]) == [a]


@test("Evidence with argument_id inherits; explicit scope_id replaces inheritance")
def _():
    a, b = two_scopes()
    issue = j(IBISCreateIssue("placement: ev?", scope_id=a))
    pos = j(IBISAddPosition("p", issue["id"]))
    arg = j(IBISAddArgument("c", supports=pos["id"]))
    ev = j(IBISAddEvidence("e", argument_id=arg["id"]))
    assert ev["scope_source"] == "inherited" and scopes_of(ev["id"]) == [a]
    pos2 = j(IBISAddPosition("p2", issue["id"], scope_id=b))
    assert pos2["scope_source"] == "explicit" and scopes_of(pos2["id"]) == [b]


@test("Sub-issue inherits parent scopes")
def _():
    a, b = two_scopes()
    parent = j(IBISCreateIssue("placement: parent?", scope_id=[a, b]))
    child = j(IBISCreateIssue("placement: child?", parent_issue=parent["id"]))
    assert child["scope_source"] == "inherited"
    assert scopes_of(child["id"]) == sorted([a, b])


@test("DecisionRecord scopes all five scaffold nodes")
def _():
    a, b = two_scopes()
    d = j(DecisionRecord(question="placement: record?", answer="yes",
                         human_statement="placement test statement", scope_id=[a, b]))
    assert d["scope_source"] == "explicit", d
    for k in ("id", "scaffold_issue", "scaffold_position", "scaffold_argument",
              "scaffold_evidence"):
        assert scopes_of(d[k]) == sorted([a, b]), (k, scopes_of(d[k]))


@test("DecisionCreate inherits the rationale Issue's scopes")
def _():
    a, b = two_scopes()
    issue = j(IBISCreateIssue("placement: create?", scope_id=[a, b]))
    pos = j(IBISAddPosition("p", issue["id"]))
    ev = j(IBISAddEvidence("e", scope_id=a))
    j(IBISAddArgument("c", supports=pos["id"], grounds=[ev["id"]], warrant="w"))
    j(IBISResolveIssue(issue["id"], pos["id"]))
    d = j(DecisionCreate(question="q", answer="a", rationale_issue=issue["id"]))
    assert d.get("scope_source") == "inherited", d
    assert scopes_of(d["id"]) == sorted([a, b])


@test("Root node uses the active scope; with none, scope_required and nothing written")
def _():
    _preamble()
    r = j(IBISCreateIssue("placement: active scope?"))
    assert r["scope_source"] == "current" and scopes_of(r["id"]) == [TEST_ACTIVE_SCOPE]
    saved = _server._current_scope_iri
    _server._current_scope_iri = _server._real_current_scope_iri
    old_env = os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    try:
        def counts():
            return {lbl: _raw_query(f"MATCH (n:`{lbl}`) RETURN count(n) AS c")[0]["c"]
                    for lbl in (IBIS_ISSUE, MEMORY_EVIDENCE, MEMORY_DECISION,
                                MEMORY_INTERACTION)}
        before = counts()
        r = j(IBISCreateIssue("placement: nowhere?"))
        assert r.get("error") == "scope_required", r
        ev = j(IBISAddEvidence("nowhere"))
        assert ev.get("error") == "scope_required", ev
        d = j(DecisionRecord(question="placement: nowhere?", answer="no",
                             human_statement="no scope anywhere for this"))
        assert d.get("error") == "scope_required", d
        assert counts() == before, (before, counts())
    finally:
        _server._current_scope_iri = saved
        if old_env is not None:
            os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = old_env


@test("Unknown or non-scope scope_id is not_found and writes nothing")
def _():
    r = j(IBISCreateIssue("placement: bad scope?", scope_id="S-deadbeef"))
    assert r.get("error") == "not_found", r
    rows = _raw_query(f"MATCH (n:`{IBIS_ISSUE}`) WHERE n.`{DCTERMS_DESC}` = $t RETURN n.id AS id",
                      {"t": "placement: bad scope?"})
    assert not rows, rows


@test("A Session id as scope_id is not_found (only scope nodes are scopes)")
def _():
    sess = _resolve_id("session/s-0123456789ac")
    _raw_query(f"MERGE (s:`{MEMORY_SESSION}` {{id: $s}})", {"s": sess})
    r = j(IBISCreateIssue("placement: session scope?", scope_id=sess))
    assert r.get("error") == "not_found", r


@test("DecisionRecord without scope_id uses the active scope on all five nodes")
def _():
    d = j(DecisionRecord(question="placement: active?", answer="yes",
                         human_statement="placement active scope statement"))
    assert d.get("scope_source") == "current", d
    for k in ("id", "scaffold_issue", "scaffold_position", "scaffold_argument",
              "scaffold_evidence"):
        assert scopes_of(d[k]) == [TEST_ACTIVE_SCOPE], (k, scopes_of(d[k]))


@test("A missing anchor is not_found and writes nothing")
def _():
    before = _raw_query(f"MATCH (n:`{IBIS_POSITION}`) RETURN count(n) AS c")[0]["c"]
    r = j(IBISAddPosition("p", "issue/I-0badf00d"))
    assert r.get("error") == "not_found", r
    after = _raw_query(f"MATCH (n:`{IBIS_POSITION}`) RETURN count(n) AS c")[0]["c"]
    assert before == after


@test("Active run scope places a root node in every scope on the contextScope chain")
def _():
    # origin <- run2 <- run1, linked as ProcedureRun links a run to its target
    origin = _resolve_id(j(ScopeCreate(name="placement-origin", kind="feature"))["id"])
    run2 = _resolve_id(j(ScopeCreate(name="run:placement-outer:2026", kind="feature"))["id"])
    run1 = _resolve_id(j(ScopeCreate(name="run:placement-inner:2026", kind="feature"))["id"])
    for a, b in ((run1, run2), (run2, origin)):
        _raw_query(f"MATCH (a {{id: $a}}), (b {{id: $b}}) "
                   f"MERGE (a)-[:`{MEMORY_CONTEXT_SCOPE}`]->(b)", {"a": a, "b": b})
    saved = _server._current_scope_iri
    _server._current_scope_iri = _server._real_current_scope_iri
    old_env = os.environ.get("NEPTUNE_MEMORY_SCOPE_ID")
    os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = run1.rsplit("/", 1)[-1]
    try:
        issue = j(IBISCreateIssue("placement: from a run?"))
        assert issue.get("scope_source") == "current", issue
        assert issue["scope_ids"] == [run1, run2, origin], issue["scope_ids"]
        assert scopes_of(issue["id"]) == sorted([run1, run2, origin]), scopes_of(issue["id"])
        # the thread follows: a Position copies all three
        pos = j(IBISAddPosition("p", issue["id"]))
        assert scopes_of(pos["id"]) == sorted([run1, run2, origin])
        # every scope-walk read from the run reaches the same origin
        assert {run1, run2, origin} <= _server._resolve_walk_scopes(run1, "up")
        d = j(DecisionRecord(question="placement: run decision?", answer="yes",
                             human_statement="placement run scope statement"))
        for k in ("id", "scaffold_issue", "scaffold_position", "scaffold_argument",
                  "scaffold_evidence"):
            assert scopes_of(d[k]) == sorted([run1, run2, origin]), (k, scopes_of(d[k]))
        # a non-run active scope is not expanded
        os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = origin.rsplit("/", 1)[-1]
        plain = j(IBISCreateIssue("placement: plain scope?"))
        assert scopes_of(plain["id"]) == [origin], scopes_of(plain["id"])
    finally:
        _server._current_scope_iri = saved
        if old_env is None:
            os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
        else:
            os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = old_env
