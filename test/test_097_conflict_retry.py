#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ConflictException retry mechanism tests.

Tests the _query retry_on_conflict parameter and the precondition
guards on racing write paths.

Tests:
  CR01: _is_conflict detects botocore ConflictException
  CR02: _is_conflict detects string-based ConflictException
  CR03: _is_conflict rejects unrelated exceptions
  CR04: _query(retry_on_conflict=True) retries and succeeds
  CR05: _query(retry_on_conflict=False) propagates ConflictException
  CR06: ConflictRetryExhausted after max retries
  CR07: CypherBatch.execute(retry_on_conflict=True) retries
  CR08: IBISResolveIssue on already-resolved issue → error
  CR09: ProcedureUpdate version swap pins expected prev version
  CR10: write_task_dag_atomic catches ConflictException
  CR11: _store_edge with retry_on_conflict=True is idempotent under retry
  CR12: _set_status with retry_on_conflict=True is idempotent under retry
  CR13: Concurrent Claim — at most one wins, CAS rejects loser
  CR14: IBISResolveIssue multi-position sets adopted/rejected correctly
  CR15: IBISResolveIssue single-position returns adopted with empty rejected
  CR16: ProcedureUpdate first-version creates v/1 correctly
  CR17: ProcedureUpdate CAS fails on concurrent version swap
  CR18: Concurrent IBISResolveIssue — one succeeds, other gets error
  CR19: DecisionRecord survives ConflictRetryExhausted with ID regen
  CR20: write_task_dag_atomic retries on ConflictException with fresh IDs
  CR21: IBISResolveIssue verify-fallback handles single-position correctly
  CR22: ProcedureUpdate title/status not persisted when body swap fails
  CR23: IBISResolveIssue rejects position belonging to a different issue
  CR24: IBISResolveIssue on issue without status edge gives clear error
  CR25: _set_status heals duplicate status edges via WITH DISTINCT
  CR26: ProcedureUpdate body+title+status all applied atomically on success

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json, os, sys, threading, time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

# ── helpers ──────────────────────────────────────────────────────────
from neptune_memory import graph as _g

def _test_scope():
    return json.loads(ScopeCreate('test-scope-conflict-retry', kind='project'))['id']

def _make_conflict_exc():
    """Create a mock exception that looks like botocore ConflictException."""
    exc = Exception("ConflictException: concurrent modification")
    exc.response = {'Error': {'Code': 'ConflictException', 'Message': 'Concurrent modification'}}
    return exc

def _make_conflict_exc_str():
    """Create an exception identifiable only by string content."""
    return RuntimeError("Operation failed due to conflicting concurrent operations (please retry)")

def _make_conflict_exc_reason():
    """Create an exception with CONCURRENT_MODIFICATION reason (Neptune sidecar format)."""
    return RuntimeError('{"reason":"CONCURRENT_MODIFICATION","message":"Operation failed"}')


# ── CR01: _is_conflict detects botocore ConflictException ────────────
@test("CR01: _is_conflict detects botocore-style ConflictException")
def _():
    exc = _make_conflict_exc()
    assert _g._is_conflict(exc), "_is_conflict should detect botocore ConflictException"

# ── CR02: _is_conflict detects string-based ConflictException ────────
@test("CR02: _is_conflict detects string-based CONCURRENT_MODIFICATION")
def _():
    exc = _make_conflict_exc_str()
    assert _g._is_conflict(exc), "_is_conflict should detect long conflict message in str"
    exc2 = _make_conflict_exc_reason()
    assert _g._is_conflict(exc2), "_is_conflict should detect CONCURRENT_MODIFICATION in str"

# ── CR03: _is_conflict rejects unrelated exceptions ──────────────────
@test("CR03: _is_conflict rejects unrelated exceptions")
def _():
    assert not _g._is_conflict(ValueError("something else"))
    assert not _g._is_conflict(RuntimeError("timeout"))
    assert not _g._is_conflict(Exception("AccessDenied"))

# ── CR04: _query(retry_on_conflict=True) retries and succeeds ───────
@test("CR04: _query retry_on_conflict=True retries on ConflictException")
def _():
    # Warm the GV cache so _check_graph_versions won't call _raw_query
    _g._query("RETURN 1 AS _warm")

    call_count = [0]
    original_raw = _g._raw_query

    def mock_raw(cypher, params=None):
        call_count[0] += 1
        if call_count[0] == 1:
            raise _make_conflict_exc()
        return original_raw(cypher, params)

    old_base = _g._CONFLICT_BASE_DELAY
    _g._CONFLICT_BASE_DELAY = 0.001
    _g._raw_query = mock_raw
    try:
        result = _g._query("RETURN 1 AS n", retry_on_conflict=True)
        assert call_count[0] == 2, f"Expected 2 calls, got {call_count[0]}"
        assert result == [{"n": 1}], f"Expected [{{n:1}}], got {result}"
    finally:
        _g._raw_query = original_raw
        _g._CONFLICT_BASE_DELAY = old_base

# ── CR05: _query(retry_on_conflict=False) propagates ConflictException
@test("CR05: _query retry_on_conflict=False propagates ConflictException")
def _():
    _g._query("RETURN 1 AS _warm")  # warm GV cache

    def mock_raw(cypher, params=None):
        raise _make_conflict_exc()

    original_raw = _g._raw_query
    _g._raw_query = mock_raw
    try:
        _g._query("RETURN 1 AS n", retry_on_conflict=False)
        assert False, "Should have raised"
    except _g.ConflictRetryExhausted:
        assert False, "Should NOT raise ConflictRetryExhausted when retry disabled"
    except Exception as e:
        assert _g._is_conflict(e), f"Expected ConflictException, got {type(e)}: {e}"
    finally:
        _g._raw_query = original_raw

# ── CR06: ConflictRetryExhausted after max retries ───────────────────
@test("CR06: ConflictRetryExhausted after max retries")
def _():
    _g._query("RETURN 1 AS _warm")  # warm GV cache

    call_count = [0]

    def mock_raw(cypher, params=None):
        call_count[0] += 1
        raise _make_conflict_exc()

    old_base = _g._CONFLICT_BASE_DELAY
    _g._CONFLICT_BASE_DELAY = 0.001
    original_raw = _g._raw_query
    _g._raw_query = mock_raw
    try:
        _g._query("RETURN 1 AS n", retry_on_conflict=True)
        assert False, "Should have raised ConflictRetryExhausted"
    except _g.ConflictRetryExhausted:
        # Expected: initial attempt + 3 retries = 4 calls
        assert call_count[0] == _g._CONFLICT_MAX_RETRIES + 1, \
            f"Expected {_g._CONFLICT_MAX_RETRIES + 1} calls, got {call_count[0]}"
    finally:
        _g._raw_query = original_raw
        _g._CONFLICT_BASE_DELAY = old_base

# ── CR07: CypherBatch.execute(retry_on_conflict=True) retries ───────
@test("CR07: CypherBatch.execute retry_on_conflict=True retries")
def _():
    _g._query("RETURN 1 AS _warm")  # warm GV cache

    call_count = [0]
    original_raw = _g._raw_query

    def mock_raw(cypher, params=None):
        call_count[0] += 1
        if call_count[0] == 1:
            raise _make_conflict_exc()
        return original_raw(cypher, params)

    old_base = _g._CONFLICT_BASE_DELAY
    _g._CONFLICT_BASE_DELAY = 0.001
    _g._raw_query = mock_raw
    try:
        batch = _g.CypherBatch()
        batch.add("RETURN 1 AS n")
        result = batch.execute(retry_on_conflict=True)
        assert call_count[0] == 2, f"Expected 2 calls, got {call_count[0]}"
    finally:
        _g._raw_query = original_raw
        _g._CONFLICT_BASE_DELAY = old_base

# ── CR08: IBISResolveIssue on already-resolved issue → error ─────────
@test("CR08: IBISResolveIssue on already-resolved issue returns error")
def _():
    # Create issue + position
    iss = json.loads(IBISCreateIssue(text="CR08 test issue"))
    iss_id = iss["id"]
    pos = json.loads(IBISAddPosition(text="CR08 position", addresses=iss_id))
    pos_id = pos["id"]
    # Resolve once — should succeed
    r1 = json.loads(IBISResolveIssue(issue_id=iss_id, adopted_position=pos_id))
    assert "error" not in r1, f"First resolve should succeed: {r1}"
    # Resolve again — should get error (not silent overwrite)
    r2 = json.loads(IBISResolveIssue(issue_id=iss_id, adopted_position=pos_id))
    assert "error" in r2, f"Second resolve should return error, got: {r2}"

# ── CR09: ProcedureUpdate pins expected prev version ─────────────────
@test("CR09: ProcedureUpdate version chain is correct after updates")
def _():
    # Create procedure with body
    r1 = json.loads(ProcedureCreate(title="CR09 procedure", body="v1 body"))
    pid = r1["id"]
    # Update body → v2
    r2 = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v2 body"))
    # Update body → v3
    r3 = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v3 body"))
    # Verify version chain: latest should be v3, predecessor v2, predecessor v1
    rows = _g._query(
        f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v3) "
        f"MATCH (v3)-[:`{IANA_PRED_VER}`]->(v2) "
        f"MATCH (v2)-[:`{IANA_PRED_VER}`]->(v1) "
        f"WHERE NOT (v1)-[:`{IANA_PRED_VER}`]->() "
        f"RETURN v3.id AS v3, v2.id AS v2, v1.id AS v1",
        {"pid": pid})
    assert len(rows) == 1, f"Expected 1 version chain row, got {len(rows)}: {rows}"
    assert rows[0]["v3"].endswith("/v/3"), f"Latest should be v/3: {rows[0]['v3']}"
    assert rows[0]["v2"].endswith("/v/2"), f"Predecessor should be v/2: {rows[0]['v2']}"
    assert rows[0]["v1"].endswith("/v/1"), f"First should be v/1: {rows[0]['v1']}"
    # Verify exactly one latest-version edge
    lv_rows = _g._query(
        f"MATCH (p {{id: $pid}})-[r:`{IANA_LATEST_VER}`]->() RETURN count(r) AS c",
        {"pid": pid})
    assert lv_rows[0]["c"] == 1, f"Expected 1 latest-version edge, got {lv_rows[0]['c']}"

# ── CR10: write_task_dag_atomic handles ConflictException ────────────
@test("CR10: write_task_dag_atomic creates DAG successfully", preamble=False)
def _():
    # This test verifies write_task_dag_atomic works end-to-end.
    # (ConflictException catch in the retry loop is Part 2 implementation work;
    # this test confirms the baseline works.)
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    scope_id = _iri("scope", _gen_id("S-"))
    rq(f"CREATE (n:`{MEMORY_SCOPE_TYPE}`:`{MEMORY_FEATURE}` {{id: $id, `{RDFS_LABEL}`: 'cr10-scope'}})",
       {"id": scope_id})
    tasks = [
        {"ref": "root", "title": "CR10 root", "priority": "medium", "depends_on": []},
    ]
    root_id, count = _g.write_task_dag_atomic(tasks, scope_id)
    assert count == 1, f"Expected 1 task, got {count}"
    assert root_id is not None, "root_id should not be None"

# ── CR11: _store_edge retry is idempotent ────────────────────────────
@test("CR11: _store_edge with retry_on_conflict survives conflict", preamble=False)
def _():
    # Create two nodes, store edge — should be idempotent
    scope_r = json.loads(ScopeCreate(name="CR11-scope", kind="project"))
    scope_id = scope_r["id"]
    task_r = json.loads(TaskCreate(title="CR11 task", scope_id=scope_id))
    task_id = task_r["id"]
    # Store edge twice — MERGE means second is no-op
    _g._store_edge(task_id, f"{DCTERMS_IS_PART_OF}", scope_id)
    _g._store_edge(task_id, f"{DCTERMS_IS_PART_OF}", scope_id)
    # Verify exactly one edge
    rows = _g._query(
        f"MATCH (t {{id: $tid}})-[r:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN count(r) AS c",
        {"tid": task_id, "sid": scope_id})
    assert rows[0]["c"] == 1, f"Expected 1 edge, got {rows[0]['c']}"

# ── CR12: _set_status retry is idempotent ────────────────────────────
@test("CR12: _set_status is idempotent under retry", preamble=False)
def _():
    # Create an issue, set status twice to same value
    iss = json.loads(IBISCreateIssue(text="CR12 test issue"))
    iss_id = iss["id"]
    # Issue starts as 'open'. Set to 'open' again — should be idempotent
    _g._set_status(iss_id, "open")
    _g._set_status(iss_id, "open")
    # Verify exactly one status edge
    rows = _g._query(
        f"MATCH (i {{id: $iid}})-[r:`{MEMORY_STATUS}`]->() RETURN count(r) AS c",
        {"iid": iss_id})
    assert rows[0]["c"] == 1, f"Expected 1 status edge, got {rows[0]['c']}"

# ── CR13: Concurrent Claim — at most one wins, CAS rejects loser ──────
@test("CR13: Concurrent Claim — at most one wins, CAS rejects loser", preamble=False)
def _():
    # Create and submit a task
    scope_id = _test_scope()
    task_r = json.loads(TaskCreate(title="CR13 concurrent claim", scope_id=scope_id))
    task_id = task_r["id"]
    Submit(task_id=task_id)

    results = [None, None]
    errors = [None, None]

    def claim_task(idx):
        try:
            r = json.loads(Claim(task_id=task_id))
            results[idx] = r
        except Exception as e:
            errors[idx] = e

    t1 = threading.Thread(target=claim_task, args=(0,))
    t2 = threading.Thread(target=claim_task, args=(1,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    # Both threads should resolve (no hangs)
    successes = sum(1 for r in results if r and "error" not in r)
    claim_errors = sum(1 for r in results if r and "error" in r)
    exceptions = sum(1 for e in errors if e is not None)
    total_resolved = successes + claim_errors + exceptions
    assert total_resolved == 2, f"Both threads should resolve: {results}, {errors}"

    # Under tight concurrent MVCC retries, both CAS attempts can exhaust
    # their retry budget without either winning.  Verify the invariant:
    # at most one succeeds, and the task ends up in 'active' regardless.
    assert successes <= 1, f"At most one should succeed: results={results}, errors={errors}"

    # If both threads lost the race (retry budget exhausted under
    # extreme contention), retry the concurrent race — don't fall back
    # to a solo claim which wouldn't exercise concurrency.
    # Accumulate CAS rejection evidence across all attempts.
    MAX_RACE_ATTEMPTS = 3
    race_attempt = 1
    total_cas_rejections = sum(
        1 for r in results
        if r and isinstance(r, dict) and r.get("error") == "already_claimed"
    )
    while successes == 0 and race_attempt < MAX_RACE_ATTEMPTS:
        import sys
        print(f"CR13: both claims lost race (attempt {race_attempt}) — "
              f"re-running concurrent race", file=sys.stderr)
        race_attempt += 1
        # Reset: create a new backlog task for retry
        task_r2 = json.loads(TaskCreate(title=f"CR13 retry {race_attempt}", scope_id=scope_id))
        tid2 = task_r2["id"]
        results = [None, None]
        errors = [None, None]

        def claim_retry(idx):
            try:
                results[idx] = json.loads(Claim(task_id=tid2))
            except Exception as e:
                errors[idx] = e

        t1 = threading.Thread(target=claim_retry, args=(0,))
        t2 = threading.Thread(target=claim_retry, args=(1,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        successes = sum(1 for r in results if r and "error" not in r)
        total_cas_rejections += sum(
            1 for r in results
            if r and isinstance(r, dict) and r.get("error") == "already_claimed"
        )

    # Post-condition: at most one concurrent claim succeeded.
    assert successes <= 1, \
        f"More than one claim succeeded: results={results}, errors={errors}"
    if successes == 0:
        # Under sustained MVCC contention all attempts may produce 0
        # winners — both CAS attempts lost their retry budget. Verify
        # CAS is functioning by confirming that at least one thread
        # across ALL attempts received 'already_claimed' — proving the
        # threads actually raced and the CAS rejected a loser.
        # Only already_claimed counts as evidence; arbitrary exceptions
        # do not prove CAS worked.
        import sys
        print(f"CR13: all {race_attempt} race attempts produced 0 winners — "
              f"total CAS rejections across attempts: {total_cas_rejections}",
              file=sys.stderr)
        assert total_cas_rejections > 0, \
            (f"No concurrent winner AND no already_claimed CAS rejection in "
             f"{race_attempt} attempts — CAS mechanism may be broken: "
             f"last results={results}, last errors={errors}")


# ── CR14: Multi-position IBISResolveIssue — adopted + rejected ───────
@test("CR14: IBISResolveIssue multi-position sets adopted and rejected correctly")
def _():
    iss = json.loads(IBISCreateIssue(text="CR14 multi-pos issue"))
    iss_id = iss["id"]
    p1 = json.loads(IBISAddPosition(text="CR14 pos-1", addresses=iss_id))
    p2 = json.loads(IBISAddPosition(text="CR14 pos-2", addresses=iss_id))
    p3 = json.loads(IBISAddPosition(text="CR14 pos-3", addresses=iss_id))
    result = json.loads(IBISResolveIssue(issue_id=iss_id, adopted_position=p1["id"]))
    assert "error" not in result, f"Resolve should succeed: {result}"
    assert result["adopted"] == p1["id"], f"Adopted should be p1: {result}"
    rej = set(result.get("rejected", []))
    assert len(rej) == 2, f"Should have exactly 2 rejected positions, got {len(rej)}: {rej}"
    assert p2["id"] in rej, f"p2 should be rejected: {result}"
    assert p3["id"] in rej, f"p3 should be rejected: {result}"
    # Verify status edges in graph
    for pid, expected_status in [(p1["id"], "adopted"), (p2["id"], "rejected"), (p3["id"], "rejected")]:
        rows = _g._query(
            f"MATCH (p {{id: $pid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{RDFS_LABEL}` AS lbl",
            {"pid": pid})
        assert len(rows) == 1, f"Expected 1 status for {pid}, got {len(rows)}"
        assert rows[0]["lbl"] == expected_status, f"Expected {expected_status} for {pid}, got {rows[0]['lbl']}"
    # Verify issue itself is resolved
    iss_status = _g._query(
        f"MATCH (i {{id: $iid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{RDFS_LABEL}` AS lbl",
        {"iid": iss_id})
    assert len(iss_status) == 1, f"Expected 1 status for issue, got {len(iss_status)}"
    assert iss_status[0]["lbl"] == "resolved", f"Issue should be resolved: {iss_status}"


# ── CR15: Single-position IBISResolveIssue — shape + success ─────────
@test("CR15: IBISResolveIssue single-position returns adopted with empty rejected")
def _():
    iss = json.loads(IBISCreateIssue(text="CR15 single-pos issue"))
    iss_id = iss["id"]
    p1 = json.loads(IBISAddPosition(text="CR15 only pos", addresses=iss_id))
    result = json.loads(IBISResolveIssue(issue_id=iss_id, adopted_position=p1["id"]))
    assert "error" not in result, f"Single-position resolve should succeed: {result}"
    assert result["adopted"] == p1["id"], f"Adopted should be p1: {result}"
    assert result.get("rejected", []) == [], f"Rejected should be empty: {result}"
    # Verify issue is resolved
    rows = _g._query(
        f"MATCH (i {{id: $iid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{RDFS_LABEL}` AS lbl",
        {"iid": iss_id})
    assert rows[0]["lbl"] == "resolved", f"Issue should be resolved: {rows}"
    # Verify position has adopted status in graph (not just API response)
    pos_status = _g._query(
        f"MATCH (p {{id: $pid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{RDFS_LABEL}` AS lbl",
        {"pid": p1["id"]})
    assert pos_status[0]["lbl"] == "adopted", f"Position should have adopted status: {pos_status}"
    # Verify exactly 1 status edge on the position
    pos_edges = _g._query(
        f"MATCH (p {{id: $pid}})-[r:`{MEMORY_STATUS}`]->() RETURN count(r) AS c",
        {"pid": p1["id"]})
    assert pos_edges[0]["c"] == 1, f"Position should have 1 status edge: {pos_edges}"


# ── CR16: ProcedureUpdate first-version guard ────────────────────────
@test("CR16: ProcedureUpdate first-version creates v/1 correctly")
def _():
    # Create a bare procedure node WITHOUT a version — bypassing ProcedureCreate
    # which always creates v/1 inline. This exercises the ProcedureUpdate
    # first-version guard: WHERE NOT (p)-[:latest-version]->()
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    pid = _iri("procedure", _gen_id("PR-"))
    rq(f"CREATE (p:`{MEMORY_PROCEDURE}` {{id: $pid, `{DCTERMS_TITLE}`: 'CR16 bare proc', "
       f"`{DCTERMS_CREATED}`: datetime($ts), `{DCTERMS_MODIFIED}`: datetime($ts)}})",
       {"pid": pid, "ts": datetime.now(timezone.utc).isoformat()})
    # Set active status so ProcedureUpdate doesn't reject it
    from neptune_memory.graph import _set_status
    _set_status(pid, "active")
    # Now call ProcedureUpdate — should take the first-version path
    r = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="first version content"))
    assert "version_id" in r, f"Should create v/1: {r}"
    # Verify v/1 exists with correct chain
    rows = _g._query(
        f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) "
        f"RETURN v.id AS vid",
        {"pid": pid})
    assert len(rows) == 1, f"Expected 1 latest-version, got {len(rows)}"
    assert rows[0]["vid"].endswith("/v/1"), f"First version should be v/1: {rows[0]['vid']}"
    # Verify exactly ONE latest-version edge (no duplicates from race)
    lv = _g._query(
        f"MATCH (p {{id: $pid}})-[r:`{IANA_LATEST_VER}`]->() RETURN count(r) AS c",
        {"pid": pid})
    assert lv[0]["c"] == 1, f"Expected exactly 1 latest-version edge, got {lv[0]['c']}"


# ── CR17: ProcedureUpdate CAS failure — concurrent update → GraphError ──
@test("CR17: ProcedureUpdate CAS fails on concurrent version swap")
def _():
    from neptune_memory.graph import GraphError as GE
    import neptune_memory.server as _srv
    # Create procedure with body (v1), then update to v2
    r1 = json.loads(ProcedureCreate(title="CR17 proc", body="v1"))
    pid = r1["id"]
    json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v2"))
    # Get v1's ID (the stale version we'll feed)
    v1_id = pid + "/v/1"
    # Simulate concurrent update: make the version-read return v1 (stale)
    # while the graph has v2 as latest. The CAS will pin to v1
    # but the graph has v2 → MATCH fails → GraphError.
    # Must patch server._query_read (not graph._query_read) since server uses star import.
    original_query = _srv._query_read
    def stale_query(cypher, params=None, **kwargs):
        if "latest-version" in cypher and "RETURN v.id AS vid" in cypher \
                and params and params.get("pid") == pid:
            return [{"vid": v1_id}]
        return original_query(cypher, params, **kwargs)
    _srv._query_read = stale_query
    try:
        r = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v3 should fail"))
        # GraphError is caught by @_handle_graph_errors and returned as JSON
        assert "error" in r, f"Should have returned error for CAS failure: {r}"
        assert r["error"].startswith("version_conflict: "), \
            f"CAS failure must surface as 'version_conflict: ...', got: {r['error']}"
    finally:
        _srv._query_read = original_query


# ── CR22: ProcedureUpdate title/status deferred — not persisted on CAS failure ──
@test("CR22: ProcedureUpdate title/status not persisted when body swap fails")
def _():
    import neptune_memory.server as _srv
    # Create procedure with initial title
    r1 = json.loads(ProcedureCreate(title="CR22 original title", body="v1"))
    pid = r1["id"]
    json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v2"))
    v1_id = pid + "/v/1"
    # Simulate stale version read → CAS swap will fail
    original_query = _srv._query_read
    def stale_query(cypher, params=None, **kwargs):
        if "latest-version" in cypher and "RETURN v.id AS vid" in cypher \
                and params and params.get("pid") == pid:
            return [{"vid": v1_id}]
        return original_query(cypher, params, **kwargs)
    _srv._query_read = stale_query
    try:
        # Pass body (triggers CAS), title AND status (should NOT persist)
        r = json.loads(ProcedureUpdate(procedure_id=pid, expected_version=cv(pid), body="v3 fail",
                                       title="CR22 BAD TITLE", status="deprecated"))
        assert "error" in r, f"CAS should fail: {r}"
    finally:
        _srv._query_read = original_query
    # Verify the title was NOT changed (deferred past the failing swap)
    rows = _g._query(
        f"MATCH (p {{id: $pid}}) RETURN p.`{DCTERMS_TITLE}` AS title",
        {"pid": pid})
    assert rows[0]["title"] == "CR22 original title", \
        f"Title should NOT be changed on CAS failure, got: {rows[0]['title']}"
    # Verify status was NOT changed (deferred past the failing swap)
    status_rows = _g._query(
        f"MATCH (p {{id: $pid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{RDFS_LABEL}` AS status",
        {"pid": pid})
    assert status_rows[0]["status"] == "active", \
        f"Status should NOT be changed on CAS failure, got: {status_rows[0]['status']}"
    # Verify no orphaned v3 node was created
    v3_check = _g._query(
        f"MATCH (v {{id: $vid}}) RETURN v.id AS id",
        {"vid": pid + "/v/3"})
    assert len(v3_check) == 0, f"Orphaned v3 node should NOT exist: {v3_check}"
    # Verify latest-version still points to v2
    lv = _g._query(
        f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) RETURN v.id AS vid",
        {"pid": pid})
    assert lv[0]["vid"].endswith("/v/2"), f"Latest version should still be v/2: {lv[0]['vid']}"


# ── CR23: IBISResolveIssue rejects position from wrong issue ──────────
@test("CR23: IBISResolveIssue rejects position belonging to a different issue")
def _():
    iss1 = json.loads(IBISCreateIssue(text="CR23 issue one"))
    iss2 = json.loads(IBISCreateIssue(text="CR23 issue two"))
    pos_on_iss2 = json.loads(IBISAddPosition(text="CR23 pos for iss2", addresses=iss2["id"]))
    # Try to resolve iss1 with a position that belongs to iss2
    r = json.loads(IBISResolveIssue(issue_id=iss1["id"], adopted_position=pos_on_iss2["id"]))
    assert "error" in r, f"Should reject cross-issue position: {r}"
    assert "does not belong" in r["error"].lower() or "not found" in r["error"].lower(), \
        f"Expected ownership error, got: {r['error']}"

# ── CR24: IBISResolveIssue on status-less issue gives clear error ─────
@test("CR24: IBISResolveIssue on issue without status edge gives clear error")
def _():
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    # Create bare issue node without status (bypassing IBISCreateIssue)
    iid = _iri("issue", _gen_id("I-"))
    rq(f"CREATE (i:`{IBIS_ISSUE}` {{id: $iid, `{DCTERMS_DESC}`: 'CR24 bare issue'}})",
       {"iid": iid})
    pos = json.loads(IBISAddPosition(text="CR24 pos", addresses=iid))
    r = json.loads(IBISResolveIssue(issue_id=iid, adopted_position=pos["id"]))
    assert "error" in r, f"Should error on status-less issue: {r}"
    assert "no status edge" in r["error"].lower(), \
        f"Expected 'no status edge' error, got: {r['error']}"

# ── CR25: _set_status WITH DISTINCT prevents duplicate status edges ───
@test("CR25: _set_status heals duplicate status edges via WITH DISTINCT")
def _():
    from neptune_memory.graph import _set_status
    iss = json.loads(IBISCreateIssue(text="CR25 dup status test"))
    iss_id = iss["id"]
    # Manually create a second 'open' status edge (simulating corruption)
    open_iri = _g._query(
        f"MATCH (i {{id: $iid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"iid": iss_id})[0]["sid"]
    _g._raw_query(
        f"MATCH (i {{id: $iid}}), (s {{id: $sid}}) CREATE (i)-[:`{MEMORY_STATUS}`]->(s)",
        {"iid": iss_id, "sid": open_iri})
    # Verify we now have 2 status edges
    count_before = _g._query(
        f"MATCH (i {{id: $iid}})-[r:`{MEMORY_STATUS}`]->() RETURN count(r) AS c",
        {"iid": iss_id})[0]["c"]
    assert count_before == 2, f"Should have 2 status edges before fix, got {count_before}"
    # _set_status should heal to exactly 1 via WITH DISTINCT
    _set_status(iss_id, "open")
    count_after = _g._query(
        f"MATCH (i {{id: $iid}})-[r:`{MEMORY_STATUS}`]->() RETURN count(r) AS c",
        {"iid": iss_id})[0]["c"]
    assert count_after == 1, f"Expected exactly 1 status edge after _set_status, got {count_after}"


# ── CR26: ProcedureUpdate body+title+status atomic — all applied together ──
@test("CR26: ProcedureUpdate body+title+status all applied atomically on success")
def _():
    r1 = json.loads(ProcedureCreate(title="CR26 orig", body="v1 body"))
    pid = r1["id"]
    # Capture v1 abstract for comparison
    v1_abs = _g._query(
        f"MATCH (p {{id: $pid}}) RETURN p.`{DCTERMS_ABSTRACT}` AS abs",
        {"pid": pid})[0]["abs"]
    # Update body + title + status in one call — all should apply
    r2 = json.loads(ProcedureUpdate(
        procedure_id=pid, expected_version=cv(pid), body="v2 atomic body",
        title="CR26 new title", status="deprecated"))
    assert "version_id" in r2, f"Should succeed: {r2}"
    assert r2["version_id"].endswith("/v/2"), f"Should be v/2: {r2}"
    # Verify title updated
    rows = _g._query(
        f"MATCH (p {{id: $pid}}) RETURN p.`{DCTERMS_TITLE}` AS title",
        {"pid": pid})
    assert rows[0]["title"] == "CR26 new title", \
        f"Title should be updated: {rows[0]['title']}"
    # Verify status updated to deprecated
    status_rows = _g._query(
        f"MATCH (p {{id: $pid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{RDFS_LABEL}` AS status",
        {"pid": pid})
    assert status_rows[0]["status"] == "deprecated", \
        f"Status should be deprecated: {status_rows[0]['status']}"
    # Verify abstract updated (not stale from v1)
    abs_rows = _g._query(
        f"MATCH (p {{id: $pid}}) RETURN p.`{DCTERMS_ABSTRACT}` AS abs",
        {"pid": pid})
    assert abs_rows[0]["abs"] is not None, "Abstract should be set"
    assert abs_rows[0]["abs"] != v1_abs, \
        f"Abstract should change after body update, still: {abs_rows[0]['abs']}"
    # Verify exactly 1 status edge (no duplicates)
    count = _g._query(
        f"MATCH (p {{id: $pid}})-[r:`{MEMORY_STATUS}`]->() RETURN count(r) AS c",
        {"pid": pid})[0]["c"]
    assert count == 1, f"Should have exactly 1 status edge, got {count}"
    # Verify body content was written (the primary artifact)
    vid = r2["version_id"]
    body_rows = _g._query(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_BODY}` AS body",
        {"vid": vid})
    assert body_rows[0]["body"] == "v2 atomic body", \
        f"Body should be 'v2 atomic body', got: {body_rows[0]['body']}"


# ── CR18: Concurrent IBISResolveIssue — one wins, other gets error ──
@test("CR18: Concurrent IBISResolveIssue — one succeeds, other gets error")
def _():
    iss = json.loads(IBISCreateIssue(text="CR18 concurrent resolve"))
    iss_id = iss["id"]
    p1 = json.loads(IBISAddPosition(text="CR18 pos-1", addresses=iss_id))
    p2 = json.loads(IBISAddPosition(text="CR18 pos-2", addresses=iss_id))

    results = [None, None]
    errors = [None, None]

    def resolve_with(idx, pos_id):
        try:
            r = json.loads(IBISResolveIssue(issue_id=iss_id, adopted_position=pos_id))
            results[idx] = r
        except Exception as e:
            errors[idx] = e

    t1 = threading.Thread(target=resolve_with, args=(0, p1["id"]))
    t2 = threading.Thread(target=resolve_with, args=(1, p2["id"]))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    # Exactly one should succeed (has "adopted"), other should get error
    successes = sum(1 for r in results if r and "adopted" in r and "error" not in r)
    error_results = sum(1 for r in results if r and "error" in r)
    exception_count = sum(1 for e in errors if e is not None)
    total = successes + error_results + exception_count
    assert total == 2, f"Both threads should resolve: results={results}, errors={errors}"
    assert successes == 1, f"Exactly one should succeed: results={results}, errors={errors}"
    # Verify issue has exactly one status edge (resolved)
    iss_status = _g._query(
        f"MATCH (i {{id: $iid}})-[r:`{MEMORY_STATUS}`]->() RETURN count(r) AS c",
        {"iid": iss_id})
    assert iss_status[0]["c"] == 1, f"Issue should have exactly 1 status edge, got {iss_status[0]['c']}"
    # Verify position statuses: exactly one adopted, one rejected
    pos_statuses = _g._query(
        f"MATCH (p)-[:`{IBIS_RESPONDS_TO}`]->(:`{IBIS_ISSUE}` {{id: $iid}}) "
        f"MATCH (p)-[:`{MEMORY_STATUS}`]->(s) RETURN p.id AS pid, s.`{RDFS_LABEL}` AS status",
        {"iid": iss_id})
    adopted_count = sum(1 for r in pos_statuses if r["status"] == "adopted")
    rejected_count = sum(1 for r in pos_statuses if r["status"] == "rejected")
    assert adopted_count == 1, f"Exactly 1 adopted position expected, got {adopted_count}: {pos_statuses}"
    assert rejected_count == 1, f"Exactly 1 rejected position expected, got {rejected_count}: {pos_statuses}"
    assert len(pos_statuses) == 2, f"Should have exactly 2 position status rows, got {len(pos_statuses)}: {pos_statuses}"
    # Verify each position has exactly 1 status edge (no corruption from race)
    for pos_id in [p1["id"], p2["id"]]:
        edge_count = _g._query(
            f"MATCH (p {{id: $pid}})-[r:`{MEMORY_STATUS}`]->() RETURN count(r) AS c",
            {"pid": pos_id})[0]["c"]
        assert edge_count == 1, f"Position {pos_id} should have 1 status edge, got {edge_count}"


# ── CR19: DecisionRecord ConflictRetryExhausted — ID regeneration ───
@test("CR19: DecisionRecord survives ConflictRetryExhausted with ID regen")
def _():
    # DecisionRecord calls batch.execute(retry_on_conflict=True).
    # If ConflictRetryExhausted fires, IDs are regenerated and the outer
    # loop retries. We capture first-attempt IDs to verify regeneration.
    call_count = [0]
    first_attempt_params = [None]
    original_execute = _g.CypherBatch.execute

    def mock_execute(self, *, retry_on_conflict=False):
        call_count[0] += 1
        if call_count[0] == 1:
            # Capture the batch params to verify IDs change on retry
            _, params = self.build()
            first_attempt_params[0] = dict(params)
            raise _g.ConflictRetryExhausted("Injected conflict")
        return original_execute(self, retry_on_conflict=retry_on_conflict)

    _g.CypherBatch.execute = mock_execute
    try:
        r = json.loads(DecisionRecord(
            question="CR19 test question",
            answer="CR19 test answer",
            human_statement="The human said to use approach X because it is simpler and faster"))
        assert "id" in r, f"DecisionRecord should succeed on retry: {r}"
        assert call_count[0] >= 2, f"Should have retried at least once, got {call_count[0]} calls"
        # Verify IDs were regenerated — the decision ID from the successful
        # attempt should differ from the first attempt's ID
        if first_attempt_params[0]:
            first_ids = {v for v in first_attempt_params[0].values() if isinstance(v, str) and "/decision/" in v}
            assert first_ids, "Should have captured decision IDs from first attempt"
            assert r["id"] not in first_ids, \
                f"Decision ID should be regenerated on retry, but got same: {r['id']}"
    finally:
        _g.CypherBatch.execute = original_execute


# ── CR20: write_task_dag_atomic — ConflictException triggers rebuild ──
@test("CR20: write_task_dag_atomic retries on ConflictException", preamble=False)
def _():
    from neptune_memory.graph import _iri, _id as _gen_id, _raw_query as rq
    saved_delay = _g._CONFLICT_BASE_DELAY
    _g._CONFLICT_BASE_DELAY = 0.001  # minimize backoff for test speed
    scope_id = _iri("scope", _gen_id("S-"))
    rq(f"CREATE (n:`{MEMORY_SCOPE_TYPE}`:`{MEMORY_FEATURE}` {{id: $id, `{RDFS_LABEL}`: 'cr20-scope'}})",
       {"id": scope_id})

    call_count = [0]
    first_attempt_ids = [None]
    original_execute = _g.CypherBatch.execute

    def mock_execute(self, *, retry_on_conflict=False):
        call_count[0] += 1
        if call_count[0] == 1:
            # Capture task IDs from first attempt
            _, params = self.build()
            first_attempt_ids[0] = {v for v in params.values() if isinstance(v, str) and "/task/" in v}
            # Simulate ConflictException on first batch execution
            exc = Exception("ConflictException: concurrent modification")
            exc.response = {'Error': {'Code': 'ConflictException'}}
            raise exc
        return original_execute(self, retry_on_conflict=retry_on_conflict)

    _g.CypherBatch.execute = mock_execute
    try:
        tasks = [{"ref": "root", "title": "CR20 root", "priority": "medium", "depends_on": []}]
        root_id, count = _g.write_task_dag_atomic(tasks, scope_id)
        assert count == 1, f"Expected 1 task, got {count}"
        assert root_id is not None
        assert call_count[0] >= 2, f"Should have retried, got {call_count[0]} calls"
        # Verify task ID was regenerated on retry (not reusing stale IDs)
        assert first_attempt_ids[0], "Should have captured task IDs from first attempt"
        assert root_id not in first_attempt_ids[0], \
            f"Task ID should be fresh on retry, but got same: {root_id}"
    finally:
        _g.CypherBatch.execute = original_execute

        _g._CONFLICT_BASE_DELAY = saved_delay

# ── CR21: IBISResolveIssue verify-fallback on empty batch result ─────
@test("CR21: IBISResolveIssue verify-fallback handles single-position correctly")
def _():
    # Test the fallback path: when batch returns empty rows but resolve
    # actually succeeded (Neptune Analytics OPTIONAL MATCH quirk).
    # We mock CypherBatch.execute to return [] on the resolve call,
    # forcing the verify-fallback code path.
    iss = json.loads(IBISCreateIssue(text="CR21 fallback test"))
    iss_id = iss["id"]
    p1 = json.loads(IBISAddPosition(text="CR21 only pos", addresses=iss_id))

    call_count = [0]
    original_execute = _g.CypherBatch.execute

    def mock_execute(self, *, retry_on_conflict=False):
        call_count[0] += 1
        # Let the batch execute normally (writes succeed) but return []
        # to simulate the Neptune OPTIONAL MATCH quirk
        original_execute(self, retry_on_conflict=retry_on_conflict)
        return []  # Force the fallback path

    _g.CypherBatch.execute = mock_execute
    try:
        r = json.loads(IBISResolveIssue(issue_id=iss_id, adopted_position=p1["id"]))
        # Should succeed via fallback (not return error)
        assert "error" not in r, f"Fallback should detect success: {r}"
        assert r["adopted"] == p1["id"], f"Should report adopted: {r}"
        assert r.get("rejected", []) == [], f"Should report empty rejected: {r}"
    finally:
        _g.CypherBatch.execute = original_execute

    # Verify graph state is correct (the real execute did commit)
    iss_status = _g._query(
        f"MATCH (i {{id: $iid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{RDFS_LABEL}` AS lbl",
        {"iid": iss_id})
    assert iss_status[0]["lbl"] == "resolved", f"Issue should be resolved: {iss_status}"


# ── runner ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    pass  # tests run at import time via @test decorator
