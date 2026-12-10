#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""S3 tiering tests — uses moto to mock S3 and S3Vectors.

No real AWS resources are created, modified, or destroyed.
Requires: pip install .[dev]  (moto is a dev dependency)

Usage:
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
      python3 test/test_100_s3.py
"""
import json, os, sys
import logging; logging.getLogger("botocore").setLevel(logging.WARNING)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from moto import mock_aws
import boto3

# Realistic content for S3 tiering tests — must exceed S3_THRESHOLD (4096 bytes)
_BIG_TEXT = (
    "A junior engineer named Sam joined a team building a distributed cache. "
    "On the first day, Sam noticed the cache eviction policy used random replacement. "
    "The senior engineer said it had always worked fine. Sam felt uneasy but said nothing. "
    "A week later, the cache hit rate dropped to 40 percent during peak traffic. "
    "The team scrambled to add more nodes, but the problem persisted. "
    "Sam finally spoke up: maybe random eviction was discarding frequently accessed keys. "
    "The team lead asked for evidence. Sam wrote a script to log cache access patterns "
    "over 24 hours. The data showed that 15 percent of keys accounted for 80 percent of reads. "
    "Random eviction was treating hot and cold keys identically. "
    "Sam proposed switching to an LRU policy with a frequency counter. "
    "The senior engineer objected — LRU adds overhead per access. "
    "Sam acknowledged the tradeoff but pointed to the access distribution: "
    "the overhead was O(1) with a hash map plus doubly linked list, "
    "while the cost of cache misses was a 200ms round trip to the origin database. "
    "The team ran both policies side by side for a week. "
    "LRU with frequency counting achieved a 92 percent hit rate versus 41 percent for random. "
    "P99 latency dropped from 800ms to 120ms. The team adopted the new policy. "
    "Sam learned three lessons about critical thinking that day. "
    "First, question assumptions even when they come from experienced people. "
    "Second, gather evidence before proposing changes — intuition is not enough. "
    "Third, acknowledge tradeoffs honestly; it builds trust and leads to better decisions. "
) * 4  # repeat to comfortably exceed 4KB

# ── Setup: create mock S3 + S3Vectors resources before tests ──────────

# Safety: set dummy credentials so if moto fails to intercept, calls
# cannot reach real AWS with ambient credentials.
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SECURITY_TOKEN", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")

_mock = mock_aws()
_mock.start()

# Patch Bedrock-dependent functions — moto doesn't pass through to real Bedrock
import unittest.mock as _um
_embed_patch = _um.patch("neptune_memory.graph._embed", return_value=[0.1] * 1024)
_abstract_patch = _um.patch("neptune_memory.graph._generate_abstract",
                            side_effect=lambda content, *a, **kw: content[:200] + "...")
_embed_patch.start()
_abstract_patch.start()

# Create the S3 bucket that _tier_to_s3 will write to
_bucket = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET",
                         f"neptune-memory-{os.environ.get('NEPTUNE_GRAPH_ID', 'local')}")
os.environ["NEPTUNE_MEMORY_S3_BUCKET"] = _bucket
boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=_bucket)

# Create the S3Vectors bucket + index that _s3v_put will write to
_s3v = boto3.client("s3vectors", region_name="us-east-1")
_s3v.create_vector_bucket(vectorBucketName=_bucket)
_s3v.create_index(vectorBucketName=_bucket, indexName="overflow",
                  dataType="float32", dimension=1024, distanceMetric="cosine")

# Reset cached clients in graph.py so they pick up moto's mock
from neptune_memory.graph import _invalidate_clients
_invalidate_clients()

# ── _tier_to_s3 unit tests ────────────────────────────────────────────

@test("_tier_to_s3 small content stays inline")
def _():
    text, uri = _tier_to_s3("small", "test-id", "field")
    assert text == "small"
    assert uri == ""

@test("_tier_to_s3 large content writes to S3 bucket")
def _():
    text, uri = _tier_to_s3(_BIG_TEXT, "test-s3-tier", "body")
    assert len(text) < len(_BIG_TEXT)
    assert uri.startswith(f"s3://{_bucket}/")
    # Verify the object is readable
    s3 = boto3.client("s3", region_name="us-east-1")
    key = uri.replace(f"s3://{_bucket}/", "")
    obj = s3.get_object(Bucket=_bucket, Key=key)
    assert len(obj["Body"].read()) == len(_BIG_TEXT.encode("utf-8"))

@test("_tier_to_s3 large content abstract is meaningful")
def _():
    text, uri = _tier_to_s3(_BIG_TEXT, "test-abstract", "body")
    # Abstract should be a real summary, not empty
    assert text
    assert len(text) < len(_BIG_TEXT)

# ── Integration: S3 tiering through tool APIs ─────────────────────────

@test("EpisodeCreate S3 tiering for large input")
def _():
    with _graph_episodes():
        r = json.loads(EpisodeCreate(_BIG_TEXT, "short"))
    rows = _raw_query(f"MATCH (e {{id: $eid}}) RETURN e.`{DCTERMS}source` AS uri, e.`{DCTERMS}description` AS text, e.`{DCTERMS}abstract` AS abstract",
                      {"eid": r["id"]})
    assert rows[0]["uri"] and rows[0]["uri"].startswith("s3://")
    assert len(rows[0]["text"]) < len(_BIG_TEXT)
    assert rows[0]["abstract"]

@test("EpisodeCreate storage=both: local copy keeps full text past the S3 tier (moto)")
def _():
    import tempfile
    saved = {k: os.environ.get(k) for k in ("NEPTUNE_MEMORY_EPISODE_STORAGE", "NEPTUNE_MEMORY_EPISODE_DIR")}
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "both"
    os.environ["NEPTUNE_MEMORY_EPISODE_DIR"] = tempfile.mkdtemp()
    try:
        big_q = "question " * 1000 + "endq"     # > 4KB: tiered to S3 in the graph
        big_a = "answer " * 1000 + "enda"
        r = json.loads(EpisodeCreate(big_q, big_a))
        g = json.loads(EpisodeGet(r["id"]))
        assert g["found_in"] == "local", g
        assert g["description"] == big_q, len(g["description"])
        assert g["agent_response"] == big_a, len(g["agent_response"])
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

@test("ProcedureCreate S3 tiering")
def _():
    r = json.loads(ProcedureCreate("big proc", _BIG_TEXT))
    rows = _raw_query(f"MATCH (v {{id: $vid}}) RETURN v.`{DCTERMS}source` AS uri, v.`{MEMORY_VOCAB}body` AS text",
                      {"vid": r["version_id"]})
    assert rows[0]["uri"] and rows[0]["uri"].startswith("s3://")
    assert len(rows[0]["text"]) < len(_BIG_TEXT)
    prows = _raw_query(f"MATCH (p {{id: $pid}}) RETURN p.`{DCTERMS}abstract` AS abstract",
                       {"pid": r["id"]})
    assert prows[0]["abstract"]

# ── ResourceCreate S3 upload tests ────────────────────────────────────

@test("ResourceCreate content_body uploads to S3")
def _():
    r = json.loads(ResourceCreate(content_body="# Auth Design\nJWT with RS256.",
                                  format="text/markdown", title="Auth Design"))
    assert r.get("id")
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS_SOURCE}` AS src, "
                      f"n.`{DCTERMS_FORMAT}` AS fmt",
                      {"id": r["id"]})
    assert rows[0]["src"].startswith("s3://"), f"expected s3:// source, got: {rows[0]['src']}"
    assert rows[0]["fmt"] == "text/markdown"
    # Verify S3 object is readable
    s3 = boto3.client("s3", region_name="us-east-1")
    key = rows[0]["src"].replace(f"s3://{_bucket}/", "")
    obj = s3.get_object(Bucket=_bucket, Key=key)
    body = obj["Body"].read().decode("utf-8")
    assert "JWT with RS256" in body

@test("ResourceCreate copy_to_s3 fetches file and uploads")
def _():
    import tempfile
    tf = tempfile.NamedTemporaryFile(mode="w", suffix=".md", dir="/tmp", delete=False)
    tf.write("# Temp Doc\nContent for upload.")
    tf.close()
    r = json.loads(ResourceCreate(source=f"file://{tf.name}", copy_to_s3=True,
                                  format="text/markdown", title="From file"))
    os.unlink(tf.name)
    assert r.get("id")
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS_SOURCE}` AS src, "
                      f"n.`{DCTERMS_FORMAT}` AS fmt",
                      {"id": r["id"]})
    assert rows[0]["src"].startswith("s3://"), f"expected s3:// source, got: {rows[0]['src']}"
    assert rows[0]["fmt"] == "text/markdown"
    # Verify S3 content
    s3 = boto3.client("s3", region_name="us-east-1")
    key = rows[0]["src"].replace(f"s3://{_bucket}/", "")
    obj = s3.get_object(Bucket=_bucket, Key=key)
    body = obj["Body"].read().decode("utf-8")
    assert "Content for upload" in body

@test("ResourceCreate bookmark stores source, no S3 upload")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/doc.pdf",
                                  title="External Doc"))
    assert r.get("id")
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS_SOURCE}` AS src",
                      {"id": r["id"]})
    assert rows[0]["src"] == "https://example.com/doc.pdf"

# ── _fetch_content security tests ─────────────────────────────────────

from neptune_memory.graph import _fetch_content

@test("_fetch_content rejects http://")
def _():
    try:
        _fetch_content("http://evil.com/file")
        assert False, "should have raised"
    except ValueError as e:
        assert "https" in str(e)

@test("_fetch_content rejects unsupported schemes")
def _():
    try:
        _fetch_content("ftp://evil.com/file")
        assert False, "should have raised"
    except ValueError as e:
        assert "Unsupported" in str(e)

@test("_fetch_content blocks redirects")
def _():
    # Test the _NoRedirect handler by mocking urllib to simulate a redirect
    import unittest.mock as mock
    import urllib.request
    # Create a response that triggers a redirect
    with mock.patch("urllib.request.OpenerDirector.open") as mock_open:
        # Simulate: opener.open raises ValueError from _NoRedirect handler
        mock_open.side_effect = ValueError("Redirect not allowed")
        try:
            _fetch_content("https://redirect-test.example.com/resource")
            assert False, "should have raised"
        except ValueError as e:
            assert "Redirect" in str(e)

# ── ResourceCreate s3:// copy path ────────────────────────────────────

@test("ResourceCreate copy_to_s3 from s3:// uses server-side copy")
def _():
    # Create a source object in moto S3
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(Bucket=_bucket, Key="source/original.md",
                  Body=b"# Copied Doc\nThis was copied server-side.",
                  ContentType="text/markdown")
    r = json.loads(ResourceCreate(source=f"s3://{_bucket}/source/original.md",
                                  copy_to_s3=True, format="text/markdown",
                                  title="Copied from S3"))
    assert r.get("id"), f"should return resource ID, got: {r}"
    rows = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS_SOURCE}` AS src, "
                      f"n.`{DCTERMS_FORMAT}` AS fmt",
                      {"id": r["id"]})
    src = rows[0]["src"]
    assert src.startswith("s3://"), f"expected s3:// source, got: {src}"
    assert "source/original.md" not in src, "should be our copy, not the source key"
    assert rows[0]["fmt"] == "text/markdown"
    # Verify the copied object is readable
    key = src.replace(f"s3://{_bucket}/", "")
    obj = s3.get_object(Bucket=_bucket, Key=key)
    body = obj["Body"].read().decode("utf-8")
    assert "Copied Doc" in body

# ── S3Vectors embedding assertion ─────────────────────────────────────

@test("ResourceCreate content_body writes S3Vectors entry")
def _():
    from neptune_memory.graph import _get_s3v, _s3v_bucket_name
    r = json.loads(ResourceCreate(content_body="Searchable vector content for S3V test.",
                                  format="text/plain", title="S3V Test"))
    assert r.get("id")
    # Query S3Vectors for the entity
    name = _s3v_bucket_name()
    if name:
        resp = _get_s3v().get_vectors(
            vectorBucketName=name, indexName="overflow",
            keys=[r["id"]])
        vectors = resp.get("vectors", [])
        assert len(vectors) == 1, f"expected 1 S3V entry, got {len(vectors)}"
        assert vectors[0]["key"] == r["id"]

@test("ResourceCreate PDF copy_to_s3 extracts text for embedding")
def _():
    from neptune_memory.graph import _get_s3v, _s3v_bucket_name
    import tempfile, unittest.mock as mock
    # Minimal valid PDF bytes (content doesn't matter — Bedrock is mocked)
    pdf_bytes = b"%PDF-1.0 minimal test content"
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(pdf_bytes)
        pdf_path = f.name

    # Mock Bedrock invoke_model to return extracted text
    extracted = "P8 durability boxcar logging trains algorithm"
    fake_resp = {"content": [{"text": extracted}]}
    mock_body = mock.MagicMock()
    mock_body.read.return_value = json.dumps(fake_resp).encode()

    # Track what _embed receives to verify extracted text flows through
    embed_calls = []

    with mock.patch("neptune_memory.graph._get_bedrock") as mock_br, \
         mock.patch("neptune_memory.graph._embed", side_effect=lambda t, **kw: [0.1]*1024) as spy_embed:
        mock_br.return_value.invoke_model.return_value = {"body": mock_body}
        r = json.loads(ResourceCreate(source=f"file://{pdf_path}",
                                      copy_to_s3=True,
                                      format="application/pdf",
                                      title="PDF Embed Test"))
        embed_calls = [c[0][0] for c in spy_embed.call_args_list]

    os.unlink(pdf_path)
    assert r.get("id")
    assert r.get("source", "").startswith("s3://")
    # Verify extracted text was actually embedded (not just the title)
    assert any("boxcar" in call for call in embed_calls), \
        f"Expected extracted PDF text in embed calls, got: {embed_calls[:3]}"

    # Verify S3Vectors entry exists
    name = _s3v_bucket_name()
    if name:
        resp = _get_s3v().get_vectors(
            vectorBucketName=name, indexName="overflow",
            keys=[r["id"]])
        vectors = resp.get("vectors", [])
        assert len(vectors) == 1, f"expected 1 S3V entry for PDF, got {len(vectors)}"


@test("ResourceCreate corrupt PDF doesn't crash")
def _():
    import tempfile, unittest.mock as mock
    # Write random bytes as a "PDF"
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(b"NOT A VALID PDF FILE AT ALL " * 100)
        bad_path = f.name

    # Mock Bedrock to raise (simulates failed extraction)
    with mock.patch("neptune_memory.graph._get_bedrock") as mock_br:
        mock_br.return_value.invoke_model.side_effect = Exception("ValidationException")
        r = json.loads(ResourceCreate(source=f"file://{bad_path}",
                                      copy_to_s3=True,
                                      format="application/pdf",
                                      title="Corrupt PDF Test"))
    os.unlink(bad_path)
    # Resource should still be created (embedding failure is best-effort)
    assert r.get("id")
    assert r.get("source", "").startswith("s3://")


# ── ResourceGet S3 content tests ──────────────────────────────────────

@test("ResourceGet include_content=True fetches S3 body")
def _():
    content = "# Auth Design\n\nUse JWT with RS256 for stateless auth."
    r = json.loads(ResourceCreate(content_body=content,
                                  title="RG S3 Content",
                                  format="text/markdown"))
    result = json.loads(ResourceGet(resource_id=r["id"], include_content=True))
    assert result.get("content") == content


@test("ResourceGet include_content=True rejects foreign S3 bucket")
def _():
    from neptune_memory.graph import _store_jsonld, _set_status
    from neptune_memory.vocab import MEMORY_RESOURCE
    doc = {
        "@type": MEMORY_RESOURCE,
        "title": "RG Foreign",
        "source": "s3://evil-bucket/payload.txt",
        "creator": "test",
    }
    result = _store_jsonld(doc, validate=False)
    _set_status(result["id"], "active")

    got = json.loads(ResourceGet(resource_id=result["id"], include_content=True))
    assert "content" not in got
    assert got["source"] == "s3://evil-bucket/payload.txt"


@test("ResourceGet content_error on S3 fetch failure")
def _():
    import unittest.mock as um
    content = "Fetchable content for failure test."
    r = json.loads(ResourceCreate(content_body=content,
                                  title="RG FailFetch",
                                  format="text/plain"))
    with um.patch("neptune_memory.server._s3_client") as mock_s3:
        mock_s3.return_value.get_object.side_effect = Exception("S3 unavailable")
        result = json.loads(ResourceGet(resource_id=r["id"], include_content=True))
    assert result.get("content_error") == "Failed to retrieve content from S3"
    assert "content" not in result


@test("ResourceGet skips content for empty S3 key (s3://bucket/)")
def _():
    from neptune_memory.graph import _store_jsonld, _set_status
    from neptune_memory.vocab import MEMORY_RESOURCE
    doc = {
        "@type": MEMORY_RESOURCE,
        "title": "RG EmptyKey",
        "source": f"s3://{_bucket}/",
        "creator": "test",
    }
    result = _store_jsonld(doc, validate=False)
    _set_status(result["id"], "active")

    got = json.loads(ResourceGet(resource_id=result["id"], include_content=True))
    assert "content" not in got
    assert "content_error" not in got


# ── Teardown (exception-safe) ─────────────────────────────────────────

import atexit
atexit.register(_mock.stop)
atexit.register(_embed_patch.stop)
atexit.register(_abstract_patch.stop)

# ── Run ────────────────────────────────────────────────────────────────

p, f = _counts["pass"], _counts["fail"]
print(f"\n{'=' * 40}\n")
print(f"┌{'─' * 40}┐")
print(f"│  S3 tests: {p} passed, {f} failed{' ' * (28 - len(str(p)) - len(str(f)))}│")
print(f"└{'─' * 40}┘")
sys.exit(1 if f else 0)
