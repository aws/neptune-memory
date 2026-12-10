# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for dual-backend routing in GraphSearch.

When types includes Episode, GraphSearch should also query the daemon backend,
normalize results, and merge them with graph results.
"""
import json
import os
import sys
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from neptune_memory.vocab import MEMORY_EPISODE


@pytest.fixture(autouse=True)
def _fake_graph_endpoint(monkeypatch):
    """F9: never resolve the live graph endpoint (needs AWS); IRIs only need a base."""
    from neptune_memory import graph as _g
    monkeypatch.setattr(_g, "_endpoint", "https://g-test.example.invalid")


# We patch at the server module level since that's where the imports land
_DAEMON_SEARCH = "neptune_memory.server._daemon_search"
_NORMALIZE = "neptune_memory.server._normalize_daemon"
# Patch graph infra to avoid needing a live Neptune instance
_EMBED = "neptune_memory.server._embed"
_QUERY = "neptune_memory.server._query_read"
_QUERY_WRITE = "neptune_memory.server._query_write"
_JSONLD = "neptune_memory.server._jsonld"


def _fake_embed(text, *, purpose="document"):
    return [0.0] * 1024


def _fake_jsonld(data, echo=False, extra_context=None):
    return json.dumps(data)


@pytest.fixture(autouse=True)
def mock_graph_infra():
    """Mock graph infra, and pin the storage mode.

    Routing is gated on EPISODE_STORAGE: with "graph" exported, the daemon is
    never called and the assert-absence tests pass vacuously. Tests needing
    another mode override with patch.dict.
    """
    with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both"}), \
         patch(_EMBED, side_effect=_fake_embed), \
         patch(_QUERY, return_value=[]), \
         patch(_QUERY_WRITE, return_value=[]), \
         patch(_JSONLD, side_effect=_fake_jsonld):
        yield


class TestDualBackendRouting:
    """GraphSearch dual-backend routing tests."""

    def test_episode_type_calls_daemon_search(self):
        """When types=['Episode'], daemon_search is called."""
        with patch(_DAEMON_SEARCH, return_value=[]) as mock_ds, \
             patch(_NORMALIZE, return_value=[]):
            from neptune_memory.server import GraphSearch
            GraphSearch("test query", types=["Episode"])
            mock_ds.assert_called_once()

    def test_daemon_results_are_normalized(self):
        """Daemon results pass through normalize_daemon_results before merge."""
        raw_daemon = [{"@id": "E-d1", "created": "2026-01-01T00:00:00Z"}]
        normalized = [{"@id": "E-d1", "created": "2026-01-01T00:00:00Z", "@type": MEMORY_EPISODE}]
        with patch(_DAEMON_SEARCH, return_value=raw_daemon), \
             patch(_NORMALIZE, return_value=normalized) as mock_norm:
            from neptune_memory.server import GraphSearch
            GraphSearch("test query", types=["Episode"])
            mock_norm.assert_called_once_with(raw_daemon)

    def test_daemon_down_graceful_degradation(self):
        """If daemon_search returns [] (daemon down), only graph results returned."""
        with patch(_DAEMON_SEARCH, return_value=[]) as mock_ds, \
             patch(_NORMALIZE, return_value=[]):
            from neptune_memory.server import GraphSearch
            result = json.loads(GraphSearch("test query", types=["Episode"]))
            mock_ds.assert_called_once()
            # Should not error — graceful degradation
            assert "error" not in result

    def test_no_episode_type_skips_daemon(self):
        """When types does NOT include Episode, daemon_search is NOT called."""
        with patch(_DAEMON_SEARCH, return_value=[]) as mock_ds, \
             patch(_NORMALIZE, return_value=[]):
            from neptune_memory.server import GraphSearch
            GraphSearch("test query", types=["Issue"])
            mock_ds.assert_not_called()

    def test_daemon_params_passed_correctly(self):
        """since, until, scope_id, limit are forwarded to daemon_search."""
        from unittest.mock import ANY
        with patch(_DAEMON_SEARCH, return_value=[]) as mock_ds, \
             patch(_NORMALIZE, return_value=[]):
            from neptune_memory.server import GraphSearch
            GraphSearch("test query", types=["Episode"],
                        since="2026-01-01T00:00:00Z",
                        until="2026-02-01T00:00:00Z",
                        scope_id="S-abc123",
                        limit=50)
            # scope_id is now the WALK-EXPANDED set (a list), not a single id:
            # the daemon's own pushdown has to honour scope_walk, because the
            # post-filter in _merge_daemon can only remove hits, never recover
            # ones the daemon never returned.
            args, kwargs = mock_ds.call_args
            assert args[0] == "test query"
            assert kwargs["since"] == "2026-01-01T00:00:00Z"
            assert kwargs["until"] == "2026-02-01T00:00:00Z"
            assert isinstance(kwargs["scope_id"], list), kwargs["scope_id"]
            assert any("S-abc123" in s for s in kwargs["scope_id"]), kwargs["scope_id"]
            assert kwargs["limit"] == 50

    def test_episode_iri_also_triggers_daemon(self):
        """Full Episode IRI in types also triggers daemon_search."""
        with patch(_DAEMON_SEARCH, return_value=[]) as mock_ds, \
             patch(_NORMALIZE, return_value=[]):
            from neptune_memory.server import GraphSearch
            GraphSearch("test query", types=[MEMORY_EPISODE])
            mock_ds.assert_called_once()

    def test_merged_results_returned(self):
        """Daemon results are merged into the final output."""
        daemon_raw = [{"@id": "E-daemon1", "created": "2026-01-05T00:00:00Z", "score": 0.9}]
        daemon_norm = [{"@id": "E-daemon1", "created": "2026-01-05T00:00:00Z",
                        "score": 0.9, "@type": MEMORY_EPISODE}]
        with patch(_DAEMON_SEARCH, return_value=daemon_raw), \
             patch(_NORMALIZE, return_value=daemon_norm):
            from neptune_memory.server import GraphSearch
            result = json.loads(GraphSearch("test query", types=["Episode"]))
            # The daemon result should appear in merged output
            ids = [r.get("id") or r.get("@id") for r in result.get("results", [])]
            assert "E-daemon1" in ids

    def test_tag_filter_applies_even_in_local_storage_mode(self):
        """The scope and tag gates need different treatment under
        EPISODE_STORAGE=local. Scope must be skipped (the graph-derived set is
        empty by construction), but tags must NOT be: a tag is a dcterms:subject
        edge from a graph node, so a local-only episode cannot carry one and
        cannot satisfy tags=[...]. Skipping the check returned untagged episodes
        for a tag-filtered query — defect #4 relocated to the local backend.
        """
        import os
        from unittest.mock import patch as _patch
        daemon_hit = {"@id": "episode/E-0000800d", "created": "2026-01-01T00:00:00Z",
                      "score": 3.0, "description": "untagged episode"}
        with _patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"}), \
             patch(_DAEMON_SEARCH, return_value=[daemon_hit]), \
             patch(_NORMALIZE, return_value=[daemon_hit]):
            from neptune_memory.server import GraphSearch
            out = json.loads(GraphSearch("anything", types=["Episode"], tags=["nope"]))
        ids = [r.get("@id") or r.get("id") for r in out.get("results", [])]
        assert "episode/E-0000800d" not in ids, (
            "a tag-filtered query returned an episode that cannot be tagged")

    def test_empty_graph_scope_set_does_not_zero_the_lexical_arm(self):
        """scope_ids is a SET (not None) whenever scope_id was
        supplied, and it comes back empty when no graph node carries the
        dcterms:isPartOf edge yet — episodes written while the mode was "local",
        or lag between the daemon write and the graph edge. Re-checking daemon
        hits against an empty graph-derived set discarded every lexical hit, which
        is the silent-drop failure this change exists to remove. The daemon
        already applied the walk-expanded scope, so empty must be trusted.
        """
        from unittest.mock import patch as _patch
        hit = {"@id": "episode/E-0000800e", "created": "2026-01-01T00:00:00Z",
               "score": 4.0, "description": "in scope per the daemon"}
        # _query returns [] for the scope-membership lookup -> scope_ids == set()
        with patch(_DAEMON_SEARCH, return_value=[hit]), \
             patch(_NORMALIZE, return_value=[hit]):
            from neptune_memory.server import GraphSearch
            out = json.loads(GraphSearch("anything", types=["Episode"],
                                         scope_id="S-nographedge"))
        ids = [r.get("@id") or r.get("id") for r in out.get("results", [])]
        assert "episode/E-0000800e" in ids, (
            "an empty graph-derived scope set silently discarded the lexical arm")

    def test_per_node_graph_lag_does_not_drop_a_daemon_hit(self):
        """The previous gate only guarded the FULLY-empty scope set. With a
        NON-empty scope_ids that simply does not yet contain this hit — write lag, or
        an episode written while the mode was "local" before switching to "both" —
        the hit was still discarded, even though the daemon had already applied the
        walk-expanded scope pushdown. Same silent drop, narrowed to the per-node
        case. Scope is now owned by the daemon and never re-checked here.

        The graph query is stubbed to report a DIFFERENT episode as the scope
        member, which is what makes scope_ids non-empty while excluding this hit —
        without that, the empty-set guard short-circuits and the test proves nothing.
        """
        lagging = {"@id": "episode/E-0000800a", "created": "2026-01-01T00:00:00Z",
                   "score": 5.0,
                   "description": "in scope per the daemon, absent from the graph"}
        other = "https://g-x.us-east-1.neptune-graph.amazonaws.com/episode/E-0000f00c"

        def _scope_membership_only(cypher, *a, **k):
            # Only the scope-membership lookup returns rows; every other query
            # (vector topK, keyword fallback) must stay empty, because those
            # paths read r["id"] and would KeyError on a nid row.
            return [{"nid": other}] if "AS nid" in cypher else []

        with patch(_QUERY, side_effect=_scope_membership_only), \
             patch(_DAEMON_SEARCH, return_value=[lagging]), \
             patch(_NORMALIZE, return_value=[lagging]):
            from neptune_memory.server import GraphSearch
            out = json.loads(GraphSearch("anything", types=["Episode"],
                                         scope_id="S-haslag01"))
        ids = [r.get("@id") or r.get("id") for r in out.get("results", [])]
        assert lagging["@id"] in ids, (
            "a daemon hit was dropped because its graph edge lagged; the daemon "
            "already applied the scope pushdown")

    def test_tags_are_still_enforced_on_daemon_hits(self):
        """Removing the scope re-check must NOT also remove tag enforcement —
        the daemon cannot see tags, so the server has to apply them."""
        untagged = {"@id": "episode/E-0000800d", "created": "2026-01-01T00:00:00Z",
                    "score": 4.0, "description": "untagged"}
        with patch(_DAEMON_SEARCH, return_value=[untagged]), \
             patch(_NORMALIZE, return_value=[untagged]):
            from neptune_memory.server import GraphSearch
            out = json.loads(GraphSearch("anything", types=["Episode"], tags=["nope"]))
        ids = [r.get("@id") or r.get("id") for r in out.get("results", [])]
        assert "episode/E-0000800d" not in ids, "tag filter stopped being applied"


class TestDaemonReachability:
    """The daemon must be consulted on every path that can return episodes.

    No types filter on purpose: with types=["Episode"] an earlier branch already
    calls _merge_daemon, so asserting there proves nothing.
    """

    def test_short_query_still_reaches_the_lexical_arm(self):
        """"s3" left `words` empty and returned "Query too short" before the
        daemon ran, though BM25 indexes short tokens fine."""
        hit = {"@id": "episode/E-00008009", "created": "2026-01-01T00:00:00Z",
               "score": 5.0, "description": "s3 tiering notes"}
        with patch(_DAEMON_SEARCH, return_value=[hit]) as mock_ds, \
             patch(_NORMALIZE, return_value=[hit]):
            from neptune_memory.server import GraphSearch
            out = json.loads(GraphSearch("s3"))
        mock_ds.assert_called_once()
        ids = [r.get("@id") or r.get("id") for r in out.get("results", [])]
        assert "episode/E-00008009" in ids, out
        assert "error" not in out, out

    def test_empty_query_with_scope_still_reaches_the_lexical_arm(self):
        """query="" + scope_id is the documented "everything in a scope" call, and
        it reached the "Query too short" return without asking the daemon."""
        hit = {"@id": "episode/E-0000800b", "created": "2026-01-01T00:00:00Z",
               "score": 5.0, "description": "scoped episode"}
        with patch(_DAEMON_SEARCH, return_value=[hit]) as mock_ds, \
             patch(_NORMALIZE, return_value=[hit]):
            from neptune_memory.server import GraphSearch
            out = json.loads(GraphSearch("", scope_id="S-00008008"))
        mock_ds.assert_called_once()
        ids = [r.get("@id") or r.get("id") for r in out.get("results", [])]
        assert "episode/E-0000800b" in ids, out

    def test_short_query_with_no_lexical_hits_still_errors(self):
        """The fix must not turn "nothing to return" into an empty success."""
        with patch(_DAEMON_SEARCH, return_value=[]), \
             patch(_NORMALIZE, return_value=[]):
            from neptune_memory.server import GraphSearch
            out = json.loads(GraphSearch("s3"))
        assert out.get("error") == "Query too short", out


class TestFilterPushdownAndOwnership:
    """Positive controls: an assert-absence test is also satisfied by a filter
    that drops everything, so each needs a paired must-survive case."""

    def test_walk_expanded_scopes_are_all_pushed_down(self):
        """The pushdown must receive the whole ancestor set — nothing downstream
        can recover a hit the daemon never returned. The pre-existing param test
        only used scope_walk="exact", where the set is a singleton."""
        child = "https://g-x.us-east-1.neptune-graph.amazonaws.com/scope/S-00008008"
        parent = "https://g-x.us-east-1.neptune-graph.amazonaws.com/scope/S-00008004"

        with patch("neptune_memory.server._resolve_walk_scopes",
                   return_value={child, parent}), \
             patch(_DAEMON_SEARCH, return_value=[]) as mock_ds, \
             patch(_NORMALIZE, return_value=[]):
            from neptune_memory.server import GraphSearch
            GraphSearch("deeper query", types=["Episode"],
                        scope_id="S-00008008", scope_walk="up")

        pushed = mock_ds.call_args.kwargs["scope_id"]
        assert set(pushed) == {"scope/S-00008008", "scope/S-00008004"}, pushed

    def test_walk_scopes_resolved_once_per_search(self):
        """Resolving separately per arm doubles the graph round-trips, and the two
        results can disagree — filtering the arms on different scope sets."""
        scopes = {"https://g-x.us-east-1.neptune-graph.amazonaws.com/scope/S-00008008"}
        with patch("neptune_memory.server._resolve_walk_scopes",
                   return_value=scopes) as mock_walk, \
             patch(_DAEMON_SEARCH, return_value=[]), \
             patch(_NORMALIZE, return_value=[]):
            from neptune_memory.server import GraphSearch
            GraphSearch("some query", types=["Episode"],
                        scope_id="S-00008008", scope_walk="both")
        assert mock_walk.call_count == 1, (
            f"walk resolved {mock_walk.call_count}x; expected once")

    def test_a_tagged_daemon_hit_survives_the_tag_filter(self):
        """tag_ids holds full IRIs and hits hold short paths; a filter that skips
        normalizing either side silently discards every hit."""
        full = "https://g-x.us-east-1.neptune-graph.amazonaws.com/episode/E-0000800c"
        hit = {"@id": "episode/E-0000800c", "created": "2026-01-01T00:00:00Z",
               "score": 6.0, "description": "a tagged episode"}

        def _tag_membership_only(cypher, *a, **k):
            # Only the tag lookup returns rows; the vector/keyword arms read
            # r["id"] and would KeyError on a nid row.
            return [{"nid": full}] if "AS nid" in cypher else []

        with patch(_QUERY, side_effect=_tag_membership_only), \
             patch(_DAEMON_SEARCH, return_value=[hit]), \
             patch(_NORMALIZE, return_value=[hit]):
            from neptune_memory.server import GraphSearch
            out = json.loads(GraphSearch("tagged", types=["Episode"], tags=["kept"]))
        ids = [r.get("@id") or r.get("id") for r in out.get("results", [])]
        assert "episode/E-0000800c" in ids, (
            f"a correctly-tagged lexical hit was dropped: {out}")


    # index_ms timing tests moved to test_151_telemetry_decorator.py (T-GS-004,
    # T-GS-005) as integration tests against a real Neptune container + daemon.
    # Mock-only timing tests were theater — they passed even if the fix was
    # reverted.
