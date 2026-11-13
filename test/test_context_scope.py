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
    python3 test/test_context_scope.py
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


def _is_local_endpoint():
    url = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    return any(h in url for h in ("localhost", "127.0.0.1", "[::1]"))


def main():
    global PASS, FAIL

    if not _is_local_endpoint():
        print("SKIP: test_context_scope requires a local NEPTUNE_ANALYTICS_ENDPOINT_URL")
        return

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

    ts = int(time.time())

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

    # ─── Test 1: _resolve_walk_scopes from run scope finds ancestors ────

    print("\n=== Test 1: scope_walk='up' from run scope ===")

    resolved = _resolve_walk_scopes(_resolve_id(run_scope_id), "up")
    resolved_short = {s.split("/")[-1] for s in resolved}

    check("Run scope itself is in result",
          run_scope_id in resolved_short or run_scope_iri in resolved,
          f"resolved: {resolved_short}")

    check("Feature scope is in result (via contextScope)",
          feature_id in resolved_short or feature_iri in resolved,
          f"resolved: {resolved_short}")

    project_iri = _resolve_id(project_id)
    check("Project scope is in result (ancestor of feature)",
          project_id in resolved_short or project_iri in resolved,
          f"resolved: {resolved_short}")

    check("__execution root is in result (skos:narrower parent of run scope)",
          exec_root_id in resolved_short or exec_root_iri in resolved,
          f"resolved: {resolved_short}")

    # ─── Test 2: ConstraintList from run scope finds project constraints ─

    print("\n=== Test 2: ConstraintList(scope_id=run_scope, scope_walk='up') ===")

    constraints = call_tool(ConstraintList, scope_id=run_scope_id, scope_walk="up")
    constraint_texts = [c.get("text", "") for c in constraints.get("constraints", [])]

    check("Project constraint found via run scope",
          any(f"CTX-TEST-CONSTRAINT-{ts}" in t for t in constraint_texts),
          f"Found: {constraint_texts[:3]}")

    # ─── Test 3: scope_walk='down' from feature does NOT find run scope ──

    print("\n=== Test 3: scope_walk='down' from feature does NOT reach run scope ===")

    down_resolved = _resolve_walk_scopes(_resolve_id(feature_id), "down")
    down_short = {s.split("/")[-1] for s in down_resolved}

    check("Run scope NOT in down-walk from feature",
          run_scope_id not in down_short and run_scope_iri not in down_resolved,
          f"down_resolved includes: {down_short}")

    # ─── Test 4: Nested run scopes chain correctly ───────────────────────

    print("\n=== Test 4: Nested memory:contextScope chains ===")

    # Create an inner run scope that has contextScope → outer run scope
    inner_run = call_tool(ScopeCreate, name=f"run:inner-{ts}", kind="feature")
    inner_run_id = inner_run["id"].split("/")[-1]
    inner_run_iri = inner_run["id"]
    call_tool(ScopeAddChild, parent=exec_root_id, child=inner_run_id)

    # Inner run scope → outer run scope (which → feature → project)
    _store_edge(inner_run_iri, MEMORY_CONTEXT_SCOPE, _resolve_id(run_scope_id),
                validate=True, merge=True)
    print(f"  Inner run: {inner_run_id} → contextScope → {run_scope_id}")

    inner_resolved = _resolve_walk_scopes(_resolve_id(inner_run_id), "up")
    inner_short = {s.split("/")[-1] for s in inner_resolved}

    check("Inner run scope finds project (chained through outer run → feature → project)",
          project_id in inner_short or project_iri in inner_resolved,
          f"inner_resolved: {inner_short}")

    check("Inner run scope finds feature (chained through outer run → feature)",
          feature_id in inner_short or feature_iri in inner_resolved,
          f"inner_resolved: {inner_short}")

    # ─── Test 6: TaskGet full mode from run scope inherits constraints ──

    print("\n=== Test 6: TaskGet(mode='full') for a task in a run scope ===")

    # Create a task in the run scope
    from neptune_memory.server import TaskCreate, TaskGet
    task_in_run = call_tool(TaskCreate, title=f"ctx-run-task-{ts}", scope_id=run_scope_id)
    task_id = task_in_run["id"].split("/")[-1]
    print(f"  Task: {task_id} (in run scope {run_scope_id})")

    # TaskGet full mode should load constraints from the governance scope chain
    task_full = call_tool(TaskGet, task_id=task_id, mode="full")
    task_constraints = task_full.get("constraints", [])
    constraint_texts_tg = [c.get("text", "") for c in task_constraints]
    check("TaskGet full mode finds project constraint via contextScope",
          any(f"CTX-TEST-CONSTRAINT-{ts}" in t for t in constraint_texts_tg),
          f"Got {len(task_constraints)} constraints: {constraint_texts_tg[:3]}")

    # TaskGet should also find the decision
    task_decisions = task_full.get("decisions", [])
    decision_answers_tg = [d.get("answer", "") for d in task_decisions]
    check("TaskGet full mode finds project decision via contextScope",
          any("ctx test A" in a for a in decision_answers_tg),
          f"Got {len(task_decisions)} decisions: {decision_answers_tg[:3]}")

    # ─── Test 7: scope_walk='both' from run scope follows contextScope ──

    print("\n=== Test 7: scope_walk='both' from run scope ===")

    both_resolved = _resolve_walk_scopes(_resolve_id(run_scope_id), "both")
    both_short = {s.split("/")[-1] for s in both_resolved}
    print(f"  Resolved ({len(both_short)} scopes): {both_short}")

    check("scope_walk='both' includes run scope itself",
          run_scope_id in both_short,
          f"resolved: {both_short}")

    check("scope_walk='both' includes feature scope (via contextScope upward)",
          feature_id in both_short,
          f"resolved: {both_short}")

    check("scope_walk='both' includes project scope (ancestor of feature)",
          project_id in both_short,
          f"resolved: {both_short}")

    # Also test via ConstraintList with scope_walk='both'
    both_constraints = call_tool(ConstraintList, scope_id=run_scope_id, scope_walk="both")
    both_constraint_texts = [c.get("text", "") for c in both_constraints.get("constraints", [])]
    check("ConstraintList(scope_walk='both') from run scope finds project constraint",
          any(f"CTX-TEST-CONSTRAINT-{ts}" in t for t in both_constraint_texts),
          f"Found: {both_constraint_texts[:3]}")

    # ─── Test 5: Depth bound prevents infinite loops ─────────────────────

    print("\n=== Test 5: Cycle detection (depth bound) ===")

    # Create a cycle: A → contextScope → B, B → contextScope → A
    cycle_a = call_tool(ScopeCreate, name=f"cycle-a-{ts}", kind="feature")
    cycle_a_id = cycle_a["id"].split("/")[-1]
    cycle_a_iri = cycle_a["id"]
    cycle_b = call_tool(ScopeCreate, name=f"cycle-b-{ts}", kind="feature")
    cycle_b_id = cycle_b["id"].split("/")[-1]
    cycle_b_iri = cycle_b["id"]

    _store_edge(cycle_a_iri, MEMORY_CONTEXT_SCOPE, _resolve_id(cycle_b_id),
                validate=True, merge=True)
    _store_edge(cycle_b_iri, MEMORY_CONTEXT_SCOPE, _resolve_id(cycle_a_id),
                validate=True, merge=True)

    # Should not infinite loop — depth bound should catch it
    try:
        cycle_resolved = _resolve_walk_scopes(_resolve_id(cycle_a_id), "up")
        check("Cycle does not cause infinite recursion", True)
        check("Both cycle nodes in result",
              cycle_a_id in {s.split("/")[-1] for s in cycle_resolved} and
              cycle_b_id in {s.split("/")[-1] for s in cycle_resolved})
    except RecursionError:
        check("Cycle does not cause infinite recursion", False, "RecursionError!")

    # ─── Summary ─────────────────────────────────────────────────────────

    print(f"\n{'='*60}")
    print(f"Total: {PASS} passed, {FAIL} failed")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
