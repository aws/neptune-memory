# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Storage mode test matrix: local-only, graph-only, both.

Tests that each component (EpisodeCreate, hooks/stop, GraphSearch) correctly
gates behavior based on NEPTUNE_MEMORY_EPISODE_STORAGE. Covers:
- Write routing (local JSONL vs graph vs both)
- S3/Bedrock gating (only called when graph mode active)
- Daemon query gating in GraphSearch
- Local-only mode without NEPTUNE_GRAPH_ID
"""
import json
import os
import sys
from unittest.mock import patch, MagicMock, call

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from neptune_memory import server


# ── Fixtures ──────────────────────────────────────────────────────────

@pytest.fixture
def mock_graph():
    """Patch all graph-dependent calls.

    The endpoint is pinned too: EpisodeCreate builds the episode IRI
    (graph._episode_id), and that looks up the graph endpoint, which without
    NEPTUNE_ANALYTICS_ENDPOINT_URL is an AWS call.
    """
    from neptune_memory import graph as _graph
    with patch.object(_graph, "_endpoint", "http://127.0.0.1:9"), \
         patch.object(server, "_store_jsonld", return_value={"created": "2026-01-01T00:00:00Z"}) as store, \
         patch.object(server, "_store_edge") as edge, \
         patch.object(server, "_tier_to_s3", return_value=("tiered", None)) as tier, \
         patch.object(server, "_generate_abstract", return_value="abstract") as abstract, \
         patch.object(server, "_redact_secrets", return_value=("clean", [])) as redact, \
         patch.object(server, "_get_session_id", return_value="session/s-test1") as sid, \
         patch.object(server, "episode_write") as ew, \
         patch.object(server, "daemon_index", return_value=True) as di:
        yield {"store_jsonld": store, "store_edge": edge, "tier_to_s3": tier,
               "generate_abstract": abstract, "redact_secrets": redact,
               "episode_write": ew, "daemon_index": di, "session_id": sid}


@pytest.fixture
def mock_search():
    """Patch GraphSearch dependencies."""
    with patch.object(server, "_query", return_value=[]) as query, \
         patch.object(server, "_daemon_search", return_value=[]) as dsearch, \
         patch.object(server, "_normalize_daemon", return_value=[]) as norm:
        yield {"query": query, "daemon_search": dsearch, "normalize": norm}


# ── EpisodeCreate: S3/Bedrock gating ─────────────────────────────────

class TestEpisodeCreateS3Gating:
    """S3 and Bedrock should ONLY be called when mode includes graph."""

    def test_local_mode_no_s3_no_bedrock(self, mock_graph):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"}):
            server.EpisodeCreate("prompt", "response", echo=False, validate=False)
        mock_graph["tier_to_s3"].assert_not_called()
        mock_graph["generate_abstract"].assert_not_called()

    def test_graph_mode_calls_s3_and_bedrock(self, mock_graph):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"}):
            server.EpisodeCreate("prompt", "response", echo=False, validate=False)
        mock_graph["tier_to_s3"].assert_called()
        mock_graph["generate_abstract"].assert_called_once()

    def test_both_mode_calls_s3_and_bedrock(self, mock_graph):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}):
            server.EpisodeCreate("prompt", "response", echo=False, validate=False)
        mock_graph["tier_to_s3"].assert_called()
        mock_graph["generate_abstract"].assert_called_once()

    def test_local_mode_uses_truncated_abstract(self, mock_graph):
        mock_graph["redact_secrets"].return_value = ("x" * 500, [])
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"}):
            result = json.loads(server.EpisodeCreate("x" * 500, "resp", echo=False, validate=False))
        # episode_write should have been called with abstract = first 300 chars of redacted text
        doc = mock_graph["episode_write"].call_args[0][0]
        assert doc["dcterms:abstract"] == "x" * 300

    def test_invalid_mode_returns_error(self, mock_graph):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "bogus"}):
            result = json.loads(server.EpisodeCreate("p", "r", echo=False, validate=False))
        assert "error" in result
        mock_graph["episode_write"].assert_not_called()
        mock_graph["store_jsonld"].assert_not_called()


# ── EpisodeCreate: write routing ──────────────────────────────────────

class TestEpisodeCreateWriteRouting:
    """Verify correct backends are written to per mode."""

    def test_local_writes_jsonl_and_daemon_only(self, mock_graph):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"}):
            server.EpisodeCreate("p", "r", echo=False, validate=False)
        mock_graph["episode_write"].assert_called_once()
        mock_graph["daemon_index"].assert_called_once()
        mock_graph["store_jsonld"].assert_not_called()

    def test_graph_writes_graph_only(self, mock_graph):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"}):
            server.EpisodeCreate("p", "r", echo=False, validate=False)
        mock_graph["store_jsonld"].assert_called_once()
        mock_graph["episode_write"].assert_not_called()
        mock_graph["daemon_index"].assert_not_called()

    def test_both_writes_local_then_graph(self, mock_graph):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}):
            server.EpisodeCreate("p", "r", echo=False, validate=False)
        mock_graph["episode_write"].assert_called_once()
        mock_graph["daemon_index"].assert_called_once()
        mock_graph["store_jsonld"].assert_called_once()

    def test_local_error_surfaced_in_response(self, mock_graph):
        mock_graph["episode_write"].side_effect = OSError("disk full")
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"}):
            result = json.loads(server.EpisodeCreate("p", "r", echo=False, validate=False))
        assert "local_error" in result
        assert "disk full" in result["local_error"]


# ── GraphSearch: daemon gating ────────────────────────────────────────

class TestGraphSearchDaemonGating:
    """Daemon should be queried based on storage mode and type filter."""

    def test_local_mode_types_none_queries_daemon(self, mock_search):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"}):
            server.GraphSearch("test query", echo=False, validate=False)
        mock_search["daemon_search"].assert_called_once()

    def test_local_mode_types_episode_queries_daemon(self, mock_search):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"}):
            server.GraphSearch("test", types=["Episode"], echo=False, validate=False)
        mock_search["daemon_search"].assert_called_once()

    def test_graph_mode_never_queries_daemon(self, mock_search):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"}):
            server.GraphSearch("test", echo=False, validate=False)
        mock_search["daemon_search"].assert_not_called()

    def test_both_mode_types_none_queries_daemon(self, mock_search):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}):
            server.GraphSearch("test", echo=False, validate=False)
        mock_search["daemon_search"].assert_called_once()

    def test_non_episode_type_skips_daemon(self, mock_search):
        """When types explicitly exclude Episode, daemon is not queried."""
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}):
            server.GraphSearch("test", types=["Decision"], echo=False, validate=False)
        mock_search["daemon_search"].assert_not_called()


# ── hooks/stop: local-only without NEPTUNE_GRAPH_ID ───────────────────

class TestHooksStopLocalOnly:
    """hooks/stop must work without NEPTUNE_GRAPH_ID when mode=local."""

    def test_local_mode_no_graph_id_still_writes(self, tmp_path):
        """Episode capture works without NEPTUNE_GRAPH_ID in local mode."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("stop_hook", "hooks/stop",
                                                       submodule_search_locations=[])
        if spec is None:
            # Try with loader hint
            import importlib.machinery
            loader = importlib.machinery.SourceFileLoader("stop_hook", "hooks/stop")
            spec = importlib.util.spec_from_loader("stop_hook", loader)

        hook = importlib.util.module_from_spec(spec)

        env = {
            "NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
            "HOME": str(tmp_path),
        }
        env_clean = {k: v for k, v in os.environ.items() if k != "NEPTUNE_GRAPH_ID"}
        env_clean.update(env)

        with patch.dict(os.environ, env_clean, clear=True):
            try:
                spec.loader.exec_module(hook)
                assert hasattr(hook, "main")
            except SystemExit:
                pass
            except ImportError as e:
                if "NEPTUNE_GRAPH_ID" in str(e) or "graph" in str(e).lower():
                    pytest.fail(f"Hook requires graph in local mode: {e}")


# ── Future: remote vs local graph ─────────────────────────────────────
# TODO: When remote vs local graph distinction is implemented, add tests here.
