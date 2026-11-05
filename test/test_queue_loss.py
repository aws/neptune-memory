#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Queue-loss fix: an asked task is never stranded.

These tests check three things. Submit creates the pending file for generation n+1
first, writes the dispatch record, and only then CAS-bumps memory:dispatch_gen from n to n+1. The supervisor
never drops a future-generation file and never soft-evicts. Instead, a batched
dependency poll claims tasks whose dependencies are final and marks blocked those
with a failed dependency. Model: features/tlaplus/dispatch/DispatchGen_v2.

Tests:
  QL01: a crash at the bump leaves an inert future file and no ask; the next
        Submit reuses that file (EEXIST) and bumps to it.
  QL02: a Submit overtaken by a concurrent Submit of the same generation
        (record CAS miss) never unlinks the shared file; the task runs once.
  QL03: a failed dispatch record: file-first asks nothing (record before the
        bump); the bump-first path emits SubmitAfterBumpFailure.
  QL04: the dependency poll query reports status, generation, unfinished deps
        and failed deps for every queued task, in one read.
  QL05: real supervisor: a waiting dependent keeps its file; once a hidden actor
        finishes the dependency (no frontier expansion), the next poll claims
        and launches it.
  QL06: real supervisor: a failed dependency marks the waiting task blocked
        and drops its file.
  QL07: real supervisor: an inert future-generation file is kept, and a later
        Submit makes it claimable.
  QL08: claim mark: a stale Submit recreates the file of a generation that
        already ran; after a reset Claim says gen_consumed and the supervisor
        drops it. A new Submit still runs the task.
  QL09: claim mark: a crash between Claim and the rename, then a reset: the
        surviving file is not claimed again.
  QL10: a reset task still runs on a surviving never-claimed file.
  QL11: legacy bare files are renamed to .g<dispatch_gen> (never claimed
        blind); a never-bumped task's bare file is claimed at gen 0 and marked.
  QL12: migrate_bare finishes a move interrupted between link and unlink.
  QL13: a Submit whose bump lost to a generation that then ran and was reset
        returns conflict, not "submitted".
  QL14: a gen-blind Claim marks the current generation consumed.

Requires:
  NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION
"""
import json, os, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.server import Claim
from neptune_memory.graph import _query_read, _store_edge
from neptune_memory.vocab import DCTERMS_REQUIRES, MEMORY_DISPATCH_GEN, MEMORY_CLAIMED_GEN
from neptune_memory.dispatch import list_pending_entries, unlink_pending, enqueue
import neptune_memory.dispatch as _dispatch
import neptune_memory.server as srv
from unittest import mock

mock.patch.object(_dispatch, "supervisor_reads_gen", return_value=True).start()
mock.patch.object(_dispatch, "supervisor_keeps_future_gen", return_value=True).start()


def _scope():
    return json.loads(ScopeCreate("test-queue-loss", kind="project"))["id"]


def _task(sid, title):
    return json.loads(TaskCreate(title=title, scope_id=sid))["id"]


def _gens(task_id):
    return sorted(g for i, g, _n in list_pending_entries() if i == task_id)


def _graph_gen(task_id):
    rows = _query_read(
        f"MATCH (t {{id: $id}}) RETURN coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) AS g",
        {"id": task_id})
    return int(rows[0]["g"])


def _load_supervisor(name):
    import importlib.machinery, importlib.util, pathlib
    path = str(pathlib.Path(__file__).resolve().parent.parent / "bin" / "worker-supervisor")
    loader = importlib.machinery.SourceFileLoader(name, path)
    sup = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(sup)
    sup._throttle_after_launch = lambda: None
    return sup


def _tick(sup, launched):
    """One dispatch pass with a fresh dependency poll."""
    sup._dep_poll_age = sup.DEP_POLL_TICKS
    sup._launch_worker = lambda iri, *a, **_k: launched.append((iri, a[-1])) or os.getpid()  # **_k: session_id=
    return sup.phase_dispatch(4, "x", "", "strands")


def _cleanup(sup, *tids):
    for tid in tids:
        for _i, g, _n in sup.list_active_entries(tid):
            sup.unlink_active(tid, g)
        sup.unlink_pid(tid)
        unlink_pending(tid)


@test("QL01: crash at the bump -> inert future file, no ask; next Submit reuses it")
def _():
    tid = _task(_scope(), "QL01")
    real_write = srv._query_write

    def crash_on_bump(q, *a, **k):
        if f"SET t.`{MEMORY_DISPATCH_GEN}`" in q:
            raise RuntimeError("process died")
        return real_write(q, *a, **k)
    try:
        with mock.patch.object(srv, "_query_write", side_effect=crash_on_bump):
            try:
                r = Submit(task_id=tid)                    # error JSON or raise
                assert "error" in json.loads(r), r
            except AssertionError:
                raise
            except Exception:
                pass
        assert _gens(tid) == [1], _gens(tid)               # file exists
        assert _graph_gen(tid) == 0                        # nothing asked
        r = json.loads(Submit(task_id=tid))
        assert r["dispatch_gen"] == 1, r                   # bumped to that file
        assert _gens(tid) == [1], _gens(tid)               # EEXIST reused it
        assert "error" not in json.loads(Claim(task_id=tid, gen=1))
    finally:
        unlink_pending(tid)


@test("QL02: a Submit overtaken by a concurrent one never unlinks the shared file")
def _():
    tid = _task(_scope(), "QL02")
    real_enqueue = srv._dispatch_enqueue
    state = {"inner": False}

    def racing_enqueue(task_iri, gen):
        created = real_enqueue(task_iri, gen)
        if not state["inner"]:
            state["inner"] = True
            inner = json.loads(Submit(task_id=tid))        # EEXIST, records, bumps to 1
            assert inner["dispatch_gen"] == 1, inner
        return created
    try:
        with mock.patch.object(srv, "_dispatch_enqueue", side_effect=racing_enqueue):
            r = json.loads(Submit(task_id=tid))            # record CAS on gen 0 misses
        assert r.get("error") == "record_failed", r
        assert _gens(tid) == [1], _gens(tid)               # shared g1 never unlinked
        assert _graph_gen(tid) == 1
        assert "error" not in json.loads(Claim(task_id=tid, gen=1))
    finally:
        unlink_pending(tid)


@test("QL03: record failure: file-first asks nothing; bump-first emits SubmitAfterBumpFailure")
def _():
    real_write = srv._query_write
    emitted = []
    real_emit = srv.telemetry.emit

    def fail_record(q, *a, **k):
        if srv.MEMORY_DISPATCHED_BY in q:
            return []                                       # CAS miss
        return real_write(q, *a, **k)

    def rec(name, *a, **k):
        emitted.append((name, a, k))
        return real_emit(name, *a, **k)
    sid = _scope()
    t1, t2 = _task(sid, "QL03 file-first"), _task(sid, "QL03 bump-first")
    try:
        with mock.patch.object(srv, "_query_write", side_effect=fail_record), \
             mock.patch.object(srv.telemetry, "emit", side_effect=rec):
            r = json.loads(Submit(task_id=t1))
            assert r.get("error") == "record_failed", r
            assert _graph_gen(t1) == 0 and _gens(t1) == [1]   # no ask; inert file kept
            assert not [e for e in emitted if e[0] == "SubmitAfterBumpFailure"]
            with mock.patch.object(_dispatch, "supervisor_keeps_future_gen", return_value=False):
                r = json.loads(Submit(task_id=t2))
            assert r.get("error") == "record_failed", r
            assert _graph_gen(t2) == 1
        hits = [e for e in emitted if e[0] == "SubmitAfterBumpFailure"]
        assert len(hits) == 1, emitted
        props = hits[0][2]["properties"]
        assert props["step"] == "dispatch_record", props
        assert hits[0][1][1] == "error"                    # Status dimension
    finally:
        unlink_pending(t1)
        unlink_pending(t2)


@test("QL04: the dependency poll reports status, gen, unfinished and failed deps")
def _():
    sid = _scope()
    a, b, c, d = (_task(sid, f"QL04 {x}") for x in "ABCD")
    _store_edge(d, DCTERMS_REQUIRES, a)                    # backlog: unfinished
    _store_edge(d, DCTERMS_REQUIRES, b)                    # done: final
    _store_edge(d, DCTERMS_REQUIRES, c)                    # failed
    Claim(task_id=b)
    TaskUpdate(task_id=b, status="done", outcome="x")
    Claim(task_id=c)
    TaskUpdate(task_id=c, status="failed", outcome="x")
    sup = _load_supervisor("worker_supervisor_ql04")
    snap = sup._dep_poll([a, d, "https://example.invalid/task/T-00000000"])
    assert set(snap) == {a, d}, snap                       # missing task: no row
    assert snap[a][0] == sup.STATUS_BACKLOG and snap[a][2] == 0 and snap[a][3] == []
    status, gen, unfinished, failed = snap[d]
    assert status == sup.STATUS_BACKLOG and gen == 0
    assert unfinished == 2 and failed == [c], snap[d]


@test("QL05: waiting file kept; hidden-actor done -> next poll claims it")
def _():
    sid = _scope()
    a = _task(sid, "QL05 A")
    b = _task(sid, "QL05 B")
    _store_edge(b, DCTERMS_REQUIRES, a)
    home = tempfile.mkdtemp(prefix="ql05-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        sup = _load_supervisor("worker_supervisor_ql05")
        launched = []
        try:
            Submit(task_id=b)                                  # gen 1, deps unmet
            _c, _cl, counts = _tick(sup, launched)
            assert counts["waiting"] == 1 and launched == [], (counts, launched)
            assert _gens(b) == [1], "waiting file was evicted"
            # Hidden actor: claim + done A directly, no worker-loop frontier.
            assert "error" not in json.loads(Claim(task_id=a))
            TaskUpdate(task_id=a, status="done", outcome="by hand")
            _c, claimed, counts = _tick(sup, launched)
            assert claimed == 1 and launched == [(b, 1)], (counts, launched)
        finally:
            _cleanup(sup, a, b)


@test("QL06: failed dependency -> waiting task blocked, file dropped")
def _():
    sid = _scope()
    a = _task(sid, "QL06 A")
    b = _task(sid, "QL06 B")
    _store_edge(b, DCTERMS_REQUIRES, a)
    home = tempfile.mkdtemp(prefix="ql06-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        sup = _load_supervisor("worker_supervisor_ql06")
        launched = []
        try:
            Submit(task_id=b)
            Claim(task_id=a)
            TaskUpdate(task_id=a, status="failed", outcome="broke")
            _c, _cl, counts = _tick(sup, launched)
            assert counts["evicted_blocked"] == 1, counts
            assert _gens(b) == [] and launched == []
            st = json.loads(TaskGet(task_id=b, mode="status"))["task"]["status"]
            assert st == "blocked", st
        finally:
            _cleanup(sup, a, b)


@test("QL07: inert future file kept by the supervisor; a later Submit claims it")
def _():
    tid = _task(_scope(), "QL07")
    home = tempfile.mkdtemp(prefix="ql07-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        sup = _load_supervisor("worker_supervisor_ql07")
        launched = []
        try:
            enqueue(tid, 1)                                    # Submit died before the bump
            _c, _cl, counts = _tick(sup, launched)
            assert counts["future_gen"] == 1 and _gens(tid) == [1], counts
            assert launched == []
            r = json.loads(Submit(task_id=tid))
            assert r["dispatch_gen"] == 1 and _gens(tid) == [1], (r, _gens(tid))
            _c, claimed, _k = _tick(sup, launched)
            assert claimed == 1 and launched == [(tid, 1)], launched
        finally:
            _cleanup(sup, tid)


def _claimed_gen(task_id):
    rows = _query_read(
        f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY_CLAIMED_GEN}` AS c", {"id": task_id})
    return rows[0]["c"]


def _reset(tid):
    """The run failed and someone reset the task to backlog (no Submit)."""
    TaskUpdate(task_id=tid, status="failed", outcome="run failed")
    TaskUpdate(task_id=tid, status="backlog")


@test("QL08: stale Submit recreates a consumed generation's file -> never run again")
def _():
    tid = _task(_scope(), "QL08")
    home = tempfile.mkdtemp(prefix="ql08-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        sup = _load_supervisor("worker_supervisor_ql08")
        launched = []
        try:
            Submit(task_id=tid)                                # S1: gen 1, file g1
            _c, claimed, _k = _tick(sup, launched)
            assert claimed == 1 and launched == [(tid, 1)], launched
            assert _claimed_gen(tid) == 1
            _cleanup(sup, tid)                                 # the worker exited
            _reset(tid)
            enqueue(tid, 1)                                    # S2 read gen 0, wakes, creates g1
            r = json.loads(Claim(task_id=tid, gen=1, mode="status"))
            assert r.get("error") == "gen_consumed", r
            _c, claimed, counts = _tick(sup, launched)
            assert claimed == 0 and counts["evicted_consumed"] == 1, counts
            assert _gens(tid) == [] and launched == [(tid, 1)], launched
            r = json.loads(Submit(task_id=tid))                # a real new ask still runs
            assert r["dispatch_gen"] == 2, r
            _c, claimed, _k = _tick(sup, launched)
            assert claimed == 1 and launched[-1] == (tid, 2), launched
        finally:
            _cleanup(sup, tid)


@test("QL09: crash between Claim and the rename, then a reset -> not claimed again")
def _():
    tid = _task(_scope(), "QL09")
    home = tempfile.mkdtemp(prefix="ql09-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        sup = _load_supervisor("worker_supervisor_ql09")
        launched = []
        try:
            Submit(task_id=tid)
            assert "error" not in json.loads(Claim(task_id=tid, gen=1, mode="status"))
            assert _gens(tid) == [1]                           # supervisor died before rename
            _reset(tid)
            _c, claimed, counts = _tick(sup, launched)
            assert claimed == 0 and counts["evicted_consumed"] == 1, counts
            assert _gens(tid) == [] and launched == [], launched
        finally:
            _cleanup(sup, tid)


@test("QL10: a reset task still runs on a surviving never-claimed file")
def _():
    tid = _task(_scope(), "QL10")
    home = tempfile.mkdtemp(prefix="ql10-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        sup = _load_supervisor("worker_supervisor_ql10")
        launched = []
        try:
            Submit(task_id=tid)
            TaskUpdate(task_id=tid, status="blocked", outcome="hold")
            TaskUpdate(task_id=tid, status="backlog")
            _c, claimed, _k = _tick(sup, launched)
            assert claimed == 1 and launched == [(tid, 1)], launched
        finally:
            _cleanup(sup, tid)


@test("QL11: legacy bare files: migrated to .g<gen>, or claimed at gen 0 with the mark")
def _():
    sid = _scope()
    t1, t2 = _task(sid, "QL11 bumped"), _task(sid, "QL11 never bumped")
    home = tempfile.mkdtemp(prefix="ql11-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        sup = _load_supervisor("worker_supervisor_ql11")
        launched = []
        try:
            Submit(task_id=t1)                                 # gen 1
            unlink_pending(t1, 1)
            enqueue(t1, 0)                                     # pre-2.39.11 server: bare name
            enqueue(t2, 0)
            _c, claimed, counts = _tick(sup, launched)
            assert counts["migrated_bare"] == 1, counts        # renamed, then
            assert (t1, 1) in launched and _claimed_gen(t1) == 1, launched  # claimed at gen 1
            assert (t2, 0) in launched and _claimed_gen(t2) == 0, launched
            _cleanup(sup, t2)
            _reset(t2)
            enqueue(t2, 0)                                     # bare again after the reset
            _c, _cl, counts = _tick(sup, launched)
            assert counts["evicted_consumed"] == 1 and _gens(t2) == [], counts
        finally:
            _cleanup(sup, t1, t2)


@test("QL13: a Submit whose bump lost to a generation that then ran and was reset reports conflict")
def _():
    tid = _task(_scope(), "QL13")
    real_write = srv._query_write
    state = {"done": False}

    def racing_bump(q, *a, **k):
        if f"SET t.`{MEMORY_DISPATCH_GEN}` = $n + 1" in q and not state["done"]:
            state["done"] = True
            inner = json.loads(Submit(task_id=tid))            # EEXIST on g1, bumps to 1
            assert inner["dispatch_gen"] == 1, inner
            assert "error" not in json.loads(Claim(task_id=tid, gen=1, mode="status"))
            unlink_pending(tid)                                # the run consumed g1
            _reset(tid)
        return real_write(q, *a, **k)
    try:
        with mock.patch.object(srv, "_query_write", side_effect=racing_bump):
            r = json.loads(Submit(task_id=tid))
        assert r.get("error") == "conflict", r                 # not "submitted"
        assert _claimed_gen(tid) == 1
    finally:
        unlink_pending(tid)


@test("QL14: a gen-blind Claim marks the current generation consumed")
def _():
    tid = _task(_scope(), "QL14")
    try:
        Submit(task_id=tid)                                    # gen 1
        assert "error" not in json.loads(Claim(task_id=tid, mode="status"))
        assert _claimed_gen(tid) == 1
        _reset(tid)
        r = json.loads(Claim(task_id=tid, gen=1, mode="status"))
        assert r.get("error") == "gen_consumed", r
    finally:
        unlink_pending(tid)


@test("QL12: migrate_bare: a crash between link and unlink is finished by the next call")
def _():
    tid = _task(_scope(), "QL12")
    home = tempfile.mkdtemp(prefix="ql12-")
    with mock.patch.dict(os.environ, {"HOME": home}):
        try:
            enqueue(tid, 0)
            enqueue(tid, 3)                                    # link done, unlink lost
            assert _dispatch.migrate_bare(tid, 3) == "merged"
            assert _gens(tid) == [3], _gens(tid)
            assert _dispatch.migrate_bare(tid, 3) == "gone"
            enqueue(tid, 0)
            unlink_pending(tid, 3)
            assert _dispatch.migrate_bare(tid, 3) == "migrated" and _gens(tid) == [3]
        finally:
            unlink_pending(tid)


if __name__ == "__main__":
    print(f"\n{'='*60}")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
    print(f"{'='*60}")
