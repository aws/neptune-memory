#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Capture worker for ARG_MAX integration test.

Receives the prompt as the last CLI arg. Writes prompt info and task info
to JSON files in the directory specified by CAPTURE_DIR env var.
Then marks the task done.

NOTE: The task is already claimed (status=active) by the time this runs.
The test must call Claim() before spawning worker-loop.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neptune_memory.server import TaskGet, TaskUpdate

capture_dir = os.environ.get("CAPTURE_DIR", "/tmp")

# The prompt is the last positional arg
prompt = sys.argv[-1] if len(sys.argv) > 1 else ""

# Write prompt info (always — even if later steps fail)
with open(os.path.join(capture_dir, "captured_prompt.json"), "w") as f:
    json.dump({"prompt_len": len(prompt), "prompt": prompt,
               "cwd": os.getcwd(), "argv": sys.argv}, f)

# Extract task_id from the prompt
m = re.search(r"(T-[a-f0-9]{8})", prompt)
if not m:
    print(f"ERROR: no task_id in prompt: {prompt[:200]}", file=sys.stderr)
    with open(os.path.join(capture_dir, "error.json"), "w") as f:
        json.dump({"error": "no task_id in prompt", "prompt_preview": prompt[:200]}, f)
    sys.exit(1)

task_id = m.group(1)

# Read the full task via TaskGet — proves worker CAN access large descriptions
try:
    full_task = json.loads(TaskGet(task_id=task_id))
    task_desc = full_task.get("task", {}).get("description", "")
    with open(os.path.join(capture_dir, "task_info.json"), "w") as f:
        json.dump({"desc_len": len(task_desc), "desc_preview": task_desc[:100]}, f)
except Exception as e:
    with open(os.path.join(capture_dir, "error.json"), "w") as f:
        json.dump({"error": f"TaskGet failed: {e}", "task_id": task_id}, f)
    print(f"ERROR: TaskGet failed for {task_id}: {e}", file=sys.stderr)
    sys.exit(2)

# Mark done
try:
    TaskUpdate(
        task_id=task_id,
        status="done",
        outcome=f"prompt_len={len(prompt)}, desc_len={len(task_desc)}"
    )
    print(f"OK: {task_id} done (prompt={len(prompt)}, desc={len(task_desc)})")
except Exception as e:
    with open(os.path.join(capture_dir, "error.json"), "w") as f:
        json.dump({"error": f"TaskUpdate failed: {e}", "task_id": task_id}, f)
    print(f"ERROR: TaskUpdate failed for {task_id}: {e}", file=sys.stderr)
    sys.exit(3)
