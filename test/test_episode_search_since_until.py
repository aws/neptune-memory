#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for episode_search since/until date-range filtering."""
import json, os, sys, tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.episodes import _HOST


def _make_ep_dir(base, date="2026-05-14"):
    d = base / "test-graph" / "testuser" / _HOST / date
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_jsonl(path, docs):
    with open(path, "w") as f:
        for doc in docs:
            f.write(json.dumps(doc) + "\n")


def _with_ep_env(fn):
    with tempfile.TemporaryDirectory() as tmp:
        old = os.environ.copy()
        os.environ["NEPTUNE_MEMORY_EPISODE_DIR"] = tmp
        os.environ["NEPTUNE_GRAPH_ID"] = "test-graph"
        os.environ["USER"] = "testuser"
        os.environ.pop("NEPTUNE_MEMORY_USER_LOGIN", None)
        try:
            fn(Path(tmp))
        finally:
            os.environ.clear()
            os.environ.update(old)


# ── Test: since filters out older episodes ────────────────────────────

@test("episode_search since filters out older episodes", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d1 = _make_ep_dir(tmp, "2026-05-10")
        d2 = _make_ep_dir(tmp, "2026-05-15")
        _write_jsonl(d1 / "proj_s1.jsonl", [{"dcterms:description": "old", "dcterms:created": "2026-05-10T08:00:00Z"}])
        _write_jsonl(d2 / "proj_s1.jsonl", [{"dcterms:description": "new", "dcterms:created": "2026-05-15T08:00:00Z"}])
        results, _ = episode_search(since="2026-05-12T00:00:00Z")
        assert len(results) == 1
        assert results[0]["description"] == "new"
    _with_ep_env(_inner)


# ── Test: until filters out newer episodes ────────────────────────────

@test("episode_search until filters out newer episodes", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d1 = _make_ep_dir(tmp, "2026-05-10")
        d2 = _make_ep_dir(tmp, "2026-05-15")
        _write_jsonl(d1 / "proj_s1.jsonl", [{"dcterms:description": "old", "dcterms:created": "2026-05-10T08:00:00Z"}])
        _write_jsonl(d2 / "proj_s1.jsonl", [{"dcterms:description": "new", "dcterms:created": "2026-05-15T08:00:00Z"}])
        results, _ = episode_search(until="2026-05-12T00:00:00Z")
        assert len(results) == 1
        assert results[0]["description"] == "old"
    _with_ep_env(_inner)


# ── Test: since+until together gives correct range ────────────────────

@test("episode_search since+until gives correct range", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d1 = _make_ep_dir(tmp, "2026-05-10")
        d2 = _make_ep_dir(tmp, "2026-05-13")
        d3 = _make_ep_dir(tmp, "2026-05-18")
        _write_jsonl(d1 / "proj_s1.jsonl", [{"dcterms:description": "before", "dcterms:created": "2026-05-10T08:00:00Z"}])
        _write_jsonl(d2 / "proj_s1.jsonl", [{"dcterms:description": "in-range", "dcterms:created": "2026-05-13T12:00:00Z"}])
        _write_jsonl(d3 / "proj_s1.jsonl", [{"dcterms:description": "after", "dcterms:created": "2026-05-18T08:00:00Z"}])
        results, _ = episode_search(since="2026-05-12T00:00:00Z", until="2026-05-15T00:00:00Z")
        assert len(results) == 1
        assert results[0]["description"] == "in-range"
    _with_ep_env(_inner)


# ── Test: directory pre-filter skips dirs outside range ───────────────

@test("episode_search directory pre-filter skips dirs outside range", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        # Create dirs for 2026-05-01 and 2026-05-20
        d1 = _make_ep_dir(tmp, "2026-05-01")
        d2 = _make_ep_dir(tmp, "2026-05-20")
        _write_jsonl(d1 / "proj_s1.jsonl", [{"dcterms:description": "early", "dcterms:created": "2026-05-01T23:59:59Z"}])
        _write_jsonl(d2 / "proj_s1.jsonl", [{"dcterms:description": "late", "dcterms:created": "2026-05-20T00:00:01Z"}])
        # since=2026-05-10 means dir 2026-05-01 can be skipped entirely
        # until=2026-05-15 means dir 2026-05-20 can be skipped entirely
        results, _ = episode_search(since="2026-05-10T00:00:00Z", until="2026-05-15T00:00:00Z")
        assert len(results) == 0
    _with_ep_env(_inner)


# ── Test: no since/until returns all (backward compat) ────────────────

@test("episode_search no since/until returns all episodes", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d1 = _make_ep_dir(tmp, "2026-05-01")
        d2 = _make_ep_dir(tmp, "2026-05-20")
        _write_jsonl(d1 / "proj_s1.jsonl", [{"dcterms:description": "early", "dcterms:created": "2026-05-01T10:00:00Z"}])
        _write_jsonl(d2 / "proj_s1.jsonl", [{"dcterms:description": "late", "dcterms:created": "2026-05-20T10:00:00Z"}])
        results, _ = episode_search()
        assert len(results) == 2
    _with_ep_env(_inner)


# ── Test: since is inclusive (>=) ─────────────────────────────────────

@test("episode_search since is inclusive (boundary)", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(tmp, "2026-05-14")
        _write_jsonl(d / "proj_s1.jsonl", [{"dcterms:description": "exact", "dcterms:created": "2026-05-14T12:00:00Z"}])
        results, _ = episode_search(since="2026-05-14T12:00:00Z")
        assert len(results) == 1, "since should be inclusive (>=)"
    _with_ep_env(_inner)


# ── Test: until is exclusive (<) ──────────────────────────────────────

@test("episode_search until is exclusive (boundary)", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(tmp, "2026-05-14")
        _write_jsonl(d / "proj_s1.jsonl", [{"dcterms:description": "exact", "dcterms:created": "2026-05-14T12:00:00Z"}])
        results, _ = episode_search(until="2026-05-14T12:00:00Z")
        assert len(results) == 0, "until should be exclusive (<)"
    _with_ep_env(_inner)
