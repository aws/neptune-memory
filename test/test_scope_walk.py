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
    python3 -m pytest test/test_scope_walk.py

Each check() of the former script is one pytest case, in the script's order:
the setup checks, then T1-T12, T13-T17c, T22-T26 and T18-T21. A group's
cases share its one tool call (made by the group's first case to run, as
the script made it once) and the setup's ids, in module globals. Collecting
needs no graph; the module fixture fails every case (never skips) when the
target is not a local test graph.
"""
import json, os, sys, time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

#: neptune_memory.server, bound by graph_env.
S = None
#: The ids setup() returned in the script.
I = {}
#: Each group's one tool call, and its cached result.
_CALLS = {}
_R = {}


def call_tool(func, **kwargs):
    """Call MCP tool function, parse JSON response."""
    result = func(**kwargs)
    return json.loads(result)


def _r(key):
    if key not in _R:
        _R[key] = _CALLS[key]()
    return _R[key]


# Use a unique prefix so keyword search finds our test entities
_PREFIX = f"sw{int(time.time()) % 100000}"

WORKSPACE_NAME = f"sw-test-workspace-{int(time.time())}"
PROJECT_NAME = f"sw-test-project-{int(time.time())}"
FEATURE_NAME = f"sw-test-feature-{int(time.time())}"
COMPONENT_NAME = f"sw-test-component-{int(time.time())}"


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target is a local test graph and import the server.

    os.environ, sys.path and graph.py's module caches are restored
    afterwards: another file may share the pytest process.
    """
    global S
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_scope_walk.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    import neptune_memory.server as server
    S = server
    try:
        yield
    finally:
        S = None
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        for k, v in saved_caches.items():
            setattr(_g, k, v)


# ---------------------------------------------------------------------------
# Setup (the script's setup(): each step, then its check)
# ---------------------------------------------------------------------------

def test_setup_workspace_created():
    I["ws_id"] = call_tool(S.ScopeCreate, name=WORKSPACE_NAME, kind="workspace")["id"]
    assert I["ws_id"] is not None


def test_setup_project_created():
    I["proj_id"] = call_tool(S.ScopeCreate, name=PROJECT_NAME, kind="project")["id"]
    assert I["proj_id"] is not None


def test_setup_feature_created():
    I["feat_id"] = call_tool(S.ScopeCreate, name=FEATURE_NAME, kind="feature")["id"]
    assert I["feat_id"] is not None


def test_setup_component_created():
    I["comp_id"] = call_tool(S.ScopeCreate, name=COMPONENT_NAME, kind="component")["id"]
    assert I["comp_id"] is not None


def test_setup_hierarchy_linked():
    # Build hierarchy: workspace → project → feature, project → component
    call_tool(S.ScopeAddChild, parent=I["ws_id"], child=I["proj_id"])
    call_tool(S.ScopeAddChild, parent=I["proj_id"], child=I["feat_id"])
    call_tool(S.ScopeAddChild, parent=I["proj_id"], child=I["comp_id"])
    assert True


def test_setup_4_tasks_created():
    # Create tasks at each level
    I["t_ws_id"] = call_tool(S.TaskCreate, title=f"{_PREFIX}-ws-task", scope_id=I["ws_id"])["id"]
    I["t_proj_id"] = call_tool(S.TaskCreate, title=f"{_PREFIX}-proj-task", scope_id=I["proj_id"])["id"]
    I["t_feat_id"] = call_tool(S.TaskCreate, title=f"{_PREFIX}-feat-task", scope_id=I["feat_id"])["id"]
    I["t_comp_id"] = call_tool(S.TaskCreate, title=f"{_PREFIX}-comp-task", scope_id=I["comp_id"])["id"]
    assert all([I["t_ws_id"], I["t_proj_id"], I["t_feat_id"], I["t_comp_id"]])


def test_setup_project_issue_created():
    # Create issue in project (for type filter test)
    I["issue_id"] = call_tool(S.IBISCreateIssue, text=f"{_PREFIX}-issue", scope_id=I["proj_id"])["id"]
    assert I["issue_id"] is not None


def test_setup_4_constraints_created():
    # Create a decision to serve as provenance source for constraints
    _dec = call_tool(S.DecisionRecord, question="Scope walk test?", answer="Yes",
                     human_statement="Decision for scope walk constraint test", scope_id=I["ws_id"])
    _dec_id = _dec["id"]
    # Create constraints at various levels
    for lvl, sid in (("ws", "ws_id"), ("proj", "proj_id"), ("feat", "feat_id"), ("comp", "comp_id")):
        I[f"{lvl}_cn_id"] = call_tool(S.ConstraintAdd, text=f"{_PREFIX}-{lvl}-cn",
                                      source_decision=_dec_id, scope_id=I[sid])["id"]
    assert all([I["ws_cn_id"], I["proj_cn_id"], I["feat_cn_id"], I["comp_cn_id"]])


def test_setup_proj_task_added_to_workspace_for_dedup_test():
    # For T21 (dedup test): add proj-task to workspace scope too
    call_tool(S.ScopeAddMember, scope=I["ws_id"], entity=I["t_proj_id"])
    assert True


# ---------------------------------------------------------------------------
# Group calls that are more than one tool call
# ---------------------------------------------------------------------------

def _timed_both_from_ws():
    start = time.time()
    result = call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["ws_id"],
                       scope_walk="both")
    return result, time.time() - start


def _empty_scope_search():
    empty = call_tool(S.ScopeCreate, name=f"sw-empty-{int(time.time())}", kind="feature")
    return call_tool(S.GraphSearch, query=_PREFIX, types=["task"],
                     scope_id=empty["id"], scope_walk="both")


# ---------------------------------------------------------------------------
# GraphSearch (T1-T12), ConstraintList (T13-T17c), TaskList (T22-T26),
# edge cases (T18-T21)
# ---------------------------------------------------------------------------

_CALLS["t1"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["proj_id"], scope_walk="exact")  # T1: scope_walk='exact' — exact scope only.

def test_t1_proj_task_in():
    """T1: scope_walk='exact' — exact scope only."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t1").get("results", [])}


def test_t1_ws_task_not_in():
    """T1: scope_walk='exact' — exact scope only."""
    assert I["t_ws_id"] not in {r["id"] for r in _r("t1").get("results", [])}


def test_t1_feat_task_not_in():
    """T1: scope_walk='exact' — exact scope only."""
    assert I["t_feat_id"] not in {r["id"] for r in _r("t1").get("results", [])}


def test_t1_comp_task_not_in():
    """T1: scope_walk='exact' — exact scope only."""
    assert I["t_comp_id"] not in {r["id"] for r in _r("t1").get("results", [])}


_CALLS["t2"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["proj_id"])  # T2: omitting scope_walk defaults to 'exact' for GraphSearch.

def test_t2_proj_task_in():
    """T2: omitting scope_walk defaults to 'exact' for GraphSearch."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t2").get("results", [])}


def test_t2_ws_task_not_in():
    """T2: omitting scope_walk defaults to 'exact' for GraphSearch."""
    assert I["t_ws_id"] not in {r["id"] for r in _r("t2").get("results", [])}


def test_t2_feat_task_not_in():
    """T2: omitting scope_walk defaults to 'exact' for GraphSearch."""
    assert I["t_feat_id"] not in {r["id"] for r in _r("t2").get("results", [])}


_CALLS["t3"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["proj_id"], scope_walk="up")  # T3: scope_walk='up' — ancestors.

def test_t3_proj_task_in():
    """T3: scope_walk='up' — ancestors."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t3").get("results", [])}


def test_t3_ws_task_in_ancestor():
    """T3: scope_walk='up' — ancestors."""
    assert I["t_ws_id"] in {r["id"] for r in _r("t3").get("results", [])}


def test_t3_feat_task_not_in():
    """T3: scope_walk='up' — ancestors."""
    assert I["t_feat_id"] not in {r["id"] for r in _r("t3").get("results", [])}


def test_t3_comp_task_not_in():
    """T3: scope_walk='up' — ancestors."""
    assert I["t_comp_id"] not in {r["id"] for r in _r("t3").get("results", [])}


_CALLS["t4"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["proj_id"], scope_walk="down")  # T4: scope_walk='down' — descendants.

def test_t4_proj_task_in():
    """T4: scope_walk='down' — descendants."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t4").get("results", [])}


def test_t4_feat_task_in_descendant():
    """T4: scope_walk='down' — descendants."""
    assert I["t_feat_id"] in {r["id"] for r in _r("t4").get("results", [])}


def test_t4_comp_task_in_descendant():
    """T4: scope_walk='down' — descendants."""
    assert I["t_comp_id"] in {r["id"] for r in _r("t4").get("results", [])}


def test_t4_ws_task_not_in():
    """T4: scope_walk='down' — descendants."""
    assert I["t_ws_id"] not in {r["id"] for r in _r("t4").get("results", [])}


_CALLS["t5"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["proj_id"], scope_walk="both")  # T5: scope_walk='both' — full tree.

def test_t5_proj_task_in():
    """T5: scope_walk='both' — full tree."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t5").get("results", [])}


def test_t5_ws_task_in():
    """T5: scope_walk='both' — full tree."""
    assert I["t_ws_id"] in {r["id"] for r in _r("t5").get("results", [])}


def test_t5_feat_task_in():
    """T5: scope_walk='both' — full tree."""
    assert I["t_feat_id"] in {r["id"] for r in _r("t5").get("results", [])}


def test_t5_comp_task_in():
    """T5: scope_walk='both' — full tree."""
    assert I["t_comp_id"] in {r["id"] for r in _r("t5").get("results", [])}


_CALLS["t6"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["feat_id"], scope_walk="up")  # T6: scope_walk='up' from feature — ancestors only, not siblings.

def test_t6_feat_task_in():
    """T6: scope_walk='up' from feature — ancestors only, not siblings."""
    assert I["t_feat_id"] in {r["id"] for r in _r("t6").get("results", [])}


def test_t6_proj_task_in_parent():
    """T6: scope_walk='up' from feature — ancestors only, not siblings."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t6").get("results", [])}


def test_t6_ws_task_in_grandparent():
    """T6: scope_walk='up' from feature — ancestors only, not siblings."""
    assert I["t_ws_id"] in {r["id"] for r in _r("t6").get("results", [])}


def test_t6_comp_task_not_in_sibling():
    """T6: scope_walk='up' from feature — ancestors only, not siblings."""
    assert I["t_comp_id"] not in {r["id"] for r in _r("t6").get("results", [])}


_CALLS["t7"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["ws_id"], scope_walk="down")  # T7: scope_walk='down' from workspace — everything below.

def test_t7_ws_task_in():
    """T7: scope_walk='down' from workspace — everything below."""
    assert I["t_ws_id"] in {r["id"] for r in _r("t7").get("results", [])}


def test_t7_proj_task_in():
    """T7: scope_walk='down' from workspace — everything below."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t7").get("results", [])}


def test_t7_feat_task_in():
    """T7: scope_walk='down' from workspace — everything below."""
    assert I["t_feat_id"] in {r["id"] for r in _r("t7").get("results", [])}


def test_t7_comp_task_in():
    """T7: scope_walk='down' from workspace — everything below."""
    assert I["t_comp_id"] in {r["id"] for r in _r("t7").get("results", [])}


_CALLS["t8"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["issue"], scope_id=I["proj_id"], scope_walk="down")  # T8: scope_walk + type filter — only matching types.

def test_t8_issue_in():
    """T8: scope_walk + type filter — only matching types."""
    assert I["issue_id"] in {r["id"] for r in _r("t8").get("results", [])}


def test_t8_proj_task_not_in_wrong_type():
    """T8: scope_walk + type filter — only matching types."""
    assert I["t_proj_id"] not in {r["id"] for r in _r("t8").get("results", [])}


_CALLS["t9"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["constraint"], scope_id=I["proj_id"], scope_walk="down")  # T9: scope_walk='down' finds component constraints.

def test_t9_comp_constraint_in():
    """T9: scope_walk='down' finds component constraints."""
    assert I["comp_cn_id"] in {r["id"] for r in _r("t9").get("results", [])}


_CALLS["t10"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["proj_id"], scope_walk="invalid")  # T10: invalid scope_walk value returns error.

def test_t10_error_returned():
    """T10: invalid scope_walk value returns error."""
    assert "error" in _r("t10"), f"got: {_r('t10')}"


_CALLS["t11"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_walk="up")  # T11: scope_walk without scope_id — ignored, no error.

def test_t11_no_error():
    """T11: scope_walk without scope_id — ignored, no error."""
    assert "error" not in _r("t11")


def test_t11_results_include_test_tasks():
    """T11: scope_walk without scope_id — ignored, no error."""
    assert len({r["id"] for r in _r("t11").get("results", [])}) >= 1, f"found {len({r["id"] for r in _r("t11").get("results", [])})} results"


_CALLS["t12"] = lambda: _timed_both_from_ws()  # T12: depth limit — completes in bounded time with correct results.

def test_t12_completed_under_10s():
    """T12: depth limit — completes in bounded time with correct results."""
    assert _r("t12")[1] < 10.0, f"took {_r('t12')[1]:.1f}s"


def test_t12_all_4_tasks_found():
    """T12: depth limit — completes in bounded time with correct results."""
    assert len({r["id"] for r in _r("t12")[0].get("results", [])}) >= 4, f"found {len({r['id'] for r in _r('t12')[0].get('results', [])})}"


_CALLS["t13"] = lambda: call_tool(S.ConstraintList, scope_id=I["feat_id"], scope_walk="up")  # T13: ConstraintList scope_walk='up' from feature.

def test_t13_feat_constraint_in():
    """T13: ConstraintList scope_walk='up' from feature."""
    assert I["feat_cn_id"] in {r["id"] for r in _r("t13").get("constraints", [])}


def test_t13_proj_constraint_in_parent():
    """T13: ConstraintList scope_walk='up' from feature."""
    assert I["proj_cn_id"] in {r["id"] for r in _r("t13").get("constraints", [])}


def test_t13_ws_constraint_in_grandparent():
    """T13: ConstraintList scope_walk='up' from feature."""
    assert I["ws_cn_id"] in {r["id"] for r in _r("t13").get("constraints", [])}


_CALLS["t14"] = lambda: call_tool(S.ConstraintList, scope_id=I["feat_id"], scope_walk="exact")  # T14: ConstraintList scope_walk='exact' — exact scope only.

def test_t14_feat_constraint_in():
    """T14: ConstraintList scope_walk='exact' — exact scope only."""
    assert I["feat_cn_id"] in {r["id"] for r in _r("t14").get("constraints", [])}


def test_t14_proj_constraint_not_in():
    """T14: ConstraintList scope_walk='exact' — exact scope only."""
    assert I["proj_cn_id"] not in {r["id"] for r in _r("t14").get("constraints", [])}


def test_t14_ws_constraint_not_in():
    """T14: ConstraintList scope_walk='exact' — exact scope only."""
    assert I["ws_cn_id"] not in {r["id"] for r in _r("t14").get("constraints", [])}


_CALLS["t15"] = lambda: call_tool(S.ConstraintList, scope_id=I["proj_id"], scope_walk="down")  # T15: ConstraintList scope_walk='down' — finds component constraints.

def test_t15_comp_constraint_in():
    """T15: ConstraintList scope_walk='down' — finds component constraints."""
    assert I["comp_cn_id"] in {r["id"] for r in _r("t15").get("constraints", [])}


def test_t15_proj_constraint_in():
    """T15: ConstraintList scope_walk='down' — finds component constraints."""
    assert I["proj_cn_id"] in {r["id"] for r in _r("t15").get("constraints", [])}


def test_t15_feat_constraint_in():
    """T15: ConstraintList scope_walk='down' — finds component constraints."""
    assert I["feat_cn_id"] in {r["id"] for r in _r("t15").get("constraints", [])}


def test_t15_ws_constraint_not_in_ancestor_excluded():
    """T15: ConstraintList scope_walk='down' — finds component constraints."""
    assert I["ws_cn_id"] not in {r["id"] for r in _r("t15").get("constraints", [])}


_CALLS["t16"] = lambda: call_tool(S.ConstraintList, scope_id=I["feat_id"])  # T16: ConstraintList default is 'up' (omitting scope_walk).

def test_t16_feat_constraint_in():
    """T16: ConstraintList default is 'up' (omitting scope_walk)."""
    assert I["feat_cn_id"] in {r["id"] for r in _r("t16").get("constraints", [])}


def test_t16_proj_constraint_in_inherited():
    """T16: ConstraintList default is 'up' (omitting scope_walk)."""
    assert I["proj_cn_id"] in {r["id"] for r in _r("t16").get("constraints", [])}


def test_t16_ws_constraint_in_inherited():
    """T16: ConstraintList default is 'up' (omitting scope_walk)."""
    assert I["ws_cn_id"] in {r["id"] for r in _r("t16").get("constraints", [])}


_CALLS["t16b"] = lambda: call_tool(S.ConstraintList, scope_id=I["proj_id"], scope_walk="both")  # T16b: ConstraintList scope_walk='both' — full tree.

def test_t16b_proj_constraint_in():
    """T16b: ConstraintList scope_walk='both' — full tree."""
    assert I["proj_cn_id"] in {r["id"] for r in _r("t16b").get("constraints", [])}


def test_t16b_ws_constraint_in_ancestor():
    """T16b: ConstraintList scope_walk='both' — full tree."""
    assert I["ws_cn_id"] in {r["id"] for r in _r("t16b").get("constraints", [])}


def test_t16b_feat_constraint_in_descendant():
    """T16b: ConstraintList scope_walk='both' — full tree."""
    assert I["feat_cn_id"] in {r["id"] for r in _r("t16b").get("constraints", [])}


def test_t16b_comp_constraint_in_descendant():
    """T16b: ConstraintList scope_walk='both' — full tree."""
    assert I["comp_cn_id"] in {r["id"] for r in _r("t16b").get("constraints", [])}


def test_t17_typeerror_raised():
    """T17: inherit parameter removed — TypeError on use."""
    try:
        S.ConstraintList(scope_id=I["feat_id"], inherit=True)
        ok, detail = False, "no exception raised"
    except TypeError as e:
        ok, detail = ("inherit" in str(e) or "unexpected" in str(e).lower()), str(e)
    assert ok, detail


_CALLS["t17b"] = lambda: call_tool(S.ConstraintList, scope_id=I["proj_id"], scope_walk="invalid")  # T17b: ConstraintList invalid scope_walk returns error.

def test_t17b_error_returned():
    """T17b: ConstraintList invalid scope_walk returns error."""
    assert "error" in _r("t17b"), f"got: {list(_r('t17b').keys())}"


_CALLS["t17c"] = lambda: call_tool(S.ConstraintList, scope_id=I["proj_id"], scope_walk="both")  # T17c: ConstraintList 'both' from project — proj constraint appears once.

def test_t17c_proj_constraint_appears_exactly_once():
    """T17c: ConstraintList 'both' from project — proj constraint appears once."""
    assert sum(1 for c in _r("t17c").get("constraints", []) if c["id"] == I["proj_cn_id"]) == 1, f"appeared {sum(1 for c in _r('t17c').get('constraints', []) if c['id'] == I['proj_cn_id'])} times"


_CALLS["t22"] = lambda: call_tool(S.TaskList, scope_id=I["proj_id"], scope_walk="exact")  # T22: TaskList scope_walk='exact' — only tasks directly in scope.

def test_t22_proj_task_in():
    """T22: TaskList scope_walk='exact' — only tasks directly in scope."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t22").get("tasks", [])}


def test_t22_feat_task_not_in():
    """T22: TaskList scope_walk='exact' — only tasks directly in scope."""
    assert I["t_feat_id"] not in {r["id"] for r in _r("t22").get("tasks", [])}


def test_t22_ws_task_not_in():
    """T22: TaskList scope_walk='exact' — only tasks directly in scope."""
    assert I["t_ws_id"] not in {r["id"] for r in _r("t22").get("tasks", [])}


def test_t22_comp_task_not_in():
    """T22: TaskList scope_walk='exact' — only tasks directly in scope."""
    assert I["t_comp_id"] not in {r["id"] for r in _r("t22").get("tasks", [])}


_CALLS["t23"] = lambda: call_tool(S.TaskList, scope_id=I["proj_id"], scope_walk="down")  # T23: TaskList scope_walk='down' — includes descendant tasks.

def test_t23_proj_task_in():
    """T23: TaskList scope_walk='down' — includes descendant tasks."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t23").get("tasks", [])}


def test_t23_feat_task_in_descendant():
    """T23: TaskList scope_walk='down' — includes descendant tasks."""
    assert I["t_feat_id"] in {r["id"] for r in _r("t23").get("tasks", [])}


def test_t23_comp_task_in_descendant():
    """T23: TaskList scope_walk='down' — includes descendant tasks."""
    assert I["t_comp_id"] in {r["id"] for r in _r("t23").get("tasks", [])}


def test_t23_ws_task_not_in_ancestor():
    """T23: TaskList scope_walk='down' — includes descendant tasks."""
    assert I["t_ws_id"] not in {r["id"] for r in _r("t23").get("tasks", [])}


_CALLS["t24"] = lambda: call_tool(S.TaskList, scope_id=I["proj_id"], scope_walk="both")  # T24: TaskList scope_walk='both' — full tree.

def test_t24_proj_task_in():
    """T24: TaskList scope_walk='both' — full tree."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t24").get("tasks", [])}


def test_t24_feat_task_in():
    """T24: TaskList scope_walk='both' — full tree."""
    assert I["t_feat_id"] in {r["id"] for r in _r("t24").get("tasks", [])}


def test_t24_comp_task_in():
    """T24: TaskList scope_walk='both' — full tree."""
    assert I["t_comp_id"] in {r["id"] for r in _r("t24").get("tasks", [])}


def test_t24_ws_task_in():
    """T24: TaskList scope_walk='both' — full tree."""
    assert I["t_ws_id"] in {r["id"] for r in _r("t24").get("tasks", [])}


_CALLS["t25"] = lambda: call_tool(S.TaskList, scope_id=I["proj_id"])  # T25: TaskList default is 'exact' (omitting scope_walk).

def test_t25_proj_task_in():
    """T25: TaskList default is 'exact' (omitting scope_walk)."""
    assert I["t_proj_id"] in {r["id"] for r in _r("t25").get("tasks", [])}


def test_t25_feat_task_not_in():
    """T25: TaskList default is 'exact' (omitting scope_walk)."""
    assert I["t_feat_id"] not in {r["id"] for r in _r("t25").get("tasks", [])}


_CALLS["t26"] = lambda: call_tool(S.TaskList, scope_id=I["proj_id"], scope_walk="invalid")  # T26: TaskList invalid scope_walk returns error.

def test_t26_error_returned():
    """T26: TaskList invalid scope_walk returns error."""
    assert "error" in _r("t26"), f"got: {list(_r('t26').keys())}"


_CALLS["t18"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id="S-00000000", scope_walk="down")  # T18: non-existent scope_id — empty results, no error.

def test_t18_no_error():
    """T18: non-existent scope_id — empty results, no error."""
    assert "error" not in _r("t18")


def test_t18_zero_results():
    """T18: non-existent scope_id — empty results, no error."""
    assert _r("t18").get("count", -1) == 0 or len(_r("t18").get("results", [])) == 0


_CALLS["t19"] = lambda: _empty_scope_search()  # T19: scope with no members — empty results.

def test_t19_no_error():
    """T19: scope with no members — empty results."""
    assert "error" not in _r("t19")


def test_t19_zero_results():
    """T19: scope with no members — empty results."""
    assert len(_r("t19").get("results", [])) == 0


_CALLS["t20"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["ws_id"], scope_walk="up")  # T20: scope_walk='up' from root (no ancestors) — still returns self members.

def test_t20_ws_task_in_self_0_hop():
    """T20: scope_walk='up' from root (no ancestors) — still returns self members."""
    assert I["t_ws_id"] in {r["id"] for r in _r("t20").get("results", [])}


_CALLS["t21"] = lambda: call_tool(S.GraphSearch, query=_PREFIX, types=["task"], scope_id=I["proj_id"], scope_walk="both")  # T21: UNION dedup — entity in multiple scopes appears once.

def test_t21_proj_task_appears_exactly_once():
    """T21: UNION dedup — entity in multiple scopes appears once."""
    assert sum(1 for r in _r("t21").get("results", []) if r["id"] == I["t_proj_id"]) == 1, f"appeared {sum(1 for r in _r('t21').get('results', []) if r['id'] == I['t_proj_id'])} times"


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
