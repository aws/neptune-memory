#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-PROV-06: attribution walk from structure only (local container).

Design 3c "Attribution is per task" (decision rows 22, 24);
TaskDAGProv_v2 GPM / AttributionExact. Scenario:
  - named agent A1 submits T1 (anonymous); T1's run R1 completes and the
    frontier submits T4 (record names R1);
  - named agent A2 also submits T4 directly (fan-in);
  - T4 runs (R2), fails, is reset and claimed again WITHOUT a new Submit (R3),
    and completes.
Pass: walk(T4) == {A1, A2}, walk(T1) == {A1}, both T4 run sessions are found
from T4, and the walk query reads no timestamp.

The walk (GPM): for each dispatchedBy session of T, an agent's session
(prov:wasAttributedTo a SoftwareAgent) yields that agent; a run session
yields the walk of the task it isPartOf. requires edges are not followed.

Agent sessions are set up as an agent's first MCP call leaves them (Session
node attributed to its SoftwareAgent); the records themselves are written by
the real Submit path (server._submit with the agent's session, as the MCP
server does for that agent) and the real frontier path (_expand_frontier).
"""
from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from neptune_memory.graph import _is_local_endpoint  # noqa: E402

pytestmark = pytest.mark.skipif(
    not _is_local_endpoint(),
    reason="T-PROV-06 needs the local Neptune container (Fargate shard)")

from neptune_memory import server  # noqa: E402
from neptune_memory.vocab import (  # noqa: E402
    DCTERMS_CREATED, DCTERMS_IS_PART_OF, MEMORY_BUG, MEMORY_DISPATCHED_BY,
    MEMORY_SESSION, MEMORY_TASK, PROV_ATTRIBUTED_TO, PROV_SOFTWARE_AGENT, SCHEMA_NAME)

DEPTH = 4

# Structure only: no timestamp, no ordering, no requires edge.
WALK_STEP = (
    f"MATCH (t {{id: $t}})-[:`{MEMORY_DISPATCHED_BY}`]->(s:`{MEMORY_SESSION}`) "
    f"OPTIONAL MATCH (s)-[:`{PROV_ATTRIBUTED_TO}`]->(a:`{PROV_SOFTWARE_AGENT}`) "
    f"OPTIONAL MATCH (s)-[:`{DCTERMS_IS_PART_OF}`]->(up) "
    f"WHERE a IS NULL AND (up:`{MEMORY_TASK}` OR up:`{MEMORY_BUG}`) AND up.id <> $t "
    f"RETURN s.id AS s, a.`{SCHEMA_NAME}` AS agent, collect(up.id) AS up")


def _q(c, p=None):
    from neptune_memory.graph import _query_read
    return _query_read(c, p or {})


def _w(c, p=None):
    from neptune_memory.graph import _query_write
    return _query_write(c, p or {})


def walk(task_iri: str, depth: int = DEPTH) -> set[str]:
    if depth == 0:
        return set()
    out: set[str] = set()
    for row in _q(WALK_STEP, {"t": task_iri}):
        if row.get("agent"):
            out.add(row["agent"])
        else:
            for up in [u for u in (row.get("up") or []) if u]:
                out |= walk(up, depth - 1)
    return out


def _agent_session(name: str) -> str:
    """A named agent's session as its first MCP call leaves it."""
    a = json.loads(server.ActorCreate(kind="agent", name=name))
    aid = server._resolve_id(a["id"])
    sid = server._resolve_id(f"session/s-{secrets.token_hex(6)}")
    _w(f"MERGE (s:`{MEMORY_SESSION}` {{id: $s}}) "
       f"ON CREATE SET s.`{DCTERMS_CREATED}` = datetime($ts) "
       f"WITH s MATCH (a {{id: $a}}) MERGE (s)-[:`{PROV_ATTRIBUTED_TO}`]->(a)",
       {"s": sid, "a": aid, "ts": server._now()})
    return sid


def _task(scope: str, title: str, requires=None) -> str:
    kw = {"depends_on": requires} if requires else {}
    t = json.loads(server.TaskCreate(title=title, scope_id=scope, **kw))
    assert "id" in t, t
    return server._resolve_id(t["id"])


def _ok(res: str, *want):
    r = json.loads(res)
    assert r.get("status") in want, r
    return r


def _run_sessions(task_iri: str) -> set[str]:
    return {r["id"] for r in _q(
        f"MATCH (s:`{MEMORY_SESSION}`)-[:`{DCTERMS_IS_PART_OF}`]->(t {{id: $t}}) "
        f"RETURN s.id AS id", {"t": task_iri})}


def test_prov06_attribution_walk_fan_in_and_retry(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)   # not an agent: no state file in cwd (T-UNIT-18)
    tag = secrets.token_hex(3)
    a1, a2 = f"prov06-A1-{tag}", f"prov06-A2-{tag}"
    s_a1, s_a2 = _agent_session(a1), _agent_session(a2)
    scope = json.loads(server.ScopeCreate(name=f"prov06-{tag}", kind="feature"))["id"]
    scope = scope.rsplit("/", 1)[-1]
    t1 = _task(scope, f"prov06 T1 {tag}")
    t4 = _task(scope, f"prov06 T4 {tag}", requires=[t1])

    # A1 submits T1; T1 runs (R1) and completes; the frontier submits T4 for R1.
    _ok(server._submit(t1, on_behalf_of=s_a1), "submitted")
    c1 = json.loads(server.Claim(task_id=t1))
    assert not c1.get("error"), c1
    r1 = server._resolve_id(c1["session_id"])
    r = json.loads(server.TaskUpdate(task_id=t1, status="done", outcome="prov06"))
    assert not r.get("error"), r
    submitted = server._expand_frontier(t1, r1)
    assert t4 in [server._resolve_id(x) for x in submitted], submitted

    # A2 also submits T4 directly (fan-in): a second record on T4.
    _ok(server._submit(t4, on_behalf_of=s_a2), "submitted")

    # T4 runs (R2), fails, is reset and claimed again without a new Submit (R3).
    c2 = json.loads(server.Claim(task_id=t4))
    assert not c2.get("error"), c2
    r2 = server._resolve_id(c2["session_id"])
    r = json.loads(server.TaskUpdate(task_id=t4, status="failed", outcome="prov06 first"))
    assert not r.get("error"), r
    r = json.loads(server.TaskUpdate(task_id=t4, status="backlog"))
    assert not r.get("error"), r
    c3 = json.loads(server.Claim(task_id=t4))
    assert not c3.get("error"), c3
    r3 = server._resolve_id(c3["session_id"])
    json.loads(server.TaskUpdate(task_id=t4, status="done", outcome="prov06"))

    # Records: T1 <- A1; T4 <- R1 (frontier) and A2 (direct). None for the retry.
    recs = lambda t: sorted(r["s"] for r in _q(  # noqa: E731
        f"MATCH (t {{id: $t}})-[:`{MEMORY_DISPATCHED_BY}`]->(s) RETURN s.id AS s",
        {"t": t}))
    assert recs(t1) == [s_a1], recs(t1)
    assert recs(t4) == sorted([r1, s_a2]), recs(t4)

    assert walk(t1) == {a1}, walk(t1)
    assert walk(t4) == {a1, a2}, walk(t4)
    assert len({r2, r3}) == 2 and {r2, r3} <= _run_sessions(t4), \
        (r2, r3, _run_sessions(t4))


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-xvs", "-p", "no:cacheprovider"]))
