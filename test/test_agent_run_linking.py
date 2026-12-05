# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Interactions and Episodes link to the pane's OPEN AgentRun, and an
ordinary write with no run is exactly the write mainline does.

No graph: graph._query_read/_query_write are replaced. NEPTUNE_GRAPH_ID=local.
"""
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")

from neptune_memory import agent_runs as ar  # noqa: E402
from neptune_memory import graph  # noqa: E402

SID = "session/s-abc123def456"
RUN = "agent-run/AR-11111111"


@pytest.fixture
def g(monkeypatch, tmp_path):
    for v in ar.SURFACE_ENV_VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("NEPTUNE_MEMORY_AGENT_RUN_DIR", str(tmp_path / "ptr"))
    monkeypatch.setenv("NEPTUNE_MEMORY_SURFACE_ID", "pane-A")
    monkeypatch.setattr(graph, "_graph_endpoint", lambda: "https://g-test.example")
    monkeypatch.setattr(graph, "_get_session_id", lambda: SID)
    monkeypatch.setattr(graph, "_ensure_agent_node", lambda: "actor/AG-1")
    monkeypatch.setattr(graph, "_ensure_person_node", lambda: None)
    s = type("S", (), {})()
    s.reads, s.writes, s.read_rows = [], [], [{"id": RUN}]

    def rd(cy, params=None):
        s.reads.append((cy, params))
        if isinstance(s.read_rows, Exception):
            raise s.read_rows
        return s.read_rows

    monkeypatch.setattr(graph, "_query_read", rd)
    monkeypatch.setattr(graph, "_query_write",
                        lambda cy, params=None, **k: s.writes.append((cy, params)) or [])
    return s


def _point():
    ar.set_active_run_id(RUN, session=SID, surface="pane-A")


def test_no_pointer_is_mainline_write_and_reads_nothing(g):
    prep = graph._prepare_interaction("x")
    cy, params = graph._interaction_create_stmt(prep)
    assert g.reads == []
    assert prep["run"] is None
    assert "ru" not in cy and "run" not in params
    # byte-for-byte what mainline builds
    assert cy.startswith("MATCH (s {id: $sid}), (a {id: $aid}) CREATE (n:")
    assert cy.count("isPartOf") == 1


def test_open_run_of_same_session_links(g):
    _point()
    prep = graph._prepare_interaction("x")
    cy, params = graph._interaction_create_stmt(prep)
    assert prep["run"] == RUN and params["run"] == RUN
    assert "(ru {id: $run})" in cy and cy.count("isPartOf") == 2
    rd_cy, rd_p = g.reads[0]
    assert "endedAtTime` IS NULL" in rd_cy and rd_p == {"rid": RUN, "sid": SID}
    assert "Session" in rd_cy


def test_closed_or_foreign_run_links_to_none(g):
    _point()
    g.read_rows = []  # closed, other session, or another graph: nothing matches
    prep = graph._prepare_interaction("x")
    cy, params = graph._interaction_create_stmt(prep)
    assert prep["run"] is None and "ru" not in cy


def test_failed_lookup_still_writes_without_run(g):
    _point()
    g.read_rows = RuntimeError("graph down")
    prep = graph._prepare_interaction("x")
    assert prep is not None and prep["run"] is None
    cy, _ = graph._interaction_create_stmt(prep)
    assert "ru" not in cy


def test_gated_statement_keeps_gate_and_adds_run(g):
    _point()
    prep = graph._prepare_interaction("x")
    cy, params = graph._interaction_create_stmt(prep, gate_id="decision/D-1")
    assert cy.startswith("MATCH (g {id: $gid}), (s {id: $sid}), (a {id: $aid}), (ru {id: $run}) CREATE")
    assert "wasGeneratedBy" in cy and params["gid"] == "decision/D-1"


def test_deferred_batch_links_open_run(g):
    _point()
    batch = graph.CypherBatch()
    graph._create_interaction_deferred(batch, "x", seq=1)
    assert any("(ru {id: $run_" in st for st in batch._stmts)
    assert any("CREATE (n)-[:`http://purl.org/dc/terms/isPartOf`]->(ru)" in st
               for st in batch._stmts)


def test_deferred_batch_without_run_is_unchanged(g):
    batch = graph.CypherBatch()
    graph._create_interaction_deferred(batch, "x", seq=1)
    assert all("(ru " not in st for st in batch._stmts)
    assert g.reads == []


def test_helper_never_starts_or_closes_runs(g):
    _point()
    graph._prepare_interaction("x")
    allcy = " ".join(c for c, _ in g.reads + g.writes)
    assert "CREATE (r:" not in allcy and "SET r." not in allcy and "endedAtTime` =" not in allcy
    assert ar.active_run_id(session=SID, surface="pane-A") == RUN


def test_all_new_statements_pass_check_destructive(g, monkeypatch):
    monkeypatch.setattr(graph, "_is_local_endpoint", lambda: False)
    _point()
    prep = graph._prepare_interaction("x")
    for gate in (None, "decision/D-1"):
        graph._check_destructive(graph._interaction_create_stmt(prep, gate_id=gate)[0])
    for cy, _ in g.reads:
        graph._check_destructive(cy)


def test_pinned_run_beats_pointer_but_is_still_verified(g):
    _point()
    graph.pin_agent_run("agent-run/AR-99999999")
    try:
        prep = graph._prepare_interaction("x")
        assert prep["run"] == "agent-run/AR-99999999"
        assert g.reads[-1][1]["rid"] == "agent-run/AR-99999999"
        g.read_rows = []                       # closed or foreign: no link
        assert graph._prepare_interaction("x")["run"] is None
    finally:
        graph.pin_agent_run(None)
