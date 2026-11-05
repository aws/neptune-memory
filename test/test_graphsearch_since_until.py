#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for GraphSearch since/until UTC validation."""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403


@test("since without Z suffix returns error", preamble=False)
def _():
    result = json.loads(GraphSearch("test", since="2026-01-01T00:00:00"))
    assert "error" in result
    assert "UTC" in result["error"]


@test("until without Z suffix returns error", preamble=False)
def _():
    result = json.loads(GraphSearch("test", until="2026-01-01T00:00:00"))
    assert "error" in result
    assert "UTC" in result["error"]


@test("since with Z suffix is accepted")
def _():
    result = json.loads(GraphSearch("test", since="2026-01-01T00:00:00Z"))
    assert "error" not in result


@test("until with Z suffix is accepted", preamble=False)
def _():
    result = json.loads(GraphSearch("test", until="2026-01-01T00:00:00Z"))
    assert "error" not in result


@test("since with timezone offset returns error", preamble=False)
def _():
    result = json.loads(GraphSearch("test", since="2026-01-01T05:00:00+05:00"))
    assert "error" in result
    assert "UTC" in result["error"]


# ── Multi-type vertexFilter tests ──────────────────────────────────────────────

@test("GraphSearch single type does not error")
def _():
    result = json.loads(GraphSearch("anything", types=["task"]))
    assert "error" not in result, f"Single-type search should not error: {result}"
    assert result.get("method") in ("vector", "keyword")


@test("GraphSearch multi-type does not error", preamble=False)
def _():
    result = json.loads(GraphSearch("anything", types=["task", "decision"]))
    assert "error" not in result, f"Multi-type search should not error: {result}"
    assert result.get("method") in ("vector", "keyword")


@test("GraphSearch multi-type with three types does not error", preamble=False)
def _():
    result = json.loads(GraphSearch("anything", types=["task", "decision", "procedure"]))
    assert "error" not in result, f"Three-type search should not error: {result}"
    assert result.get("method") in ("vector", "keyword")
