#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Async Worker tests — Submit, Claim, host-key, HMAC, lifecycle.

W01-W23: Covers happy path, error cases, security, and concurrency.
"""
import json, os, sys, threading, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.graph import _query, _raw_query, _resolve_id

# ---------------------------------------------------------------------------
# Hostkey tests (unit — no graph needed)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Integration tests (require graph)
# ---------------------------------------------------------------------------

def _test_scope():
    return json.loads(ScopeCreate('test-scope-035-worker', kind='project'))['id']

def _create_ready_task(desc="test task"):
    """Helper: create a task in backlog."""
    r = json.loads(TaskCreate(title="Worker Test", description=desc, priority="medium",
                              scope_id=_test_scope()))
    tid = r["id"]
    return tid


@test("W01: Submit happy path — binds HMAC, stays in backlog")
def _():
    tid = _create_ready_task("implement feature X")
    result = json.loads(Submit(task_id=tid))
    assert result["status"] == "submitted", f"Expected submitted, got {result}"
    # v4: Submit creates NO graph properties (no HMAC). Verify status still backlog.
    st = _query(f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid", {"id": tid})
    assert st[0]["sid"] == STATUS_BACKLOG
    # v4: Verify task is in local dispatch queue
    from neptune_memory.dispatch import is_pending
    assert is_pending(tid), "Task should be in pending/ after Submit"


@test("W02: Submit accepts backlog task directly")
def _():
    r = json.loads(TaskCreate(title="Backlog Task", description="x", priority="low",
                              scope_id=_test_scope()))
    tid = r["id"]
    # Task starts in backlog — Submit should accept it directly
    result = json.loads(Submit(task_id=tid))
    assert result.get("status") == "submitted", f"Expected submitted, got: {result}"


@test("W03: Claim rejects unsatisfied deps")
def _():
    sid = _test_scope()
    # Create dep task (stays in backlog)
    dep = json.loads(TaskCreate(title="Dep", description="dep", priority="medium",
                              scope_id=sid))
    dep_id = dep["id"]
    # Create main task with dependency
    main = json.loads(TaskCreate(title="Main", description="main",
                                 priority="medium", depends_on=[dep_id],
                                 scope_id=sid))
    main_id = main["id"]
    # Submit succeeds (no dep check in Submit)
    sr = json.loads(Submit(task_id=main_id))
    assert sr.get("status") == "submitted", f"Submit should succeed: {sr}"
    # Claim fails (dep not done)
    result = json.loads(Claim(task_id=main_id))
    assert result.get("error") == "deps_unsatisfied", f"Expected dep failure: {result}"


@test("W04: Claim happy path — backlog → active, claimed_at set")
def _():
    tid = _create_ready_task("claim test task")
    Submit(task_id=tid)
    result = json.loads(Claim(task_id=tid))
    # Should return task info (not an error dict)
    assert "error" not in result, f"Claim failed: {result}"
    # Verify status is active
    st = _query(f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid", {"id": tid})
    assert st[0]["sid"] == STATUS_ACTIVE
    # Verify claimed_at is set (v4 keeps claimed_at, removes claimed_by)
    rows = _query(
        f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY_CLAIMED_AT}` AS ca", {"id": tid})
    assert rows[0]["ca"], "claimed_at should be set"


@test("W05: Claim on backlog succeeds without Submit (v4: no binding required)")
def _():
    tid = _create_ready_task("wrong host test")
    # v4: Claim works directly on backlog tasks — no Submit required
    result = json.loads(Claim(task_id=tid))
    assert "error" not in result, f"Claim on backlog should succeed in v4: {result}"
    # Cleanup
    TaskUpdate(task_id=tid, status="done", outcome="test cleanup")


@test("W06: Claim verifies deps atomically (v4: no HMAC tamper check)")
def _():
    sid = _test_scope()
    # Create a dep that's not yet done
    dep = json.loads(TaskCreate(title="W06 dep", description="dep",
                              scope_id=sid))
    dep_id = dep["id"]
    main = json.loads(TaskCreate(title="W06 main", description="main",
                                 depends_on=[dep_id],
                                 scope_id=sid))
    main_id = main["id"]
    Submit(task_id=main_id)
    # Claim fails (dep not done)
    result = json.loads(Claim(task_id=main_id))
    assert result.get("error") == "deps_unsatisfied", f"Expected deps_unsatisfied: {result}"


@test("W07: Claim already claimed — second claim fails")
def _():
    tid = _create_ready_task("race test")
    Submit(task_id=tid)
    # First claim succeeds
    r1 = json.loads(Claim(task_id=tid))
    assert "error" not in r1, f"First claim should succeed: {r1}"
    # Second claim should fail (task is now active, not backlog)
    r2 = json.loads(Claim(task_id=tid))
    assert r2.get("error") == "already_claimed", f"Expected already_claimed: {r2}"


@test("W08: Claim on backlog without Submit — succeeds in v4")
def _():
    tid = _create_ready_task("not ready yet")
    # v4: Claim on backlog succeeds without Submit (no HMAC binding needed)
    result = json.loads(Claim(task_id=tid))
    assert "error" not in result, f"Claim should succeed in v4: {result}"
    # Cleanup
    TaskUpdate(task_id=tid, status="done", outcome="test cleanup")


@test("W13: Submit await_completion — returns when done")
def _():
    import subprocess
    tid = _create_ready_task("await test")
    # Launch mini_worker subprocess — it polls for submitted, claims, marks done
    worker = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(__file__), "mini_worker.py"),
         tid, "done"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ})
    result = json.loads(Submit(task_id=tid, await_completion=True, timeout=45))
    worker.wait(timeout=10)
    assert worker.returncode == 0, f"Mini worker failed: {worker.stderr.read().decode()}"
    assert "task" in result, f"Expected task info package, got: {result}"


@test("W14: Submit await_completion timeout")
def _():
    tid = _create_ready_task("timeout test")
    result = json.loads(Submit(task_id=tid, await_completion=True, timeout=6))
    assert result.get("status") == "timeout", f"Expected timeout: {result}"


@test("W15: Full lifecycle — create → submit → claim → done")
def _():
    # Create
    r = json.loads(TaskCreate(title="Lifecycle", description="full cycle", priority="high",
                              scope_id=_test_scope()))
    tid = r["id"]
    # Submit (binds HMAC, stays backlog)
    sr = json.loads(Submit(task_id=tid))
    assert sr["status"] == "submitted"
    # Claim (backlog → active)
    cr = json.loads(Claim(task_id=tid))
    assert "error" not in cr, f"Claim failed: {cr}"
    # Done
    TaskUpdate(task_id=tid, status="done")
    st = _query(f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid", {"id": tid})
    assert st[0]["sid"] == STATUS_DONE


@test("W16: Concurrent claim — exactly one winner")
def _():
    tid = _create_ready_task("concurrent claim")
    Submit(task_id=tid)
    results = []

    def _try_claim():
        try:
            r = json.loads(Claim(task_id=tid))
            results.append(r)
        except Exception as e:
            if "ConflictException" in type(e).__name__:
                results.append({"error": "conflict"})
            else:
                results.append({"error": f"unexpected: {type(e).__name__}: {e}"})

    threads = [threading.Thread(target=_try_claim) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    winners = [r for r in results if "error" not in r]
    losers = [r for r in results if "error" in r]
    assert len(winners) == 1, f"Expected exactly 1 winner, got {len(winners)}: {results}"
    assert len(losers) == 2, f"Expected 2 losers, got {len(losers)}"
    for r in losers:
        assert r["error"] in ("already_claimed", "not_submitted", "conflict"), \
            f"Unexpected loser error: {r}"


# ---------------------------------------------------------------------------
# Transition guard test
# ---------------------------------------------------------------------------

@test("W17: TaskUpdate rejects backlog→active")
def _():
    tid = _create_ready_task("guard test")
    Submit(task_id=tid)
    # Task is in backlog (Submit doesn't change state). Reject active transition.
    result = json.loads(TaskUpdate(task_id=tid, status="active"))
    assert "error" in result, f"Expected error response, got: {result}"
    assert "Claim()" in result["error"], f"Expected mention of Claim(): {result['error']}"


@test("W18: IA compliance — Submit preserves full-IRI properties")
def _():
    tid = _create_ready_task("ia test")
    Submit(task_id=tid)
    _assert_ia(tid)


@test("W19: IA compliance — Claim preserves full-IRI properties")
def _():
    tid = _create_ready_task("ia claim test")
    Submit(task_id=tid)
    Claim(task_id=tid)
    _assert_ia(tid)


@test("W20: Empty description — full lifecycle works")
def _():
    r = json.loads(TaskCreate(title="No Desc Task", priority="medium",
                              scope_id=_test_scope()))
    tid = r["id"]
    sr = json.loads(Submit(task_id=tid))
    assert sr["status"] == "submitted"
    cr = json.loads(Claim(task_id=tid))
    assert "error" not in cr, f"Claim failed on empty desc: {cr}"


@test("W21: Claim on non-backlog task — rejection (v4: no HMAC)")
def _():
    tid = _create_ready_task("hmac tamper test")
    Submit(task_id=tid)
    Claim(task_id=tid)  # Move to active
    # Try Claim again on active task
    result = json.loads(Claim(task_id=tid))
    assert result.get("error") == "already_claimed", f"Expected already_claimed: {result}"


@test("W22: Submit await_completion — exits on failed")
def _():
    import subprocess
    tid = _create_ready_task("await fail test")
    worker = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(__file__), "mini_worker.py"),
         tid, "failed"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ})
    result = json.loads(Submit(task_id=tid, await_completion=True, timeout=45))
    worker.wait(timeout=10)
    assert worker.returncode == 0, f"Mini worker failed: {worker.stderr.read().decode()}"
    assert "task" in result, f"Expected task info on failed exit, got: {result}"


@test("W23: Double-submit — a newer dispatch generation, never a second run")
def _():
    tid = _create_ready_task("double submit test")
    r1 = json.loads(Submit(task_id=tid))
    assert r1["status"] == "submitted"
    # 2.39.11: each Submit queues a newer generation; Claim takes only the
    # newest, so the task still runs once.
    r2 = json.loads(Submit(task_id=tid))
    assert "error" not in r2, f"second submit should succeed, got: {r2}"
    assert r2["status"] == "submitted"
    assert r2.get("dispatch_gen") == r1.get("dispatch_gen") + 1, (r1, r2)


@test("W24: TaskUpdate outcome — stored as memory:outcome on task")
def _():
    tid = _create_ready_task("outcome test")
    json.loads(Submit(task_id=tid))
    json.loads(Claim(task_id=tid))
    # Mark done with outcome
    TaskUpdate(task_id=tid, status="done", outcome="Completed successfully, deployed v2")
    rows = _raw_query(f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY_OUTCOME}` AS o", {"id": tid})
    assert rows[0]["o"] == "Completed successfully, deployed v2", f"Got: {rows[0]['o']}"


@test("W25: TaskUpdate outcome — atomic with blocked status")
def _():
    tid = _create_ready_task("blocked outcome test")
    json.loads(Submit(task_id=tid))
    json.loads(Claim(task_id=tid))
    TaskUpdate(task_id=tid, status="blocked", outcome="Dependency service down")
    rows = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) "
        f"RETURN s.id AS status, t.`{MEMORY_OUTCOME}` AS o", {"id": tid})
    assert rows[0]["status"] == STATUS_BLOCKED, f"Got: {rows[0]['status']}"
    assert rows[0]["o"] == "Dependency service down", f"Got: {rows[0]['o']}"


@test("W26: TaskUpdate blocked guard — rejects from done (terminal)")
def _():
    tid = _create_ready_task("blocked guard test")
    json.loads(Submit(task_id=tid))
    json.loads(Claim(task_id=tid))
    TaskUpdate(task_id=tid, status="done")
    # Attempting blocked from done should fail (returns error in JSON)
    result = json.loads(TaskUpdate(task_id=tid, status="blocked", outcome="should fail"))
    assert "error" in result, f"Expected error transitioning done→blocked, got: {result}"
    assert "only allowed from active" in result["error"], f"Unexpected: {result}"


@test("W27: TaskUpdate blocked guard — allowed from active")
def _():
    tid = _create_ready_task("blocked from active")
    json.loads(Submit(task_id=tid))
    json.loads(Claim(task_id=tid))
    # blocked from active (normal path)
    TaskUpdate(task_id=tid, status="blocked", outcome="Worker stale")
    rows = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS status", {"id": tid})
    assert rows[0]["status"] == STATUS_BLOCKED


@test("W28: Task-type closure — Bug found by TaskList")
def _():
    from neptune_memory.graph import _task_label_match, _get_task_type_labels
    # Verify VLP includes Bug
    labels = _get_task_type_labels()
    assert MEMORY_TASK in labels, f"Task not in labels: {labels}"
    assert MEMORY_BUG in labels, f"Bug not in labels: {labels}"
    # Create a Bug and verify TaskUpdate works on it (uses _task_label_match)
    r = json.loads(TaskCreate(title="Bug via type closure", types=["memory:Bug"],
                              scope_id=_test_scope()))
    bug_id = r["id"]
    # Submit/Claim should find it via _task_label_match (would fail with old hardcoded MEMORY_TASK)
    Submit(task_id=bug_id)
    result = json.loads(Claim(task_id=bug_id))
    assert "error" not in result, f"Claim on Bug failed: {result}"


@test("W29: TaskUpdate outcome — redacts secrets")
def _():
    tid = _create_ready_task("secret redaction test")
    json.loads(Submit(task_id=tid))
    json.loads(Claim(task_id=tid))
    secret_outcome = "Failed with key=" + "AKIA" + "123456EXAMPLE000 in logs"
    TaskUpdate(task_id=tid, status="blocked", outcome=secret_outcome)
    rows = _raw_query(f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY_OUTCOME}` AS o", {"id": tid})
    stored = rows[0]["o"]
    assert "AKIA123456EXAMPLE000" not in stored, f"Secret not redacted: {stored}"


@test("W30: TaskUpdate outcome without status — trailing SET")
def _():
    tid = _create_ready_task("outcome only test")
    json.loads(Submit(task_id=tid))
    json.loads(Claim(task_id=tid))
    # Set outcome without changing status
    TaskUpdate(task_id=tid, outcome="Partial progress: 3/5 done")
    rows = _raw_query(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) "
        f"RETURN s.id AS status, t.`{MEMORY_OUTCOME}` AS o", {"id": tid})
    assert rows[0]["status"] == STATUS_ACTIVE, f"Status changed: {rows[0]['status']}"
    assert rows[0]["o"] == "Partial progress: 3/5 done", f"Got: {rows[0]['o']}"


@test("W31: TaskUpdate blocked — allowed from backlog (supervisor eviction)")
def _():
    r = json.loads(TaskCreate(title="Blocked guard backlog", description="x", priority="low",
                              scope_id=_test_scope()))
    tid = r["id"]
    result = json.loads(TaskUpdate(task_id=tid, status="blocked", outcome="dep failed"))
    assert "error" not in result, f"backlog→blocked should succeed (eviction): {result}"


@test("W32: TaskUpdate blocked — allowed from backlog (submitted)")
def _():
    tid = _create_ready_task("blocked from submitted")
    json.loads(Submit(task_id=tid))
    # Task is in backlog (Submit doesn't change state)
    result = json.loads(TaskUpdate(task_id=tid, status="blocked", outcome="dep failed"))
    assert "error" not in result, f"backlog→blocked should succeed (eviction): {result}"


@test("W33: Submit await_completion — exits on blocked")
def _():
    import subprocess
    tid = _create_ready_task("await blocked test")
    worker = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(__file__), "mini_worker.py"),
         tid, "blocked", "Dep down"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ})
    result = json.loads(Submit(task_id=tid, await_completion=True, timeout=45))
    worker.wait(timeout=10)
    assert worker.returncode == 0, f"Mini worker failed: {worker.stderr.read().decode()}"
    assert "task" in result, f"Expected task info on blocked exit, got: {result}"


@test("W34: TaskUpdate rejects direct ready transition")
def _():
    tid = _create_ready_task("direct ready")
    # Task is in backlog — reject transition to ready (deprecated)
    result = json.loads(TaskUpdate(task_id=tid, status="ready"))
    assert "error" in result, f"Expected error, got: {result}"
    assert "eprecated" in result["error"], f"Unexpected error: {result['error']}"


# ---------------------------------------------------------------------------
# W35-W37: Edge case tests
# ---------------------------------------------------------------------------

@test("W35: Submit nonexistent task — clean error")
def _():
    result = json.loads(Submit(task_id="task/T-00000000"))
    assert "error" in result, f"Expected error: {result}"

@test("W36: Claim nonexistent task — clean error")
def _():
    result = json.loads(Claim(task_id="task/T-00000000"))
    assert "error" in result, f"Expected error: {result}"

@test("W37: TaskUpdate outcome — 64KB cap enforced")
def _():
    tid = _create_ready_task("cap test")
    json.loads(Submit(task_id=tid))
    json.loads(Claim(task_id=tid))
    # Exactly 64KB should be accepted
    ok = "y" * 65536
    TaskUpdate(task_id=tid, outcome=ok)
    rows = _raw_query(f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY_OUTCOME}` AS o", {"id": tid})
    assert rows[0]["o"] == ok, "Exactly 64KB should be accepted"
    # 64KB + 1 should be rejected
    big = "x" * 65537
    result = json.loads(TaskUpdate(task_id=tid, outcome=big))
    assert "error" in result, f"Expected 64KB cap error: {result}"

@test("W38: TaskUpdate backlog→failed allowed (crash recovery)")
def _():
    tid = _create_ready_task("crash recovery")
    json.loads(Submit(task_id=tid))
    # Task stays in backlog after Submit — allow failed transition for crash recovery
    result = json.loads(TaskUpdate(task_id=tid, status="failed", outcome="Worker crashed"))
    assert "error" not in result, f"backlog→failed should be allowed: {result}"
    st = _raw_query(f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid", {"id": tid})
    assert st[0]["sid"] == STATUS_FAILED, f"Expected failed, got {st[0]['sid']}"


# ---------------------------------------------------------------------------
# Suite runner
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Destructive guard validation (no graph — pure string analysis)
# ---------------------------------------------------------------------------

@test("W39: Submit/Claim CAS queries pass _check_destructive on production endpoints")
def _():
    """Verify CAS queries are not blocked by the production safety guard."""
    from neptune_memory.graph import _check_destructive
    from neptune_memory.vocab import (MEMORY_STATUS, DCTERMS_REQUIRES, SKOS_CONCEPT,
        DCTERMS_MODIFIED, RDFS_LABEL, SKOS_PREF_LABEL, MEMORY_CLAIMED_AT)
    from neptune_memory.server import _task_label_match
    import neptune_memory.graph as _g
    old_ep = _g._endpoint
    _g._endpoint = "https://g-fake.us-east-1.neptune-graph.amazonaws.com"
    try:
        # Claim CAS (matches server.py Claim() — backlog→active with dep check,
        # uses pattern comprehension to keep DELETE in same segment as {id:},
        # required for the destructive-mutation guard compliance)
        _check_destructive(
            f"MATCH (t {{id: $id}}) WHERE {_task_label_match()} "
            f"MATCH (t)-[r:`{MEMORY_STATUS}`]->(s {{id: $backlog}}) "
            f"WHERE size([(t)-[:`{DCTERMS_REQUIRES}`]->(dep) "
            f"  WHERE ({_task_label_match('dep')}) "
            f"    AND NOT (dep)-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $done}}) "
            f"    AND NOT (dep)-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $superseded}}) "
            f"  | dep]) = 0 "
            f"DELETE r "
            f"WITH DISTINCT t "
            f"MERGE (active_s:`{SKOS_CONCEPT}` {{id: $active}}) "
            f"ON CREATE SET active_s.`{RDFS_LABEL}` = 'active', active_s.`{SKOS_PREF_LABEL}` = 'active' "
            f"CREATE (t)-[:`{MEMORY_STATUS}`]->(active_s) "
            f"SET t.`{MEMORY_CLAIMED_AT}` = datetime($ts), "
            f"    t.`{DCTERMS_MODIFIED}` = datetime($ts) "
            f"RETURN t.id AS id"
        )
        # TaskUpdate backlog path (from blocked or failed — _task_status_cas with src_list)
        _check_destructive(
            f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) WHERE ({_task_label_match()}) "
            f"AND cs.id IN $src_list "
            f"DELETE cur "
            f"WITH t "
            f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
            f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
            f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
            f"SET t.`{DCTERMS_MODIFIED}` = datetime($ts) "
            f"RETURN t.id AS id"
        )
        # TaskUpdate blocked path (from active only — _task_status_cas with src_list)
        _check_destructive(
            f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) WHERE ({_task_label_match()}) "
            f"AND cs.id IN $src_list "
            f"DELETE cur "
            f"WITH t "
            f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
            f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
            f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
            f"SET t.`{DCTERMS_MODIFIED}` = datetime($ts) "
            f"RETURN t.id AS id"
        )
        # TaskUpdate terminal path (from non-terminal — not_terminal = NOT done/superseded)
        _check_destructive(
            f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) WHERE ({_task_label_match()}) "
            f"AND (NOT cs.id IN [$done, $guard_superseded]) "
            f"DELETE cur "
            f"WITH t "
            f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
            f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
            f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
            f"SET t.`{DCTERMS_MODIFIED}` = datetime($ts) "
            f"RETURN t.id AS id"
        )
    finally:
        _g._endpoint = old_ep


@test("W40: Claim accepts when dependency is superseded (v4-C3)")
def _():
    """v4-C3: done OR superseded satisfies a requires edge."""
    sid = _test_scope()
    # Create dep → main dependency chain
    dep = json.loads(TaskCreate(title="W40 dep", description="dep", priority="medium",
                              scope_id=sid))
    dep_id = dep["id"]
    main = json.loads(TaskCreate(title="W40 main", description="main",
                                 priority="medium", depends_on=[dep_id],
                                 scope_id=sid))
    main_id = main["id"]

    # Complete dep so main is eligible
    Submit(task_id=dep_id)
    Claim(task_id=dep_id)
    TaskUpdate(task_id=dep_id, status="done", outcome="completed")

    # Submit main
    sr = json.loads(Submit(task_id=main_id))
    assert sr.get("status") == "submitted", f"Submit should succeed: {sr}"

    # Now regress dep status via raw Cypher (simulates race where dep gets superseded)
    _raw_query(
        f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) "
        f"DELETE cur "
        f"WITH t "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s)",
        {"id": dep_id, "sid": STATUS_SUPERSEDED})

    # v4-C3: Claim should succeed — superseded satisfies deps
    result = json.loads(Claim(task_id=main_id))
    assert "error" not in result, f"Claim should accept superseded dep (v4-C3), got: {result}"
    # Cleanup
    TaskUpdate(task_id=main_id, status="done", outcome="test cleanup")


@test("W41: HMAC properties absent from production code (v4 regression guard)")
def test_W41_hmac_absent():
    """Grep-based regression: HMAC was removed in v4. Ensure it stays gone."""
    import subprocess, pathlib
    repo = pathlib.Path(__file__).resolve().parent.parent
    # Search production code (not tests, not features/docs)
    prod_files = list(repo.glob("neptune_memory/*.py")) + \
                 list(repo.glob("bin/worker-*")) + \
                 list(repo.glob("bin/dispatch-*"))
    hmac_patterns = ["host_tag", "host_fingerprint", "content_hash", "claimed_by",
                     "MEMORY_HOST_TAG", "MEMORY_CONTENT_HASH", "MEMORY_HOST_FINGERPRINT",
                     "MEMORY_CLAIMED_BY"]
    violations = []
    for f in prod_files:
        content = f.read_text()
        for pat in hmac_patterns:
            if pat in content:
                # Allow "claimed_at" (kept in v4) but not "claimed_by"
                if pat == "claimed_by" and "claimed_at" in content:
                    # Check it's not just a substring of claimed_at
                    import re
                    if re.search(r'\bclaimed_by\b', content):
                        violations.append(f"{f.name}: contains '{pat}'")
                else:
                    violations.append(f"{f.name}: contains '{pat}'")
    assert not violations, f"HMAC properties found in production code:\n" + "\n".join(violations)


if __name__ == "__main__":
    print(f"\n{'='*60}")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
    print(f"{'='*60}")
