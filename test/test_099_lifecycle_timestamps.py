#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Task lifecycle timestamp tests.

Tests completed_at and submitted_at properties.

Tests:
  TS01: TaskUpdate(status="done") sets completed_at on the task node.
  TS02: TaskUpdate(status="failed") sets completed_at.
  TS03: TaskUpdate(status="blocked") sets completed_at.
  TS04: TaskUpdate(status="backlog") from blocked does NOT set completed_at
        (backlog is not a completion state).
  TS05: Submit() sets submitted_at on first enqueue.
  TS06: TaskGet(mode="status") returns completed_at and submitted_at.
  TS07: TaskGet(mode="brief") returns completed_at and submitted_at.
  TS08: Lifecycle ordering: submitted_at <= claimed_at <= completed_at.

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json, os, sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.vocab import (
    MEMORY_COMPLETED_AT, MEMORY_SUBMITTED_AT, MEMORY_CLAIMED_AT,
)
from neptune_memory.graph import _query_read


def _make_scope():
    """Create a fresh scope for each test."""
    s = json.loads(ScopeCreate('test-lifecycle-timestamps', kind='project'))
    return s['id']


def _get_timestamp(task_id: str, prop_iri: str):
    """Read a timestamp property directly from the graph."""
    rows = _query_read(
        f"MATCH (t {{id: $tid}}) RETURN t.`{prop_iri}` AS ts",
        {"tid": task_id})
    return rows[0]["ts"] if rows and rows[0].get("ts") else None


def _create_and_claim(scope_id: str, title: str) -> str:
    """Create a task, submit it, and claim it — returns task_id in active state."""
    t = json.loads(TaskCreate(title=title, scope_id=scope_id))
    tid = t["id"]
    Submit(task_id=tid)
    Claim(task_id=tid)
    return tid


@test("TS01: done sets completed_at")
def test_TS01_done_sets_completed_at():
    sid = _make_scope()
    tid = _create_and_claim(sid, "TS01 task")
    # Transition to done
    TaskUpdate(task_id=tid, status="done", outcome="finished")
    ts = _get_timestamp(tid, MEMORY_COMPLETED_AT)
    assert ts is not None, "completed_at should be set after done transition"
    # Verify it parses as a valid datetime
    if isinstance(ts, str):
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    else:
        dt = ts  # Neptune may return datetime directly
    assert dt.year >= 2026, f"completed_at timestamp looks wrong: {ts}"


@test("TS02: failed sets completed_at")
def test_TS02_failed_sets_completed_at():
    sid = _make_scope()
    tid = _create_and_claim(sid, "TS02 task")
    TaskUpdate(task_id=tid, status="failed", outcome="error")
    ts = _get_timestamp(tid, MEMORY_COMPLETED_AT)
    assert ts is not None, "completed_at should be set after failed transition"


@test("TS03: blocked sets completed_at")
def test_TS03_blocked_sets_completed_at():
    sid = _make_scope()
    tid = _create_and_claim(sid, "TS03 task")
    TaskUpdate(task_id=tid, status="blocked", outcome="waiting for input")
    ts = _get_timestamp(tid, MEMORY_COMPLETED_AT)
    assert ts is not None, "completed_at should be set after blocked transition"


@test("TS04: backlog from blocked does NOT set completed_at")
def test_TS04_backlog_no_completed_at():
    sid = _make_scope()
    tid = _create_and_claim(sid, "TS04 task")
    # Block, then move back to backlog
    TaskUpdate(task_id=tid, status="blocked", outcome="blocked")
    ts_after_blocked = _get_timestamp(tid, MEMORY_COMPLETED_AT)
    assert ts_after_blocked is not None, "completed_at should be set by blocked"

    TaskUpdate(task_id=tid, status="backlog")
    ts_after_backlog = _get_timestamp(tid, MEMORY_COMPLETED_AT)
    assert ts_after_backlog == ts_after_blocked, \
        "backlog transition must not modify completed_at"


@test("TS05: Submit sets submitted_at")
def test_TS05_submit_sets_submitted_at():
    sid = _make_scope()
    t = json.loads(TaskCreate(title="TS05 task", scope_id=sid))
    tid = t["id"]
    # Before submit, no submitted_at
    ts_before = _get_timestamp(tid, MEMORY_SUBMITTED_AT)
    assert ts_before is None, "submitted_at should not exist before Submit"
    # Submit
    Submit(task_id=tid)
    ts_after = _get_timestamp(tid, MEMORY_SUBMITTED_AT)
    assert ts_after is not None, "submitted_at should be set after Submit"


@test("TS06: TaskGet status mode returns timestamps")
def test_TS06_taskget_status_returns_timestamps():
    sid = _make_scope()
    tid = _create_and_claim(sid, "TS06 task")
    TaskUpdate(task_id=tid, status="done", outcome="finished")
    r = json.loads(TaskGet(task_id=tid, mode="status"))
    task = r.get("task", r)
    assert "completed_at" in task, f"status mode should include completed_at, got keys: {list(task.keys())}"
    assert "submitted_at" in task, f"status mode should include submitted_at, got keys: {list(task.keys())}"
    assert "claimed_at" in task, f"status mode should include claimed_at, got keys: {list(task.keys())}"


@test("TS07: TaskGet brief mode returns timestamps")
def test_TS07_taskget_brief_returns_timestamps():
    sid = _make_scope()
    tid = _create_and_claim(sid, "TS07 task")
    TaskUpdate(task_id=tid, status="done", outcome="finished")
    r = json.loads(TaskGet(task_id=tid, mode="brief"))
    task = r.get("task", r)
    assert "completed_at" in task, f"brief mode should include completed_at, got keys: {list(task.keys())}"
    assert "submitted_at" in task, f"brief mode should include submitted_at, got keys: {list(task.keys())}"


@test("TS08: Lifecycle ordering — submitted_at <= claimed_at <= completed_at")
def test_TS08_lifecycle_ordering():
    """Full lifecycle: create → submit → claim → done. Verify timestamp ordering."""
    sid = _make_scope()
    t = json.loads(TaskCreate(title="TS08 lifecycle task", scope_id=sid))
    tid = t["id"]

    # Submit
    Submit(task_id=tid)
    submitted = _get_timestamp(tid, MEMORY_SUBMITTED_AT)
    assert submitted is not None

    # Claim
    Claim(task_id=tid)
    claimed = _get_timestamp(tid, MEMORY_CLAIMED_AT)
    assert claimed is not None

    # Done
    TaskUpdate(task_id=tid, status="done", outcome="all good")
    completed = _get_timestamp(tid, MEMORY_COMPLETED_AT)
    assert completed is not None

    # Parse all three — handle both string and datetime objects
    def parse_ts(ts):
        if isinstance(ts, str):
            return datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return ts

    sub_dt = parse_ts(submitted)
    claim_dt = parse_ts(claimed)
    comp_dt = parse_ts(completed)

    assert sub_dt <= claim_dt, f"submitted_at ({sub_dt}) should be <= claimed_at ({claim_dt})"
    assert claim_dt <= comp_dt, f"claimed_at ({claim_dt}) should be <= completed_at ({comp_dt})"


if __name__ == "__main__":
    pass  # tests run at import time via @test decorator
