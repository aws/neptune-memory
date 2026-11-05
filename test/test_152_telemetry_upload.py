#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the cron uploader (bin/telemetry-upload).

Tests T-CRON-001 through T-CRON-006 from the telemetry test specification.
Verifies cursor-based JSONL reading, PutLogEvents batching, error handling
for missing CloudWatch permissions and expired credentials, log group
creation, and log stream naming convention.

Requirements: PC#7 (cron uploader contract), INV-11, NS-072 through NS-074
Design doc: features/telemetry-design.md
Formal spec: features/telemetry-formal-spec.md

These are pure unit tests — the CloudWatch client is mocked via
unittest.mock. No graph container required.
"""

from __future__ import annotations

import importlib.util
import importlib.machinery
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

# ── Local-endpoint guard ──────────────────────────────────────────────────
# These tests are pure unit tests (no graph), but we include the standard
# guard so the file is safe to invoke standalone.
if not os.environ.get("NEPTUNE_GRAPH_ID"):
    print("ERROR: Set NEPTUNE_GRAPH_ID to your test graph. See test/README.md")
    sys.exit(1)
_project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _project_dir)
from neptune_memory.graph import _is_local_endpoint
if not _is_local_endpoint():
    _ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    print("FATAL: Tests MUST run against a local container.")
    print(f"  NEPTUNE_ANALYTICS_ENDPOINT_URL={_ep!r}")
    sys.exit(1)

# ── Import the script under test via importlib ────────────────────────────
# bin/telemetry-upload is a script (no .py extension), not a module.
# spec_from_file_location needs an explicit loader for extensionless files.
_script_path = os.path.join(_project_dir, "bin", "telemetry-upload")
_loader = importlib.machinery.SourceFileLoader("telemetry_upload", _script_path)
_spec = importlib.util.spec_from_file_location(
    "telemetry_upload", _script_path, loader=_loader,
)
_tu = importlib.util.module_from_spec(_spec)
# Prevent the script from running main() on import
_original_name = None
_spec.loader.exec_module(_tu)

# Import harness for the @test decorator and counters
from test.harness import test, _counts


# ── Helpers ───────────────────────────────────────────────────────────────

def _make_emf_record(
    tool: str = "GraphSearch",
    component: str = "server",
    status: str = "success",
    ts_ms: int | None = None,
    graph_id: str = "g-test123",
) -> dict:
    """Create a minimal but valid EMF JSON record for testing."""
    if ts_ms is None:
        ts_ms = int(time.time() * 1000)
    return {
        "_aws": {
            "Timestamp": ts_ms,
            "CloudWatchMetrics": [{
                "Namespace": "NeptuneMemory",
                "Dimensions": [["Component", "Tool", "Status"]],
                "Metrics": [
                    {"Name": "Duration", "Unit": "Milliseconds"},
                    {"Name": "Count", "Unit": "Count"},
                ],
            }],
        },
        "Component": component,
        "Tool": tool,
        "Status": status,
        "Duration": 42,
        "Count": 1,
        "graph_id": graph_id,
        "session_id": "s-test-session",
    }


def _write_jsonl(path: Path, records: list[dict]) -> None:
    """Write records as JSONL to path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _make_client_error(error_code: str, message: str = "test error") -> Exception:
    """Create a botocore-style ClientError with the given error code."""
    from botocore.exceptions import ClientError
    return ClientError(
        {"Error": {"Code": error_code, "Message": message}},
        "PutLogEvents",
    )


# ── Tests ─────────────────────────────────────────────────────────────────

@test("T-CRON-001: cursor-based JSONL reading — process 5 lines, then only 3 new", preamble=False)
def _():
    """PC#7, NS-072: Cursor tracks byte offset; incremental reads process only new lines."""
    with tempfile.TemporaryDirectory() as tmpdir:
        jsonl_path = Path(tmpdir) / "g-test" / "user" / "host" / "2026-09-23" / "session.jsonl"

        # Write 5 initial records
        initial_records = [_make_emf_record(tool=f"Tool{i}") for i in range(5)]
        _write_jsonl(jsonl_path, initial_records)

        # Read from offset 0 — should get all 5
        lines1, offset1 = _tu._read_new_lines(jsonl_path, 0)
        assert len(lines1) == 5, f"Expected 5 lines, got {len(lines1)}"
        assert offset1 > 0, f"Offset should have advanced, got {offset1}"

        # Verify each line is valid JSON
        for line in lines1:
            parsed = json.loads(line)
            assert "Tool" in parsed, f"Missing Tool in parsed record: {parsed}"

        # Write 3 more records
        new_records = [_make_emf_record(tool=f"NewTool{i}") for i in range(3)]
        _write_jsonl(jsonl_path, new_records)

        # Read from the saved offset — should get only the 3 new lines
        lines2, offset2 = _tu._read_new_lines(jsonl_path, offset1)
        assert len(lines2) == 3, f"Expected 3 new lines, got {len(lines2)}"
        assert offset2 > offset1, f"Offset should have advanced: {offset2} > {offset1}"

        # Verify the new lines are the expected tools
        new_tool_names = [json.loads(l)["Tool"] for l in lines2]
        assert new_tool_names == ["NewTool0", "NewTool1", "NewTool2"], \
            f"Unexpected tool names: {new_tool_names}"

        # Verify cursor persistence round-trip
        cursor_state = {str(jsonl_path.resolve()): offset1}
        cursor_file = Path(tmpdir) / "upload-cursors.json"

        # Test _save_cursors and _load_cursors with overridden path
        with mock.patch.object(_tu, "_cursor_path", return_value=cursor_file):
            _tu._save_cursors(cursor_state)
            loaded = _tu._load_cursors()
            assert loaded == cursor_state, f"Cursor round-trip failed: {loaded} != {cursor_state}"


@test("T-CRON-002: PutLogEvents batching — 50 small → 1 call, 15000 → multiple", preamble=False)
def _():
    """PC#7, NS-072, NS-073: Batches respect CloudWatch limits (1MB, 10K events)."""
    # Test 1: 50 small records should fit in 1 batch
    records_50 = [(_make_emf_record(tool=f"T{i}"), json.dumps(_make_emf_record(tool=f"T{i}")))
                  for i in range(50)]
    batches_50 = _tu._build_batches(records_50)

    total_batches_50 = sum(len(bl) for bl in batches_50.values())
    assert total_batches_50 == 1, \
        f"50 small records should produce 1 batch, got {total_batches_50}"

    # Verify all 50 events are in the single batch
    total_events_50 = sum(len(b) for bl in batches_50.values() for b in bl)
    assert total_events_50 == 50, f"Expected 50 events, got {total_events_50}"

    # Test 2: 15,000 records must produce multiple batches (10K limit per batch)
    records_15k = []
    for i in range(15_000):
        rec = _make_emf_record(tool=f"T{i % 52}")
        records_15k.append((rec, json.dumps(rec)))

    batches_15k = _tu._build_batches(records_15k)
    total_batches_15k = sum(len(bl) for bl in batches_15k.values())
    assert total_batches_15k >= 2, \
        f"15,000 records should produce ≥2 batches, got {total_batches_15k}"

    # Verify no single batch exceeds the 10K event limit
    for (group, stream), batch_list in batches_15k.items():
        for batch in batch_list:
            assert len(batch) <= _tu._MAX_BATCH_EVENTS, \
                f"Batch for {group}/{stream} has {len(batch)} events > {_tu._MAX_BATCH_EVENTS}"

    # Verify total events is 15,000 (none dropped)
    total_events_15k = sum(len(b) for bl in batches_15k.values() for b in bl)
    assert total_events_15k == 15_000, f"Expected 15000 events, got {total_events_15k}"


@test("T-CRON-003: transient failure (AccessDeniedException on PutLogEvents) → warn, exit 0, cursor NOT advanced (retry next cycle)", preamble=False)
def _():
    """PC#7, NS-074: On transient failure (AccessDeniedException on
    PutLogEvents), uploader warns, does not crash, does NOT advance cursor —
    records retry next cycle. Note: AccessDenied on create_log_group is treated
    as "may already exist" does NOT block delivery."""
    with tempfile.TemporaryDirectory() as tmpdir:
        jsonl_path = Path(tmpdir) / "g-test" / "user" / "host" / "2026-09-23" / "session.jsonl"
        cursor_file = Path(tmpdir) / "upload-cursors.json"

        # Write 5 records
        records = [_make_emf_record(tool=f"Tool{i}") for i in range(5)]
        _write_jsonl(jsonl_path, records)

        # Mock CloudWatch client: log group/stream succeed, PutLogEvents fails with AccessDenied
        mock_client = mock.MagicMock()
        mock_client.create_log_group.side_effect = _make_client_error("ResourceAlreadyExistsException")
        mock_client.create_log_stream.side_effect = _make_client_error("ResourceAlreadyExistsException")
        mock_client.put_log_events.side_effect = _make_client_error(
            "AccessDeniedException", "Missing logs:PutLogEvents permission"
        )

        with mock.patch.object(_tu, "_telemetry_base", return_value=Path(tmpdir)), \
             mock.patch.object(_tu, "_cursor_path", return_value=cursor_file):
            uploader = _tu.CloudWatchUploader()
            uploader._client = mock_client

            # Seed cursor at 0 so the post-run assertion is non-vacuous.
            # Without seeding, the cursor file may not contain our path at all,
            # making "if abs_path in loaded_cursors" always False.
            abs_path = str(jsonl_path.resolve())
            cursor_file.write_text(json.dumps({abs_path: 0}))

            # Patch CloudWatchUploader constructor in the run() path
            with mock.patch.object(_tu, "CloudWatchUploader", return_value=uploader):
                exit_code = _tu.run()

        # Exit code should be 0 — not a crash/exception (NS-074)
        assert exit_code == 0, f"Expected exit code 0 on delivery failure (NS-074), got {exit_code}"

        # PutLogEvents was attempted
        assert mock_client.put_log_events.called, "PutLogEvents should have been called"

        # Cursor MUST NOT have advanced for the failed file (transient failure)
        loaded_cursors = json.loads(cursor_file.read_text())
        assert abs_path in loaded_cursors, f"Cursor entry missing for {abs_path}"
        assert loaded_cursors[abs_path] == 0, \
            f"Cursor should not advance on transient failure: got {loaded_cursors[abs_path]}"


@test("T-CRON-004: survives expired credentials — ExpiredTokenException → warn, exit 0", preamble=False)
def _():
    """PC#7, NS-074: On ExpiredTokenException, uploader warns, skips batch, exits cleanly."""
    with tempfile.TemporaryDirectory() as tmpdir:
        jsonl_path = Path(tmpdir) / "g-test" / "user" / "host" / "2026-09-23" / "session.jsonl"
        cursor_file = Path(tmpdir) / "upload-cursors.json"

        # Write records
        records = [_make_emf_record(tool=f"Tool{i}") for i in range(3)]
        _write_jsonl(jsonl_path, records)

        # Mock CloudWatch client: log group/stream succeed, PutLogEvents fails
        mock_client = mock.MagicMock()
        mock_client.create_log_group.side_effect = _make_client_error("ResourceAlreadyExistsException")
        mock_client.create_log_stream.side_effect = _make_client_error("ResourceAlreadyExistsException")
        mock_client.put_log_events.side_effect = _make_client_error(
            "ExpiredTokenException", "The security token included in the request is expired"
        )

        with mock.patch.object(_tu, "_telemetry_base", return_value=Path(tmpdir)), \
             mock.patch.object(_tu, "_cursor_path", return_value=cursor_file):
            uploader = _tu.CloudWatchUploader()
            uploader._client = mock_client

            # Seed cursor so assertion is non-vacuous
            abs_path = str(jsonl_path.resolve())
            cursor_file.write_text(json.dumps({abs_path: 0}))

            with mock.patch.object(_tu, "CloudWatchUploader", return_value=uploader):
                exit_code = _tu.run()

        # Should not crash — exit 0 per NS-074
        assert exit_code == 0, f"Expected exit code 0 on expired creds (NS-074), got {exit_code}"

        # PutLogEvents was attempted (at least once)
        assert mock_client.put_log_events.called, "PutLogEvents should have been called"

        # Cursor MUST NOT advance on transient failure (retry next cycle)
        loaded = json.loads(cursor_file.read_text())
        assert abs_path in loaded, f"Cursor entry missing for {abs_path}"
        assert loaded[abs_path] == 0, \
            f"Cursor should not advance on expired creds: got {loaded[abs_path]}"


@test("T-CRON-005: creates log group if absent — CreateLogGroup called before PutLogEvents", preamble=False)
def _():
    """PC#7, NS-072: Uploader creates log group when it does not exist, then PutLogEvents succeeds."""
    with tempfile.TemporaryDirectory() as tmpdir:
        jsonl_path = Path(tmpdir) / "g-test" / "user" / "host" / "2026-09-23" / "session.jsonl"
        cursor_file = Path(tmpdir) / "upload-cursors.json"

        # Write records
        records = [_make_emf_record(tool="GraphSearch", component="server")]
        _write_jsonl(jsonl_path, records)

        # Mock client: create_log_group succeeds (new), create_log_stream succeeds,
        # put_log_events succeeds
        mock_client = mock.MagicMock()
        mock_client.create_log_group.return_value = {}  # success — group didn't exist
        mock_client.create_log_stream.return_value = {}
        mock_client.put_log_events.return_value = {"nextSequenceToken": "abc"}

        call_order = []
        original_create_group = mock_client.create_log_group
        original_create_stream = mock_client.create_log_stream
        original_put = mock_client.put_log_events

        def track_create_group(**kwargs):
            call_order.append(("create_log_group", kwargs.get("logGroupName")))
            return original_create_group.return_value

        def track_create_stream(**kwargs):
            call_order.append(("create_log_stream", kwargs.get("logGroupName")))
            return original_create_stream.return_value

        def track_put(**kwargs):
            call_order.append(("put_log_events", kwargs.get("logGroupName")))
            return original_put.return_value

        mock_client.create_log_group.side_effect = track_create_group
        mock_client.create_log_stream.side_effect = track_create_stream
        mock_client.put_log_events.side_effect = track_put

        with mock.patch.object(_tu, "_telemetry_base", return_value=Path(tmpdir)), \
             mock.patch.object(_tu, "_cursor_path", return_value=cursor_file):
            uploader = _tu.CloudWatchUploader()
            uploader._client = mock_client

            with mock.patch.object(_tu, "CloudWatchUploader", return_value=uploader):
                exit_code = _tu.run()

        assert exit_code == 0, f"Expected exit code 0 on success, got {exit_code}"

        # Verify call order: create_log_group BEFORE put_log_events
        op_names = [op for op, _ in call_order]
        assert "create_log_group" in op_names, "CreateLogGroup should have been called"
        assert "put_log_events" in op_names, "PutLogEvents should have been called"

        create_idx = op_names.index("create_log_group")
        put_idx = op_names.index("put_log_events")
        assert create_idx < put_idx, \
            f"CreateLogGroup (idx {create_idx}) must precede PutLogEvents (idx {put_idx})"

        # The log group should be /neptune-memory/mcp-server for Component=server
        group_name = call_order[create_idx][1]
        assert group_name == "/neptune-memory/mcp-server", \
            f"Expected /neptune-memory/mcp-server, got {group_name}"


@test("T-CRON-006: log stream naming convention — {graph_id}/{user}/{YYYY-MM-DD}", preamble=False)
def _():
    """PC#7, NS-072: Log stream name follows {graph_id}/{user}/{YYYY-MM-DD}."""
    # Create a record with known graph_id and timestamp
    ts_ms = 1758729600000  # 2025-09-25T00:00:00Z (approximate, epoch ms)
    record = _make_emf_record(
        tool="TaskCreate",
        component="server",
        ts_ms=ts_ms,
        graph_id="g-mytest123",
    )

    with mock.patch.dict(os.environ, {
        "NEPTUNE_MEMORY_USER_LOGIN": "testuser",
        "NEPTUNE_GRAPH_ID": "g-mytest123",
    }):
        stream_name = _tu._log_stream_name(record)

    # Verify the format: {graph_id}/{user}/{YYYY-MM-DD}
    parts = stream_name.split("/")
    assert len(parts) == 3, f"Expected 3 parts in stream name, got {len(parts)}: {stream_name}"
    assert parts[0] == "g-mytest123", f"graph_id mismatch: {parts[0]}"
    assert parts[1] == "testuser", f"user mismatch: {parts[1]}"
    # Date should be a valid YYYY-MM-DD
    assert len(parts[2]) == 10, f"Date part wrong length: {parts[2]}"
    assert parts[2][4] == "-" and parts[2][7] == "-", \
        f"Date part not YYYY-MM-DD format: {parts[2]}"

    # Verify routing: server component goes to mcp-server log group
    log_group = _tu._route_record(record)
    assert log_group == "/neptune-memory/mcp-server", \
        f"Server component should route to /neptune-memory/mcp-server, got {log_group}"

    # Verify worker component routes to /neptune-memory/worker
    worker_record = _make_emf_record(component="supervisor")
    worker_group = _tu._route_record(worker_record)
    assert worker_group == "/neptune-memory/worker", \
        f"Supervisor component should route to /neptune-memory/worker, got {worker_group}"


@test("T-NEG-003: CloudWatch PutLogEvents throttling — backs off and retries next cycle (NS-073, NS-074)", preamble=False)
def _():
    """Verifies NS-073 (5 req/s rate limit handling) and NS-074 (delivery
    failure = warn, don't crash).

    When PutLogEvents returns ThrottlingException, upload_batch should
    return "transient", the cursor should NOT advance, and run() exits
    cleanly so the next cron cycle retries.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        jsonl_path = Path(tmpdir) / "g-test" / "user" / "host" / "2026-09-23" / "session.jsonl"
        cursor_file = Path(tmpdir) / "upload-cursors.json"

        # Write 5 records
        records = [_make_emf_record(tool=f"Tool{i}") for i in range(5)]
        _write_jsonl(jsonl_path, records)

        # Mock CloudWatch client: log group/stream succeed, PutLogEvents throttles
        mock_client = mock.MagicMock()
        mock_client.create_log_group.side_effect = _make_client_error("ResourceAlreadyExistsException")
        mock_client.create_log_stream.side_effect = _make_client_error("ResourceAlreadyExistsException")
        mock_client.put_log_events.side_effect = _make_client_error(
            "ThrottlingException", "Rate exceeded"
        )

        with mock.patch.object(_tu, "_telemetry_base", return_value=Path(tmpdir)), \
             mock.patch.object(_tu, "_cursor_path", return_value=cursor_file):
            uploader = _tu.CloudWatchUploader()
            uploader._client = mock_client

            # Seed cursor so assertion is non-vacuous
            abs_path = str(jsonl_path.resolve())
            cursor_file.write_text(json.dumps({abs_path: 0}))

            with mock.patch.object(_tu, "CloudWatchUploader", return_value=uploader):
                exit_code = _tu.run()

        # Should not crash — exit 0 per NS-074
        assert exit_code == 0, f"Expected exit code 0 on throttle (NS-074), got {exit_code}"

        # PutLogEvents was attempted
        assert mock_client.put_log_events.called, "PutLogEvents should have been called"

        # Cursor MUST NOT advance (transient failure = retry next cycle)
        loaded = json.loads(cursor_file.read_text())
        assert abs_path in loaded, f"Cursor entry missing for {abs_path}"
        assert loaded[abs_path] == 0, \
            f"Cursor should not advance on throttle: got {loaded[abs_path]}"


@test("T-CRON-007: mixed flat {date}/x.jsonl + bucketed {date}/ab/y.jsonl — discovered, uploaded, cursors per file", preamble=False)
def _():
    """F6: pre-bucket flat files and bucketed files coexist
    in one date dir during rollout; both are discovered and each keeps its own
    cursor across runs."""
    with tempfile.TemporaryDirectory() as tmpdir:
        date_dir = Path(tmpdir) / "g-test" / "user" / "host" / "2026-09-23"
        flat = date_dir / "s-00000001.jsonl"
        bucketed = date_dir / "ab" / "s-ab000002.jsonl"
        bucketed2 = date_dir / "xx" / "unknown.jsonl"
        _write_jsonl(flat, [_make_emf_record(tool=f"Flat{i}") for i in range(2)])
        _write_jsonl(bucketed, [_make_emf_record(tool=f"Bkt{i}") for i in range(3)])
        _write_jsonl(bucketed2, [_make_emf_record(tool="Xx0")])
        cursor_file = Path(tmpdir) / "upload-cursors.json"

        sent = []
        mock_client = mock.MagicMock()
        mock_client.create_log_group.side_effect = _make_client_error("ResourceAlreadyExistsException")
        mock_client.create_log_stream.side_effect = _make_client_error("ResourceAlreadyExistsException")

        def _put(**kw):
            sent.extend(json.loads(e["message"])["Tool"] for e in kw["logEvents"])
            return {}
        mock_client.put_log_events.side_effect = _put

        with mock.patch.object(_tu, "_telemetry_base", return_value=Path(tmpdir)), \
             mock.patch.object(_tu, "_cursor_path", return_value=cursor_file):
            found = {p.resolve() for p in _tu._discover_jsonl_files()}
            want = {flat.resolve(), bucketed.resolve(), bucketed2.resolve()}
            assert found == want, f"discovery mismatch: {found ^ want}"

            uploader = _tu.CloudWatchUploader()
            uploader._client = mock_client
            with mock.patch.object(_tu, "CloudWatchUploader", return_value=uploader):
                assert _tu.run() == 0
                assert sorted(sent) == ["Bkt0", "Bkt1", "Bkt2", "Flat0", "Flat1", "Xx0"], sent
                cur = json.loads(cursor_file.read_text())
                for p in (flat, bucketed, bucketed2):
                    assert cur.get(str(p.resolve())) == p.stat().st_size, (p, cur)

                # Append to one file of each layout; only the new lines go out.
                sent.clear()
                _write_jsonl(flat, [_make_emf_record(tool="Flat2")])
                _write_jsonl(bucketed, [_make_emf_record(tool="Bkt3")])
                assert _tu.run() == 0
                assert sorted(sent) == ["Bkt3", "Flat2"], sent
                cur = json.loads(cursor_file.read_text())
                assert cur[str(flat.resolve())] == flat.stat().st_size
                assert cur[str(bucketed.resolve())] == bucketed.stat().st_size


# ── Runner ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print(f"\ntest_152_telemetry_upload.py — Cron uploader unit tests")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
