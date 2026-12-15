# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for neptune_memory/steering.py.

Tests the pure logic (dedup, scoring, state mutation) without graph dependency.
Graph-dependent paths (embed, vector search, scope walk) are mocked at source.

match_steering receives a state dict by reference and mutates it.
The hook owns file I/O — steering.py is a pure function over the dict.
"""
import json
import os
from unittest.mock import patch, MagicMock

import pytest

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from neptune_memory.steering import (
    match_steering,
    STEERING_THRESHOLD,
    COOLDOWN_TURNS,
    KEYWORD_BOOST,
    MAX_BOOST,
)


def _mock_query_factory(tagged_ids, scoped_ids, vector_results):
    """Create a side_effect function for _query that handles the query pattern.

    Queries (in order):
    1. Tag lookup: returns [{id}, ...] for steering-tagged resources
    2. Scope filter: returns [{id}, ...] for resources in ancestor scopes
    3. Vector search: returns [{id, score, title, action}, ...]
    """
    calls = [0]
    def side_effect(cypher, params):
        calls[0] += 1
        if calls[0] == 1:  # tag lookup
            return [{"id": id_} for id_ in tagged_ids]
        elif calls[0] == 2:  # scope filter
            return [{"id": id_} for id_ in scoped_ids]
        else:  # vector search
            return vector_results
    return side_effect


def _run_steering(prompt, vector_results, tagged_ids=None,
                  scoped_ids=None, initial_state=None, scope_id="S-scope"):
    """Helper to run match_steering with mocked graph.

    Args:
        tagged_ids: set of id values for steering-tagged resources
        scoped_ids: set of id values for resources in scope (intersection target)
    """
    if initial_state is None:
        state = {"turn": 1, "last_fired": {}}
    else:
        state = json.loads(json.dumps(initial_state))

    if tagged_ids is None:
        # Default: all vector results with valid IDs are tagged
        tagged_ids = {r["id"] for r in vector_results if r.get("id")}

    if scoped_ids is None:
        # Default: all tagged resources are in scope
        scoped_ids = tagged_ids.copy()

    with patch("neptune_memory.graph._embed", return_value=[0.0] * 1024), \
         patch("neptune_memory.graph._query",
               side_effect=_mock_query_factory(tagged_ids, scoped_ids, vector_results)), \
         patch("neptune_memory.graph._resolve_scope_ancestors",
               return_value={"https://g/scope/S-scope"}):
        result = match_steering(prompt, scope_id, state, stats={})

    return result, state


# ── Turn-based dedup tests ────────────────────────────────────────────

class TestDedup:
    def test_never_fired_rule_is_eligible(self):
        """A rule never fired before should always pass dedup."""
        results = [{"id": "https://g/resource/R-abc123", "score": 1.0,
                    "title": "Test Rule", "action": "Do the thing."}]
        result, state = _run_steering("test prompt", results)
        assert result is not None
        parsed = json.loads(result)
        assert parsed["steering"][0]["rule"] == "R-abc123"

    def test_recently_fired_rule_is_suppressed(self):
        """A rule fired 1 turn ago (< COOLDOWN_TURNS=10) should be suppressed."""
        results = [{"id": "https://g/resource/R-abc123", "score": 1.0,
                    "title": "Test", "action": "Act."}]
        initial = {"turn": 10, "last_fired": {"R-abc123": 9}}
        result, _ = _run_steering("test", results, initial_state=initial)
        assert result is None

    def test_rule_eligible_after_cooldown(self):
        """A rule fired exactly COOLDOWN_TURNS ago should fire again."""
        results = [{"id": "https://g/resource/R-abc123", "score": 1.0,
                    "title": "Test", "action": "Act."}]
        initial = {"turn": 10, "last_fired": {"R-abc123": 10 - COOLDOWN_TURNS}}
        result, _ = _run_steering("test", results, initial_state=initial)
        assert result is not None

    def test_rule_suppressed_one_before_cooldown(self):
        """One turn short of cooldown — still suppressed."""
        results = [{"id": "https://g/resource/R-abc123", "score": 1.0,
                    "title": "Test", "action": "Act."}]
        initial = {"turn": 10, "last_fired": {"R-abc123": 1}}
        result, _ = _run_steering("test", results, initial_state=initial)
        assert result is None

    def test_eligible_boundary(self):
        """Exactly 10 turns since fire (== COOLDOWN=10) — eligible."""
        results = [{"id": "https://g/resource/R-abc123", "score": 1.0,
                    "title": "Test", "action": "Act."}]
        initial = {"turn": 10, "last_fired": {"R-abc123": 0}}
        result, _ = _run_steering("test", results, initial_state=initial)
        assert result is not None

    def test_eligible_well_past_cooldown(self):
        """Rule fired 15 turns ago (> COOLDOWN=10) — clearly eligible."""
        results = [{"id": "https://g/resource/R-abc123", "score": 1.0,
                    "title": "Test", "action": "Act."}]
        initial = {"turn": 20, "last_fired": {"R-abc123": 5}}
        result, _ = _run_steering("test", results, initial_state=initial)
        assert result is not None

    def test_state_not_mutated_on_no_match(self):
        """When no rules match, state is unchanged."""
        results = [{"id": "https://g/resource/R-abc123", "score": 1.0,
                    "title": "Test", "action": "Act."}]
        initial = {"turn": 10, "last_fired": {"R-abc123": 9}}
        _, state = _run_steering("test", results, initial_state=initial)
        assert state["last_fired"]["R-abc123"] == 9

    def test_match_steering_does_not_increment_turn(self):
        """match_steering reads turn from state but does NOT increment it."""
        state = {"turn": 5, "last_fired": {}}
        with patch("neptune_memory.graph._embed", return_value=[0.0] * 1024), \
             patch("neptune_memory.graph._query", return_value=[]), \
             patch("neptune_memory.graph._resolve_scope_ancestors",
                   return_value={"https://g/scope/S"}):
            match_steering("test prompt", "S-scope", state, stats={})
        assert state["turn"] == 5

    def test_all_eligible_rules_fire(self):
        """All eligible rules fire — no arbitrary count cap."""
        results = [
            {"id": f"https://g/resource/R-{i:03d}", "score": 0.5 + i * 0.1,
             "title": f"Rule {i}", "action": f"Action {i}"}
            for i in range(6)
        ]
        result, _ = _run_steering("test", results)
        parsed = json.loads(result)
        assert len(parsed["steering"]) == 6

    def test_fired_rule_recorded_in_state(self):
        """After firing, the rule's turn is recorded in state."""
        results = [{"id": "https://g/resource/R-new", "score": 0.8,
                    "title": "New Rule", "action": "Act."}]
        initial = {"turn": 10, "last_fired": {}}
        _, state = _run_steering("prompt", results, initial_state=initial)
        assert state["last_fired"]["R-new"] == 10

    def test_multiple_rules_recorded(self):
        """Multiple fired rules all get their turn recorded."""
        results = [
            {"id": "https://g/resource/R-a", "score": 0.5, "title": "A", "action": "A."},
            {"id": "https://g/resource/R-b", "score": 0.6, "title": "B", "action": "B."},
            {"id": "https://g/resource/R-c", "score": 0.7, "title": "C", "action": "C."},
        ]
        initial = {"turn": 15, "last_fired": {}}
        _, state = _run_steering("test", results, initial_state=initial)
        assert state["last_fired"]["R-a"] == 15
        assert state["last_fired"]["R-b"] == 15
        assert state["last_fired"]["R-c"] == 15


# ── Scoring / threshold tests ─────────────────────────────────────────

class TestScoring:
    def test_above_threshold_rejected(self):
        """Rules with L2 > STEERING_THRESHOLD filtered out."""
        results = [{"id": "https://g/resource/R-far", "score": STEERING_THRESHOLD + 0.1,
                    "title": "Far", "action": "Nope."}]
        result, _ = _run_steering("test", results)
        assert result is None

    def test_at_threshold_passes(self):
        """Rules at exactly STEERING_THRESHOLD pass (<=)."""
        results = [{"id": "https://g/resource/R-edge", "score": STEERING_THRESHOLD,
                    "title": "Edge", "action": "Yes."}]
        result, _ = _run_steering("test", results)
        assert result is not None

    def test_below_threshold_passes(self):
        """Rules well below threshold pass easily."""
        results = [{"id": "https://g/resource/R-close", "score": 0.5,
                    "title": "Close", "action": "Very relevant."}]
        result, _ = _run_steering("test", results)
        assert result is not None
        parsed = json.loads(result)
        assert parsed["steering"][0]["score"] <= 0.5

    def test_keyword_boost_capped(self):
        """Keyword boost capped at MAX_BOOST."""
        results = [{"id": "https://g/resource/R-many", "score": 1.0,
                    "title": "alpha beta gamma delta epsilon",
                    "action": "Multi."}]
        result, _ = _run_steering("alpha beta gamma delta epsilon all match", results)
        parsed = json.loads(result)
        assert parsed["steering"][0]["score"] == round(1.0 - MAX_BOOST, 3)

    def test_short_keywords_ignored(self):
        """Keywords < 4 chars don't boost."""
        results = [{"id": "https://g/resource/R-short", "score": 1.0,
                    "title": "PR foo bar",
                    "action": "No boost."}]
        result, _ = _run_steering("PR foo bar test", results)
        parsed = json.loads(result)
        assert parsed["steering"][0]["score"] == 1.0

    def test_boost_rescues_near_miss(self):
        """Boost BEFORE threshold: near-miss above threshold is rescued by keyword hits."""
        # Raw score 1.3 (above THRESHOLD=1.2), title has 3 words >=4 chars
        # Boost: min(3*0.1, 0.3) = 0.3, adjusted = 1.3-0.3 = 1.0 <= 1.2 → fires
        results = [{"id": "https://g/resource/R-near", "score": 1.3,
                    "title": "iterate ship deliver",
                    "action": "Rescued by keywords."}]
        result, _ = _run_steering("iterate to ship and deliver", results)
        assert result is not None
        parsed = json.loads(result)
        assert parsed["steering"][0]["score"] == round(1.3 - MAX_BOOST, 3)

    def test_rescue_window_boundary_fires(self):
        """Worst-case rescue: raw L2=THRESHOLD+MAX_BOOST with max keyword hits → exactly THRESHOLD."""
        # score=1.5, 3 hits*0.1=0.3 (=MAX_BOOST), adjusted=1.5-0.3=1.2=THRESHOLD → fires
        results = [{"id": "https://g/resource/R-boundary", "score": STEERING_THRESHOLD + MAX_BOOST,
                    "title": "alpha beta gamma",
                    "action": "Boundary case."}]
        result, _ = _run_steering("alpha beta gamma", results)
        assert result is not None
        parsed = json.loads(result)
        assert parsed["steering"][0]["score"] == STEERING_THRESHOLD

    def test_beyond_rescue_window_rejected(self):
        """Just past rescue window: raw L2=THRESHOLD+MAX_BOOST+0.01 stays above threshold."""
        # score=1.51, 3 hits*0.1=0.3 (=MAX_BOOST), adjusted=1.51-0.3=1.21 > 1.2 → rejected
        results = [{"id": "https://g/resource/R-beyond", "score": STEERING_THRESHOLD + MAX_BOOST + 0.01,
                    "title": "alpha beta gamma",
                    "action": "Too far."}]
        result, _ = _run_steering("alpha beta gamma", results)
        assert result is None

    def test_insufficient_boost_still_rejected(self):
        """Above threshold with insufficient keyword hits remains rejected."""
        # score=1.4, title has only 1 word >=4 chars → boost=0.1, adjusted=1.3 > 1.2 → rejected
        results = [{"id": "https://g/resource/R-partial", "score": 1.4,
                    "title": "alpha foo bar",
                    "action": "Partial keywords."}]
        result, _ = _run_steering("alpha something", results)
        assert result is None


# ── Edge cases ────────────────────────────────────────────────────────

class TestEdgeCases:
    def test_empty_prompt_returns_none(self):
        state = {"turn": 1, "last_fired": {}}
        assert match_steering("", "S-scope", state, stats={}) is None
        assert match_steering("   ", "S-scope", state, stats={}) is None

    def test_no_steering_rules_returns_none(self):
        """No steering-tagged resources → None, no embed call."""
        state = {"turn": 1, "last_fired": {}}
        with patch("neptune_memory.graph._embed") as mock_embed, \
             patch("neptune_memory.graph._query", return_value=[]), \
             patch("neptune_memory.graph._resolve_scope_ancestors",
                   return_value={"https://g/scope/S"}):
            result = match_steering("read the PR", "S-scope", state, stats={})
            assert result is None
            mock_embed.assert_not_called()

    def test_user_message_extraction(self):
        """Extracts user message from context structure."""
        prompt = (
            "--- CONTEXT ENTRY BEGIN ---\nSome context\n--- CONTEXT ENTRY END ---\n"
            "--- USER MESSAGE BEGIN ---\nread the PR\n--- USER MESSAGE END ---\n"
        )
        results = [{"id": "https://g/resource/R-cr", "score": 0.8,
                    "title": "Read PR", "action": "Use other-builder."}]
        result, _ = _run_steering(prompt, results)
        assert result is not None
        parsed = json.loads(result)
        assert parsed["steering"][0]["rule"] == "R-cr"

    def test_scope_id_none_returns_all_tagged(self):
        """With scope_id=None, returns all steering-tagged results (no scope filter)."""
        results = [{"id": "https://g/resource/R-global", "score": 0.9,
                    "title": "Global Rule", "action": "Do it."}]
        tagged_rows = [{"id": "https://g/resource/R-global", "nid": "nid-R-global"}]
        # scope_id=None — only 2 calls: tag lookup + vector search (no scope query)
        calls = [0]
        def side_effect(cypher, params):
            calls[0] += 1
            if calls[0] == 1:  # tag lookup
                return tagged_rows
            else:  # vector search
                return results
        state = {"turn": 1, "last_fired": {}}
        with patch("neptune_memory.graph._embed", return_value=[0.0] * 1024), \
             patch("neptune_memory.graph._query", side_effect=side_effect), \
             patch("neptune_memory.graph._resolve_scope_ancestors",
                   return_value=set()):
            result = match_steering("test", None, state, stats={})
        assert result is not None

    def test_none_id_in_results_skipped(self):
        """Vector results with None id are safely skipped."""
        results = [
            {"id": None, "score": 0.5, "title": "Ghost", "action": "Boo."},
            {"id": "https://g/resource/R-real", "score": 0.8,
             "title": "Real", "action": "Here."},
        ]
        result, _ = _run_steering("test", results)
        assert result is not None
        parsed = json.loads(result)
        assert len(parsed["steering"]) == 1
        assert parsed["steering"][0]["rule"] == "R-real"


# ── Scope isolation tests ─────────────────────────────────────────────

class TestScopeIsolation:
    """Test that only the INTERSECTION of tagged and scoped resources fires."""

    def test_only_intersection_fires(self):
        """Resources tagged 'steering' but NOT in scope are excluded."""
        tagged_ids = {"https://g/resource/R-in-both", "https://g/resource/R-tag-only"}
        scoped_ids = {"https://g/resource/R-in-both"}  # only R-in-both in scope

        vector_results = [
            {"id": "https://g/resource/R-in-both", "score": 0.8,
             "title": "In Both", "action": "Fire me."},
        ]
        result, _ = _run_steering("test prompt", vector_results,
                                  tagged_ids=tagged_ids, scoped_ids=scoped_ids)
        assert result is not None
        parsed = json.loads(result)
        assert parsed["steering"][0]["rule"] == "R-in-both"

    def test_no_intersection_returns_none(self):
        """If tagged set and scoped set are disjoint, nothing fires."""
        tagged_ids = {"https://g/resource/R-tag-only"}
        scoped_ids = {"https://g/resource/R-scope-only"}  # disjoint

        result, _ = _run_steering("test prompt", [],
                                  tagged_ids=tagged_ids, scoped_ids=scoped_ids)
        assert result is None

    def test_rule_in_parent_scope_fires(self):
        """A rule in an ancestor scope fires for a child-scope agent."""
        tagged_ids = {"https://g/resource/R-project-rule"}
        scoped_ids = {"https://g/resource/R-project-rule"}  # walk-up found it

        vector_results = [
            {"id": "https://g/resource/R-project-rule", "score": 0.9,
             "title": "Project Rule", "action": "Inherited guidance."},
        ]
        result, _ = _run_steering("test prompt", vector_results,
                                  tagged_ids=tagged_ids, scoped_ids=scoped_ids)
        assert result is not None
        parsed = json.loads(result)
        assert parsed["steering"][0]["rule"] == "R-project-rule"


# ── Hook integration tests (state lifecycle) ──────────────────────────

class TestHookStateLifecycle:
    """Test the single-owner state pattern: hook loads, sections mutate, hook saves."""

    def test_steering_mutates_shared_state(self):
        """match_steering mutates the state dict passed to it."""
        results = [{"id": "https://g/resource/R-test", "score": 0.9,
                    "title": "Test", "action": "Do."}]
        state = {"turn": 5, "last_fired": {}}
        tagged_ids = {"https://g/resource/R-test"}
        with patch("neptune_memory.graph._embed", return_value=[0.0] * 1024), \
             patch("neptune_memory.graph._query",
                   side_effect=_mock_query_factory(tagged_ids, tagged_ids, results)), \
             patch("neptune_memory.graph._resolve_scope_ancestors",
                   return_value={"https://g/scope/S"}):
            match_steering("test", "S-scope", state, stats={})
        assert state["last_fired"]["R-test"] == 5

    def test_constraint_dedup_sees_steering_mutations(self):
        """Simulates the hook flow: steering mutates state, then constraints see it."""
        results = [{"id": "https://g/resource/R-rule1", "score": 0.8,
                    "title": "Rule 1", "action": "Act 1."}]
        state = {"turn": 0, "last_fired": {}}
        state["turn"] = state.get("turn", 0) + 1  # hook increments

        tagged_ids = {"https://g/resource/R-rule1"}
        with patch("neptune_memory.graph._embed", return_value=[0.0] * 1024), \
             patch("neptune_memory.graph._query",
                   side_effect=_mock_query_factory(tagged_ids, tagged_ids, results)), \
             patch("neptune_memory.graph._resolve_scope_ancestors",
                   return_value={"https://g/scope/S"}):
            match_steering("test prompt", "S-scope", state, stats={})

        assert state["last_fired"]["R-rule1"] == 1
        state["constraints_turn"] = state["turn"]
        state["constraints_hash"] = "abc123"
        assert state["last_fired"]["R-rule1"] == 1
        assert state["constraints_turn"] == 1

    def test_no_clobbering_on_second_call(self):
        """Second call doesn't lose first call's mutations."""
        results1 = [{"id": "https://g/resource/R-a", "score": 0.8,
                     "title": "Rule A", "action": "A."}]
        results2 = [{"id": "https://g/resource/R-b", "score": 0.7,
                     "title": "Rule B", "action": "B."}]
        state = {"turn": 1, "last_fired": {}}

        tagged1 = {"https://g/resource/R-a"}
        tagged2 = {"https://g/resource/R-b"}

        with patch("neptune_memory.graph._embed", return_value=[0.0] * 1024), \
             patch("neptune_memory.graph._query",
                   side_effect=_mock_query_factory(tagged1, tagged1, results1)), \
             patch("neptune_memory.graph._resolve_scope_ancestors",
                   return_value={"https://g/scope/S"}):
            match_steering("prompt a", "S-scope", state, stats={})
        assert state["last_fired"]["R-a"] == 1

        state["turn"] = 11
        with patch("neptune_memory.graph._embed", return_value=[0.0] * 1024), \
             patch("neptune_memory.graph._query",
                   side_effect=_mock_query_factory(tagged2, tagged2, results2)), \
             patch("neptune_memory.graph._resolve_scope_ancestors",
                   return_value={"https://g/scope/S"}):
            match_steering("prompt b", "S-scope", state, stats={})
        assert state["last_fired"]["R-a"] == 1
        assert state["last_fired"]["R-b"] == 11


# ── Constants sanity ──────────────────────────────────────────────────

class TestConstants:
    def test_threshold_positive(self):
        assert STEERING_THRESHOLD > 0

    def test_cooldown_positive(self):
        assert COOLDOWN_TURNS > 0

    def test_keyword_boost_less_than_max(self):
        assert KEYWORD_BOOST <= MAX_BOOST

    def test_boosted_results_sorted_by_score(self):
        """Results are sorted by post-boost score, not raw vector order."""
        results = [
            {"id": "https://g/resource/R-worse-raw", "score": 1.0,
             "title": "alpha beta gamma delta",  # 4 hits → boost 0.3 → 0.7
             "action": "Better after boost."},
            {"id": "https://g/resource/R-better-raw", "score": 0.8,
             "title": "xyzzy",  # 0 hits → no boost → 0.8
             "action": "Worse after no boost."},
        ]
        result, _ = _run_steering("alpha beta gamma delta test", results)
        assert result is not None
        parsed = json.loads(result)
        # R-worse-raw got boosted to 0.7, should appear before R-better-raw at 0.8
        assert parsed["steering"][0]["rule"] == "R-worse-raw"
        assert parsed["steering"][0]["score"] == 0.7
        assert parsed["steering"][1]["rule"] == "R-better-raw"
        assert parsed["steering"][1]["score"] == 0.8

    def test_score_clamped_at_zero(self):
        """Boosted score never goes negative — clamped to 0.0."""
        results = [{"id": "https://g/resource/R-close", "score": 0.2,
                    "title": "alpha beta gamma delta",  # 4 hits → boost 0.3
                    "action": "Very close match."}]
        result, _ = _run_steering("alpha beta gamma delta here", results)
        assert result is not None
        parsed = json.loads(result)
        assert parsed["steering"][0]["score"] == 0.0  # max(0.0, 0.2-0.3)


# ── Deprecated steering rules are not selected ──────────────────────

class TestDeprecatedSteeringRules:
    """_get_steering_ids leaves out a Resource whose memory:status edge points
    at status-deprecated; no status edge counts as active."""

    DEPRECATED = "http://aws.amazon.com/neptune/memory/vocab#status-deprecated"

    def _ids(self):
        from neptune_memory.steering import _get_steering_ids
        from neptune_memory.vocab import (
            DCTERMS_SUBJECT, DCTERMS_IS_PART_OF, SKOS_CONCEPT, SKOS_PREF_LABEL)
        return _get_steering_ids, (DCTERMS_SUBJECT, DCTERMS_IS_PART_OF,
                                   SKOS_CONCEPT, SKOS_PREF_LABEL)

    def _fake_query(self):
        """Behaves like the graph for the tag query: a deprecated rule comes
        back unless the query excludes it."""
        def q(cypher, params):
            if "steering" in cypher and "RETURN n.id" in cypher:
                rows = [{"id": "R-active"}, {"id": "R-nostatus"}]
                if self.DEPRECATED not in cypher or "NOT (n)-[" not in cypher:
                    rows.append({"id": "R-deprecated"})
                return rows
            return [{"id": "R-active"}, {"id": "R-nostatus"},
                    {"id": "R-deprecated"}]  # scope query
        return q

    def test_deprecated_rule_excluded_in_scope(self):
        fn, consts = self._ids()
        out = fn("S-x", self._fake_query(), lambda s: {"S-x"}, *consts)
        assert out == {"R-active", "R-nostatus"}

    def test_deprecated_rule_excluded_without_scope(self):
        fn, consts = self._ids()
        out = fn(None, self._fake_query(), lambda s: {"S-x"}, *consts)
        assert out == {"R-active", "R-nostatus"}

    def test_deprecated_rule_not_injected_end_to_end(self):
        """The match path never offers a deprecated rule (vector top-K only
        sees the ids _get_steering_ids returns)."""
        seen = {}

        def q(cypher, params):
            if "RETURN n.id AS id" in cypher and "steering" in cypher:
                rows = [{"id": "R-active"}]
                if "NOT (n)-[" not in cypher:
                    rows.append({"id": "R-deprecated"})
                return rows
            if "RETURN DISTINCT n.id" in cypher:
                return [{"id": "R-active"}, {"id": "R-deprecated"}]
            seen["vf"] = cypher
            return []
        with patch("neptune_memory.graph._embed", return_value=[0.0] * 8), \
             patch("neptune_memory.graph._query", side_effect=q), \
             patch("neptune_memory.graph._resolve_scope_ancestors",
                   return_value={"S-x"}):
            from neptune_memory.steering import _steering_candidates
            _steering_candidates("anything", "S-x")
        assert "R-active" in seen["vf"]
        assert "R-deprecated" not in seen["vf"]
