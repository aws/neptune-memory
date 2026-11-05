#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""README scenario replay: Alice & Bob building a payments service.

Replays every tool call from the README's "Two Engineers, Two Agents, One
Project" scenario using CORRECT parameter names from server.py.

Run:
  NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
    python3 -u test/test_070_readme_scenario.py
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

IDS = {}
PASS = FAIL = 0

def step(fn, label, **kwargs):
    """Call a server function, assert no error, print corrected call signature."""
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
        return {}


# ═══════════════════════════════════════════════════════════════════════
# Day 1 — Alice sets up the project
# ═══════════════════════════════════════════════════════════════════════

def day1():
    print("\n── Day 1: Alice sets up the project ──")

    r = step(ScopeCreate, "Create project scope",
             name="payments-api", kind="project")
    IDS["project"] = r["id"]

    r = step(ScopeCreate, "Create feature scope",
             name="auth-module", kind="feature")
    IDS["feature"] = r["id"]

    step(ScopeAddChild, "Nest feature under project",
         parent=IDS["project"], child=IDS["feature"])

    r = step(IBISCreateIssue, "Create auth issue",
             text="How should we authenticate API requests?",
             scope_id=IDS["project"])
    IDS["I1"] = r["id"]

    r = step(IBISAddPosition, "Position: JWT",
             text="JWT tokens — stateless, scalable",
             addresses=IDS["I1"])
    IDS["P1"] = r["id"]

    r = step(IBISAddPosition, "Position: Session cookies",
             text="Session cookies — simpler, server-side state",
             addresses=IDS["I1"])
    IDS["P2"] = r["id"]

    # Evidence MUST be created BEFORE referencing in grounds
    r = step(IBISAddEvidence, "Evidence: horizontal scaling",
             summary="Stateless tokens scale horizontally without shared state")
    IDS["EV1"] = r["id"]

    r = step(IBISAddArgument, "Argument: JWT eliminates session store",
             claim="JWT eliminates session store dependency",
             supports=IDS["P1"],
             warrant="Stateless tokens scale horizontally without shared state",
             grounds=[IDS["EV1"]])
    IDS["A1"] = r["id"]

    step(IBISResolveIssue, "Resolve issue: adopt JWT",
         issue_id=IDS["I1"], adopted_position=IDS["P1"])

    r = step(DecisionCreate, "Record decision: JWT with RS256",
             question="API authentication mechanism",
             answer="JWT with RS256 signing",
             rationale_issue=IDS["I1"],
             scope_id=IDS["project"])
    IDS["D1"] = r["id"]

    r = step(ProcedureCreate, "Create JWT middleware procedure",
             title="JWT validation middleware",
             body="async def verify_jwt(token): ...",
             format="text/x-python",
             tags=["auth", "middleware"],
             scope_id=IDS["project"])
    IDS["PR1"] = r["id"]


# ═══════════════════════════════════════════════════════════════════════
# Day 2 — Bob picks up where Alice left off
# ═══════════════════════════════════════════════════════════════════════

def day2():
    print("\n── Day 2: Bob picks up where Alice left off ──")

    r = step(GraphSearch, "Search decisions for auth",
             query="authentication payments", types=["decision"])

    r = step(GraphSearch, "Search procedures for JWT",
             query="JWT middleware", types=["procedure"])

    r = step(TaskCreate, "Create refresh token task",
             title="Add refresh token rotation",
             scope_id=IDS["feature"])
    IDS["T1"] = r["id"]

    r = step(IBISCreateIssue, "Create refresh token issue",
             text="Where should we store refresh tokens?",
             scope_id=IDS["project"])
    IDS["I2"] = r["id"]

    step(ScopeAddMember, "Add issue to project scope",
         scope=IDS["project"], entity=IDS["I2"])

    # Bob adds competing positions so MCACritique finds a conflict
    r = step(IBISAddPosition, "Position: Redis",
             text="Redis with TTL-based expiry",
             addresses=IDS["I2"])
    IDS["P3"] = r["id"]

    r = step(IBISAddPosition, "Position: Database",
             text="PostgreSQL with scheduled cleanup",
             addresses=IDS["I2"])
    IDS["P4"] = r["id"]

    # Argument with evidence added later — demonstrates linking evidence post-creation
    r = step(IBISAddArgument, "Argument: Redis is fast",
             claim="Redis provides sub-millisecond lookups",
             warrant="Sub-millisecond lookup latency ensures refresh tokens don't add user-perceived delay",
             supports=IDS["P3"])
    IDS["A_unsupported"] = r["id"]

    step(AnnotationCreate, "Rate Alice's JWT procedure",
         target_id=IDS["PR1"], rating=5,
         comment="Clean implementation, added refresh token support")


# ═══════════════════════════════════════════════════════════════════════
# Day 3 — Alice reviews Bob's work
# ═══════════════════════════════════════════════════════════════════════

def day3():
    print("\n── Day 3: Alice reviews Bob's work ──")

    r = step(GraphSearch, "Search for refresh token updates",
             query="refresh token", scope_id=IDS["project"],
             since="2020-01-01T00:00:00Z")

    r = step(IBISGetIssue, "Get issue detail",
             issue_id=IDS["I2"])

    # MCACritique takes NO scope_id parameter
    r = step(MCACritique, "Run metacognitive critique")
    if r:
        print(f"    MCA summary: {r.get('summary', {})}")

    # Alice adds evidence to the unsupported argument
    r = step(IBISAddEvidence, "Evidence: Redis TTL benchmarks",
             summary="Redis TTL benchmarks show <5ms lookup",
             types=["memory:DataEvidence"],
             argument_id=IDS["A_unsupported"])
    IDS["EV2"] = r["id"]

    step(IBISResolveIssue, "Resolve: adopt Redis",
         issue_id=IDS["I2"], adopted_position=IDS["P3"])

    r = step(DecisionCreate, "Record decision: Redis with 7-day TTL",
             question="Refresh token storage",
             answer="Redis with 7-day TTL",
             rationale_issue=IDS["I2"],
             precedent=IDS["D1"],
             scope_id=IDS["project"])
    IDS["D2"] = r["id"]


# ═══════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    print("README Scenario: Two Engineers, Two Agents, One Project")
    _preamble()
    try:
        day1()
        day2()
        day3()
    finally:
        _clear()

    print(f"\n{'='*50}")
    print(f"  README scenario: {PASS} passed, {FAIL} failed")
    print(f"{'='*50}")
    if FAIL:
        sys.exit(1)
