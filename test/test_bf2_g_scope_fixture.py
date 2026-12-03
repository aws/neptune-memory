# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``local_graph`` / ``disposable_scope`` self-tests (test plan §3.42, G, MIN 17).

G tier: runs only against the local sidecar; the conftest
collection guard refuses this file otherwise. Each case opens its OWN inner
scope (``_open``) so it can watch that scope's check/teardown fail, and cleans
up anything it planted outside it by id.
"""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(TEST_DIR))

from _bf2 import scope as S  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import vocab as V  # noqa: E402

MIN_COLLECTED = 17

_HARVEST = f"{V.MEMORY}HarvestRecord"


def _q(c, p=None):
    return S._q(c, p or {})


def _iri(kind: str) -> str:
    from neptune_memory import graph as g
    return g._iri(kind, f"X-{uuid.uuid4().hex[:8]}")


def _open(local_graph):
    from neptune_memory import server as srv
    before = S.snapshot()
    r = json.loads(srv.ScopeCreate(f"t-{uuid.uuid4().hex[:8]}", kind="project", ensure=True,
                                   parent_scope_id=local_graph.root_scope_id))
    assert "id" in r, r
    return S.DisposableScope(r["id"], local_graph.root_scope_id, before)


def _node(label: str, props: dict | None = None, part_of: str | None = None) -> str:
    nid = _iri("entity")
    _q(f"CREATE (n:`{label}` {{id: $id}}) SET n += $p", {"id": nid, "p": props or {}})
    if part_of:
        _q(f"MATCH (n {{id: $a}}), (s {{id: $b}}) CREATE (n)-[:`{V.DCTERMS_IS_PART_OF}`]->(s)",
           {"a": nid, "b": part_of})
    return nid


def _drop(*ids: str) -> None:
    if ids:
        _q("MATCH (n) WHERE n.id IN $ids DETACH DELETE n", {"ids": list(ids)})


def _findings_after_teardown(sc) -> list[str]:
    return sc.teardown()


def test_stamp_and_versions_in_footprint(local_graph):
    """v1.4 M-2: every version node of a footprint concept is in the footprint
    via iana:version-history, and teardown succeeds with the delta unwidened.
    (A Procedure stands in for the pass Resource: same versioned-entity engine,
    no S3 for a short body. The construed-stamp half of this row runs over
    the writer, in its own tests.)"""
    from neptune_memory import server as srv
    sc = _open(local_graph)
    r = json.loads(srv.ProcedureCreate("versioned doc", "v1 body", scope_id=sc.id))
    rid = r["id"]
    u = json.loads(srv.ProcedureUpdate(rid, expected_version=1, body="v2 body"))
    assert "error" not in u, u
    fp = S.footprint(sc.id)
    vers = [x["id"] for x in _q(f"MATCH (v)-[:`{V.IANA_VER_HISTORY}`]->(c {{id: $c}}) RETURN v.id AS id",
                                {"c": rid})]
    assert vers and set(vers) <= fp
    assert _findings_after_teardown(sc) == []


def test_outside_node_write_fails(local_graph):
    sc = _open(local_graph)
    nid = _node(V.MEMORY_RESOURCE, {V.DCTERMS_TITLE: "outside"})
    try:
        f = _findings_after_teardown(sc)
        assert any(x.startswith("ScopeEscape") and nid in x for x in f), f
        with pytest.raises(S.ScopeEscape, match=nid.rsplit("/", 1)[-1]):
            S.raise_findings(f)
    finally:
        _drop(nid)


def test_outside_property_set_without_modified_fails(local_graph):
    pre = _node(V.MEMORY_RESOURCE, {V.DCTERMS_TITLE: "pre-existing"})
    try:
        sc = _open(local_graph)
        _q(f"MATCH (n {{id: $id}}) SET n.`{V.DCTERMS_TITLE}` = 'changed'", {"id": pre})
        f = _findings_after_teardown(sc)
        assert any("changed node" in x and pre in x for x in f), f
    finally:
        _drop(pre)


def test_episode_in_other_scope_fails(local_graph):
    from neptune_memory import server as srv
    other = json.loads(srv.ScopeCreate(f"o-{uuid.uuid4().hex[:8]}", kind="project"))["id"]
    try:
        sc = _open(local_graph)
        ep = _node(V.MEMORY_EPISODE, {V.DCTERMS_DESC: "elsewhere"}, part_of=other)
        f = _findings_after_teardown(sc)
        assert any(x.startswith("ScopeEscape") and ep in x for x in f), f
    finally:
        _drop(other, *[r["id"] for r in _q(
            f"MATCH (e)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $s}}) RETURN e.id AS id", {"s": other})])


def test_allowed_deltas_pass(local_graph):
    sc = _open(local_graph)
    run = _iri("scope")
    _q(f"CREATE (r:`{V.MEMORY_WORKSPACE}`:`{V.MEMORY_SCOPE_TYPE}` {{id: $r}}) "
       f"SET r.`{V.RDFS_LABEL}` = 'run-' + $r", {"r": run})
    _q(f"MATCH (r {{id: $r}}), (s {{id: $s}}) CREATE (r)-[:`{V.MEMORY_CONTEXT_SCOPE}`]->(s)",
       {"r": run, "s": sc.id})
    _node(V.MEMORY_SESSION, {})
    _node(V.MEMORY_INTERACTION, {})
    tag = _node(V.SKOS_CONCEPT, {V.SKOS_PREF_LABEL: "backfill-unit"})
    try:
        assert sc.check() == []
    finally:
        sc.teardown()
        _drop(tag)


def test_s3_outside_fails(local_graph):
    sc = _open(local_graph)
    sc.s3_keys = lambda: ["s3://neptune-memory-local/resources/orphan.json"]
    f = _findings_after_teardown(sc)
    assert any("orphan.json" in x and "not the dcterms:source" in x for x in f), f


def test_dispatch_leftover_fails(local_graph):
    from neptune_memory import dispatch
    sc = _open(local_graph)
    task = _node(V.MEMORY_TASK, {V.DCTERMS_TITLE: "leftover"}, part_of=sc.id)
    assert dispatch.enqueue(task)
    try:
        f = sc.check()
        assert any("dispatch leftover" in x and task in x for x in f), f
    finally:
        sc.teardown()
        dispatch.unlink_pending(task)


def test_new_label_fails(local_graph):
    sc = _open(local_graph)
    nid = _node(_HARVEST, {}, part_of=sc.id)
    f = _findings_after_teardown(sc)
    assert any(x.startswith("SurfaceViolation") and "HarvestRecord" in x and nid in x for x in f), f
    with pytest.raises(S.SurfaceViolation):
        S.raise_findings([x for x in f if x.startswith("SurfaceViolation")])


def test_refuses_nonlocal(local_graph, monkeypatch):
    from neptune_memory import graph as g
    monkeypatch.setattr(g, "_endpoint", "https://g-x.us-east-1.neptune-graph.amazonaws.com")
    with pytest.raises(RuntimeError, match="not local"):
        S._assert_local()


def test_refuses_without_sentinel(local_graph):
    # A query function on which the sentinel is absent; the real one is untouched.
    with pytest.raises(RuntimeError, match="sentinel"):
        S._assert_local(lambda c, p=None: [])


def test_harness_clear_refuses_after_env_change(local_graph):
    # harness._clear sends MATCH (n) DETACH DELETE n. Once the endpoint is
    # pointed at a hosted graph, the graph client's destructive-query guard
    # (graph._check_destructive) refuses it with a GraphError before anything
    # is sent, and the node outside every test scope survives.
    marker = _node(V.MEMORY_RESOURCE, {V.DCTERMS_TITLE: "must survive"})
    try:
        code = ("import os, sys\n"
                f"sys.path.insert(0, {str(TEST_DIR)!r})\n"
                "import harness\n"
                "import neptune_memory.graph as g\n"
                "os.environ['NEPTUNE_ANALYTICS_ENDPOINT_URL'] = "
                "'https://g-x.us-east-1.neptune-graph.amazonaws.com'\n"
                "g._endpoint = None\n"
                "try:\n"
                "    harness._clear()\n"
                "except (RuntimeError, g.GraphError) as e:\n"
                "    print('REFUSED', e); harness._counts['pass'] += 1\n"
                "else:\n"
                "    print('WIPED')\n")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                           text=True, timeout=120, cwd=str(ROOT))
        assert "REFUSED" in r.stdout and "WIPED" not in r.stdout, r.stdout + r.stderr
        assert "BLOCKED: Unbounded DELETE" in r.stdout, r.stdout + r.stderr
        assert _q("MATCH (n {id: $id}) RETURN count(n) AS c", {"id": marker})[0]["c"] == 1
    finally:
        _drop(marker)


def test_teardown_deletes_only_subtree(local_graph):
    pre = _node(V.MEMORY_RESOURCE, {V.DCTERMS_TITLE: "outside, untouched"})
    try:
        sc = _open(local_graph)
        inside = _node(V.MEMORY_RESOURCE, {V.DCTERMS_TITLE: "inside"}, part_of=sc.id)
        assert sc.teardown() == []
        ids = {r["id"] for r in _q("MATCH (n) WHERE n.id IN $ids RETURN n.id AS id",
                                   {"ids": [pre, inside, sc.id]})}
        assert ids == {pre}
    finally:
        _drop(pre)


def _run_scope_with_task(sc):
    """The shape ProcedureRun leaves: a run scope under __execution whose
    memory:contextScope is the target scope, with a Task isPartOf it."""
    run = _iri("scope")
    _q(f"CREATE (r:`{V.MEMORY_WORKSPACE}`:`{V.MEMORY_SCOPE_TYPE}` {{id: $r}}) "
       f"SET r.`{V.RDFS_LABEL}` = 'run'", {"r": run})
    _q(f"MATCH (r {{id: $r}}), (s {{id: $s}}) CREATE (r)-[:`{V.MEMORY_CONTEXT_SCOPE}`]->(s)",
       {"r": run, "s": sc.id})
    task = _node(V.MEMORY_TASK, {V.DCTERMS_TITLE: "run task"}, part_of=run)
    _q(f"MATCH (t {{id: $t}}), (s {{id: $s}}) CREATE (t)-[:`{V.MEMORY_STATUS}`]->(s)",
       {"t": task, "s": V.STATUS_BACKLOG})
    return run, task


def test_run_scope_task_with_bad_property_fails(local_graph):
    sc = _open(local_graph)
    _run, task = _run_scope_with_task(sc)
    assert task in S.footprint(sc.id)
    _q(f"MATCH (t {{id: $t}}) SET t.`{V.MEMORY}attempt` = 1", {"t": task})
    f = _findings_after_teardown(sc)
    assert any(x.startswith("SurfaceViolation") and f"{V.MEMORY}attempt" in x and task in x
               for x in f), f


def test_leftover_run_task_not_claimed_by_next_test(local_graph):
    from neptune_memory import dispatch
    sc = _open(local_graph)
    _run, task = _run_scope_with_task(sc)
    assert sc.teardown() == []
    # The leftover is gone (superseded, then deleted with the footprint): a
    # supervisor tick in the next test finds nothing of it to claim.
    assert _q("MATCH (t {id: $t}) RETURN count(t) AS c", {"t": task})[0]["c"] == 0
    r = subprocess.run([sys.executable, str(ROOT / "bin" / "worker-supervisor"), "--run-once",
                        "--allow-local", "--max-workers", "1"],
                       env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
                       capture_output=True, text=True, timeout=120, cwd=str(ROOT))
    assert task not in dispatch.list_pending() and task not in dispatch.list_active(), r.stdout[-1000:]


def test_surface_check_on_diff_outside_footprint(local_graph):
    sc = _open(local_graph)
    nid = _node(_HARVEST, {})
    try:
        f = sc.check()
        assert any(x.startswith("ScopeEscape") and nid in x for x in f), f
        assert any(x.startswith("SurfaceViolation") and nid in x for x in f), f
        f2 = sc.teardown()
        assert {x.split(":")[0] for x in f2} >= {"ScopeEscape", "SurfaceViolation"}
    finally:
        _drop(nid)


def test_every_record_s3_source_exists(local_graph):
    sc = _open(local_graph)
    rec = _node(V.MEMORY_RESOURCE, {V.DCTERMS_SOURCE: "s3://neptune-memory-local/resources/missing.json"},
                part_of=sc.id)
    tag = _node(V.SKOS_CONCEPT, {V.SKOS_PREF_LABEL: "backfill-pass"})
    pas = _node(V.MEMORY_RESOURCE, {V.DCTERMS_SOURCE: "https://example.invalid/pass"}, part_of=sc.id)
    _q(f"MATCH (p {{id: $p}}), (c {{id: $c}}) CREATE (p)-[:`{V.DCTERMS_SUBJECT}`]->(c)",
       {"p": pas, "c": tag})
    sc.s3_exists = lambda uri: False
    try:
        f = sc.check()
        assert any(rec in x and "names no object" in x for x in f), f
        assert any(pas in x and "pass record created with a dcterms:source" in x for x in f), f
    finally:
        sc.teardown()
        _drop(tag)


def test_transaction_nonce_never_survives(local_graph):
    """The C18 token is memory:writerNonce (row 12.11): flagged on
    a concept node, not on a *Version node, which keeps it by design."""
    sc = _open(local_graph)
    nid = _node(V.MEMORY_RESOURCE, {V.MEMORY_WRITER_NONCE: "nonce"}, part_of=sc.id)
    vid = _node(V.MEMORY_RESOURCE_VER, {V.MEMORY_WRITER_NONCE: "nonce"}, part_of=sc.id)
    f = _findings_after_teardown(sc)
    assert any(V.MEMORY_WRITER_NONCE in x and nid in x for x in f), f
    assert not any("transaction nonce" in x and vid in x for x in f), f


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-vs", "-p", "no:cacheprovider"]))
