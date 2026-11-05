#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for _expand_frontier() query correctness.

Tests the frontier expansion query against a live container with
various DAG topologies: serial chains, diamond joins, partial deps,
non-task deps, already-submitted dependents, cancelled dependents.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import test, _counts
from neptune_memory.server import (
    TaskCreate, TaskUpdate, Submit, Claim, _expand_frontier, ScopeCreate
)
from _frontier_diag import frontier_context
from neptune_memory.dispatch import (
    list_pending, unlink_pending, list_active, unlink_active, find_pid, unlink_pid
)

def _test_scope():
    return json.loads(ScopeCreate('test-scope-expand-frontier', kind='project'))['id']


def _clean_dispatch_queue():
    """Remove all files from dispatch queue."""
    for t in list_pending():
        unlink_pending(t)
    for t in list_active():
        unlink_active(t)
        p = find_pid(t)
        if p:
            unlink_pid(t)


def _create_task(title, deps=None):
    """Create a task and return its full IRI."""
    r = json.loads(TaskCreate(title=title, depends_on=deps, scope_id=_test_scope()))
    return r["id"]


def _set_status(task_id, status):
    """Transition a task to the given status via valid path."""
    if status == "done":
        # backlog -> active (via Claim) -> done
        _clean_dispatch_queue()
        json.loads(Submit(task_id=task_id))
        json.loads(Claim(task_id=task_id))
        TaskUpdate(task_id=task_id, status="done")
    elif status == "superseded":
        TaskUpdate(task_id=task_id, status="superseded")
    elif status == "active":
        _clean_dispatch_queue()
        json.loads(Submit(task_id=task_id))
        json.loads(Claim(task_id=task_id))


# ===========================================================================
# Tests
# ===========================================================================

@test("EF01: Serial chain — T1 done triggers T2 submission")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF01-T1")
    t2 = _create_task("EF01-T2", deps=[t1])

    _set_status(t1, "done")
    _clean_dispatch_queue()  # clear T1's pending/active files

    result = _expand_frontier(t1, None)
    assert t2 in result, f"Expected {t2} in frontier, got {result}"


@test("EF02: Serial chain — T1 done, T2 done triggers T3")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF02-T1")
    t2 = _create_task("EF02-T2", deps=[t1])
    t3 = _create_task("EF02-T3", deps=[t2])

    _set_status(t1, "done")
    _set_status(t2, "done")
    _clean_dispatch_queue()

    result = _expand_frontier(t2, None)
    assert t3 in result, f"Expected {t3} in frontier, got {result}"


@test("EF03: Diamond join — T3 depends on T1 AND T2, only T1 done → no expansion")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF03-T1")
    t2 = _create_task("EF03-T2")
    t3 = _create_task("EF03-T3", deps=[t1, t2])

    _set_status(t1, "done")
    _clean_dispatch_queue()

    result = _expand_frontier(t1, None)
    assert t3 not in result, f"T3 should NOT be in frontier (T2 not done), got {result}"


@test("EF04: Diamond join — both T1 and T2 done → T3 in frontier")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF04-T1")
    t2 = _create_task("EF04-T2")
    t3 = _create_task("EF04-T3", deps=[t1, t2])

    _set_status(t1, "done")
    _set_status(t2, "done")
    _clean_dispatch_queue()

    result = _expand_frontier(t2, None)
    assert t3 in result, f"Expected {t3} in frontier, got {result}"


@test("EF05: Superseded dep satisfies — T2 depends on T1, T1 superseded → T2 in frontier")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF05-T1")
    t2 = _create_task("EF05-T2", deps=[t1])

    _set_status(t1, "superseded")
    _clean_dispatch_queue()

    result = _expand_frontier(t1, None)
    assert t2 in result, f"Expected {t2} (superseded satisfies deps), got {result}"


@test("EF06: Dependent already active — not in frontier (not backlog)")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF06-T1")
    t2 = _create_task("EF06-T2", deps=[t1])

    _set_status(t1, "done")
    _set_status(t2, "active")  # T2 already claimed
    _clean_dispatch_queue()

    result = _expand_frontier(t1, None)
    assert t2 not in result, f"T2 is active, should NOT be in frontier, got {result}"


@test("EF07: Dependent cancelled — not in frontier (not backlog)")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF07-T1")
    t2 = _create_task("EF07-T2", deps=[t1])

    _set_status(t1, "done")
    TaskUpdate(task_id=t2, status="superseded")
    _clean_dispatch_queue()

    result = _expand_frontier(t1, None)
    assert t2 not in result, f"T2 is superseded, should NOT be in frontier, got {result}"


@test("EF08: Multiple dependents — fan-out, all ready")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF08-T1")
    t2 = _create_task("EF08-T2", deps=[t1])
    t3 = _create_task("EF08-T3", deps=[t1])
    t4 = _create_task("EF08-T4", deps=[t1])

    _set_status(t1, "done")
    _clean_dispatch_queue()

    result = _expand_frontier(t1, None)
    assert t2 in result, f"Expected {t2} in frontier"
    assert t3 in result, f"Expected {t3} in frontier"
    assert t4 in result, f"Expected {t4} in frontier"


@test("EF09: No dependents — returns empty list")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF09-T1")

    _set_status(t1, "done")
    _clean_dispatch_queue()

    result = _expand_frontier(t1, None)
    assert result == [], f"Expected empty list, got {result}"


@test("EF10: Idempotent Submit — double expansion doesn't error")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF10-T1")
    t2 = _create_task("EF10-T2", deps=[t1])

    _set_status(t1, "done")
    _clean_dispatch_queue()

    result1 = _expand_frontier(t1, None)
    assert t2 in result1, frontier_context(t1, t2, {"result1": result1})

    # Call again — should not error, returns t2 again (already pending)
    result2 = _expand_frontier(t1, None)
    assert t2 in result2, (
        f"Second call should still return T2 (idempotent), got {result2}\n"
        + frontier_context(t1, t2, {"result1": result1, "result2": result2}))


@test("EF10-DIAG: frontier failure context names the read, the state and Submit")
def _():
    """Synthetic failure: T2 is claimed (not backlog), so the frontier read is
    empty. The context must show that, so a real EF10 failure tells a stale
    read (rows empty, T2 still backlog) from an error (Submit error)."""
    _clean_dispatch_queue()
    t1 = _create_task("EFD-T1")
    t2 = _create_task("EFD-T2", deps=[t1])
    _set_status(t1, "done")
    _set_status(t2, "active")
    result = _expand_frontier(t1, None)
    assert t2 not in result
    ctx = frontier_context(t1, t2, {"result": result})
    body = json.loads(ctx.split("\n", 1)[1])
    assert body["frontier_rows_now"] == [], body
    assert any("status-active" in s for s in body["dependent_state"][0]["status"]), body
    assert body["dependent_state"][0]["dispatched"] >= 1, body
    assert isinstance(body["submit_now"], dict), body
    assert isinstance(body["submit_telemetry"], list), body
    _clean_dispatch_queue()


@test("EF11: Submit() on active task returns already_submitted (not error)")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF11-T1")

    # Submit and claim it
    json.loads(Submit(task_id=t1))
    json.loads(Claim(task_id=t1))

    # Now try to submit again — should return non-error
    r = json.loads(Submit(task_id=t1))
    assert "error" not in r, f"Submit on active task should not error, got {r}"
    assert r.get("status") == "already_submitted", f"Expected already_submitted, got {r}"
    _clean_dispatch_queue()


@test("EF12: Submit() on done task returns terminal error")
def _():
    _clean_dispatch_queue()
    t1 = _create_task("EF12-T1")

    _set_status(t1, "done")
    _clean_dispatch_queue()

    r = json.loads(Submit(task_id=t1))
    assert r.get("error") == "terminal", f"Submit on done task should be terminal error, got {r}"


# ===========================================================================
if __name__ == "__main__":
    print(f"\n{'='*60}")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
    print(f"{'='*60}")
    sys.exit(0 if _counts["fail"] == 0 else 1)
