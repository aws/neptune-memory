#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""README scenario replay: Alice & Bob building a payments service.

Replays every tool call from the README's "Two Engineers, Two Agents, One
Project" scenario using CORRECT parameter names from server.py.

Each step is one pytest case, in scenario order; later steps use the IDS
earlier steps recorded, so a failed step fails the steps that need its id.

Run:
  NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
    python3 -u test/test_070_readme_scenario.py
"""
import json, os, sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))

IDS = {}
PASS = FAIL = 0
S = None   # neptune_memory.server, bound by graph_env

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
_GRAPH_ATTRS = ("_client", "_endpoint", "_graph_id", "_session_id_cached",
                "_session_pinned", "_agent_node_id_cached", "_person_node_id_cached",
                "_interaction_seq")


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Require a local graph, import the harness, run the scenario's preamble.

    As the script did: _preamble() before the first step, _clear() after the
    last. os.environ, sys.path and the graph module caches are restored
    afterwards: another file may share the pytest process.
    """
    global S
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_070_readme_scenario.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import neptune_memory.graph as G
    saved_g = {a: getattr(G, a) for a in _GRAPH_ATTRS if hasattr(G, a)}
    import harness
    import neptune_memory.server as server
    S = server
    print("README Scenario: Two Engineers, Two Agents, One Project")
    harness._preamble()
    try:
        yield
    finally:
        try:
            harness._clear()
        finally:
            print(f"\n{'='*50}")
            print(f"  README scenario: {PASS} passed, {FAIL} failed")
            print(f"{'='*50}")
            G.pin_session_id(saved_g.get("_session_pinned"))
            for a, v in saved_g.items():
                setattr(G, a, v)
            os.environ.clear()
            os.environ.update(saved_env)
            sys.path[:] = saved_path


def step(fn, label, **kwargs):
    """Call a server function, assert no error, print corrected call signature.

    The script counted a failed step and went on; here the case fails.
    """
    global PASS, FAIL
    try:
        raw = fn(**kwargs)
        r = json.loads(raw) if isinstance(raw, str) else raw
        assert "error" not in r, r.get("error")
        sig = ", ".join(f'{k}={repr(v)}' for k, v in kwargs.items()
                        if k not in ("echo", "validate") and v is not None)
        print(f"  ✓ {label}")
        print(f"    {fn.__name__}({sig})")
        PASS += 1
        return r
    except Exception as e:
        print(f"  ✗ {label}: {e}")
        FAIL += 1
        raise


def test_create_project_scope():
    print("\n── Day 1: Alice sets up the project ──")
    r = step(S.ScopeCreate, "Create project scope", name="payments-api", kind="project")
    IDS["project"] = r["id"]


def test_create_feature_scope():
    r = step(S.ScopeCreate, "Create feature scope", name="auth-module", kind="feature")
    IDS["feature"] = r["id"]


def test_nest_feature_under_project():
    step(S.ScopeAddChild, "Nest feature under project", parent=IDS["project"], child=IDS["feature"])


def test_create_auth_issue():
    r = step(S.IBISCreateIssue, "Create auth issue", text="How should we authenticate API requests?", scope_id=IDS["project"])
    IDS["I1"] = r["id"]


def test_position_jwt():
    r = step(S.IBISAddPosition, "Position: JWT", text="JWT tokens — stateless, scalable", addresses=IDS["I1"])
    IDS["P1"] = r["id"]


def test_position_session_cookies():
    r = step(S.IBISAddPosition, "Position: Session cookies", text="Session cookies — simpler, server-side state", addresses=IDS["I1"])
    IDS["P2"] = r["id"]


def test_evidence_horizontal_scaling():
    # Evidence MUST be created BEFORE referencing in grounds
    r = step(S.IBISAddEvidence, "Evidence: horizontal scaling", summary="Stateless tokens scale horizontally without shared state")
    IDS["EV1"] = r["id"]


def test_argument_jwt_eliminates_session_store():
    r = step(S.IBISAddArgument, "Argument: JWT eliminates session store", claim="JWT eliminates session store dependency", supports=IDS["P1"], warrant="Stateless tokens scale horizontally without shared state", grounds=[IDS["EV1"]])
    IDS["A1"] = r["id"]


def test_resolve_issue_adopt_jwt():
    step(S.IBISResolveIssue, "Resolve issue: adopt JWT", issue_id=IDS["I1"], adopted_position=IDS["P1"])


def test_record_decision_jwt_with_rs256():
    r = step(S.DecisionCreate, "Record decision: JWT with RS256", question="API authentication mechanism", answer="JWT with RS256 signing", rationale_issue=IDS["I1"], scope_id=IDS["project"])
    IDS["D1"] = r["id"]


def test_create_jwt_middleware_procedure():
    r = step(S.ProcedureCreate, "Create JWT middleware procedure", title="JWT validation middleware", body="async def verify_jwt(token): ...", format="text/x-python", tags=["auth", "middleware"], scope_id=IDS["project"])
    IDS["PR1"] = r["id"]


def test_search_decisions_for_auth():
    print("\n── Day 2: Bob picks up where Alice left off ──")
    r = step(S.GraphSearch, "Search decisions for auth", query="authentication payments", types=["decision"])


def test_search_procedures_for_jwt():
    r = step(S.GraphSearch, "Search procedures for JWT", query="JWT middleware", types=["procedure"])


def test_create_refresh_token_task():
    r = step(S.TaskCreate, "Create refresh token task", title="Add refresh token rotation", scope_id=IDS["feature"])
    IDS["T1"] = r["id"]


def test_create_refresh_token_issue():
    r = step(S.IBISCreateIssue, "Create refresh token issue", text="Where should we store refresh tokens?", scope_id=IDS["project"])
    IDS["I2"] = r["id"]


def test_add_issue_to_project_scope():
    step(S.ScopeAddMember, "Add issue to project scope", scope=IDS["project"], entity=IDS["I2"])


def test_position_redis():
    # Bob adds competing positions so MCACritique finds a conflict
    r = step(S.IBISAddPosition, "Position: Redis", text="Redis with TTL-based expiry", addresses=IDS["I2"])
    IDS["P3"] = r["id"]


def test_position_database():
    r = step(S.IBISAddPosition, "Position: Database", text="PostgreSQL with scheduled cleanup", addresses=IDS["I2"])
    IDS["P4"] = r["id"]


def test_argument_redis_is_fast():
    # Argument with evidence added later — demonstrates linking evidence post-creation
    r = step(S.IBISAddArgument, "Argument: Redis is fast", claim="Redis provides sub-millisecond lookups", warrant="Sub-millisecond lookup latency ensures refresh tokens don't add user-perceived delay", supports=IDS["P3"])
    IDS["A_unsupported"] = r["id"]


def test_rate_alice_s_jwt_procedure():
    step(S.AnnotationCreate, "Rate Alice's JWT procedure", target_id=IDS["PR1"], rating=5, comment="Clean implementation, added refresh token support")


def test_search_for_refresh_token_updates():
    print("\n── Day 3: Alice reviews Bob's work ──")
    r = step(S.GraphSearch, "Search for refresh token updates", query="refresh token", scope_id=IDS["project"], since="2020-01-01T00:00:00Z")


def test_get_issue_detail():
    r = step(S.IBISGetIssue, "Get issue detail", issue_id=IDS["I2"])


def test_run_metacognitive_critique():
    # MCACritique takes NO scope_id parameter
    r = step(S.MCACritique, "Run metacognitive critique")
    if r:
        print(f"    MCA summary: {r.get('summary', {})}")


def test_evidence_redis_ttl_benchmarks():
    # Alice adds evidence to the unsupported argument
    r = step(S.IBISAddEvidence, "Evidence: Redis TTL benchmarks", summary="Redis TTL benchmarks show <5ms lookup", types=["memory:DataEvidence"], argument_id=IDS["A_unsupported"])
    IDS["EV2"] = r["id"]


def test_resolve_adopt_redis():
    step(S.IBISResolveIssue, "Resolve: adopt Redis", issue_id=IDS["I2"], adopted_position=IDS["P3"])


def test_record_decision_redis_with_7_day_ttl():
    r = step(S.DecisionCreate, "Record decision: Redis with 7-day TTL", question="Refresh token storage", answer="Redis with 7-day TTL", rationale_issue=IDS["I2"], precedent=IDS["D1"], scope_id=IDS["project"])
    IDS["D2"] = r["id"]


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
