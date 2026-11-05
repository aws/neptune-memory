# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-PROV-01..03 + concurrent Submit: Submit = capacity check -> record -> enqueue.

Design: features/unified-session-identity.md 3c (decision rows 21, 25),
retry the guarded record on ConflictException.
Unit level: the graph is stubbed; the dispatch queue lives under the isolated
test HOME (conftest), keyed by a fake NEPTUNE_GRAPH_ID. No network.
"""
import errno
import json
from unittest.mock import patch

import pytest

from neptune_memory import dispatch, server
from neptune_memory.vocab import MEMORY_DISPATCHED_BY, MEMORY_DISPATCH_GEN

TASK = "https://g-test.example.invalid/task/T-0000aaaa"
SESSION = "https://g-test.example.invalid/session/s-0000bbbb"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-test")
    monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("NEPTUNE_DISPATCH_MAX_PENDING", raising=False)
    # These stubs model the bump-first order (supervisor older than
    # FILE_FIRST_MIN_VERSION); pin it so a real supervisor.meta never flips it.
    monkeypatch.setattr(dispatch, "supervisor_keeps_future_gen", lambda: False)
    from neptune_memory import graph as _g
    monkeypatch.setattr(_g, "_endpoint", "https://g-test.example.invalid")  # F9: no AWS


class Graph:
    """Records the order of graph writes and queue operations."""

    def __init__(self, record_rows=None, record_exc=None):
        self.events = []
        self.record_rows = [{"tid": TASK}] if record_rows is None else record_rows
        self.record_exc = record_exc
        self.record_kwargs = None
        self.gen = 0  # memory:dispatch_gen (2.39.11): Submit bumps it first

    def query_read(self, cypher, params=None, **kw):
        return [{"id": TASK, "status": server.STATUS_BACKLOG}]

    def query_write(self, cypher, params=None, **kw):
        if MEMORY_DISPATCHED_BY not in cypher and MEMORY_DISPATCH_GEN in cypher:
            self.gen += 1  # the CAS-on-backlog bump (no queue event)
            return [{"gen": self.gen}]
        if MEMORY_DISPATCHED_BY in cypher:
            assert (params or {}).get("gen") == self.gen, "record names this generation"
            self.events.append("record")
            self.record_kwargs = kw
            if self.record_exc:
                raise self.record_exc
            return self.record_rows
        return []

    def enqueue(self, task_iri, gen=0):
        self.events.append("enqueue")
        return dispatch.enqueue(task_iri, gen)


def _submit(g, enqueue=None):
    with patch.object(server, "_query_read", side_effect=g.query_read), \
         patch.object(server, "_query_write", side_effect=g.query_write), \
         patch.object(server, "_dispatch_enqueue", side_effect=enqueue or g.enqueue), \
         patch.object(server, "_get_session_id", return_value=SESSION), \
         patch.object(server, "_next_interaction", return_value=None), \
         patch.object(server, "_ensure_agent_node", return_value="actor/AG-x"), \
         patch.object(server, "_task_label_match", return_value="t:`memory:Task`"):
        return json.loads(server.Submit(task_id=TASK))


# ── T-PROV-01 ────────────────────────────────────────────────────────────

def test_prov01_record_before_enqueue():
    g = Graph()
    r = _submit(g)
    assert r["status"] == "submitted"
    assert g.events == ["record", "enqueue"]
    assert dispatch.is_pending(TASK)


def test_prov01_record_is_cas_guarded_and_retried_on_conflict():
    """the guarded CREATE retries on ConflictException only."""
    g = Graph()
    _submit(g)
    assert g.record_kwargs.get("retry_on_conflict") is True


@pytest.mark.parametrize("rows,exc", [([], None), (None, RuntimeError("graph down"))])
def test_prov01_failed_record_queues_nothing(rows, exc):
    g = Graph(record_rows=rows if rows is not None else [{"tid": TASK}], record_exc=exc)
    if exc:
        with pytest.raises(RuntimeError):
            _submit(g)
    else:
        r = _submit(g)
        assert r["error"] == "record_failed"
    assert "enqueue" not in g.events
    assert not dispatch.is_pending(TASK)


# ── T-PROV-02 ────────────────────────────────────────────────────────────

def _fill_queue(n):
    for i in range(n):
        dispatch.enqueue(f"https://g-test.example.invalid/task/T-fill{i:04d}")


def test_prov02_full_queue_writes_no_record(monkeypatch):
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "3")  # read at call time
    _fill_queue(3)
    g = Graph()
    r = _submit(g)
    assert r["error"] == "queue_full"
    assert g.events == []
    assert not dispatch.is_pending(TASK)


def test_prov02_malformed_pending_entry_does_not_break_the_check(monkeypatch):
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "2")
    _fill_queue(1)
    (dispatch._dispatch_root() / "pending" / "%%not-base64%%").write_text("")
    r = _submit(Graph())
    assert r["error"] == "queue_full"


def test_prov02_already_pending_records_its_own_edge():
    """2.39.11: every Submit of a backlog task is a new
    generation and records its own edge, also when the task is queued. With
    a legacy (gen-blind) supervisor the bare file already exists."""
    dispatch.enqueue(TASK)
    g = Graph()
    r = _submit(g)
    assert r["status"] == "submitted" and r["note"] == "already pending"
    assert g.events == ["record", "enqueue"]


def test_prov02_queued_task_holds_its_slot_in_a_full_queue(monkeypatch):
    """Capacity counts tasks: a full queue still accepts a re-Submit of a
    task that is already queued."""
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "2")
    _fill_queue(1)
    dispatch.enqueue(TASK)
    r = _submit(Graph())
    assert r["status"] == "submitted"


# ── T-PROV-03 ────────────────────────────────────────────────────────────

def test_prov03_failed_enqueue_keeps_record_and_returns_json_error():
    def eloop(task_iri, gen=0):
        raise OSError(errno.ELOOP, "symlink refused")
    g = Graph()
    r = _submit(g, enqueue=eloop)
    assert r["error"] == "enqueue_failed"
    assert g.events == ["record"]  # record written, never deleted


def test_prov03_queue_filled_between_check_and_enqueue_keeps_record():
    def full(task_iri, gen=0):
        raise OSError(errno.ENOSPC, "full")
    g = Graph()
    r = _submit(g, enqueue=full)
    assert r["error"] == "queue_full"
    assert g.events == ["record"]


def test_prov03_a_later_submit_adds_its_own_edge():
    def eloop(task_iri, gen=0):
        raise OSError(errno.ELOOP, "symlink refused")
    g = Graph()
    _submit(g, enqueue=eloop)
    r = _submit(g)
    assert r["status"] == "submitted"
    assert g.events == ["record", "record", "enqueue"]


# ── Concurrent Submits (G8 M1) ───────────────────────────────

def test_concurrent_submits_two_records_one_pending_file():
    """Two Submits of a backlog task: each bumps the generation and writes its
    record. With a gen-blind supervisor both name the bare file: one creates
    it, the other finds it (2.39.11 mixed-version rollout)."""
    g = Graph()
    real = g.enqueue
    order = []

    def enqueue_second_after_first(task_iri, gen=0):
        order.append(task_iri)
        return real(task_iri, gen)

    r1 = _submit(g, enqueue=enqueue_second_after_first)
    r2 = _submit(g, enqueue=enqueue_second_after_first)
    assert r1["status"] == "submitted" and r2["status"] == "submitted"
    assert g.events.count("record") == 2
    assert len(list((dispatch._dispatch_root() / "pending").iterdir())) == 1


# ── File-first Submit: the task leaves backlog before the file-first read ──

@pytest.mark.parametrize("status, want", [
    (server.STATUS_ACTIVE, {"status": "already_submitted"}),
    (server.STATUS_DONE, {"error": "terminal"}),
    (server.STATUS_BLOCKED, {"error": "not_ready"}),
])
def test_file_first_task_left_backlog_answers_from_status(monkeypatch, status, want):
    """AutoSDE r4 / NMC r6: Submit's backlog check passes, then the task is
    claimed (or finished) before the file-first gen read. Submit answers as
    the check would for the new status, and writes nothing."""
    monkeypatch.setattr(dispatch, "supervisor_keeps_future_gen", lambda: True)
    reads = []

    def query_read(cypher, params=None, **kw):
        reads.append(cypher)
        if len(reads) == 1:                       # step-1 status check
            return [{"id": TASK, "status": server.STATUS_BACKLOG}]
        if MEMORY_DISPATCH_GEN in cypher:          # file-first read on backlog
            return []
        return [{"status": status}]               # the re-read

    g = Graph()
    with patch.object(server, "_query_read", side_effect=query_read), \
         patch.object(server, "_query_write", side_effect=g.query_write), \
         patch.object(server, "_dispatch_enqueue", side_effect=g.enqueue), \
         patch.object(server, "_get_session_id", return_value=SESSION), \
         patch.object(server, "_next_interaction", return_value=None), \
         patch.object(server, "_ensure_agent_node", return_value="actor/AG-x"), \
         patch.object(server, "_task_label_match", return_value="t:`memory:Task`"):
        out = json.loads(server.Submit(task_id=TASK))
    for k, v in want.items():
        assert out.get(k) == v, out
    assert g.events == [] and g.gen == 0          # no file, no record, no bump
    assert dispatch.list_pending_entries() == []
