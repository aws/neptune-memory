#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for the _telemetry decorator and GraphSearch-specific telemetry.

Tests T-DEC-001 through T-DEC-008 (decorator) and T-GS-001 through T-GS-003
(GraphSearch-specific metrics).

These tests call real MCP tools against a local Neptune Analytics container
and verify that the _telemetry decorator emits correct EMF telemetry records.
If the decorator is removed, these tests MUST fail.

Formal spec references: PC#2 (MCP Server Tool Dispatch), NS-042 through NS-046.
Test spec: features/telemetry-test-specification.md §4, §12.
"""
import io
import json
import os
import sys
import time

# ── Standard local-endpoint guard (CN-035) ───
if not os.environ.get("NEPTUNE_GRAPH_ID"):
    print("ERROR: Set NEPTUNE_GRAPH_ID"); sys.exit(1)
_project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _project_dir)
from neptune_memory.graph import _is_local_endpoint
if not _is_local_endpoint():
    print("FATAL: Tests MUST run against a local container."); sys.exit(1)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

import neptune_memory.telemetry as telemetry


# ── Helpers ────────────────────────────────────────────────────────────

def _capture_emf(tool_fn, *args, **kwargs):
    """Call a tool function while capturing stderr, return (result, [emf_records]).

    Redirects sys.stderr to capture EMF JSON lines emitted by _telemetry.
    Returns the tool's return value and a list of parsed EMF dicts.
    """
    captured = io.StringIO()
    old_stderr = sys.stderr
    sys.stderr = captured
    try:
        result = tool_fn(*args, **kwargs)
    finally:
        sys.stderr = old_stderr
    emf_records = []
    for line in captured.getvalue().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if "_aws" in rec and "CloudWatchMetrics" in rec.get("_aws", {}):
                emf_records.append(rec)
        except (json.JSONDecodeError, TypeError):
            pass
    return result, emf_records


def _capture_emf_error(tool_fn, *args, **kwargs):
    """Call a tool function that may return an error dict, capture stderr EMF.

    Returns (result_str, [emf_records]).
    """
    captured = io.StringIO()
    old_stderr = sys.stderr
    sys.stderr = captured
    try:
        result = tool_fn(*args, **kwargs)
    except Exception:
        result = None
    finally:
        sys.stderr = old_stderr
    emf_records = []
    for line in captured.getvalue().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if "_aws" in rec and "CloudWatchMetrics" in rec.get("_aws", {}):
                emf_records.append(rec)
        except (json.JSONDecodeError, TypeError):
            pass
    return result, emf_records


def _test_scope():
    """Create a throwaway scope for tests that need a scope_id."""
    return json.loads(ScopeCreate("test-151-scope", kind="project"))["id"]


# ── T-DEC-001: _telemetry wraps read tools ─────────────────────────────
# Verifies: PC#2 (NS-042, NS-045) — read-only tools produce EMF telemetry.
# A read tool (GraphSearch) must emit an EMF record with ToolName, Status=success,
# Duration>0. This is the critical gap: reads were previously unlogged.

@test("T-DEC-001: _telemetry wraps read tools — GraphSearch emits EMF", preamble=True)
def _():
    result, emf_records = _capture_emf(GraphSearch, query="test", types=["Issue"])
    assert emf_records, "GraphSearch must produce at least one EMF record"
    rec = emf_records[0]
    assert rec["Tool"] == "GraphSearch", f"Expected Tool=GraphSearch, got {rec['Tool']}"
    assert rec["Status"] == "success", f"Expected Status=success, got {rec['Status']}"
    assert rec["Duration"] >= 0, f"Duration must be non-negative, got {rec['Duration']}"
    assert rec["Count"] == 1, f"Count must be 1, got {rec['Count']}"
    # Verify EMF structure: _aws block with Namespace
    ns = rec["_aws"]["CloudWatchMetrics"][0]["Namespace"]
    assert ns == "NeptuneMemory", f"Namespace must be NeptuneMemory, got {ns}"


# ── T-DEC-002: _telemetry wraps write tools ────────────────────────────
# Verifies: PC#2 (NS-042, NS-045) — write tools also produce EMF telemetry
# in addition to existing audit records.

@test("T-DEC-002: _telemetry wraps write tools — TaskCreate emits EMF", preamble=True)
def _():
    scope_id = _test_scope()
    result, emf_records = _capture_emf(
        TaskCreate, title="Telemetry test task", scope_id=scope_id
    )
    # Filter for TaskCreate EMF specifically (preamble may also emit)
    task_emfs = [r for r in emf_records if r.get("Tool") == "TaskCreate"]
    assert task_emfs, "TaskCreate must produce at least one EMF record"
    rec = task_emfs[0]
    assert rec["Status"] == "success", f"Expected Status=success, got {rec['Status']}"
    assert rec["Duration"] >= 0, f"Duration must be non-negative"
    # Verify the tool actually returned a task
    data = json.loads(result)
    assert "id" in data, "TaskCreate must return an id"


# ── T-DEC-003: Duration measurement accuracy ───────────────────────────
# Verifies: PC#2 (NS-044) — Duration metric reflects actual tool execution time.
# We measure wall-clock and compare with EMF Duration.

@test("T-DEC-003: Duration measurement accuracy — wall-clock vs EMF Duration", preamble=True)
def _():
    t0 = time.time()
    result, emf_records = _capture_emf(GraphSearch, query="anything", types=["Issue"])
    wall_ms = int((time.time() - t0) * 1000)
    assert emf_records, "Must have EMF records"
    rec = emf_records[0]
    duration = rec["Duration"]
    # Duration should be within a reasonable range of wall-clock
    # It measures only the inner function, so it should be <= wall_ms
    assert duration >= 0, f"Duration must be non-negative, got {duration}"
    # Duration should not wildly exceed wall clock (allow generous tolerance for
    # graph overhead, but not 10x)
    assert duration <= wall_ms + 500, (
        f"Duration {duration}ms far exceeds wall-clock {wall_ms}ms"
    )


# ── T-DEC-004: Error path captures exception details ──────────────────
# Verifies: PC#2 (NS-046) — when a tool returns an error (e.g. invalid input),
# telemetry has Status=error, ErrorCategory set, error_message present.

@test("T-DEC-004: Error path — invalid input produces error EMF", preamble=True)
def _():
    # TaskGet with a nonexistent ID returns an error dict (via _handle_graph_errors)
    result, emf_records = _capture_emf(
        TaskGet, task_id="task/T-00000000"
    )
    assert emf_records, "Must have EMF records even on error"
    # Find the TaskGet EMF record
    task_emfs = [r for r in emf_records if r.get("Tool") == "TaskGet"]
    assert task_emfs, "TaskGet must produce EMF record"
    rec = task_emfs[0]
    # TaskGet with nonexistent ID returns {"error": ...} which _telemetry
    # detects as status=error
    assert rec["Status"] == "error", f"Expected Status=error, got {rec['Status']}"
    assert rec.get("ErrorCategory") in (
        "graph_error", "validation_error", "other"
    ), f"ErrorCategory should be set, got {rec.get('ErrorCategory')}"
    assert "error_message" in rec, "error_message property must be present"


# ── T-DEC-005: Tool call does not fail on telemetry error ──────────────
# Verifies: PC#2 halt condition — if telemetry.emit() raises,
# the tool still returns normally.

@test("T-DEC-005: Tool result unaffected by telemetry.emit() failure", preamble=True)
def _():
    original_emit = telemetry.emit

    def broken_emit(*args, **kwargs):
        raise RuntimeError("Simulated telemetry failure")

    telemetry.emit = broken_emit
    try:
        # GraphSearch should still work even though emit is broken
        result = GraphSearch(query="test", types=["Issue"])
        # Should not raise — tool must survive telemetry failure
        data = json.loads(result)
        # Result should be a normal response, not an error
        assert "error" not in data or data.get("results") is not None, (
            "Tool should return normally despite telemetry failure"
        )
    finally:
        telemetry.emit = original_emit


# ── T-DEC-006: GraphSearch-specific properties ─────────────────────────
# Verifies: NS-034 — GraphSearch telemetry includes result_count.
# query_text removed

@test("T-DEC-006: GraphSearch includes result_count property", preamble=True)
def _():
    # Create some data to ensure results
    scope_id = _test_scope()
    IBISCreateIssue(text="Telemetry test issue for search", scope_id=scope_id)

    result, emf_records = _capture_emf(
        GraphSearch, query="Telemetry test issue", types=["Issue"]
    )
    gs_emfs = [r for r in emf_records if r.get("Tool") == "GraphSearch"]
    assert gs_emfs, "GraphSearch must produce EMF records"
    rec = gs_emfs[0]
    assert "result_count" in rec, "result_count property must be present"
    assert isinstance(rec["result_count"], int), "result_count must be an integer"
    # query_text removed — must never appear
    assert "query_text" not in rec, (
        "query_text must never appear in telemetry"
    )


# ── T-DEC-007: Args shape logging (not values — privacy) ──────────────
# Verifies: telemetry records which parameters were
# provided but NOT their values. We check that entity_type is present for
# entity-specific tools (a form of shape metadata) but no raw argument values.

@test("T-DEC-007: Entity-type property present, raw arg values absent", preamble=True)
def _():
    scope_id = _test_scope()
    result, emf_records = _capture_emf(
        TaskCreate, title="Args shape test task", scope_id=scope_id
    )
    task_emfs = [r for r in emf_records if r.get("Tool") == "TaskCreate"]
    assert task_emfs, "TaskCreate must produce EMF record"
    rec = task_emfs[0]
    # entity_type is a form of args shape metadata (which entity was targeted)
    assert rec.get("entity_type") == "Task", (
        f"entity_type should be 'Task', got {rec.get('entity_type')}"
    )
    # Verify raw argument values are NOT in the record
    assert "Args shape test task" not in json.dumps(rec), (
        "Raw argument value 'Args shape test task' must not appear in EMF record"
    )
    assert scope_id not in json.dumps(rec), (
        "Raw scope_id value must not appear in EMF record"
    )


# ── T-DEC-008: session_id and graph_id populated ──────────────────────
# Verifies: NS-029, NS-030 — every EMF record includes non-empty session_id
# and graph_id properties.

@test("T-DEC-008: session_id and graph_id are non-empty in every EMF record", preamble=True)
def _():
    result, emf_records = _capture_emf(GraphSearch, query="session check", types=["Issue"])
    assert emf_records, "Must have EMF records"
    for rec in emf_records:
        assert rec.get("graph_id"), (
            f"graph_id must be non-empty, got {rec.get('graph_id')!r}"
        )
        assert isinstance(rec["graph_id"], str), "graph_id must be a string"
        assert rec["graph_id"] != "unknown", "graph_id must not be 'unknown'"
        assert rec.get("session_id"), (
            f"session_id must be non-empty, got {rec.get('session_id')!r}"
        )
        assert isinstance(rec["session_id"], str), "session_id must be a string"
        assert rec["session_id"] != "unknown", "session_id must not be 'unknown'"


# ── T-GS-001: Result count metric ─────────────────────────────────────
# Verifies: NS-034 — GraphSearch telemetry includes result_count for every
# search. Zero-result searches are explicitly tracked (search miss signal).

@test("T-GS-001: GraphSearch result_count matches actual results", preamble=True)
def _():
    # Search for something that won't exist → 0 results
    result, emf_records = _capture_emf(
        GraphSearch, query="xyzzy_nonexistent_12345", types=["Issue"]
    )
    gs_emfs = [r for r in emf_records if r.get("Tool") == "GraphSearch"]
    assert gs_emfs, "GraphSearch must produce EMF records"
    rec = gs_emfs[0]
    assert "result_count" in rec, "result_count must be present"
    assert rec["result_count"] == 0, (
        f"Zero-result search must have result_count=0, got {rec['result_count']}"
    )

    # Now create data and search for it
    IBISCreateIssue(text="GS001 unique marker issue")
    result2, emf_records2 = _capture_emf(
        GraphSearch, query="GS001 unique marker", types=["Issue"]
    )
    gs_emfs2 = [r for r in emf_records2 if r.get("Tool") == "GraphSearch"]
    assert gs_emfs2, "Second GraphSearch must produce EMF records"
    rec2 = gs_emfs2[0]
    # Actual data in the graph → result_count should be > 0
    actual_data = json.loads(result2)
    actual_count = len(actual_data.get("results", []))
    assert rec2["result_count"] == actual_count, (
        f"result_count {rec2['result_count']} must match actual count {actual_count}"
    )


# ── T-GS-002: Latency breakdown ───────────────────────────────────────
# Verifies: NS-022, NS-023 — GraphSearch telemetry breaks down latency into
# sub-components (neptune_ms, bedrock_ms from _drain_timing).

@test("T-GS-002: GraphSearch includes latency breakdown from _drain_timing", preamble=True)
def _():
    # Vector search triggers Neptune + Bedrock calls, populating _timing
    result, emf_records = _capture_emf(
        GraphSearch, query="latency breakdown test", types=["Issue"]
    )
    gs_emfs = [r for r in emf_records if r.get("Tool") == "GraphSearch"]
    assert gs_emfs, "GraphSearch must produce EMF records"
    rec = gs_emfs[0]
    # At minimum, neptune_ms and/or neptune_count should be present
    # (GraphSearch always queries Neptune; bedrock_ms is present for vector search)
    has_timing = any(
        k in rec for k in ("neptune_ms", "neptune_count", "bedrock_ms", "s3_ms", "index_ms")
    )
    assert has_timing, (
        f"GraphSearch EMF must include at least one timing breakdown property. "
        f"Present keys: {[k for k in rec.keys() if k.endswith('_ms') or k.endswith('_count')]}"
    )
    # If neptune_ms is present, it should be non-negative
    if "neptune_ms" in rec:
        assert rec["neptune_ms"] >= 0, f"neptune_ms must be >= 0, got {rec['neptune_ms']}"
    if "neptune_count" in rec:
        assert rec["neptune_count"] >= 1, (
            f"neptune_count must be >= 1 for a real query, got {rec['neptune_count']}"
        )


# ── T-GS-003: Search miss detection ───────────────────────────────────
# Verifies: Search misses (result_count=0) are distinguishable from searches
# with results in the telemetry stream.

@test("T-GS-003: Search miss (result_count=0) is distinguishable from hits", preamble=True)
def _():
    # Miss
    _, miss_emfs = _capture_emf(
        GraphSearch, query="zzz_will_not_match_anything_98765", types=["Issue"]
    )
    miss_recs = [r for r in miss_emfs if r.get("Tool") == "GraphSearch"]
    assert miss_recs, "Miss search must produce EMF"
    miss_count = miss_recs[0].get("result_count", -1)
    assert miss_count == 0, f"Miss should have result_count=0, got {miss_count}"

    # Hit — create an issue first
    IBISCreateIssue(text="GS003 hit marker unique")
    _, hit_emfs = _capture_emf(
        GraphSearch, query="GS003 hit marker unique", types=["Issue"]
    )
    hit_recs = [r for r in hit_emfs if r.get("Tool") == "GraphSearch"]
    assert hit_recs, "Hit search must produce EMF"
    hit_count = hit_recs[0].get("result_count", -1)
    # The two searches are distinguishable: miss has 0, hit has > 0
    assert miss_count != hit_count or hit_count > 0, (
        f"Misses (count={miss_count}) must be distinguishable from hits (count={hit_count})"
    )
    assert hit_count >= 0, f"Hit result_count must be non-negative, got {hit_count}"


# ── T-GS-004: index_ms populated for episode daemon search ──
# Verifies: When GraphSearch hits the Tantivy daemon (types includes Episode),
# the index_ms sub-duration is populated in the EMF record. This is the
# integration test — it calls the real GraphSearch (against the real Neptune
# container), which calls _merge_daemon, which wraps _daemon_search with
# timing. The daemon itself is mocked with a measurable delay so index_ms > 0
# regardless of whether the real daemon is running. If the server.py fix is
# reverted (_timing import removed), index_ms disappears from the EMF.

@test("T-GS-004: index_ms populated when episode daemon is queried", preamble=True)
def _():
    from unittest.mock import patch
    import neptune_memory.server as _srv
    from neptune_memory.vocab import MEMORY_EPISODE as _ME

    # Mock the daemon with a 15ms delay — enough to produce index_ms > 0
    # even after int() truncation. The rest of GraphSearch (Neptune queries,
    # Bedrock embedding, type resolution) runs for real.
    def _slow_daemon(*a, **kw):
        time.sleep(0.020)
        return [{"@id": "episode/E-timing-test", "created": "2026-01-01T00:00:00Z",
                 "score": 1.0, "description": "timing integration test"}]

    def _passthrough_normalize(results):
        return [dict(r, **{"@type": _ME}) for r in results]

    with patch.object(_srv, "_daemon_search", side_effect=_slow_daemon), \
         patch.object(_srv, "_normalize_daemon", side_effect=_passthrough_normalize):
        _, emfs = _capture_emf(
            GraphSearch, query="timing integration test", types=["Episode"]
        )
    gs_emfs = [r for r in emfs if r.get("Tool") == "GraphSearch"]
    assert gs_emfs, "GraphSearch must produce EMF records"
    rec = gs_emfs[0]
    assert "index_ms" in rec, (
        f"index_ms must be present in EMF when Episode daemon is queried. "
        f"Keys with _ms: {[k for k in rec if k.endswith('_ms')]}"
    )
    assert isinstance(rec["index_ms"], (int, float)), (
        f"index_ms must be numeric, got {type(rec['index_ms'])}"
    )
    assert rec["index_ms"] >= 10, (
        f"index_ms must be >= 10 after a 20ms daemon call, got {rec['index_ms']}"
    )


@test("T-GS-005: index_ms absent when daemon not queried", preamble=True)
def _():
    # Search for Issues only — daemon should not be called
    IBISCreateIssue(text="index_ms negative test issue")
    _, emfs = _capture_emf(
        GraphSearch, query="index_ms negative test", types=["Issue"]
    )
    gs_emfs = [r for r in emfs if r.get("Tool") == "GraphSearch"]
    assert gs_emfs, "GraphSearch must produce EMF records"
    rec = gs_emfs[0]
    assert "index_ms" not in rec, (
        f"index_ms must NOT be present when daemon is not queried (types=['Issue']). "
        f"Got index_ms={rec.get('index_ms')}"
    )


@test("T-DEC-ConstraintUpdate: the new versioned write tool emits EMF (AutoSDE NS-042)", preamble=True)
def _():
    from neptune_memory.server import ConstraintAdd, ConstraintUpdate
    cid = json.loads(ConstraintAdd(text="emf", source_decision=_quick_decision()))["id"]
    result, emf_records = _capture_emf(
        ConstraintUpdate, constraint_id=cid, expected_version=0, text="emf v2")
    assert "error" not in json.loads(result), result
    recs = [r for r in emf_records if r.get("Tool") == "ConstraintUpdate"]
    assert recs and recs[0]["Status"] == "success", emf_records


# ── Run ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print(f"\n  test_151_telemetry_decorator: {_counts['pass']} passed, {_counts['fail']} failed")
