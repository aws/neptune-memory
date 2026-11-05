# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for normalize_daemon_results."""
import sys

import pytest

from neptune_memory.episode_index.client import normalize_daemon_results

EPISODE_IRI = "http://aws.amazon.com/neptune/memory/vocab#Episode"


def test_empty_list_returns_empty():
    assert normalize_daemon_results([]) == []


def test_adds_type_when_missing():
    results = [{"@id": "http://example.org/ep/1", "created": "2026-01-01"}]
    normalized = normalize_daemon_results(results)
    assert normalized[0]["@type"] == EPISODE_IRI


def test_id_preserved_unchanged():
    iri = "http://example.org/ep/42"
    results = [{"@id": iri, "created": "2026-01-01"}]
    normalized = normalize_daemon_results(results)
    assert normalized[0]["@id"] == iri


def test_score_preserved():
    results = [{"@id": "http://example.org/ep/1", "score": 0.95}]
    normalized = normalize_daemon_results(results)
    assert normalized[0]["score"] == 0.95


def test_existing_type_unchanged():
    results = [{"@id": "http://example.org/ep/1", "@type": EPISODE_IRI}]
    normalized = normalize_daemon_results(results)
    assert normalized[0]["@type"] == EPISODE_IRI


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
