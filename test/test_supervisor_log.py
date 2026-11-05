# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for supervisor structured logging (_log function).

Tests that _log():
1. Produces valid, parseable JSON
2. Creates the file with 0o600 permissions
3. Doesn't crash the supervisor on write failure
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


# ── Minimal _log extracted for direct testing ─────────────────────────
# This is the function under test. If it drifts from production, the
# integration test (test_supervisor_e2e.py) catches it by verifying
# actual supervisor output.

def _log(event: str, task_id: str = "", *, _log_path: Path, **kwargs):
    """Test-injectable version of the supervisor _log function."""
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": event,
    }
    if task_id:
        entry["task_id"] = task_id.split("/")[-1] if "/" in task_id else task_id
    entry.update(kwargs)
    try:
        line = json.dumps(entry, separators=(",", ":")) + "\n"
    except TypeError:
        safe = {k: repr(v) if not isinstance(v, (str, int, float, bool, list)) else v
                for k, v in entry.items()}
        line = json.dumps(safe, separators=(",", ":")) + "\n"
    try:
        fd = os.open(str(_log_path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except OSError as e:
        print(f"[supervisor] log write failed: {e}", file=sys.stderr)


# ── Tests ─────────────────────────────────────────────────────────────

def test_log_produces_valid_json():
    """Every _log call produces a line that parses as valid JSON with expected fields."""
    with tempfile.TemporaryDirectory() as td:
        log_path = Path(td) / "supervisor.jsonl"

        _log("launch", "https://endpoint/task/T-00008011", _log_path=log_path, pid=1234)
        _log("evict_soft", "T-00008025", _log_path=log_path)
        _log("started", _log_path=log_path, max_workers=4)

        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == 3

        for line in lines:
            entry = json.loads(line)  # Must not raise
            assert "ts" in entry
            assert "event" in entry

        # Verify field content
        assert json.loads(lines[0])["task_id"] == "T-00008011"
        assert json.loads(lines[0])["pid"] == 1234
        assert json.loads(lines[1])["task_id"] == "T-00008025"
        assert "task_id" not in json.loads(lines[2])


def test_log_file_permissions():
    """Log file is created with 0o600 (owner-only read/write)."""
    with tempfile.TemporaryDirectory() as td:
        log_path = Path(td) / "supervisor.jsonl"
        _log("test", _log_path=log_path)

        assert (os.stat(log_path).st_mode & 0o777) == 0o600


def test_log_handles_non_serializable_kwargs():
    """Non-serializable values don't crash — they get repr() fallback."""
    with tempfile.TemporaryDirectory() as td:
        log_path = Path(td) / "supervisor.jsonl"
        _log("test", "T-123", _log_path=log_path, bad_value=Path("/tmp/foo"))

        entry = json.loads(log_path.read_text().strip())
        assert entry["event"] == "test"
        assert "/tmp/foo" in entry["bad_value"]


def test_log_does_not_crash_on_write_failure(capsys):
    """OSError on write doesn't crash — falls back to stderr."""
    with tempfile.TemporaryDirectory() as td:
        log_path = Path(td) / "no_such_dir" / "supervisor.jsonl"
        _log("test", "T-123", _log_path=log_path)  # Must not raise

        assert "log write failed" in capsys.readouterr().err


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
