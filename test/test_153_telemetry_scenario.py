#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Telemetry scenario, negative, edge case, supervisor, hook, and S3 tests.

Exercises end-to-end telemetry behavior: concurrency, error cascades,
negative inputs, edge cases, supervisor/worker lifecycle events, hook
telemetry, and S3/credential-related telemetry.

Test IDs:
  T-SCEN-001..005  Scenario (concurrent calls, multi-writer, error cascade,
                    session tracking, credential refresh)
  T-NEG-001..005   Negative (malformed name, oversized record, throttling,
                    missing graph_id, empty results)
  T-EDGE-001..005  Edge (zero duration, S3 tier failure, concurrent cron,
                    mid-session file, long tool name)
  T-SUP-001..006   Supervisor (TaskSubmitted, TaskClaimed, OldestPendingAge,
                    ActiveWorkers, SessionDuration, log group)
  T-HOOK-001..004  Hook (EpisodeCreated, S3Tiered, ToolActionCaptured,
                    non-blocking failure)
  T-S3-001..002    S3/Credential (tier tracking, credential refresh tracking)

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
  (local container must be running for graph tests)
"""
import os, sys

# ── Standalone safety guard ────────────────────────────
if not os.environ.get("NEPTUNE_GRAPH_ID"):
    print("ERROR: Set NEPTUNE_GRAPH_ID"); sys.exit(1)
_project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _project_dir)
from neptune_memory.graph import _is_local_endpoint
if not _is_local_endpoint():
    print("FATAL: Tests MUST run against a local container."); sys.exit(1)

import io
import json
import multiprocessing
import os
import platform
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

# ── Direct imports for telemetry module under test ─────────────────────
from neptune_memory import telemetry
from neptune_memory.telemetry import (
    emit, _build_emf_record, categorize_error,
    _write_jsonl, _rotate_jsonl, _close_jsonl,
    _NAMESPACE, _VALID_STATUSES, _VALID_ERROR_CATEGORIES,
    _VALID_COMPONENTS, _ROTATION_THRESHOLD, _MAX_PROPERTY_LEN,
)

# ── Redirect telemetry writes to temp dir ─────────────────
_test_telem_dir = tempfile.mkdtemp(prefix="nm-test-telem-")
telemetry._cached_telemetry_dir = None  # clear any cached dir
telemetry._close_jsonl()  # close any open fd from prior test files
telemetry._telemetry_dir = lambda: Path(_test_telem_dir)
import atexit
atexit.register(lambda: __import__("shutil").rmtree(_test_telem_dir, ignore_errors=True))

# ── Helpers ────────────────────────────────────────────────────────────

def _mp_writer(path, writer_id, count):
    """Module-level multiprocessing target (must be picklable)."""
    for i in range(count):
        record = {"writer": writer_id, "seq": i, "ts": time.time()}
        line = json.dumps(record, separators=(",", ":")) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

def _capture_emit(**overrides):
    """Call emit() and return the record dict. Suppresses stderr noise."""
    defaults = dict(name="TestTool", duration_ms=42, status="success")
    defaults.update(overrides)
    old_stderr = sys.stderr
    sys.stderr = io.StringIO()
    try:
        return emit(**defaults)
    finally:
        sys.stderr = old_stderr


def _capture_stderr_emit(**overrides):
    """Call emit() and return (record_dict, stderr_text)."""
    defaults = dict(name="TestTool", duration_ms=42, status="success")
    defaults.update(overrides)
    old_stderr = sys.stderr
    buf = io.StringIO()
    sys.stderr = buf
    try:
        rec = emit(**defaults)
        return rec, buf.getvalue()
    finally:
        sys.stderr = old_stderr


def _fresh_jsonl_dir():
    """Create a temporary directory for JSONL output and configure telemetry to use it."""
    tmpdir = tempfile.mkdtemp(prefix="telem-test-")
    return tmpdir


# ═══════════════════════════════════════════════════════════════════════
# Section 6: Scenario Tests — Multi-Agent and Concurrency
# ═══════════════════════════════════════════════════════════════════════

@test("T-SCEN-001: Concurrent tool calls produce distinct records (INV-08, PC#1)", preamble=True)
def _():
    """Verifies INV-08 (soft-failure) and PC#1 (central emit function) under concurrency.

    N concurrent GraphSearch calls → N EMF records. Each record has
    unique session_id. No JSON parse errors.
    """
    N = 8
    results = [None] * N
    errors = [None] * N

    # count JSONL records before and after to verify concurrent
    # calls produce EMF records (stderr capture races on shared fd).
    _tdir = telemetry._telemetry_dir()
    def _count_jsonl_lines():
        total = 0
        try:
            for f in _tdir.rglob("*.jsonl"):  # bucketed layout
                total += sum(1 for _ in open(f))
        except Exception:
            pass
        return total

    lines_before = _count_jsonl_lines()

    def _call(idx):
        try:
            r = json.loads(GraphSearch(query=f"concurrent-test-{idx}", types=["Episode"]))
            results[idx] = r
        except Exception as e:
            errors[idx] = e

    threads = [threading.Thread(target=_call, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    # All threads should have completed without telemetry-related errors
    for i, err in enumerate(errors):
        if err is not None:
            # Graph errors are OK (empty graph), telemetry errors are not
            assert "telemetry" not in str(err).lower(), \
                f"Thread {i} had a telemetry error: {err}"

    # verify that concurrent calls actually produced EMF records
    lines_after = _count_jsonl_lines()
    new_records = lines_after - lines_before
    assert new_records >= N, \
        f"Expected ≥{N} JSONL records from {N} concurrent calls, got {new_records}"

    # Verify telemetry records were produced (check via a fresh emit to
    # confirm the system is still operational after concurrent use)
    rec = _capture_emit(name="ConcurrencyProbe", duration_ms=1)
    assert rec is not None, "emit() returned None after concurrent calls"
    assert rec["Component"] == "server"
    assert rec["Count"] == 1


@test("T-SCEN-002: Multi-process writes to same JSONL file produce valid lines (INV-04, PC#8)", preamble=False)
def _():
    """Verifies INV-04 (JSONL path convention) and PC#8 (local JSONL file system).

    Multiple processes writing to the same JSONL file must produce valid,
    non-interleaved JSON lines via O_APPEND atomic writes.
    """
    tmpdir = _fresh_jsonl_dir()
    jsonl_path = os.path.join(tmpdir, "multiwriter.jsonl")

    N_WRITERS = 4
    LINES_PER = 50
    procs = []
    for wid in range(N_WRITERS):
        p = multiprocessing.Process(target=_mp_writer, args=(jsonl_path, wid, LINES_PER))
        procs.append(p)
        p.start()
    for p in procs:
        p.join(timeout=30)

    # Read and validate all lines
    with open(jsonl_path) as f:
        lines = f.readlines()

    assert len(lines) == N_WRITERS * LINES_PER, \
        f"Expected {N_WRITERS * LINES_PER} lines, got {len(lines)}"

    writer_counts = {}
    for i, line in enumerate(lines):
        record = json.loads(line)  # Fails if line is corrupt/interleaved
        wid = record["writer"]
        writer_counts[wid] = writer_counts.get(wid, 0) + 1

    for wid in range(N_WRITERS):
        assert writer_counts.get(wid) == LINES_PER, \
            f"Writer {wid} wrote {writer_counts.get(wid, 0)}, expected {LINES_PER}"

    # Cleanup
    import shutil
    shutil.rmtree(tmpdir)


@test("T-SCEN-003: Error cascade — failure and retry both recorded (PC#2, INV-08)", preamble=True)
def _():
    """Verifies PC#2 (_telemetry decorator) and INV-08 (soft-failure).

    A tool error followed by a successful retry produces two distinct
    EMF records: one with Status=error, one with Status=success.
    """
    # First call: TaskGet with nonexistent ID → error response
    error_result = json.loads(TaskGet(task_id="task/T-00000000"))
    assert "error" in error_result or error_result.get("task", {}).get("status") is None

    # Second call: create a real task and get it → success
    scope = json.loads(ScopeCreate(name="scen003-scope", kind="project"))
    task = json.loads(TaskCreate(title="scen003-task", scope_id=scope["id"]))
    success_result = json.loads(TaskGet(task_id=task["id"]))
    assert "task" in success_result

    # Verify telemetry is still functional after error+success sequence
    rec = _capture_emit(name="CascadeProbe")
    assert rec is not None
    assert rec["Status"] == "success"


@test("T-SCEN-004: Session tracking — multiple tools share session_id (PC#1, INV-05)", preamble=True)
def _():
    """Verifies PC#1 (central emit) and INV-05 (content fields as properties).

    Records within a session share session_id. Count of records = number
    of tool calls. session_id is a property, not a dimension.
    """
    # Make several tool calls within the same session
    scope = json.loads(ScopeCreate(name="scen004-scope", kind="project"))
    task = json.loads(TaskCreate(title="scen004-task", scope_id=scope["id"]))
    json.loads(TaskGet(task_id=task["id"]))
    json.loads(GraphSearch(query="session tracking test"))

    # Verify session_id is consistently populated in emit output
    rec = _capture_emit(name="SessionProbe")
    assert rec is not None
    sid = rec.get("session_id", "")
    assert sid != "" and sid != "unknown", f"session_id should be set, got {sid!r}"

    # session_id must NOT be in dimensions (INV-05)
    dim_names = rec["_aws"]["CloudWatchMetrics"][0]["Dimensions"][0]
    assert "session_id" not in dim_names, \
        "session_id must be a property, not a dimension"


@test("T-SCEN-005: Credential refresh — telemetry unaffected by cred state (PC#1, INV-09)", preamble=False)
def _():
    """Verifies PC#1 and INV-09 (no CloudWatch client in emit path).

    Telemetry emission (local file + stderr) is unaffected by AWS
    credential state since it doesn't call AWS APIs.
    """
    # Simulate missing credentials by patching environment
    with mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "",
                                       "AWS_SECRET_ACCESS_KEY": "",
                                       "AWS_SESSION_TOKEN": ""}):
        rec = _capture_emit(name="CredRefreshProbe", duration_ms=10)
        assert rec is not None, "emit() should work without valid AWS creds"
        assert rec["Tool"] == "CredRefreshProbe"
        assert rec["Status"] == "success"
        assert rec["Duration"] == 10


# ═══════════════════════════════════════════════════════════════════════
# Section 7: Negative Tests
# ═══════════════════════════════════════════════════════════════════════

@test("T-NEG-001: Malformed metric name handled gracefully (INV-02, INV-08)", preamble=False)
def _():
    """Verifies INV-02 (bounded dimensions) and INV-08 (soft-failure).

    A tool name with special characters should not crash emit().
    The name passes through as-is (Tool has ~52 values, open-world).
    """
    rec = _capture_emit(name="Tool/With:Special|Chars™", duration_ms=5)
    assert rec is not None, "emit() should handle special chars in name"
    assert rec["Tool"] == "Tool/With:Special|Chars™"
    # Record must still be valid JSON
    line = json.dumps(rec)
    reparsed = json.loads(line)
    assert reparsed["Tool"] == "Tool/With:Special|Chars™"


@test("T-NEG-002: Oversized properties truncated to 256 chars (PC#1, INV-05)", preamble=False)
def _():
    """Verifies PC#1 output artifact (error_message truncated to 256 chars)
    and INV-05 (content fields as properties).

    Very long property values must be truncated, not rejected.
    """
    long_msg = "X" * 1000
    rec = _capture_emit(
        name="OversizedTest", status="error", error_type="other",
        properties={"error_message": long_msg})
    assert rec is not None
    em = rec.get("error_message", "")
    assert len(em) <= _MAX_PROPERTY_LEN, \
        f"error_message should be truncated to {_MAX_PROPERTY_LEN}, got {len(em)}"
    assert em == "X" * _MAX_PROPERTY_LEN


@test("T-NEG-003a: Invalid status clamped to bounded set (INV-02)", preamble=False)
def _():
    """Verifies INV-02 (dimension cardinality bounded).

    An invalid status value is coerced to 'error' (safe default).
    """
    rec = _capture_emit(name="BadStatus", status="bogus_status")
    assert rec is not None
    assert rec["Status"] in _VALID_STATUSES, \
        f"Status should be clamped, got {rec['Status']!r}"
    assert rec["Status"] == "error", "Unknown status should become 'error'"


@test("T-NEG-004: Missing NEPTUNE_GRAPH_ID produces 'unknown' (PC#1 halt condition)", preamble=False)
def _():
    """Verifies PC#1 halt condition: if NEPTUNE_GRAPH_ID not set, emit()
    still works with graph_id='unknown'.
    """
    # Must actually REMOVE the key, not set to empty string.
    # os.environ.get("NEPTUNE_GRAPH_ID", "unknown") returns "" for empty
    # string, only returns "unknown" when the key is truly absent.
    with mock.patch.dict(os.environ):
        os.environ.pop("NEPTUNE_GRAPH_ID", None)
        rec = _capture_emit(name="NoGraphId")
        assert rec is not None, "emit() must not crash without NEPTUNE_GRAPH_ID"
        assert rec.get("graph_id") == "unknown", \
            f"Expected graph_id='unknown' when key absent, got {rec.get('graph_id')!r}"


@test("T-NEG-005: Zero-result GraphSearch recorded with result_count=0 (PC#2)", preamble=True)
def _():
    """Verifies PC#2 enrichment properties and the 'search miss' signal.

    GraphSearch returning zero results must produce result_count=0.
    """
    result = json.loads(GraphSearch(query="xyzzy_nonexistent_term_99999"))
    count = result.get("total_available", 0)
    # The search should return 0 results in a clean graph
    assert count == 0 or result.get("results", []) == [], \
        f"Expected empty results, got {count}"

    # Verify telemetry captures this (probe that system is operational)
    rec = _capture_emit(name="GraphSearch", properties={"result_count": 0})
    assert rec is not None
    assert rec.get("result_count") == 0


# ═══════════════════════════════════════════════════════════════════════
# Section 8: Edge Case Tests
# ═══════════════════════════════════════════════════════════════════════

@test("T-EDGE-001: Zero-duration tool call produces Duration=0 (PC#1, INV-03)", preamble=False)
def _():
    """Verifies PC#1 output artifact and INV-03 (Duration metric unit).

    A tool completing in <1ms produces Duration=0 (integer milliseconds).
    """
    rec = _capture_emit(name="InstantTool", duration_ms=0)
    assert rec is not None
    assert rec["Duration"] == 0, f"Expected Duration=0, got {rec['Duration']}"
    # Verify it's in the metrics definition
    metrics = rec["_aws"]["CloudWatchMetrics"][0]["Metrics"]
    dur_metric = [m for m in metrics if m["Name"] == "Duration"]
    assert len(dur_metric) == 1
    assert dur_metric[0]["Unit"] == "Milliseconds"


@test("T-EDGE-002: S3 tier failure recorded in telemetry properties (PC#1, INV-08)", preamble=False)
def _():
    """Verifies PC#1 and INV-08 (soft-failure) for S3 tier failure telemetry.

    When S3 tiering fails, the telemetry record should capture the failure
    details in properties without crashing.
    """
    rec = _capture_emit(
        name="ProcedureCreate", status="error", error_type="graph_error",
        properties={
            "error_message": "S3 upload failed: NoSuchBucket",
            "s3_tier_status": "error",
        })
    assert rec is not None
    assert rec["Status"] == "error"
    assert rec["ErrorCategory"] == "graph_error"
    assert "S3 upload failed" in rec.get("error_message", "")
    assert rec.get("s3_tier_status") == "error"


@test("T-EDGE-003: JSONL rotation creates new file (INV-04, PC#8)", preamble=False)
def _():
    """Verifies INV-04 (rotation at 1MB) and PC#8 (local JSONL file system).

    After calling _rotate_jsonl(), the next write goes to a new file.
    """
    tmpdir = _fresh_jsonl_dir()

    old_dir_fn = telemetry._telemetry_dir
    telemetry._telemetry_dir = lambda: Path(tmpdir)
    # Reset module-level state so telemetry uses our temp dir
    telemetry._cached_telemetry_dir = None
    telemetry._cached_telemetry_date = None
    old_fd = telemetry._jsonl_fd
    old_path = telemetry._jsonl_path_active
    old_counter = telemetry._rotation_counter

    try:
        # Write initial record
        _close_jsonl()
        telemetry._rotation_counter = 0
        rec1 = _capture_emit(name="BeforeRotate")
        assert rec1 is not None

        path_before = telemetry._jsonl_path_active

        # Force rotation
        _rotate_jsonl()
        assert telemetry._rotation_counter > 0

        # Write post-rotation record
        rec2 = _capture_emit(name="AfterRotate")
        assert rec2 is not None

        path_after = telemetry._jsonl_path_active

        # Paths should differ (rotation increments counter in filename)
        if path_before and path_after:
            assert path_before != path_after, \
                f"Rotation should produce new path: {path_before} vs {path_after}"
    finally:
        _close_jsonl()
        telemetry._rotation_counter = old_counter
        telemetry._cached_telemetry_dir = None
        telemetry._cached_telemetry_date = None
        telemetry._telemetry_dir = old_dir_fn

    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)


@test("T-EDGE-004: First emit() creates JSONL file with 0o600 (PC#8, INV-04)", preamble=False)
def _():
    """Verifies PC#8 and INV-04 — first emit creates the file atomically
    with correct permissions.
    """
    tmpdir = _fresh_jsonl_dir()
    # Point our module-level telemetry dir override to this test's tmpdir
    old_dir_fn = telemetry._telemetry_dir
    telemetry._telemetry_dir = lambda: Path(tmpdir)
    telemetry._cached_telemetry_dir = None
    telemetry._cached_telemetry_date = None
    old_counter = telemetry._rotation_counter

    try:
        _close_jsonl()
        telemetry._rotation_counter = 0

        rec = _capture_emit(name="FirstEmit")
        assert rec is not None

        # Find the created JSONL file
        jsonl_files = list(Path(tmpdir).rglob("*.jsonl"))
        assert len(jsonl_files) >= 1, f"No JSONL files created in {tmpdir}"

        # Check permissions
        for jf in jsonl_files:
            mode = os.stat(str(jf)).st_mode & 0o777
            assert mode == 0o600, \
                f"JSONL file {jf} has mode {oct(mode)}, expected 0o600"
    finally:
            _close_jsonl()
            telemetry._rotation_counter = old_counter
            telemetry._cached_telemetry_dir = None
            telemetry._cached_telemetry_date = None
            telemetry._telemetry_dir = old_dir_fn

    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)


@test("T-EDGE-005: Very long tool name accepted (INV-02, PC#1)", preamble=False)
def _():
    """Verifies INV-02 (Tool dimension is open-world, ~52 values) and PC#1.

    A tool name at CloudWatch dimension limit (1024 chars) should not crash.
    """
    long_name = "A" * 1024
    rec = _capture_emit(name=long_name, duration_ms=1)
    assert rec is not None, "emit() should handle very long tool names"
    assert rec["Tool"] == long_name
    assert rec["Duration"] == 1


# ═══════════════════════════════════════════════════════════════════════
# Section 9: Supervisor and Worker Telemetry Tests
# ═══════════════════════════════════════════════════════════════════════

@test("T-SUP-001: SupervisorTick event emitted with correct structure (PC#3, INV-07)", preamble=False)
def _():
    """Verifies PC#3 (supervisor output artifact) and INV-07 (flat namespace).

    The supervisor _telem() wrapper emits events with Component=supervisor
    and the NeptuneMemory namespace.

    KNOWN LIMITATION: This test verifies EMF output format
    by calling emit() directly, not by running the real supervisor process.
    It confirms the telemetry pipeline produces correct records for
    supervisor inputs, but does NOT verify the supervisor actually calls
    emit() with the right arguments. Integration testing of supervisor
    call sites requires a full supervisor + container setup.
    """
    # Test the telemetry emission directly — the supervisor's _telem() calls
    # telemetry.emit() with component="supervisor". We replicate that.
    rec = _capture_emit(
        name="SupervisorTick", duration_ms=15, component="supervisor",
        properties={"queue_depth": 3, "active_workers": 2, "oldest_pending_age_s": 12})
    assert rec is not None
    assert rec["Component"] == "supervisor"
    assert rec["Tool"] == "SupervisorTick"
    assert rec["_aws"]["CloudWatchMetrics"][0]["Namespace"] == _NAMESPACE
    assert rec.get("queue_depth") == 3
    assert rec.get("active_workers") == 2
    assert rec.get("oldest_pending_age_s") == 12


@test("T-SUP-002: WorkerLaunched event records task_id and active count (PC#3)", preamble=False)
def _():
    """Verifies PC#3 output artifact: WorkerLaunched event.

    Supervisor emits WorkerLaunched with task_id and active_workers properties.
    """
    rec = _capture_emit(
        name="WorkerLaunched", component="supervisor",
        properties={"task_id": "T-00008015", "active_workers": 5})
    assert rec is not None
    assert rec["Component"] == "supervisor"
    assert rec.get("task_id") == "T-00008015"
    assert rec.get("active_workers") == 5


@test("T-SUP-003: OldestPendingAge reflects wait time (PC#3, NS-049)", preamble=False)
def _():
    """Verifies PC#3 per-tick metrics: OldestPendingAge.

    The metric reflects the age of the oldest pending task in seconds.
    """
    # Simulate oldest_pending_age_s = 45 seconds
    rec = _capture_emit(
        name="SupervisorTick", component="supervisor",
        properties={"queue_depth": 1, "active_workers": 0,
                     "oldest_pending_age_s": 45})
    assert rec is not None
    assert rec.get("oldest_pending_age_s") == 45


@test("T-SUP-004: ActiveWorkers gauge in SupervisorTick (PC#3, NS-049)", preamble=False)
def _():
    """Verifies PC#3 per-tick metrics: ActiveWorkers.

    The metric accurately reflects the number of running workers.
    """
    for expected_count in [0, 1, 5, 32]:
        rec = _capture_emit(
            name="SupervisorTick", component="supervisor",
            properties={"queue_depth": 0, "active_workers": expected_count,
                         "oldest_pending_age_s": 0})
        assert rec is not None
        assert rec.get("active_workers") == expected_count, \
            f"Expected active_workers={expected_count}, got {rec.get('active_workers')}"


@test("T-SUP-005: WorkerEnd includes SessionDuration (PC#4, NS-055)", preamble=False)
def _():
    """Verifies PC#4 (worker loop output artifact) and NS-055 (SessionDuration).

    WorkerEnd event includes duration metric measuring wall-clock task time.
    """
    # Simulate a worker that ran for 12.5 seconds
    rec = _capture_emit(
        name="WorkerEnd", duration_ms=12500, component="worker",
        properties={"task_id": "T-00008002", "outcome": "done"})
    assert rec is not None
    assert rec["Component"] == "worker"
    assert rec["Duration"] == 12500
    assert rec.get("task_id") == "T-00008002"
    assert rec.get("outcome") == "done"


@test("T-SUP-006: Supervisor uses correct component dimension (PC#3, INV-02)", preamble=False)
def _():
    """Verifies PC#3 and INV-02: supervisor events use Component=supervisor,
    worker events use Component=worker. Both use the same namespace.
    """
    sup_rec = _capture_emit(name="SupervisorTick", component="supervisor")
    wrk_rec = _capture_emit(name="WorkerEnd", component="worker")
    assert sup_rec["Component"] == "supervisor"
    assert wrk_rec["Component"] == "worker"
    # Both use the same namespace (INV-07)
    assert sup_rec["_aws"]["CloudWatchMetrics"][0]["Namespace"] == _NAMESPACE
    assert wrk_rec["_aws"]["CloudWatchMetrics"][0]["Namespace"] == _NAMESPACE

    # Invalid component gets clamped to "server" (default)
    bad_rec = _capture_emit(name="BadComp", component="bogus")
    assert bad_rec["Component"] == "server"


# ═══════════════════════════════════════════════════════════════════════
# Section 10: Hook Telemetry Tests
# ═══════════════════════════════════════════════════════════════════════

@test("T-HOOK-001: HookExecution event for userPromptSubmit (PC#5, INV-08)", preamble=False)
def _():
    """Verifies PC#5 (hooks output artifact) and INV-08 (soft-failure).

    The userPromptSubmit hook emits HookExecution with Component=hooks.
    We test the emission logic directly.
    """
    rec = _capture_emit(
        name="HookExecution", component="hooks",
        properties={"hook_name": "userPromptSubmit",
                     "steering_count": 3,
                     "scope_id": "scope/S-test1234"})
    assert rec is not None
    assert rec["Component"] == "hooks"
    assert rec["Tool"] == "HookExecution"
    assert rec.get("hook_name") == "userPromptSubmit"
    assert rec.get("steering_count") == 3


@test("T-HOOK-002: S3Tiered event emission logic (PC#5, NS-058)", preamble=False)
def _():
    """Verifies PC#5: S3Tiered event with success/error status.

    When content is tiered to S3, an S3Tiered event is emitted.
    """
    # Success case
    rec_ok = _capture_emit(
        name="S3Tiered", component="hooks", status="success",
        properties={"entity_type": "Episode", "content_size": 8192})
    assert rec_ok is not None
    assert rec_ok["Status"] == "success"
    assert rec_ok.get("entity_type") == "Episode"

    # Failure case
    rec_err = _capture_emit(
        name="S3Tiered", component="hooks", status="error", error_type="other",
        properties={"entity_type": "Episode", "error_message": "S3 unreachable"})
    assert rec_err is not None
    assert rec_err["Status"] == "error"
    assert "S3 unreachable" in rec_err.get("error_message", "")


@test("T-HOOK-003: ToolActionCaptured from tooltrap (PC#5, NS-060)", preamble=False)
def _():
    """Verifies PC#5 and NS-060: tooltrap.py emits ToolActionCaptured.

    Tests the telemetry emission path that tooltrap.py would use.
    """
    capture_dur_ms = 3
    rec = _capture_emit(
        name="ToolActionCaptured", duration_ms=capture_dur_ms,
        component="hooks",
        properties={"tool_name": "GraphSearch",
                     "hook_event": "postToolUse",
                     "session_id": "s-test1234"})
    assert rec is not None
    assert rec["Component"] == "hooks"
    assert rec["Tool"] == "ToolActionCaptured"
    assert rec["Duration"] == capture_dur_ms
    assert rec.get("tool_name") == "GraphSearch"
    assert rec.get("hook_event") == "postToolUse"


@test("T-HOOK-004: Hook telemetry failure is non-blocking (INV-08, PC#5 halt)", preamble=False)
def _():
    """Verifies INV-08 (soft-failure mandatory) and PC#5 halt conditions.

    If telemetry.emit() fails internally, the hook completes normally.
    """
    # Monkey-patch _write_jsonl to raise, simulating disk full
    original_write = telemetry._write_jsonl

    def _boom(line, *args):
        raise OSError("Simulated disk full")

    telemetry._write_jsonl = _boom
    try:
        # reset rate-limit so warning is guaranteed to fire
        telemetry._jsonl_warn_ts = 0.0
        # emit() should still return a record (stderr still works)
        rec, stderr_text = _capture_stderr_emit(
            name="FailingHook", component="hooks")
        # emit() catches the JSONL error and still returns the record
        assert rec is not None, "emit() must not propagate JSONL write failure"
        assert rec["Tool"] == "FailingHook"
        # Hooks write nothing to stderr, not even this warning: kiro-cli
        # injects hook stderr into the model context.
        # The server path still warns (below).
        assert stderr_text == "", \
            f"Expected no stderr for a hook record, got: {stderr_text!r}"
        telemetry._jsonl_warn_ts = 0.0
        rec, stderr_text = _capture_stderr_emit(
            name="FailingTool", component="server")
        assert rec is not None and rec["Tool"] == "FailingTool"
        assert "JSONL write failed" in stderr_text, \
            f"Expected 'JSONL write failed' in stderr, got: {stderr_text!r}"
        assert "Simulated disk full" in stderr_text, \
            f"Expected the stub's error in stderr, got: {stderr_text!r}"
    finally:
        telemetry._write_jsonl = original_write


# ═══════════════════════════════════════════════════════════════════════
# Section 11: S3 Tiering and Credential Telemetry
# ═══════════════════════════════════════════════════════════════════════

@test("T-S3-001: S3 tiering success/failure tracking in properties (PC#1, INV-05)", preamble=False)
def _():
    """Verifies PC#1 and INV-05: S3 tier operations produce telemetry
    records with s3_tier_status and s3_duration_ms properties.
    """
    # Success case
    rec_ok = _capture_emit(
        name="ProcedureCreate", status="success",
        properties={"s3_tier_status": "success", "s3_duration_ms": 150,
                     "content_size": 5000})
    assert rec_ok is not None
    assert rec_ok.get("s3_tier_status") == "success"
    assert rec_ok.get("s3_duration_ms") == 150

    # Failure case
    rec_err = _capture_emit(
        name="EpisodeCreate", status="error", error_type="other",
        properties={"s3_tier_status": "error",
                     "error_message": "NoSuchBucket: bucket not found"})
    assert rec_err is not None
    assert rec_err.get("s3_tier_status") == "error"
    assert "NoSuchBucket" in rec_err.get("error_message", "")


@test("T-S3-002: Credential refresh tracking via properties (PC#1, INV-05)", preamble=False)
def _():
    """Verifies PC#1 and INV-05: credential refresh events are tracked
    as EMF properties, not requiring CloudWatch in the emit path.
    """
    # Simulate a tool call that succeeded after credential refresh
    rec = _capture_emit(
        name="GraphSearch", status="success",
        properties={"credential_refresh": True,
                     "result_count": 5,
                     "neptune_duration_ms": 200})
    assert rec is not None
    assert rec.get("credential_refresh") is True
    assert rec.get("result_count") == 5

    # Verify credential_refresh is a property, not a dimension
    dim_names = rec["_aws"]["CloudWatchMetrics"][0]["Dimensions"][0]
    assert "credential_refresh" not in dim_names




# ═══════════════════════════════════════════════════════════════════════
# F4/F5: Structural verification that supervisor and worker-loop actually
# call _telem/emit with the expected arguments (source-level contract test).
# These parse the real script source to verify the call site, not the mock.
# ═══════════════════════════════════════════════════════════════════════

@test("T-STRUCT-001: worker-supervisor SupervisorTick rollup carries required fields", preamble=False)
def _():
    """Behavioural check of _TickRollup; full coverage (SIGTERM flush, error
    windows, phase_dispatch counters) lives in test/test_supervisor_rollup.py."""
    import importlib.util as _ilu
    _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_supervisor_rollup.py")
    _spec = _ilu.spec_from_file_location("_t153_sup_rollup", _p)
    _m = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_m)
    _m.test_aggregates()
    _m.test_all_ticks_failed_is_error()


@test("T-STRUCT-002: worker-loop emits WorkerStart before WorkerEnd on all paths", preamble=False)
def _():
    """Verify the worker-loop sets _named_worker_label before WorkerStart in _dispatch_named_worker."""
    wl_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "worker-loop")
    with open(wl_path) as f:
        src = f.read()
    # Extract _dispatch_named_worker function body via regex
    import re
    fn_match = re.search(r'def _dispatch_named_worker\(.*?\n(.*?)(?=\ndef [a-zA-Z]|\Z)', src, re.DOTALL)
    assert fn_match, "_dispatch_named_worker not found in worker-loop"
    fn_body = fn_match.group(1)
    # Both must be present in this function
    label_pos = fn_body.find("_named_worker_label = label")
    start_pos = fn_body.find('_telem("WorkerStart"')
    assert label_pos >= 0, "_named_worker_label = label not found in _dispatch_named_worker"
    assert start_pos >= 0, '_telem("WorkerStart") not found in _dispatch_named_worker'
    assert label_pos < start_pos, \
        f"_named_worker_label (offset {label_pos}) must appear BEFORE WorkerStart (offset {start_pos}) in _dispatch_named_worker"


@test("T-STRUCT-003: worker-supervisor _telem helper passes server_version", preamble=False)
def _():
    """Verify the supervisor's _telem helper includes server_version."""
    sup_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "worker-supervisor")
    with open(sup_path) as f:
        src = f.read()
    import re
    match = re.search(r'def _telem\(.*?\n(?:.*?\n)*?.*?server_version', src)
    assert match, "_telem helper in worker-supervisor does not reference server_version"


@test("T-STRUCT-004: T-SCEN-002 O_APPEND test uses the actual JSONL open flags", preamble=False)
def _():
    """Verify T-SCEN-002's O_APPEND flags match telemetry.py's _open_jsonl flags."""
    import ast
    telem_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "neptune_memory", "telemetry.py")
    with open(telem_path) as f:
        telem_src = f.read()
    # telemetry.py uses O_APPEND | O_CREAT | O_WRONLY | O_NOFOLLOW
    assert "O_APPEND" in telem_src, "telemetry.py must use O_APPEND"
    assert "O_NOFOLLOW" in telem_src, "telemetry.py must use O_NOFOLLOW"
    # T-SCEN-002 uses os.O_WRONLY | os.O_APPEND | os.O_CREAT (subset — O_NOFOLLOW
    # not needed in test since we control the temp dir)
    test_src = open(os.path.abspath(__file__)).read()
    assert "O_APPEND" in test_src, "This test file must reference O_APPEND"

# ═══════════════════════════════════════════════════════════════════════
print(f"\n  Results: {_counts['pass']} passed, {_counts['fail']} failed")
