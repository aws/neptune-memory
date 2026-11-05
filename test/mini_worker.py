#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mini worker for testing Submit await_completion.

v4: Polls for a task in backlog status, claims it, transitions to a
terminal status. Runs as a subprocess — same pattern as
bin/worker-supervisor but without launching kiro-cli.

Usage:
    python3 test/mini_worker.py <task_id> <terminal_status> [outcome]

Environment:
    NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neptune_memory.server import Claim, TaskUpdate
from neptune_memory.graph import _raw_query
from neptune_memory.vocab import MEMORY_STATUS, STATUS_BACKLOG


def main():
    task_id = sys.argv[1]
    terminal = sys.argv[2]
    outcome = sys.argv[3] if len(sys.argv) > 3 else None

    t0 = time.time()
    print(f"[mini_worker] start: task={task_id} target={terminal}", flush=True)

    # Poll until task is in backlog (max 30s)
    for i in range(60):
        st = _raw_query(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) "
            f"RETURN s.id AS sid",
            {"id": task_id})
        if st and st[0]["sid"] == STATUS_BACKLOG:
            print(f"[mini_worker] found backlog after {time.time()-t0:.1f}s ({i} polls)", flush=True)
            break
        time.sleep(0.5)
    else:
        status = st[0]["sid"] if st else "NO_STATUS_EDGE"
        print(f"TIMEOUT: task never reached backlog (last seen: {status}). "
              f"Is TaskCreate() being called?", file=sys.stderr)
        sys.exit(1)

    # Claim (v4: no HMAC check, just verifies backlog + deps)
    print(f"[mini_worker] claiming...", flush=True)
    cr = json.loads(Claim(task_id=task_id))
    print(f"[mini_worker] claim result: {cr.get('error', 'OK')} ({time.time()-t0:.1f}s)", flush=True)
    if "error" in cr:
        print(f"CLAIM_FAILED: {cr}", file=sys.stderr)
        sys.exit(2)

    # Transition to terminal
    kwargs = {"task_id": task_id, "status": terminal}
    if outcome:
        kwargs["outcome"] = outcome
    print(f"[mini_worker] updating to {terminal}...", flush=True)
    TaskUpdate(**kwargs)
    print(f"[mini_worker] done ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
