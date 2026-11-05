# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for EpisodeCreate NEPTUNE_MEMORY_EPISODE_STORAGE mode gating."""
import os
from unittest.mock import patch, MagicMock

import pytest

from neptune_memory import graph, server

pytestmark = pytest.mark.usefixtures("home_of_its_own")  # EpisodeCreate writes under HOME


@pytest.fixture(autouse=True)
def _fake_graph_endpoint(monkeypatch):
    """F9: never resolve the live graph endpoint (needs AWS); IRIs only need a base."""
    from neptune_memory import graph as _g
    monkeypatch.setattr(_g, "_endpoint", "https://g-test.example.invalid")


@pytest.fixture
def _mock_infra():
    """Patch graph and local storage calls. The graph endpoint too: the
    episode id and the reply's @base are built from it, and without it the
    first lookup needs NEPTUNE_GRAPH_ID."""
    with patch.object(graph, "_endpoint", "https://g-test.example"), \
         patch.object(server, "_store_jsonld", return_value={"created": "2026-01-01T00:00:00Z"}) as store, \
         patch.object(server, "_store_edge") as edge, \
         patch.object(server, "episode_write") as ew, \
         patch.object(server, "daemon_index", return_value=True) as di, \
         patch.object(server, "_tier_to_s3", return_value=("text", None)), \
         patch.object(server, "_redact_secrets", return_value=("text", [])), \
         patch.object(server, "_generate_abstract", return_value="summary"), \
         patch.object(server, "_get_session_id", return_value="sess:1"):
        yield {"store_jsonld": store, "store_edge": edge,
               "episode_write": ew, "daemon_index": di}


class TestStorageMode:
    def test_mode_local_skips_graph(self, _mock_infra):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"}):
            result = server.EpisodeCreate("hi", "hello", echo=False, validate=False)
        _mock_infra["store_jsonld"].assert_not_called()
        _mock_infra["store_edge"].assert_not_called()
        _mock_infra["episode_write"].assert_called_once()
        _mock_infra["daemon_index"].assert_called_once()

    def test_mode_graph_skips_local(self, _mock_infra):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph"}):
            server.EpisodeCreate("hi", "hello", echo=False, validate=False)
        _mock_infra["store_jsonld"].assert_called_once()
        _mock_infra["store_edge"].assert_called()
        _mock_infra["episode_write"].assert_not_called()
        _mock_infra["daemon_index"].assert_not_called()

    def test_mode_both_does_all(self, _mock_infra):
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}):
            server.EpisodeCreate("hi", "hello", echo=False, validate=False)
        _mock_infra["store_jsonld"].assert_called_once()
        _mock_infra["store_edge"].assert_called()
        _mock_infra["episode_write"].assert_called_once()
        _mock_infra["daemon_index"].assert_called_once()

    def test_default_is_local(self, _mock_infra):
        """default MUST be 'local' — no graph write."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NEPTUNE_MEMORY_EPISODE_STORAGE", None)
            server.EpisodeCreate("hi", "hello", echo=False, validate=False)
        _mock_infra["store_jsonld"].assert_not_called()
        _mock_infra["episode_write"].assert_called_once()
        _mock_infra["daemon_index"].assert_called_once()
