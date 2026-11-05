# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for episode index: write → index → search → verify.

These tests exercise the full path that agents use:
  stop hook writes JSONL doc → daemon_index(doc) → daemon indexes → daemon_search → results

Uses a test-isolated daemon instance:
  - Fresh tantivy index in tmpdir
  - UDS socket in tmpdir (NEPTUNE_MEMORY_EPISODE_INDEX_SOCK)
  - Never touches the real running daemon

Requires: tantivy, starlette, httpx (pip install .[dev])
"""
import json
import os
import sys
import tempfile
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_NEEDS_TANTIVY = pytest.mark.skipif(
    not bool(__import__("importlib").util.find_spec("tantivy")),
    reason="tantivy not installed (pip install .)",
)


# ── Fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def anyio_backend():
    """Pin anyio tests to asyncio. The daemon runs under uvicorn/asyncio, and
    the package build environment parametrizes anyio tests over trio as well,
    which is not a dependency."""
    return "asyncio"


@pytest.fixture
def daemon_env(tmp_path):
    """Set up isolated daemon environment: index path + socket path."""
    idx_dir = tmp_path / "index"
    idx_dir.mkdir()
    sock_path = str(tmp_path / "test-daemon.sock")

    old_env = {
        "NEPTUNE_MEMORY_EPISODE_INDEX_PATH": os.environ.get("NEPTUNE_MEMORY_EPISODE_INDEX_PATH"),
        "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": os.environ.get("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"),
    }
    os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_PATH"] = str(idx_dir)
    os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = sock_path

    yield {"index_path": str(idx_dir), "sock_path": sock_path, "tmp": tmp_path}

    for k, v in old_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture
def daemon_app(daemon_env):
    """Create a fresh daemon ASGI app with empty index in tmpdir."""
    # Force reimport to pick up new index path
    for mod in list(sys.modules):
        if "neptune_memory.episode_index" in mod:
            del sys.modules[mod]
    from neptune_memory.episode_index.daemon import create_app
    return create_app()


@pytest.fixture
def client(daemon_app):
    """HTTPX async client talking directly to ASGI app (no socket)."""
    import httpx
    transport = httpx.ASGITransport(app=daemon_app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.fixture
def daemon_server(daemon_env, daemon_app):
    """Start a real UDS server in a background thread for client integration tests."""
    import uvicorn

    sock_path = daemon_env["sock_path"]
    config = uvicorn.Config(daemon_app, uds=sock_path, log_level="error")
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Wait for socket to appear
    for _ in range(50):
        if os.path.exists(sock_path):
            break
        time.sleep(0.05)
    else:
        pytest.fail("Daemon did not start within 2.5s")

    yield daemon_env
    server.should_exit = True
    thread.join(timeout=2)


# ── The exact doc shape that the stop hook produces ──────────────────

SAMPLE_JSONLD_DOC = {
    "@type": "memory:Episode",
    "@id": "episode/E-00008004",
    "dcterms:created": "2026-05-23T21:00:00Z",
    "dcterms:description": "User asked about authentication patterns for the API gateway",
    "dcterms:abstract": "Discussed JWT vs session tokens for API auth",
    "memory:agentResponse": "JWT is preferred for stateless APIs because it avoids server-side session storage",
    "memory:session_id": "session/s-1900c4c6",
    "memory:scope_id": "scope/S-0000f011",
}


# ── Test: adapter produces correct flat format ───────────────────────

class TestAdapter:
    """Test jsonld_to_index_doc adapter (no tantivy needed)."""

    def test_all_fields_mapped(self):
        from neptune_memory.episode_index.client import jsonld_to_index_doc
        result = jsonld_to_index_doc(SAMPLE_JSONLD_DOC)
        assert result["episode_id"] == "episode/E-00008004"
        assert result["created"] == "2026-05-23T21:00:00Z"
        assert result["description"] == "User asked about authentication patterns for the API gateway"
        assert result["abstract"] == "Discussed JWT vs session tokens for API auth"
        assert result["agent_response"] == "JWT is preferred for stateless APIs because it avoids server-side session storage"
        assert result["session_id"] == "session/s-1900c4c6"
        assert result["scope_id"] == "scope/S-0000f011"

    def test_missing_optional_fields_default_empty(self):
        from neptune_memory.episode_index.client import jsonld_to_index_doc
        minimal = {"@id": "episode/E-00000000", "dcterms:created": "2026-01-01T00:00:00Z"}
        result = jsonld_to_index_doc(minimal)
        assert result["episode_id"] == "episode/E-00000000"
        assert result["scope_id"] == ""
        assert result["session_id"] == ""
        assert result["cwd"] == ""

    def test_daemon_index_auto_adapts_jsonld(self, daemon_env):
        """daemon_index() detects JSON-LD and adapts before sending."""
        from neptune_memory.episode_index.client import daemon_index
        from unittest.mock import patch, MagicMock
        with patch("neptune_memory.episode_index.client._UDSConnection") as mock_conn:
            mock_resp = MagicMock()
            mock_resp.read.return_value = b'{"ok": true}'
            mock_conn.return_value.getresponse.return_value = mock_resp
            daemon_index(SAMPLE_JSONLD_DOC)
            call_args = mock_conn.return_value.request.call_args
            sent_body = json.loads(call_args[1]["body"] if "body" in (call_args[1] or {}) else call_args[0][2])
            assert "episode_id" in sent_body
            assert "@id" not in sent_body


# ── Test: full integration via ASGI (no socket) ──────────────────────

@_NEEDS_TANTIVY
class TestDaemonASGI:
    """Index and search via ASGI test client (exercises daemon logic)."""

    @pytest.mark.anyio
    async def test_index_jsonld_then_search_returns_all_fields(self, client):
        from neptune_memory.episode_index.client import jsonld_to_index_doc
        index_doc = jsonld_to_index_doc(SAMPLE_JSONLD_DOC)
        resp = await client.post("/index", json=index_doc)
        assert resp.status_code == 200 and resp.json()["ok"]

        resp = await client.get("/search", params={"q": "authentication"})
        results = resp.json()
        assert len(results) >= 1
        hit = results[0]
        assert hit["episode_id"] == "episode/E-00008004"
        assert "authentication" in hit["description"]
        assert "JWT" in hit["abstract"]
        assert hit["score"] > 0

    @pytest.mark.anyio
    async def test_punctuation_only_query_keeps_filters_alive(self, client):
        """A punctuation-only query must degrade to filter-only rather than 400ing
        away a valid scope filter. Previously `q=":::"` returned 400 and discarded
        scope_id/session_id/cwd/since/until, so a scope-filtered search whose text
        happened to be all metacharacters returned nothing despite matching docs.
        """
        doc = {"episode_id": "episode/E-00008013", "created": "2026-06-01T10:00:00Z",
               "description": "alpha beta gamma", "abstract": "", "agent_response": "",
               "scope_id": "scope/S-punct01"}
        assert (await client.post("/index", json=doc)).status_code == 200

        # Filter present → degrade to filter-only and still return the doc.
        r = await client.get("/search", params={"q": ":::", "scope_id": "scope/S-punct01"})
        assert r.status_code == 200, r.text
        assert len(r.json()) == 1, r.json()

        # Nothing left to match → an honest 400 rather than returning everything.
        r = await client.get("/search", params={"q": ":::"})
        assert r.status_code == 400, r.text

    @pytest.mark.anyio
    @pytest.mark.parametrize("extra", [
        {"scope_id": "scope/S-punct02"},
        {"session_id": "s-punct02"},
        {"cwd": "punct-cwd"},
        {"since": "2026-01-01T00:00:00Z"},
        {"until": "2027-01-01T00:00:00Z"},
    ])
    async def test_filter_only_degradation_covers_every_filter(self, client, extra):
        """The guard was only tested through scope_id, so dropping any of the other
        four terms was a surviving mutation."""
        doc = {"episode_id": "episode/E-00008014", "created": "2026-06-01T10:00:00Z",
               "description": "delta epsilon", "abstract": "", "agent_response": "",
               "scope_id": "scope/S-punct02", "session_id": "s-punct02",
               "cwd": "punct-cwd"}
        assert (await client.post("/index", json=doc)).status_code == 200
        r = await client.get("/search", params={"q": ":::", **extra})
        assert r.status_code == 200, r.text
        assert len(r.json()) == 1, r.json()

    @pytest.mark.anyio
    async def test_backticked_query_does_not_lose_the_filters(self, client):
        """A backtick raises Syntax Error and was not stripped, so it hit the
        re-parse branch, which 400'd and discarded the filters. Agent prompts
        quote code inline constantly, so this was live traffic. Fixed on both
        sides: the backtick is stripped, and the re-parse now degrades."""
        doc = {"episode_id": "episode/E-00008015", "created": "2026-06-01T10:00:00Z",
               "description": "merge results helper", "abstract": "", "agent_response": "",
               "scope_id": "scope/S-punct03"}
        assert (await client.post("/index", json=doc)).status_code == 200
        r = await client.get("/search", params={"q": "`_merge_results` helper",
                                               "scope_id": "scope/S-punct03"})
        assert r.status_code == 200, r.text
        assert len(r.json()) == 1, r.json()

    @pytest.mark.anyio
    async def test_unparseable_after_sanitize_still_keeps_filters(self, client, monkeypatch):
        """White-box: force the re-parse to fail, so the branch stays covered even
        after a future addition to _QUERY_METACHARS makes today's inputs parse."""
        import neptune_memory.episode_index.daemon as d
        doc = {"episode_id": "episode/E-00008016", "created": "2026-06-01T10:00:00Z",
               "description": "zeta eta", "abstract": "", "agent_response": "",
               "scope_id": "scope/S-punct04"}
        assert (await client.post("/index", json=doc)).status_code == 200

        monkeypatch.setattr(d, "_sanitize_query", lambda q: "still(bad")

        r = await client.get("/search", params={"q": "anything:", "scope_id": "scope/S-punct04"})
        assert r.status_code == 200, r.text
        assert len(r.json()) == 1, r.json()

        # And with no filters at all, an honest 400 rather than everything.
        r = await client.get("/search", params={"q": "anything:"})
        assert r.status_code == 400, r.text

    @pytest.mark.anyio
    async def test_walk_expanded_scopes_are_ored(self, client):
        """Repeated scope_id params must match ANY of the walk-expanded scopes.
        The server-side post-filter can only remove hits, so a scope_walk of
        up/down/both has to be pushed down here or ancestor/descendant episodes
        are never returned at all.
        """
        doc = {"episode_id": "episode/E-00008014", "created": "2026-06-01T10:00:00Z",
               "description": "alpha beta gamma", "abstract": "", "agent_response": "",
               "scope_id": "scope/S-child"}
        assert (await client.post("/index", json=doc)).status_code == 200

        # The parent alone must not match the child's episode...
        r = await client.get("/search", params=[("q", "alpha"), ("scope_id", "scope/S-parent")])
        assert r.status_code == 200 and r.json() == [], r.text

        # ...but the walk-expanded set (parent OR child) must.
        r = await client.get("/search", params=[("q", "alpha"),
                                               ("scope_id", "scope/S-parent"),
                                               ("scope_id", "scope/S-child")])
        assert r.status_code == 200, r.text
        assert len(r.json()) == 1, r.json()

    @pytest.mark.anyio
    async def test_metacharacter_query_reaches_results(self, client):
        """The parse_query retry — the actual production fix for the 58.8%
        HTTP-500 rate — had no route-level test; _sanitize_query was only
        exercised in isolation.

        Asserting status 200 alone is NOT enough: a sanitizer that stripped the
        searchable terms would return an empty result set with status 200 and
        still pass, so the doc itself must be found. Split into queries that
        share a term with the indexed doc (must return it) and one that does not
        (must merely not error).
        """
        doc = {"episode_id": "episode/E-00008015", "created": "2026-06-01T10:00:00Z",
               "description": "connection refused talking to the daemon",
               "abstract": "", "agent_response": ""}
        assert (await client.post("/index", json=doc)).status_code == 200

        # Every one of these carries a term present in the doc, so the doc must
        # come back — that is what proves the terms survived sanitization.
        for q in ["error: connection refused", "fix:daemon",
                  "</user> refused", "a AND(refused)"]:
            r = await client.get("/search", params={"q": q})
            assert r.status_code == 200, f"{q!r} -> {r.status_code} {r.text}"
            assert any(h["episode_id"] == "episode/E-00008015" for h in r.json()), \
                f"{q!r} parsed but matched nothing: {r.json()}"

        # A metacharacter query sharing no term must still succeed, just empty —
        # the apostrophe must not resurrect the old 500.
        r = await client.get("/search", params={"q": "what's the plan"})
        assert r.status_code == 200, r.text

    @pytest.mark.anyio
    async def test_agent_response_is_searchable(self, client):
        """agent_response must be indexed and searchable via BM25."""
        doc = {
            "episode_id": "episode/E-0000801a",
            "created": "2026-06-01T10:00:00Z",
            "description": "User asked about database indexing",
            "abstract": "Discussion of B-tree vs LSM",
            "agent_response": "The recommended approach is to use a write-ahead log with compaction",
        }
        resp = await client.post("/index", json=doc)
        assert resp.status_code == 200 and resp.json()["ok"]

        # Search by term only in agent_response
        resp = await client.get("/search", params={"q": "compaction"})
        results = resp.json()
        assert len(results) == 1
        assert results[0]["episode_id"] == "episode/E-0000801a"
        assert "compaction" in results[0]["agent_response"]

    @pytest.mark.anyio
    async def test_scope_id_filter(self, client):
        from neptune_memory.episode_index.client import jsonld_to_index_doc
        await client.post("/index", json=jsonld_to_index_doc(SAMPLE_JSONLD_DOC))
        await client.post("/index", json=jsonld_to_index_doc({
            **SAMPLE_JSONLD_DOC, "@id": "episode/E-00008017",
            "memory:scope_id": "scope/S-00000000",
        }))
        resp = await client.get("/search", params={"scope_id": "scope/S-0000f011"})
        assert len(resp.json()) == 1

    @pytest.mark.anyio
    async def test_date_range_filter(self, client):
        from neptune_memory.episode_index.client import jsonld_to_index_doc
        await client.post("/index", json=jsonld_to_index_doc({
            **SAMPLE_JSONLD_DOC, "@id": "episode/E-00000001",
            "dcterms:created": "2026-05-01T10:00:00Z",
        }))
        await client.post("/index", json=jsonld_to_index_doc({
            **SAMPLE_JSONLD_DOC, "@id": "episode/E-00000002",
            "dcterms:created": "2026-05-20T10:00:00Z",
        }))
        resp = await client.get("/search", params={"since": "2026-05-15T00:00:00Z"})
        ids = [r["episode_id"] for r in resp.json()]
        assert "episode/E-00000002" in ids
        assert "episode/E-00000001" not in ids

    @pytest.mark.anyio
    async def test_idempotent_reindex(self, client):
        from neptune_memory.episode_index.client import jsonld_to_index_doc
        doc = jsonld_to_index_doc(SAMPLE_JSONLD_DOC)
        await client.post("/index", json=doc)
        await client.post("/index", json=doc)
        resp = await client.get("/search", params={"q": "authentication"})
        assert len(resp.json()) == 1

    @pytest.mark.anyio
    async def test_session_id_filter(self, client):
        from neptune_memory.episode_index.client import jsonld_to_index_doc
        await client.post("/index", json=jsonld_to_index_doc(SAMPLE_JSONLD_DOC))
        resp = await client.get("/search", params={"session_id": "session/s-1900c4c6"})
        assert len(resp.json()) == 1
        resp = await client.get("/search", params={"session_id": "session/s-nonexist"})
        assert len(resp.json()) == 0

    @pytest.mark.anyio
    async def test_health(self, client):
        resp = await client.get("/health")
        data = resp.json()
        assert data["status"] == "ok"
        assert data["doc_count"] == 0
        from neptune_memory.episode_index.client import jsonld_to_index_doc
        await client.post("/index", json=jsonld_to_index_doc(SAMPLE_JSONLD_DOC))
        resp = await client.get("/health")
        assert resp.json()["doc_count"] == 1


# ── Test: validation (400 errors, no tantivy needed) ─────────────────

@_NEEDS_TANTIVY
class TestValidation:
    @pytest.mark.anyio
    async def test_missing_episode_id(self, client):
        resp = await client.post("/index", json={"created": "2026-05-23T21:00:00Z"})
        assert resp.status_code == 400

    @pytest.mark.anyio
    async def test_invalid_episode_id_pattern(self, client):
        resp = await client.post("/index", json={
            "episode_id": "bad", "created": "2026-05-23T21:00:00Z"})
        assert resp.status_code == 400

    @pytest.mark.anyio
    async def test_missing_created(self, client):
        resp = await client.post("/index", json={"episode_id": "episode/E-00008004"})
        assert resp.status_code == 400

    @pytest.mark.anyio
    async def test_description_too_long_is_truncated(self, client):
        resp = await client.post("/index", json={
            "episode_id": "episode/E-00008004",
            "created": "2026-05-23T21:00:00Z",
            "description": "x" * 10001,
        })
        assert resp.status_code == 200 and resp.json()["ok"]


# ── Test: client → real daemon via UDS socket ────────────────────────

@_NEEDS_TANTIVY
class TestClientViaDaemon:
    """Full end-to-end: client.daemon_index() → UDS → daemon → client.daemon_search()."""

    def test_index_and_search_via_socket(self, daemon_server):
        """The real integration test: client talks to daemon over UDS."""
        from neptune_memory.episode_index.client import daemon_index, daemon_search

        # Index via client (auto-adapts JSON-LD)
        ok = daemon_index(SAMPLE_JSONLD_DOC)
        assert ok is True, "daemon_index should return True"

        # Search via client
        results = daemon_search(query="authentication")
        assert len(results) >= 1
        assert results[0]["episode_id"] == "episode/E-00008004"

    def test_search_returns_empty_when_no_match(self, daemon_server):
        from neptune_memory.episode_index.client import daemon_search
        results = daemon_search(query="nonexistent_xyz_term")
        assert results == []

    def test_scope_filter_via_socket(self, daemon_server):
        from neptune_memory.episode_index.client import daemon_index, daemon_search
        daemon_index(SAMPLE_JSONLD_DOC)
        daemon_index({**SAMPLE_JSONLD_DOC, "@id": "episode/E-00008019",
                      "memory:scope_id": "scope/S-other000"})
        results = daemon_search(scope_id="scope/S-0000f011")
        assert all(r["episode_id"] != "episode/E-00008019" for r in results)


# ── Test: bootstrap from JSONL ───────────────────────────────────────

@_NEEDS_TANTIVY
class TestBootstrap:
    def test_bootstrap_indexes_jsonl(self, tmp_path):
        import gzip
        from neptune_memory.episode_index.schema import build_schema
        from neptune_memory.episode_index.daemon import _bootstrap, _open_index

        ep_dir = tmp_path / "episodes" / "g" / "u" / "h" / "2026-05-20"
        ep_dir.mkdir(parents=True)
        doc = {"@id": "episode/E-00008011", "dcterms:created": "2026-05-20T10:00:00Z",
               "dcterms:description": "bootstrap test", "dcterms:abstract": "test"}
        (ep_dir / "p_s1.jsonl").write_text(json.dumps(doc) + "\n")
        doc2 = {**doc, "@id": "episode/E-00008000"}
        with gzip.open(ep_dir / "p_s2.jsonl.gz", "wt") as f:
            f.write(json.dumps(doc2) + "\n")

        idx_path = tmp_path / "index"
        index = _open_index(build_schema(), str(idx_path))
        writer = index.writer(heap_size=15_000_000)
        _bootstrap(index, writer, threading.Lock(), str(tmp_path / "episodes"))

        import tantivy
        assert index.searcher().num_docs == 2

    def test_bootstrap_idempotent(self, tmp_path):
        from neptune_memory.episode_index.schema import build_schema
        from neptune_memory.episode_index.daemon import _bootstrap, _open_index

        ep_dir = tmp_path / "episodes" / "g" / "u" / "h" / "2026-05-20"
        ep_dir.mkdir(parents=True)
        doc = {"@id": "episode/E-00008011", "dcterms:created": "2026-05-20T10:00:00Z",
               "dcterms:description": "test", "dcterms:abstract": "test"}
        (ep_dir / "p_s1.jsonl").write_text(json.dumps(doc) + "\n")

        index = _open_index(build_schema(), str(tmp_path / "index"))
        writer = index.writer(heap_size=15_000_000)
        _bootstrap(index, writer, threading.Lock(), str(tmp_path / "episodes"))
        _bootstrap(index, writer, threading.Lock(), str(tmp_path / "episodes"))
        assert index.searcher().num_docs == 1


# ── Test: schema round-trip ──────────────────────────────────────────

@_NEEDS_TANTIVY
class TestSchemaRoundTrip:
    def test_all_fields_stored_and_retrievable(self, tmp_path):
        import tantivy
        from datetime import datetime, timezone
        from neptune_memory.episode_index.schema import build_schema

        schema = build_schema()
        idx_path = tmp_path / "idx"
        idx_path.mkdir()
        idx = tantivy.Index(schema, path=str(idx_path))
        w = idx.writer()
        doc = tantivy.Document(
            episode_id="episode/E-00008011", scope_id="scope/S-0000f011",
            session_id="session/s-12345678", cwd_slug="NeptuneMemory",
            description="test description", abstract="test abstract",
            description_hit=b"test description", abstract_hit=b"test abstract",
        )
        doc.add_date("created", datetime(2026, 5, 23, 21, 0, 0, tzinfo=timezone.utc))
        w.add_document(doc)
        w.commit()
        idx.reload()

        d = idx.searcher().doc(idx.searcher().search(tantivy.Query.all_query(), limit=1).hits[0][1])
        assert d["episode_id"] == ["episode/E-00008011"]
        assert d["scope_id"] == ["scope/S-0000f011"]
        assert d["session_id"] == ["session/s-12345678"]
        assert d["cwd_slug"] == ["NeptuneMemory"]
        # Text is indexed, not stored; the stored hit copy is bytes.
        assert d["description"] == []
        assert d["description_hit"] == [b"test description"]
        assert d["abstract_hit"] == [b"test abstract"]
        assert d["created"][0].year == 2026


# ── Test: explicit socket configuration ──────────────────────────────

class TestSocketConfiguration:
    def test_explicit_env_var_takes_priority(self, daemon_env):
        from neptune_memory.episode_index.client import _sock_path
        os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = "/tmp/custom.sock"
        assert _sock_path() == "/tmp/custom.sock"

    def test_uses_daemon_env_fixture_path(self, daemon_env):
        from neptune_memory.episode_index.client import _sock_path
        assert _sock_path() == daemon_env["sock_path"]
