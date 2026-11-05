#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for neptune_memory/telemetry.py — EMF formatter, local JSONL writer, error categorization.

These are pure unit tests that exercise the telemetry module in isolation.
No graph operations are performed — the @test decorator is used with preamble=False.

Test IDs:
  T-EMF-001 through T-EMF-008  — EMF formatter
  T-FILE-001 through T-FILE-007 — Local file writer
  T-ERR-001 through T-ERR-003  — Error categorization
"""
import json
import os
import stat as stat_mod
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

# ── Safety guard: local endpoint only ──────────
if not os.environ.get("NEPTUNE_GRAPH_ID"):
    print("ERROR: Set NEPTUNE_GRAPH_ID to your test graph. See test/README.md")
    sys.exit(1)

_project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _project_dir)
from neptune_memory.graph import _is_local_endpoint
if not _is_local_endpoint():
    _ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    print("FATAL: Tests MUST run against a local Neptune Analytics container.")
    print(f"  NEPTUNE_ANALYTICS_ENDPOINT_URL={_ep!r}")
    print("  Set it to http://localhost:9876 (or similar) before running tests.")
    sys.exit(1)

from test.harness import test

# ── Import the module under test ──────────────────────────────────────────
import neptune_memory.telemetry as telemetry


# ── Helpers ───────────────────────────────────────────────────────────────

def _reset_telemetry_module():
    """Reset telemetry module globals between tests to ensure isolation."""
    with telemetry._jsonl_lock:
        if telemetry._jsonl_fd is not None:
            try:
                os.close(telemetry._jsonl_fd)
            except Exception:
                pass
        telemetry._jsonl_fd = None
        telemetry._jsonl_path_active = None
        telemetry._rotation_counter = 0
        telemetry._cached_telemetry_dir = None
        telemetry._cached_telemetry_date = None
        telemetry._jsonl_warn_ts = 0  # reset rate limiter for test isolation
    # USI v10.1: no session env var; pin the in-process session.
    import neptune_memory.graph as _graph
    _graph.pin_session_id("s-test1234")


def _telemetry_env(tmpdir):
    """Return env dict for isolated telemetry testing."""
    return {
        "NEPTUNE_MEMORY_TELEMETRY_DIR": str(tmpdir),
        "NEPTUNE_GRAPH_ID": "test-graph",
        "NEPTUNE_MEMORY_AGENT_IRI": "actor/AG-00001111",
        "USER": "testuser",
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": os.environ.get(
            "NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:9876"
        ),
    }


def _read_jsonl_lines(base_dir):
    """Read all .jsonl lines from a telemetry dir tree (recursive)."""
    lines = []
    d = Path(base_dir)
    if not d.exists():
        return lines
    for f in sorted(d.rglob("*.jsonl")):
        lines.extend(f.read_text().strip().splitlines())
    return lines


# ══════════════════════════════════════════════════════════════════════════
# SECTION 1: EMF Formatter Tests (T-EMF-001 through T-EMF-008)
# ══════════════════════════════════════════════════════════════════════════
print("\n── Section 1: EMF Formatter ──")


@test("T-EMF-001: emit() produces valid EMF JSON with correct structure", preamble=False)
def _():
    """Verifies INV-03/INV-07: EMF record has _aws block with Timestamp,
    CloudWatchMetrics array containing Namespace, Dimensions, and Metrics.
    Namespace is 'NeptuneMemory' (flat).
    Metrics include Duration (Milliseconds) and Count (Count, value=1).
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            record = telemetry.emit(
                name="GraphSearch",
                duration_ms=42,
                status="success",
                component="server",
            )
            assert record is not None, "emit() returned None"
            # _aws block exists
            assert "_aws" in record, "Missing _aws block"
            aws_block = record["_aws"]
            # Timestamp is epoch-ms integer
            assert isinstance(aws_block["Timestamp"], int), "Timestamp not int"
            # CloudWatchMetrics array
            cwm = aws_block["CloudWatchMetrics"]
            assert isinstance(cwm, list) and len(cwm) == 1
            entry = cwm[0]
            # Namespace is flat "NeptuneMemory" per INV-07
            assert entry["Namespace"] == "NeptuneMemory", \
                f"Expected namespace 'NeptuneMemory', got {entry['Namespace']!r}"
            # Dimensions present
            assert "Dimensions" in entry
            dim_names = entry["Dimensions"][0]
            assert "Component" in dim_names
            assert "Tool" in dim_names
            assert "Status" in dim_names
            assert "ErrorCategory" in dim_names
            # Metrics
            metric_names = {m["Name"] for m in entry["Metrics"]}
            assert "Duration" in metric_names, "Missing Duration metric"
            assert "Count" in metric_names, "Missing Count metric"
            # Metric units
            for m in entry["Metrics"]:
                if m["Name"] == "Duration":
                    assert m["Unit"] == "Milliseconds"
                if m["Name"] == "Count":
                    assert m["Unit"] == "Count"
            # Metric values in the record
            assert record["Duration"] == 42
            assert record["Count"] == 1


@test("T-EMF-002: Dimension values are bounded (INV-02)", preamble=False)
def _():
    """Verifies INV-02: Status is only 'success' or 'error'. ErrorCategory is
    one of the bounded set. Invalid Status values are coerced to 'error'.
    Unknown ErrorCategory values are coerced to 'other'.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            # Valid status=success → ErrorCategory=none
            r1 = telemetry.emit(name="TaskCreate", duration_ms=10, status="success")
            assert r1["Status"] == "success"
            assert r1["ErrorCategory"] == "none"

            # Valid status=error with known ErrorCategory
            r2 = telemetry.emit(name="TaskCreate", duration_ms=10, status="error",
                                error_type="auth_error")
            assert r2["Status"] == "error"
            assert r2["ErrorCategory"] == "auth_error"

            # Invalid status is coerced to "error"
            r3 = telemetry.emit(name="TaskCreate", duration_ms=10, status="bogus_status")
            assert r3["Status"] == "error", \
                f"Invalid status should be coerced to 'error', got {r3['Status']!r}"

            # Unknown ErrorCategory coerced to "other"
            r4 = telemetry.emit(name="TaskCreate", duration_ms=10, status="error",
                                error_type="made_up_category")
            assert r4["ErrorCategory"] == "other", \
                f"Unknown error_type should become 'other', got {r4['ErrorCategory']!r}"

            # Invalid component coerced to "server"
            r5 = telemetry.emit(name="TaskCreate", duration_ms=10, status="success",
                                component="invalid_component")
            assert r5["Component"] == "server"

            # Dimension override with invalid value is silently dropped
            r6 = telemetry.emit(name="TaskCreate", duration_ms=10, status="success",
                                dimensions={"Status": "invalid_value"})
            assert r6["Status"] == "success", "Invalid dimension override should be dropped"


@test("T-EMF-003: Properties are never dimensions (INV-05)", preamble=False)
def _():
    """Verifies INV-05: Content fields (graph_id, session_id, agent_iri,
    error_message, etc.) appear as top-level EMF properties but NOT inside
    the _aws.CloudWatchMetrics Dimensions array.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            record = telemetry.emit(
                name="GraphSearch",
                duration_ms=100,
                status="error",
                error_type="graph_error",
                properties={
                    "error_message": "Something went wrong",
                    "result_count": 5,
                    "entity_type": "Task",
                },
            )
            assert record is not None
            # Dimensions should ONLY contain structural fields
            dim_names = record["_aws"]["CloudWatchMetrics"][0]["Dimensions"][0]
            structural_only = {"Component", "Tool", "Status", "ErrorCategory"}
            for d in dim_names:
                assert d in structural_only, \
                    f"Non-structural field {d!r} found in Dimensions"

            # Content fields should be top-level properties
            assert "graph_id" in record
            assert "session_id" in record
            assert "agent_iri" in record
            assert record["error_message"] == "Something went wrong"
            assert record["result_count"] == 5


@test("T-EMF-004: error_message truncation to 256 chars (NS-031)", preamble=False)
def _():
    """Verifies NS-031: error_message property is truncated to 256 characters.
    A 500-char string is truncated; a 100-char string is left unchanged.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            long_msg = "x" * 500
            r1 = telemetry.emit(
                name="TaskCreate", duration_ms=10, status="error",
                error_type="other",
                properties={"error_message": long_msg},
            )
            assert len(r1["error_message"]) == 256, \
                f"Expected 256 chars, got {len(r1['error_message'])}"

            short_msg = "y" * 100
            r2 = telemetry.emit(
                name="TaskCreate", duration_ms=10, status="error",
                error_type="other",
                properties={"error_message": short_msg},
            )
            assert r2["error_message"] == short_msg, "Short message should not be truncated"

            # Empty string should be unchanged
            r3 = telemetry.emit(
                name="TaskCreate", duration_ms=10, status="error",
                error_type="other",
                properties={"error_message": ""},
            )
            assert r3["error_message"] == ""


@test("T-EMF-005: query_text is never recorded", preamble=False)
def _():
    """Verifies: query_text was removed from telemetry entirely.
    Even if a caller passes query_text as a property, it must not appear
    in the EMF record. Search-to-use correlation uses behavioral mechanisms.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            r = telemetry.emit(
                name="GraphSearch", duration_ms=10, status="success",
                properties={"query_text": "find all tasks", "result_count": 3},
            )
            assert "query_text" not in r, \
                "query_text must never appear in telemetry"
            assert r.get("result_count") == 3, \
                "other properties should still be recorded"


@test("T-EMF-006: EMF timestamp is epoch-milliseconds within tolerance", preamble=False)
def _():
    """Verifies PC#1: _aws.Timestamp is a valid epoch-milliseconds integer,
    within ±2000ms of the current wall clock.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            before = int(time.time() * 1000)
            record = telemetry.emit(name="TaskGet", duration_ms=5, status="success")
            after = int(time.time() * 1000)
            ts = record["_aws"]["Timestamp"]
            assert isinstance(ts, int), f"Timestamp should be int, got {type(ts)}"
            assert before - 2000 <= ts <= after + 2000, \
                f"Timestamp {ts} not within ±2s of [{before}, {after}]"


@test("T-EMF-007: Namespace is 'NeptuneMemory' (INV-07)", preamble=False)
def _():
    """Verifies INV-07: EMF namespace is exactly 'NeptuneMemory'
    (flat). Components are distinguished by the Component dimension, not
    separate namespaces.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            for component in ("server", "supervisor", "worker", "hooks"):
                record = telemetry.emit(
                    name="TestTool", duration_ms=1, status="success",
                    component=component,
                )
                ns = record["_aws"]["CloudWatchMetrics"][0]["Namespace"]
                assert ns == "NeptuneMemory", \
                    f"Namespace should be 'NeptuneMemory' for component={component}, got {ns!r}"
                assert record["Component"] == component


@test("T-EMF-008: OTel convention properties present (NS-040)", preamble=False)
def _():
    """Verifies PC#1: gen_ai.tool.name mirrors Tool dimension.
    mcp.method.name is 'tools/call'. Both are properties, not dimensions.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            record = telemetry.emit(
                name="GraphSearch", duration_ms=10, status="success",
            )
            assert "gen_ai.tool.name" in record, "Missing gen_ai.tool.name"
            assert record["gen_ai.tool.name"] == "GraphSearch", \
                f"gen_ai.tool.name should mirror Tool, got {record['gen_ai.tool.name']!r}"
            assert "mcp.method.name" in record, "Missing mcp.method.name"
            assert record["mcp.method.name"] == "tools/call"

            # Verify they are NOT in dimensions
            dim_names = record["_aws"]["CloudWatchMetrics"][0]["Dimensions"][0]
            assert "gen_ai.tool.name" not in dim_names
            assert "mcp.method.name" not in dim_names


@test("T-EMF-IDENTITY: OTel resource identity properties present in every record", preamble=False)
def _():
    """Verifies all OTel resource identity fields are present with correct values."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            record = telemetry.emit(
                name="TaskGet", duration_ms=100, status="success",
            )
            # Required OTel: service.name
            assert record.get("service.name") == "NeptuneMemory", \
                f"service.name should be NeptuneMemory, got {record.get('service.name')!r}"

            # Recommended OTel: service.version
            sv = record.get("service.version", "")
            assert sv and sv != "unknown", f"service.version should be set, got {sv!r}"

            # Recommended OTel: service.namespace = graph_id
            assert record.get("service.namespace") == "test-graph", \
                f"service.namespace should match graph_id, got {record.get('service.namespace')!r}"

            # Recommended OTel: service.instance.id
            sid = record.get("service.instance.id", "")
            assert sid and sid != "", \
                f"service.instance.id should be non-empty, got {sid!r}"

            # host.name
            hn = record.get("host.name", "")
            assert hn and hn != "", f"host.name should be non-empty, got {hn!r}"

            # neptune_memory.user (namespaced per OTel attribute naming)
            assert "neptune_memory.user" in record, "Missing neptune_memory.user"
            # Note: bare 'user' should NOT be present
            assert "user" not in record or record.get("user") is None, \
                "Bare 'user' field should not exist — use neptune_memory.user"

            # process.pid — integer type per OTel spec
            pid = record.get("process.pid")
            assert isinstance(pid, int), f"process.pid should be int, got {type(pid).__name__}"
            assert pid > 0, f"process.pid should be positive, got {pid}"

            # All identity fields are properties, NOT dimensions
            dim_names = record["_aws"]["CloudWatchMetrics"][0]["Dimensions"][0]
            identity_fields = [
                "service.name", "service.version", "service.namespace",
                "service.instance.id", "host.name", "neptune_memory.user",
                "process.pid", "cloud.platform", "cloud.region",
            ]
            for field in identity_fields:
                assert field not in dim_names, \
                    f"{field} must be a property, not a dimension"


@test("T-EMF-IDENTITY-ACR: ACR env triggers correct identity detection", preamble=False)
def _():
    """Set NM_ACR_RUNTIME_ARN, verify service.instance.id and cloud.platform."""
    import importlib
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        test_arn = "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/nm_test"
        env["NM_ACR_RUNTIME_ARN"] = test_arn
        env["AWS_DEFAULT_REGION"] = "us-west-2"
        with patch.dict(os.environ, env, clear=False):
            # Remove higher-priority override so ACR path is reached
            os.environ.pop("NEPTUNE_MEMORY_INSTANCE_ID", None)
            # Re-run detection (module-level values are cached)
            detected_id = telemetry._detect_instance_id()
            detected_platform = telemetry._detect_cloud_platform()
            detected_region = telemetry._detect_cloud_region()

            assert detected_id == test_arn, \
                f"service.instance.id should be runtime ARN, got {detected_id!r}"
            assert detected_platform == "aws_bedrock_agentcore", \
                f"cloud.platform should be aws_bedrock_agentcore, got {detected_platform!r}"
            assert detected_region == "us-west-2", \
                f"cloud.region should be us-west-2, got {detected_region!r}"


@test("T-EMF-IDENTITY-OVERRIDE: NEPTUNE_MEMORY_INSTANCE_ID wins over all detection", preamble=False)
def _():
    """Explicit override takes highest priority in the detection chain."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        env["NEPTUNE_MEMORY_INSTANCE_ID"] = "my-custom-id"
        env["NM_ACR_RUNTIME_ARN"] = "arn:aws:bedrock-agentcore:us-west-2:1234:runtime/x"
        env["ECS_CONTAINER_METADATA_URI_V4"] = "http://169.254.170.2/v4/abc"
        env["AWS_LAMBDA_FUNCTION_NAME"] = "my-lambda"
        with patch.dict(os.environ, env, clear=False):
            detected = telemetry._detect_instance_id()
            assert detected == "my-custom-id", \
                f"Override should win, got {detected!r}"


@test("T-EMF-RESERVED: All identity fields protected by _RESERVED_KEYS", preamble=False)
def _():
    """Verify _RESERVED_KEYS contains all identity keys and blocks override."""
    expected_reserved = {
        "service.name", "service.version", "service.namespace",
        "service.instance.id", "host.name", "cloud.platform",
        "cloud.region", "neptune_memory.user", "process.pid",
        "query_text",  # removed field guard
    }
    for key in expected_reserved:
        assert key in telemetry._RESERVED_KEYS, \
            f"{key} missing from _RESERVED_KEYS"

    # Verify caller cannot override via properties
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            record = telemetry.emit(
                name="TestTool", duration_ms=1, status="success",
                properties={
                    "service.name": "EVIL_OVERRIDE",
                    "neptune_memory.user": "attacker",
                    "process.pid": 99999,
                },
            )
            assert record["service.name"] == "NeptuneMemory", \
                "service.name override should be blocked"
            assert record["neptune_memory.user"] != "attacker", \
                "neptune_memory.user override should be blocked"
            assert record["process.pid"] != 99999, \
                "process.pid override should be blocked"


@test("T-EMF-IDENTITY-ECS: ECS env triggers aws_ecs platform detection", preamble=False)
def _():
    """ECS_CONTAINER_METADATA_URI_V4 presence → aws_ecs, no HTTP call."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        env["ECS_CONTAINER_METADATA_URI_V4"] = "http://169.254.170.2/v4/abc123"
        # Ensure no ACR env (lower priority)
        env.pop("NM_ACR_RUNTIME_ARN", None)
        with patch.dict(os.environ, env, clear=False):
            # Remove higher-priority env vars if present in real env
            for k in ("NM_ACR_RUNTIME_ARN", "NEPTUNE_MEMORY_INSTANCE_ID"):
                os.environ.pop(k, None)
            detected_platform = telemetry._detect_cloud_platform()
            assert detected_platform == "aws_ecs", \
                f"cloud.platform should be aws_ecs, got {detected_platform!r}"

            # service.instance.id should be platform.node() (no HTTP)
            detected_id = telemetry._detect_instance_id()
            import platform as _plat
            expected = _plat.node() or "unknown"
            assert detected_id == expected, \
                f"ECS instance_id should be hostname, got {detected_id!r}"


@test("T-EMF-IDENTITY-LAMBDA: Lambda env triggers correct detection", preamble=False)
def _():
    """Lambda function name + log stream → concatenated instance id."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        env["AWS_LAMBDA_FUNCTION_NAME"] = "my-function"
        env["AWS_LAMBDA_LOG_STREAM_NAME"] = "2026/09/27/[$LATEST]abc123"
        # Remove higher-priority env vars
        for k in ["NM_ACR_RUNTIME_ARN", "ECS_CONTAINER_METADATA_URI_V4",
                   "NEPTUNE_MEMORY_INSTANCE_ID"]:
            env.pop(k, None)
        with patch.dict(os.environ, env, clear=False):
            for k in ["NM_ACR_RUNTIME_ARN", "ECS_CONTAINER_METADATA_URI_V4",
                       "NEPTUNE_MEMORY_INSTANCE_ID"]:
                os.environ.pop(k, None)
            detected_platform = telemetry._detect_cloud_platform()
            assert detected_platform == "aws_lambda", \
                f"cloud.platform should be aws_lambda, got {detected_platform!r}"
            detected_id = telemetry._detect_instance_id()
            assert detected_id == "my-function/2026/09/27/[$LATEST]abc123", \
                f"Lambda instance_id should be fn/stream, got {detected_id!r}"


@test("T-EMF-IDENTITY-EMPTY-HOST: Empty platform.node() → 'unknown' fallback", preamble=False)
def _():
    """When platform.node() returns empty string, identity falls back to 'unknown'."""
    import platform as _plat
    original = _plat.node
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            # Clear all higher-priority env vars so hostname fallback path is reached
            for k in ("NEPTUNE_MEMORY_INSTANCE_ID", "NM_ACR_RUNTIME_ARN",
                       "ECS_CONTAINER_METADATA_URI_V4", "AWS_LAMBDA_FUNCTION_NAME"):
                os.environ.pop(k, None)
            try:
                _plat.node = lambda: ""  # simulate empty hostname
                detected = telemetry._detect_instance_id()
                assert detected == "unknown", \
                    f"Empty hostname should give 'unknown', got {detected!r}"
            finally:
                _plat.node = original


@test("T-EMF-IDENTITY-CHAIN: Priority chain override > ACR > ECS > Lambda > hostname", preamble=False)
def _():
    """Verify the full detection priority chain."""
    import platform as _plat
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        # Set ALL env vars
        env["NEPTUNE_MEMORY_INSTANCE_ID"] = "explicit-override"
        env["NM_ACR_RUNTIME_ARN"] = "arn:aws:bedrock-agentcore:us-west-2:1234:runtime/x"
        env["ECS_CONTAINER_METADATA_URI_V4"] = "http://169.254.170.2/v4/abc"
        env["AWS_LAMBDA_FUNCTION_NAME"] = "my-lambda"
        env["AWS_LAMBDA_LOG_STREAM_NAME"] = "2026/09/27/[$LATEST]abc"
        with patch.dict(os.environ, env, clear=False):
            # Override wins
            assert telemetry._detect_instance_id() == "explicit-override"

            # Remove override → ACR wins
            del os.environ["NEPTUNE_MEMORY_INSTANCE_ID"]
            assert telemetry._detect_instance_id() == \
                "arn:aws:bedrock-agentcore:us-west-2:1234:runtime/x"

            # Remove ACR → ECS wins (hostname)
            del os.environ["NM_ACR_RUNTIME_ARN"]
            assert telemetry._detect_instance_id() == (_plat.node() or "unknown")

            # Remove ECS → Lambda wins
            del os.environ["ECS_CONTAINER_METADATA_URI_V4"]
            assert telemetry._detect_instance_id() == "my-lambda/2026/09/27/[$LATEST]abc"

            # Remove Lambda → hostname fallback
            del os.environ["AWS_LAMBDA_FUNCTION_NAME"]
            del os.environ["AWS_LAMBDA_LOG_STREAM_NAME"]
            expected = _plat.node().split(".")[0] or "unknown"
            assert telemetry._detect_instance_id() == expected


# ══════════════════════════════════════════════════════════════════════════
# SECTION 2: Local File Writer Tests (T-FILE-001 through T-FILE-006)
# ══════════════════════════════════════════════════════════════════════════
print("\n── Section 2: Local File Writer ──")


@test("T-FILE-001: JSONL file path follows convention (INV-04)", preamble=False)
def _():
    """Verifies INV-04: Local telemetry file is written to
    {base}/{graph}/{user}/{host}/{YYYY-MM-DD}/{session}.jsonl.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        env["NEPTUNE_GRAPH_ID"] = "g-testgraph"
        env["USER"] = "testuser"
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            record = telemetry.emit(name="TestTool", duration_ms=1, status="success")
            assert record is not None

            # Find the JSONL file
            jsonl_files = list(Path(tmpdir).rglob("*.jsonl"))
            assert len(jsonl_files) >= 1, "No JSONL file created"
            jsonl_path = jsonl_files[0]

            # Verify path components
            parts = jsonl_path.relative_to(tmpdir).parts
            # Expected: g-testgraph / testuser / {host} / {YYYY-MM-DD} / {bucket} / {session}.jsonl
            assert parts[0] == "g-testgraph", f"Expected graph dir, got {parts[0]}"
            assert parts[1] == "testuser", f"Expected user dir, got {parts[1]}"
            # parts[2] is hostname — variable but must be non-empty
            assert len(parts[2]) > 0, "Host dir is empty"
            # parts[3] is YYYY-MM-DD
            import re
            assert re.match(r"\d{4}-\d{2}-\d{2}", parts[3]), \
                f"Expected date dir, got {parts[3]}"
            # parts[4] is the 2-char session bucket, parts[5] the file
            assert re.fullmatch(r"[0-9a-f]{2}|xx", parts[4]), f"Expected bucket dir, got {parts[4]}"
            assert parts[5].endswith(".jsonl"), f"Expected .jsonl file, got {parts[5]}"


@test("T-FILE-002: JSONL lines are valid JSON with EMF structure", preamble=False)
def _():
    """Verifies PC#8: Each line written to the JSONL file is parseable JSON
    and matches the EMF record structure (has _aws key).
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            for i in range(5):
                telemetry.emit(name=f"Tool{i}", duration_ms=i * 10, status="success")

            lines = _read_jsonl_lines(tmpdir)
            assert len(lines) == 5, f"Expected 5 lines, got {len(lines)}"
            for line in lines:
                parsed = json.loads(line)  # must not raise
                assert "_aws" in parsed, "JSONL line missing _aws block"
                assert "CloudWatchMetrics" in parsed["_aws"]


@test("T-FILE-003: File permissions are 0o600", preamble=False)
def _():
    """Verifies: Created telemetry files have mode 0o600
    (owner read/write only).
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            telemetry.emit(name="TestTool", duration_ms=1, status="success")

            jsonl_files = list(Path(tmpdir).rglob("*.jsonl"))
            assert jsonl_files, "No JSONL file created"
            mode = jsonl_files[0].stat().st_mode & 0o777
            assert mode == 0o600, f"Expected 0o600, got {oct(mode)}"


@test("T-FILE-004: No symlink following (O_NOFOLLOW)", preamble=False)
def _():
    """Verifies: If a symlink exists at the target path, the write
    operation refuses to follow it — preventing symlink-based exfiltration.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            # First emit to discover the path telemetry would use
            telemetry.emit(name="Setup", duration_ms=1, status="success")
            jsonl_files = list(Path(tmpdir).rglob("*.jsonl"))
            assert jsonl_files, "Need at least one file to find path"
            real_path = jsonl_files[0]
            real_dir = real_path.parent

            # Close and reset so we can set up the symlink trap
            telemetry.close()
            _reset_telemetry_module()

            # Remove the real file and replace with a symlink to a trap
            trap = Path(tmpdir) / "evil.txt"
            trap.write_text("trap")
            real_path.unlink()
            real_path.symlink_to(trap)

            # Try to emit — should silently fail (O_NOFOLLOW rejects symlinks)
            telemetry.emit(name="AfterSymlink", duration_ms=1, status="success")

            # The trap file should NOT have telemetry data written through the symlink
            assert trap.read_text() == "trap", \
                "Telemetry data was written through the symlink!"


@test("T-FILE-005: File rotation at 1MB (INV-04)", preamble=False)
def _():
    """Verifies INV-04: When a JSONL file exceeds 1MB (_ROTATION_THRESHOLD),
    a new file is started via rotation counter. Old file keeps its path intact.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            # Lower threshold to 2KB for test speed
            old_threshold = telemetry._ROTATION_THRESHOLD
            telemetry._ROTATION_THRESHOLD = 2048
            try:
                # Write enough to trigger rotation
                for i in range(200):
                    telemetry.emit(
                        name="BulkTest", duration_ms=i, status="success",
                        properties={"data": "x" * 50},
                    )
                jsonl_files = list(Path(tmpdir).rglob("*.jsonl"))
                assert len(jsonl_files) >= 2, \
                    f"Expected >=2 JSONL files after rotation, got {len(jsonl_files)}"
            finally:
                telemetry._ROTATION_THRESHOLD = old_threshold


@test("T-FILE-006: emit() survives write failure (INV-08)", preamble=False)
def _():
    """Verifies INV-08: If the local JSONL write fails, emit()
    does not raise an exception. The EMF record is still written to stderr.
    Telemetry MUST NEVER break tool execution.

    Uses monkeypatch instead of chmod — chmod(0o444) is
    ineffective under root (Fargate CI runs as root).
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        env["NEPTUNE_MEMORY_TELEMETRY_DIR"] = tmpdir
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()
            import io
            stderr_capture = io.StringIO()
            old_stderr = sys.stderr
            sys.stderr = stderr_capture
            # Monkeypatch os.open to raise PermissionError for JSONL writes
            _real_os_open = os.open
            def _failing_open(path, flags, mode=0o777, **kw):
                if str(path).endswith(".jsonl"):
                    raise PermissionError(f"[Errno 13] Permission denied: '{path}'")
                return _real_os_open(path, flags, mode, **kw)
            try:
                with patch("os.open", side_effect=_failing_open):
                    # This MUST NOT raise — soft-failure is mandatory
                    record = telemetry.emit(
                        name="FailTest", duration_ms=10, status="success",
                    )
                    # emit() should still return a record (it was built successfully)
                    # Even if file write failed, the record was built and written to stderr
                    stderr_output = stderr_capture.getvalue()
                    # stderr should have the EMF JSON line at minimum
                    assert len(stderr_output) > 0, "Nothing written to stderr"
            except Exception as e:
                raise AssertionError(
                    f"emit() raised {type(e).__name__}: {e} — "
                    "telemetry MUST NEVER break tool execution (INV-08)"
                )
            finally:
                sys.stderr = old_stderr


@test("T-FILE-007: Parent directory symlink rejected", preamble=False)
def _():
    """Verifies: If a parent directory in the telemetry path is a
    symlink pointing outside the allowed root, _telemetry_dir() raises OSError
    which is caught by emit()'s soft-failure handler — no data written to the
    escaped location.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create a legitimate base and an evil target outside it
        legit_base = os.path.join(tmpdir, "legit")
        evil_target = os.path.join(tmpdir, "evil")
        os.makedirs(legit_base)
        os.makedirs(evil_target)

        env = _telemetry_env(legit_base)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()

            # First emit to discover the graph/user/host subdir structure
            telemetry.emit(name="Setup", duration_ms=1, status="success")
            dirs = [d for d in Path(legit_base).rglob("*") if d.is_dir()]
            assert dirs, "Need subdirectory structure"
            # Find the graph-level dir (first component under base)
            graph_dir = None
            for d in sorted(dirs, key=lambda p: len(p.parts)):
                if d.parent == Path(legit_base):
                    graph_dir = d
                    break
            assert graph_dir is not None, "No graph dir found under base"

            # Close and reset
            telemetry.close()
            _reset_telemetry_module()

            # Replace the graph-level dir with a symlink to evil_target
            import shutil
            shutil.rmtree(str(graph_dir))
            graph_dir.symlink_to(evil_target)

            # Emit — should NOT write to evil_target (guard raises OSError)
            import io
            stderr_capture = io.StringIO()
            old_stderr = sys.stderr
            sys.stderr = stderr_capture
            try:
                telemetry.emit(name="AfterSymlink", duration_ms=1, status="success")
                stderr_output = stderr_capture.getvalue()
                # The security warning should appear on stderr
                assert "SECURITY" in stderr_output or "escapes" in stderr_output or "symlink" in stderr_output, \
                    f"Expected symlink/SECURITY warning on stderr, got: {stderr_output[:200]}"
            finally:
                sys.stderr = old_stderr

            # Verify nothing was written to evil_target
            evil_files = list(Path(evil_target).rglob("*.jsonl"))
            assert len(evil_files) == 0, \
                f"Telemetry data written through symlinked parent dir! Files: {evil_files}"


# ══════════════════════════════════════════════════════════════════════════
# SECTION 3: Error Categorization Tests (T-ERR-001 through T-ERR-003)
# ══════════════════════════════════════════════════════════════════════════
print("\n── Section 3: Error Categorization ──")


@test("T-ERR-001: categorize_error maps known exceptions (INV-02)", preamble=False)
def _():
    """Verifies INV-02: categorize_error returns the correct
    ErrorCategory for each known exception type. Every returned value
    must be from the bounded set.
    """
    cat = telemetry.categorize_error

    # None → "none"
    assert cat(None) == "none"

    # ValueError / KeyError / TypeError → validation_error
    assert cat(ValueError("bad input")) == "validation_error"
    assert cat(KeyError("missing")) == "validation_error"
    assert cat(TypeError("wrong type")) == "validation_error"

    # TimeoutError → timeout_error
    assert cat(TimeoutError("timed out")) == "timeout_error"

    # ConnectionError subtypes → "other" (NOT timeout)
    assert cat(ConnectionRefusedError("refused")) == "other"
    assert cat(ConnectionResetError("reset")) == "other"
    assert cat(BrokenPipeError("broken")) == "other"

    # Build a mock ConflictException
    class ConflictException(Exception):
        pass
    assert cat(ConflictException("conflict")) == "conflict_error"

    # Build a mock ClientError with ExpiredTokenException
    class MockClientError(Exception):
        def __init__(self, code):
            self.response = {"Error": {"Code": code}}
            super().__init__(code)
    MockClientError.__name__ = "ClientError"
    assert cat(MockClientError("ExpiredTokenException")) == "auth_error"
    assert cat(MockClientError("AccessDeniedException")) == "auth_error"
    assert cat(MockClientError("ThrottlingException")) == "timeout_error"
    assert cat(MockClientError("ConflictException")) == "conflict_error"

    # Unknown exception → "other"
    class UnknownError(Exception):
        pass
    assert cat(UnknownError("mystery")) == "other"

    # NoCredentialsError → auth_error
    class NoCredentialsError(Exception):
        pass
    assert cat(NoCredentialsError()) == "auth_error"

    # Verify all returned values are in the bounded set
    valid = {"graph_error", "validation_error", "auth_error",
             "timeout_error", "conflict_error", "other", "none"}
    test_exceptions = [
        None, ValueError(""), KeyError(""), TypeError(""),
        TimeoutError(""), ConnectionError(""), UnknownError(""),
    ]
    for exc in test_exceptions:
        result = cat(exc)
        assert result in valid, \
            f"categorize_error({type(exc)}) returned {result!r}, not in bounded set"


@test("T-ERR-002: ErrorType property preserves raw class name", preamble=False)
def _():
    """Verifies NS-011: The error_type passed through to the EMF record
    preserves the categorized value. When emit() is called with a specific
    error_type from categorize_error, it flows into the ErrorCategory dimension.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()

            # Simulate a real usage: categorize an error, then emit
            exc = ValueError("bad argument")
            category = telemetry.categorize_error(exc)
            assert category == "validation_error"

            record = telemetry.emit(
                name="TaskCreate", duration_ms=10, status="error",
                error_type=category,
                properties={"error_message": str(exc)},
            )
            assert record is not None
            assert record["ErrorCategory"] == "validation_error"
            assert record["Status"] == "error"
            assert record["error_message"] == "bad argument"

            # Timeout scenario
            exc2 = TimeoutError("connection timed out")
            cat2 = telemetry.categorize_error(exc2)
            r2 = telemetry.emit(
                name="GraphSearch", duration_ms=5000, status="error",
                error_type=cat2,
            )
            assert r2["ErrorCategory"] == "timeout_error"


@test("T-ERR-003: Content redaction in error_message", preamble=False)
def _():
    """Verifies that error_message is sanitized before emission — no AWS keys
    or credentials appear in the EMF record. Extends the redaction rule to the
    telemetry boundary.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _telemetry_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_telemetry_module()

            # AWS access key pattern (AKIA...)
            msg_with_key = "Error connecting with key AKIAIOSFODNN7EXAMPLE to endpoint"
            record = telemetry.emit(
                name="GraphSearch", duration_ms=10, status="error",
                error_type="auth_error",
                properties={"error_message": msg_with_key},
            )
            assert "AKIAIOSFODNN7EXAMPLE" not in record.get("error_message", ""), \
                "AWS access key not redacted from error_message"
            assert "[REDACTED]" in record.get("error_message", ""), \
                "Expected [REDACTED] placeholder in error_message"

            # Bearer token
            msg_with_bearer = "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.xyz"
            r2 = telemetry.emit(
                name="GraphSearch", duration_ms=10, status="error",
                error_type="auth_error",
                properties={"error_message": msg_with_bearer},
            )
            assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in r2.get("error_message", ""), \
                "Bearer token not redacted from error_message"


# ══════════════════════════════════════════════════════════════════════════
# Summary
# ══════════════════════════════════════════════════════════════════════════

# Cleanup telemetry file handles
telemetry.close()
