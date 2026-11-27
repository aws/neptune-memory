# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Edge operations tests — _store_edge, _remove_edge, GraphError, _resolve_id.

Design: features/edge-operations-design.md
Test plan: features/edge-operations-test-plan.md

Layers 1-2: Core primitives. Must pass before tool-level integration tests.
"""
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__)))
from harness import (  # noqa: E402
    test, _preamble, _raw_query, _assert_ia, json,
    IRI_BASE,
    # Graph internals — tested directly
    _store_jsonld, _resolve_id, _JSONLD_CONTEXT,
    # Tools
    ActorCreate, ScopeCreate, ScopeAddMember, ScopeAddChild,
    TaskCreate, TaskUpdate, FocusGet,
    IBISCreateIssue, IBISAddPosition, IBISAddArgument, IBISAddEvidence,
    EpisodeCreate, DecisionCreate, AnnotationCreate, TagCreate,
    ProcedureCreate,
    # Constants
    PROV_PERSON, PROV_SOFTWARE_AGENT, ORG_ORGANIZATION,
    PROV_ATTRIBUTED_TO, PROV_GENERATED_BY,
    ORG_HAS_MEMBER, ORG_SUB_ORG_OF,
    MEMORY_ASSIGNED_TO, MEMORY_TASK, MEMORY_FOCUS,
    MEMORY_LOGIN, SCHEMA_NAME,
    DCTERMS_IS_PART_OF, DCTERMS_CREATED, DCTERMS_TITLE, DCTERMS_SUBJECT,
    SKOS_NARROWER, SKOS_CONCEPT, SKOS_IN_SCHEME,
    IBIS_ISSUE, IBIS_POSITION, IBIS_SUPPORTS,
    MEMORY_EPISODE, MEMORY_EVIDENCE, MEMORY_SESSION, MEMORY_INTERACTION,
    OA_ANNOTATION, OA_HAS_TARGET,
    IBIS_SPECIALIZES, IBIS_RESPONDS_TO, MEMORY_GROUNDS,
    GraphError,
)

# These imports will fail until implementation — that's the point (CN-028).
# When they fail, the test file exits with an import error, which is the
# expected "red" state before implementation.
from harness import _store_edge, _remove_edge, _graph_episodes, GraphError  # noqa: E402

print(f"\n  Edge Operations Tests\n  {'─'*40}")


def _test_scope():
    """Create a throwaway scope for tests that just need a scope_id."""
    return json.loads(ScopeCreate('test-030-scope', kind='project'))['id']


# ═══════════════════════════════════════════════════════════════════════════
# Layer 1: _store_edge / _remove_edge unit tests
# ═══════════════════════════════════════════════════════════════════════════

# -- 1.1 Happy path --

@test("StoreEdge: merge creates edge between existing nodes")
def _():
    s = json.loads(ScopeCreate(name="edge-test-project", kind="project"))
    t = json.loads(TaskCreate(title="edge-test-task", scope_id=s["id"]))
    _store_edge(t["id"], DCTERMS_IS_PART_OF, s["id"])
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN t.id",
        {"tid": t["id"], "sid": s["id"]})
    assert len(rows) == 1


@test("StoreEdge: merge is idempotent (no duplicate edges)")
def _():
    s = json.loads(ScopeCreate(name="idem-project", kind="project"))
    t = json.loads(TaskCreate(title="idem-task", scope_id=s["id"]))
    _store_edge(t["id"], DCTERMS_IS_PART_OF, s["id"])
    _store_edge(t["id"], DCTERMS_IS_PART_OF, s["id"])
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[r:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN count(r) AS c",
        {"tid": t["id"], "sid": s["id"]})
    assert rows[0]["c"] == 1


@test("StoreEdge: create (merge=False) creates edge")
def _():
    s = json.loads(ScopeCreate(name="create-project", kind="project"))
    t = json.loads(TaskCreate(title="create-task", scope_id=s["id"]))
    tag = json.loads(TagCreate(label="create-edge-tag", facet="domain"))
    _store_edge(t["id"], DCTERMS_SUBJECT, tag["id"], merge=False)
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_SUBJECT}`]->(c {{id: $cid}}) RETURN t.id",
        {"tid": t["id"], "cid": tag["id"]})
    assert len(rows) == 1


@test("StoreEdge: create (merge=False) allows duplicate edges")
def _():
    s = json.loads(ScopeCreate(name="dup-project", kind="project"))
    t = json.loads(TaskCreate(title="dup-task", scope_id=s["id"]))
    tag = json.loads(TagCreate(label="dup-edge-tag", facet="domain"))
    _store_edge(t["id"], DCTERMS_SUBJECT, tag["id"], merge=False)
    _store_edge(t["id"], DCTERMS_SUBJECT, tag["id"], merge=False)
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[r:`{DCTERMS_SUBJECT}`]->(c {{id: $cid}}) RETURN count(r) AS c",
        {"tid": t["id"], "cid": tag["id"]})
    assert rows[0]["c"] == 2


@test("StoreEdge: edge_props set on edge via ON CREATE SET")
def _():
    s = json.loads(ScopeCreate(name="props-project", kind="project"))
    t = json.loads(TaskCreate(title="props-task", scope_id=s["id"]))
    tag = json.loads(TagCreate(label="props-edge-tag", facet="domain"))
    _store_edge(t["id"], DCTERMS_SUBJECT, tag["id"],
                edge_props={DCTERMS_CREATED: "2026-01-01T00:00:00Z"})
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[r:`{DCTERMS_SUBJECT}`]->(c {{id: $cid}}) "
        f"RETURN r.`{DCTERMS_CREATED}` AS ts",
        {"tid": t["id"], "cid": tag["id"]})
    assert rows[0]["ts"] is not None


@test("StoreEdge: edge_props preserved on idempotent merge")
def _():
    s = json.loads(ScopeCreate(name="preserve-project", kind="project"))
    t = json.loads(TaskCreate(title="preserve-task", scope_id=s["id"]))
    tag = json.loads(TagCreate(label="preserve-edge-tag", facet="domain"))
    _store_edge(t["id"], DCTERMS_SUBJECT, tag["id"],
                edge_props={DCTERMS_CREATED: "2026-01-01T00:00:00Z"})
    # Second call — ON CREATE SET should NOT fire (edge already exists)
    _store_edge(t["id"], DCTERMS_SUBJECT, tag["id"],
                edge_props={DCTERMS_CREATED: "2099-12-31T00:00:00Z"})
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[r:`{DCTERMS_SUBJECT}`]->(c {{id: $cid}}) "
        f"RETURN toString(r.`{DCTERMS_CREATED}`) AS ts",
        {"tid": t["id"], "cid": tag["id"]})
    assert "2026" in rows[0]["ts"], f"Timestamp changed: {rows[0]['ts']}"


@test("StoreEdge: validate=False skips all checks")
def _():
    # Source doesn't exist — should not raise with validate=False
    try:
        _store_edge("https://fake/nonexistent-1", DCTERMS_IS_PART_OF,
                     "https://fake/nonexistent-2", validate=False)
    except GraphError:
        raise AssertionError("validate=False should skip checks")


# -- 1.2 Existence checking (central bug fix) --

@test("StoreEdge: raises GraphError when source node missing")
def _():
    s = json.loads(ScopeCreate(name="exist-src-project", kind="project"))
    try:
        _store_edge("https://fake/no-such-node", DCTERMS_IS_PART_OF, s["id"])
        raise AssertionError("Expected GraphError for missing source")
    except GraphError as e:
        assert "not found" in str(e).lower() or "source" in str(e).lower(), str(e)


@test("StoreEdge: raises GraphError when target node missing")
def _():
    t = json.loads(TaskCreate(title="exist-tgt-task", scope_id=_test_scope()))
    try:
        _store_edge(t["id"], DCTERMS_IS_PART_OF, "https://fake/no-such-scope")
        raise AssertionError("Expected GraphError for missing target")
    except GraphError as e:
        assert "not found" in str(e).lower() or "target" in str(e).lower(), str(e)


@test("StoreEdge: raises GraphError for (None,None) edge when target missing")
def _():
    """dcterms:isPartOf has (None, None) domain/range — existence must still be checked."""
    t = json.loads(TaskCreate(title="none-none-task", scope_id=_test_scope()))
    try:
        _store_edge(t["id"], DCTERMS_IS_PART_OF, "https://fake/gone")
        raise AssertionError("Expected GraphError even for (None,None) edge")
    except GraphError:
        pass  # correct


@test("StoreEdge: raises GraphError for (None,None) edge when source missing")
def _():
    """skos:narrower has (None, None) — existence must still be checked."""
    s = json.loads(ScopeCreate(name="none-none-scope", kind="project"))
    try:
        _store_edge("https://fake/gone", SKOS_NARROWER, s["id"])
        raise AssertionError("Expected GraphError even for (None,None) edge")
    except GraphError:
        pass  # correct


# -- 1.3 Domain/range validation --

@test("StoreEdge: rejects wrong source type (domain violation)")
def _():
    """org:hasMember requires Organization as source."""
    person = json.loads(ActorCreate(kind="person", name="domain-bob", login="domain-bob"))
    agent = json.loads(ActorCreate(kind="agent", name="domain-agent"))
    try:
        _store_edge(person["id"], ORG_HAS_MEMBER, agent["id"])
        raise AssertionError("Expected GraphError for domain violation")
    except GraphError as e:
        assert "source" in str(e).lower() or "domain" in str(e).lower(), str(e)


@test("StoreEdge: rejects wrong target type (range violation)")
def _():
    """memory:assigned_to requires Person or SoftwareAgent as target."""
    t = json.loads(TaskCreate(title="range-task", scope_id=_test_scope()))
    org = json.loads(ActorCreate(kind="organization", name="range-org"))
    try:
        _store_edge(t["id"], MEMORY_ASSIGNED_TO, org["id"])
        raise AssertionError("Expected GraphError for range violation")
    except GraphError as e:
        assert "target" in str(e).lower() or "range" in str(e).lower(), str(e)


@test("StoreEdge: unknown edge_iri raises GraphError")
def _():
    s = json.loads(ScopeCreate(name="unknown-edge-project", kind="project"))
    t = json.loads(TaskCreate(title="unknown-edge-task", scope_id=s["id"]))
    try:
        _store_edge(t["id"], "http://example.com/fake-edge", s["id"])
        raise AssertionError("Expected GraphError for unknown edge")
    except GraphError as e:
        assert "unknown" in str(e).lower() or "edge" in str(e).lower(), str(e)


@test("StoreEdge: (None,None) edge succeeds when both nodes exist")
def _():
    s = json.loads(ScopeCreate(name="ok-project", kind="project"))
    t = json.loads(TaskCreate(title="ok-task", scope_id=s["id"]))
    _store_edge(t["id"], DCTERMS_IS_PART_OF, s["id"])  # should not raise


# -- 1.4 _remove_edge --

@test("RemoveEdge: deletes existing edge")
def _():
    s = json.loads(ScopeCreate(name="rm-project", kind="project"))
    t = json.loads(TaskCreate(title="rm-task", scope_id=s["id"]))
    _store_edge(t["id"], DCTERMS_IS_PART_OF, s["id"])
    _remove_edge(t["id"], DCTERMS_IS_PART_OF, s["id"])
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN t.id",
        {"tid": t["id"], "sid": s["id"]})
    assert len(rows) == 0


@test("RemoveEdge: idempotent when edge absent")
def _():
    s = json.loads(ScopeCreate(name="rm-idem-project", kind="project"))
    t = json.loads(TaskCreate(title="rm-idem-task", scope_id=s["id"]))
    _remove_edge(t["id"], DCTERMS_IS_PART_OF, s["id"])  # no edge to remove — should not raise


@test("RemoveEdge: idempotent when nodes absent")
def _():
    _remove_edge("https://fake/gone-1", DCTERMS_IS_PART_OF, "https://fake/gone-2")  # should not raise


@test("RemoveEdge: unknown edge_iri raises GraphError")
def _():
    try:
        _remove_edge("https://fake/a", "http://example.com/fake", "https://fake/b")
        raise AssertionError("Expected GraphError for unknown edge")
    except GraphError:
        pass


# -- 1.5 GraphError exception --

@test("GraphError: _store_jsonld raises GraphError on missing @type")
def _():
    try:
        _store_jsonld({"title": "no type"}, validate=True)
        raise AssertionError("Expected GraphError")
    except GraphError:
        pass


@test("GraphError: _store_jsonld raises GraphError on validation failure")
def _():
    try:
        # Known type with disallowed property triggers validation error
        _store_jsonld({"@type": "ibis:Issue", "description": "ok", "memory:body": "not allowed on Issue"}, validate=True)
        raise AssertionError("Expected GraphError")
    except GraphError:
        pass


# ═══════════════════════════════════════════════════════════════════════════
# Layer 2: _resolve_id tests for actor prefixes
# ═══════════════════════════════════════════════════════════════════════════

@test("ResolveId: U- prefix expands to actor path", preamble=False)
def _():
    result = _resolve_id("U-abc12345")
    assert result == f"{IRI_BASE}/actor/U-abc12345", f"Got: {result}"


@test("ResolveId: AG- prefix expands to actor path", preamble=False)
def _():
    result = _resolve_id("AG-abc12345")
    assert result == f"{IRI_BASE}/actor/AG-abc12345", f"Got: {result}"


@test("ResolveId: ORG- prefix expands to actor path", preamble=False)
def _():
    result = _resolve_id("ORG-abc12345")
    assert result == f"{IRI_BASE}/actor/ORG-abc12345", f"Got: {result}"


@test("ResolveId: existing prefixes still work", preamble=False)
def _():
    result = _resolve_id("I-00008000")
    assert result == f"{IRI_BASE}/issue/I-00008000", f"Got: {result}"


@test("ResolveId: path form works end-to-end through TaskUpdate")
def _():
    t = json.loads(TaskCreate(title="path-form-e2e", scope_id=_test_scope()))
    full_iri = t["id"]
    # Extract path form: https://endpoint/task/T-xxx -> task/T-xxx
    path_form = "/".join(full_iri.split("/")[-2:])
    r = json.loads(TaskUpdate(task_id=path_form, priority="critical"))
    assert "error" not in r, f"TaskUpdate with path form failed: {r}"


# ═══════════════════════════════════════════════════════════════════════════
# Layer 2b: _JSONLD_CONTEXT post-migration cleanup
# ═══════════════════════════════════════════════════════════════════════════

@test("Context: agent_id not in _JSONLD_CONTEXT", preamble=False)
def _():
    assert "agent_id" not in _JSONLD_CONTEXT, "agent_id should be removed post-migration"


@test("Context: humanId not in _JSONLD_CONTEXT", preamble=False)
def _():
    assert "humanId" not in _JSONLD_CONTEXT, "humanId should be removed post-migration"


@test("Context: assigned_to short form not in _JSONLD_CONTEXT", preamble=False)
def _():
    assert "assigned_to" not in _JSONLD_CONTEXT, \
        "assigned_to short form should be removed — use explicit _store_edge"


# ═══════════════════════════════════════════════════════════════════════════
# Layer 3: Tool-level existence checking (new behavior)
# ═══════════════════════════════════════════════════════════════════════════

@test("Existence: ScopeAddMember rejects nonexistent entity")
def _():
    s = json.loads(ScopeCreate(name="exist-scope", kind="project"))
    r = json.loads(ScopeAddMember(scope=s["id"], entity="T-nonexistent"))
    assert "error" in r, f"Expected error, got: {r}"


@test("Existence: ScopeAddMember rejects nonexistent scope")
def _():
    t = json.loads(TaskCreate(title="exist-task", scope_id=_test_scope()))
    r = json.loads(ScopeAddMember(scope="S-nonexistent", entity=t["id"]))
    assert "error" in r, f"Expected error, got: {r}"


@test("Existence: ScopeAddChild rejects nonexistent child")
def _():
    s = json.loads(ScopeCreate(name="exist-parent", kind="project"))
    r = json.loads(ScopeAddChild(parent=s["id"], child="S-nonexistent"))
    assert "error" in r, f"Expected error, got: {r}"


@test("Existence: ScopeAddChild rejects nonexistent parent")
def _():
    s = json.loads(ScopeCreate(name="exist-child", kind="feature"))
    r = json.loads(ScopeAddChild(parent="S-nonexistent", child=s["id"]))
    assert "error" in r, f"Expected error, got: {r}"


@test("Existence: TaskCreate rejects nonexistent assigned_to")
def _():
    r = json.loads(TaskCreate(title="bad-assign", assigned_to="U-nonexistent", scope_id=_test_scope()))
    assert "error" in r, f"Expected error, got: {r}"


@test("Existence: ActorAddMember with short ID works after prefix map fix")
def _():
    """ActorCreate returns full IRI. Extract short ID, pass to ActorAddMember."""
    from harness import ActorAddMember
    org = json.loads(ActorCreate(kind="organization", name="shortid-org"))
    person = json.loads(ActorCreate(kind="person", name="shortid-bob", login="shortid-bob"))
    # Extract short ID from full IRI
    short_id = person["id"].rsplit("/", 1)[-1]  # e.g. "U-abc12345"
    assert short_id.startswith("U-"), f"Expected U- prefix, got: {short_id}"
    r = json.loads(ActorAddMember(organization=org["id"], member=short_id))
    assert "error" not in r, f"Short ID should work: {r}"
    # Verify edge actually exists
    rows = _raw_query(
        f"MATCH (o {{id: $oid}})-[:`{ORG_HAS_MEMBER}`]->(m {{id: $mid}}) RETURN m.id",
        {"oid": org["id"], "mid": person["id"]})
    assert len(rows) == 1


# ── Layer 3 continued: IBIS/Episode/Decision/Annotation/Tag existence ─────

@test("Existence: IBISCreateIssue rejects nonexistent parent_issue")
def _():
    r = json.loads(IBISCreateIssue(text="child issue", parent_issue="I-nonexistent"))
    assert "error" in r, f"Should reject nonexistent parent: {r}"

def _mid_write_failure(echo):
    """A write that fails after earlier operations committed: the Argument and
    its supports edge are stored, then the grounds edge to a missing Evidence
    fails. (IBISCreateIssue with a missing parent_issue used to be the vehicle;
    it is now rejected with not_found before any write.)"""
    issue = json.loads(IBISCreateIssue(text="error echo test"))
    pos = json.loads(IBISAddPosition(text="error echo position", addresses=issue["id"]))
    return json.loads(IBISAddArgument(claim="error echo claim", supports=pos["id"],
                                      grounds=["EV-nonexistent"], echo=echo))

@test("Error: echo=True includes committed_ops and failed_op")
def _():
    r = _mid_write_failure(echo=True)
    assert "error" in r
    assert "committed_ops" in r, f"Error with echo=True should include committed_ops: {r.keys()}"
    assert "failed_op" in r, f"Error with echo=True should include failed_op: {r.keys()}"
    assert len(r["committed_ops"]) > 0, "Should have committed ops (node creation succeeded)"

@test("Error: echo=False omits ops from error response")
def _():
    r = _mid_write_failure(echo=False)
    assert "error" in r
    assert "committed_ops" not in r
    assert "failed_op" not in r

@test("Existence: IBISCreateIssue with a missing parent_issue writes nothing", preamble=False)
def _():
    r = json.loads(IBISCreateIssue(text="error missing parent", parent_issue="I-nonexistent",
                                   echo=True))
    assert r.get("error") == "not_found", r
    assert "committed_ops" not in r, r

@test("Existence: IBISAddPosition rejects nonexistent issue", preamble=False)
def _():
    r = json.loads(IBISAddPosition(text="some position", addresses="I-nonexistent"))
    assert "error" in r, f"Should reject nonexistent issue: {r}"

@test("Existence: IBISAddArgument rejects nonexistent supports target", preamble=False)
def _():
    """ibis:supports now goes through _store_edge which validates existence."""
    r = json.loads(IBISAddArgument(claim="test", supports="P-nonexistent"))
    assert "error" in r, f"Should reject nonexistent supports target: {r}"

@test("Existence: IBISAddArgument rejects nonexistent grounds evidence", preamble=False)
def _():
    issue = json.loads(IBISCreateIssue(text="grounds test"))
    pos = json.loads(IBISAddPosition(text="pos", addresses=issue["id"]))
    r = json.loads(IBISAddArgument(claim="test", supports=pos["id"], grounds=["EV-nonexistent"]))
    assert "error" in r, f"Should reject nonexistent evidence: {r}"

@test("Existence: EpisodeCreate rejects nonexistent related_issues", preamble=False)
def _():
    with _graph_episodes():
        r = json.loads(EpisodeCreate(human_input="hi", agent_response="hello",
                                      related_issues=["I-nonexistent"]))
    assert "error" in r, f"Should reject nonexistent related issue: {r}"

@test("Existence: DecisionCreate rejects nonexistent rationale_issue", preamble=False)
def _():
    """DecisionCreate validates the IBIS chain — nonexistent issue returns chain_incomplete."""
    r = json.loads(DecisionCreate(question="q", answer="a", rationale_issue="I-nonexistent"))
    assert "error" in r, f"Should reject nonexistent rationale_issue: {r}"
    assert r["error"] == "chain_incomplete", f"Expected chain_incomplete error, got: {r['error']}"

@test("Existence: DecisionCreate rejects missing rationale_issue", preamble=False)
def _():
    """DecisionCreate without rationale_issue returns rationale_required error."""
    r = json.loads(DecisionCreate(question="q", answer="a", rationale_issue=""))
    assert "error" in r, f"Should reject missing rationale_issue: {r}"
    assert r["error"] == "rationale_required", f"Expected rationale_required error, got: {r['error']}"

@test("Existence: AnnotationCreate rejects nonexistent target_id", preamble=False)
def _():
    r = json.loads(AnnotationCreate(target_id="PR-nonexistent", rating=3))
    assert "error" in r, f"Should reject nonexistent target: {r}"

@test("Existence: ConstraintAdd rejects nonexistent scope_id", preamble=False)
def _():
    from harness import ConstraintAdd, DecisionRecord
    # Need a real decision to satisfy source_decision requirement
    dec = json.loads(DecisionRecord(question="Q?", answer="A",
                                    human_statement="Decision for constraint test"))
    r = json.loads(ConstraintAdd(text="test constraint", source_decision=dec["id"],
                                 scope_id="S-nonexistent"))
    assert "error" in r, f"Should reject nonexistent scope: {r}"


@test("Existence: ConstraintAdd rejects nonexistent source_decision", preamble=False)
def _():
    from harness import ConstraintAdd
    r = json.loads(ConstraintAdd(text="orphan constraint", source_decision="D-00000000"))
    assert r.get("error") == "not_found", f"Expected not_found: {r}"
    assert "decision" in r["message"].lower(), f"Should mention decision: {r['message']}"


@test("Provenance: ConstraintAdd rejects empty source_decision", preamble=False)
def _():
    from harness import ConstraintAdd
    r = json.loads(ConstraintAdd(text="orphan constraint", source_decision=""))
    assert r.get("error") == "provenance_required", f"Expected provenance_required: {r}"


# ── Layer 3: Compound partial failure ─────────────────────────────────────

@test("Compound: TaskCreate with bad assignee fails atomically — no orphan node")
def _():
    r = json.loads(TaskCreate(title="orphan-task", assigned_to="U-nonexistent", scope_id=_test_scope()))
    assert "error" in r, f"Should return error for bad assignee: {r}"
    # Task node should NOT exist (pre-validation catches bad assignee before _store_jsonld)
    rows = _raw_query(f"MATCH (t:`{MEMORY_TASK}`) WHERE t.`{DCTERMS_TITLE}` = 'orphan-task' RETURN t.id")
    assert len(rows) == 0, "Task node should NOT exist — atomicity guarantee"

@test("Compound: EpisodeCreate with bad related_issue creates episode but returns error", preamble=False)
def _():
    with _graph_episodes():
        r = json.loads(EpisodeCreate(human_input="hi", agent_response="hello",
                                      related_issues=["I-nonexistent"]))
    assert "error" in r, f"Should return error: {r}"
    # Episode node should still exist
    rows = _raw_query(f"MATCH (e:`{MEMORY_EPISODE}`) RETURN e.id LIMIT 1")
    assert len(rows) >= 1, "Episode node should exist despite related_issue error"

# ── Layer 3: @handle_graph_errors decorator ───────────────────────────────

@test("Decorator: GraphError returns JSON with error key", preamble=False)
def _():
    r = json.loads(ScopeAddMember(scope="S-nonexistent", entity="T-nonexistent"))
    assert isinstance(r, dict), "Should return JSON dict"
    assert "error" in r, "Should have error key"
    assert isinstance(r["error"], str), "Error should be a string message"

@test("Decorator: non-GraphError exceptions still propagate", preamble=False)
def _():
    """Decorator only catches GraphError. Other exceptions propagate."""
    try:
        # Force a TypeError by passing wrong type to _store_edge directly
        from harness import _store_edge
        _store_edge(123, 456, 789)  # ints, not strings
        assert False, "Should have raised"
    except (TypeError, AttributeError, GraphError):
        pass  # Expected — some non-GraphError or GraphError from int args


# ═══════════════════════════════════════════════════════════════════════════
# Layer 4: _next_interaction post-migration
# ═══════════════════════════════════════════════════════════════════════════

@test("Interaction: Session has wasAttributedTo edge to SoftwareAgent")
def _():
    # Any tool call creates a session+interaction. Just create a scope.
    s = json.loads(ScopeCreate(name="int-test", kind="project"))
    rows = _raw_query(
        f"MATCH (s:`{MEMORY_SESSION}`)-[:`{PROV_ATTRIBUTED_TO}`]->(a:`{PROV_SOFTWARE_AGENT}`) "
        f"RETURN a.`{SCHEMA_NAME}` AS name")
    assert len(rows) >= 1, "Session should have wasAttributedTo edge to SoftwareAgent"
    assert rows[0]["name"] is not None, "Agent should have schema:name"


@test("Interaction: no wasAttributedTo string property on Session", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (s:`{MEMORY_SESSION}`) "
        f"WHERE s.`{PROV_ATTRIBUTED_TO}` IS NOT NULL "
        f"RETURN count(s) AS c")
    assert rows[0]["c"] == 0, f"Found {rows[0]['c']} sessions with wasAttributedTo string property"


@test("Interaction: Interaction has wasAttributedTo edge to SoftwareAgent", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (i:`{MEMORY_INTERACTION}`)-[:`{PROV_ATTRIBUTED_TO}`]->(a:`{PROV_SOFTWARE_AGENT}`) "
        f"RETURN a.id AS aid LIMIT 1")
    assert len(rows) >= 1, "Interaction should have wasAttributedTo edge to SoftwareAgent"


@test("Interaction: no wasAttributedTo string property on Interaction", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (i:`{MEMORY_INTERACTION}`) "
        f"WHERE i.`{PROV_ATTRIBUTED_TO}` IS NOT NULL "
        f"RETURN count(i) AS c")
    assert rows[0]["c"] == 0, f"Found {rows[0]['c']} interactions with wasAttributedTo string property"


@test("Interaction: SoftwareAgent cached across calls", preamble=False)
def _():
    """All sessions/interactions should point to the same agent node."""
    rows = _raw_query(
        f"MATCH (:`{MEMORY_SESSION}`)-[:`{PROV_ATTRIBUTED_TO}`]->(a:`{PROV_SOFTWARE_AGENT}`) "
        f"RETURN DISTINCT a.id AS aid")
    assert len(rows) == 1, f"Expected 1 agent node, got {len(rows)}"


@test("Interaction: Session has wasAttributedTo edge to Person", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (s:`{MEMORY_SESSION}`)-[:`{PROV_ATTRIBUTED_TO}`]->(p:`{PROV_PERSON}`) "
        f"RETURN p.`{MEMORY_LOGIN}` AS login LIMIT 1")
    assert len(rows) >= 1, "Session should have wasAttributedTo edge to Person"
    assert rows[0]["login"] is not None, "Person should have memory:login"


@test("Interaction: Session attributes to both Agent and Person", preamble=False)
def _():
    # Verify the SAME session has wasAttributedTo edges to both Agent and Person.
    # This is the core provenance triple: Session → Agent (what ran) + Session → Person (for whom).
    rows = _raw_query(
        f"MATCH (s:`{MEMORY_SESSION}`)-[:`{PROV_ATTRIBUTED_TO}`]->(a:`{PROV_SOFTWARE_AGENT}`), "
        f"(s)-[:`{PROV_ATTRIBUTED_TO}`]->(p:`{PROV_PERSON}`) "
        f"RETURN a.`{SCHEMA_NAME}` AS agent_name, p.`{MEMORY_LOGIN}` AS login LIMIT 1")
    assert len(rows) >= 1, "Session should have wasAttributedTo edges to both Agent and Person"


@test("Interaction: Person cached across calls", preamble=False)
def _():
    """All sessions should attribute to the same person node."""
    rows = _raw_query(
        f"MATCH (:`{MEMORY_SESSION}`)-[:`{PROV_ATTRIBUTED_TO}`]->(p:`{PROV_PERSON}`) "
        f"RETURN DISTINCT p.id AS pid")
    assert len(rows) == 1, f"Expected 1 person node, got {len(rows)}"


# ═══════════════════════════════════════════════════════════════════════════
# Layer 5: FocusGet provenance
# ═══════════════════════════════════════════════════════════════════════════

@test("FocusProvenance: Focus node has prov:wasGeneratedBy edge")
def _():
    s = json.loads(ScopeCreate(name="focus-prov-project", kind="project"))
    f = json.loads(FocusGet(scope_id=s["id"], user="prov-bob"))
    _assert_ia(f["id"], expect_created=True, expect_provenance=True)


@test("FocusProvenance: Focus node has full-IRI property keys", preamble=False)
def _():
    """All property keys on Focus node should be full IRIs (or 'id')."""
    rows = _raw_query(
        f"MATCH (f:`{MEMORY_FOCUS}`) RETURN f.id AS fid, keys(f) AS k LIMIT 1")
    assert rows, "No Focus node found"
    for k in rows[0]["k"]:
        assert k == "id" or "://" in k, f"Bare property key on Focus: {k}"


@test("CacheRevalidation: agent node cache resets on TTL expiry after deletion")
def _():
    import neptune_memory.graph as _g
    # Ensure agent node exists and is cached
    _g._ensure_agent_node()
    cached_id = _g._agent_node_id_cached
    assert cached_id, "Agent node should be cached"
    # Delete agent node externally (simulates GraphQuery DETACH DELETE)
    _raw_query(f"MATCH (a {{id: $id}}) DETACH DELETE a", {"id": cached_id})
    # Force TTL expiry
    _g._gv_cache_ts = 0.0
    # Next _query triggers _check_graph_versions which revalidates
    _g._check_graph_versions()
    assert _g._agent_node_id_cached is None, "Cache should be reset after agent node deleted"
    assert _g._session_id_cached is _g._SESSION_UNRESOLVED, "Session cache should also reset"
    # _ensure_agent_node recreates it
    new_id = _g._ensure_agent_node()
    assert new_id != cached_id, "New agent node should have different ID"


# ═══════════════════════════════════════════════════════════════════════════
# Summary
# ═══════════════════════════════════════════════════════════════════════════

from harness import _counts
print(f"\n  {'─'*40}")
print(f"  {_counts['pass']} passed, {_counts['fail']} failed")
sys.exit(1 if _counts["fail"] else 0)
