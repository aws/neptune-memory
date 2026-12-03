#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decision Provenance Enforcement tests.

Tests DecisionRecord (atomic scaffold) and DecisionCreate (IBIS chain validation).
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

def _test_scope():
    return json.loads(ScopeCreate('test-scope-decision-provenance', kind='project'))['id']


# ---------------------------------------------------------------------------
# DecisionRecord — success cases
# ---------------------------------------------------------------------------

@test("DecisionRecord: creates Decision + full IBIS scaffold atomically")
def _():
    scope = json.loads(ScopeCreate(name="dr-test", kind="project"))
    sid = scope["id"]
    raw = DecisionRecord(
        question="Which DB?",
        answer="PostgreSQL",
        human_statement="We should use PostgreSQL because it handles our query patterns well",
        scope_id=sid)
    r = json.loads(raw)
    # Must have all scaffold IDs
    assert "id" in r, f"Missing decision id: {r}"
    assert r["id"].startswith(IRI_BASE), f"Decision IRI wrong base: {r['id']}"
    assert "scaffold_issue" in r, f"Missing scaffold_issue: {r}"
    assert "scaffold_position" in r, f"Missing scaffold_position: {r}"
    assert "scaffold_argument" in r, f"Missing scaffold_argument: {r}"
    assert "scaffold_evidence" in r, f"Missing scaffold_evidence: {r}"
    assert "interaction" in r, f"Missing interaction: {r}"
    assert r["question"] == "Which DB?"
    assert r["answer"] == "PostgreSQL"

    # Verify entities exist in graph
    for key in ["id", "scaffold_issue", "scaffold_position", "scaffold_argument", "scaffold_evidence"]:
        _assert_ia(r[key])

    # Verify edge: Decision -[rationaleIn]-> Issue
    rows = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{MEMORY_RATIONALE_IN}`]->(i {{id: $iid}}) RETURN i.id AS id",
        {"did": r["id"], "iid": r["scaffold_issue"]})
    assert rows, "Missing rationaleIn edge"

    # Verify edge: Evidence -[grounds]-> Argument
    rows = _raw_query(
        f"MATCH (ev {{id: $evid}})-[:`{MEMORY_GROUNDS}`]->(a {{id: $aid}}) RETURN a.id AS id",
        {"evid": r["scaffold_evidence"], "aid": r["scaffold_argument"]})
    assert rows, "Missing grounds edge"

    # Verify edge: Argument -[supports]-> Position
    rows = _raw_query(
        f"MATCH (a {{id: $aid}})-[:`{IBIS_SUPPORTS}`]->(p {{id: $pid}}) RETURN p.id AS id",
        {"aid": r["scaffold_argument"], "pid": r["scaffold_position"]})
    assert rows, "Missing supports edge"

    # Verify edge: Position -[responds-to]-> Issue
    rows = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{IBIS_RESPONDS_TO}`]->(i {{id: $iid}}) RETURN i.id AS id",
        {"pid": r["scaffold_position"], "iid": r["scaffold_issue"]})
    assert rows, "Missing responds-to edge"

    # Verify status: Issue=resolved, Position=adopted, Decision=active
    for entity_id, expected_status in [
        (r["scaffold_issue"], STATUS_RESOLVED),
        (r["scaffold_position"], STATUS_ADOPTED),
        (r["id"], STATUS_ACTIVE),
    ]:
        rows = _raw_query(
            f"MATCH (n {{id: $nid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS status",
            {"nid": entity_id})
        assert rows, f"No status edge for {entity_id}"
        assert rows[0]["status"] == expected_status, \
            f"Wrong status for {entity_id}: {rows[0]['status']} (expected {expected_status})"

    # Verify scope membership (Decision + Issue in scope)
    for entity_id in [r["id"], r["scaffold_issue"]]:
        rows = _raw_query(
            f"MATCH (n {{id: $nid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id AS id",
            {"nid": entity_id, "sid": scope["id"]})
        assert rows, f"Missing scope membership for {entity_id}"


@test("DecisionRecord: Argument has correct Toulmin properties")
def _():
    raw = DecisionRecord(
        question="Auth approach?",
        answer="JWT with RS256",
        human_statement="We'll use JWT with RS256 signing for the API auth")
    r = json.loads(raw)
    # Verify argument properties
    rows = _raw_query(
        f"MATCH (a {{id: $aid}}) RETURN "
        f"a.`{MEMORY_CLAIM}` AS claim, "
        f"a.`{MEMORY_WARRANT}` AS warrant, "
        f"a.`{MEMORY_QUALIFIER}` AS qualifier, "
        f"a.`{MEMORY_REBUTTAL}` AS rebuttal",
        {"aid": r["scaffold_argument"]})
    assert rows, "Argument node not found"
    a = rows[0]
    assert "adopted decision outcome" in a["claim"], f"Bad claim: {a['claim']}"
    assert "authorized decision-maker" in a["warrant"], f"Bad warrant: {a['warrant']}"
    assert a["qualifier"] == "presumptively", f"Bad qualifier: {a['qualifier']}"
    assert "revised or superseded" in a["rebuttal"], f"Bad rebuttal: {a['rebuttal']}"


@test("DecisionRecord: Evidence contains human_statement verbatim")
def _():
    statement = "I've decided we should go with DynamoDB for the session store"
    raw = DecisionRecord(
        question="Session store?",
        answer="DynamoDB",
        human_statement=statement)
    r = json.loads(raw)
    rows = _raw_query(
        f"MATCH (ev {{id: $evid}}) RETURN ev.`{DCTERMS_DESC}` AS desc",
        {"evid": r["scaffold_evidence"]})
    assert rows[0]["desc"] == statement, f"Evidence text mismatch: {rows[0]['desc']}"


@test("DecisionRecord: precedent edge created when specified")
def _():
    # Create first decision
    r1 = json.loads(DecisionRecord(
        question="First?", answer="Yes",
        human_statement="Let's start with this approach for now"))
    # Create second with precedent
    r2 = json.loads(DecisionRecord(
        question="Second?", answer="Also yes",
        human_statement="Following the same pattern we established before",
        precedent=r1["id"]))
    rows = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{MEMORY_PRECEDED_BY}`]->(p {{id: $pid}}) RETURN p.id AS id",
        {"did": r2["id"], "pid": r1["id"]})
    assert rows, "Missing precededBy edge"


# ---------------------------------------------------------------------------
# DecisionRecord — validation / rejection cases
# ---------------------------------------------------------------------------

@test("DecisionRecord: rejects empty question")
def _():
    raw = DecisionRecord(question="", answer="JWT", human_statement="Use JWT for auth tokens")
    r = json.loads(raw)
    assert r["error"] == "invalid_input", f"Expected invalid_input: {r}"


@test("DecisionRecord: rejects empty answer")
def _():
    raw = DecisionRecord(question="Auth?", answer="", human_statement="Use JWT for auth tokens")
    r = json.loads(raw)
    assert r["error"] == "invalid_input", f"Expected invalid_input: {r}"


@test("DecisionRecord: rejects short human_statement (< 10 chars)")
def _():
    raw = DecisionRecord(question="Auth?", answer="JWT", human_statement="Use JWT")
    r = json.loads(raw)
    assert r["error"] == "invalid_input", f"Expected invalid_input: {r}"
    assert "10 char" in r["message"], f"Expected mention of 10 chars: {r['message']}"


@test("DecisionRecord: rejects nonexistent scope", preamble=False)
def _():
    raw = DecisionRecord(
        question="Q?", answer="A",
        human_statement="Decided to go with option A for this",
        scope_id="S-00000000")
    r = json.loads(raw)
    assert r["error"] == "not_found", f"Expected not_found: {r}"


@test("DecisionRecord: rejects nonexistent precedent", preamble=False)
def _():
    raw = DecisionRecord(
        question="Q?", answer="A",
        human_statement="Decided for precedent test",
        precedent="D-00000000")
    r = json.loads(raw)
    assert r["error"] == "not_found", f"Expected not_found: {r}"
    assert "precedent" in r["message"].lower(), f"Should mention precedent: {r['message']}"


@test("DecisionRecord: rejects nonexistent overrides", preamble=False)
def _():
    raw = DecisionRecord(
        question="Q?", answer="A",
        human_statement="Decided for overrides test",
        overrides="CN-00000000")
    r = json.loads(raw)
    assert r["error"] == "not_found", f"Expected not_found: {r}"
    assert "constraint" in r["message"].lower(), f"Should mention constraint: {r['message']}"


# ---------------------------------------------------------------------------
# DecisionCreate — chain validation
# ---------------------------------------------------------------------------

@test("DecisionCreate: rejects bare call (no rationale_issue)")
def _():
    raw = DecisionCreate(question="Auth?", answer="JWT", rationale_issue="")
    r = json.loads(raw)
    assert r["error"] == "rationale_required", f"Expected rationale_required: {r}"
    assert "DecisionRecord" in r["message"], f"Should mention DecisionRecord: {r['message']}"


@test("DecisionCreate: rejects empty question", preamble=False)
def _():
    raw = DecisionCreate(question="", answer="JWT", rationale_issue="I-00000000")
    r = json.loads(raw)
    assert r["error"] == "invalid_input", f"Expected invalid_input: {r}"


@test("DecisionCreate: rejects empty answer", preamble=False)
def _():
    raw = DecisionCreate(question="Auth?", answer="", rationale_issue="I-00000000")
    r = json.loads(raw)
    assert r["error"] == "invalid_input", f"Expected invalid_input: {r}"


@test("DecisionCreate: rejects nonexistent issue")
def _():
    raw = DecisionCreate(question="Auth?", answer="JWT", rationale_issue="I-00000000")
    r = json.loads(raw)
    assert r["error"] == "chain_incomplete", f"Expected chain_incomplete: {r}"
    assert "not found" in r["message"].lower(), f"Should say not found: {r['message']}"


@test("DecisionCreate: rejects non-Issue entity as rationale_issue")
def _():
    # Create a task and try to use it as rationale_issue
    task = json.loads(TaskCreate(title="Not an issue", scope_id=_test_scope()))
    raw = DecisionCreate(question="Auth?", answer="JWT", rationale_issue=task["id"])
    r = json.loads(raw)
    assert r["error"] == "chain_incomplete", f"Expected chain_incomplete: {r}"
    assert "not found" in r["message"].lower(), f"Should say not found: {r['message']}"


@test("DecisionCreate: rejects unresolved issue")
def _():
    # Create an open issue (not resolved)
    iss = json.loads(IBISCreateIssue(text="Open question?"))
    raw = DecisionCreate(question="Auth?", answer="JWT", rationale_issue=iss["id"])
    r = json.loads(raw)
    assert r["error"] == "chain_incomplete", f"Expected chain_incomplete: {r}"
    assert "not resolved" in r["message"].lower(), f"Should mention not resolved: {r['message']}"


@test("DecisionCreate: rejects resolved issue with no adopted position")
def _():
    # Build a complete chain (so nothing else fails first), then remove position status
    iss = json.loads(IBISCreateIssue(text="Which cache?"))
    pos = json.loads(IBISAddPosition(text="Redis", addresses=iss["id"]))
    ev = json.loads(IBISAddEvidence(summary="Redis handles 100k ops/s"))
    arg = json.loads(IBISAddArgument(
        claim="Redis is fast enough",
        supports=pos["id"],
        warrant="Benchmark data demonstrates adequate throughput",
        grounds=[ev["id"]]))
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])
    # Now remove the position's adopted status edge to simulate broken state
    _raw_query(
        f"MATCH (p {{id: $pid}})-[r:`{MEMORY_STATUS}`]->() DELETE r",
        {"pid": pos["id"]})
    raw = DecisionCreate(question="Cache?", answer="Redis", rationale_issue=iss["id"])
    r = json.loads(raw)
    assert r["error"] == "chain_incomplete", f"Expected chain_incomplete: {r}"
    assert "position" in r["message"].lower(), f"Should mention position: {r['message']}"


@test("DecisionCreate: rejects when argument has no warrant")
def _():
    iss = json.loads(IBISCreateIssue(text="Which queue?"))
    pos = json.loads(IBISAddPosition(text="SQS", addresses=iss["id"]))
    # Argument with empty warrant
    arg = json.loads(IBISAddArgument(claim="SQS is good", supports=pos["id"], warrant=""))
    ev = json.loads(IBISAddEvidence(summary="SQS handles 10k msgs/s", argument_id=arg["id"]))
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])
    raw = DecisionCreate(question="Queue?", answer="SQS", rationale_issue=iss["id"])
    r = json.loads(raw)
    assert r["error"] == "chain_incomplete", f"Expected chain_incomplete: {r}"
    assert "warrant" in r["message"].lower(), f"Should mention warrant: {r['message']}"


@test("DecisionCreate: rejects when argument has no grounds evidence")
def _():
    iss = json.loads(IBISCreateIssue(text="Which runtime?"))
    pos = json.loads(IBISAddPosition(text="Python 3.12", addresses=iss["id"]))
    # Argument with warrant but no evidence
    arg = json.loads(IBISAddArgument(
        claim="Python 3.12 is fastest",
        supports=pos["id"],
        warrant="Benchmark data shows 2x improvement"))
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])
    raw = DecisionCreate(question="Runtime?", answer="Python 3.12", rationale_issue=iss["id"])
    r = json.loads(raw)
    assert r["error"] == "chain_incomplete", f"Expected chain_incomplete: {r}"
    assert "grounds" in r["message"].lower(), f"Should mention grounds: {r['message']}"


@test("DecisionCreate: rejects nonexistent scope_id")
def _():
    # Build a valid chain, but pass a bad scope
    iss = json.loads(IBISCreateIssue(text="Scope test?"))
    pos = json.loads(IBISAddPosition(text="Option A", addresses=iss["id"]))
    ev = json.loads(IBISAddEvidence(summary="Evidence for scope test"))
    IBISAddArgument(claim="A is correct", supports=pos["id"],
                    warrant="Data supports this", grounds=[ev["id"]])
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])
    raw = DecisionCreate(question="Scope?", answer="A",
                         rationale_issue=iss["id"], scope_id="S-00000000")
    r = json.loads(raw)
    assert r["error"] == "not_found", f"Expected not_found: {r}"


@test("DecisionCreate: rejects nonexistent precedent")
def _():
    # Build a valid chain, but pass a bad precedent
    iss = json.loads(IBISCreateIssue(text="Precedent test?"))
    pos = json.loads(IBISAddPosition(text="Option B", addresses=iss["id"]))
    ev = json.loads(IBISAddEvidence(summary="Evidence for precedent test"))
    IBISAddArgument(claim="B is correct", supports=pos["id"],
                    warrant="Data supports B", grounds=[ev["id"]])
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])
    raw = DecisionCreate(question="Prec?", answer="B",
                         rationale_issue=iss["id"], precedent="D-00000000")
    r = json.loads(raw)
    assert r["error"] == "not_found", f"Expected not_found: {r}"
    assert "precedent" in r["message"].lower(), f"Should mention precedent: {r['message']}"


@test("DecisionCreate: rejects nonexistent overrides")
def _():
    iss = json.loads(IBISCreateIssue(text="Overrides test?"))
    pos = json.loads(IBISAddPosition(text="Option C", addresses=iss["id"]))
    ev = json.loads(IBISAddEvidence(summary="Evidence for overrides test"))
    IBISAddArgument(claim="C is correct", supports=pos["id"],
                    warrant="Data supports C", grounds=[ev["id"]])
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])
    raw = DecisionCreate(question="Over?", answer="C",
                         rationale_issue=iss["id"], overrides="CN-00000000")
    r = json.loads(raw)
    assert r["error"] == "not_found", f"Expected not_found: {r}"
    assert "constraint" in r["message"].lower(), f"Should mention constraint: {r['message']}"


@test("DecisionCreate: succeeds with approved_by parameter")
def _():
    iss = json.loads(IBISCreateIssue(text="Approval test?"))
    pos = json.loads(IBISAddPosition(text="Approved option", addresses=iss["id"]))
    ev = json.loads(IBISAddEvidence(summary="Evidence for approval test"))
    IBISAddArgument(claim="Option approved", supports=pos["id"],
                    warrant="Manager signed off", grounds=[ev["id"]])
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])
    raw = DecisionCreate(question="Approved?", answer="Yes",
                         rationale_issue=iss["id"], approved_by="alice@example.com")
    r = json.loads(raw)
    assert "error" not in r, f"Unexpected error: {r}"
    assert r["id"].startswith(IRI_BASE), f"Bad IRI: {r['id']}"


def _resolved_chain(text):
    iss = json.loads(IBISCreateIssue(text=text))
    pos = json.loads(IBISAddPosition(text="Chosen option", addresses=iss["id"]))
    ev = json.loads(IBISAddEvidence(summary=f"Evidence for {text}"))
    IBISAddArgument(claim="Chosen", supports=pos["id"], warrant="It is", grounds=[ev["id"]])
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])
    return iss["id"]


@test("DecisionCreate: attributed_to writes prov:wasAttributedTo to an existing person")
def _():
    iid = _resolved_chain("Attribution test?")
    person = json.loads(ActorCreate(kind="person", name="Attr Tester", login="attrtest096"))
    r = json.loads(DecisionCreate(question="Attributed?", answer="Yes", rationale_issue=iid,
                                  attributed_to=person["id"]))
    assert "error" not in r, f"Unexpected error: {r}"
    rows = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{PROV_ATTRIBUTED_TO}`]->(p) RETURN p.id AS id",
        {"did": r["id"]})
    assert [x["id"] for x in rows] == [person["id"]], rows


@test("DecisionCreate: attributed_to must name an existing actor")
def _():
    iid = _resolved_chain("Attribution refusal test?")
    r = json.loads(DecisionCreate(question="Attributed?", answer="Yes", rationale_issue=iid,
                                  attributed_to="actor/U-00000000"))
    assert r["error"] == "not_found", r
    # An existing node that is not an actor is refused too, and no Decision
    # is created for the issue.
    r = json.loads(DecisionCreate(question="Attributed?", answer="Yes", rationale_issue=iid,
                                  attributed_to=iid))
    assert r["error"] == "not_found", r
    rows = _raw_query(f"MATCH (d)-[:`{MEMORY_RATIONALE_IN}`]->(i {{id: $iid}}) RETURN d.id AS id",
                      {"iid": iid})
    assert rows == [], rows


@test("DecisionCreate: succeeds with complete IBIS chain")
def _():
    # Build complete chain: Issue -> Position -> Argument (with warrant) -> Evidence (via grounds)
    iss = json.loads(IBISCreateIssue(text="Which DB engine?"))
    pos = json.loads(IBISAddPosition(text="Aurora PostgreSQL", addresses=iss["id"]))
    ev = json.loads(IBISAddEvidence(summary="Aurora handles 5x throughput of standard PG"))
    arg = json.loads(IBISAddArgument(
        claim="Aurora PostgreSQL provides required throughput",
        supports=pos["id"],
        warrant="Production workload requires 50k TPS; Aurora benchmarks show 60k TPS sustained",
        grounds=[ev["id"]]))
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])

    raw = DecisionCreate(
        question="Database engine?",
        answer="Aurora PostgreSQL",
        rationale_issue=iss["id"])
    r = json.loads(raw)
    assert "error" not in r, f"Unexpected error: {r}"
    assert r["id"].startswith(IRI_BASE), f"Bad IRI: {r['id']}"
    _assert_ia(r["id"])

    # Verify rationaleIn edge
    rows = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{MEMORY_RATIONALE_IN}`]->(i {{id: $iid}}) RETURN i.id AS id",
        {"did": r["id"], "iid": iss["id"]})
    assert rows, "Missing rationaleIn edge on DecisionCreate result"


@test("DecisionCreate: succeeds with scope_id, precedent, and overrides")
def _():
    """Verify all optional edge parameters on a successful DecisionCreate."""
    scope = json.loads(ScopeCreate(name="dc-edges-test", kind="project"))

    # First decision (to serve as precedent AND as source for constraint)
    iss1 = json.loads(IBISCreateIssue(text="Primary DB?"))
    pos1 = json.loads(IBISAddPosition(text="PostgreSQL", addresses=iss1["id"]))
    ev1 = json.loads(IBISAddEvidence(summary="PG handles our OLTP workload"))
    IBISAddArgument(claim="PG is proven", supports=pos1["id"],
                    warrant="10 years of production use at scale", grounds=[ev1["id"]])
    IBISResolveIssue(issue_id=iss1["id"], adopted_position=pos1["id"])
    d1 = json.loads(DecisionCreate(question="Primary DB?", answer="PostgreSQL",
                                   rationale_issue=iss1["id"]))

    constraint = json.loads(ConstraintAdd(text="Must use relational DB",
                                          source_decision=d1["id"], scope_id=scope["id"]))

    # Second decision with all optional edges
    iss2 = json.loads(IBISCreateIssue(text="Cache layer DB?"))
    pos2 = json.loads(IBISAddPosition(text="Redis", addresses=iss2["id"]))
    ev2 = json.loads(IBISAddEvidence(summary="Redis sub-ms latency at 100k ops/s"))
    IBISAddArgument(claim="Redis meets SLA", supports=pos2["id"],
                    warrant="SLA requires <5ms p99", grounds=[ev2["id"]])
    IBISResolveIssue(issue_id=iss2["id"], adopted_position=pos2["id"])

    raw = DecisionCreate(
        question="Cache layer?",
        answer="Redis",
        rationale_issue=iss2["id"],
        scope_id=scope["id"],
        precedent=d1["id"],
        overrides=constraint["id"])
    r = json.loads(raw)
    assert "error" not in r, f"Unexpected error: {r}"

    # Verify scope membership
    rows = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN s.id AS id",
        {"did": r["id"], "sid": scope["id"]})
    assert rows, "Missing scope edge"

    # Verify precedent edge
    rows = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{MEMORY_PRECEDED_BY}`]->(p {{id: $pid}}) RETURN p.id AS id",
        {"did": r["id"], "pid": d1["id"]})
    assert rows, "Missing precedent edge"

    # Verify overrides edge
    rows = _raw_query(
        f"MATCH (d {{id: $did}})-[:`{MEMORY_OVERRIDES}`]->(c {{id: $cid}}) RETURN c.id AS id",
        {"did": r["id"], "cid": constraint["id"]})
    assert rows, "Missing overrides edge"


@test("DecisionCreate: succeeds when ONE argument is complete (others incomplete)")
def _():
    # One incomplete argument (no warrant), one complete
    iss = json.loads(IBISCreateIssue(text="Which cache layer?"))
    pos = json.loads(IBISAddPosition(text="ElastiCache Redis", addresses=iss["id"]))
    # Incomplete arg (no warrant)
    IBISAddArgument(claim="Redis is popular", supports=pos["id"], warrant="")
    # Complete arg
    ev = json.loads(IBISAddEvidence(summary="Redis cluster handles 100k ops/s at <1ms p99"))
    arg2 = json.loads(IBISAddArgument(
        claim="Redis meets latency SLA",
        supports=pos["id"],
        warrant="SLA requires <5ms p99 at 50k ops/s; Redis benchmarks show <1ms at 100k",
        grounds=[ev["id"]]))
    IBISResolveIssue(issue_id=iss["id"], adopted_position=pos["id"])

    raw = DecisionCreate(
        question="Cache layer?",
        answer="ElastiCache Redis",
        rationale_issue=iss["id"])
    r = json.loads(raw)
    assert "error" not in r, f"Unexpected error: {r}"


# ---------------------------------------------------------------------------
# DecisionRecord — field length boundary tests
# ---------------------------------------------------------------------------

@test("DecisionRecord: accepts field at 50000 char boundary")
def _():
    long_statement = "x" * 50_000
    raw = DecisionRecord(
        question="Q?",
        answer="A",
        human_statement=long_statement)
    r = json.loads(raw)
    assert "error" not in r, f"Should accept 50k chars: {r}"
    assert "id" in r and r["id"].startswith(IRI_BASE), f"Should return valid id: {r}"


@test("DecisionRecord: rejects field exceeding 50000 chars")
def _():
    long_statement = "x" * 50_001
    raw = DecisionRecord(
        question="Q?",
        answer="A",
        human_statement=long_statement)
    r = json.loads(raw)
    assert r["error"] == "invalid_input", f"Should reject >50k chars: {r}"


@test("DecisionRecord: accepts exactly 10-char human_statement", preamble=False)
def _():
    raw = DecisionRecord(question="Q?", answer="A", human_statement="1234567890")
    r = json.loads(raw)
    assert "error" not in r, f"Should accept exactly 10 chars: {r}"
    assert "id" in r and r["id"].startswith(IRI_BASE), f"Should return valid id: {r}"


@test("DecisionRecord: rejects question exceeding 50000 chars", preamble=False)
def _():
    raw = DecisionRecord(question="x" * 50_001, answer="A", human_statement="This is valid input")
    r = json.loads(raw)
    assert r["error"] == "invalid_input", f"Should reject >50k question: {r}"


@test("DecisionRecord: rejects approved_by exceeding 50000 chars", preamble=False)
def _():
    raw = DecisionRecord(question="Q?", answer="A", human_statement="This is valid input",
                         approved_by="x" * 50_001)
    r = json.loads(raw)
    assert r["error"] == "invalid_input", f"Should reject >50k approved_by: {r}"


# ---------------------------------------------------------------------------
# DecisionRecord → DecisionCreate cross-validation
# ---------------------------------------------------------------------------

@test("DecisionRecord scaffold passes DecisionCreate validation")
def _():
    """The scaffold created by DecisionRecord should satisfy DecisionCreate's
    6-step validation if someone queries the same Issue."""
    r1 = json.loads(DecisionRecord(
        question="API protocol?",
        answer="gRPC",
        human_statement="We're going with gRPC for internal service communication"))

    # Now try DecisionCreate with the scaffold's Issue
    raw = DecisionCreate(
        question="API protocol confirmation?",
        answer="gRPC confirmed",
        rationale_issue=r1["scaffold_issue"])
    r2 = json.loads(raw)
    assert "error" not in r2, f"Scaffold should satisfy validation: {r2}"


@test("DecisionRecord: no session (non-agent process) commits without a false 'partial creation'")
def _():
    # _create_interaction_deferred returns None with no session; that id
    # must not be counted in the post-commit check.
    import neptune_memory.graph as _g
    orig = _g._get_session_id
    _g._get_session_id = lambda: None
    try:
        r = json.loads(DecisionRecord(
            question="No-session decision?",
            answer="Recorded",
            human_statement="We decide this from a process with no session"))
    finally:
        _g._get_session_id = orig
    assert "error" not in r, f"no-session DecisionRecord must succeed: {r}"
    for key in ["id", "scaffold_issue", "scaffold_position", "scaffold_argument", "scaffold_evidence"]:
        rows = _raw_query("MATCH (n {id: $id}) RETURN n.id AS id", {"id": r[key]})
        assert rows, f"{key} {r[key]} not in graph"
    assert not r.get("interaction"), f"no session: no Interaction expected: {r}"


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    pass  # tests run at import time via @test decorator
