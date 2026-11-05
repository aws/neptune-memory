#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for episode index daemon + GraphSearch.

Tests the full MCP tool path:
  - GraphSearch since/until UTC validation
  - GraphSearch with types=["Episode"] triggers dual-backend
  - daemon_index adapter correctly translates JSON-LD
  - episode_search since/until fallback (no daemon)
  - Full daemon index + search round-trip (real tantivy)

Requires: tantivy, starlette, httpx, uvicorn
  Install: pip install .[dev]
"""
import json, os, sys, tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

# Hard requirement — fail immediately if not installed
import tantivy  # noqa: F401
import httpx  # noqa: F401

# ── Test: GraphSearch since/until UTC validation ──────────────────────

@test("GraphSearch since without Z suffix returns error", preamble=False)
def _():
    result = json.loads(GraphSearch("test", since="2026-05-20T00:00:00+05:00"))  # noqa: F405
    assert "error" in result
    assert "UTC" in result["error"]

@test("GraphSearch until without Z suffix returns error", preamble=False)
def _():
    result = json.loads(GraphSearch("test", until="2026-05-20T00:00:00"))  # noqa: F405
    assert "error" in result
    assert "UTC" in result["error"]

@test("GraphSearch since with +00:00 offset returns error", preamble=False)
def _():
    # Even +00:00 (equivalent to Z) is rejected — must use Z suffix
    result = json.loads(GraphSearch("test", since="2026-05-20T00:00:00+00:00"))  # noqa: F405
    assert "error" in result
    assert "UTC" in result["error"]

# ── Test: adapter JSON-LD → flat ──────────────────────────────────────

@test("jsonld_to_index_doc maps all episode fields", preamble=False)
def _():
    from neptune_memory.episode_index.client import jsonld_to_index_doc
    doc = {
        "@type": "memory:Episode",
        "@id": "episode/E-00008004",
        "dcterms:created": "2026-05-23T21:00:00Z",
        "dcterms:description": "human input",
        "dcterms:abstract": "summary",
        "memory:session_id": "session/s-1900c4c6",
        "memory:scope_id": "scope/S-0000f011",
    }
    flat = jsonld_to_index_doc(doc)
    assert flat["episode_id"] == "episode/E-00008004"
    assert flat["created"] == "2026-05-23T21:00:00Z"
    assert flat["description"] == "human input"
    assert flat["abstract"] == "summary"
    assert flat["session_id"] == "session/s-1900c4c6"
    assert flat["scope_id"] == "scope/S-0000f011"

# ── Test: daemon_index auto-detects JSON-LD ───────────────────────────

@test("daemon_index auto-adapts JSON-LD input", preamble=False)
def _():
    from neptune_memory.episode_index.client import daemon_index
    from unittest.mock import patch, MagicMock
    with patch("neptune_memory.episode_index.client._UDSConnection") as mock:
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"ok": true}'
        mock.return_value.getresponse.return_value = mock_resp
        daemon_index({"@id": "episode/E-00008004", "dcterms:created": "2026-05-23T21:00:00Z"})
        _, kwargs = mock.return_value.request.call_args
        sent = json.loads(kwargs["body"])
        assert "episode_id" in sent
        assert "@id" not in sent

# ── Test: episode_search since/until ──────────────────────────────────

@test("episode_search since/until filters correctly", preamble=False)
def _():
    from neptune_memory.episodes import episode_search, _HOST
    with tempfile.TemporaryDirectory() as tmp:
        old_env = os.environ.copy()
        os.environ["NEPTUNE_MEMORY_EPISODE_DIR"] = tmp
        os.environ["NEPTUNE_GRAPH_ID"] = "test-graph"
        os.environ["USER"] = "testuser"
        os.environ.pop("NEPTUNE_MEMORY_USER_LOGIN", None)
        try:
            d1 = Path(tmp) / "test-graph" / "testuser" / _HOST / "2026-05-10"
            d2 = Path(tmp) / "test-graph" / "testuser" / _HOST / "2026-05-20"
            d1.mkdir(parents=True)
            d2.mkdir(parents=True)
            (d1 / "p_s1.jsonl").write_text(
                json.dumps({"dcterms:description": "old", "dcterms:created": "2026-05-10T08:00:00Z"}) + "\n")
            (d2 / "p_s1.jsonl").write_text(
                json.dumps({"dcterms:description": "new", "dcterms:created": "2026-05-20T08:00:00Z"}) + "\n")
            results, _ = episode_search(since="2026-05-15T00:00:00Z")
            assert len(results) == 1
            assert results[0]["description"] == "new"
        finally:
            os.environ.clear()
            os.environ.update(old_env)

# ── Test: socket config explicit ──────────────────────────────────────

@test("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK overrides socket path", preamble=False)
def _():
    from neptune_memory.episode_index.client import _sock_path
    old = os.environ.get("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK")
    try:
        os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = "/tmp/test-daemon.sock"
        assert _sock_path() == "/tmp/test-daemon.sock"
    finally:
        if old:
            os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = old
        else:
            os.environ.pop("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK", None)

# ── Test: full daemon integration (real tantivy) ──────────────────────

@test("daemon index + search round-trip (real tantivy)", preamble=False)
def _():
    from neptune_memory.episode_index.client import jsonld_to_index_doc

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_PATH"] = tmp
        try:
            # Force reimport
            for mod in list(sys.modules):
                if "neptune_memory.episode_index.daemon" in mod:
                    del sys.modules[mod]
            from neptune_memory.episode_index.daemon import create_app
            app = create_app()

            import asyncio
            async def _run():
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test"
                ) as client:
                    doc = jsonld_to_index_doc({
                        "@id": "episode/E-00008004",
                        "dcterms:created": "2026-05-23T21:00:00Z",
                        "dcterms:description": "auth patterns discussion",
                        "dcterms:abstract": "JWT vs sessions",
                        "memory:session_id": "session/s-1900c4c6",
                        "memory:scope_id": "scope/S-0000f011",
                    })
                    resp = await client.post("/index", json=doc)
                    assert resp.status_code == 200 and resp.json()["ok"]

                    resp = await client.get("/search", params={"q": "auth"})
                    results = resp.json()
                    assert len(results) == 1
                    assert results[0]["episode_id"] == "episode/E-00008004"
                    assert "auth" in results[0]["description"]

                    # Verify scope filter
                    resp = await client.get("/search", params={"scope_id": "scope/S-0000f011"})
                    assert len(resp.json()) == 1
                    resp = await client.get("/search", params={"scope_id": "scope/S-other"})
                    assert len(resp.json()) == 0

                    # Verify health
                    resp = await client.get("/health")
                    assert resp.json()["doc_count"] == 1

            asyncio.run(_run())
        finally:
            os.environ.pop("NEPTUNE_MEMORY_EPISODE_INDEX_PATH", None)
