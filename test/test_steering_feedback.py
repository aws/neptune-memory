#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SteeringFeedback tool tests — per MCA Epoch 1 design §10.

Unit tests (1–7): signal validation, reason enforcement, annotation creation.
Integration tests (13–16): SKOS hierarchy, analysis queries, tag resolution,
  missing tag detection.
Scenario tests (17–18): steering rule feedback, cross-scope Issue feedback.
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.graph import (
    _query, _raw_query, _resolve_id,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bootstrap_steering_tags():
    """Create the steering-feedback SKOS hierarchy in the test graph.

    Must be called after _preamble() clears the graph. These tags
    exist in production (created by TagCreate at deployment) but
    the test container needs them bootstrapped per-test.
    """
    TagCreate(label="steering-feedback", facet="lifecycle")
    TagCreate(label="steering-aha", facet="lifecycle", broader="steering-feedback")
    TagCreate(label="steering-known", facet="lifecycle", broader="steering-feedback")
    TagCreate(label="steering-noise", facet="lifecycle", broader="steering-feedback")
    TagCreate(label="steering-wrong", facet="lifecycle", broader="steering-feedback")


def _create_target(label="steering"):
    """Create a minimal steering rule Resource for use as a feedback target."""
    _bootstrap_steering_tags()
    result = json.loads(ResourceCreate(
        title="Test steering rule",
        source="https://example.com/test-rule",
        tags=[label],
        scope_id=None))
    return result["id"]


def _create_issue_target():
    """Create a cross-scope Issue for use as a feedback target."""
    _bootstrap_steering_tags()
    result = json.loads(IBISCreateIssue(
        text="Cross-scope dependency: test dependency",
        scope_id=None))
    return result["id"]


def _get_annotation(aid):
    """Fetch annotation node with all edges."""
    rows = _query(
        f"MATCH (a {{id: $aid}}) "
        f"OPTIONAL MATCH (a)-[:`{OA_HAS_TARGET}`]->(t) "
        f"OPTIONAL MATCH (a)-[:`{DCTERMS_SUBJECT}`]->(c:`{SKOS_CONCEPT}`) "
        f"RETURN a.`{OA_BODY_VALUE}` AS reason, "
        f"a.`{DCTERMS_CREATOR}` AS creator, "
        f"t.id AS target, "
        f"c.`{SKOS_PREF_LABEL}` AS tag",
        {"aid": aid})
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Unit tests (1–7)
# ---------------------------------------------------------------------------

@test("§10.1: Valid aha signal with reason → annotation created, tagged steering-aha, bodyValue = reason")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="aha",
                                          reason="Changed my approach to use batching"))
    assert "id" in result, f"Expected annotation ID, got {result}"
    assert result["signal"] == "aha"
    ann = _get_annotation(result["id"])
    assert ann is not None, "Annotation not found in graph"
    assert ann["reason"] == "Changed my approach to use batching"
    assert ann["tag"] == "steering-aha"
    assert ann["target"] == tid


@test("§10.2: Valid noise signal without reason → annotation created, tagged steering-noise, no bodyValue")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="noise"))
    assert "id" in result
    assert result["signal"] == "noise"
    ann = _get_annotation(result["id"])
    assert ann is not None
    assert ann["reason"] is None
    assert ann["tag"] == "steering-noise"


@test("§10.3: Aha without reason → error reason_required")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="aha"))
    assert result.get("error") == "reason_required", f"Expected reason_required, got {result}"


@test("§10.4: Wrong without reason → error reason_required")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="wrong"))
    assert result.get("error") == "reason_required", f"Expected reason_required, got {result}"


@test("§10.5: Invalid signal value → error invalid_signal")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="great"))
    assert result.get("error") == "invalid_signal", f"Expected invalid_signal, got {result}"


@test("§10.6: Non-existent target_id → error (target not found)")
def _():
    _bootstrap_steering_tags()
    result = json.loads(SteeringFeedback(
        target_id="R-nonexistent99", signal="noise"))
    # Pre-check validates target existence before creating annotation
    assert result.get("error") == "not_found", f"Expected not_found, got {result}"


@test("§10.7: Known signal with optional reason → annotation created, tagged steering-known, bodyValue = reason")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="known",
                                          reason="Already aware of this constraint"))
    assert "id" in result
    ann = _get_annotation(result["id"])
    assert ann is not None
    assert ann["tag"] == "steering-known"
    assert ann["reason"] == "Already aware of this constraint"


# ---------------------------------------------------------------------------
# Boundary tests (8–12)
# ---------------------------------------------------------------------------

@test("§10.8: Empty string signal → error invalid_signal")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal=""))
    assert result.get("error") == "invalid_signal"


@test("§10.9: Case normalization — 'AHA' and ' aha ' accepted as 'aha'")
def _():
    tid = _create_target()
    r1 = json.loads(SteeringFeedback(target_id=tid, signal="AHA",
                                      reason="uppercase test"))
    assert r1.get("signal") == "aha", f"Uppercase AHA failed: {r1}"
    tid2 = _create_target()
    r2 = json.loads(SteeringFeedback(target_id=tid2, signal=" aha ",
                                      reason="padded test"))
    assert r2.get("signal") == "aha", f"Padded ' aha ' failed: {r2}"


@test("§10.10: Empty string reason for required signal → error reason_required")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="aha", reason=""))
    assert result.get("error") == "reason_required", f"Empty reason should fail: {result}"


# ---------------------------------------------------------------------------
# Integration tests (13–16)
# ---------------------------------------------------------------------------

@test("§10.13: SKOS hierarchy — steering-feedback has exactly 4 narrower children")
def _():
    _bootstrap_steering_tags()
    rows = _query(
        f"MATCH (p:`{SKOS_CONCEPT}` {{`{SKOS_PREF_LABEL}`: 'steering-feedback'}})"
        f"-[:`{SKOS_NARROWER}`]->(c) "
        f"RETURN c.`{SKOS_PREF_LABEL}` AS label ORDER BY label",
        {})
    labels = [r["label"] for r in rows]
    assert labels == ["steering-aha", "steering-known", "steering-noise", "steering-wrong"], \
        f"Expected 4 children, got {labels}"


@test("§10.14: Analysis query — create 2 annotations, query returns both")
def _():
    tid = _create_target()
    r1 = json.loads(SteeringFeedback(target_id=tid, signal="aha",
                                      reason="Changed approach"))
    r2 = json.loads(SteeringFeedback(target_id=tid, signal="noise"))
    assert "id" in r1 and "id" in r2, f"Setup failed: {r1}, {r2}"

    # Run the "All steering feedback" analysis query from §9
    rows = _query(
        f"MATCH (parent {{`{SKOS_PREF_LABEL}`: 'steering-feedback'}})"
        f"  -[:`{SKOS_NARROWER}`]->(signal)"
        f"  <-[:`{DCTERMS_SUBJECT}`]-(a:`{OA_ANNOTATION}`)"
        f"  -[:`{OA_HAS_TARGET}`]->(t) "
        f"RETURN signal.`{SKOS_PREF_LABEL}` AS signal, "
        f"a.`{OA_BODY_VALUE}` AS reason "
        f"ORDER BY a.`{DCTERMS_CREATED}` DESC LIMIT 100",
        {})
    signals = {r["signal"] for r in rows}
    assert "steering-aha" in signals, f"Missing aha in {signals}"
    assert "steering-noise" in signals, f"Missing noise in {signals}"


@test("§10.15: Tag resolution — annotation uses existing SKOS concept, not a new one")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="aha",
                                          reason="Tag resolution test"))
    assert "id" in result
    # Verify the annotation's dcterms:subject points to the bootstrapped concept
    rows = _query(
        f"MATCH (a {{id: $aid}})-[:`{DCTERMS_SUBJECT}`]->(c:`{SKOS_CONCEPT}`) "
        f"RETURN c.id AS cid, c.`{SKOS_PREF_LABEL}` AS label",
        {"aid": result["id"]})
    assert len(rows) == 1, f"Expected 1 tag edge, got {len(rows)}"
    assert rows[0]["label"] == "steering-aha"
    # Verify this concept has the narrower edge from parent (bootstrapped, not auto-created)
    parent_rows = _query(
        f"MATCH (p:`{SKOS_CONCEPT}` {{`{SKOS_PREF_LABEL}`: 'steering-feedback'}})"
        f"-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN count(c) AS cnt",
        {"cid": rows[0]["cid"]})
    assert parent_rows[0]["cnt"] == 1, "Tag should be a child of steering-feedback"


# ---------------------------------------------------------------------------
# Scenario tests (17–18)
# ---------------------------------------------------------------------------

@test("§10.17: Scenario — steering rule Resource gets aha feedback with full provenance")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(
        target_id=tid, signal="aha",
        reason="Changed my approach to X"))
    assert "id" in result
    aid = result["id"]
    # (a) oa:hasTarget → target
    rows = _query(f"MATCH (a {{id: $aid}})-[:`{OA_HAS_TARGET}`]->(t) RETURN t.id AS tid",
                  {"aid": aid})
    assert rows and rows[0]["tid"] == tid, "hasTarget edge missing"
    # (b) dcterms:subject → steering-aha
    rows = _query(f"MATCH (a {{id: $aid}})-[:`{DCTERMS_SUBJECT}`]->(c) "
                  f"RETURN c.`{SKOS_PREF_LABEL}` AS label", {"aid": aid})
    assert rows and rows[0]["label"] == "steering-aha"
    # (c) oa:bodyValue
    rows = _query(f"MATCH (a {{id: $aid}}) RETURN a.`{OA_BODY_VALUE}` AS reason", {"aid": aid})
    assert rows and rows[0]["reason"] == "Changed my approach to X"
    # (d) dcterms:creator
    rows = _query(f"MATCH (a {{id: $aid}}) RETURN a.`{DCTERMS_CREATOR}` AS creator", {"aid": aid})
    assert rows and rows[0]["creator"] is not None
    # (e) prov:wasGeneratedBy → Interaction
    rows = _query(f"MATCH (a {{id: $aid}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
                  {"aid": aid})
    assert rows and rows[0]["iid"] is not None, "wasGeneratedBy edge missing"


@test("§10.18: Scenario — cross-scope Issue gets known feedback")
def _():
    tid = _create_issue_target()
    result = json.loads(SteeringFeedback(target_id=tid, signal="known"))
    assert "id" in result
    aid = result["id"]
    # Verify target edge points to Issue
    rows = _query(f"MATCH (a {{id: $aid}})-[:`{OA_HAS_TARGET}`]->(t) RETURN t.id AS tid",
                  {"aid": aid})
    assert rows and rows[0]["tid"] == tid
    # Verify tag is steering-known
    rows = _query(f"MATCH (a {{id: $aid}})-[:`{DCTERMS_SUBJECT}`]->(c) "
                  f"RETURN c.`{SKOS_PREF_LABEL}` AS label", {"aid": aid})
    assert rows and rows[0]["label"] == "steering-known"
    # No bodyValue (reason not provided)
    rows = _query(f"MATCH (a {{id: $aid}}) RETURN a.`{OA_BODY_VALUE}` AS reason", {"aid": aid})
    assert rows and rows[0]["reason"] is None


# ---------------------------------------------------------------------------
# Additional tests (11, 12, 16, 19 — identified by adversarial review)
# ---------------------------------------------------------------------------

@test("§10.11: Very long reason (>4KB) → accepted, stored in oa:bodyValue")
def _():
    tid = _create_target()
    long_reason = "x" * 5000  # 5KB reason
    result = json.loads(SteeringFeedback(
        target_id=tid, signal="aha", reason=long_reason))
    assert "id" in result, f"Long reason should be accepted: {result}"
    ann = _get_annotation(result["id"])
    assert ann is not None
    assert len(ann["reason"]) == 5000, f"Reason truncated: {len(ann['reason'])}"


@test("§10.12: Target_id resolving to Scope → accepted (open-world hasTarget)")
def _():
    _bootstrap_steering_tags()
    # Create a scope and use it as target — oa:hasTarget is open-world
    scope_result = json.loads(ScopeCreate(name="test-feedback-scope", kind="feature"))
    scope_id = scope_result["id"]
    result = json.loads(SteeringFeedback(
        target_id=scope_id, signal="noise"))
    assert "id" in result, f"Scope target should be accepted: {result}"
    ann = _get_annotation(result["id"])
    assert ann is not None
    assert ann["tag"] == "steering-noise"


@test("§10.20: Valid wrong signal with reason → annotation created, tagged steering-wrong")
def _():
    tid = _create_target()
    result = json.loads(SteeringFeedback(
        target_id=tid, signal="wrong", reason="Dependency was removed in commit abc"))
    assert "error" not in result, f"Expected success: {result}"
    assert "id" in result, f"Missing annotation ID: {result}"
    aid = result["id"]
    # Verify tag
    rows = _query(
        f"MATCH (a {{id: $aid}})-[:`{DCTERMS_SUBJECT}`]->(c:`{SKOS_CONCEPT}`) "
        f"RETURN c.`{SKOS_PREF_LABEL}` AS tag",
        {"aid": aid})
    assert rows and rows[0]["tag"] == "steering-wrong", f"Expected steering-wrong tag: {rows}"
    # Verify reason stored
    rows2 = _query(
        f"MATCH (a {{id: $aid}}) RETURN a.`{OA_BODY_VALUE}` AS reason",
        {"aid": aid})
    assert rows2 and rows2[0]["reason"] == "Dependency was removed in commit abc"


@test("§10.16: Missing tag hierarchy → error tag_not_found", preamble=True)
def _():
    # preamble=True runs bootstrap which NOW creates steering SKOS concepts.
    # Delete them to test the missing-tag error path.
    from neptune_memory.graph import _raw_query
    _raw_query(
        f"MATCH (c:`{SKOS_CONCEPT}`) "
        f"WHERE c.`{SKOS_PREF_LABEL}` STARTS WITH 'steering-' "
        f"DETACH DELETE c")
    # Create a minimal target
    result = json.loads(ResourceCreate(
        title="Test target for missing tags",
        source="https://example.com/no-tags"))
    tid = result["id"]
    result = json.loads(SteeringFeedback(target_id=tid, signal="aha",
                                          reason="This should fail"))
    assert result.get("error") == "tag_not_found", f"Expected tag_not_found, got {result}"
    assert "steering-aha" in result.get("message", ""), \
        f"Message should name the missing concept: {result}"


@test("§10.19: Sequential feedback — two signals on same target, both created correctly")
def _():
    tid = _create_target()
    r1 = json.loads(SteeringFeedback(
        target_id=tid, signal="aha", reason="Changed approach"))
    r2 = json.loads(SteeringFeedback(
        target_id=tid, signal="noise"))
    assert "id" in r1 and "id" in r2, f"Both should succeed: {r1}, {r2}"
    # Verify 2 distinct annotations, each with correct tag
    rows = _query(
        f"MATCH (a:`{OA_ANNOTATION}`)-[:`{OA_HAS_TARGET}`]->(t {{id: $tid}}) "
        f"MATCH (a)-[:`{DCTERMS_SUBJECT}`]->(c:`{SKOS_CONCEPT}`) "
        f"RETURN a.id AS aid, c.`{SKOS_PREF_LABEL}` AS tag "
        f"ORDER BY tag",
        {"tid": tid})
    assert len(rows) == 2, f"Expected 2 annotations, got {len(rows)}"
    tags = {r["tag"] for r in rows}
    assert tags == {"steering-aha", "steering-noise"}, f"Wrong tags: {tags}"
