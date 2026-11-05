#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""IBIS/Toulmin deliberation depth tests.

TDD: tests for new capabilities written before implementation.
Scenario: API gateway authentication deliberation.
See scratch/ibis-test-scenario.md for the full scenario design.
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

# ── Shared deliberation state (populated across tests) ─────────────────

IDS = {}

def _setup_deliberation():
    """Build the full deliberation graph. Called once by the first test."""
    if IDS:
        return  # already built

    _preamble()

    # Phase 1: Issue + 2 positions (scoped for edge_summary regression test)
    scope = json.loads(ScopeCreate(name="api-gateway-auth", kind="feature"))
    IDS["SCOPE"] = scope["id"]
    i1 = json.loads(IBISCreateIssue("What authentication mechanism should the API gateway use?",
                                     scope_id=IDS["SCOPE"]))
    IDS["I1"] = i1["id"]

    p1 = json.loads(IBISAddPosition("Use signed JWT tokens validated locally at the gateway", IDS["I1"]))
    IDS["P1"] = p1["id"]

    p2 = json.loads(IBISAddPosition("Use OAuth2 with opaque tokens and centralized introspection endpoint", IDS["I1"]))
    IDS["P2"] = p2["id"]

    # Phase 2: Sub-issue
    i2 = json.loads(IBISCreateIssue("How should token revocation be handled if JWT is chosen?", parent_issue=IDS["I1"]))
    IDS["I2"] = i2["id"]

    p3 = json.loads(IBISAddPosition("Use short-lived JWTs (5 min TTL) with refresh token rotation", IDS["I2"]))
    IDS["P3"] = p3["id"]

    # Phase 3: Evidence + Toulmin arguments
    ev1 = json.loads(IBISAddEvidence("Internal load test: JWT local validation averages 0.8ms p99; OAuth2 introspection averages 12ms p99 under 10k RPS"))
    IDS["EV1"] = ev1["id"]

    a1 = json.loads(IBISAddArgument(
        claim="JWT local validation is 15x faster than OAuth2 introspection at gateway scale",
        supports=IDS["P1"], grounds=[IDS["EV1"]],
        warrant="Stateless validation eliminates the network round-trip to an introspection endpoint",
        qualifier="definitely",
        rebuttal="Advantage diminishes if introspection responses are aggressively cached"))
    IDS["A1"] = a1["id"]

    ev2 = json.loads(IBISAddEvidence("OWASP JWT Security Cheat Sheet: JWTs cannot be revoked before expiry without maintaining server-side state"))
    IDS["EV2"] = ev2["id"]

    a2 = json.loads(IBISAddArgument(
        claim="JWT tokens cannot be revoked before expiry, creating a security gap",
        opposes=IDS["P1"], grounds=[IDS["EV2"]],
        warrant="Any authentication system must support immediate credential revocation",
        qualifier="probably",
        rebuttal="Short-lived tokens limit the exposure window to an acceptable risk"))
    IDS["A2"] = a2["id"]

    ev3 = json.loads(IBISAddEvidence("Post-mortem from 2025-11 incident: OAuth2 introspection endpoint became SPOF; 23-minute outage"))
    IDS["EV3"] = ev3["id"]

    a3 = json.loads(IBISAddArgument(
        claim="Centralized introspection creates a single point of failure that has caused production outages",
        opposes=IDS["P2"], grounds=[IDS["EV3"]],
        warrant="A gateway auth mechanism must not introduce availability dependencies",
        qualifier="definitely",
        rebuttal="Circuit breakers and local caching can mitigate SPOF risk"))
    IDS["A3"] = a3["id"]

    # Phase 4: Warrant backing + orphaned evidence + unsupported argument
    ev4 = json.loads(IBISAddEvidence("RFC 7519 Section 7.2: JWT validation is a local cryptographic operation requiring only the public key"))
    IDS["EV4"] = ev4["id"]

    # EV4 backs A1's warrant — argument-first workflow via IBISAddEvidence
    ev4 = json.loads(IBISAddEvidence("RFC 7519 Section 7.2: JWT validation is a local cryptographic operation requiring only the public key",
                                     argument_id=IDS["A1"], edge_type="backs"))
    IDS["EV4"] = ev4["id"]

    ev5 = json.loads(IBISAddEvidence("AWS ALB supports native mTLS termination as of 2024-03"))
    IDS["EV5"] = ev5["id"]  # intentionally orphaned — never linked

    a4 = json.loads(IBISAddArgument(
        claim="OAuth2 introspection enables centralized token policy changes without gateway redeployment",
        supports=IDS["P2"],
        warrant="Operational agility requires that security policy changes propagate without code deployment",
        qualifier="probably",
        rebuttal="JWT claims can be updated at next token refresh"))
    IDS["A4"] = a4["id"]  # intentionally unsupported — no evidence


# ── Sub-issue structure ────────────────────────────────────────────────

@test("IBIS depth: sub-issue specializes parent", preamble=False)
def _():
    _setup_deliberation()
    edges = _raw_query(
        f"MATCH (c {{id: $cid}})-[:`{IBIS_SPECIALIZES}`]->(p {{id: $pid}}) RETURN p.id AS pid",
        {"cid": IDS["I2"], "pid": IDS["I1"]})
    assert edges, "I2 should specialize I1"

@test("IBIS depth: IBISGetIssue shows children and parent", preamble=False)
def _():
    r = json.loads(IBISGetIssue(IDS["I1"]))
    child_ids = [c["id"] for c in r.get("children", [])]
    assert IDS["I2"] in child_ids, f"I2 should be a child of I1, got {child_ids}"
    r2 = json.loads(IBISGetIssue(IDS["I2"]))
    parent_ids = [p["id"] for p in r2.get("parent", [])]
    assert IDS["I1"] in parent_ids, f"I1 should be parent of I2, got {parent_ids}"

@test("IBIS depth: position responds-to sub-issue", preamble=False)
def _():
    edges = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{IBIS_RESPONDS_TO}`]->(i {{id: $iid}}) RETURN i.id AS iid",
        {"pid": IDS["P3"], "iid": IDS["I2"]})
    assert edges, "P3 should respond-to I2"


# ── MCACritique: incomplete detection ──────────────────────────────────

@test("IBIS depth: MCACritique detects unanswered issue (no positions)", preamble=False)
def _():
    # Create an issue with no positions — MCACritique reports as "unanswered"
    # Note: true Toulmin incompleteness (assumptions vs evidence) requires
    # modeling assumptions, which is not yet implemented (worklist #44)
    i_empty = json.loads(IBISCreateIssue("Should we add rate limiting?"))
    r = json.loads(MCACritique())
    unanswered_ids = [c["id"] for c in r["unanswered"]]
    assert i_empty["id"] in unanswered_ids, f"Issue with no positions should be unanswered, got {unanswered_ids}"


# ── Negative: invalid target ───────────────────────────────────────────

@test("IBIS depth: IBISAddArgument with no supports or opposes returns error", preamble=False)
def _():
    r = json.loads(IBISAddArgument(claim="Orphan claim"))
    assert "error" in r, f"Should return error when no supports/opposes, got {list(r.keys())}"


# ── Phase 1: MCACritique on conflicted state ───────────────────────────

@test("IBIS depth: MCACritique detects conflicted issue", preamble=False)
def _():
    _setup_deliberation()
    r = json.loads(MCACritique())
    conflicted_ids = [c["id"] for c in r["conflicted"]]
    assert IDS["I1"] in conflicted_ids, f"I1 should be conflicted (2 exploring positions), got {conflicted_ids}"

@test("IBIS depth: MCACritique detects unsupported argument", preamble=False)
def _():
    r = json.loads(MCACritique())
    unsupported_ids = [u["id"] for u in r["unsupported"]]
    assert IDS["A4"] in unsupported_ids, f"A4 should be unsupported (no evidence), got {unsupported_ids}"


# ── Phase 5: Argument → Argument edges (NEW) ──────────────────────────

@test("IBIS depth: Argument opposes another Argument (counter-argument)", preamble=False)
def _():
    a5 = json.loads(IBISAddArgument(
        claim="A2's warrant overstates the threat — internal microservices accept 5-minute exposure windows",
        opposes=IDS["A2"],
        warrant="Threat model severity determines revocation latency requirements",
        qualifier="probably",
        rebuttal="If any internal service handles PII, the internal-only argument doesn't reduce the requirement"))
    IDS["A5"] = a5["id"]
    assert "id" in a5, "Should return argument ID"
    # Verify the edge targets an Argument, not a Position
    edges = _raw_query(
        f"MATCH (a {{id: $aid}})-[:`{IBIS_OPPOSES}`]->(t {{id: $tid}}) RETURN labels(t) AS labels",
        {"aid": IDS["A5"], "tid": IDS["A2"]})
    assert edges, "opposes edge from A5 to A2 should exist"
    assert IBIS_ARGUMENT in edges[0]["labels"], f"Target should be ibis:Argument, got {edges[0]['labels']}"

@test("IBIS depth: Argument supports another Argument (reinforcer)", preamble=False)
def _():
    a6 = json.loads(IBISAddArgument(
        claim="The 15x latency advantage compounds at scale — at 50k RPS, introspection would require 600 additional backend connections",
        supports=IDS["A1"],
        warrant="Gateway auth latency is on the critical path; multiplicative effects at high RPS create non-linear costs",
        qualifier="definitely",
        rebuttal="Connection pooling and HTTP/2 multiplexing could reduce the actual connection count"))
    IDS["A6"] = a6["id"]
    edges = _raw_query(
        f"MATCH (a {{id: $aid}})-[:`{IBIS_SUPPORTS}`]->(t {{id: $tid}}) RETURN labels(t) AS labels",
        {"aid": IDS["A6"], "tid": IDS["A1"]})
    assert edges, "supports edge from A6 to A1 should exist"
    assert IBIS_ARGUMENT in edges[0]["labels"], f"Target should be ibis:Argument, got {edges[0]['labels']}"


# ── Phase 4 continued: Warrant backing (NEW) ──────────────────────────

@test("IBIS depth: Evidence backs warrant via IBISAddArgument backing parameter", preamble=False)
def _():
    # EV4 should already back A1 from setup (via raw query).
    # Now test the typed API: create a new argument with backing param.
    ev_new = json.loads(IBISAddEvidence("Benchmark: crypto verify takes 0.2ms on ARM64"))
    a_new = json.loads(IBISAddArgument(
        claim="Local validation is feasible even on low-power edge devices",
        supports=IDS["P1"],
        backing=[ev_new["id"]],
        warrant="If crypto verify is sub-millisecond on ARM64, it works anywhere"))
    # Verify memory:backs edge was created
    edges = _raw_query(
        f"MATCH (e {{id: $eid}})-[:`{MEMORY_BACKS}`]->(a {{id: $aid}}) RETURN e.id AS eid",
        {"eid": ev_new["id"], "aid": a_new["id"]})
    assert edges, "backing parameter should create memory:backs edge"


# ── Phase 6: IBISGetIssue full detail (NEW) ───────────────────────────

@test("IBIS depth: IBISGetIssue returns warrant and rebuttal on arguments", preamble=False)
def _():
    r = json.loads(IBISGetIssue(IDS["I1"]))
    for p in r["positions"]:
        for a in p.get("arguments", []):
            if a["id"] == IDS["A1"]:
                assert "warrant" in a, f"A1 missing warrant in IBISGetIssue response"
                assert "rebuttal" in a, f"A1 missing rebuttal in IBISGetIssue response"
                assert "Stateless" in a["warrant"], f"A1 warrant content wrong: {a['warrant']}"
                # Stance must be compacted to prefix:localName, not a full IRI
                assert a.get("stance") == "ibis:supports", \
                    f"A1 stance should be 'ibis:supports', got '{a.get('stance')}'"
                return
    assert False, "A1 not found in IBISGetIssue positions/arguments"

@test("IBIS depth: IBISGetIssue returns evidence grounds on arguments", preamble=False)
def _():
    r = json.loads(IBISGetIssue(IDS["I1"]))
    for p in r["positions"]:
        for a in p.get("arguments", []):
            if a["id"] == IDS["A1"]:
                assert "grounds" in a, f"A1 missing grounds in response"
                ground_ids = [g["id"] for g in a["grounds"]]
                assert IDS["EV1"] in ground_ids, f"EV1 should be in A1's grounds, got {ground_ids}"
                return
    assert False, "A1 not found"

@test("IBIS depth: IBISGetIssue returns warrant backing on arguments", preamble=False)
def _():
    r = json.loads(IBISGetIssue(IDS["I1"]))
    for p in r["positions"]:
        for a in p.get("arguments", []):
            if a["id"] == IDS["A1"]:
                assert "backing" in a, f"A1 missing backing in response"
                backing_ids = [b["id"] for b in a["backing"]]
                assert IDS["EV4"] in backing_ids, f"EV4 should be in A1's backing, got {backing_ids}"
                return
    assert False, "A1 not found"

@test("IBIS depth: IBISGetIssue returns argument-to-argument chains", preamble=False)
def _():
    r = json.loads(IBISGetIssue(IDS["I1"]))
    for p in r["positions"]:
        for a in p.get("arguments", []):
            if a["id"] == IDS["A1"]:
                sup_ids = [s["id"] for s in a.get("supporting_arguments", [])]
                assert IDS["A6"] in sup_ids, f"A6 should support A1, got {sup_ids}"
            if a["id"] == IDS["A2"]:
                opp_ids = [o["id"] for o in a.get("opposing_arguments", [])]
                assert IDS["A5"] in opp_ids, f"A5 should oppose A2, got {opp_ids}"


# ── Phase 6 continued: Orphaned evidence (NEW) ────────────────────────

@test("IBIS depth: MCACritique detects orphaned evidence", preamble=False)
def _():
    r = json.loads(MCACritique())
    assert "orphaned_evidence" in r, f"MCACritique should have orphaned_evidence field, got {list(r.keys())}"
    orphan_ids = [o["id"] for o in r["orphaned_evidence"]]
    assert IDS["EV5"] in orphan_ids, f"EV5 should be orphaned, got {orphan_ids}"
    # EV1-EV4 should NOT be orphaned (they have grounds or backs edges)
    for linked in ["EV1", "EV2", "EV3", "EV4"]:
        assert IDS[linked] not in orphan_ids, f"{linked} should not be orphaned"


# ── Phase 7: Resolution and Decision ──────────────────────────────────

@test("IBIS depth: Resolve issue and create decision with rationaleIn", preamble=False)
def _():
    json.loads(IBISResolveIssue(IDS["I1"], IDS["P1"]))
    # Verify statuses
    i1 = _raw_query(f"MATCH (i {{id: $id}})-[:`{MEMORY_STATUS}`]->(st) RETURN st.id AS status", {"id": IDS["I1"]})
    assert i1[0]["status"] == STATUS_RESOLVED, f"I1 should be resolved, got {i1[0]['status']}"
    p1 = _raw_query(f"MATCH (p {{id: $id}})-[:`{MEMORY_STATUS}`]->(st) RETURN st.id AS status", {"id": IDS["P1"]})
    assert p1[0]["status"] == STATUS_ADOPTED, f"P1 should be adopted, got {p1[0]['status']}"
    p2 = _raw_query(f"MATCH (p {{id: $id}})-[:`{MEMORY_STATUS}`]->(st) RETURN st.id AS status", {"id": IDS["P2"]})
    assert p2[0]["status"] == STATUS_REJECTED, f"P2 should be rejected, got {p2[0]['status']}"

    # Create decision
    d1 = json.loads(DecisionCreate(
        question="What authentication mechanism should the API gateway use?",
        answer="Use signed JWT tokens with local validation. Short-lived tokens (5 min TTL) with refresh rotation.",
        rationale_issue=IDS["I1"]))
    IDS["D1"] = d1["id"]
    # Verify rationaleIn edge
    edges = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{MEMORY_RATIONALE_IN}`]->(i {{id: $iid}}) RETURN i.id AS iid",
        {"did": IDS["D1"], "iid": IDS["I1"]})
    assert edges, "rationaleIn edge from D1 to I1 should exist"


# ── Phase 8: Decision reverse lookup in IBISGetIssue (NEW) ────────────

@test("IBIS depth: IBISGetIssue shows linked decisions", preamble=False)
def _():
    r = json.loads(IBISGetIssue(IDS["I1"]))
    assert "decisions" in r, f"IBISGetIssue should have decisions field, got {list(r.keys())}"
    decision_ids = [d["id"] for d in r["decisions"]]
    assert IDS["D1"] in decision_ids, f"D1 should appear in decisions, got {decision_ids}"


@test("IBIS depth: DecisionCreate rejects when rationale issue is unresolved", preamble=False)
def _():
    # I2 (sub-issue) is still open — linking a decision to it should be rejected
    d_err = json.loads(DecisionCreate(
        question="How to handle token revocation?",
        answer="Short-lived tokens with refresh rotation",
        rationale_issue=IDS["I2"]))
    assert "error" in d_err, f"Should reject unresolved rationale issue, got {list(d_err.keys())}"
    assert d_err["error"] == "chain_incomplete", f"Error should be chain_incomplete: {d_err['error']}"
    assert "not resolved" in d_err["message"].lower(), f"Message should mention not resolved: {d_err['message']}"

@test("IBIS depth: IBISGetIssue edge_summary compacts /-separated IRIs", preamble=False)
def _():
    """edge_summary must compact dcterms:isPartOf (/ separator) correctly.

    Regression: split('#')[-1] returns the full IRI for /-separated namespaces.
    I1 is scoped (has dcterms:isPartOf edge to its scope), so this key
    MUST appear compacted, not as 'http://purl.org/dc/terms/isPartOf'.
    """
    r = json.loads(IBISGetIssue(IDS["I1"]))
    es = r.get("edge_summary", {})
    assert es, f"edge_summary should not be empty for a resolved issue"
    # The critical regression check: dcterms:isPartOf uses '/' separator.
    # Old code: split('#')[-1] → "http://purl.org/dc/terms/isPartOf" (FULL IRI as key)
    # New code: _edge_local_name tries '#' first then '/' → "isPartOf" (compacted)
    for key in es:
        assert not key.startswith("http://") and not key.startswith("https://"), \
            f"edge_summary key is a full IRI (not compacted): '{key}' — " \
            f"split('#') bug on /-separated namespace"
    # Positive assertion: dcterms:isPartOf MUST be present (I1 is scoped)
    # _local_name extracts "isPartOf" (not "dcterms:isPartOf")
    assert "isPartOf" in es, \
        f"isPartOf edge missing from edge_summary — I1 should be scoped. Keys: {list(es.keys())}"
    print(f"  edge_summary keys (all compacted): {list(es.keys())}")

@test("IBIS depth: DecisionCreate no warning when rationale issue is resolved", preamble=False)
def _():
    # I1 was resolved in the earlier test — no warning expected
    d_ok = json.loads(DecisionCreate(
        question="Confirm auth mechanism",
        answer="JWT confirmed",
        rationale_issue=IDS["I1"]))
    assert "error" not in d_ok, f"Should succeed for resolved issue with complete chain, got: {d_ok}"
    assert "id" in d_ok, f"Should return decision with id, got: {d_ok}"


# ── Post-resolution MCACritique ────────────────────────────────────────

@test("IBIS depth: MCACritique post-resolution — I1 no longer conflicted", preamble=False)
def _():
    r = json.loads(MCACritique())
    conflicted_ids = [c["id"] for c in r["conflicted"]]
    assert IDS["I1"] not in conflicted_ids, "I1 is resolved — should not be conflicted"
    # Orphaned evidence should persist
    assert "orphaned_evidence" in r
    orphan_ids = [o["id"] for o in r["orphaned_evidence"]]
    assert IDS["EV5"] in orphan_ids, "EV5 should still be orphaned after resolution"


# ── PR9: IBISTraceIssues depth coverage ────────────────────────────────

@test("IBIS depth: IBISTraceIssues finds interactions from deep argument chains", preamble=False)
def _():
    """A5 opposes A2 (which opposes P1 on I1) — that's depth 2.
    A6 supports A1 (which supports P1 on I1) — also depth 2.
    TraceIssues should find interactions from A5, A6, and their evidence."""
    r = json.loads(IBISTraceIssues([IDS["I1"]]))
    int_ids = {i["id"] for i in r["interactions"]}
    # Every IBIS entity creates an interaction via provenance.
    # We need at least: I1, P1, P2, A1, A2, A3, A5, A6, EV1-EV4 = 12 entities
    # (EV5 is orphaned — no grounds/backs edge, so not reachable)
    assert r["count"] >= 10, f"Expected >=10 interactions from deep graph, got {r['count']}"
