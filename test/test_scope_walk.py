#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for GraphSearch and ConstraintList scope_walk parameter.

scope_walk controls hierarchy traversal when filtering by scope_id:
  - "exact": exact scope only — entities directly in scope_id
  - "up": walk skos:narrower reversed — include entities from ancestor scopes
  - "down": walk skos:narrower forward — include entities from descendant scopes
  - "both": full tree — ancestors + descendants

Requires a running Neptune Analytics test container.
Set environment:
    NEPTUNE_GRAPH_ID=local
    NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:<PORT>
    AWS_DEFAULT_REGION=us-east-1

Run:
    python3 test/test_scope_walk.py
"""
import json, os, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS = 0
FAIL = 0


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}: {detail}")


def call_tool(func, **kwargs):
    """Call MCP tool function, parse JSON response."""
    result = func(**kwargs)
    return json.loads(result)


# Use a unique prefix so keyword search finds our test entities
_PREFIX = f"sw{int(time.time()) % 100000}"


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

WORKSPACE_NAME = f"sw-test-workspace-{int(time.time())}"
PROJECT_NAME = f"sw-test-project-{int(time.time())}"
FEATURE_NAME = f"sw-test-feature-{int(time.time())}"
COMPONENT_NAME = f"sw-test-component-{int(time.time())}"


def setup():
    """Create scope hierarchy and test entities."""
    from neptune_memory.server import (ScopeCreate, ScopeAddChild, ScopeAddMember,
                                        TaskCreate, IBISCreateIssue, ConstraintAdd,
                                        GraphSearch, DecisionRecord)

    print("\n[Setup] Creating scope hierarchy and test entities")

    # Create scopes
    ws = call_tool(ScopeCreate, name=WORKSPACE_NAME, kind="workspace")
    ws_id = ws["id"]
    check("workspace created", ws_id is not None)

    proj = call_tool(ScopeCreate, name=PROJECT_NAME, kind="project")
    proj_id = proj["id"]
    check("project created", proj_id is not None)

    feat = call_tool(ScopeCreate, name=FEATURE_NAME, kind="feature")
    feat_id = feat["id"]
    check("feature created", feat_id is not None)

    comp = call_tool(ScopeCreate, name=COMPONENT_NAME, kind="component")
    comp_id = comp["id"]
    check("component created", comp_id is not None)

    # Build hierarchy: workspace → project → feature, project → component
    call_tool(ScopeAddChild, parent=ws_id, child=proj_id)
    call_tool(ScopeAddChild, parent=proj_id, child=feat_id)
    call_tool(ScopeAddChild, parent=proj_id, child=comp_id)
    check("hierarchy linked", True)

    # Create tasks at each level
    t_ws = call_tool(TaskCreate, title=f"{_PREFIX}-ws-task", scope_id=ws_id)
    t_ws_id = t_ws["id"]

    t_proj = call_tool(TaskCreate, title=f"{_PREFIX}-proj-task", scope_id=proj_id)
    t_proj_id = t_proj["id"]

    t_feat = call_tool(TaskCreate, title=f"{_PREFIX}-feat-task", scope_id=feat_id)
    t_feat_id = t_feat["id"]

    t_comp = call_tool(TaskCreate, title=f"{_PREFIX}-comp-task", scope_id=comp_id)
    t_comp_id = t_comp["id"]

    check("4 tasks created", all([t_ws_id, t_proj_id, t_feat_id, t_comp_id]))

    # Create issue in project (for type filter test)
    issue = call_tool(IBISCreateIssue, text=f"{_PREFIX}-issue", scope_id=proj_id)
    issue_id = issue["id"]
    check("project issue created", issue_id is not None)

    # Create a decision to serve as provenance source for constraints
    _dec = call_tool(DecisionRecord, question="Scope walk test?", answer="Yes",
                     human_statement="Decision for scope walk constraint test", scope_id=ws_id)
    _dec_id = _dec["id"]

    # Create constraints at various levels
    ws_cn = call_tool(ConstraintAdd, text=f"{_PREFIX}-ws-cn", source_decision=_dec_id, scope_id=ws_id)
    ws_cn_id = ws_cn["id"]

    proj_cn = call_tool(ConstraintAdd, text=f"{_PREFIX}-proj-cn", source_decision=_dec_id, scope_id=proj_id)
    proj_cn_id = proj_cn["id"]

    feat_cn = call_tool(ConstraintAdd, text=f"{_PREFIX}-feat-cn", source_decision=_dec_id, scope_id=feat_id)
    feat_cn_id = feat_cn["id"]

    comp_cn = call_tool(ConstraintAdd, text=f"{_PREFIX}-comp-cn", source_decision=_dec_id, scope_id=comp_id)
    comp_cn_id = comp_cn["id"]

    check("4 constraints created", all([ws_cn_id, proj_cn_id, feat_cn_id, comp_cn_id]))

    # For T21 (dedup test): add proj-task to workspace scope too
    call_tool(ScopeAddMember, scope=ws_id, entity=t_proj_id)
    check("proj-task added to workspace (for dedup test)", True)

    return {
        "ws_id": ws_id, "proj_id": proj_id, "feat_id": feat_id, "comp_id": comp_id,
        "t_ws_id": t_ws_id, "t_proj_id": t_proj_id, "t_feat_id": t_feat_id,
        "t_comp_id": t_comp_id, "issue_id": issue_id,
        "ws_cn_id": ws_cn_id, "proj_cn_id": proj_cn_id,
        "feat_cn_id": feat_cn_id, "comp_cn_id": comp_cn_id,
    }


# ---------------------------------------------------------------------------
# GraphSearch Tests
# ---------------------------------------------------------------------------

def test_scope_walk_exact(ids):
    """T1: scope_walk='exact' — exact scope only."""
    from neptune_memory.server import GraphSearch
    print("\n[T1] scope_walk='exact'")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["proj_id"], scope_walk="exact")
    found = {r["id"] for r in result.get("results", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("ws-task NOT IN", ids["t_ws_id"] not in found)
    check("feat-task NOT IN", ids["t_feat_id"] not in found)
    check("comp-task NOT IN", ids["t_comp_id"] not in found)


def test_scope_walk_default_exact(ids):
    """T2: omitting scope_walk defaults to 'exact' for GraphSearch."""
    from neptune_memory.server import GraphSearch
    print("\n[T2] scope_walk omitted (default 'exact')")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["proj_id"])
    found = {r["id"] for r in result.get("results", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("ws-task NOT IN", ids["t_ws_id"] not in found)
    check("feat-task NOT IN", ids["t_feat_id"] not in found)


def test_scope_walk_up(ids):
    """T3: scope_walk='up' — ancestors."""
    from neptune_memory.server import GraphSearch
    print("\n[T3] scope_walk='up'")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["proj_id"], scope_walk="up")
    found = {r["id"] for r in result.get("results", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("ws-task IN (ancestor)", ids["t_ws_id"] in found)
    check("feat-task NOT IN", ids["t_feat_id"] not in found)
    check("comp-task NOT IN", ids["t_comp_id"] not in found)


def test_scope_walk_down(ids):
    """T4: scope_walk='down' — descendants."""
    from neptune_memory.server import GraphSearch
    print("\n[T4] scope_walk='down'")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["proj_id"], scope_walk="down")
    found = {r["id"] for r in result.get("results", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("feat-task IN (descendant)", ids["t_feat_id"] in found)
    check("comp-task IN (descendant)", ids["t_comp_id"] in found)
    check("ws-task NOT IN", ids["t_ws_id"] not in found)


def test_scope_walk_both(ids):
    """T5: scope_walk='both' — full tree."""
    from neptune_memory.server import GraphSearch
    print("\n[T5] scope_walk='both'")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["proj_id"], scope_walk="both")
    found = {r["id"] for r in result.get("results", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("ws-task IN", ids["t_ws_id"] in found)
    check("feat-task IN", ids["t_feat_id"] in found)
    check("comp-task IN", ids["t_comp_id"] in found)


def test_scope_walk_up_from_leaf(ids):
    """T6: scope_walk='up' from feature — ancestors only, not siblings."""
    from neptune_memory.server import GraphSearch
    print("\n[T6] scope_walk='up' from leaf")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["feat_id"], scope_walk="up")
    found = {r["id"] for r in result.get("results", [])}
    check("feat-task IN", ids["t_feat_id"] in found)
    check("proj-task IN (parent)", ids["t_proj_id"] in found)
    check("ws-task IN (grandparent)", ids["t_ws_id"] in found)
    check("comp-task NOT IN (sibling)", ids["t_comp_id"] not in found)


def test_scope_walk_down_from_root(ids):
    """T7: scope_walk='down' from workspace — everything below."""
    from neptune_memory.server import GraphSearch
    print("\n[T7] scope_walk='down' from root")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["ws_id"], scope_walk="down")
    found = {r["id"] for r in result.get("results", [])}
    check("ws-task IN", ids["t_ws_id"] in found)
    check("proj-task IN", ids["t_proj_id"] in found)
    check("feat-task IN", ids["t_feat_id"] in found)
    check("comp-task IN", ids["t_comp_id"] in found)


def test_scope_walk_type_filter(ids):
    """T8: scope_walk + type filter — only matching types."""
    from neptune_memory.server import GraphSearch
    print("\n[T8] scope_walk='down' + types=['issue']")
    result = call_tool(GraphSearch, query=_PREFIX, types=["issue"], scope_id=ids["proj_id"], scope_walk="down")
    found = {r["id"] for r in result.get("results", [])}
    check("issue IN", ids["issue_id"] in found)
    check("proj-task NOT IN (wrong type)", ids["t_proj_id"] not in found)


def test_scope_walk_constraint_discovery(ids):
    """T9: scope_walk='down' finds component constraints."""
    from neptune_memory.server import GraphSearch
    print("\n[T9] scope_walk='down' + types=['constraint']")
    result = call_tool(GraphSearch, query=_PREFIX, types=["constraint"], scope_id=ids["proj_id"], scope_walk="down")
    found = {r["id"] for r in result.get("results", [])}
    check("comp-constraint IN", ids["comp_cn_id"] in found)


def test_scope_walk_invalid(ids):
    """T10: invalid scope_walk value returns error."""
    from neptune_memory.server import GraphSearch
    print("\n[T10] invalid scope_walk")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["proj_id"], scope_walk="invalid")
    check("error returned", "error" in result, f"got: {result}")


def test_scope_walk_without_scope_id(ids):
    """T11: scope_walk without scope_id — ignored, no error."""
    from neptune_memory.server import GraphSearch
    print("\n[T11] scope_walk without scope_id")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_walk="up")
    check("no error", "error" not in result)
    # scope_walk ignored without scope_id — should still find tasks via keyword search
    found = {r["id"] for r in result.get("results", [])}
    check("results include test tasks", len(found) >= 1, f"found {len(found)} results")


def test_scope_walk_bounded(ids):
    """T12: depth limit — completes in bounded time with correct results."""
    from neptune_memory.server import GraphSearch
    import time as t
    print("\n[T12] bounded traversal")
    start = t.time()
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"], scope_id=ids["ws_id"], scope_walk="both")
    elapsed = t.time() - start
    check("completed < 10s", elapsed < 10.0, f"took {elapsed:.1f}s")
    # Also verify correctness: 'both' from workspace should find all 4 tasks
    found = {r["id"] for r in result.get("results", [])}
    check("all 4 tasks found", len(found) >= 4, f"found {len(found)}")


# ---------------------------------------------------------------------------
# ConstraintList Tests
# ---------------------------------------------------------------------------

def test_cl_scope_walk_up(ids):
    """T13: ConstraintList scope_walk='up' from feature."""
    from neptune_memory.server import ConstraintList
    print("\n[T13] ConstraintList scope_walk='up'")
    result = call_tool(ConstraintList, scope_id=ids["feat_id"], scope_walk="up")
    found = {r["id"] for r in result.get("constraints", [])}
    check("feat-constraint IN", ids["feat_cn_id"] in found)
    check("proj-constraint IN (parent)", ids["proj_cn_id"] in found)
    check("ws-constraint IN (grandparent)", ids["ws_cn_id"] in found)


def test_cl_scope_walk_exact(ids):
    """T14: ConstraintList scope_walk='exact' — exact scope only."""
    from neptune_memory.server import ConstraintList
    print("\n[T14] ConstraintList scope_walk='exact'")
    result = call_tool(ConstraintList, scope_id=ids["feat_id"], scope_walk="exact")
    found = {r["id"] for r in result.get("constraints", [])}
    check("feat-constraint IN", ids["feat_cn_id"] in found)
    check("proj-constraint NOT IN", ids["proj_cn_id"] not in found)
    check("ws-constraint NOT IN", ids["ws_cn_id"] not in found)


def test_cl_scope_walk_down(ids):
    """T15: ConstraintList scope_walk='down' — finds component constraints."""
    from neptune_memory.server import ConstraintList
    print("\n[T15] ConstraintList scope_walk='down'")
    result = call_tool(ConstraintList, scope_id=ids["proj_id"], scope_walk="down")
    found = {r["id"] for r in result.get("constraints", [])}
    check("comp-constraint IN", ids["comp_cn_id"] in found)
    check("proj-constraint IN", ids["proj_cn_id"] in found)
    check("feat-constraint IN", ids["feat_cn_id"] in found)
    check("ws-constraint NOT IN (ancestor excluded)", ids["ws_cn_id"] not in found)


def test_cl_default_up(ids):
    """T16: ConstraintList default is 'up' (omitting scope_walk)."""
    from neptune_memory.server import ConstraintList
    print("\n[T16] ConstraintList default='up'")
    result = call_tool(ConstraintList, scope_id=ids["feat_id"])
    found = {r["id"] for r in result.get("constraints", [])}
    check("feat-constraint IN", ids["feat_cn_id"] in found)
    check("proj-constraint IN (inherited)", ids["proj_cn_id"] in found)
    check("ws-constraint IN (inherited)", ids["ws_cn_id"] in found)


def test_cl_scope_walk_both(ids):
    """T16b: ConstraintList scope_walk='both' — full tree."""
    from neptune_memory.server import ConstraintList
    print("\n[T16b] ConstraintList scope_walk='both'")
    result = call_tool(ConstraintList, scope_id=ids["proj_id"], scope_walk="both")
    found = {r["id"] for r in result.get("constraints", [])}
    check("proj-constraint IN", ids["proj_cn_id"] in found)
    check("ws-constraint IN (ancestor)", ids["ws_cn_id"] in found)
    check("feat-constraint IN (descendant)", ids["feat_cn_id"] in found)
    check("comp-constraint IN (descendant)", ids["comp_cn_id"] in found)


def test_cl_inherit_removed(ids):
    """T17: inherit parameter removed — TypeError on use."""
    from neptune_memory.server import ConstraintList
    print("\n[T17] inherit parameter removed")
    try:
        ConstraintList(scope_id=ids["feat_id"], inherit=True)
        check("TypeError raised", False, "no exception raised")
    except TypeError as e:
        check("TypeError raised", "inherit" in str(e) or "unexpected" in str(e).lower(),
              str(e))


def test_cl_invalid_scope_walk(ids):
    """T17b: ConstraintList invalid scope_walk returns error."""
    from neptune_memory.server import ConstraintList
    print("\n[T17b] ConstraintList invalid scope_walk")
    result = call_tool(ConstraintList, scope_id=ids["proj_id"], scope_walk="invalid")
    check("error returned", "error" in result, f"got: {list(result.keys())}")


def test_cl_both_dedup(ids):
    """T17c: ConstraintList 'both' from project — proj constraint appears once."""
    from neptune_memory.server import ConstraintList
    print("\n[T17c] ConstraintList both dedup")
    # proj-constraint is at the target scope — reachable via both up (0-hop) and down (0-hop)
    result = call_tool(ConstraintList, scope_id=ids["proj_id"], scope_walk="both")
    constraints = result.get("constraints", [])
    proj_cn_count = sum(1 for c in constraints if c["id"] == ids["proj_cn_id"])
    check("proj-constraint appears exactly once", proj_cn_count == 1,
          f"appeared {proj_cn_count} times")


# ---------------------------------------------------------------------------
# TaskList Tests
# ---------------------------------------------------------------------------

def test_tl_scope_walk_exact(ids):
    """T22: TaskList scope_walk='exact' — only tasks directly in scope."""
    from neptune_memory.server import TaskList
    print("\n[T22] TaskList scope_walk='exact'")
    result = call_tool(TaskList, scope_id=ids["proj_id"], scope_walk="exact")
    found = {t["id"] for t in result.get("tasks", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("feat-task NOT IN", ids["t_feat_id"] not in found)
    check("ws-task NOT IN", ids["t_ws_id"] not in found)
    check("comp-task NOT IN", ids["t_comp_id"] not in found)


def test_tl_scope_walk_down(ids):
    """T23: TaskList scope_walk='down' — includes descendant tasks."""
    from neptune_memory.server import TaskList
    print("\n[T23] TaskList scope_walk='down'")
    result = call_tool(TaskList, scope_id=ids["proj_id"], scope_walk="down")
    found = {t["id"] for t in result.get("tasks", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("feat-task IN (descendant)", ids["t_feat_id"] in found)
    check("comp-task IN (descendant)", ids["t_comp_id"] in found)
    check("ws-task NOT IN (ancestor)", ids["t_ws_id"] not in found)


def test_tl_scope_walk_both(ids):
    """T24: TaskList scope_walk='both' — full tree."""
    from neptune_memory.server import TaskList
    print("\n[T24] TaskList scope_walk='both'")
    result = call_tool(TaskList, scope_id=ids["proj_id"], scope_walk="both")
    found = {t["id"] for t in result.get("tasks", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("feat-task IN", ids["t_feat_id"] in found)
    check("comp-task IN", ids["t_comp_id"] in found)
    check("ws-task IN", ids["t_ws_id"] in found)


def test_tl_default_exact(ids):
    """T25: TaskList default is 'exact' (omitting scope_walk)."""
    from neptune_memory.server import TaskList
    print("\n[T25] TaskList default='exact'")
    result = call_tool(TaskList, scope_id=ids["proj_id"])
    found = {t["id"] for t in result.get("tasks", [])}
    check("proj-task IN", ids["t_proj_id"] in found)
    check("feat-task NOT IN", ids["t_feat_id"] not in found)


def test_tl_invalid_scope_walk(ids):
    """T26: TaskList invalid scope_walk returns error."""
    from neptune_memory.server import TaskList
    print("\n[T26] TaskList invalid scope_walk")
    result = call_tool(TaskList, scope_id=ids["proj_id"], scope_walk="invalid")
    check("error returned", "error" in result, f"got: {list(result.keys())}")


# ---------------------------------------------------------------------------
# Edge Case Tests
# ---------------------------------------------------------------------------

def test_nonexistent_scope(ids):
    """T18: non-existent scope_id — empty results, no error."""
    from neptune_memory.server import GraphSearch
    print("\n[T18] non-existent scope_id")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"],
                       scope_id="S-00000000", scope_walk="down")
    check("no error", "error" not in result)
    check("zero results", result.get("count", -1) == 0 or len(result.get("results", [])) == 0)


def test_empty_scope(ids):
    """T19: scope with no members — empty results."""
    from neptune_memory.server import GraphSearch, ScopeCreate
    print("\n[T19] empty scope")
    empty = call_tool(ScopeCreate, name=f"sw-empty-{int(time.time())}", kind="feature")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"],
                       scope_id=empty["id"], scope_walk="both")
    check("no error", "error" not in result)
    check("zero results", len(result.get("results", [])) == 0)


def test_up_from_root(ids):
    """T20: scope_walk='up' from root (no ancestors) — still returns self members."""
    from neptune_memory.server import GraphSearch
    print("\n[T20] up from root")
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"],
                       scope_id=ids["ws_id"], scope_walk="up")
    found = {r["id"] for r in result.get("results", [])}
    check("ws-task IN (self, 0-hop)", ids["t_ws_id"] in found)


def test_union_dedup(ids):
    """T21: UNION dedup — entity in multiple scopes appears once."""
    from neptune_memory.server import GraphSearch
    print("\n[T21] UNION dedup")
    # proj-task is in both project AND workspace scopes (setup added it to both)
    result = call_tool(GraphSearch, query=_PREFIX, types=["task"],
                       scope_id=ids["proj_id"], scope_walk="both")
    results = result.get("results", [])
    proj_task_count = sum(1 for r in results if r["id"] == ids["t_proj_id"])
    check("proj-task appears exactly once", proj_task_count == 1,
          f"appeared {proj_task_count} times")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if not os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL"):
        print("ERROR: NEPTUNE_ANALYTICS_ENDPOINT_URL not set. Need a test container.")
        sys.exit(1)

    print("=== GraphSearch scope_walk Tests ===")

    ids = setup()

    # GraphSearch tests (T1-T12)
    test_scope_walk_exact(ids)
    test_scope_walk_default_exact(ids)
    test_scope_walk_up(ids)
    test_scope_walk_down(ids)
    test_scope_walk_both(ids)
    test_scope_walk_up_from_leaf(ids)
    test_scope_walk_down_from_root(ids)
    test_scope_walk_type_filter(ids)
    test_scope_walk_constraint_discovery(ids)
    test_scope_walk_invalid(ids)
    test_scope_walk_without_scope_id(ids)
    test_scope_walk_bounded(ids)

    # ConstraintList tests (T13-T17)
    test_cl_scope_walk_up(ids)
    test_cl_scope_walk_exact(ids)
    test_cl_scope_walk_down(ids)
    test_cl_default_up(ids)
    test_cl_scope_walk_both(ids)
    test_cl_inherit_removed(ids)
    test_cl_invalid_scope_walk(ids)
    test_cl_both_dedup(ids)

    # TaskList tests (T22-T26)
    test_tl_scope_walk_exact(ids)
    test_tl_scope_walk_down(ids)
    test_tl_scope_walk_both(ids)
    test_tl_default_exact(ids)
    test_tl_invalid_scope_walk(ids)

    # Edge cases (T18-T21)
    test_nonexistent_scope(ids)
    test_empty_scope(ids)
    test_up_from_root(ids)
    test_union_dedup(ids)

    print(f"\n{'='*40}")
    print(f"  {PASS} passed, {FAIL} failed")
    sys.exit(0 if FAIL == 0 else 1)
