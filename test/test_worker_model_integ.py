#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""End-to-end per-task model data path (graph test).

Verifies the path worker-loop actually uses:
  TaskCreate(model=X) -> TaskGet(task_id) (full mode) -> ["task"]
  -> _task_model(task) == X

TaskGet builds the task via graph._describe_batch, which compacts property
IRIs; if the key came back as anything other than "memory:model" the
worker feature would silently no-op. test_worker_model.py covers
_task_model in isolation; this covers the graph round-trip.

Tests:
  WM01: TaskCreate(model=...) -> TaskGet task["memory:model"] and _task_model.
  WM02: TaskCreate without model -> no memory:model, _task_model is None.
  WM03: TaskCreate(model="--trust-all-tools") is rejected; no Task created.
  WM04: TaskCreate(model="") -> task created, no memory:model.

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json, os, re, sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.graph import _query_read

_WL_SRC = (Path(__file__).resolve().parent.parent / "bin" / "worker-loop").read_text()


def _extract_function(source: str, func_name: str) -> str:
    """Same extraction as test_worker_model.py (worker-loop isn't importable)."""
    lines = source.split('\n')
    start = next(i for i, l in enumerate(lines) if l.startswith(f'def {func_name}('))
    body = [lines[start]]
    for line in lines[start + 1:]:
        if line and not line[0].isspace() and (
                line.startswith(('def ', 'class ', '# ---'))):
            break
        body.append(line)
    return '\n'.join(body)


_ns = {"sys": sys, "re": re}
exec(_extract_function(_WL_SRC, "_task_model"), _ns)
_task_model = _ns["_task_model"]


def _make_scope():
    s = json.loads(ScopeCreate('test-worker-model-integ', kind='project'))
    return s['id']


def _get_task(task_id: str) -> dict:
    # Exactly what worker-loop does: json.loads(TaskGet(task_id))["task"]
    return json.loads(TaskGet(task_id))["task"]


@test("WM01: TaskCreate(model) -> TaskGet -> _task_model round-trip")
def test_WM01_model_round_trip():
    sid = _make_scope()
    t = json.loads(TaskCreate(title="WM01 task", scope_id=sid,
                              model="claude-haiku-4.5"))
    assert "error" not in t, f"TaskCreate failed: {t}"
    task = _get_task(t["id"])
    assert task.get("memory:model") == "claude-haiku-4.5", (
        f"expected task['memory:model']=='claude-haiku-4.5'; "
        f"model-ish keys: { {k: v for k, v in task.items() if 'model' in k.lower()} }; "
        f"all keys: {sorted(task.keys())}")
    assert _task_model(task) == "claude-haiku-4.5", (
        f"_task_model returned {_task_model(task)!r}")


@test("WM02: TaskCreate without model -> no memory:model, _task_model None")
def test_WM02_no_model():
    sid = _make_scope()
    t = json.loads(TaskCreate(title="WM02 task", scope_id=sid))
    assert "error" not in t, f"TaskCreate failed: {t}"
    task = _get_task(t["id"])
    assert "memory:model" not in task, f"unexpected memory:model: {task.get('memory:model')!r}"
    assert _task_model(task) is None


@test("WM03: TaskCreate(model='--trust-all-tools') rejected, no Task created")
def test_WM03_invalid_model_rejected():
    sid = _make_scope()
    title = "WM03 bad-model task"
    rejected = False
    try:
        r = TaskCreate(title=title, scope_id=sid, model="--trust-all-tools")
        parsed = json.loads(r)
        rejected = isinstance(parsed, dict) and "error" in parsed
        assert rejected, f"Expected error response, got: {r}"
    except GraphError as e:  # noqa: F405 — exported by harness
        rejected = True
        assert "Invalid model" in str(e), str(e)
    assert rejected
    rows = _query_read(
        f"MATCH (t) WHERE t.`{DCTERMS}title` = $title RETURN t.id AS id",  # noqa: F405
        {"title": title})
    assert not rows, f"Task with invalid model was created: {rows}"



@test("WM04: TaskCreate(model='') -> task created, no memory:model")
def test_WM04_empty_model_is_unset():
    sid = _make_scope()
    t = json.loads(TaskCreate(title="WM04 task", scope_id=sid, model=""))
    assert "error" not in t, f"TaskCreate(model='') failed: {t}"
    task = _get_task(t["id"])
    assert "memory:model" not in task, f"unexpected memory:model: {task.get('memory:model')!r}"
    assert _task_model(task) is None


if __name__ == "__main__":
    pass  # tests run at import time via @test decorator
