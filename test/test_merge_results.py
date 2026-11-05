# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for _merge_results RRF function."""
import pytest
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from neptune_memory.server import _merge_results


def test_dedup_same_id_merges_with_bm25_score():
    """Same episode in both → 1 merged result with bm25_score from daemon."""
    graph = [{'id': 'E-001', 'created': '2026-01-01T00:00:00Z', 'summary': 'rich'}]
    daemon = [{'@id': 'E-001', 'created': '2026-01-01T00:00:00Z', 'score': 0.85}]
    result = _merge_results(graph, daemon, 10)
    assert len(result['results']) == 1
    assert result['results'][0]['id'] == 'E-001'
    assert result['results'][0]['summary'] == 'rich'
    assert result['results'][0]['bm25_score'] == 0.85
    assert result['results'][0]['found_in'] == ['graph', 'local']
    assert result['sources']['overlap'] == 1


def test_graph_only_episode_preserved():
    """Episode only in graph is preserved with all metadata."""
    graph = [{'id': 'E-002', 'created': '2026-01-02T00:00:00Z', 'provenance': 'test'}]
    daemon = []
    result = _merge_results(graph, daemon, 10)
    assert len(result['results']) == 1
    assert result['results'][0]['provenance'] == 'test'
    assert result['results'][0]['found_in'] == ['graph']


def test_daemon_only_episode_included():
    """Episode only in daemon (local-only) is included."""
    graph = []
    daemon = [{'@id': 'E-003', 'created': '2026-01-03T00:00:00Z', 'score': 0.9}]
    result = _merge_results(graph, daemon, 10)
    assert len(result['results']) == 1
    assert result['results'][0]['@id'] == 'E-003'
    assert result['results'][0]['found_in'] == ['local']


def test_rrf_ranks_overlap_higher():
    """Doc found in both backends ranks higher than doc in only one."""
    graph = [{'id': 'E-graph-only', 'created': '2026-01-01T00:00:00Z'},
             {'id': 'E-both', 'created': '2026-01-02T00:00:00Z'}]
    daemon = [{'@id': 'E-both', 'created': '2026-01-02T00:00:00Z', 'score': 5.0}]
    result = _merge_results(graph, daemon, 10)
    # E-both appears in both → higher RRF score
    assert result['results'][0]['id'] == 'E-both'


def test_limit_respected_has_more_true():
    """Limit is respected and has_more=True when results exceed limit."""
    graph = [
        {'id': f'E-{i}', 'created': f'2026-01-{i+1:02d}T00:00:00Z'}
        for i in range(5)
    ]
    result = _merge_results(graph, [], 3)
    assert len(result['results']) == 3
    assert result['count'] == 3
    assert result['has_more'] is True


def test_limit_not_exceeded_has_more_false():
    """has_more=False when results fit within limit."""
    graph = [{'id': 'E-1', 'created': '2026-01-01T00:00:00Z'}]
    result = _merge_results(graph, [], 10)
    assert result['has_more'] is False
    assert result['count'] == 1


def test_empty_inputs_return_empty():
    """Empty inputs return empty results."""
    result = _merge_results([], [], 10)
    assert result['results'] == []
    assert result['count'] == 0
    assert result['has_more'] is False
    assert result['method'] == 'hybrid'


def test_response_includes_source_metadata():
    """Response includes method and sources metadata."""
    graph = [{'id': 'E-1'}, {'id': 'E-2'}]
    daemon = [{'@id': 'E-2', 'score': 1.0}, {'@id': 'E-3', 'score': 0.5}]
    result = _merge_results(graph, daemon, 10)
    assert result['method'] == 'hybrid'
    assert result['sources']['graph'] == 2
    assert result['sources']['local'] == 2
    assert result['sources']['overlap'] == 1


# ── max_text_length parameter ─────────────────────────────────────────────

def test_max_text_length_default_no_truncation():
    """Default (no max_text_length) returns full text."""
    daemon = [{'@id': 'E-1', 'description': 'x' * 4000, 'score': 1.0}]
    result = _merge_results([], daemon, 10)
    assert len(result['results'][0]['description']) == 4000


def test_max_text_length_custom_value():
    """Custom max_text_length=500 truncates at 500."""
    daemon = [{'@id': 'E-1', 'description': 'x' * 4000, 'score': 1.0}]
    result = _merge_results([], daemon, 10, max_text_length=500)
    assert len(result['results'][0]['description']) == 500


def test_max_text_length_zero_no_truncation():
    """max_text_length=0 means no truncation — full text returned."""
    daemon = [{'@id': 'E-1', 'description': 'x' * 4000, 'score': 1.0}]
    result = _merge_results([], daemon, 10, max_text_length=0)
    assert len(result['results'][0]['description']) == 4000


def test_max_text_length_does_not_pad_short_text():
    """Short text is not padded or altered when max_text_length is large."""
    daemon = [{'@id': 'E-1', 'description': 'short', 'score': 1.0}]
    result = _merge_results([], daemon, 10, max_text_length=4000)
    assert result['results'][0]['description'] == 'short'


def test_max_text_length_applies_to_all_text_fields():
    """max_text_length applies to description, abstract, agent_response, text, summary."""
    daemon = [{'@id': 'E-1', 'description': 'a' * 1000, 'abstract': 'b' * 1000,
               'agent_response': 'c' * 1000, 'text': 'd' * 1000,
               'summary': 'e' * 1000, 'score': 1.0}]
    result = _merge_results([], daemon, 10, max_text_length=300)
    hit = result['results'][0]
    for field in ('description', 'abstract', 'agent_response', 'text', 'summary'):
        assert len(hit[field]) == 300, f"{field} not truncated to 300"


def test_max_text_length_one_char():
    """Edge case: max_text_length=1 truncates to single char."""
    daemon = [{'@id': 'E-1', 'description': 'Hello world', 'score': 1.0}]
    result = _merge_results([], daemon, 10, max_text_length=1)
    assert result['results'][0]['description'] == 'H'


def test_max_text_length_exact_boundary():
    """Text exactly at max_text_length is not truncated."""
    daemon = [{'@id': 'E-1', 'description': 'x' * 200, 'score': 1.0}]
    result = _merge_results([], daemon, 10, max_text_length=200)
    assert len(result['results'][0]['description']) == 200


def test_max_text_length_non_string_fields_untouched():
    """Non-string fields (score, created, etc.) are never truncated."""
    daemon = [{'@id': 'E-1', 'description': 'x' * 500, 'score': 1.0,
               'created': '2026-01-01T00:00:00Z'}]
    result = _merge_results([], daemon, 10, max_text_length=100)
    assert result['results'][0]['score'] == 1.0
    assert result['results'][0]['created'] == '2026-01-01T00:00:00Z'