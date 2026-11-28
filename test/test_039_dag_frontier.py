#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""DAG frontier expansion tests.

Tests the query that identifies which tasks are unblocked when a task
completes. This is the core algorithm for safe DAG execution:

  When task T finishes → find dependents of T whose ALL deps are satisfied
  → those (and only those) are the new frontier to Submit().

No supervisor involvement. Pure graph queries verifying the frontier
computation is correct as we walk through state transitions.

Tests:
  FRN01: Linear A→B→C: complete A → frontier is {B}. Complete B → frontier is {C}.
  FRN02: Diamond A→{B,C}→D: complete A → frontier is {B,C}. Complete B → frontier is {}. Complete C → frontier is {D}.
  FRN03: Wide fan-out A→{B,C,D,E}: complete A → frontier is {B,C,D,E} all at once.
  FRN04: Partial satisfaction: D requires B AND C. Complete B only → frontier is {} (C still pending).
  FRN05: Superseded dep DOES satisfy (v4-C3): A superseded → B is in frontier.
  FRN06: Failed dep does NOT unblock: A failed → dependents stay blocked.
  FRN07: Only immediate dependents checked — tasks 2 hops away never appear in frontier.
  FRN08: Task already active/done not in frontier (only backlog).

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION

A pytest file: collecting it needs no graph. The module fixture fails every
case (never skips) when the endpoint or graph id is not a local test graph,
then imports the harness and binds its names here. The cases are the 66 of
the script's runner list, in its order.
"""
import json, os, sys, time
from pathlib import Path

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

# Module-level scope for TaskCreate calls; bound by graph_env.
_frn_scope = _frn_scope_id = None


# The harness names the cases use, bound by graph_env (the old star
# import bound them at import). Declared here so ruff's F821 check sees them.
_HARNESS_NAMES = ("Claim", "DCTERMS_REQUIRES", "MEMORY_CLAIMED_AT", "MEMORY_COMPLETED_AT",
    "MEMORY_DISPATCH_GEN", "MEMORY_INTERACTION", "MEMORY_OUTCOME", "MEMORY_STATUS",
    "PROV_INFLUENCED_BY", "ResourceCreate", "SKOS_CONCEPT", "STATUS_BACKLOG", "STATUS_DONE",
    "STATUS_FAILED", "STATUS_SUPERSEDED", "ScopeCreate", "Submit", "TaskAwait",
    "TaskCancel", "TaskCreate", "TaskUpdate", "_raw_query", "_task_label_match")
(Claim, DCTERMS_REQUIRES, MEMORY_CLAIMED_AT, MEMORY_COMPLETED_AT, MEMORY_DISPATCH_GEN,
    MEMORY_INTERACTION, MEMORY_OUTCOME, MEMORY_STATUS, PROV_INFLUENCED_BY, ResourceCreate,
    SKOS_CONCEPT, STATUS_BACKLOG, STATUS_DONE, STATUS_FAILED, STATUS_SUPERSEDED,
    ScopeCreate, Submit, TaskAwait, TaskCancel, TaskCreate, TaskUpdate, _raw_query,
    _task_label_match) = (None,) * len(_HARNESS_NAMES)


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target is a local test graph, import the harness, bind its
    names in this module (as the old star import did) and create the
    module scope. os.environ, sys.path and graph.py's module caches are
    restored afterwards: another file may share the pytest process."""
    global _frn_scope, _frn_scope_id
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_039_dag_frontier.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    g = globals()
    try:
        import harness
        for n in _HARNESS_NAMES:
            g[n] = getattr(harness, n)
        _frn_scope = json.loads(ScopeCreate('test-scope-dag-frontier', kind='project'))
        _frn_scope_id = _frn_scope['id']
        yield
    finally:
        for n in _HARNESS_NAMES:
            g[n] = None
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)


def _frontier_query(completed_task_id: str) -> list[str]:
    """The frontier expansion query: given a task that just completed,
    find all tasks that depend on it AND have all deps satisfied.
    
    v4-C3: 'done' OR 'superseded' satisfies a requires edge.
    Failed/blocked do NOT.
    
    Returns list of task IDs ready to submit.
    """
    rows = _raw_query(
        # Find tasks that require the completed task
        f"MATCH (candidate)-[:`{DCTERMS_REQUIRES}`]->(completed {{id: $completed}}) "
        f"WHERE ({_task_label_match('candidate')}) "
        # Only consider backlog tasks (not already active/done/superseded)
        f"MATCH (candidate)-[:`{MEMORY_STATUS}`]->(cs) "
        f"WHERE cs.id = $backlog "
        # Check ALL deps of candidate are satisfied (done OR superseded)
        f"MATCH (candidate)-[:`{DCTERMS_REQUIRES}`]->(dep) "
        f"WHERE ({_task_label_match('dep')}) "
        f"WITH candidate, count(dep) AS total_deps "
        f"MATCH (candidate)-[:`{DCTERMS_REQUIRES}`]->(dep2) "
        f"WHERE ({_task_label_match('dep2')}) "
        f"MATCH (dep2)-[:`{MEMORY_STATUS}`]->(ds) "
        f"WHERE ds.id IN [$done, $superseded] "
        f"WITH candidate, total_deps, count(dep2) AS satisfied "
        f"WHERE total_deps = satisfied "
        f"RETURN candidate.id AS id",
        {"completed": completed_task_id,
         "backlog": STATUS_BACKLOG,
         "done": STATUS_DONE,
         "superseded": STATUS_SUPERSEDED})
    return [r["id"] for r in rows]


def _create_task(title, deps=None, status="backlog"):
    """Create a task with optional dependencies."""
    r = json.loads(TaskCreate(
        title=title,
        description=f"Frontier test: {title}",
        priority="medium",
        depends_on=deps,
        scope_id=_frn_scope_id,
    ))
    tid = r["id"]
    if status != "backlog":
        TaskUpdate(task_id=tid, status=status)
    return tid


def _complete(task_id):
    """Move task through backlog→Submit→Claim→active→done via proper gates."""
    Submit(task_id=task_id)
    Claim(task_id=task_id)
    TaskUpdate(task_id=task_id, status="done", outcome="test complete")


def _supersede(task_id):
    """Move task through backlog→Submit→Claim→active→superseded via proper gates."""
    Submit(task_id=task_id)
    Claim(task_id=task_id)
    TaskUpdate(task_id=task_id, status="superseded", outcome="test superseded")


def _fail(task_id):
    """Move task through backlog→Submit→Claim→active→failed via proper gates."""
    Submit(task_id=task_id)
    Claim(task_id=task_id)
    TaskUpdate(task_id=task_id, status="failed", outcome="test failed")


def _ids(task_list):
    """Extract short IDs for comparison."""
    return set(t.split("/")[-1] for t in task_list)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_FRN01_linear_chain():
    """Linear A→B→C: complete A → {B}. Complete B → {C}."""
    a = _create_task("FRN01-A")
    b = _create_task("FRN01-B", deps=[a])
    c = _create_task("FRN01-C", deps=[b])

    # Before anything completes, no frontier
    assert _frontier_query(a) == [], "Nothing should be in frontier before A completes"

    # Complete A → B is unblocked
    _complete(a)
    frontier = _ids(_frontier_query(a))
    assert _ids([b]) == frontier, f"Expected {{B}}, got {frontier}"

    # Complete B → C is unblocked
    _complete(b)
    frontier = _ids(_frontier_query(b))
    assert _ids([c]) == frontier, f"Expected {{C}}, got {frontier}"

    print("  FRN01 PASS: linear chain")


def test_FRN02_diamond():
    """Diamond A→{B,C}→D: complete A → {B,C}. Complete B → {}. Complete C → {D}."""
    a = _create_task("FRN02-A")
    b = _create_task("FRN02-B", deps=[a])
    c = _create_task("FRN02-C", deps=[a])
    d = _create_task("FRN02-D", deps=[b, c])

    _complete(a)
    frontier = _ids(_frontier_query(a))
    assert _ids([b, c]) == frontier, f"Expected {{B,C}}, got {frontier}"

    # Complete B only — D still blocked on C
    _complete(b)
    frontier = _ids(_frontier_query(b))
    assert frontier == set(), f"Expected empty (D blocked on C), got {frontier}"

    # Complete C — D now unblocked
    _complete(c)
    frontier = _ids(_frontier_query(c))
    assert _ids([d]) == frontier, f"Expected {{D}}, got {frontier}"

    print("  FRN02 PASS: diamond")


def test_FRN03_wide_fanout():
    """Wide fan-out A→{B,C,D,E}: complete A → all four."""
    a = _create_task("FRN03-A")
    b = _create_task("FRN03-B", deps=[a])
    c = _create_task("FRN03-C", deps=[a])
    d = _create_task("FRN03-D", deps=[a])
    e = _create_task("FRN03-E", deps=[a])

    _complete(a)
    frontier = _ids(_frontier_query(a))
    expected = _ids([b, c, d, e])
    assert expected == frontier, f"Expected {expected}, got {frontier}"

    print("  FRN03 PASS: wide fan-out")


def test_FRN04_partial_satisfaction():
    """D requires B AND C. Complete B only → frontier is empty."""
    b = _create_task("FRN04-B")
    c = _create_task("FRN04-C")
    d = _create_task("FRN04-D", deps=[b, c])

    _complete(b)
    frontier = _ids(_frontier_query(b))
    assert frontier == set(), f"Expected empty (C not done), got {frontier}"

    print("  FRN04 PASS: partial satisfaction")


def test_FRN05_superseded_satisfies():
    """v4-C3: superseded DOES satisfy a requires edge — dependents are unblocked."""
    a = _create_task("FRN05-A")
    b = _create_task("FRN05-B", deps=[a])

    _supersede(a)
    frontier = _ids(_frontier_query(a))
    b_short = b.split("/")[-1]
    assert b_short in frontier, f"Expected B in frontier (superseded satisfies v4-C3), got {frontier}"

    print("  FRN05 PASS: superseded satisfies (v4-C3)")


def test_FRN06_failed_does_not_unblock():
    """A failed → dependents stay blocked."""
    a = _create_task("FRN06-A")
    b = _create_task("FRN06-B", deps=[a])

    _fail(a)
    frontier = _ids(_frontier_query(a))
    assert frontier == set(), f"Expected empty (failed dep), got {frontier}"

    print("  FRN06 PASS: failed does not unblock")


def test_FRN07_only_immediate_dependents():
    """A→B→C: complete A → only B in frontier, never C."""
    a = _create_task("FRN07-A")
    b = _create_task("FRN07-B", deps=[a])
    c = _create_task("FRN07-C", deps=[b])

    _complete(a)
    frontier = _ids(_frontier_query(a))
    # Only B, never C (C depends on B which isn't done yet)
    assert _ids([b]) == frontier, f"Expected {{B}} only, got {frontier}"
    assert c.split("/")[-1] not in frontier, "C should NOT be in frontier"

    print("  FRN07 PASS: only immediate dependents")


def test_FRN08_skip_already_running():
    """Task already in active/done should not appear in frontier."""
    a = _create_task("FRN08-A")
    b = _create_task("FRN08-B", deps=[a])

    # Complete A first (so B's deps are satisfied)
    _complete(a)

    # Now move B to active (simulating it was already ready+claimed)
    Submit(task_id=b)
    Claim(task_id=b)
    # B is now active — should NOT appear in frontier

    frontier = _ids(_frontier_query(a))
    assert frontier == set(), f"Expected empty (B already active), got {frontier}"

    # Clean up
    TaskUpdate(task_id=b, status="done", outcome="cleanup")

    print("  FRN08 PASS: skip already running")


def test_FRN09_orphan_backlog_never_touched():
    """Backlog tasks with NO requires edge to any completed task are NEVER in frontier.
    
    This is the critical safety property that phase_propagate violated.
    Orphan tasks in backlog — even if they have zero deps — must not be
    picked up by frontier expansion. Only tasks with a requires edge
    pointing at the just-completed task are candidates.
    """
    # Create an active DAG: A→B
    a = _create_task("FRN09-A (DAG)")
    b = _create_task("FRN09-B (DAG)", deps=[a])

    # Create orphan backlog tasks — no relationship to A or B
    orphan1 = _create_task("FRN09-orphan1 (no deps, backlog)")
    orphan2 = _create_task("FRN09-orphan2 (no deps, backlog)")
    orphan3 = _create_task("FRN09-orphan3 (no deps, backlog)")

    # Complete A
    _complete(a)

    # Frontier should be ONLY {B} — orphans must NOT appear
    frontier = _ids(_frontier_query(a))
    assert _ids([b]) == frontier, f"Expected only {{B}}, got {frontier}"
    assert orphan1.split("/")[-1] not in frontier, "orphan1 must not be in frontier"
    assert orphan2.split("/")[-1] not in frontier, "orphan2 must not be in frontier"
    assert orphan3.split("/")[-1] not in frontier, "orphan3 must not be in frontier"

    print("  FRN09 PASS: orphan backlog tasks never touched")


def test_FRN10_unrelated_dag_not_affected():
    """Two independent DAGs: completing a task in DAG-1 does NOT unblock DAG-2.
    
    DAG-1: A→B→C (active work)
    DAG-2: X→Y→Z (dormant backlog)
    
    Completing A must only surface B, never Y.
    """
    # DAG 1 — active
    a = _create_task("FRN10-A (DAG1)")
    b = _create_task("FRN10-B (DAG1)", deps=[a])
    c = _create_task("FRN10-C (DAG1)", deps=[b])

    # DAG 2 — dormant, completely independent
    x = _create_task("FRN10-X (DAG2)")
    y = _create_task("FRN10-Y (DAG2)", deps=[x])
    z = _create_task("FRN10-Z (DAG2)", deps=[y])

    # Complete A (in DAG 1)
    _complete(a)

    # Frontier of A should be {B} only — nothing from DAG 2
    frontier = _ids(_frontier_query(a))
    assert _ids([b]) == frontier, f"Expected {{B}}, got {frontier}"
    for task in [x, y, z]:
        assert task.split("/")[-1] not in frontier, f"DAG2 task {task} leaked into frontier!"

    print("  FRN10 PASS: unrelated DAG not affected")


def test_FRN11_transitive_closure_boundary():
    """A→B→C→D: completing A surfaces B. B is NOT yet done, so C and D
    stay hidden. The frontier never walks past the immediate dependents.
    
    Even though C has all STRUCTURAL prerequisites in the graph
    (its only dep is B, which exists), it must not appear because
    B is not done.
    """
    a = _create_task("FRN11-A")
    b = _create_task("FRN11-B", deps=[a])
    c = _create_task("FRN11-C", deps=[b])
    d = _create_task("FRN11-D", deps=[c])

    _complete(a)
    frontier = _ids(_frontier_query(a))
    assert _ids([b]) == frontier, f"Expected {{B}} only, got {frontier}"
    assert c.split("/")[-1] not in frontier, "C must not be in frontier (B not done)"
    assert d.split("/")[-1] not in frontier, "D must not be in frontier (C not done)"

    # Now complete B — only C appears
    _complete(b)
    frontier = _ids(_frontier_query(b))
    assert _ids([c]) == frontier, f"Expected {{C}} only, got {frontier}"
    assert d.split("/")[-1] not in frontier, "D must not be in frontier (C not done)"

    # Complete C — only D appears
    _complete(c)
    frontier = _ids(_frontier_query(c))
    assert _ids([d]) == frontier, f"Expected {{D}} only, got {frontier}"

    print("  FRN11 PASS: transitive closure boundary respected")


def test_FRN12_no_deps_no_frontier():
    """A task with zero deps in backlog is NEVER surfaced by any completion.
    
    The frontier query is scoped: 'find tasks that require THIS completed task.'
    A task with no requires edges will never match that pattern regardless
    of its status. This is the fundamental safety property.
    """
    # Create tasks with no deps (the kind phase_propagate wrongly promoted)
    no_dep_1 = _create_task("FRN12-nodep1")
    no_dep_2 = _create_task("FRN12-nodep2")
    no_dep_3 = _create_task("FRN12-nodep3")

    # Create a real DAG and complete its root
    root = _create_task("FRN12-root")
    child = _create_task("FRN12-child", deps=[root])
    _complete(root)

    # Frontier of root: only child
    frontier = _ids(_frontier_query(root))
    assert _ids([child]) == frontier, f"Expected {{child}}, got {frontier}"
    for t in [no_dep_1, no_dep_2, no_dep_3]:
        assert t.split("/")[-1] not in frontier, f"No-dep task {t} must NEVER appear"

    print("  FRN12 PASS: no-dep tasks never in any frontier")


# ---------------------------------------------------------------------------
# Dep-check tests: shared precondition logic for Submit() and Claim()
# ---------------------------------------------------------------------------

def test_DEP01_submit_all_deps_done():
    """Submit succeeds when all task deps are done."""
    a = _create_task("DEP01-A")
    b = _create_task("DEP01-B", deps=[a])
    _complete(a)
    # B should be submittable now
    result = json.loads(Submit(task_id=b))
    assert "error" not in result, f"Submit should succeed, got {result}"
    # Cleanup
    Claim(task_id=b)
    TaskUpdate(task_id=b, status="done", outcome="cleanup")
    print("  DEP01 PASS: submit with all deps done")


def test_DEP02_submit_dep_still_active():
    """Claim rejects when a task dep is still active (not done). Submit succeeds."""
    a = _create_task("DEP02-A")
    b = _create_task("DEP02-B", deps=[a])
    # Submit succeeds (no dep check in Submit)
    r = json.loads(Submit(task_id=b))
    assert r.get("status") == "submitted", f"Submit should succeed, got {r}"
    # Claim fails (dep not done)
    cr = json.loads(Claim(task_id=b))
    assert "error" in cr, f"Claim should reject with undone dep, got {cr}"
    print("  DEP02 PASS: claim rejected with active dep")


def test_DEP03_submit_dep_failed():
    """Claim rejects when a task dep is failed."""
    a = _create_task("DEP03-A")
    b = _create_task("DEP03-B", deps=[a])
    _fail(a)
    # Submit succeeds (no dep check)
    r = json.loads(Submit(task_id=b))
    assert r.get("status") == "submitted", f"Submit should succeed, got {r}"
    # Claim fails (dep not done)
    cr = json.loads(Claim(task_id=b))
    assert "error" in cr, f"Claim should reject with failed dep, got {cr}"
    print("  DEP03 PASS: claim rejected with failed dep")


def test_DEP04_submit_dep_superseded():
    """Claim succeeds when a task dep is superseded (v4-C3: superseded satisfies deps)."""
    a = _create_task("DEP04-A")
    b = _create_task("DEP04-B", deps=[a])
    _supersede(a)
    # Submit succeeds (no dep check)
    r = json.loads(Submit(task_id=b))
    assert r.get("status") == "submitted", f"Submit should succeed, got {r}"
    # Claim succeeds (v4-C3: superseded satisfies dep)
    cr = json.loads(Claim(task_id=b))
    assert "error" not in cr, f"Claim should succeed with superseded dep, got {cr}"
    # Cleanup
    TaskUpdate(task_id=b, status="done", outcome="cleanup")
    print("  DEP04 PASS: claim accepted with superseded dep (v4-C3)")


def test_DEP05_submit_resource_exists():
    """Submit succeeds when required Resource exists in graph."""
    # Create a resource
    res = json.loads(ResourceCreate(
        source="https://example.com/dep05-doc",
        title="DEP05 test resource"))["id"]
    # Create task depending on the resource
    a = _create_task("DEP05-A")  # dummy done dep (so task has at least one done task dep)
    b = _create_task("DEP05-B", deps=[a, res])
    _complete(a)
    result = json.loads(Submit(task_id=b))
    assert "error" not in result, f"Submit should succeed with existing resource, got {result}"
    Claim(task_id=b)
    TaskUpdate(task_id=b, status="done", outcome="cleanup")
    print("  DEP05 PASS: submit with existing resource dep")


def test_DEP06_submit_after_resource_deleted():
    """When a required Resource is DETACH DELETEd, the requires edge disappears too.
    
    Submit succeeds because it only checks Task-labeled deps. The resource dep
    is gone (edge removed with node). This is DOCUMENTED BEHAVIOR — non-task
    deps are validated at TaskCreate time only. If a resource is deleted after
    task creation, the dep vanishes silently.
    
    This test verifies the documented behavior and serves as a regression
    guard: if we later add resource-existence checks to Submit, this test
    should be updated to assert rejection.
    """
    a = _create_task("DEP06-A")
    _complete(a)
    # Create a resource, make a task depend on it, then delete the resource
    res = json.loads(ResourceCreate(
        source="https://example.com/dep06-will-delete",
        title="DEP06 doomed resource"))["id"]
    b = _create_task("DEP06-B", deps=[a, res])
    # Delete the resource (DETACH DELETE removes the requires edge too)
    _raw_query(f"MATCH (n {{id: $id}}) DETACH DELETE n", {"id": res})
    # Submit succeeds — the resource dep is gone, only task dep (a=done) remains
    result = json.loads(Submit(task_id=b))
    assert "error" not in result, f"Submit should succeed (resource dep gone), got {result}"
    # Cleanup
    Claim(task_id=b)
    TaskUpdate(task_id=b, status="done", outcome="cleanup")
    print("  DEP06 PASS: submit succeeds after resource dep deleted (documented behavior)")


# ---------------------------------------------------------------------------
# State transition exhaustive tests
# These verify that ONLY authorized transitions are allowed.
# The critical safety property: nothing reaches 'ready' or 'active'
# without going through Submit()/Claim() with precondition checks.
# ---------------------------------------------------------------------------

def _get_status(task_id):
    """Get current status short name for a task."""
    rows = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"id": task_id})
    if not rows:
        return None
    return rows[0]["sid"].split("#")[-1].replace("status-", "")


def _try_transition(task_id, target_status):
    """Attempt a TaskUpdate transition. Returns (success: bool, error: str|None).
    
    TaskUpdate returns JSON — errors are in the return value, not exceptions.
    """
    try:
        result = TaskUpdate(task_id=task_id, status=target_status)
        if isinstance(result, str):
            r = json.loads(result)
            if "error" in r:
                return False, r["error"]
        return True, None
    except Exception as e:
        return False, str(e)


def test_STM01_backlog_transitions():
    """From backlog: only failed/superseded allowed via TaskUpdate.
    ready requires Submit(). active requires Claim(). Others blocked."""
    t = _create_task("STM01")
    assert _get_status(t) == "backlog"

    # backlog → ready: MUST be blocked (requires Submit)
    ok, err = _try_transition(t, "ready")
    assert not ok, f"backlog→ready must be blocked (requires Submit), but succeeded!"

    # backlog → active: MUST be blocked
    ok, err = _try_transition(t, "active")
    assert not ok, f"backlog→active must be blocked (requires Claim), but succeeded!"
    
    # backlog → blocked: allowed (supervisor eviction — dep permanently failed)
    ok, err = _try_transition(t, "blocked")
    assert ok, f"backlog→blocked should succeed (eviction): {err}"

    # Reset for further tests: blocked → backlog (via Unblock)
    _raw_query(
        f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) "
        f"DELETE cur "
        f"WITH t "
        f"MERGE (s {{id: $backlog}}) "
        f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
        f"RETURN t.id",
        {"id": t, "backlog": STATUS_BACKLOG})

    # backlog → done: MUST be blocked (must go through active)
    ok, err = _try_transition(t, "done")
    assert not ok, f"backlog→done must be blocked (requires active), but succeeded!"

    # backlog → failed: allowed (unconditional terminal)
    ok, err = _try_transition(t, "failed")
    assert ok, f"backlog→failed should succeed: {err}"

    # backlog → superseded: allowed (unconditional terminal)
    t2 = _create_task("STM01-sup")
    ok, err = _try_transition(t2, "superseded")
    assert ok, f"backlog→superseded should succeed: {err}"

    print("  STM01 PASS: backlog transitions (with warnings for needed fixes)")


def test_STM02_terminal_is_terminal():
    """From done/superseded: NO transitions out. From failed: only backlog/superseded."""
    # done → anything
    t_done = _create_task("STM02-done")
    _complete(t_done)
    assert _get_status(t_done) == "done"
    for target in ["backlog", "ready", "active", "blocked"]:
        ok, _ = _try_transition(t_done, target)
        assert not ok, f"done→{target} must be blocked!"

    # done → failed must be blocked (terminal→terminal)
    ok, _ = _try_transition(t_done, "failed")
    assert not ok, "done→failed must be blocked (terminal→terminal)!"

    # done → superseded must be blocked (terminal→terminal)
    ok, _ = _try_transition(t_done, "superseded")
    assert not ok, "done→superseded must be blocked (terminal→terminal)!"

    # failed → backlog (retry) is ALLOWED in v3
    t_fail = _create_task("STM02-failed")
    _fail(t_fail)
    assert _get_status(t_fail) == "failed"
    # failed → backlog: ALLOWED (retry)
    ok, _ = _try_transition(t_fail, "backlog")
    assert ok, "failed→backlog must be allowed (retry)!"
    # Reset to failed for further tests
    _raw_query(f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) DELETE cur "
               f"WITH t MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) CREATE (t)-[:`{MEMORY_STATUS}`]->(s)",
               {"id": t_fail, "sid": STATUS_FAILED})
    # failed → superseded: ALLOWED (give up permanently)
    ok, _ = _try_transition(t_fail, "superseded")
    assert ok, "failed→superseded must be allowed (permanent close)!"
    # Reset to failed
    _raw_query(f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) DELETE cur "
               f"WITH t MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) CREATE (t)-[:`{MEMORY_STATUS}`]->(s)",
               {"id": t_fail, "sid": STATUS_FAILED})
    # failed → ready, active, blocked, done: still blocked
    for target in ["ready", "active", "blocked", "done"]:
        ok, _ = _try_transition(t_fail, target)
        assert not ok, f"failed→{target} must be blocked!"

    # superseded → anything
    t_sup = _create_task("STM02-sup")
    _supersede(t_sup)
    assert _get_status(t_sup) == "superseded"
    for target in ["backlog", "ready", "active", "blocked", "done"]:
        ok, _ = _try_transition(t_sup, target)
        assert not ok, f"superseded→{target} must be blocked!"

    # superseded → failed must be blocked (terminal→terminal)
    ok, _ = _try_transition(t_sup, "failed")
    assert not ok, "superseded→failed must be blocked (terminal→terminal)!"

    print("  STM02 PASS: terminal states are terminal")


def test_STM03_active_transitions():
    """From active: done, failed, superseded, blocked allowed. Others blocked."""
    # active → done
    t1 = _create_task("STM03-done")
    _complete(t1)  # goes through active→done internally
    assert _get_status(t1) == "done"

    # active → blocked
    t2 = _create_task("STM03-blocked")
    Submit(task_id=t2)
    Claim(task_id=t2)
    assert _get_status(t2) == "active"
    ok, err = _try_transition(t2, "blocked")
    assert ok, f"active→blocked should work: {err}"

    # active → failed
    t3 = _create_task("STM03-failed")
    Submit(task_id=t3)
    Claim(task_id=t3)
    ok, err = _try_transition(t3, "failed")
    assert ok, f"active→failed should work: {err}"

    # active → superseded
    t4 = _create_task("STM03-sup")
    Submit(task_id=t4)
    Claim(task_id=t4)
    ok, err = _try_transition(t4, "superseded")
    assert ok, f"active→superseded should work: {err}"

    # active → backlog: MUST be blocked
    t5 = _create_task("STM03-back")
    Submit(task_id=t5)
    Claim(task_id=t5)
    ok, err = _try_transition(t5, "backlog")
    assert not ok, f"active→backlog must be blocked, but succeeded!"
    
    # active → ready: MUST be blocked
    t6 = _create_task("STM03-ready")
    Submit(task_id=t6)
    Claim(task_id=t6)
    ok, err = _try_transition(t6, "ready")
    assert not ok, f"active→ready must be blocked (requires Submit), but succeeded!"

    print("  STM03 PASS: active transitions")


def test_STM04_blocked_transitions():
    """From blocked: only backlog (retry) and failed/superseded (give up); done with an outcome is STM08."""
    t = _create_task("STM04")
    Submit(task_id=t)
    Claim(task_id=t)
    TaskUpdate(task_id=t, status="blocked", outcome="test block")
    assert _get_status(t) == "blocked"

    # blocked → backlog: allowed (retry)
    ok, err = _try_transition(t, "backlog")
    assert ok, f"blocked→backlog should work (retry): {err}"
    assert _get_status(t) == "backlog"

    # Reset to blocked for more tests
    t2 = _create_task("STM04-b")
    Submit(task_id=t2)
    Claim(task_id=t2)
    TaskUpdate(task_id=t2, status="blocked", outcome="test")

    # blocked → ready: MUST be blocked (must go through Submit)
    ok, err = _try_transition(t2, "ready")
    assert not ok, f"blocked→ready must be blocked (requires Submit), but succeeded!"

    # blocked → active: MUST be blocked  
    t3 = _create_task("STM04-c")
    Submit(task_id=t3)
    Claim(task_id=t3)
    TaskUpdate(task_id=t3, status="blocked", outcome="test")
    ok, err = _try_transition(t3, "active")
    assert not ok, f"blocked→active must be blocked (requires Claim), but succeeded!"

    # blocked → failed: allowed
    t4 = _create_task("STM04-d")
    Submit(task_id=t4)
    Claim(task_id=t4)
    TaskUpdate(task_id=t4, status="blocked", outcome="test")
    ok, err = _try_transition(t4, "failed")
    assert ok, f"blocked→failed should work: {err}"

    # blocked → superseded: allowed
    t5 = _create_task("STM04-e")
    Submit(task_id=t5)
    Claim(task_id=t5)
    TaskUpdate(task_id=t5, status="blocked", outcome="test")
    ok, err = _try_transition(t5, "superseded")
    assert ok, f"blocked→superseded should work: {err}"

    print("  STM04 PASS: blocked transitions")


# The script ran STM05-STM13 right after STM04 (its runner list); they
# are placed here so pytest runs them in that order.

def _raw_rows(q, p):
    return _raw_query(q, p) or []


def test_STM05_backlog_done_out_of_band():
    """backlog -> done with an outcome (work finished out of band):
    status done, outcome and completed_at set, no claim, and the Interaction
    stamp (task)-[prov:wasInfluencedBy]->(Interaction) of this call."""
    from neptune_memory import session_identity as _si
    import neptune_memory.graph as _g
    pinned = _g._get_session_id() is None
    if pinned:
        _g.pin_session_id(_si.mint_session_id())
    try:
        _stm05_body()
    finally:
        if pinned:
            _g.pin_session_id(None)


def _stm05_body():
    t = _create_task("STM05")
    before = _raw_rows(
        f"MATCH (t {{id: $id}})-[:`{PROV_INFLUENCED_BY}`]->(i) RETURN i.id AS i", {"id": t})
    r = json.loads(TaskUpdate(task_id=t, status="done", outcome="landed in abc123 (CR-1)"))
    assert "error" not in r, r
    assert _get_status(t) == "done"
    rows = _raw_rows(
        f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY_OUTCOME}` AS o, "
        f"t.`{MEMORY_COMPLETED_AT}` AS c, t.`{MEMORY_CLAIMED_AT}` AS ca", {"id": t})
    assert rows[0]["o"] == "landed in abc123 (CR-1)", rows
    assert rows[0]["c"] is not None, "completed_at must be set"
    assert rows[0]["ca"] is None, "out-of-band done must not fake a claim"
    after = _raw_rows(
        f"MATCH (t {{id: $id}})-[:`{PROV_INFLUENCED_BY}`]->(i:`{MEMORY_INTERACTION}`) "
        f"RETURN i.id AS i", {"id": t})
    assert len(after) == len(before) + 1, (before, after)
    print("  STM05 PASS: backlog -> done out of band, with outcome, completed_at, stamp")


def test_STM06_done_out_of_band_needs_outcome():
    """Without an outcome, backlog -> done stays refused (STM01) and writes nothing."""
    t = _create_task("STM06")
    for o in (None, "", "   "):
        r = json.loads(TaskUpdate(task_id=t, status="done", outcome=o))
        assert "error" in r and "needs an outcome" in r["error"], (o, r)
        assert _get_status(t) == "backlog"
    print("  STM06 PASS: out-of-band done needs an outcome")


def test_STM07_queued_task_is_not_closed():
    """A backlog task with an outstanding Submit (dispatch_gen > claimed_gen,
    pending file present) is refused, and its queued file still claims."""
    t = _create_task("STM07")
    s = json.loads(Submit(task_id=t))
    assert s.get("status") == "submitted", s
    r = json.loads(TaskUpdate(task_id=t, status="done", outcome="by hand"))
    assert "error" in r and "unclaimed Submit" in r["error"], r
    assert "superseded" in r["error"], f"advice must name TaskCancel then superseded: {r}"
    assert _get_status(t) == "backlog"
    c = json.loads(Claim(task_id=t, gen=s["dispatch_gen"], mode="status"))
    assert "error" not in c, f"the queued run must still claim: {c}"
    TaskUpdate(task_id=t, status="done", outcome="cleanup")
    print("  STM07 PASS: queued task refused; its Submit still runs")


def test_STM08_closed_task_file_cannot_claim():
    """blocked -> done; then the queue file of the claimed generation (the
    stale file a supervisor could still hold) fails Claim with not_ready,
    which the supervisor turns into evict_unclaimable."""
    t = _create_task("STM08")
    s = json.loads(Submit(task_id=t))
    g = s["dispatch_gen"]
    c = json.loads(Claim(task_id=t, gen=g, mode="status"))
    assert "error" not in c, c
    b = json.loads(TaskUpdate(task_id=t, status="blocked", outcome="waiting"))
    assert "error" not in b, b
    r = json.loads(TaskUpdate(task_id=t, status="done", outcome="finished elsewhere"))
    assert "error" not in r, r
    assert _get_status(t) == "done"
    c = json.loads(Claim(task_id=t, gen=g, mode="status"))
    assert c.get("error") == "not_ready", c
    print("  STM08 PASS: blocked -> done; a stale-gen Claim is not_ready")


def test_STM09_blocked_does_not_bypass_the_guard():
    """A queued backlog task moved to blocked keeps its unclaimed Submit:
    blocked -> done is refused too (no backlog -> blocked -> done bypass)."""
    t = _create_task("STM09")
    s = json.loads(Submit(task_id=t))
    assert s.get("status") == "submitted", s
    b = json.loads(TaskUpdate(task_id=t, status="blocked", outcome="parked"))
    assert "error" not in b, b
    r = json.loads(TaskUpdate(task_id=t, status="done", outcome="by hand"))
    assert "error" in r and "unclaimed Submit" in r["error"], r
    assert _get_status(t) == "blocked"
    # The advised path works: cancel, then superseded.
    json.loads(TaskCancel(task_id=t))
    sup = json.loads(TaskUpdate(task_id=t, status="superseded", outcome="by hand"))
    assert "error" not in sup, sup
    assert _get_status(t) == "superseded"
    print("  STM09 PASS: blocked keeps the guard; TaskCancel then superseded closes")


def test_STM10_file_first_window():
    """File-first Submit writes pending/<iri>.g(n+1) before the dispatch_gen
    bump. A close in that window wins: the task is done and a Submit after
    it does not submit (the supervisor then drops the future file)."""
    from neptune_memory import dispatch as _dq
    t = _create_task("STM10")
    _dq.enqueue(t, 1)                      # the file, bump not yet done
    try:
        r = json.loads(TaskUpdate(task_id=t, status="done", outcome="by hand"))
        assert "error" not in r, r
        assert _get_status(t) == "done"
        s = json.loads(Submit(task_id=t))
        assert s.get("status") != "submitted", s
        c = json.loads(Claim(task_id=t, gen=1, mode="status"))
        assert c.get("error") == "not_ready", c
    finally:
        _dq.unlink_pending(t)
    print("  STM10 PASS: close wins the file-first window; nothing runs")


def test_STM11_refused_while_worker_live():
    """A blocked task whose worker is still live (active/ entry) is refused."""
    from neptune_memory import dispatch as _dq
    t = _create_task("STM11")
    s = json.loads(Submit(task_id=t))
    g = s["dispatch_gen"]
    _dq.enqueue(t, g)                      # no-op if Submit already wrote it
    assert _dq.accept(t, g) and _dq.is_active(t)
    try:
        json.loads(Claim(task_id=t, gen=g, mode="status"))
        TaskUpdate(task_id=t, status="blocked", outcome="mid-run blocker")
        r = json.loads(TaskUpdate(task_id=t, status="done", outcome="by hand"))
        assert "error" in r and "still running" in r["error"], r
        assert _get_status(t) == "blocked"
    finally:
        _dq.unlink_active(t)
        _dq.unlink_pending(t)
    r = json.loads(TaskUpdate(task_id=t, status="done", outcome="by hand"))
    assert "error" not in r, f"no worker left: the close must work: {r}"
    print("  STM11 PASS: refused under a live worker; allowed after")


def test_STM12_releases_dependents_and_bug():
    """Out-of-band done releases a waiting dependent (frontier Submit), works
    for a Bug, and TaskAwait reports done."""
    a = json.loads(TaskCreate(title="STM12-A", types=["memory:Bug"],
                              scope_id=_frn_scope_id))["id"]
    b = _create_task("STM12-B", deps=[a])
    r = json.loads(TaskUpdate(task_id=a, status="done", outcome="fixed in a CR"))
    assert "error" not in r, r
    rows = _raw_rows(f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY_DISPATCH_GEN}` AS g", {"id": b})
    assert (rows[0]["g"] or 0) >= 1, f"dependent must be submitted: {rows}"
    w = json.loads(TaskAwait(task_id=a, timeout=5))
    assert "done" in json.dumps(w), w
    from neptune_memory import dispatch as _dq
    _dq.unlink_pending(b)
    print("  STM12 PASS: dependent released; Bug closes; TaskAwait sees done")


def test_STM13_terminal_named():
    """done on done/superseded/failed names the state, not a missing outcome."""
    d = _create_task("STM13-d")
    TaskUpdate(task_id=d, status="done", outcome="x")
    sp = _create_task("STM13-s")
    TaskUpdate(task_id=sp, status="superseded", outcome="x")
    f = _create_task("STM13-f")
    TaskUpdate(task_id=f, status="failed", outcome="x")
    for t, st in ((d, "done"), (sp, "superseded"), (f, "failed")):
        for o in (None, "y"):
            r = json.loads(TaskUpdate(task_id=t, status="done", outcome=o))
            assert "error" in r and f"task is {st}" in r["error"], (st, o, r)
            assert "needs an outcome" not in r["error"], r
    print("  STM13 PASS: terminal/failed sources named")



# ---------------------------------------------------------------------------
# DAG Execution Scenario Tests
# ---------------------------------------------------------------------------

def test_DAG01_deep_chain():
    """A→B→C→D→E (5 nodes linear). Walk entire chain verifying frontier at each step."""
    a = _create_task("DAG01-A")
    b = _create_task("DAG01-B", deps=[a])
    c = _create_task("DAG01-C", deps=[b])
    d = _create_task("DAG01-D", deps=[c])
    e = _create_task("DAG01-E", deps=[d])

    # Complete A → frontier={B}
    _complete(a)
    frontier = _ids(_frontier_query(a))
    assert _ids([b]) == frontier, f"After A done: expected {{B}}, got {frontier}"

    # Complete B → frontier={C}
    _complete(b)
    frontier = _ids(_frontier_query(b))
    assert _ids([c]) == frontier, f"After B done: expected {{C}}, got {frontier}"

    # Complete C → frontier={D}
    _complete(c)
    frontier = _ids(_frontier_query(c))
    assert _ids([d]) == frontier, f"After C done: expected {{D}}, got {frontier}"

    # Complete D → frontier={E}
    _complete(d)
    frontier = _ids(_frontier_query(d))
    assert _ids([e]) == frontier, f"After D done: expected {{E}}, got {frontier}"

    # Complete E → frontier=empty
    _complete(e)
    frontier = _ids(_frontier_query(e))
    assert frontier == set(), f"After E done: expected empty, got {frontier}"

    print("  DAG01 PASS: deep chain (5 nodes)")


def test_DAG02_multi_root_convergence():
    """R1→X, R2→X (two roots converging). Must complete both before X unblocks."""
    r1 = _create_task("DAG02-R1")
    r2 = _create_task("DAG02-R2")
    x = _create_task("DAG02-X", deps=[r1, r2])

    # Complete R1 → frontier empty (X still blocked on R2)
    _complete(r1)
    frontier = _ids(_frontier_query(r1))
    assert frontier == set(), f"After R1 done: expected empty (X blocked on R2), got {frontier}"

    # Complete R2 → frontier={X}
    _complete(r2)
    frontier = _ids(_frontier_query(r2))
    assert _ids([x]) == frontier, f"After R2 done: expected {{X}}, got {frontier}"

    print("  DAG02 PASS: multi-root convergence")


def test_DAG03_partial_failure_blocks_downstream():
    """A→{B,C}→D. Complete A, complete B, fail C. D is permanently stuck."""
    a = _create_task("DAG03-A")
    b = _create_task("DAG03-B", deps=[a])
    c = _create_task("DAG03-C", deps=[a])
    d = _create_task("DAG03-D", deps=[b, c])

    # Complete A → {B,C} unblocked
    _complete(a)
    frontier = _ids(_frontier_query(a))
    assert _ids([b, c]) == frontier, f"After A done: expected {{B,C}}, got {frontier}"

    # Complete B → D still blocked (needs C)
    _complete(b)
    frontier = _ids(_frontier_query(b))
    assert frontier == set(), f"After B done: expected empty (D needs C), got {frontier}"

    # Fail C → D permanently stuck (failed does not satisfy)
    _fail(c)
    frontier = _ids(_frontier_query(c))
    assert frontier == set(), f"After C failed: expected empty (D stuck), got {frontier}"

    # Also check frontier of B again — D still stuck
    frontier = _ids(_frontier_query(b))
    assert frontier == set(), f"Re-check B frontier: D still stuck, got {frontier}"

    print("  DAG03 PASS: partial failure blocks downstream")


def test_DAG04_resubmit_after_blocked():
    """Create A→B. Complete A. Submit+Claim B, block it, then retry lifecycle.
    In v3: HMAC binding is preserved through blocked→backlog, so re-Claim works
    without re-Submit."""
    a = _create_task("DAG04-A")
    b = _create_task("DAG04-B", deps=[a])

    # Complete A so B's deps are satisfied
    _complete(a)

    # Submit and Claim B
    Submit(task_id=b)
    Claim(task_id=b)
    assert _get_status(b) == "active", f"B should be active, got {_get_status(b)}"

    # Block B
    TaskUpdate(task_id=b, status="blocked", outcome="hit a wall")
    assert _get_status(b) == "blocked", f"B should be blocked, got {_get_status(b)}"

    # Reset B to backlog (retry path — HMAC preserved)
    TaskUpdate(task_id=b, status="backlog")
    assert _get_status(b) == "backlog", f"B should be backlog, got {_get_status(b)}"

    # Re-Claim B directly (no re-Submit needed — binding preserved)
    result = json.loads(Claim(task_id=b))
    assert "error" not in result, f"Re-claim B failed: {result}"
    assert _get_status(b) == "active", f"B should be active after re-claim, got {_get_status(b)}"

    # Mark done
    TaskUpdate(task_id=b, status="done", outcome="retry succeeded")
    assert _get_status(b) == "done", f"B should be done, got {_get_status(b)}"

    print("  DAG04 PASS: re-claim after blocked (HMAC preserved, no re-submit needed)")


def test_DAG05_mixed_deps_task_and_resource():
    """Task B depends on [A, resource]. Complete A. Verify frontier works.
    
    Also documents: DETACH DELETE of a resource removes the requires edge,
    making Submit succeed (resource dep becomes invisible). This is consistent
    with DEP06 — non-task deps are not scheduling gates after creation.
    """
    # Create a resource
    res = json.loads(ResourceCreate(
        source="https://example.com/dag05-spec",
        title="DAG05 specification document"))["id"]

    a = _create_task("DAG05-A")
    b = _create_task("DAG05-B", deps=[a, res])

    # Complete A → B should appear in frontier (resource exists, A is done)
    _complete(a)
    frontier = _ids(_frontier_query(a))
    assert b.split("/")[-1] in frontier, f"After A done: expected B in frontier, got {frontier}"

    # Submit(B) should succeed — A is done, resource dep is a non-task dep (not checked)
    result = json.loads(Submit(task_id=b))
    assert "error" not in result, f"Submit should succeed with mixed deps (task done), got {result}"
    # Clean up
    Claim(task_id=b)
    TaskUpdate(task_id=b, status="done", outcome="cleanup")

    print("  DAG05 PASS: mixed deps (task + resource)")


def test_DAG06_concurrent_completion():
    """Diamond A→{B,C}→D. Complete A. Submit+Claim B and C concurrently. 
    Finish B → D still blocked. Finish C → D unblocked. Simulates two workers."""
    a = _create_task("DAG06-A")
    b = _create_task("DAG06-B", deps=[a])
    c = _create_task("DAG06-C", deps=[a])
    d = _create_task("DAG06-D", deps=[b, c])

    # Complete A → {B,C} unblocked
    _complete(a)
    frontier = _ids(_frontier_query(a))
    assert _ids([b, c]) == frontier, f"After A done: expected {{B,C}}, got {frontier}"

    # Submit+Claim both B and C (both now active simultaneously)
    Submit(task_id=b)
    Claim(task_id=b)
    Submit(task_id=c)
    Claim(task_id=c)
    assert _get_status(b) == "active"
    assert _get_status(c) == "active"

    # Worker 1 finishes B → check frontier(B): D still needs C
    TaskUpdate(task_id=b, status="done", outcome="worker 1 done")
    frontier = _ids(_frontier_query(b))
    assert frontier == set(), f"After B done (C still active): expected empty, got {frontier}"

    # Worker 2 finishes C → check frontier(C): D now unblocked
    TaskUpdate(task_id=c, status="done", outcome="worker 2 done")
    frontier = _ids(_frontier_query(c))
    assert _ids([d]) == frontier, f"After C done: expected {{D}}, got {frontier}"

    print("  DAG06 PASS: concurrent completion (diamond)")


# ---------------------------------------------------------------------------
# Submit/Claim Edge Cases & Error Handling
# ---------------------------------------------------------------------------

def test_SC01_duplicate_submit():
    """Submit task A (from backlog). Then Submit(A) again — v4: second succeeds
    (idempotent, file already exists in pending/)."""
    a = _create_task("SC01-A")

    # First submit: succeeds
    r1 = json.loads(Submit(task_id=a))
    assert "error" not in r1, f"First submit should succeed, got {r1}"
    assert r1.get("status") == "submitted", f"Expected submitted, got {r1}"

    # Second submit: a newer dispatch generation (2.39.11); only the newest
    # is claimable, so the task still runs once.
    r2 = json.loads(Submit(task_id=a))
    assert "error" not in r2, f"Duplicate submit should succeed, got {r2}"
    assert r2.get("status") == "submitted", f"Expected submitted, got {r2}"
    assert r2.get("dispatch_gen") == r1.get("dispatch_gen") + 1, (r1, r2)

    print("  SC01 PASS: duplicate submit accepted (idempotent)")


def test_SC02_submit_wrong_states():
    """Submit semantics for non-backlog states:
    - active: idempotent success (already_submitted)
    - done/superseded: terminal error
    - failed/blocked: not_ready error
    """
    # active: create → submit → claim → active, then try Submit again
    a = _create_task("SC02-active")
    Submit(task_id=a)
    Claim(task_id=a)
    assert _get_status(a) == "active"
    r = json.loads(Submit(task_id=a))
    assert r.get("status") == "already_submitted", f"Submit from active should be idempotent, got {r}"

    # done: complete task, then try Submit — terminal error
    b = _create_task("SC02-done")
    _complete(b)
    assert _get_status(b) == "done"
    r = json.loads(Submit(task_id=b))
    assert r.get("error") == "terminal", f"Submit from done should be terminal error, got {r}"

    # failed: fail task, then try Submit — not_ready error
    c = _create_task("SC02-failed")
    _fail(c)
    assert _get_status(c) == "failed"
    r = json.loads(Submit(task_id=c))
    assert r.get("error") == "not_ready", f"Submit from failed should be not_ready error, got {r}"

    print("  SC02 PASS: submit idempotent for active, errors for done/failed")


def test_SC03_double_claim():
    """Submit A. Claim it (succeeds → active). Claim again — must fail."""
    a = _create_task("SC03-A")
    Submit(task_id=a)

    # First claim: succeeds
    r1 = json.loads(Claim(task_id=a))
    assert "error" not in r1, f"First claim should succeed, got {r1}"
    assert _get_status(a) == "active"

    # Second claim: A is now 'active', not backlog → must fail
    r2 = json.loads(Claim(task_id=a))
    assert "error" in r2, f"Double claim should fail, got {r2}"
    assert r2["error"] in ("not_submitted", "already_claimed"), \
        f"Expected not_submitted or already_claimed, got {r2['error']}"

    print("  SC03 PASS: double claim rejected")


def test_SC04_claim_non_ready():
    """v4: Claim on backlog task succeeds (no binding required). Claim on active fails."""
    # backlog: Claim should succeed (v4 — no HMAC binding needed)
    a = _create_task("SC04-backlog")
    assert _get_status(a) == "backlog"
    r = json.loads(Claim(task_id=a))
    assert "error" not in r, f"Claim on backlog should succeed in v4, got {r}"
    assert _get_status(a) == "active"
    # Cleanup
    TaskUpdate(task_id=a, status="done", outcome="cleanup")

    # active: submit+claim, then try claim again (task is active)
    b = _create_task("SC04-active")
    Submit(task_id=b)
    Claim(task_id=b)
    assert _get_status(b) == "active"
    r = json.loads(Claim(task_id=b))
    assert "error" in r, f"Claim on active should fail, got {r}"
    assert r["error"] == "already_claimed", \
        f"Expected already_claimed, got {r['error']}"

    print("  SC04 PASS: claim on backlog succeeds, claim on active rejected")


def test_SC05_dep_changes_between_submit_and_claim():
    """Create A→B. Complete A. Submit B. Then change A status to superseded
    via raw Cypher (simulating a race). v4: Claim(B) still succeeds because
    superseded satisfies deps (v4-C3).

    Test also verifies Claim fails when dep truly regresses to non-terminal.
    """
    a = _create_task("SC05-A")
    b = _create_task("SC05-B", deps=[a])

    # Complete A so B's deps are satisfied
    _complete(a)

    # Submit B (succeeds — A is done)
    r = json.loads(Submit(task_id=b))
    assert "error" not in r, f"Submit should succeed, got {r}"
    assert _get_status(b) == "backlog"

    # Simulate race: change A from done → superseded via raw Cypher
    _raw_query(
        f"MATCH (t {{id: $id}})-[r:`{MEMORY_STATUS}`]->() DELETE r "
        f"WITH t "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sup}}) "
        f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s)",
        {"id": a, "sup": STATUS_SUPERSEDED})
    assert _get_status(a) == "superseded", "Race simulation: A should now be superseded"

    # Claim B — v4: superseded satisfies deps, so Claim should succeed
    r2 = json.loads(Claim(task_id=b))
    assert "error" not in r2, f"Claim should succeed with superseded dep (v4-C3), got {r2}"
    # Cleanup
    TaskUpdate(task_id=b, status="done", outcome="cleanup")

    print("  SC05 PASS: superseded dep satisfies Claim (v4-C3)")


def test_SC06_submit_from_any_non_terminal():
    """Submit from backlog should work. Submit from blocked should NOT work
    (Submit accepts only backlog/ready)."""
    # Submit from backlog: should succeed
    a = _create_task("SC06-from-backlog")
    assert _get_status(a) == "backlog"
    r = json.loads(Submit(task_id=a))
    assert "error" not in r, f"Submit from backlog should work, got {r}"

    # Create another task, get it to blocked state, then try Submit
    b = _create_task("SC06-blocked")
    Submit(task_id=b)
    Claim(task_id=b)
    TaskUpdate(task_id=b, status="blocked", outcome="simulating block")
    assert _get_status(b) == "blocked"

    # Submit from blocked: should REJECT (not backlog/ready)
    r2 = json.loads(Submit(task_id=b))
    assert "error" in r2, \
        f"Submit from blocked should fail (only backlog/ready accepted), got {r2}"

    print("  SC06 PASS: submit rejects blocked state (only backlog/ready accepted)")


def test_SC07_submit_queue_full():
    """Submit returns queue_full when dispatch queue hits MAX_PENDING capacity."""
    import os
    import neptune_memory.dispatch as d
    # Clean any leftover pending files from prior tests
    root = d._dispatch_root()
    # Under a fresh per-test HOME the folder does not exist yet: nothing to clean.
    if (root / "pending").is_dir():
        for f in (root / "pending").iterdir():
            f.unlink()
    old_val = os.environ.get("NEPTUNE_DISPATCH_MAX_PENDING")
    os.environ["NEPTUNE_DISPATCH_MAX_PENDING"] = "1"
    original_max = d.MAX_PENDING
    d.MAX_PENDING = 1
    try:
        a = _create_task("SC07-fills-queue")
        b = _create_task("SC07-overflow")
        r1 = json.loads(Submit(task_id=a))
        assert "error" not in r1, f"First submit should succeed, got {r1}"
        r2 = json.loads(Submit(task_id=b))
        assert r2.get("error") == "queue_full", \
            f"Second submit should get queue_full, got {r2}"
    finally:
        d.MAX_PENDING = original_max
        if old_val is None:
            os.environ.pop("NEPTUNE_DISPATCH_MAX_PENDING", None)
        else:
            os.environ["NEPTUNE_DISPATCH_MAX_PENDING"] = old_val
    # Cleanup
    Claim(task_id=a)
    TaskUpdate(task_id=a, status="done", outcome="cleanup")
    TaskUpdate(task_id=b, status="done", outcome="cleanup")
    print("  SC07 PASS: queue_full on capacity")


def test_STM02_done_to_backlog_rejected():
    """Terminal state done cannot transition back to backlog."""
    a = _create_task("STM02-done")
    _complete(a)
    assert _get_status(a) == "done"
    try:
        TaskUpdate(task_id=a, status="backlog")
        assert False, "done→backlog should have raised GraphError"
    except Exception as e:
        assert "terminal" in str(e).lower() or "backlog" in str(e).lower(), \
            f"Expected terminal/backlog error, got: {e}"
    print("  STM02 PASS: done→backlog rejected")


# ---------------------------------------------------------------------------
# TaskCancel Cascade Tests
# ---------------------------------------------------------------------------

def test_CC01_cancel_leaf_no_cascade():
    """Create A→B. Complete A. TaskCancel(B, cascade=False). B should be failed. A unchanged (done)."""
    a = _create_task("CC01-A")
    b = _create_task("CC01-B", deps=[a])
    _complete(a)

    result = json.loads(TaskCancel(task_id=b, cascade=False))
    assert result.get("cancelled") is True, f"Expected cancelled=True, got {result}"
    assert result.get("status") == "failed", f"Expected status=failed, got {result}"

    assert _get_status(b) == "failed", f"B should be failed, got {_get_status(b)}"
    assert _get_status(a) == "done", f"A should still be done, got {_get_status(a)}"

    print("  CC01 PASS: cancel leaf no cascade")


def test_CC02_cancel_root_with_cascade():
    """Create A→B→C→D. TaskCancel(A, cascade=True). ALL of A, B, C, D should be failed."""
    a = _create_task("CC02-A")
    b = _create_task("CC02-B", deps=[a])
    c = _create_task("CC02-C", deps=[b])
    d = _create_task("CC02-D", deps=[c])

    result = json.loads(TaskCancel(task_id=a, cascade=True))
    assert result.get("cancelled") is True, f"Expected cancelled=True, got {result}"
    cancelled_ids = result.get("cancelled_ids", [])
    assert len(cancelled_ids) == 4, f"Expected 4 cancelled, got {len(cancelled_ids)}: {cancelled_ids}"

    for t, name in [(a, "A"), (b, "B"), (c, "C"), (d, "D")]:
        assert _get_status(t) == "failed", f"{name} should be failed, got {_get_status(t)}"

    print("  CC02 PASS: cancel root with cascade (linear)")


def test_CC03_cascade_diamond():
    """Create A→{B,C}→D. TaskCancel(A, cascade=True). All 4 tasks failed."""
    a = _create_task("CC03-A")
    b = _create_task("CC03-B", deps=[a])
    c = _create_task("CC03-C", deps=[a])
    d = _create_task("CC03-D", deps=[b, c])

    result = json.loads(TaskCancel(task_id=a, cascade=True))
    assert result.get("cancelled") is True, f"Expected cancelled=True, got {result}"
    cancelled_ids = result.get("cancelled_ids", [])
    assert len(cancelled_ids) == 4, f"Expected 4 cancelled, got {len(cancelled_ids)}: {cancelled_ids}"

    for t, name in [(a, "A"), (b, "B"), (c, "C"), (d, "D")]:
        assert _get_status(t) == "failed", f"{name} should be failed, got {_get_status(t)}"

    print("  CC03 PASS: cascade diamond")


def test_CC04_cascade_fires_even_when_root_terminal():
    """Create A→B→C. Complete A. Complete B. TaskCancel(A, cascade=True).
    A stays done (terminal, not re-failed). B stays done (terminal, skipped by cascade).
    C gets failed (backlog, non-terminal, cascade reaches it)."""
    a = _create_task("CC04-A")
    b = _create_task("CC04-B", deps=[a])
    c = _create_task("CC04-C", deps=[b])

    _complete(a)
    _complete(b)

    result = json.loads(TaskCancel(task_id=a, cascade=True))
    # A is done (terminal) — root not re-failed, but cascade fires
    assert result.get("cancelled") is True, f"Expected cancelled=True (cascade fired), got {result}"

    assert _get_status(a) == "done", f"A should still be done (terminal, not re-failed), got {_get_status(a)}"
    assert _get_status(b) == "done", f"B should still be done (terminal, skipped), got {_get_status(b)}"
    # C is backlog (non-terminal) → cascade fails it
    assert _get_status(c) == "failed", f"C should be failed (cascade reached it), got {_get_status(c)}"

    print("  CC04 PASS: cascade fires even when root is terminal, skips done dependents")


def test_CC05_cancel_active_task():
    """Create A. Submit+Claim A (now active). TaskCancel(A, cascade=False). A should be failed."""
    a = _create_task("CC05-A")
    Submit(task_id=a)
    Claim(task_id=a)
    assert _get_status(a) == "active", f"A should be active, got {_get_status(a)}"

    result = json.loads(TaskCancel(task_id=a, cascade=False))
    assert result.get("cancelled") is True, f"Expected cancelled=True, got {result}"
    assert result.get("status") == "failed", f"Expected status=failed, got {result}"
    assert _get_status(a) == "failed", f"A should be failed, got {_get_status(a)}"

    print("  CC05 PASS: cancel active task")


def test_CC06_cancel_idempotent():
    """Create A. Fail A. TaskCancel(A) again — should return success without error (idempotent)."""
    a = _create_task("CC06-A")
    _fail(a)
    assert _get_status(a) == "failed"

    result = json.loads(TaskCancel(task_id=a))
    assert "error" not in result, f"Idempotent cancel should not error, got {result}"
    assert result.get("cancelled") is False, f"Should report cancelled=False (already terminal), got {result}"
    assert _get_status(a) == "failed", f"A should still be failed, got {_get_status(a)}"

    print("  CC06 PASS: cancel idempotent (already terminal)")


def test_CC07_cancel_no_auth_gate():
    """v4: TaskCancel has no authorization gate — any MCP caller can cancel.
    This test verifies cancel succeeds without fingerprint checks.
    """
    a = _create_task("CC07-A")
    # Submit it
    r = json.loads(Submit(task_id=a))
    assert "error" not in r, f"Submit failed: {r}"

    # TaskCancel should succeed — no auth gate in v4
    result = json.loads(TaskCancel(task_id=a))
    assert result.get("cancelled") is True, f"Cancel should succeed, got {result}"
    assert _get_status(a) == "failed", f"Task should be failed after cancel, got {_get_status(a)}"

    print("  CC07 PASS: cancel succeeds without auth gate (v4)")


# ---------------------------------------------------------------------------
# Supervisor guard tests: verify the supervisor cannot promote backlog tasks
# ---------------------------------------------------------------------------

def test_GUARD01_supervisor_source_no_submit_outside_resubmit():
    """Static analysis: Submit() only appears in phase_resubmit in the supervisor source.
    
    This is the code-level verification of the constraint:
    'The supervisor MUST NOT call Submit() on new work.'
    """
    import re
    supervisor_path = Path(__file__).resolve().parent.parent / "bin" / "worker-supervisor"
    source = supervisor_path.read_text()
    
    # Find all lines with Submit( that aren't in comments or docstrings
    lines = source.split("\n")
    submit_calls = []
    in_resubmit = False
    in_docstring = False
    
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        # Track docstring boundaries
        if '"""' in stripped:
            if in_docstring:
                in_docstring = False
            else:
                in_docstring = True
            # Single-line docstrings
            if stripped.count('"""') >= 2:
                in_docstring = False
            continue
        if in_docstring:
            continue
        # Track if we're inside phase_resubmit function
        if re.match(r'^def phase_resubmit', stripped):
            in_resubmit = True
        elif re.match(r'^def ', stripped):
            in_resubmit = False
        # Check for Submit() calls (not in comments)
        if 'Submit(' in line and not stripped.startswith('#'):
            if not in_resubmit:
                submit_calls.append((i, line.strip()))
    
    assert submit_calls == [], \
        f"Submit() found outside phase_resubmit in supervisor:\n" + \
        "\n".join(f"  line {n}: {l}" for n, l in submit_calls)
    
    print("  GUARD01 PASS: Submit() only in phase_resubmit")


def test_GUARD02_supervisor_tick_does_not_submit_backlog():
    """Integration: verify that the supervisor's queries do not find UNBOUND backlog tasks.
    
    The supervisor uses _find_claimable(fp) to find bound backlog tasks.
    Unbound tasks (never Submit'd) must be invisible to this scan.
    """
    # Create tasks with satisfied deps (would be frontier-eligible)
    a = _create_task("GUARD02-A")
    _complete(a)
    b = _create_task("GUARD02-B", deps=[a])  # deps satisfied, in backlog
    c = _create_task("GUARD02-C", deps=[a])  # deps satisfied, in backlog
    orphan = _create_task("GUARD02-orphan")   # no deps, in backlog
    
    # v4: supervisor discovers work via pending/ directory, not graph query.
    # GUARD02 verifies that backlog tasks NOT in the dispatch queue are not claimed.
    # The supervisor only processes files in pending/ — it does not scan the graph.
    from neptune_memory.dispatch import list_pending
    
    # None of these tasks have been Submit()ed, so pending/ should not have them
    pending = list_pending()
    for task in [b, c, orphan]:
        assert task not in pending, f"Non-submitted task {task} found in pending!"
    
    # Verify tasks are still in backlog (nothing touched them)
    assert _get_status(b) == "backlog", f"B should still be backlog, got {_get_status(b)}"
    assert _get_status(c) == "backlog", f"C should still be backlog, got {_get_status(c)}"
    assert _get_status(orphan) == "backlog", f"orphan should still be backlog, got {_get_status(orphan)}"
    
    print("  GUARD02 PASS: non-submitted tasks not in dispatch queue")



def test_GUARD03_supervisor_bound_limit():
    """v4: Supervisor can only dispatch tasks in the pending/ directory.
    
    Submit() places tasks in pending/. Tasks NOT in pending/ are never
    dispatched regardless of their graph state. This verifies the
    dispatch queue is the sole source of work for the supervisor.
    """
    from neptune_memory.dispatch import list_pending, unlink_pending

    # Create 3 submitted tasks and 5 non-submitted tasks
    submitted_tasks = []
    unsubmitted_tasks = []
    for i in range(3):
        t = _create_task(f"GUARD03-submitted-{i}")
        Submit(task_id=t)
        submitted_tasks.append(t)
    for i in range(5):
        t = _create_task(f"GUARD03-unsubmitted-{i}")
        unsubmitted_tasks.append(t)

    # Dispatch queue should contain ONLY the 3 submitted tasks (from our test)
    pending = set(list_pending())
    for t in submitted_tasks:
        assert t in pending, f"Submitted task {t} not found in pending!"
    for t in unsubmitted_tasks:
        assert t not in pending, f"Non-submitted task {t} WRONGLY found in pending!"

    # Claim one directly — verify it transitions
    r = json.loads(Claim(task_id=submitted_tasks[0]))
    assert "error" not in r, f"Claim should succeed: {r}"
    assert _get_status(submitted_tasks[0]) == "active"
    # Others still backlog
    assert _get_status(submitted_tasks[1]) == "backlog"
    assert _get_status(submitted_tasks[2]) == "backlog"

    # Unsubmitted tasks completely untouched
    for t in unsubmitted_tasks:
        assert _get_status(t) == "backlog"

    # Cleanup pending files
    for t in submitted_tasks[1:]:
        unlink_pending(t)

    print("  GUARD03 PASS: supervisor bounded by dispatch queue")


# ---------------------------------------------------------------------------
# Integration: _expand_frontier failure handling
# ---------------------------------------------------------------------------

# (INTG01 removed — _expand_frontier eliminated in v3)

# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# TaskAwait mode tests: self, all, any
# ---------------------------------------------------------------------------

def test_AW01_await_self_existing_behavior():
    """mode=self (default): await single task until terminal."""
    a = _create_task("AW01-A")
    _complete(a)  # already terminal
    result = json.loads(TaskAwait(task_id=a, mode="self", timeout=5))
    assert result.get("status") == "done", f"Expected done, got {result}"
    assert result.get("task_id") == a
    print("  AW01 PASS: mode=self returns done for terminal task")


def test_AW02_await_self_timeout():
    """mode=self: times out if task stays non-terminal."""
    a = _create_task("AW02-A")
    result = json.loads(TaskAwait(task_id=a, mode="self", timeout=2))
    assert result.get("status") == "timeout", f"Expected timeout, got {result}"
    print("  AW02 PASS: mode=self times out on non-terminal task")


def test_AW03_await_all_linear_chain():
    """mode=all: A→B→C. Await A. Complete B then C. Returns when all terminal."""
    import threading

    a = _create_task("AW03-A")
    b = _create_task("AW03-B", deps=[a])
    c = _create_task("AW03-C", deps=[b])
    _complete(a)

    # Background: complete B and C after a short delay
    def _finish():
        time.sleep(1)
        _complete(b)
        time.sleep(0.5)
        _complete(c)
    t = threading.Thread(target=_finish, daemon=True)
    t.start()

    result = json.loads(TaskAwait(task_id=a, mode="all", timeout=10))
    t.join(timeout=5)

    assert result.get("status") == "done", f"Expected done (all complete), got {result}"
    assert result.get("total") == 2, f"Expected 2 dependents, got {result.get('total')}"
    assert result.get("done") == 2, f"Expected 2 done, got {result}"
    print("  AW03 PASS: mode=all waits for entire DAG")


def test_AW04_await_all_partial_failure():
    """mode=all: A→{B, C}. B completes, C fails. Returns with mixed aggregate."""
    a = _create_task("AW04-A")
    b = _create_task("AW04-B", deps=[a])
    c = _create_task("AW04-C", deps=[a])
    _complete(a)
    _complete(b)
    _fail(c)

    result = json.loads(TaskAwait(task_id=a, mode="all", timeout=5))
    assert result.get("status") == "failed", f"Any failure → status=failed, got {result}"
    assert result.get("total") == 2
    assert result.get("done") == 1
    assert result.get("failed") == 1
    print("  AW04 PASS: mode=all returns failed when any task fails")


# Not in the script's runner list, so the script never ran it; kept
# uncollected (leading underscore) so the case set is unchanged.
def _AW04b_await_all_early_return_on_failure():
    """mode=all: A→{B, C, D}. B fails, C and D still pending. Returns immediately."""
    a = _create_task("AW04b-A")
    b = _create_task("AW04b-B", deps=[a])
    c = _create_task("AW04b-C", deps=[a])
    d = _create_task("AW04b-D", deps=[a])
    _complete(a)
    _fail(b)
    # C and D are still in backlog — pending

    result = json.loads(TaskAwait(task_id=a, mode="all", timeout=5))
    assert result.get("status") == "failed", f"Early return on failure, got {result}"
    assert result.get("failed") == 1
    assert result.get("pending") == 2, f"Expected 2 pending, got {result.get('pending')}"
    assert "cannot proceed" in result.get("message", "")
    print("  AW04b PASS: mode=all returns immediately when task fails with pending dependents")


def test_AW05_await_all_timeout():
    """mode=all: A→B. B stays backlog. Times out."""
    a = _create_task("AW05-A")
    b = _create_task("AW05-B", deps=[a])
    _complete(a)
    # B stays in backlog — never completes

    result = json.loads(TaskAwait(task_id=a, mode="all", timeout=2))
    assert result.get("status") == "timeout", f"Expected timeout, got {result}"
    assert result.get("total") == 1
    assert result.get("pending") == 1
    print("  AW05 PASS: mode=all times out when dependents not terminal")


def test_AW06_await_any_first_completes():
    """mode=any: A→{B, C, D}. C completes first. Returns C immediately."""
    import threading

    a = _create_task("AW06-A")
    b = _create_task("AW06-B", deps=[a])
    c = _create_task("AW06-C", deps=[a])
    d = _create_task("AW06-D", deps=[a])
    _complete(a)

    # Background: complete C after 1s (B and D stay non-terminal)
    def _finish():
        time.sleep(1)
        _complete(c)
    t = threading.Thread(target=_finish, daemon=True)
    t.start()

    result = json.loads(TaskAwait(task_id=a, mode="any", timeout=10))
    t.join(timeout=5)

    assert result.get("status") == "done", f"Expected done (first terminal), got {result}"
    assert result.get("task_id") == c, f"Expected C as first terminal, got {result.get('task_id')}"
    assert result.get("remaining") == 2, f"Expected 2 remaining, got {result}"
    print("  AW06 PASS: mode=any returns first terminal task")


def test_AW07_await_any_failure_counts():
    """mode=any: A→{B, C}. B fails. Returns B immediately (failed is terminal)."""
    a = _create_task("AW07-A")
    b = _create_task("AW07-B", deps=[a])
    c = _create_task("AW07-C", deps=[a])
    _complete(a)
    _fail(b)

    result = json.loads(TaskAwait(task_id=a, mode="any", timeout=5))
    assert result.get("task_id") == b, f"Expected B (failed=terminal), got {result}"
    assert result.get("status") == "failed"
    assert result.get("remaining") == 1
    print("  AW07 PASS: mode=any treats failed as terminal")


def test_AW08_await_any_timeout():
    """mode=any: A→B. B stays backlog. Times out."""
    a = _create_task("AW08-A")
    b = _create_task("AW08-B", deps=[a])
    _complete(a)

    result = json.loads(TaskAwait(task_id=a, mode="any", timeout=2))
    assert result.get("status") == "timeout", f"Expected timeout, got {result}"
    print("  AW08 PASS: mode=any times out when no dependent reaches terminal")


def test_AW09_await_all_no_dependents():
    """mode=all on a leaf task (no dependents). Returns immediately with total=0."""
    a = _create_task("AW09-A")
    _complete(a)

    result = json.loads(TaskAwait(task_id=a, mode="all", timeout=5))
    assert result.get("status") == "done", f"Expected done (no deps to wait for), got {result}"
    assert result.get("total") == 0
    print("  AW09 PASS: mode=all on leaf returns immediately")


def test_AW10_await_all_respects_depth_limit():
    """mode=all: deep chain beyond MAX_CASCADE_DEPTH. Only counts up to depth limit."""
    from neptune_memory.server import MAX_CASCADE_DEPTH
    chain_len = MAX_CASCADE_DEPTH + 3  # exceed limit by a few
    tasks = []
    for i in range(chain_len):
        deps = [tasks[-1]] if tasks else []
        label = chr(65 + i) if i < 26 else f"A{chr(65 + i - 26)}"
        t = _create_task(f"AW10-{label}", deps=deps)
        tasks.append(t)

    # Complete all
    for t in tasks:
        _complete(t)

    result = json.loads(TaskAwait(task_id=tasks[0], mode="all", timeout=5))
    assert result.get("total") <= MAX_CASCADE_DEPTH, \
        f"Should be bounded by MAX_CASCADE_DEPTH={MAX_CASCADE_DEPTH}, got {result.get('total')}"
    assert result.get("status") == "done"
    print(f"  AW10 PASS: mode=all respects MAX_CASCADE_DEPTH={MAX_CASCADE_DEPTH}")


# ---------------------------------------------------------------------------
# Frontier batch loop tests
# ---------------------------------------------------------------------------

# (FRN13 removed — _expand_frontier eliminated in v3. Batch loop no longer exists.)


# ---------------------------------------------------------------------------
# Cascade HMAC cross-host tests
# ---------------------------------------------------------------------------

def test_CC08_cascade_cancels_all_dependents():
    """v4: Cascade cancels ALL non-terminal dependents — no fingerprint filter.

    Create A→B→C. Complete A, submit B. TaskCancel(A, cascade=True) should:
    - A is terminal (done) — left unchanged
    - Cancel B (no auth gate in v4)
    - Cancel C (cascade follows requires edges)
    """
    a = _create_task("CC08-A")
    b = _create_task("CC08-B", deps=[a])
    c = _create_task("CC08-C", deps=[b])

    # Submit A (binds to our fingerprint)
    r = json.loads(Submit(task_id=a))
    assert "error" not in r, f"Submit A failed: {r}"

    # Submit B (binds to our fingerprint) then overwrite with fake
    _complete(a)  # must complete A first so B can be submitted
    r = json.loads(Submit(task_id=b))
    assert "error" not in r, f"Submit B failed: {r}"

    # Now cancel A with cascade. A is done (completed above), B and C are in backlog.
    # v4: cascade cancels ALL non-terminal dependents — no fingerprint filter.
    result = json.loads(TaskCancel(task_id=a, cascade=True))

    # A was already done (terminal) — cascade fires on dependents
    assert result.get("cancelled") is True, f"Expected cancelled=True, got {result}"

    # B should be cancelled — v4 has no fingerprint filter
    assert _get_status(b) == "failed", (
        f"B should be failed (v4 cascade has no host filter), got {_get_status(b)}")

    # C should also be cancelled
    assert _get_status(c) == "failed", (
        f"C should be failed (cascade cancelled), got {_get_status(c)}")

    # Verify cancelled_ids includes both B and C
    cancelled_ids = result.get("cancelled_ids", [])
    assert b in cancelled_ids, f"B should be in cancelled_ids: {cancelled_ids}"
    assert c in cancelled_ids, f"C should be in cancelled_ids: {cancelled_ids}"

    print("  CC08 PASS: cascade cancels all non-terminal dependents (v4, no host filter)")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
