#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for tooltrap S3 staging — real graph + moto S3.

Tests the full pipeline: JSONL → find events → S3 upload → graph nodes
→ precededBy chains → chainHead pointers → local file head cache.

Requires a local Neptune Analytics container (see .ci-port).

Usage:
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:<port> \
      python3 test/test_tooltrap_stage_integ.py
"""
import json, os, re, sys, time, platform
import logging; logging.getLogger("botocore").setLevel(logging.WARNING)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from moto import mock_aws
import boto3
import unittest.mock as _um

# ── S3 mock setup (same pattern as test_100_s3.py) ────────────────────

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SECURITY_TOKEN", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")

_mock = mock_aws()
_mock.start()

_embed_patch = _um.patch("neptune_memory.graph._embed", return_value=[0.1] * 1024)
_abstract_patch = _um.patch("neptune_memory.graph._generate_abstract",
                            side_effect=lambda content, *a, **kw: content[:200] + "...")
_embed_patch.start()
_abstract_patch.start()

_bucket = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET",
                         f"neptune-memory-{os.environ.get('NEPTUNE_GRAPH_ID', 'local')}")
os.environ["NEPTUNE_MEMORY_S3_BUCKET"] = _bucket
boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=_bucket)

_s3v = boto3.client("s3vectors", region_name="us-east-1")
_s3v.create_vector_bucket(vectorBucketName=_bucket)
_s3v.create_index(vectorBucketName=_bucket, indexName="overflow",
                  dataType="float32", dimension=1024, distanceMetric="cosine")

from neptune_memory.graph import _invalidate_clients
_invalidate_clients()

# ── Imports for test helpers ──────────────────────────────────────────

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from hooks.tooltrap_stage import (
    find_tooltrap_events, consume_tooltrap_files,
    build_resource_content, build_resource_doc,
    TOOLACTION_TO_EPISODE_EDGE,
)
from neptune_memory.graph import (
    _upload_resource_to_s3, _resource_id, _store_jsonld,
    _store_edge, _episode_id, _get_session_id, _query,
    CypherBatch, _now,
    chain_link_deferred, chain_head_swap_deferred,
)
from neptune_memory.vocab import (
    MEMORY_TOOL_ACTION, MEMORY_RESOURCE, MEMORY_EPISODE,
    MEMORY_SESSION, DCTERMS_IS_PART_OF, DCTERMS_CREATED,
    DCTERMS_TITLE, DCTERMS_FORMAT, DCTERMS_SOURCE,
    MEMORY_SEQ, MEMORY_PRECEDED_BY, MEMORY_CHAIN_HEAD,
)

# ── Helper: create a ToolAction Resource with chain ────────────────────

def _create_tool_action(tool_name, seq, s3_content, eid, sid, scope_id,
                        prev_head=None):
    """Create a ToolAction Resource, link to episode, chain to predecessor.

    Returns the new resource IRI.
    """
    rid = _resource_id()
    raw = s3_content.encode("utf-8")
    safe_tool = re.sub(r'[^a-zA-Z0-9._-]', '_', tool_name)[:64]
    filename = f"{safe_tool}_{seq}.json"
    s3_uri = _upload_resource_to_s3(raw, rid,
                                    content_type="application/json",
                                    filename=filename)

    ts = _now()
    batch = CypherBatch()

    # Create node
    batch.add(
        f"CREATE (n:`{MEMORY_RESOURCE}`:`{MEMORY_TOOL_ACTION}` "
        f"{{id: $rid, `{DCTERMS_TITLE}`: $title, `{DCTERMS_FORMAT}`: $fmt, "
        f"`{DCTERMS_SOURCE}`: $src, `{MEMORY_SEQ}`: $seq, "
        f"`{DCTERMS_CREATED}`: datetime($ts)}})",
        {"rid": rid, "title": tool_name, "fmt": "application/json",
         "src": s3_uri, "seq": seq, "ts": ts})

    # Link to episode
    batch.add(
        f"MATCH (ta {{id: $rid}}), (ep {{id: $eid}}) "
        f"CREATE (ta)-[:`{DCTERMS_IS_PART_OF}`]->(ep)",
        {"rid": rid, "eid": eid})

    # Link to scope
    if scope_id:
        batch.add(
            f"MATCH (ta {{id: $rid}}), (sc {{id: $scid}}) "
            f"MERGE (ta)-[:`{DCTERMS_IS_PART_OF}`]->(sc)",
            {"rid": rid, "scid": scope_id})

    # Chain: precededBy (uses production helper)
    if prev_head:
        chain_link_deferred(batch, rid, prev_head, MEMORY_TOOL_ACTION)

    # Update chainHead on Episode (uses production helper)
    chain_head_swap_deferred(batch, eid, rid, MEMORY_EPISODE, MEMORY_TOOL_ACTION)

    batch.execute(retry_on_conflict=True)
    return rid


# ── Tests ─────────────────────────────────────────────────────────────

@test("ToolAction node has correct labels and properties")
def _():
    eid = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": eid,
                   "description": "test", "abstract": "test"}, validate=False)
    sid = _get_session_id()

    content = json.dumps({"tool": "shell", "input": {"cmd": "ls"}, "output": {"stdout": "file.txt"}})
    rid = _create_tool_action("shell", 0, content, eid, sid, None)

    rows = _query(f"MATCH (n {{id: $rid}}) RETURN labels(n) AS labels, "
                  f"n.`{DCTERMS_TITLE}` AS title, n.`{DCTERMS_FORMAT}` AS fmt, "
                  f"n.`{MEMORY_SEQ}` AS seq",
                  {"rid": rid})
    assert len(rows) == 1
    assert MEMORY_TOOL_ACTION in rows[0]["labels"]
    assert MEMORY_RESOURCE in rows[0]["labels"]
    assert rows[0]["title"] == "shell"
    assert rows[0]["fmt"] == "application/json"
    assert rows[0]["seq"] == 0


@test("ToolAction linked to Episode via dcterms:isPartOf")
def _():
    eid = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": eid,
                   "description": "test", "abstract": "test"}, validate=False)
    sid = _get_session_id()

    content = json.dumps({"tool": "read", "input": {}, "output": {}})
    rid = _create_tool_action("read", 0, content, eid, sid, None)

    rows = _query(
        f"MATCH (ta {{id: $rid}})-[:`{DCTERMS_IS_PART_OF}`]->(ep {{id: $eid}}) RETURN ep.id AS ep",
        {"rid": rid, "eid": eid})
    assert len(rows) == 1


@test("ToolAction content readable from S3")
def _():
    eid = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": eid,
                   "description": "test", "abstract": "test"}, validate=False)
    sid = _get_session_id()

    original = json.dumps({"tool": "shell", "input": {"cmd": "echo hello"}, "output": {"stdout": "hello\n"}})
    rid = _create_tool_action("shell", 0, original, eid, sid, None)

    # Read the S3 URI from the graph node
    rows = _query(f"MATCH (n {{id: $rid}}) RETURN n.`{DCTERMS_SOURCE}` AS src", {"rid": rid})
    s3_uri = rows[0]["src"]
    assert s3_uri.startswith(f"s3://{_bucket}/")

    # Verify content matches
    s3 = boto3.client("s3", region_name="us-east-1")
    key = s3_uri.replace(f"s3://{_bucket}/", "")
    obj = s3.get_object(Bucket=_bucket, Key=key)
    stored = json.loads(obj["Body"].read())
    assert stored["tool"] == "shell"
    assert stored["input"]["cmd"] == "echo hello"


@test("precededBy chain links 3 ToolActions in order")
def _():
    eid = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": eid,
                   "description": "test", "abstract": "test"}, validate=False)
    sid = _get_session_id()

    r1 = _create_tool_action("tool-a", 0, '{"tool":"a"}', eid, sid, None, prev_head=None)
    r2 = _create_tool_action("tool-b", 1, '{"tool":"b"}', eid, sid, None, prev_head=r1)
    r3 = _create_tool_action("tool-c", 2, '{"tool":"c"}', eid, sid, None, prev_head=r2)

    # Walk the chain backward from r3 (includes r3 via *0..10)
    rows = _query(
        f"MATCH (n {{id: $head}})-[:`{MEMORY_PRECEDED_BY}`*0..10]->(t) "
        f"RETURN t.id AS id, t.`{MEMORY_SEQ}` AS seq ORDER BY t.`{MEMORY_SEQ}` DESC",
        {"head": r3})
    ids = [r["id"] for r in rows]
    assert ids == [r3, r2, r1], f"Expected chain [{r3}, {r2}, {r1}], got {ids}"


@test("chainHead on Episode points to latest ToolAction")
def _():
    eid = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": eid,
                   "description": "test", "abstract": "test"}, validate=False)
    sid = _get_session_id()

    r1 = _create_tool_action("tool-a", 0, '{"tool":"a"}', eid, sid, None, prev_head=None)
    r2 = _create_tool_action("tool-b", 1, '{"tool":"b"}', eid, sid, None, prev_head=r1)

    rows = _query(
        f"MATCH (ep:`{MEMORY_EPISODE}` {{id: $eid}})-[:`{MEMORY_CHAIN_HEAD}`]->(h:`{MEMORY_TOOL_ACTION}`) "
        f"RETURN h.id AS head",
        {"eid": eid})
    assert len(rows) == 1
    assert rows[0]["head"] == r2, f"Expected head={r2}, got {rows[0]['head']}"


@test("chainHead updated atomically — no duplicate heads")
def _():
    eid = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": eid,
                   "description": "test", "abstract": "test"}, validate=False)
    sid = _get_session_id()

    # Create 5 tool actions in sequence
    prev = None
    last = None
    for i in range(5):
        rid = _create_tool_action(f"tool-{i}", i, f'{{"tool":"{i}"}}', eid, sid, None, prev_head=prev)
        prev = rid
        last = rid

    # Should have exactly ONE chainHead edge from Episode to ToolAction
    rows = _query(
        f"MATCH (ep:`{MEMORY_EPISODE}` {{id: $eid}})-[r:`{MEMORY_CHAIN_HEAD}`]->(:`{MEMORY_TOOL_ACTION}`) "
        f"RETURN count(r) AS cnt",
        {"eid": eid})
    assert rows[0]["cnt"] == 1

    # And it should point to the last one
    rows = _query(
        f"MATCH (ep:`{MEMORY_EPISODE}` {{id: $eid}})-[:`{MEMORY_CHAIN_HEAD}`]->(h:`{MEMORY_TOOL_ACTION}`) "
        f"RETURN h.id AS head",
        {"eid": eid})
    assert rows[0]["head"] == last


@test("Episode chain: precededBy links episodes in order")
def _():
    sid = _get_session_id()

    e1 = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": e1,
                   "description": "turn 1", "abstract": "turn 1"}, validate=False)

    e2 = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": e2,
                   "description": "turn 2", "abstract": "turn 2"}, validate=False)

    # Chain e2 → e1
    batch = CypherBatch()
    batch.add(
        f"MATCH (curr {{id: $e2}}), (prev {{id: $e1}}) "
        f"CREATE (curr)-[:`{MEMORY_PRECEDED_BY}`]->(prev)",
        {"e2": e2, "e1": e1})
    batch.add(
        f"MATCH (s:`{MEMORY_SESSION}` {{id: $sid}}) "
        f"OPTIONAL MATCH (s)-[old:`{MEMORY_CHAIN_HEAD}`]->(:`{MEMORY_EPISODE}`) DELETE old "
        f"WITH DISTINCT s "
        f"MATCH (head {{id: $e2}}) "
        f"CREATE (s)-[:`{MEMORY_CHAIN_HEAD}`]->(head)",
        {"sid": sid, "e2": e2})
    batch.execute(retry_on_conflict=True)

    # Verify chain
    rows = _query(
        f"MATCH (e {{id: $e2}})-[:`{MEMORY_PRECEDED_BY}`]->(prev) RETURN prev.id AS prev",
        {"e2": e2})
    assert len(rows) == 1
    assert rows[0]["prev"] == e1

    # Verify chainHead
    rows = _query(
        f"MATCH (s:`{MEMORY_SESSION}` {{id: $sid}})-[:`{MEMORY_CHAIN_HEAD}`]->(h:`{MEMORY_EPISODE}`) "
        f"RETURN h.id AS head",
        {"sid": sid})
    assert len(rows) == 1
    assert rows[0]["head"] == e2


@test("Session→Episode and Episode→ToolAction chainHeads on different nodes")
def _():
    sid = _get_session_id()

    # Create episode
    eid = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": eid,
                   "description": "test", "abstract": "test"}, validate=False)

    # Create episode chainHead on Session
    batch = CypherBatch()
    batch.add(
        f"MATCH (s:`{MEMORY_SESSION}` {{id: $sid}}) "
        f"MATCH (head {{id: $eid}}) "
        f"CREATE (s)-[:`{MEMORY_CHAIN_HEAD}`]->(head)",
        {"sid": sid, "eid": eid})
    batch.execute()

    # Create tool action — chainHead goes on Episode, not Session
    rid = _create_tool_action("shell", 0, '{"tool":"shell"}', eid, sid, None)

    # Session should have ONE chainHead → Episode
    rows = _query(
        f"MATCH (s:`{MEMORY_SESSION}` {{id: $sid}})-[:`{MEMORY_CHAIN_HEAD}`]->(h) "
        f"RETURN labels(h) AS labels, h.id AS id",
        {"sid": sid})
    assert len(rows) == 1
    assert MEMORY_EPISODE in set(rows[0]["labels"])

    # Episode should have ONE chainHead → ToolAction
    rows = _query(
        f"MATCH (ep:`{MEMORY_EPISODE}` {{id: $eid}})-[:`{MEMORY_CHAIN_HEAD}`]->(h) "
        f"RETURN labels(h) AS labels, h.id AS id",
        {"eid": eid})
    assert len(rows) == 1
    assert MEMORY_TOOL_ACTION in set(rows[0]["labels"])


# ── The production writer, end to end (the unit tests mock every
#    graph/S3 path and patch redaction to identity) ─────────────────────

from hooks.tooltrap_stage import stage_tool_actions  # noqa: E402
from neptune_memory.graph import _get_secrets_scanner  # noqa: E402

_AKIA = "AKIAIOSFODNN7EXAMPLE"


def _turn_events():
    return [
        {"tool": "curl -H 'Authorization: Bearer " + "tok-SECRET-123' https://x",
         "input": {"command": "curl ..."}, "output": {"stdout": "ok"}, "ts": 1},
        {"tool": "@example-mcp/FetchPage",
         "input": {"key": _AKIA}, "output": {"text": "page"}, "ts": 2},
        {"tool": f"AWS_ACCESS_KEY_ID={_AKIA} aws s3 ls",
         "input": {}, "output": {"stdout": "bucket"}, "ts": 3},
    ]


def _toolactions_of(eid):
    return _query(
        f"MATCH (ta:`{MEMORY_TOOL_ACTION}`)-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(ep:`{MEMORY_EPISODE}` {{id: $eid}}) "
        f"RETURN ta.id AS id, ta.`{DCTERMS_TITLE}` AS title, "
        f"ta.`{MEMORY_SEQ}` AS seq, ta.`{DCTERMS_SOURCE}` AS src ORDER BY seq",
        {"eid": eid})


def _new_episode():
    eid = _episode_id()
    _store_jsonld({"@type": "memory:Episode", "@id": eid,
                   "description": "turn", "abstract": "turn"}, validate=False)
    return eid


@test("stage_tool_actions: count, chain, chainHead, titles, redacted body")
def _():
    eid = _new_episode()
    short = "episode/" + eid.rsplit("/episode/", 1)[1]  # the short form review flagged
    assert stage_tool_actions(_turn_events(), short) == 3

    rows = _toolactions_of(eid)
    assert [r["seq"] for r in rows] == [0, 1, 2], rows
    assert [r["title"] for r in rows] == [
        "curl", "@example-mcp/FetchPage", "aws"], rows
    for r in rows:
        assert "SECRET" not in r["title"] and _AKIA not in r["title"]

    links = _query(
        f"MATCH (c:`{MEMORY_TOOL_ACTION}`)-[:`{MEMORY_PRECEDED_BY}`]->"
        f"(p:`{MEMORY_TOOL_ACTION}`) WHERE c.id IN $ids "
        f"RETURN c.id AS c, p.id AS p", {"ids": [r["id"] for r in rows]})
    assert {(l["c"], l["p"]) for l in links} == {
        (rows[1]["id"], rows[0]["id"]), (rows[2]["id"], rows[1]["id"])}, links

    head = _query(
        f"MATCH (ep:`{MEMORY_EPISODE}` {{id: $eid}})-[:`{MEMORY_CHAIN_HEAD}`]->"
        f"(h:`{MEMORY_TOOL_ACTION}`) RETURN h.id AS h", {"eid": eid})
    assert [h["h"] for h in head] == [rows[2]["id"]], head

    if _get_secrets_scanner():  # detect-secrets present: the body is redacted
        s3 = boto3.client("s3", region_name="us-east-1")
        key = rows[1]["src"].replace(f"s3://{_bucket}/", "")
        body = s3.get_object(Bucket=_bucket, Key=key)["Body"].read().decode()
        assert _AKIA not in body, body


@test("stage_tool_actions: re-running the same turn converges (MERGE ids)")
def _():
    eid = _new_episode()
    assert stage_tool_actions(_turn_events(), eid) == 3
    first = [r["id"] for r in _toolactions_of(eid)]
    assert stage_tool_actions(_turn_events(), eid) == 3
    rows = _toolactions_of(eid)
    assert [r["id"] for r in rows] == first, rows
    n_links = _query(
        f"MATCH (c:`{MEMORY_TOOL_ACTION}`)-[r:`{MEMORY_PRECEDED_BY}`]->() "
        f"WHERE c.id IN $ids RETURN count(r) AS n", {"ids": first})
    assert n_links[0]["n"] == 2, n_links
    n_ep = _query(
        f"MATCH (ta:`{MEMORY_TOOL_ACTION}`)-[r:`{DCTERMS_IS_PART_OF}`]->"
        f"(:`{MEMORY_EPISODE}` {{id: $eid}}) RETURN count(r) AS n", {"eid": eid})
    assert n_ep[0]["n"] == 3, n_ep
    heads = _query(
        f"MATCH (:`{MEMORY_EPISODE}` {{id: $eid}})-[r:`{MEMORY_CHAIN_HEAD}`]->() "
        f"RETURN count(r) AS n", {"eid": eid})
    assert heads[0]["n"] == 1, heads


@test("stage_tool_actions: a missing Episode writes no orphan ToolActions")
def _():
    eid = _episode_id()  # never stored
    try:
        stage_tool_actions(_turn_events(), eid)
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "episode not found" in str(e), e
    orphans = _query(
        f"MATCH (ta:`{MEMORY_TOOL_ACTION}`) WHERE ta.`{DCTERMS_TITLE}` = 'curl' "
        f"AND NOT (ta)-[:`{DCTERMS_IS_PART_OF}`]->(:`{MEMORY_EPISODE}`) "
        f"RETURN count(ta) AS n")
    assert orphans[0]["n"] == 0, orphans


# ── Episode chain for host captures (neptune-memory-capture) ──────────

from neptune_memory.graph import chain_append_episode  # noqa: E402
import neptune_memory.graph as _g  # noqa: E402


def _session_chain(sid):
    head = _query(
        f"MATCH (:`{MEMORY_SESSION}` {{id: $sid}})-[:`{MEMORY_CHAIN_HEAD}`]->"
        f"(h:`{MEMORY_EPISODE}`) RETURN h.id AS h", {"sid": sid})
    links = _query(
        f"MATCH (c:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(:`{MEMORY_SESSION}` {{id: $sid}}) "
        f"MATCH (c)-[:`{MEMORY_PRECEDED_BY}`]->(p:`{MEMORY_EPISODE}`) "
        f"RETURN c.id AS c, p.id AS p", {"sid": sid})
    return [h["h"] for h in head], {(l["c"], l["p"]) for l in links}


@test("chain_append_episode: real graph, 3 episodes, re-append is a no-op")
def _():
    import uuid as _uuid
    sid = _g._iri("session", f"s-{_uuid.uuid4().hex[:12]}")
    _query(f"MERGE (:`{MEMORY_SESSION}` {{id: $sid}})", {"sid": sid})
    eids = []
    for _i in range(3):
        eid = _new_episode()
        _query(f"MATCH (e {{id: $eid}}), (s {{id: $sid}}) "
               f"MERGE (e)-[:`{DCTERMS_IS_PART_OF}`]->(s)", {"eid": eid, "sid": sid})
        chain_append_episode(sid, eid)
        eids.append(eid)
    chain_append_episode(sid, eids[-1])  # a retried capture
    heads, links = _session_chain(sid)
    assert heads == [eids[2]], heads
    assert links == {(eids[1], eids[0]), (eids[2], eids[1])}, links


@test("neptune-memory-capture: two graph captures on one session are chained")
def _():
    import importlib.machinery, importlib.util, io, uuid as _uuid
    cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "bin", "neptune-memory-capture")
    key = f"integ/chain/{_uuid.uuid4().hex}"
    results = []
    for n in range(2):
        loader = importlib.machinery.SourceFileLoader("capture_cli_integ", cli)
        spec = importlib.util.spec_from_loader("capture_cli_integ", loader, origin=cli)
        mod = importlib.util.module_from_spec(spec)
        mod.__file__ = cli
        loader.exec_module(mod)
        _g._session_id_cached = _g._SESSION_UNRESOLVED  # the CLI sets the session id per process
        payload = {"prompt": f"turn {n}", "assistant_response": f"answer {n}",
                   "session_key": key}
        out = io.StringIO()
        with _um.patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"}), \
             _um.patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             _um.patch("sys.stdout", out):
            try:
                mod.main()
            except SystemExit as e:
                assert e.code in (0, None), e.code
        results.append(json.loads(out.getvalue().strip().splitlines()[-1]))
    _g._session_id_cached = _g._SESSION_UNRESOLVED
    for r in results:
        assert "episode_chain_error" not in r, r
    sid = _g._resolve_id(results[0]["session_id"])
    e0, e1 = (_g._resolve_id(r["episode_id"]) for r in results)
    heads, links = _session_chain(sid)
    assert heads == [e1], heads
    assert links == {(e1, e0)}, links


# ── A failed Episode link never drops the turn's ToolActions ──
#
# Rooms (2.40/2.41) wrote the episode→scope link as its own MERGE inside the
# episode-store try, before episode_in_graph=True: one failure of that query
# left the Episode stored but treated as absent, so the session chain append
# and every ToolAction of the turn were skipped. Real graph; only the targeted
# link query is made to fail.

from neptune_memory.vocab import MEMORY_PROJECT  # noqa: E402


def _capture_with_failing(marker, n_events=2):
    """Run the capture CLI in process against the real graph with the one
    _query whose text contains *marker* raising. Returns (result, scope, events)."""
    import importlib.machinery, importlib.util, io, uuid as _uuid
    cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "bin", "neptune-memory-capture")
    scope = _g._iri("scope", f"S-{_uuid.uuid4().hex[:8]}")
    _query(f"MERGE (:`{MEMORY_PROJECT}` {{id: $s}})", {"s": scope})
    loader = importlib.machinery.SourceFileLoader("capture_cli_link", cli)
    spec = importlib.util.spec_from_loader("capture_cli_link", loader, origin=cli)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = cli
    loader.exec_module(mod)
    _g._session_id_cached = None
    tool = f"linkfail-{_uuid.uuid4().hex[:8]}"
    payload = {"prompt": "turn", "assistant_response": "answer",
               "session_key": f"integ/linkfail/{_uuid.uuid4().hex}",
               "binding": scope,
               "tool_events": [{"tool": tool, "input": {"i": i}, "output": {"o": i},
                                "ts": i} for i in range(n_events)]}
    real_query, hits = _g._query, []

    def flaky(q, params=None, *a, **kw):
        if marker in q:
            hits.append(q)
            raise ConnectionError("injected: link query failed")
        return real_query(q, params, *a, **kw)

    out = io.StringIO()
    code = 0
    with _um.patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                                     "NEPTUNE_MEMORY_TOOL_ACTIONS_SYNC": "1"}), \
         _um.patch("neptune_memory.graph._query", side_effect=flaky), \
         _um.patch("sys.stdin", io.StringIO(json.dumps(payload))), \
         _um.patch("sys.stdout", out):
        try:
            mod.main()
        except SystemExit as e:
            code = e.code or 0
    _g._session_id_cached = None
    assert hits, f"fault never injected: no query contained {marker!r}"
    assert code == 0, (code, out.getvalue())
    return json.loads(out.getvalue().strip().splitlines()[-1]), scope, tool


def _turn_state(result, scope, tool):
    eid = _g._resolve_id(result["episode_id"])
    sid = _g._resolve_id(result["session_id"])
    tas = _query(
        f"MATCH (ta:`{MEMORY_TOOL_ACTION}`)-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(:`{MEMORY_EPISODE}` {{id: $eid}}) "
        f"WHERE ta.`{DCTERMS_TITLE}` = $t RETURN count(ta) AS n",
        {"eid": eid, "t": tool})[0]["n"]
    in_scope = _query(
        f"MATCH (:`{MEMORY_EPISODE}` {{id: $eid}})-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(sc {{id: $sc}}) RETURN count(sc) AS n", {"eid": eid, "sc": scope})[0]["n"]
    heads, _ = _session_chain(sid)
    return tas, in_scope, heads, eid


@test("capture: failed episode→scope link still writes ToolActions and chains")
def _():
    # The episode→scope MERGE is the only query naming both $eid and $sc.
    result, scope, tool = _capture_with_failing("(sc {id: $sc})")
    assert "injected" in result.get("episode_scope_error", ""), result
    assert "episode_session_error" not in result, result
    assert result["tool_actions"] == 2, result
    tas, in_scope, heads, eid = _turn_state(result, scope, tool)
    assert tas == 2, f"ToolActions dropped: {tas}"
    assert in_scope == 0, "the failed link must not have been written"
    assert heads == [eid], f"session chain not appended: {heads}"


@test("capture: failed episode→session link still writes ToolActions")
def _():
    # The episode→session MERGE (not the session→scope binding, which MATCHes sc).
    result, scope, tool = _capture_with_failing("WITH s MATCH (e {id: $eid})")
    assert "injected" in result.get("episode_session_error", ""), result
    assert "episode_scope_error" not in result, result
    assert result["tool_actions"] == 2, result
    tas, in_scope, heads, eid = _turn_state(result, scope, tool)
    assert tas == 2, f"ToolActions dropped: {tas}"
    assert in_scope == 1, "the scope link is independent of the session link"
    assert heads == [eid], f"session chain not appended: {heads}"
    sid = _g._resolve_id(result["session_id"])
    linked = _query(
        f"MATCH (:`{MEMORY_EPISODE}` {{id: $eid}})-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(:`{MEMORY_SESSION}` {{id: $sid}}) RETURN count(*) AS n",
        {"eid": eid, "sid": sid})[0]["n"]
    assert linked == 0, "the failed session link must not have been written"
