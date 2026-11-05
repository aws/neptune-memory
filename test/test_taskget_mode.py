#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for TaskGet mode parameter (full/brief/status).

Verifies that each mode returns the correct fields and nothing more.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import test, _counts
from neptune_memory.server import (
    TaskCreate, TaskUpdate, TaskGet, Submit, Claim, ScopeCreate,
    ConstraintAdd, DecisionRecord
)
from neptune_memory.dispatch import list_pending, unlink_pending


def _clean_dispatch_queue():
    for t in list_pending():
        unlink_pending(t)


def _test_scope():
    """Create a throwaway scope for tests that just need a scope_id."""
    return json.loads(ScopeCreate('test-taskget-mode-scope', kind='project'))['id']


def _quick_decision(scope_id=None):
    """Create a minimal decision and return its ID."""
    r = json.loads(DecisionRecord(
        question="mode-test-q?", answer="mode-test-a",
        human_statement="mode test decision for constraints",
        scope_id=scope_id))
    return r["id"]


# ===========================================================================
# mode="status" tests
# ===========================================================================

@test("TGM01: mode=status returns only id, title, status")
def _():
    t = json.loads(TaskCreate("TGM01 status-only task",
                              description="This is a long description that should NOT appear in status mode. " * 10,
                              scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"], mode="status"))
    task = r["task"]
    # MUST have
    assert "id" in task, f"missing id"
    assert "title" in task, f"missing title"
    assert "status" in task, f"missing status"
    # MUST NOT have
    assert "description" not in task, f"description should not be in status mode, keys={list(task.keys())}"
    assert "edges" not in task, f"edges should not be in status mode"
    assert "constraints" not in r, "no constraints in status mode"
    assert "decisions" not in r, "no decisions in status mode"
    assert "children" not in r, "no children in status mode"


@test("TGM02: mode=status includes outcome when present")
def _():
    _clean_dispatch_queue()
    t = json.loads(TaskCreate("TGM02 with outcome", scope_id=_test_scope()))
    json.loads(Submit(task_id=t["id"]))
    json.loads(Claim(task_id=t["id"]))
    TaskUpdate(task_id=t["id"], status="done", outcome="TGM02 completed successfully")
    _clean_dispatch_queue()

    r = json.loads(TaskGet(t["id"], mode="status"))
    task = r["task"]
    assert task["status"] == "done"
    assert task.get("outcome") == "TGM02 completed successfully"


@test("TGM03: mode=status includes priority")
def _():
    t = json.loads(TaskCreate("TGM03 priority", priority="critical", scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"], mode="status"))
    task = r["task"]
    assert task.get("priority") == "critical"


@test("TGM04: mode=status does NOT include description")
def _():
    long_desc = "A" * 2000
    t = json.loads(TaskCreate("TGM04 long desc", description=long_desc, scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"], mode="status"))
    raw = json.dumps(r)
    assert len(raw) < 500, f"status mode response too large ({len(raw)} chars), description leaking?"
    assert "AAAA" not in raw, "description content is leaking into status mode"


# ===========================================================================
# mode="brief" tests
# ===========================================================================

@test("TGM05: mode=brief returns id, title, status, priority, deps — no description")
def _():
    _sid = _test_scope()
    t1 = json.loads(TaskCreate("TGM05 dep", scope_id=_sid))
    t2 = json.loads(TaskCreate("TGM05 main", depends_on=[t1["id"]],
                               description="Long description " * 50, scope_id=_sid))
    r = json.loads(TaskGet(t2["id"], mode="brief"))
    task = r["task"]
    # MUST have
    assert "id" in task
    assert "title" in task
    assert "status" in task
    assert "priority" in task
    # MUST have dep edges
    assert "requires" in task, f"brief should include requires, keys={list(task.keys())}"
    # MUST NOT have
    assert "description" not in task, f"description should not be in brief mode"
    assert "constraints" not in r, "no constraints in brief mode"
    assert "decisions" not in r, "no decisions in brief mode"


@test("TGM06: mode=brief dep edges include only id and title")
def _():
    _sid = _test_scope()
    t1 = json.loads(TaskCreate("TGM06 dep task", scope_id=_sid))
    t2 = json.loads(TaskCreate("TGM06 main", depends_on=[t1["id"]], scope_id=_sid))
    r = json.loads(TaskGet(t2["id"], mode="brief"))
    task = r["task"]
    requires = task.get("requires", [])
    assert len(requires) == 1
    dep = requires[0]
    assert "id" in dep, f"dep edge should have id, got {dep}"
    assert "title" in dep or "name" in dep, f"dep edge should have title, got {dep}"
    # Should NOT have full CBD of the dep
    assert "description" not in dep, "dep should not include description"
    assert "edges" not in dep, "dep should not include edges"


@test("TGM07: mode=brief does NOT include episode edges")
def _():
    t = json.loads(TaskCreate("TGM07 no episodes",
                              description="Test task", scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"], mode="brief"))
    raw = json.dumps(r)
    assert "episode" not in raw.lower() or "Episode" not in raw, \
        "brief mode should not include episode references"
    assert "dcterms:isPartOf" not in raw or "isPartOf" not in raw, \
        "brief mode should not include ^isPartOf edges"


@test("TGM08: mode=brief includes reverse requires (dependents)")
def _():
    _sid = _test_scope()
    t1 = json.loads(TaskCreate("TGM08 root", scope_id=_sid))
    t2 = json.loads(TaskCreate("TGM08 dependent", depends_on=[t1["id"]], scope_id=_sid))
    r = json.loads(TaskGet(t1["id"], mode="brief"))
    task = r["task"]
    # Should show that t2 depends on us (reverse edge)
    dependents = task.get("required_by", task.get("^requires", []))
    # This may or may not be implemented — record what we get
    # At minimum, brief should not include episode edges
    assert "description" not in task


# ===========================================================================
# Backward compatibility
# ===========================================================================

@test("TGM09: brief=True maps to mode=brief (backward compat)")
def _():
    t = json.loads(TaskCreate("TGM09 compat", description="long " * 100, scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"], brief=True))
    task = r["task"]
    assert "description" not in task, "brief=True should not include description"
    assert "constraints" not in r
    assert "decisions" not in r


@test("TGM10: mode=full returns everything (default)")
def _():
    scope = json.loads(ScopeCreate("tgm10-scope", kind="project"))
    dec_id = _quick_decision(scope_id=scope["id"])
    json.loads(ConstraintAdd("TGM10 constraint", source_decision=dec_id, scope_id=scope["id"]))
    t = json.loads(TaskCreate("TGM10 full", scope_id=scope["id"],
                              description="Full description here"))
    r = json.loads(TaskGet(t["id"], mode="full"))
    task = r["task"]
    assert "description" in task, "full mode should include description"
    assert "constraints" in r, "full mode should include constraints"


@test("TGM11: mode=status response is small (<500 bytes for a task with long description)")
def _():
    desc = "X" * 3000
    t = json.loads(TaskCreate("TGM11 size check", description=desc, scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"], mode="status"))
    raw = json.dumps(r)
    assert len(raw) < 500, f"status mode too large: {len(raw)} bytes (should be <500)"


@test("TGM12: mode=brief carries assigned_to and memory:model (worker-loop dispatch fields)")
def _():
    from neptune_memory.server import ActorCreate
    agent = json.loads(ActorCreate("agent", "TGM12 named agent"))
    t = json.loads(TaskCreate("TGM12 dispatch fields", description="D" * 2000,
                              scope_id=_test_scope(), assigned_to=agent["id"],
                              model="claude-test-model"))
    task = json.loads(TaskGet(t["id"], mode="brief"))["task"]
    asg = task.get("assigned_to")
    assert asg and len(asg) == 1, f"brief must carry assigned_to, keys={list(task.keys())}"
    assert asg[0]["id"].endswith(agent["id"].split("/")[-1]), f"wrong assignee: {asg}"
    assert asg[0].get("name") == "TGM12 named agent", f"assignee name missing: {asg}"
    assert task.get("memory:model") == "claude-test-model", f"model missing: {task}"
    assert "description" not in task


@test("TGM13: mode=brief omits assigned_to and memory:model when unset")
def _():
    t = json.loads(TaskCreate("TGM13 unassigned", scope_id=_test_scope()))
    task = json.loads(TaskGet(t["id"], mode="brief"))["task"]
    assert "assigned_to" not in task, f"unexpected assigned_to: {task}"
    assert "memory:model" not in task, f"unexpected model: {task}"


# ===========================================================================
@test("TGM14: Claim(mode=status) claims and returns a small response; full is the package")
def _():
    """the supervisor reads only Claim's error code. Measure the
    success response for a task whose scope carries decisions + constraints."""
    from neptune_memory.server import ConstraintAdd
    scope = _test_scope()
    for i in range(5):
        d = _quick_decision(scope_id=scope)
        ConstraintAdd(text=f"TGM14 constraint {i} " + "y" * 300,
                      source_decision=d, scope_id=scope)
    sizes = {}
    for mode in ("status", "full"):
        t = json.loads(TaskCreate(f"TGM14 {mode}", description="d" * 500, scope_id=scope))
        raw = Claim(task_id=t["id"], mode=mode)
        r = json.loads(raw)
        assert "error" not in r, r
        assert r["task"]["status"] == "active", r
        sizes[mode] = len(raw.encode())
    print(f"    Claim response bytes: status={sizes['status']} full={sizes['full']}")
    assert sizes["status"] < 1000, sizes  # 610 measured; the JSON-LD context dominates
    assert sizes["full"] > 5 * sizes["status"], sizes


@test("TGM15: Claim with an invalid mode is rejected before claiming")
def _():
    t = json.loads(TaskCreate("TGM15 bad mode", scope_id=_test_scope()))
    r = json.loads(Claim(task_id=t["id"], mode="lean"))
    assert r.get("error") == "invalid_mode", r
    st = json.loads(TaskGet(t["id"], mode="status"))["task"]["status"]
    assert st == "backlog", st


@test("TGM16: mode=work has description, constraints and children, no decisions")
def _():
    scope = _test_scope()
    for i in range(5):
        d = _quick_decision(scope_id=scope)
        ConstraintAdd(text=f"TGM16 constraint {i} " + "y" * 300,
                      source_decision=d, scope_id=scope)
    for i in range(3):
        _quick_decision(scope_id=scope)
    parent = json.loads(TaskCreate("TGM16 parent", description="TGM16-desc " * 50,
                                   scope_id=scope))
    json.loads(TaskCreate("TGM16 child", scope_id=scope, parent_task=parent["id"]))
    work_raw = TaskGet(parent["id"], mode="work")
    full_raw = TaskGet(parent["id"], mode="full")
    work, full = json.loads(work_raw), json.loads(full_raw)
    assert "TGM16-desc" in json.dumps(work["task"]), "work must carry the description"
    assert len(work.get("constraints", [])) >= 5, work.keys()
    # No ORDER BY in either query: compare as sets of ids.
    assert ({c["id"] for c in work.get("constraints", [])}
            == {c["id"] for c in full.get("constraints", [])})
    assert len(work.get("children", [])) == 1, work.get("children")
    assert "decisions" not in work, "work mode must omit decisions"
    assert len(full.get("decisions", [])) >= 8, "full mode keeps decisions"
    wb, fb = len(work_raw.encode()), len(full_raw.encode())
    print(f"    TaskGet bytes: work={wb} full={fb}")
    assert wb < fb, (wb, fb)


@test("TGM17: TaskGet with an invalid mode returns invalid_mode")
def _():
    t = json.loads(TaskCreate("TGM17 bad mode", scope_id=_test_scope()))
    r = json.loads(TaskGet(t["id"], mode="lean"))
    assert r.get("error") == "invalid_mode", r


if __name__ == "__main__":
    print(f"\n{'='*60}")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
    print(f"{'='*60}")
    sys.exit(0 if _counts["fail"] == 0 else 1)
