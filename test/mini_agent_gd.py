#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mini agent for game day live dispatch tests.

Simulates kiro-cli: sits at a prompt, reads pasted instruction,
parses task ID, TaskUpdate(done). Runs inside a tmux pane.

The process name MUST be "kiro-cli" for the agent-ready check to pass.
Launch via: exec -a kiro-cli python3 test/mini_agent_gd.py

Environment:
    NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json, os, re, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Set process name in /proc/pid/comm (Linux only, best-effort)
try:
    import ctypes
    ctypes.CDLL("libc.so.6", use_errno=True).prctl(15, b"kiro-cli", 0, 0, 0)
except Exception:
    pass

from neptune_memory.server import TaskUpdate, TaskGet


def main():
    print("[mini-agent] ready — waiting for dispatch instruction", flush=True)
    # Two-phase prompt: first print the full text (for agent-ready check),
    # then on a new line print just "›  " so typed text appears as
    # "›  human text here" (for EBUSY detection).
    print("›  ask a question or describe a task", flush=True)
    sys.stdout.write("›  ")
    sys.stdout.flush()

    # Read lines from stdin (pasted by tmux-dispatch-task)
    while True:
        try:
            line = input()
        except EOFError:
            break

        line = line.strip()
        if not line:
            continue

        print(f"[mini-agent] received: {line[:100]}...", flush=True)

        # Parse task ID from dispatch instruction
        # Format: "[dispatch-system] Task T-xxxxxxxx dispatched by ..."
        match = re.search(r'(T-[0-9a-f]{8})', line)
        if not match:
            print(f"[mini-agent] no task ID found in instruction", flush=True)
            continue

        task_id = match.group(1)
        print(f"[mini-agent] task_id={task_id}", flush=True)

        try:
            # Optional delay — for ESC cancel tests that need the agent to stay working
            delay = int(os.environ.get("MINI_AGENT_DELAY", "0"))
            if delay > 0:
                print(f"[mini-agent] delaying {delay}s before completing", flush=True)
                time.sleep(delay)

            # Task is already active (supervisor Claimed it). Just execute and mark done.
            TaskUpdate(task_id=task_id, status="done",
                       outcome="Game day test: mini-agent completed successfully")
            print(f"[mini-agent] Marked {task_id} done", flush=True)

        except Exception as e:
            print(f"[mini-agent] ERROR: {e}", flush=True)
            try:
                TaskUpdate(task_id=task_id, status="failed",
                           outcome=f"Mini-agent error: {str(e)[:200]}")
            except Exception:
                pass

    print("[mini-agent] stdin closed, exiting", flush=True)


if __name__ == "__main__":
    main()
