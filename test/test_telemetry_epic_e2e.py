#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""End-to-end telemetry epic checks against a local container.

Container-gated harness suite (style of test_0xx): harness.py refuses to run
unless NEPTUNE_ANALYTICS_ENDPOINT_URL is a local endpoint.

Covers F1 + F2 through the real decorated server functions — the same
``Claim`` the worker-supervisor imports and calls (bin/worker-supervisor
``Claim(task_id=task_iri)``):

  - task A, then task B depending on A
  - Claim(B) → one Claim record, Status=not_ready, ErrorCategory=none
  - TaskAwait(B, timeout=1) → Status=timeout
  - task_id = bare T-xxxxxxxx on both records

Telemetry is parsed from the JSONL under NEPTUNE_MEMORY_TELEMETRY_DIR, which
this file points at a fresh temp dir before the server is imported.

    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:33002 \\
        python3 test/test_telemetry_epic_e2e.py
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path

# Isolated telemetry dir for this process only (script-run suite; never
# collected by pytest — see conftest collect_ignore).
_TEL_DIR = tempfile.mkdtemp(prefix="nm-telepic-e2e-")
os.environ["NEPTUNE_MEMORY_TELEMETRY_DIR"] = _TEL_DIR

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F401,F403,E402
from harness import test, _counts  # noqa: E402
import neptune_memory.telemetry as _tel  # noqa: E402

_BARE_TID = re.compile(r"T-[0-9a-f]{8}")


def _records(tool):
    """All JSONL telemetry records for `tool` under the temp telemetry dir."""
    with _tel._jsonl_lock:
        if _tel._jsonl_fd is not None:
            try:
                os.fsync(_tel._jsonl_fd)
            except OSError:
                pass
    out = []
    for p in Path(_TEL_DIR).rglob("*.jsonl"):
        for line in p.read_text().splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("Tool") == tool:
                out.append(rec)
    return out


def _bare(iri):
    return iri.rstrip("/").rsplit("/", 1)[-1]


@test("E2E-TEL-001: Claim(B) with unmet dep → Status=not_ready, ErrorCategory=none, task_id; TaskAwait(B,1) → Status=timeout, task_id")
def _():
    # Created inside the test: the harness preamble clears the graph first.
    _SCOPE = json.loads(ScopeCreate("test-scope-telemetry-epic-e2e", kind="project"))["id"]
    ra = json.loads(TaskCreate(title="e2e-tel task A", scope_id=_SCOPE))
    assert "id" in ra, ra
    a = ra["id"]
    rb = json.loads(TaskCreate(title="e2e-tel task B", depends_on=[a], scope_id=_SCOPE))
    assert "id" in rb, rb
    b = rb["id"]
    b_tid = _bare(b)
    assert _BARE_TID.fullmatch(b_tid), b

    n_claim0 = len(_records("Claim"))
    n_await0 = len(_records("TaskAwait"))

    # Same call shape the supervisor uses: Claim(task_id=<full IRI>)
    resp = json.loads(Claim(task_id=b))
    assert resp.get("error") == "deps_unsatisfied", resp

    claims = _records("Claim")[n_claim0:]
    assert len(claims) == 1, f"expected exactly one Claim record, got {claims}"
    c = claims[0]
    assert c["Status"] == "not_ready", c
    assert c["ErrorCategory"] == "none", c
    assert c.get("task_id") == b_tid, c

    aw = json.loads(TaskAwait(b, timeout=1))
    assert aw.get("status") == "timeout", aw
    awaits = _records("TaskAwait")[n_await0:]
    assert len(awaits) == 1, f"expected exactly one TaskAwait record, got {awaits}"
    w = awaits[0]
    assert w["Status"] == "timeout", w
    assert w.get("task_id") == b_tid, w


if __name__ == "__main__":
    print("\ntest_telemetry_epic_e2e.py — Telemetry epic end-to-end (container)")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
