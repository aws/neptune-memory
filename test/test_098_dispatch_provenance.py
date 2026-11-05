#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Worker dispatch provenance tests.

Tests the memory:dispatchedBy edge written by Submit() — dispatch audit trail.

Tests:
  DSP01: Submit creates dispatchedBy edge from Task to caller's Session.
  DSP02: Re-submit of a backlog task is a new dispatch generation: one edge per Submit (2.39.11).
  DSP03: dispatchedBy edge has dcterms:created timestamp.
  DSP04: Re-submit on already-active task returns 'already active', no new edge.
  DSP05: Submit on terminal task returns error, no dispatchedBy edge.
  DSP06: Submit creates prov:wasAttributedTo Session→Agent edge.
  DSP07: Submit FAILS and queues nothing when the dispatchedBy write fails (design 3c, v10).
  DSP08: Zero-row CAS (task left backlog) — record_failed, nothing queued (design 3c, v10).
  DSP07/08 pin the bump-first path (supervisor older than FILE_FIRST_MIN_VERSION).
  DSP09: file-first: a failed record asks nothing; only an inert future file stays.

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json, os, sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.vocab import (
    MEMORY_DISPATCHED_BY, MEMORY_SESSION, DCTERMS_CREATED,
    PROV_ATTRIBUTED_TO, PROV_SOFTWARE_AGENT, MEMORY_DISPATCH_GEN,
)
from neptune_memory.graph import _get_session_id, _query_read, _query_write


def _make_scope():
    """Create a fresh scope for each test (preamble wipes graph)."""
    s = json.loads(ScopeCreate('test-dispatch-provenance', kind='project'))
    return s['id']


def _count_dispatched_by(task_id: str) -> int:
    """Count dispatchedBy edges on a task."""
    rows = _query_read(
        f"MATCH (t {{id: $tid}})-[e:`{MEMORY_DISPATCHED_BY}`]->(s) "
        f"RETURN count(e) AS cnt",
        {"tid": task_id})
    return rows[0]["cnt"] if rows else 0


def _get_dispatched_by_sessions(task_id: str) -> list[dict]:
    """Get all dispatchedBy targets with timestamps."""
    rows = _query_read(
        f"MATCH (t {{id: $tid}})-[e:`{MEMORY_DISPATCHED_BY}`]->(s) "
        f"RETURN s.id AS session_id, e.`{DCTERMS_CREATED}` AS ts "
        f"ORDER BY e.`{DCTERMS_CREATED}`",
        {"tid": task_id})
    return rows


@test("DSP01: Submit creates dispatchedBy edge")
def test_DSP01_submit_creates_dispatched_by():
    sid = _make_scope()
    t = json.loads(TaskCreate(title="DSP01 test task", scope_id=sid))
    tid = t["id"]
    assert _count_dispatched_by(tid) == 0
    r = json.loads(Submit(task_id=tid))
    assert r.get("status") == "submitted"
    assert _count_dispatched_by(tid) == 1
    sessions = _get_dispatched_by_sessions(tid)
    assert sessions[0]["session_id"] == _get_session_id()


@test("DSP02: Re-submit of a backlog task records one edge per Submit (new generation)")
def test_DSP02_resubmit_new_generation():
    sid = _make_scope()
    t = json.loads(TaskCreate(title="DSP02 test task", scope_id=sid))
    tid = t["id"]
    r1 = json.loads(Submit(task_id=tid))
    assert _count_dispatched_by(tid) == 1
    # Every Submit of a backlog task is a new dispatch generation
    # (memory:dispatch_gen), so each records its own edge.
    r2 = json.loads(Submit(task_id=tid))
    assert (r1["dispatch_gen"], r2["dispatch_gen"]) == (1, 2), (r1, r2)
    assert _count_dispatched_by(tid) == 2
    sessions = _get_dispatched_by_sessions(tid)
    assert len(sessions) == 2


@test("DSP03: dispatchedBy edge carries dcterms:created timestamp")
def test_DSP03_edge_has_timestamp():
    sid = _make_scope()
    t = json.loads(TaskCreate(title="DSP03 test task", scope_id=sid))
    tid = t["id"]
    Submit(task_id=tid)
    sessions = _get_dispatched_by_sessions(tid)
    assert sessions[0]["ts"] is not None
    assert len(str(sessions[0]["ts"])) > 10


@test("DSP04: Re-submit on already-active task returns 'already active', no new edge")
def test_DSP04_active_resubmit():
    """After Claim() transitions task to active, re-submit should return
    'already active' via the is_active() check in Submit(), and NOT write
    a second dispatchedBy edge."""
    sid = _make_scope()
    t = json.loads(TaskCreate(title="DSP04 test task", scope_id=sid))
    tid = t["id"]
    r1 = json.loads(Submit(task_id=tid))
    assert r1.get("status") == "submitted"
    assert _count_dispatched_by(tid) == 1
    # Claim transitions to active
    Claim(task_id=tid)
    r2 = json.loads(Submit(task_id=tid))
    assert r2.get("status") == "already_submitted"
    assert "already active" in r2.get("note", "")
    # No new edge — active path returns before dispatchedBy write
    assert _count_dispatched_by(tid) == 1


@test("DSP05: Submit on terminal task returns error, no new dispatchedBy")
def test_DSP05_terminal_task_no_edge():
    sid = _make_scope()
    t = json.loads(TaskCreate(title="DSP05 test task", scope_id=sid))
    tid = t["id"]
    TaskUpdate(task_id=tid, status="superseded", outcome="test")
    r = json.loads(Submit(task_id=tid))
    assert r.get("error") == "terminal"
    assert _count_dispatched_by(tid) == 0


@test("DSP06: Submit creates prov:wasAttributedTo Session→Agent edge")
def test_DSP06_submit_session_agent_attribution():
    """Regression test: _ensure_agent_node() return value was
    discarded without creating Session→Agent attribution edge. On idempotent
    paths where _next_interaction() is never called, the attribution edge
    must still exist because Submit()'s dispatch provenance query MERGEs it."""
    sid = _make_scope()
    t = json.loads(TaskCreate(title="DSP06 test task", scope_id=sid))
    tid = t["id"]

    # First submit — creates dispatchedBy + wasAttributedTo
    Submit(task_id=tid)
    session_id = _get_session_id()

    # Verify Session→Agent attribution edge exists
    rows = _query_read(
        f"MATCH (s {{id: $sid}})-[:`{PROV_ATTRIBUTED_TO}`]->(a:`{PROV_SOFTWARE_AGENT}`) "
        f"RETURN a.id AS agent_id",
        {"sid": session_id})
    assert len(rows) >= 1, f"No wasAttributedTo edge from Session {session_id} to Agent"
    assert rows[0]["agent_id"] is not None

    # Re-submit (a new dispatch generation) — the attribution MERGE runs
    # again and must not duplicate the edge
    r2 = json.loads(Submit(task_id=tid))
    assert r2.get("status") == "submitted" and r2.get("dispatch_gen") == 2, r2

    # Verify edge still exists (MERGE is idempotent — no duplicates, still present)
    # Filter to Agent targets only — v2.31.1 added Session→Person attribution
    rows2 = _query_read(
        f"MATCH (s {{id: $sid}})-[:`{PROV_ATTRIBUTED_TO}`]->(a:`{PROV_SOFTWARE_AGENT}`) "
        f"RETURN count(*) AS cnt",
        {"sid": session_id})
    assert rows2[0]["cnt"] == 1, "wasAttributedTo Session→Agent edge should not be duplicated by MERGE"


@test("DSP07: Submit fails and queues nothing when the dispatchedBy write fails")
def test_DSP07_failed_record_queues_nothing():
    """Design 3c (v10): capacity check -> record -> enqueue. A record that
    cannot be written fails the Submit; nothing is queued (T-PROV-01)."""
    import unittest.mock
    from neptune_memory.dispatch import is_pending
    sid = _make_scope()
    t = json.loads(TaskCreate(title="DSP07 test task", scope_id=sid))
    tid = t["id"]

    # Patch _query_write to raise on the dispatchedBy call, but allow
    # the dispatch enqueue (file-based) to proceed normally.
    original_query_write = _query_write
    call_count = [0]

    def _failing_query_write(cypher, *args, **kwargs):
        call_count[0] += 1
        # Fail only the dispatchedBy write; the dispatch_gen bump (before
        # enqueue) is not best-effort and must succeed.
        if "dispatchedBy" in cypher:
            raise RuntimeError("Simulated graph failure for DSP07")
        return original_query_write(cypher, *args, **kwargs)

    # Bump-first path (supervisor older than FILE_FIRST_MIN_VERSION). The
    # file-first path asks nothing and keeps an inert future file: DSP09.
    with unittest.mock.patch("neptune_memory.dispatch.supervisor_keeps_future_gen",
                             return_value=False), \
         unittest.mock.patch("neptune_memory.server._query_write", side_effect=_failing_query_write):
        try:
            Submit(task_id=tid)
            raised = False
        except RuntimeError:
            raised = True
    assert raised, "Submit must fail when the dispatch record cannot be written"
    assert not is_pending(tid), "nothing may be queued without a record"
    assert _count_dispatched_by(tid) == 0


@test("DSP08: Zero-row CAS — record_failed, nothing queued")
def test_DSP08_zero_row_cas():
    """The CAS on backlog matches nothing (the task left backlog, or was
    deleted, between the status read and the write): Submit returns
    record_failed and queues nothing."""
    import unittest.mock
    from neptune_memory.dispatch import is_pending
    sid = _make_scope()
    t = json.loads(TaskCreate(title="DSP08 test task", scope_id=sid))
    tid = t["id"]
    real_qw = _query_write

    def mock_write(cypher, params=None, **kw):
        if "dispatchedBy" in cypher:
            return []
        return real_qw(cypher, params, **kw)

    with unittest.mock.patch("neptune_memory.dispatch.supervisor_keeps_future_gen",
                             return_value=False), \
         unittest.mock.patch("neptune_memory.server._query_write", side_effect=mock_write):
        r = json.loads(Submit(task_id=tid))
    assert r.get("error") == "record_failed", r
    assert not is_pending(tid)
    assert _count_dispatched_by(tid) == 0


@test("DSP09: file-first: a failed record asks nothing and leaves only an inert future file")
def test_DSP09_file_first_failed_record():
    """File-first Submit: file g(n+1), record, bump. A record
    CAS miss returns record_failed before the bump: dispatch_gen is unchanged,
    no record, and the g1 file stays (another Submit may rely on it)."""
    import unittest.mock
    from neptune_memory.dispatch import list_pending_entries, unlink_pending
    sid = _make_scope()
    tid = json.loads(TaskCreate(title="DSP09 test task", scope_id=sid))["id"]
    real_qw = _query_write

    def mock_write(cypher, params=None, **kw):
        if "dispatchedBy" in cypher:
            return []
        return real_qw(cypher, params, **kw)
    try:
        with unittest.mock.patch("neptune_memory.dispatch.supervisor_keeps_future_gen",
                                 return_value=True), \
             unittest.mock.patch("neptune_memory.server._query_write", side_effect=mock_write):
            r = json.loads(Submit(task_id=tid))
        assert r.get("error") == "record_failed", r
        assert _count_dispatched_by(tid) == 0
        rows = _query_read("MATCH (t {id: $id}) RETURN coalesce(t.`"
                           + MEMORY_DISPATCH_GEN + "`, 0) AS g", {"id": tid})
        assert int(rows[0]["g"]) == 0, rows                  # nothing asked
        assert [g for i, g, _n in list_pending_entries() if i == tid] == [1]
    finally:
        unlink_pending(tid)


if __name__ == "__main__":
    pass  # tests run at import time via @test decorator
