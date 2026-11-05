#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Generation-tagged dispatch queue (memory:dispatch_gen).

Every Submit queues pending/<iri>.g<n+1> and then bumps memory:dispatch_gen;
Claim(gen) accepts only the newest generation; every supervisor drop names
one exact generation. Model: features/tlaplus/dispatch/DispatchGen_v1/DispatchGen_v1.tla.

Tests:
  DG01: entry names round-trip; a bare legacy name is generation 0.
  DG02: each Submit queues a new generation; dispatchedBy recorded per Submit.
  DG03: Claim(gen) rejects an older generation with stale_gen, accepts the newest.
  DG04: cancel -> retry -> Submit while the old file exists: a real supervisor
        dispatch pass drops the old generation and launches the retry.
  DG05: TaskUpdate(superseded) re-submits a backlog dependent (frontier).
  DG06: TaskCancel leaves pending/ alone (the supervisor drops it).
  DG07: a Submit that cannot enqueue asks nothing (file first);
        the next Submit queues a claimable generation.
  DG08: with no gen-aware supervisor, Submit writes the legacy bare name
        (still bumping dispatch_gen), and Claim(gen=None) accepts it.
  DG09: supervisor_reads_gen / supervisor_keeps_future_gen follow the version
        in supervisor.meta.
  DG10: an older gen-aware supervisor keeps the bump-first order.

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.server import Claim, TaskCancel
from neptune_memory.graph import _query_read, _store_edge
from neptune_memory.vocab import MEMORY_DISPATCHED_BY, DCTERMS_REQUIRES
from neptune_memory.dispatch import (
    entry_name, split_entry, encode_task_iri, list_pending_entries,
    unlink_pending, is_pending,
)
import neptune_memory.dispatch as _dispatch
from unittest import mock

# These tests exercise generation files: act as if a gen-aware supervisor
# holds the partition (DG08/DG09 cover the gate itself).
_real_reads_gen = _dispatch.supervisor_reads_gen
mock.patch.object(_dispatch, "supervisor_reads_gen", return_value=True).start()
_real_keeps_future = _dispatch.supervisor_keeps_future_gen
mock.patch.object(_dispatch, "supervisor_keeps_future_gen", return_value=True).start()


def _scope():
    return json.loads(ScopeCreate("test-dispatch-gen", kind="project"))["id"]


def _task(sid, title):
    return json.loads(TaskCreate(title=title, scope_id=sid))["id"]


def _gens(task_id):
    return sorted(g for i, g, _n in list_pending_entries() if i == task_id)


def _edges(task_id):
    rows = _query_read(
        f"MATCH (t {{id: $tid}})-[e:`{MEMORY_DISPATCHED_BY}`]->() RETURN count(e) AS c",
        {"tid": task_id})
    return rows[0]["c"] if rows else 0


@test("DG01: entry names round-trip; a bare legacy name is generation 0")
def _():
    iri = "https://example.invalid/task/T-0000dg01"
    assert split_entry(entry_name(iri, 7)) == (iri, 7)
    assert split_entry(encode_task_iri(iri)) == (iri, 0)
    assert entry_name(iri, 0) == encode_task_iri(iri)
    for bad in (encode_task_iri(iri) + ".x1", encode_task_iri(iri) + ".g",
                encode_task_iri(iri) + ".g0", encode_task_iri(iri) + ".g01",
                encode_task_iri(iri) + "x"):
        try:
            split_entry(bad)
            assert False, f"accepted {bad!r}"
        except ValueError:
            pass


@test("DG02: each Submit queues a new generation; dispatchedBy recorded per Submit")
def _():
    tid = _task(_scope(), "DG02")
    try:
        r1 = json.loads(Submit(task_id=tid))
        r2 = json.loads(Submit(task_id=tid))
        assert r1["dispatch_gen"] == 1 and r2["dispatch_gen"] == 2, (r1, r2)
        assert _gens(tid) == [1, 2], _gens(tid)
        assert _edges(tid) == 2
    finally:
        unlink_pending(tid)


@test("DG03: Claim(gen) rejects an older generation with stale_gen, accepts the newest")
def _():
    tid = _task(_scope(), "DG03")
    try:
        Submit(task_id=tid)
        Submit(task_id=tid)
        r = json.loads(Claim(task_id=tid, gen=1))
        assert r.get("error") == "stale_gen", r
        r = json.loads(Claim(task_id=tid, gen=2))
        assert "error" not in r, r
    finally:
        unlink_pending(tid)


@test("DG04: cancel -> retry -> Submit: a supervisor pass drops the old gen, launches the retry")
def _():
    import importlib.machinery, importlib.util, tempfile, pathlib
    tid = _task(_scope(), "DG04")
    home = tempfile.mkdtemp(prefix="dg04-")            # isolated dispatch queue
    with mock.patch.dict(os.environ, {"HOME": home}):
        Submit(task_id=tid)                                  # gen 1
        assert "error" not in json.loads(Claim(task_id=tid, gen=1))
        TaskCancel(task_id=tid)                              # failed
        TaskUpdate(task_id=tid, status="backlog")            # retry
        r = json.loads(Submit(task_id=tid))                  # gen 2
        assert r["dispatch_gen"] == 2, r
        assert _gens(tid) == [1, 2], _gens(tid)
        path = str(pathlib.Path(__file__).resolve().parent.parent / "bin" / "worker-supervisor")
        loader = importlib.machinery.SourceFileLoader("worker_supervisor_dg04", path)
        sup = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(sup)
        launched = []
        sup._launch_worker = lambda iri, *a, **_k: launched.append((iri, a[-1])) or os.getpid()  # USI: session_id kw
        sup._throttle_after_launch = lambda: None
        try:
            checked, claimed, counts = sup.phase_dispatch(4, "x", "", "strands")
        finally:
            for i, g, _n in sup.list_active_entries(tid):
                sup.unlink_active(tid, g)
            sup.unlink_pid(tid)
            unlink_pending(tid)
        assert counts["dropped_stale_gen"] == 1, counts
        assert launched == [(tid, 2)], launched              # gen 2 only
        assert claimed == 1


@test("DG05: TaskUpdate(superseded) re-submits a backlog dependent (frontier)")
def _():
    sid = _scope()
    a = _task(sid, "DG05 A")
    b = _task(sid, "DG05 B")
    _store_edge(b, DCTERMS_REQUIRES, a)
    try:
        Submit(task_id=b)                                    # gen 1, deps unmet
        unlink_pending(b, 1)                                 # lost file (pre-2.41.x soft eviction)
        assert not is_pending(b)
        TaskUpdate(task_id=a, status="superseded", outcome="give up")
        assert _gens(b) == [2], _gens(b)
    finally:
        unlink_pending(a)
        unlink_pending(b)


@test("DG07: a Submit that cannot enqueue asks nothing; the next Submit is claimable")
def _():
    import errno
    import neptune_memory.server as srv
    tid = _task(_scope(), "DG07")
    try:
        Submit(task_id=tid)                                  # gen 1 queued
        def full(*a, **k):
            raise OSError(errno.ENOSPC, "full")
        with mock.patch.object(srv, "_dispatch_enqueue", side_effect=full):
            r = json.loads(Submit(task_id=tid))              # file first: no bump
        assert r.get("error") == "queue_full", r
        assert _gens(tid) == [1], _gens(tid)
        r = json.loads(Submit(task_id=tid))                  # gen 2
        assert r["dispatch_gen"] == 2 and _gens(tid) == [1, 2], (r, _gens(tid))
        assert json.loads(Claim(task_id=tid, gen=1)).get("error") == "stale_gen"
        assert "error" not in json.loads(Claim(task_id=tid, gen=2))
    finally:
        unlink_pending(tid)


@test("DG08: no gen-aware supervisor -> legacy bare name; Claim(gen=None) accepts it")
def _():
    tid = _task(_scope(), "DG08")
    try:
        with mock.patch.object(_dispatch, "supervisor_reads_gen", return_value=False), \
             mock.patch.object(_dispatch, "supervisor_keeps_future_gen", return_value=False):
            r = json.loads(Submit(task_id=tid))
        assert r["dispatch_gen"] == 1, r                      # graph bumped anyway
        assert _gens(tid) == [0], _gens(tid)                  # bare legacy name
        assert "error" not in json.loads(Claim(task_id=tid, gen=None))
    finally:
        unlink_pending(tid)


@test("DG09: supervisor_reads_gen follows the last supervisor's meta version")
def _():
    import tempfile
    home = tempfile.mkdtemp(prefix="dg09-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        root = _dispatch._ensure_dirs()
        meta = root / "supervisor.meta"
        assert not _real_reads_gen(), "no meta: no supervisor has run"
        meta.write_text(json.dumps({"pid": 1, "graph_id": "g"}))
        assert not _real_reads_gen(), "old supervisor (no version)"
        meta.write_text(json.dumps({"pid": 1, "version": "2.39.8"}))
        assert not _real_reads_gen(), "pre-gen version"
        meta.write_text(json.dumps({"pid": 2**22 + 12345,
                                    "version": _dispatch.DISPATCH_GEN_MIN_VERSION}))
        assert _real_reads_gen(), "gen-aware, even while it is not running"
        assert not _real_keeps_future(), "gen-aware but drops future files"
        meta.write_text(json.dumps({"pid": 1, "version": _dispatch.FILE_FIRST_MIN_VERSION}))
        assert _real_reads_gen() and _real_keeps_future()
        meta.write_text("{torn")
        assert not _real_reads_gen() and not _real_keeps_future()


@test("DG10: gen-aware supervisor older than file-first -> bump first, then .g<gen>")
def _():
    import errno
    import neptune_memory.server as srv
    tid = _task(_scope(), "DG10")
    try:
        with mock.patch.object(_dispatch, "supervisor_keeps_future_gen", return_value=False):
            r = json.loads(Submit(task_id=tid))
            assert r["dispatch_gen"] == 1 and _gens(tid) == [1], (r, _gens(tid))
            def full(*a, **k):
                raise OSError(errno.ENOSPC, "full")
            with mock.patch.object(srv, "_dispatch_enqueue", side_effect=full):
                r = json.loads(Submit(task_id=tid))      # bumped, then no file
            assert r.get("error") == "queue_full", r
        assert json.loads(Claim(task_id=tid, gen=1)).get("error") == "stale_gen"
    finally:
        unlink_pending(tid)


@test("DG06: TaskCancel leaves pending/ alone (the supervisor drops it)")
def _():
    tid = _task(_scope(), "DG06")
    try:
        Submit(task_id=tid)
        TaskCancel(task_id=tid)
        assert _gens(tid) == [1], "TaskCancel removed the pending file"
        r = json.loads(Claim(task_id=tid, gen=1))
        assert r.get("error") == "not_ready", r
    finally:
        unlink_pending(tid)


if __name__ == "__main__":
    print(f"\n{'='*60}")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
    print(f"{'='*60}")
