# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Failure context for _expand_frontier tests (EF10 flake).

When a frontier assertion fails, the bare "got []" cannot tell a stale read
from an error. frontier_context() re-runs the exact frontier read, reads the
dependent's status and dispatch edges, calls Submit on it, and pulls this
process's recent Submit telemetry lines, so the failure message carries all
of it (and so the Fargate shard log does).
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from neptune_memory.graph import _query_read
from neptune_memory.server import Submit, _frontier_ready_rows
from neptune_memory.vocab import DCTERMS_REQUIRES, MEMORY_DISPATCHED_BY, MEMORY_STATUS


def _telemetry_lines(tools=("Submit",), limit=20):
    base = Path(os.environ.get(
        "NEPTUNE_MEMORY_TELEMETRY_DIR",
        str(Path.home() / ".local" / "share" / "neptune-memory" / "telemetry")))
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = []
    for p in sorted(base.glob(f"*/*/*/{date}/*.jsonl")):
        try:
            for line in p.read_text(errors="replace").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("Tool") in tools and rec.get("process.pid") == os.getpid():
                    out.append({k: rec.get(k) for k in (
                        "Tool", "Status", "ErrorCategory", "Duration",
                        "neptune_ms", "neptune_count", "caller_func", "caller_line")}
                        | {"ts": rec.get("_aws", {}).get("Timestamp")})
        except OSError:
            continue
    return sorted(out, key=lambda r: r.get("ts") or 0)[-limit:]


def frontier_context(parent: str, dependent: str, results: dict) -> str:
    """Multi-line context for a failed frontier assertion."""
    ctx = {"parent": parent, "dependent": dependent, "results": results}
    try:
        ctx["frontier_rows_now"] = _frontier_ready_rows(parent)
    except Exception as e:  # the context must never mask the failure
        ctx["frontier_rows_now"] = f"error: {e!r}"
    try:
        ctx["dependent_state"] = _query_read(
            f"MATCH (d {{id: $d}}) "
            f"OPTIONAL MATCH (d)-[:`{MEMORY_STATUS}`]->(s) "
            f"OPTIONAL MATCH (d)-[:`{DCTERMS_REQUIRES}`]->(p)-[:`{MEMORY_STATUS}`]->(ps) "
            f"OPTIONAL MATCH (d)-[e:`{MEMORY_DISPATCHED_BY}`]->() "
            f"RETURN collect(DISTINCT s.id) AS status, "
            f"collect(DISTINCT [p.id, ps.id]) AS prereqs, count(DISTINCT e) AS dispatched",
            {"d": dependent})
    except Exception as e:
        ctx["dependent_state"] = f"error: {e!r}"
    try:
        ctx["submit_now"] = json.loads(Submit(task_id=dependent))
    except Exception as e:
        ctx["submit_now"] = f"error: {e!r}"
    try:
        ctx["submit_telemetry"] = _telemetry_lines()
    except Exception as e:
        ctx["submit_telemetry"] = f"error: {e!r}"
    return "frontier failure context:\n" + json.dumps(ctx, indent=2, default=str)
