# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-PROV-04 (unit): frontier submits name the completed run's session.

Design: features/unified-session-identity.md 3c "Frontier submission" and
"Who the hop is"; TaskDAGProv_v2 RecordNamesCause,
NonAgentNeverDispatcher. The graph is stubbed; the dispatch queue lives under
the isolated test HOME (conftest). The integration part is W11.
"""
import importlib.machinery
import importlib.util
import json
import os
from unittest.mock import patch

import pytest

from neptune_memory import dispatch, server
from neptune_memory.vocab import MEMORY_DISPATCHED_BY, MEMORY_SESSION, PROV_ATTRIBUTED_TO

BASE = "https://g-test.example.invalid"
UPSTREAM = f"{BASE}/task/T-0000aaaa"
DEP = f"{BASE}/task/T-0000cccc"
RUN_SESSION = f"{BASE}/session/s-00001111"      # anonymous run, minted at claim
AGENT_SESSION = f"{BASE}/session/s-00002222"    # named agent's own session
LOOP_SESSION = f"{BASE}/session/s-0000dead"     # must never be named


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-test")
    monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("NEPTUNE_DISPATCH_MAX_PENDING", raising=False)
    # These stubs model the bump-first order (supervisor older than
    # FILE_FIRST_MIN_VERSION); pin it so a real supervisor.meta never flips it.
    monkeypatch.setattr(dispatch, "supervisor_keeps_future_gen", lambda: False)
    from neptune_memory import graph as _g
    monkeypatch.setattr(_g, "_endpoint", BASE)  # F9: no AWS


class Graph:
    """Stub: UPSTREAM is done, DEP (backlog) requires only UPSTREAM."""

    def __init__(self, session_exists=True):
        self.writes = []
        self.session_exists = session_exists

    def query_read(self, cypher, params=None, **kw):
        if "unsatisfied" in cypher:       # frontier query
            return [{"id": DEP}]
        return [{"id": DEP, "status": server.STATUS_BACKLOG}]  # Submit status read

    def query_write(self, cypher, params=None, **kw):
        self.writes.append((cypher, dict(params or {})))
        if MEMORY_DISPATCHED_BY not in cypher and "dispatch_gen" in cypher:
            return [{"gen": 1}]  # 2.39.11: the CAS-on-backlog generation bump
        if MEMORY_DISPATCHED_BY in cypher:
            return [{"tid": DEP}] if self.session_exists else []
        return []


def _expand(g, submitter):
    with patch.object(server, "_query_read", side_effect=g.query_read), \
         patch.object(server, "_query_write", side_effect=g.query_write), \
         patch.object(server, "_get_session_id", return_value=LOOP_SESSION) as gsid, \
         patch.object(server, "_next_interaction") as ni, \
         patch.object(server, "_ensure_agent_node") as ean, \
         patch.object(server, "_task_label_match", return_value="t:`memory:Task`"):
        out = server._expand_frontier(UPSTREAM, submitter)
    return out, gsid, ni, ean


def _assert_hop_names(g, gsid, ni, ean, session):
    records = [(c, p) for c, p in g.writes if MEMORY_DISPATCHED_BY in c]
    assert len(records) == 1
    cypher, params = records[0]
    assert params["sid"] == session and params["tid"] == DEP
    # No Session minted by worker-loop: the hop MATCHes, never MERGE/CREATEs, the session.
    assert f"MATCH (s:`{MEMORY_SESSION}`" in cypher
    assert f"MERGE (s:`{MEMORY_SESSION}`" not in cypher
    # Only graph writes are the generation bump (2.39.11) and the record: no
    # Interaction, no Session->Agent attribution.
    assert len(g.writes) == 2 and "dispatch_gen" in g.writes[0][0]
    assert not any(PROV_ATTRIBUTED_TO in c for c, _ in g.writes)
    assert all(LOOP_SESSION not in json.dumps(p) for _, p in g.writes)
    gsid.assert_not_called()
    ni.assert_not_called()
    ean.assert_not_called()
    assert dispatch.is_pending(DEP)


def test_prov04_anonymous_upstream_names_run_session():
    g = Graph()
    out, gsid, ni, ean = _expand(g, RUN_SESSION)
    assert out == [DEP]
    _assert_hop_names(g, gsid, ni, ean, RUN_SESSION)


def test_prov04_named_upstream_names_agent_session():
    g = Graph()
    out, gsid, ni, ean = _expand(g, AGENT_SESSION)
    assert out == [DEP]
    _assert_hop_names(g, gsid, ni, ean, AGENT_SESSION)


def test_prov04_missing_run_session_node_queues_nothing():
    """The hop never creates the session; if it is absent the record fails closed."""
    g = Graph(session_exists=False)
    out, *_ = _expand(g, RUN_SESSION)
    assert out == []
    assert not dispatch.is_pending(DEP)


def test_prov04_no_known_session_never_uses_worker_loop_session():
    g = Graph()
    out, gsid, ni, ean = _expand(g, None)
    assert out == [DEP]
    assert not any(MEMORY_DISPATCHED_BY in c for c, _ in g.writes)
    gsid.assert_not_called()
    assert dispatch.is_pending(DEP)


def test_prov04_agent_submit_unchanged():
    """An agent's own Submit still records its own session (and may MERGE it)."""
    g = Graph()
    with patch.object(server, "_query_read", side_effect=g.query_read), \
         patch.object(server, "_query_write", side_effect=g.query_write), \
         patch.object(server, "_get_session_id", return_value=AGENT_SESSION), \
         patch.object(server, "_next_interaction", return_value=None) as ni, \
         patch.object(server, "_ensure_agent_node", return_value="actor/AG-x"), \
         patch.object(server, "_task_label_match", return_value="t:`memory:Task`"):
        r = json.loads(server.Submit(task_id=DEP))
    assert r["status"] == "submitted"
    ni.assert_called_once()
    rec = [p for c, p in g.writes if MEMORY_DISPATCHED_BY in c]
    assert rec[0]["sid"] == AGENT_SESSION


# ── worker-loop call site ───────────────────────────────────────────────

def _load_worker_loop():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "bin", "worker-loop")
    loader = importlib.machinery.SourceFileLoader("worker_loop_w9", path)
    spec = importlib.util.spec_from_loader("worker_loop_w9", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("given,expected", [
    ("s-00001111", RUN_SESSION),                 # anonymous: --session id
    ("session/s-00002222", AGENT_SESSION),       # named: workspace.json session_id
    (None, None),
])
def test_prov04_finalize_passes_run_session(given, expected):
    wl = _load_worker_loop()
    calls = []
    with patch.object(wl, "TaskGet", return_value=json.dumps({"task": {"status": "done"}})), \
         patch.object(server, "_expand_frontier",
                      side_effect=lambda t, s: calls.append((t, s)) or []):
        assert wl._finalize_task(UPSTREAM, given) is False
    assert calls == [(UPSTREAM, expected)]
