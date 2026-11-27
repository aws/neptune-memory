#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for ResourceUpdate and versioned ResourceGet.

Covers: version creation, promotion, metadata-only, concurrency guards,
validation errors, tags semantics, and response shapes.

Uses moto to mock S3 — no real AWS resources created.
Requires a local Neptune Analytics container (enforced by harness).
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from moto import mock_aws
import boto3

# ── S3 mock setup ─────────────────────────────────────────────────────

_BUCKET = f"neptune-memory-{os.environ.get('NEPTUNE_GRAPH_ID', 'local')}"
os.environ["NEPTUNE_MEMORY_S3_BUCKET"] = _BUCKET
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

_mock = mock_aws()
_mock.start()

# Patch Bedrock-dependent functions (moto doesn't mock Bedrock)
import unittest.mock as _um
_embed_patch = _um.patch("neptune_memory.graph._embed", return_value=[0.1] * 1024)
# server imports _embed into its own namespace, so patch that binding too:
# with graph._embed alone, server._embed stays real when another file in the
# same shard imported server first (test_031 lines 36-39; T167).
_server_embed_patch = _um.patch("neptune_memory.server._embed", return_value=[0.1] * 1024)
_abstract_patch = _um.patch("neptune_memory.graph._generate_abstract",
                            side_effect=lambda content, *a, **kw: content[:200] + "...")
_embed_patch.start()
_server_embed_patch.start()
_abstract_patch.start()

# Create mock S3 bucket
boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=_BUCKET)

# Create S3Vectors bucket + index
_s3v = boto3.client("s3vectors", region_name="us-east-1")
_s3v.create_vector_bucket(vectorBucketName=_BUCKET)
_s3v.create_index(vectorBucketName=_BUCKET, indexName="overflow",
                  dataType="float32", dimension=1024, distanceMetric="cosine")

# Reset cached S3 client so it picks up moto mock
import neptune_memory.graph as _g
_g._s3 = None

# ── Helpers ────────────────────────────────────────────────────────────

def _get_tags(rid):
    rows = _raw_query(
        f"MATCH (r {{id: $rid}})-[:`{DCTERMS_SUBJECT}`]->(c) "
        f"RETURN c.`{SKOS_PREF_LABEL}` AS lbl",
        {"rid": rid})
    return sorted([r["lbl"] for r in rows])


def _get_version_count(rid):
    rows = _raw_query(
        f"MATCH (v)-[:`{IANA_VER_HISTORY}`]->(r {{id: $rid}}) RETURN count(v) AS cnt",
        {"rid": rid})
    return rows[0]["cnt"] if rows else 0


# ── Test 1: content_body creates first version (non-S3 promotion) ──────

@test("ResourceUpdate: content_body on unversioned resource creates v/1")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bookmark"))
    rid = r["id"]
    r2 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="Hello version 1"))
    assert "version_id" in r2, f"Expected version_id in response: {r2}"
    assert r2["version_id"].endswith("/v/1"), f"Expected v/1: {r2['version_id']}"
    assert r2.get("prev_version_id") is None, "First version has no prev"
    # Verify graph state
    assert _get_version_count(rid) == 1


# ── Test 2: second content_body creates v/2 (normal swap) ─────────────

@test("ResourceUpdate: second content_body creates v/2 with prev_version_id")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm2"))
    rid = r["id"]
    r1 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="Version 1"))
    r2 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="Version 2"))
    assert r2["version_id"].endswith("/v/2"), f"Expected v/2: {r2['version_id']}"
    assert r2["prev_version_id"] == r1["version_id"]
    assert _get_version_count(rid) == 2


# ── Test 3: ResourceGet returns versioned response ─────────────────────

@test("ResourceGet: versioned resource returns version object")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm3"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="Content v1"))
    get_r = json.loads(ResourceGet(rid))
    assert get_r.get("version") is not None, f"Expected version in response: {get_r}"
    assert get_r["version"]["seq"] == 1
    assert get_r["version_count"] == 1


# ── Test 4: ResourceGet returns unversioned response ───────────────────

@test("ResourceGet: unversioned resource returns version=null")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm4"))
    rid = r["id"]
    get_r = json.loads(ResourceGet(rid))
    assert get_r.get("version") is None
    assert get_r["version_count"] == 0
    assert "source" in get_r


# ── Test 5: ResourceGet with version parameter ─────────────────────────

@test("ResourceGet: version=1 returns specific version")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm5"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="V1 content"))
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="V2 content"))
    get_r = json.loads(ResourceGet(rid, version=1))
    assert get_r["version"]["seq"] == 1
    assert "validUntil" in get_r["version"], "v/1 should have validUntil after being superseded"


# ── Test 6: metadata-only update (title) ──────────────────────────────

@test("ResourceUpdate: title only is metadata update, no version created")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm6"))
    rid = r["id"]
    r2 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), title="New Title"))
    assert "version_id" not in r2, "Metadata update should not create version"
    assert "modified" in r2


# ── Test 7: tags=[] clears all, tags=None unchanged ───────────────────

@test("ResourceUpdate: tags=[] clears, tags=None unchanged")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm7", tags=["alpha", "beta"]))
    rid = r["id"]
    assert _get_tags(rid) == ["alpha", "beta"]
    # tags=None — no change
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), title="x"))
    assert _get_tags(rid) == ["alpha", "beta"]
    # tags=[] — clear
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), tags=[]))
    assert _get_tags(rid) == []


# ── Test 8: tags=["new"] replaces ──────────────────────────────────────

@test("ResourceUpdate: tags=['new'] replaces all existing")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm8", tags=["old-a", "old-b"]))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), tags=["replacement"]))
    assert _get_tags(rid) == ["replacement"]


# ── Test 9: validation — no parameters ─────────────────────────────────

@test("ResourceUpdate: no parameters raises error")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm9"))
    rid = r["id"]
    result = json.loads(ResourceUpdate(rid, expected_version=cv(rid)))
    assert "error" in result, f"Expected error: {result}"
    assert "At least one parameter" in result["error"]


# ── Test 10: validation — nonexistent resource ─────────────────────────

@test("ResourceUpdate: nonexistent resource raises error")
def _():
    result = json.loads(ResourceUpdate("resource/R-00000000", expected_version=cv("resource/R-00000000"), title="x"))
    assert "error" in result, f"Expected error: {result}"
    assert "not found" in result["error"]


# ── Test 11: validation — deprecated + content ─────────────────────────

@test("ResourceUpdate: content on deprecated resource raises error")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm11"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), status="deprecated"))
    result = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="new"))
    assert "error" in result
    assert "deprecated" in result["error"]


# ── Test 12: validation — content_body + source mutual exclusion ───────

@test("ResourceUpdate: content_body + source raises error")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm12"))
    rid = r["id"]
    result = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="x", source="https://x.com"))
    assert "error" in result
    assert "not both" in result["error"]


# ── Test 13: validation — source_episode without content ───────────────

@test("ResourceUpdate: source_episode without content raises error")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm13"))
    rid = r["id"]
    result = json.loads(ResourceUpdate(rid, expected_version=cv(rid), source_episode="episode/E-00000000"))
    assert "error" in result
    assert "source_episode" in result["error"]


# ── Test 14: bookmark URL update on unversioned ────────────────────────

@test("ResourceUpdate: source on unversioned updates bookmark in place")
def _():
    r = json.loads(ResourceCreate(source="https://old.example.com/doc"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), source="https://new.example.com/doc"))
    get_r = json.loads(ResourceGet(rid))
    assert get_r["source"] == "https://new.example.com/doc"
    assert get_r["version_count"] == 0  # no version created


# ── Test 15: bookmark URL on versioned raises error ────────────────────

@test("ResourceUpdate: source without copy_to_s3 on versioned raises error")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm15"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="versioned"))
    result = json.loads(ResourceUpdate(rid, expected_version=cv(rid), source="https://new.url"))
    assert "error" in result
    assert "Bookmark URL" in result["error"]


# ── Test 16: copy-on-write invariant ──────────────────────────────────

@test("ResourceUpdate: copy-on-write keeps concept node source in sync")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm16"))
    rid = r["id"]
    r1 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="V1 body"))
    # Concept node source should match version source
    get_r = json.loads(ResourceGet(rid))
    concept_source = _raw_query(f"MATCH (r {{id: $rid}}) RETURN r.`{DCTERMS_SOURCE}` AS src", {"rid": rid})[0]["src"]
    version_source = get_r["version"]["source"]
    assert concept_source == version_source, f"Copy-on-write broken: concept={concept_source} version={version_source}"


# ── Test 17: ResourceGet version not found ─────────────────────────────

@test("ResourceGet: nonexistent version returns error")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm17"))
    rid = r["id"]
    result = json.loads(ResourceGet(rid, version=99))
    assert "error" in result
    assert "Version 99" in result["error"]


# ── Test 18: format-only on versioned updates both nodes ───────────────

@test("ResourceUpdate: format-only on versioned updates concept AND latest version")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm18"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="body", format="text/plain"))
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), format="text/markdown"))
    # Check concept node
    concept_fmt = _raw_query(f"MATCH (r {{id: $rid}}) RETURN r.`{DCTERMS_FORMAT}` AS fmt", {"rid": rid})[0]["fmt"]
    assert concept_fmt == "text/markdown", f"Concept format: {concept_fmt}"
    # Check latest version
    ver_fmt = _raw_query(
        f"MATCH (r {{id: $rid}})-[:`{IANA_LATEST_VER}`]->(v) RETURN v.`{DCTERMS_FORMAT}` AS fmt",
        {"rid": rid})[0]["fmt"]
    assert ver_fmt == "text/markdown", f"Version format: {ver_fmt}"


# ── Test 19: Mode 3 bookmark guard prevents TOCTOU ────────────────────

@test("ResourceUpdate: Mode 3 bookmark guard rejects if promoted concurrently")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm19"))
    rid = r["id"]
    # Promote resource (simulate another agent versioning it)
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="versioned"))
    # Now try bookmark update — should fail
    result = json.loads(ResourceUpdate(rid, expected_version=cv(rid), source="https://new.url"))
    assert "error" in result
    assert "Bookmark URL" in result["error"]


# ── Test 20: status update works ──────────────────────────────────────

@test("ResourceUpdate: status='deprecated' then reactivate")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm20"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), status="deprecated"))
    get_r = json.loads(ResourceGet(rid))
    assert get_r["status"] == "deprecated"
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), status="active"))
    get_r2 = json.loads(ResourceGet(rid))
    assert get_r2["status"] == "active"


# ── Test 21: ProcedureUpdate tags=[] also works (regression) ──────────

@test("ProcedureUpdate: tags=[] clears all tags")
def _():
    r = json.loads(ProcedureCreate("test-proc-tags", "body", tags=["aaa", "bbb"]))
    pid = r["id"]
    tags_before = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{DCTERMS_SUBJECT}`]->(c) RETURN c.`{SKOS_PREF_LABEL}` AS lbl",
        {"pid": pid})
    assert len(tags_before) == 2
    json.loads(ProcedureUpdate(pid, expected_version=cv(pid), tags=[]))
    tags_after = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{DCTERMS_SUBJECT}`]->(c) RETURN c.`{SKOS_PREF_LABEL}` AS lbl",
        {"pid": pid})
    assert len(tags_after) == 0, f"Expected 0 tags, got {len(tags_after)}"


# ── Test 22: copy_to_s3 without source ─────────────────────────────────

@test("ResourceUpdate: copy_to_s3 without source raises error")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm22"))
    rid = r["id"]
    result = json.loads(ResourceUpdate(rid, expected_version=cv(rid), copy_to_s3=True))
    assert "error" in result
    assert "copy_to_s3 requires source" in result["error"]


# ── Test 23: version provenance edges ──────────────────────────────────

@test("ResourceUpdate: version has prov:wasGeneratedBy edge")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm23"))
    rid = r["id"]
    r2 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="provenance test"))
    vid = r2["version_id"]
    rows = _raw_query(
        f"MATCH (v {{id: $vid}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"vid": vid})
    assert len(rows) == 1, f"Expected 1 provenance edge, got {len(rows)}"


# ── Test 24: Metadata-only update succeeds on deprecated resource ─────────

@test("ResourceUpdate: metadata-only (title) allowed on deprecated resource")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/bm24"))
    rid = r["id"]
    # Version it first
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="v1 content"))
    # Deprecate
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), status="deprecated"))
    # Metadata-only update on deprecated resource should succeed
    r3 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), title="new title after deprecation"))
    assert "error" not in r3, f"Metadata update on deprecated should succeed: {r3}"


# ── Test 25: S3-backed promotion (content→version→new version) ─────────

@test("ResourceUpdate: S3-backed promotion creates v/1 from existing content")
def _():
    # Create a resource WITH content_body (gets uploaded to S3, no version yet)
    r = json.loads(ResourceCreate(
        content_body="original content",
        format="text/plain",
        title="S3 promo test"))
    rid = r["id"]
    # Concept node should have S3 source
    concept_src = _raw_query(
        f"MATCH (r {{id: $rid}}) RETURN r.`{DCTERMS_SOURCE}` AS src",
        {"rid": rid})[0]["src"]
    assert concept_src.startswith("s3://"), f"Expected S3 source on concept: {concept_src}"
    # No version yet
    assert _get_version_count(rid) == 0

    # Now update with new content — triggers S3-backed promotion (v/1 from existing, v/2 from new)
    r2 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="updated content"))
    assert "version_id" in r2, f"Expected version_id: {r2}"
    # Should have 2 versions: v/1 (promoted from original) + v/2 (new content)
    assert _get_version_count(rid) == 2, f"Expected 2 versions: {_get_version_count(rid)}"
    assert r2["version_id"].endswith("/v/2"), f"Expected v/2: {r2['version_id']}"
    assert r2["prev_version_id"].endswith("/v/1"), f"Expected prev=v/1: {r2['prev_version_id']}"

    # Verify v/1 has the original S3 content (copied from concept node)
    v1_src = _raw_query(
        f"MATCH (v {{id: $vid}}) RETURN v.`{DCTERMS_SOURCE}` AS src",
        {"vid": r2["prev_version_id"]})[0]["src"]
    assert v1_src.startswith("s3://"), f"v/1 should have S3 source: {v1_src}"

    # Verify v/2 has different S3 content
    v2_src = _raw_query(
        f"MATCH (v {{id: $vid}}) RETURN v.`{DCTERMS_SOURCE}` AS src",
        {"vid": r2["version_id"]})[0]["src"]
    assert v2_src.startswith("s3://"), f"v/2 should have S3 source: {v2_src}"
    assert v1_src != v2_src, "v/1 and v/2 should have different S3 URIs"


# ── Test 26: ResourceGet include_content=True returns body ──────────────

@test("ResourceGet: include_content=True returns version body from S3")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/incl26"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="fetchable body content"))
    # Get with include_content
    get_r = json.loads(ResourceGet(rid, include_content=True))
    assert "version" in get_r, f"Expected version in response: {get_r}"
    ver = get_r["version"]
    assert "body" in ver, f"Expected body in version with include_content=True: {ver}"
    assert ver["body"] == "fetchable body content", f"Body mismatch: {ver['body']}"


# ── Test 27: source_episode creates prov:wasDerivedFrom edge ──────────

@test("ResourceUpdate: source_episode creates prov:wasDerivedFrom edge on version")
def _():
    # Create an episode to reference
    with _graph_episodes():
        ep = json.loads(EpisodeCreate(
            human_input="test input",
            agent_response="test response"))
    ep_id = ep["id"]

    r = json.loads(ResourceCreate(source="https://example.com/ep27"))
    rid = r["id"]
    r2 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="derived content", source_episode=ep_id))
    vid = r2["version_id"]

    # Verify prov:wasDerivedFrom edge exists from version to episode
    rows = _raw_query(
        f"MATCH (v {{id: $vid}})-[:`{PROV_DERIVED_FROM}`]->(e {{id: $eid}}) RETURN e.id AS eid",
        {"vid": vid, "eid": ep_id})
    assert len(rows) == 1, f"Expected wasDerivedFrom edge to episode, got {len(rows)} rows"
    assert rows[0]["eid"] == ep_id


if __name__ == "__main__":
    pass  # harness runs tests via decorators


# ── expected_version tests ─────────────────────────────────────────────

@test("ResourceUpdate: expected_version match succeeds")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/ev-match"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="version 1"))  # v/1
    r2 = json.loads(ResourceUpdate(rid, content_body="version 2", expected_version=1))
    assert "/v/2" in r2["version_id"]

@test("ResourceUpdate: expected_version mismatch fails with version_conflict")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/ev-mismatch"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="version 1"))  # v/1
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="version 2"))  # v/2
    r3 = json.loads(ResourceUpdate(rid, content_body="version 3", expected_version=1))
    assert "error" in r3, f"Expected error, got: {r3}"
    assert "version_conflict" in r3["error"], f"Expected version_conflict, got: {r3['error']}"
    assert "expected v/1" in r3["error"]
    assert "current is v/2" in r3["error"]

@test("ResourceUpdate: missing/negative expected_version is rejected, nothing written")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/ev-omit"))
    rid = r["id"]
    # Missing required parameter: a TypeError (direct call) or the tool's
    # error envelope — never a write.
    try:
        r0 = json.loads(ResourceUpdate(rid, content_body="version 1"))
        assert "error" in r0 and "expected_version" in r0["error"], r0
    except TypeError as e:
        assert "expected_version" in str(e), e
    for bad in (-1, None, True):
        r2 = json.loads(ResourceUpdate(rid, expected_version=bad, content_body="version 1"))
        assert "error" in r2 and "expected_version is required" in r2["error"], (bad, r2)
    got = json.loads(ResourceGet(rid))
    assert got["current_version"] == 0 and got.get("version_count") == 0, got

@test("ResourceUpdate: read-then-write chain via current_version never false-conflicts")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/ev-omit-adv"))
    rid = r["id"]
    assert json.loads(ResourceGet(rid))["current_version"] == 0
    ev = 0
    for n, body in enumerate(("v1", "v2", "v3"), start=1):
        out = json.loads(ResourceUpdate(rid, expected_version=ev, content_body=body))
        assert "error" not in out and out["current_version"] == n, out
        ev = json.loads(ResourceGet(rid))["current_version"]
        assert ev == n
    # And an EXPLICIT stale expected_version still DOES conflict (CAS intact):
    r4 = json.loads(ResourceUpdate(rid, content_body="v4", expected_version=1))
    assert "error" in r4 and "version_conflict" in r4["error"], \
        f"explicit stale expected_version must still conflict: {r4}"

@test("ResourceUpdate: expected_version on unversioned resource (v/0)")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/ev-unver"))
    rid = r["id"]
    # expected_version=0 means "I expect no versions exist"
    r2 = json.loads(ResourceUpdate(rid, content_body="first version", expected_version=0))
    assert "/v/" in r2["version_id"]
    # expected_version=1 on unversioned should fail
    r3 = json.loads(ResourceCreate(source="https://example.com/ev-unver2"))
    rid3 = r3["id"]
    r_bad = json.loads(ResourceUpdate(rid3, content_body="bad", expected_version=1))
    assert "error" in r_bad, f"Expected error, got: {r_bad}"
    assert "version_conflict" in r_bad["error"]


# ── ResourceUpdate: tag wiring (D2 atomic tags) ──────────────────────

@test("ResourceUpdate: body + tags atomically replaces tags")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/tag-body", tags=["old"]))
    rid = r["id"]
    assert _get_tags(rid) == ["old"]
    r2 = json.loads(ResourceUpdate(rid, content_body="v1", tags=["new-a", "new-b"],
                                   expected_version=0))
    assert "error" not in r2, f"Expected success: {r2}"
    assert _get_tags(rid) == ["new-a", "new-b"]


@test("ResourceUpdate: metadata-only + tags (with expected_version)")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/tag-meta"))
    rid = r["id"]
    json.loads(ResourceUpdate(rid, content_body="v1", expected_version=0))
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), tags=["alpha", "beta"]))  # unguarded
    assert _get_tags(rid) == ["alpha", "beta"]
    r2 = json.loads(ResourceUpdate(rid, title="new", tags=["gamma"],
                                   expected_version=1))
    assert "error" not in r2, f"Expected success: {r2}"
    assert _get_tags(rid) == ["gamma"]


@test("ResourceUpdate: unguarded path + tags (expected_version=0)")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/tag-unguard", tags=["orig"]))
    rid = r["id"]
    r2 = json.loads(ResourceUpdate(rid, title="t2", tags=["unguarded"],
                                   expected_version=0))
    assert "error" not in r2, f"Expected success: {r2}"
    assert _get_tags(rid) == ["unguarded"]


@test("ResourceUpdate: tags=[] clears all on body path")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/tag-clear", tags=["doomed"]))
    rid = r["id"]
    assert _get_tags(rid) == ["doomed"]
    r2 = json.loads(ResourceUpdate(rid, content_body="v1", tags=[],
                                   expected_version=0))
    assert "error" not in r2, f"Expected success: {r2}"
    assert _get_tags(rid) == []


# ── Fallback: NULL source on concept node ────────────────

@test("ResourceUpdate: NULL source fallback creates v/1 directly")
def _():
    # Create a resource with no S3 source (bookmark-only)
    r = json.loads(ResourceCreate(source="https://example.com/null-src-test"))
    rid = r["id"]
    # The concept node has dcterms:source = "https://example.com/..." (not s3://)
    # When we add content, the engine should skip S3 promotion and create v/1 directly
    r2 = json.loads(ResourceUpdate(rid, content_body="first content",
                                   expected_version=0))
    assert "error" not in r2, f"Expected success: {r2}"
    assert "/v/1" in r2["version_id"], f"Should create v/1 directly: {r2}"


# ── _resolve_tag_concepts unit tests ─────────────────────────────────

@test("_resolve_tag_concepts: deduplicates normalized labels")
def _():
    from neptune_memory.server import _resolve_tag_concepts
    iris, resolved = _resolve_tag_concepts(["Foo", "foo", "FOO", "bar"])
    labels = [r["label"] for r in resolved]
    assert labels == ["foo", "bar"], f"Should dedup to 2: {labels}"
    assert len(iris) == 2, f"Should have 2 IRIs: {iris}"


@test("_resolve_tag_concepts: deterministic ID for new concepts")
def _():
    from neptune_memory.server import _resolve_tag_concepts
    iris1, _ = _resolve_tag_concepts(["deterministic-test-xyz"])
    iris2, _ = _resolve_tag_concepts(["deterministic-test-xyz"])
    assert iris1 == iris2, f"Same label should produce same IRI: {iris1} vs {iris2}"


@test("_resolve_tag_concepts: finds existing concept by prefLabel")
def _():
    from neptune_memory.server import _resolve_tag_concepts
    # Create a tag via ResourceCreate so it exists in the graph
    json.loads(ResourceCreate(source="https://example.com/tag-lookup", tags=["existing-concept-test"]))
    iris, resolved = _resolve_tag_concepts(["existing-concept-test"])
    assert len(iris) == 1
    assert resolved[0]["is_new"] == False, f"Should find existing: {resolved}"


# ── Metadata-only on a promoted resource ──

@test("ResourceUpdate: metadata-only with stale expected_version=0 after promotion conflicts; current lands")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/meta-rebaseline"))
    rid = r["id"]
    r1 = json.loads(ResourceUpdate(rid, expected_version=0, content_body="v1"))
    assert "/v/1" in r1["version_id"], f"expected v/1: {r1}"
    stale = json.loads(ResourceUpdate(rid, expected_version=0, title="stale title"))
    assert "error" in stale and "version_conflict" in stale["error"], stale
    ok = json.loads(ResourceUpdate(rid, expected_version=1, title="rebaselined title"))
    assert "error" not in ok, ok
    got = json.loads(ResourceGet(rid))
    assert got.get("title") == "rebaselined title", \
        f"title not persisted: {got.get('title')}"
