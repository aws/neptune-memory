#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wiring tests for ConstraintUpdate and DecisionUpdate versioning.

Verifies the MCP-level tools correctly delegate to the shared
versioned_entity engine with lazy-mode semantics.

Decision: Constraint/Decision versioning, lazy mode
Engine: neptune_memory/versioned_entity.py
Formal model: features/tlaplus/VersionedEntity.tla (LazyMode config)
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.server import (
    ConstraintAdd,
    ConstraintUpdate,
    DecisionRecord,
    DecisionUpdate,
)
from neptune_memory.graph import _query_read
from neptune_memory.vocab import (
    DCTERMS_DESC,
    IANA_LATEST_VER,
    IANA_PRED_VER,
    IANA_VER_HISTORY,
    MEMORY_ANSWER,
    MEMORY_CONSTRAINT_VER,
    MEMORY_DECISION_VER,
    MEMORY_OUTCOME,
    MEMORY_QUESTION,
    MEMORY_SEQ,
    MEMORY_STATUS,
    MEMORY_VERIFIABLE,
    MEMORY_VERIF_METH,
    PROV_GENERATED_BY,
)


# ── Helpers ────────────────────────────────────────────────────────────

def _create_constraint(text="Test constraint"):
    """Create a constraint via ConstraintAdd, return (id, parsed_result)."""
    # Need a decision for provenance
    dr = json.loads(DecisionRecord(
        question="test?", answer="yes",
        human_statement="human said yes for test purposes"))
    dec_id = dr["id"]
    r = json.loads(ConstraintAdd(text=text, source_decision=dec_id))
    return r["id"], r


def _create_decision():
    """Create a decision via DecisionRecord, return (id, parsed_result)."""
    r = json.loads(DecisionRecord(
        question="Should we use CAS?",
        answer="Yes, CAS is mandatory",
        human_statement="human approved CAS as mandatory for all updates"))
    return r["id"], r


# ══════════════════════════════════════════════════════════════════════
#  CONSTRAINT UPDATE — VERSION CREATION
# ══════════════════════════════════════════════════════════════════════

print("\n─── ConstraintUpdate: Version creation ───")


@test("CU-01: first ConstraintUpdate snapshots v0 as v/1, writes update as v/2")
def _():
    cid, _ = _create_constraint("original text")
    r = json.loads(ConstraintUpdate(
        constraint_id=cid, text="updated text", expected_version=0))
    assert "version_id" in r, f"Expected version_id in response: {r}"
    assert r["version_id"].endswith("/v/2"), f"Expected v/2: {r['version_id']}"
    v1 = _query_read(
        f"MATCH (v2 {{id: $v2}})-[:`{IANA_PRED_VER}`]->(v1:`{MEMORY_CONSTRAINT_VER}`) "
        f"RETURN v1.`{DCTERMS_DESC}` AS text, v1.`{MEMORY_SEQ}` AS seq",
        {"v2": r["version_id"]})
    assert v1 and v1[0]["text"] == "original text" and v1[0]["seq"] == 1, \
        f"v/1 must preserve the original text: {v1}"
    # Verify version node exists with correct label
    rows = _query_read(
        f"MATCH (v:`{MEMORY_CONSTRAINT_VER}` {{id: $vid}}) "
        f"RETURN v.`{DCTERMS_DESC}` AS text, v.`{MEMORY_SEQ}` AS seq",
        {"vid": r["version_id"]})
    assert rows, f"Version node not found: {r['version_id']}"
    assert rows[0]["text"] == "updated text"
    assert rows[0]["seq"] == 2


@test("CU-02: ConstraintUpdate v/2 → v/3 succeeds")
def _():
    cid, _ = _create_constraint("v0 text")
    # First update: v0 snapshot = v/1, update = v/2
    json.loads(ConstraintUpdate(
        constraint_id=cid, text="v2 text", expected_version=0))
    r = json.loads(ConstraintUpdate(
        constraint_id=cid, text="v3 text", expected_version=2))
    assert r["version_id"].endswith("/v/3"), f"Expected v/3: {r['version_id']}"
    # Verify predecessor chain
    rows = _query_read(
        f"MATCH (v2 {{id: $v2}})-[:`{IANA_PRED_VER}`]->(v1) RETURN v1.id AS prev",
        {"v2": r["version_id"]})
    assert rows, "Missing predecessor-version edge"
    assert rows[0]["prev"].endswith("/v/2")


@test("CU-03: ConstraintUpdate with wrong expected_version fails")
def _():
    cid, _ = _create_constraint()
    r = json.loads(ConstraintUpdate(
        constraint_id=cid, text="fail", expected_version=5))
    assert "error" in r, f"Expected error response: {r}"
    assert "version_conflict" in r["error"].lower(), f"Expected version_conflict: {r}"


@test("CU-04: ConstraintUpdate status-only (metadata, no version)")
def _():
    cid, _ = _create_constraint()
    r = json.loads(ConstraintUpdate(
        constraint_id=cid, status="deprecated", expected_version=0))
    assert "version_id" not in r, "Metadata-only should not create version"
    # Verify the metadata actually LANDED (not a silent no-op success): the
    # status edge must now point at status-deprecated (AutoSDE test_030:116).
    rows = _query_read(
        f"MATCH (c {{id: $cid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"cid": cid})
    assert rows, f"Missing status edge after metadata update: {r}"
    assert rows[0]["sid"].endswith("status-deprecated"), \
        f"Status not flipped to deprecated: {rows[0]['sid']}"


@test("CU-05: ConstraintUpdate verifiable field triggers version creation")
def _():
    cid, _ = _create_constraint("check me")
    r = json.loads(ConstraintUpdate(
        constraint_id=cid, verifiable=True,
        verification_method="run test X", expected_version=0))
    assert "version_id" in r, f"Expected version creation: {r}"
    rows = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_VERIFIABLE}` AS v, "
        f"v.`{MEMORY_VERIF_METH}` AS vm",
        {"vid": r["version_id"]})
    assert rows[0]["v"] == True, "verifiable should be True"
    assert rows[0]["vm"] == "run test X"


@test("CU-06: ConstraintUpdate has atomic provenance")
def _():
    cid, _ = _create_constraint()
    r = json.loads(ConstraintUpdate(
        constraint_id=cid, text="provenance test", expected_version=0))
    vid = r["version_id"]
    rows = _query_read(
        f"MATCH (v {{id: $vid}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"vid": vid})
    assert rows, f"Missing prov:wasGeneratedBy on {vid}"


# ══════════════════════════════════════════════════════════════════════
#  DECISION UPDATE — VERSION CREATION
# ══════════════════════════════════════════════════════════════════════

print("\n─── DecisionUpdate: Version creation ───")


@test("DU-01: first DecisionUpdate snapshots v0 as v/1, writes update as v/2")
def _():
    did, _ = _create_decision()
    orig = _query_read(f"MATCH (d {{id: $d}}) RETURN d.`{MEMORY_ANSWER}` AS a, "
                       f"d.`{MEMORY_QUESTION}` AS q", {"d": did})[0]
    r = json.loads(DecisionUpdate(
        decision_id=did, answer="CAS with retry",
        expected_version=0))
    assert "version_id" in r, f"Expected version_id: {r}"
    assert r["version_id"].endswith("/v/2"), r
    v1 = _query_read(
        f"MATCH (v2 {{id: $v2}})-[:`{IANA_PRED_VER}`]->(v1:`{MEMORY_DECISION_VER}`) "
        f"RETURN v1.`{MEMORY_ANSWER}` AS a, v1.`{MEMORY_QUESTION}` AS q, v1.`{MEMORY_SEQ}` AS seq",
        {"v2": r["version_id"]})
    assert v1 and v1[0]["a"] == orig["a"] and v1[0]["q"] == orig["q"] \
        and v1[0]["seq"] == 1, f"v/1 must preserve original content: {v1} vs {orig}"
    rows = _query_read(
        f"MATCH (v:`{MEMORY_DECISION_VER}` {{id: $vid}}) "
        f"RETURN v.`{MEMORY_ANSWER}` AS answer, v.`{MEMORY_SEQ}` AS seq",
        {"vid": r["version_id"]})
    assert rows, f"Version node not found: {r['version_id']}"
    assert rows[0]["answer"] == "CAS with retry"
    assert rows[0]["seq"] == 2


@test("DU-02: DecisionUpdate with question creates version")
def _():
    did, _ = _create_decision()
    r = json.loads(DecisionUpdate(
        decision_id=did, question="Should we use optimistic locking?",
        expected_version=0))
    assert "version_id" in r, f"Expected version_id: {r}"
    rows = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_QUESTION}` AS q",
        {"vid": r["version_id"]})
    assert rows[0]["q"] == "Should we use optimistic locking?"


@test("DU-03: DecisionUpdate v/2 → v/3 succeeds with predecessor chain")
def _():
    did, _ = _create_decision()
    json.loads(DecisionUpdate(
        decision_id=did, answer="v2 answer", expected_version=0))
    r = json.loads(DecisionUpdate(
        decision_id=did, answer="v3 answer", expected_version=2))
    assert r["version_id"].endswith("/v/3")
    rows = _query_read(
        f"MATCH (v2 {{id: $v2}})-[:`{IANA_PRED_VER}`]->(v1) RETURN v1.id AS prev",
        {"v2": r["version_id"]})
    assert rows, "Missing predecessor chain"
    assert rows[0]["prev"].endswith("/v/2")


@test("DU-04: DecisionUpdate with wrong expected_version fails")
def _():
    did, _ = _create_decision()
    r = json.loads(DecisionUpdate(
        decision_id=did, answer="fail", expected_version=99))
    assert "error" in r, f"Expected error response: {r}"
    assert "version_conflict" in r["error"].lower(), f"Expected version_conflict: {r}"


@test("DU-05: DecisionUpdate outcome-only (metadata, no version)")
def _():
    did, _ = _create_decision()
    r = json.loads(DecisionUpdate(
        decision_id=did, outcome="worked great", status="upheld",
        expected_version=0))
    assert "version_id" not in r, "outcome-only should not create version"
    # Verify the metadata actually LANDED (not a silent no-op success):
    # outcome property on the concept node + status edge (AutoSDE test_030:116).
    rows = _query_read(
        f"MATCH (d {{id: $did}}) RETURN d.`{MEMORY_OUTCOME}` AS o", {"did": did})
    assert rows and rows[0]["o"] == "worked great", \
        f"Outcome not persisted: {rows}"
    srows = _query_read(
        f"MATCH (d {{id: $did}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"did": did})
    assert srows and srows[0]["sid"].endswith("status-upheld"), \
        f"Status not flipped to upheld: {srows}"


@test("DU-06: DecisionUpdate has atomic provenance")
def _():
    did, _ = _create_decision()
    r = json.loads(DecisionUpdate(
        decision_id=did, answer="provenance test",
        expected_version=0))
    vid = r["version_id"]
    rows = _query_read(
        f"MATCH (v {{id: $vid}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"vid": vid})
    assert rows, f"Missing prov:wasGeneratedBy on {vid}"


@test("DU-07: DecisionUpdate preserves original question when only answer changes")
def _():
    did, _ = _create_decision()
    # Original question from DecisionRecord: "Should we use CAS?"
    r = json.loads(DecisionUpdate(
        decision_id=did, answer="No, use pessimistic locking",
        expected_version=0))
    vid = r["version_id"]
    rows = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_QUESTION}` AS q, "
        f"v.`{MEMORY_ANSWER}` AS a",
        {"vid": vid})
    assert rows[0]["q"] == "Should we use CAS?", \
        f"Question should be preserved: {rows[0]['q']}"
    assert rows[0]["a"] == "No, use pessimistic locking"


@test("DU-08: DecisionUpdate content on non-active decision → actionable error (AutoSDE 3809)")
def _():
    # A decision set to a non-active, non-terminal status (upheld/revised) must
    # not surface the engine's misleading "version_conflict: CAS guard failed
    # (unknown reason)" when a content update is attempted. It must return a
    # clear "requires status 'active'" error instead.
    did, _ = _create_decision()
    # v/1 while active, then flip to upheld (metadata-only).
    r1 = json.loads(DecisionUpdate(decision_id=did, answer="v1", expected_version=0))
    assert "version_id" in r1, f"expected v/1: {r1}"
    r_meta = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), status="upheld"))
    assert "error" not in r_meta, f"status flip should succeed: {r_meta}"
    # Now a content update must be rejected with an actionable message.
    r_bad = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), answer="v2 while upheld"))
    assert "error" in r_bad, f"expected rejection, got: {r_bad}"
    err = r_bad["error"].lower()
    assert "active" in err, f"error must mention 'active': {r_bad['error']}"
    assert "version_conflict" not in err and "unknown reason" not in err, \
        f"must NOT be the misleading engine error: {r_bad['error']}"
    # Must come from the server pre-check (IRI compare), not the
    # engine fallback — the pre-check is what names the decision status.
    assert "cannot version a decision with status 'upheld'" in err, \
        f"expected the DecisionUpdate pre-check message: {r_bad['error']}"
    # Reactivating (separate call) then updating content succeeds.
    r_react = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), status="active"))
    assert "error" not in r_react, f"reactivate should succeed: {r_react}"
    r_ok = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), answer="v2 after reactivate"))
    assert "version_id" in r_ok, f"content update after reactivate should version: {r_ok}"


@test("DU-10: DecisionUpdate on a non-Decision id returns not-found (label-constrained)")
def _():
    # Regression for AutoSDE server.py ERROR_HANDLING: the metadata-only path
    # existence check was unlabeled (_read_versioned_state matches ANY id), so
    # a non-Decision id would mutate a wrong-typed node instead of erroring.
    from neptune_memory.graph import _query_write
    from neptune_memory.vocab import MEMORY_RESOURCE, MEMORY_OUTCOME as _OUT
    foreign_id = "resource/R-du08fake"
    _query_write(
        f"MERGE (n:`{MEMORY_RESOURCE}` {{id: $id}}) "
        f"SET n.`{DCTERMS_DESC}` = $d",
        {"id": foreign_id, "d": "not a decision"})
    # Metadata-only call (outcome/status/tags → no version) must refuse.
    r = json.loads(DecisionUpdate(
        decision_id=foreign_id, expected_version=cv(foreign_id), outcome="should not land", status="upheld"))
    assert "error" in r, f"expected not-found error, got: {r}"
    assert "not found" in r["error"].lower(), \
        f"expected 'Decision not found', got: {r['error']}"
    # And it must NOT have mutated the foreign node.
    rows = _query_read(
        f"MATCH (n {{id: $id}}) RETURN n.`{_OUT}` AS o", {"id": foreign_id})
    assert rows and rows[0]["o"] is None, \
        f"foreign node was wrongly mutated: {rows}"
    # Content path (question/answer → version) must refuse too, and must not
    # create a DecisionVersion under the foreign node.
    r2 = json.loads(DecisionUpdate(decision_id=foreign_id, expected_version=cv(foreign_id), answer="nope"))
    assert "error" in r2 and "not found" in r2["error"].lower(), \
        f"content path: expected 'Decision not found', got: {r2}"
    vrows = _query_read(
        f"MATCH (n {{id: $id}})-[:`{IANA_LATEST_VER}`]->(v) RETURN v.id AS v",
        {"id": foreign_id})
    assert not vrows, f"content path wrongly versioned the foreign node: {vrows}"


@test("DU-09: DecisionUpdate surfaces embedding_failed warning (not silent swallow)")
def _():
    # Regression for AutoSDE server.py:1221 ERROR_HANDLING: a post-swap embed
    # failure must surface as warning=embedding_failed (parity with
    # Procedure/ResourceUpdate), not be swallowed by `except Exception: pass`.
    import neptune_memory.server as _srv
    did, _ = _create_decision()
    orig = _srv._embed_node
    _srv._embed_node = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        r = json.loads(DecisionUpdate(
            decision_id=did, answer="embed should fail", expected_version=0))
    finally:
        _srv._embed_node = orig
    assert "version_id" in r, f"version should still be created: {r}"
    assert r.get("warning") == "embedding_failed", \
        f"expected embedding_failed warning, got: {r}"


@test("DU-09b: credential failure after refresh+retry surfaces the credential hint")
def _():
    # The graph layer already refreshed + retried; its terminal error is
    # "Credential retry failed ... Run: <hint>". The committed write must not
    # be reported as failed, but the agent must be pointed at the refresh path.
    import neptune_memory.server as _srv
    did, _ = _create_decision()
    orig = _srv._embed_node
    _srv._embed_node = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("Credential retry failed: ExpiredTokenException\nRun:\n  x"))
    try:
        r = json.loads(DecisionUpdate(
            decision_id=did, answer="creds expired", expected_version=0))
    finally:
        _srv._embed_node = orig
    assert "version_id" in r, f"version should still be created: {r}"
    assert r.get("warning") == "embedding_failed: credentials", r
    assert r.get("credential_hint"), f"missing credential_hint: {r}"


@test("DU-11: DecisionUpdate metadata-only response carries the decision id")
def _():
    # Parity with ConstraintUpdate's metadata-only response.
    did, _ = _create_decision()
    r = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), outcome="noted"))
    assert "error" not in r, f"unexpected error: {r}"
    assert r.get("id") == did, f"expected id={did}, got: {r}"
    assert "version_id" not in r


@test("DU-12: DecisionUpdate rejects a status outside the Decision domain")
def _():
    did, _ = _create_decision()
    # "deprecated" is the value that separates the Decision domain from the
    # Constraint/Procedure/Resource one; a raw non-vocabulary
    # IRI must not slip through _resolve_status's http passthrough either.
    for bad in ("done", "deprecated",
                "http://example.com/not-a-status", "open"):
        r = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), status=bad))
        assert "error" in r and "invalid decision status" in r["error"].lower(), \
            f"{bad}: expected domain rejection, got: {r}"
    from neptune_memory.vocab import STATUS_REVISED
    for ok in ("revised", "superseded", STATUS_REVISED, "active"):
        r = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), status=ok))
        assert "error" not in r, f"{ok}: must be accepted, got: {r}"
    # AutoSDE: empty strings are not parameters — no silent no-op success.
    for kw in ({"status": ""}, {"outcome": ""}):
        r = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), **kw))
        assert "error" in r, f"{kw}: must be rejected, got: {r}"


print("\n─── ConstraintUpdate: status domain, clearing, legacy seq ───")


@test("CU-07: ConstraintUpdate rejects statuses outside {active, deprecated}")
def _():
    # Constraint status domain is {active, deprecated} (
    # superseded is NOT a Constraint state). Reject with an honest message.
    cid, _ = _create_constraint()
    from neptune_memory.vocab import STATUS_UPHELD as _UPH, STATUS_DEPRECATED as _DEP
    for bad in ("superseded", "upheld", "done",
                "http://example.com/not-a-status", _UPH):
        r = json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), status=bad))
        assert "error" in r and "invalid constraint status" in r["error"].lower(), \
            f"{bad}: expected domain rejection, got: {r}"
    r = json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), status=_DEP))
    assert "error" not in r, f"full vocab IRI in domain must be accepted: {r}"
    # AutoSDE: status="" is an invalid value, not a silent no-op success.
    r = json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), status=""))
    assert "error" in r, f'status="" must be rejected: {r}'


@test("CU-08: content update on a constraint with a foreign non-active status names it")
def _():
    # A constraint whose status EDGE is a non-Constraint state (e.g. written
    # raw as upheld) must get the honest engine error naming that status, not
    # a spurious version_conflict.
    from neptune_memory.graph import _query_write
    from neptune_memory.vocab import STATUS_UPHELD, SKOS_CONCEPT
    cid, _ = _create_constraint()
    _query_write(
        f"MATCH (c {{id: $cid}})-[old:`{MEMORY_STATUS}`]->() DELETE old "
        f"WITH DISTINCT c MERGE (s:`{SKOS_CONCEPT}` {{id: $st}}) "
        f"CREATE (c)-[:`{MEMORY_STATUS}`]->(s)",
        {"cid": cid, "st": STATUS_UPHELD})
    r = json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), text="should be refused"))
    assert "error" in r, f"expected rejection, got: {r}"
    err = r["error"].lower()
    assert "upheld" in err and "not active" in err, f"must name the status: {r['error']}"
    assert "version_conflict" not in err, f"must not be a spurious conflict: {r['error']}"


@test("CU-09: verification_method='' clears it on the concept node too")
def _():
    # an explicit empty value must sync to the concept node, not
    # leave the stale method visible to search/display.
    cid, _ = _create_constraint()
    json.loads(ConstraintUpdate(constraint_id=cid, verifiable=True,
                                verification_method="run X", expected_version=0))
    r = json.loads(ConstraintUpdate(constraint_id=cid, verification_method="",
                                    expected_version=2))
    assert "version_id" in r, f"expected v/2: {r}"
    rows = _query_read(
        f"MATCH (c {{id: $cid}}) RETURN c.`{MEMORY_VERIF_METH}` AS vm", {"cid": cid})
    assert not rows[0]["vm"], f"concept still carries stale method: {rows}"


@test("CU-10: legacy version node without memory:seq versions to v/N+1 via the IRI")
def _():
    # next seq must fall back to the IRI-derived version, else a
    # versioned constraint whose v/1 lacks memory:seq would route to the
    # first-version path and collide with v/1.
    from neptune_memory.graph import _query_write
    cid, _ = _create_constraint()
    json.loads(ConstraintUpdate(constraint_id=cid, text="v1", expected_version=0))
    _query_write(
        f"MATCH (c {{id: $cid}})-[:`{IANA_LATEST_VER}`]->(v) REMOVE v.`{MEMORY_SEQ}`",
        {"cid": cid})
    # First update made v/1 (v0 snapshot) + v/2; v/2 lost its seq.
    r = json.loads(ConstraintUpdate(constraint_id=cid, text="v3", expected_version=2))
    assert "version_id" in r and r["version_id"].endswith("/v/3"), \
        f"expected v/3 from IRI fallback, got: {r}"


@test("DU-13: legacy DecisionVersion without memory:seq versions to v/N+1")
def _():
    from neptune_memory.graph import _query_write
    did, _ = _create_decision()
    json.loads(DecisionUpdate(decision_id=did, answer="v1", expected_version=0))
    _query_write(
        f"MATCH (d {{id: $did}})-[:`{IANA_LATEST_VER}`]->(v) REMOVE v.`{MEMORY_SEQ}`",
        {"did": did})
    # First update made v/1 (v0 snapshot) + v/2; v/2 lost its seq.
    r = json.loads(DecisionUpdate(decision_id=did, answer="v3", expected_version=2))
    assert "version_id" in r and r["version_id"].endswith("/v/3"), \
        f"expected v/3 from IRI fallback, got: {r}"
    # Auto-read variant (no expected_version) takes the same reader.
    r4 = json.loads(DecisionUpdate(decision_id=did, expected_version=cv(did), answer="v4"))
    assert r4.get("version_id", "").endswith("/v/4"), f"expected v/4: {r4}"


@test("CU-11: ConstraintUpdate exposes no `scope` parameter (memory:scope removed)")
def _():
    # constraint scope is the isPartOf edge only.
    import inspect
    assert "scope" not in inspect.signature(ConstraintUpdate).parameters, \
        "ConstraintUpdate must not accept scope (memory:scope property removed)"
    cid, _ = _create_constraint()
    r = json.loads(ConstraintUpdate(constraint_id=cid, text="no scope", expected_version=0))
    from neptune_memory.vocab import MEMORY
    rows = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY}scope` AS s", {"vid": r["version_id"]})
    assert rows and rows[0]["s"] is None, f"version must not carry memory:scope: {rows}"


@test("IA-01: ia_schema registers Constraint/DecisionVersion props and version edges")
def _():
    # pin the IA sync so a regression is caught.
    from neptune_memory.ia_schema import allowed_properties, EDGE_SCHEMA
    from neptune_memory.vocab import (
        MEMORY_CONSTRAINT, MEMORY_DECISION, MEMORY_WRITER_NONCE,
        MEMORY_VALID_FROM, DCTERMS_CREATED)
    cv = allowed_properties(MEMORY_CONSTRAINT_VER)
    dv = allowed_properties(MEMORY_DECISION_VER)
    for prop in (DCTERMS_DESC, MEMORY_VERIFIABLE, MEMORY_VERIF_METH, MEMORY_SEQ,
                 MEMORY_VALID_FROM, DCTERMS_CREATED, MEMORY_WRITER_NONCE):
        assert prop in cv, f"ConstraintVersion missing {prop}"
    for prop in (MEMORY_QUESTION, MEMORY_ANSWER, MEMORY_SEQ,
                 MEMORY_VALID_FROM, DCTERMS_CREATED, MEMORY_WRITER_NONCE):
        assert prop in dv, f"DecisionVersion missing {prop}"
    for edge in (IANA_LATEST_VER, IANA_VER_HISTORY, IANA_PRED_VER):
        dom, rng = EDGE_SCHEMA[edge]
        both = dom | rng
        for t in (MEMORY_CONSTRAINT_VER, MEMORY_DECISION_VER):
            assert t in both, f"{edge} schema must cover {t}"
    dom, rng = EDGE_SCHEMA[IANA_LATEST_VER]
    assert {MEMORY_CONSTRAINT, MEMORY_DECISION} <= dom, "latest-version domain"


# ══════════════════════════════════════════════════════════════════════
#  SUMMARY
# ══════════════════════════════════════════════════════════════════════

print(f"\n─── Results: {_counts['pass']} passed, {_counts['fail']} failed ───")
