#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for memory:contextScope edge and scope-walk inheritance through run scopes.

Verifies that _resolve_walk_scopes follows memory:contextScope when walking "up"
from a run scope under __execution, enabling constraint/decision inheritance
without polluting scope_walk="down" from the feature scope.

Requires a running Neptune Analytics test container.
Set environment:
    NEPTUNE_GRAPH_ID=local
    NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:<PORT>
    AWS_DEFAULT_REGION=us-east-1

Run:
    python3 -m pytest test/test_context_scope.py

Each check of the former script is one pytest case, in the script's order
(Tests 1-4, 6, 7, then 5). The cases share the setup in module globals.
"""
import json, os, sys, time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

#: Shared state: the server/vocab names and the ids the setup and earlier
#: cases create (the script kept them as locals of main()).
C = {}


def call_tool(func, **kwargs):
    """Call MCP tool function, parse JSON response."""
    result = func(**kwargs)
    return json.loads(result)


def _is_local_endpoint():
    url = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    return any(h in url for h in _LOCAL_HOSTS)


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target, then run the script's setup (hierarchy, constraint,
    simulated __execution run scope).

    os.environ, sys.path and graph.py's module caches are restored
    afterwards: another file may share the pytest process.
    """
    if not _is_local_endpoint():
        pytest.fail("test_context_scope requires a local NEPTUNE_ANALYTICS_ENDPOINT_URL",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    try:
        _setup()
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)


def _setup():
    from neptune_memory.server import (
        ScopeCreate, ScopeAddChild, ScopeAddMember,
        ConstraintAdd, ConstraintList,
        IBISCreateIssue, IBISAddPosition, IBISAddEvidence,
        IBISAddArgument, IBISResolveIssue, DecisionCreate,
        GraphQuery,
    )
    from neptune_memory.server import _resolve_walk_scopes, _resolve_id, _store_edge
    from neptune_memory.vocab import (
        MEMORY_CONTEXT_SCOPE, SKOS_NARROWER, MEMORY_SCOPE_TYPE, RDFS_LABEL,
    )
    from neptune_memory.graph import _query
    C.update(ScopeCreate=ScopeCreate, ScopeAddChild=ScopeAddChild,
             ConstraintList=ConstraintList, _resolve_walk_scopes=_resolve_walk_scopes,
             _resolve_id=_resolve_id, _store_edge=_store_edge,
             MEMORY_CONTEXT_SCOPE=MEMORY_CONTEXT_SCOPE)

    ts = int(time.time())
    C["ts"] = ts

    # ─── Setup: project → feature hierarchy with a constraint ───────────

    print("\n=== Setup: project hierarchy + constraint ===")

    project = call_tool(ScopeCreate, name=f"ctx-project-{ts}", kind="project")
    project_id = project["id"].split("/")[-1]
    print(f"  Project: {project_id}")

    feature = call_tool(ScopeCreate, name=f"ctx-feature-{ts}", kind="feature")
    feature_id = feature["id"].split("/")[-1]
    call_tool(ScopeAddChild, parent=project_id, child=feature_id)
    print(f"  Feature: {feature_id} (child of project)")

    # Create a decision + constraint on the project scope
    issue = call_tool(IBISCreateIssue, text=f"ctx-test-issue-{ts}", scope_id=project_id)
    issue_id = issue["id"].split("/")[-1]
    pos = call_tool(IBISAddPosition, text="Test position", addresses=issue_id, status="adopted")
    pos_id = pos["id"].split("/")[-1]
    ev = call_tool(IBISAddEvidence, summary="Test evidence for context scope test", scope_id=project_id)
    ev_id = ev["id"].split("/")[-1]
    arg = call_tool(IBISAddArgument, claim="Test claim", supports=pos_id,
                    warrant="Test warrant", grounds=[ev_id])
    call_tool(IBISResolveIssue, issue_id=issue_id, adopted_position=pos_id)
    decision = call_tool(DecisionCreate, question="ctx test Q", answer="ctx test A",
                         rationale_issue=issue_id, scope_id=project_id)
    decision_id = decision["id"].split("/")[-1]

    constraint = call_tool(ConstraintAdd, text=f"CTX-TEST-CONSTRAINT-{ts}",
                           source_decision=decision_id, scope_id=project_id)
    constraint_id = constraint["id"].split("/")[-1]
    print(f"  Constraint: {constraint_id} (on project scope)")

    # ─── Simulate __execution namespace ─────────────────────────────────

    print("\n=== Simulate: run scope under __execution ===")

    # Create __execution root (or find existing)
    exec_root_rows = _query(
        f"MATCH (s:`{MEMORY_SCOPE_TYPE}`) "
        f"WHERE s.`{RDFS_LABEL}` = '__execution' "
        f"RETURN s.id AS id LIMIT 1", {})
    if exec_root_rows:
        exec_root_iri = exec_root_rows[0]["id"]
        exec_root_id = exec_root_iri.split("/")[-1]
    else:
        exec_root = call_tool(ScopeCreate, name="__execution", kind="workspace")
        exec_root_id = exec_root["id"].split("/")[-1]
        exec_root_iri = exec_root["id"]
    print(f"  __execution root: {exec_root_id}")

    # Create a run scope under __execution
    run_scope = call_tool(ScopeCreate, name=f"run:ctx-test:{ts}", kind="feature")
    run_scope_id = run_scope["id"].split("/")[-1]
    run_scope_iri = run_scope["id"]
    call_tool(ScopeAddChild, parent=exec_root_id, child=run_scope_id)
    print(f"  Run scope: {run_scope_id} (child of __execution)")

    # Create memory:contextScope edge: run scope → feature scope
    feature_iri = _resolve_id(feature_id)
    _store_edge(run_scope_iri, MEMORY_CONTEXT_SCOPE, feature_iri,
                validate=True, merge=True)
    print(f"  memory:contextScope: {run_scope_id} → {feature_id}")

    C.update(project_id=project_id, feature_id=feature_id, feature_iri=feature_iri,
             exec_root_id=exec_root_id, exec_root_iri=exec_root_iri,
             run_scope_id=run_scope_id, run_scope_iri=run_scope_iri)


# ─── Test 1: _resolve_walk_scopes from run scope finds ancestors ────

def _test1_resolved():
    if "resolved" not in C:
        print("\n=== Test 1: scope_walk='up' from run scope ===")
        C["resolved"] = C["_resolve_walk_scopes"](C["_resolve_id"](C["run_scope_id"]), "up")
    resolved = C["resolved"]
    return resolved, {s.split("/")[-1] for s in resolved}


def test_run_scope_itself_is_in_result():
    resolved, resolved_short = _test1_resolved()
    assert (C["run_scope_id"] in resolved_short or C["run_scope_iri"] in resolved), \
        f"resolved: {resolved_short}"


def test_feature_scope_is_in_result_via_contextscope():
    resolved, resolved_short = _test1_resolved()
    assert (C["feature_id"] in resolved_short or C["feature_iri"] in resolved), \
        f"resolved: {resolved_short}"


def test_project_scope_is_in_result_ancestor_of_feature():
    resolved, resolved_short = _test1_resolved()
    project_iri = C["_resolve_id"](C["project_id"])
    C["project_iri"] = project_iri
    assert (C["project_id"] in resolved_short or project_iri in resolved), \
        f"resolved: {resolved_short}"


def test_execution_root_is_in_result():
    resolved, resolved_short = _test1_resolved()
    assert (C["exec_root_id"] in resolved_short or C["exec_root_iri"] in resolved), \
        f"resolved: {resolved_short}"


# ─── Test 2: ConstraintList from run scope finds project constraints ─

def test_project_constraint_found_via_run_scope():
    print("\n=== Test 2: ConstraintList(scope_id=run_scope, scope_walk='up') ===")
    constraints = call_tool(C["ConstraintList"], scope_id=C["run_scope_id"], scope_walk="up")
    constraint_texts = [c.get("text", "") for c in constraints.get("constraints", [])]
    assert any(f"CTX-TEST-CONSTRAINT-{C['ts']}" in t for t in constraint_texts), \
        f"Found: {constraint_texts[:3]}"


# ─── Test 3: scope_walk='down' from feature does NOT find run scope ──

def test_run_scope_not_in_down_walk_from_feature():
    print("\n=== Test 3: scope_walk='down' from feature does NOT reach run scope ===")
    down_resolved = C["_resolve_walk_scopes"](C["_resolve_id"](C["feature_id"]), "down")
    down_short = {s.split("/")[-1] for s in down_resolved}
    assert (C["run_scope_id"] not in down_short and C["run_scope_iri"] not in down_resolved), \
        f"down_resolved includes: {down_short}"


# ─── Test 4: Nested run scopes chain correctly ───────────────────────

def _test4_inner():
    if "inner_resolved" not in C:
        print("\n=== Test 4: Nested memory:contextScope chains ===")
        # Create an inner run scope that has contextScope → outer run scope
        inner_run = call_tool(C["ScopeCreate"], name=f"run:inner-{C['ts']}", kind="feature")
        inner_run_id = inner_run["id"].split("/")[-1]
        inner_run_iri = inner_run["id"]
        call_tool(C["ScopeAddChild"], parent=C["exec_root_id"], child=inner_run_id)

        # Inner run scope → outer run scope (which → feature → project)
        C["_store_edge"](inner_run_iri, C["MEMORY_CONTEXT_SCOPE"],
                         C["_resolve_id"](C["run_scope_id"]), validate=True, merge=True)
        print(f"  Inner run: {inner_run_id} → contextScope → {C['run_scope_id']}")
        C["inner_resolved"] = C["_resolve_walk_scopes"](C["_resolve_id"](inner_run_id), "up")
    inner_resolved = C["inner_resolved"]
    return inner_resolved, {s.split("/")[-1] for s in inner_resolved}


def test_inner_run_scope_finds_project():
    inner_resolved, inner_short = _test4_inner()
    project_iri = C.get("project_iri") or C["_resolve_id"](C["project_id"])
    assert (C["project_id"] in inner_short or project_iri in inner_resolved), \
        f"inner_resolved: {inner_short}"


def test_inner_run_scope_finds_feature():
    inner_resolved, inner_short = _test4_inner()
    assert (C["feature_id"] in inner_short or C["feature_iri"] in inner_resolved), \
        f"inner_resolved: {inner_short}"


# ─── Test 6: TaskGet full mode from run scope inherits constraints ──

def _test6_task_full():
    if "task_full" not in C:
        print("\n=== Test 6: TaskGet(mode='full') for a task in a run scope ===")
        # Create a task in the run scope
        from neptune_memory.server import TaskCreate, TaskGet
        task_in_run = call_tool(TaskCreate, title=f"ctx-run-task-{C['ts']}",
                                scope_id=C["run_scope_id"])
        task_id = task_in_run["id"].split("/")[-1]
        print(f"  Task: {task_id} (in run scope {C['run_scope_id']})")
        # TaskGet full mode should load constraints from the governance scope chain
        C["task_full"] = call_tool(TaskGet, task_id=task_id, mode="full")
    return C["task_full"]


def test_taskget_full_finds_project_constraint_via_contextscope():
    task_full = _test6_task_full()
    task_constraints = task_full.get("constraints", [])
    constraint_texts_tg = [c.get("text", "") for c in task_constraints]
    assert any(f"CTX-TEST-CONSTRAINT-{C['ts']}" in t for t in constraint_texts_tg), \
        f"Got {len(task_constraints)} constraints: {constraint_texts_tg[:3]}"


def test_taskget_full_finds_project_decision_via_contextscope():
    task_full = _test6_task_full()
    task_decisions = task_full.get("decisions", [])
    decision_answers_tg = [d.get("answer", "") for d in task_decisions]
    assert any("ctx test A" in a for a in decision_answers_tg), \
        f"Got {len(task_decisions)} decisions: {decision_answers_tg[:3]}"


# ─── Test 7: scope_walk='both' from run scope follows contextScope ──

def _test7_both():
    if "both_short" not in C:
        print("\n=== Test 7: scope_walk='both' from run scope ===")
        both_resolved = C["_resolve_walk_scopes"](C["_resolve_id"](C["run_scope_id"]), "both")
        C["both_short"] = {s.split("/")[-1] for s in both_resolved}
        print(f"  Resolved ({len(C['both_short'])} scopes): {C['both_short']}")
    return C["both_short"]


def test_scope_walk_both_includes_run_scope_itself():
    both_short = _test7_both()
    assert C["run_scope_id"] in both_short, f"resolved: {both_short}"


def test_scope_walk_both_includes_feature_scope():
    both_short = _test7_both()
    assert C["feature_id"] in both_short, f"resolved: {both_short}"


def test_scope_walk_both_includes_project_scope():
    both_short = _test7_both()
    assert C["project_id"] in both_short, f"resolved: {both_short}"


def test_constraintlist_scope_walk_both_finds_project_constraint():
    both_constraints = call_tool(C["ConstraintList"], scope_id=C["run_scope_id"],
                                 scope_walk="both")
    both_constraint_texts = [c.get("text", "") for c in both_constraints.get("constraints", [])]
    assert any(f"CTX-TEST-CONSTRAINT-{C['ts']}" in t for t in both_constraint_texts), \
        f"Found: {both_constraint_texts[:3]}"


# ─── Test 5: Depth bound prevents infinite loops ─────────────────────

def _test5_cycle():
    if "cycle" not in C:
        print("\n=== Test 5: Cycle detection (depth bound) ===")
        ts = C["ts"]
        # Create a cycle: A → contextScope → B, B → contextScope → A
        cycle_a = call_tool(C["ScopeCreate"], name=f"cycle-a-{ts}", kind="feature")
        cycle_a_id = cycle_a["id"].split("/")[-1]
        cycle_a_iri = cycle_a["id"]
        cycle_b = call_tool(C["ScopeCreate"], name=f"cycle-b-{ts}", kind="feature")
        cycle_b_id = cycle_b["id"].split("/")[-1]
        cycle_b_iri = cycle_b["id"]

        _store_edge, ctx, rid = C["_store_edge"], C["MEMORY_CONTEXT_SCOPE"], C["_resolve_id"]
        _store_edge(cycle_a_iri, ctx, rid(cycle_b_id), validate=True, merge=True)
        _store_edge(cycle_b_iri, ctx, rid(cycle_a_id), validate=True, merge=True)

        # Should not infinite loop — depth bound should catch it
        try:
            cycle_resolved = C["_resolve_walk_scopes"](rid(cycle_a_id), "up")
            C["cycle"] = (None, cycle_a_id, cycle_b_id, cycle_resolved)
        except RecursionError as e:
            C["cycle"] = (e, cycle_a_id, cycle_b_id, None)
    return C["cycle"]


def test_cycle_does_not_cause_infinite_recursion():
    err, _a, _b, _r = _test5_cycle()
    assert err is None, "RecursionError!"


def test_both_cycle_nodes_in_result():
    err, cycle_a_id, cycle_b_id, cycle_resolved = _test5_cycle()
    # The script made this check only when no RecursionError was raised.
    assert err is None, "RecursionError!"
    assert (cycle_a_id in {s.split("/")[-1] for s in cycle_resolved} and
            cycle_b_id in {s.split("/")[-1] for s in cycle_resolved})


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
