#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for bin/stitch-episode-chain.py — local + graph stitching.

Unit tests:  stitch_local against synthetic JSONL in /tmp (no graph needed).
Integration: stitch_graph against the local Neptune container.

Usage:
  # Unit tests only (no Neptune needed):
  python3 -m pytest test/test_stitch_episode_chain.py -k local -v

  # Integration tests (requires local Neptune container; TestStitchGraph
  # fails, never skips, without one):
  NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:PORT \
    python3 test/test_stitch_episode_chain.py
"""
import gzip
import json
import os
import sys
import tempfile

import pytest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

# bin/stitch-episode-chain.py has hyphens — use importlib
import importlib.util
_spec = importlib.util.spec_from_file_location(
    "stitch_episode_chain",
    os.path.join(PROJECT, "bin", "stitch-episode-chain.py"))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
stitch_local = _mod.stitch_local
stitch_graph = _mod.stitch_graph


# ── Helpers ────────────────────────────────────────────────────────────

def _write_jsonl(dirpath, filename, docs, gz=False):
    """Write a list of dicts as JSONL to dirpath/filename."""
    os.makedirs(dirpath, exist_ok=True)
    ext = ".jsonl.gz" if gz else ".jsonl"
    filepath = os.path.join(dirpath, filename + ext)
    opener = gzip.open if gz else open
    with opener(filepath, "wt") as f:
        for doc in docs:
            f.write(json.dumps(doc, ensure_ascii=False) + "\n")
    return filepath


def _read_jsonl(filepath):
    """Read a JSONL file back as list of dicts."""
    opener = gzip.open if filepath.endswith(".gz") else open
    docs = []
    with opener(filepath, "rt") as f:
        for line in f:
            line = line.strip()
            if line:
                docs.append(json.loads(line))
    return docs


def _episode_doc(eid, created, session_id="s-test"):
    """Create a minimal episode JSONL doc."""
    return {
        "@type": "http://aws.amazon.com/neptune/memory/vocab#Episode",
        "@id": f"episode/{eid}",
        "dcterms:created": created,
        "memory:session_id": session_id,
        "dcterms:description": f"Test episode {eid}",
        "dcterms:abstract": f"Test {eid}",
    }


# ── stitch_local unit tests ───────────────────────────────────────────

class TestStitchLocalBasics:
    """Test stitch_local with synthetic JSONL in /tmp."""

    def test_no_episodes_dir(self, capsys):
        """Missing directory → prints message, returns 0."""
        result = stitch_local(episodes_dir="/tmp/nonexistent_stitch_test_dir")
        assert result == 0
        assert "not found" in capsys.readouterr().out

    def test_empty_dir(self, tmp_path):
        """Empty directory → 0 patched."""

        result = stitch_local(episodes_dir=str(tmp_path))
        assert result == 0

    def test_single_episode_file_skipped(self, tmp_path):
        """File with one episode → no stitching needed."""

        _write_jsonl(str(tmp_path), "single", [
            _episode_doc("E-001", "2026-01-01T00:00:00Z"),
        ])
        result = stitch_local(episodes_dir=str(tmp_path))
        assert result == 0

    def test_two_episodes_stitched(self, tmp_path):
        """File with two episodes → one prev_episode_id added."""

        fp = _write_jsonl(str(tmp_path), "pair", [
            _episode_doc("E-001", "2026-01-01T00:00:00Z"),
            _episode_doc("E-002", "2026-01-01T00:01:00Z"),
        ])
        result = stitch_local(episodes_dir=str(tmp_path))
        assert result == 1

        docs = _read_jsonl(fp)
        assert "memory:prev_episode_id" not in docs[0]  # first has no prev
        assert docs[1]["memory:prev_episode_id"] == "episode/E-001"

    def test_three_episodes_chain_order(self, tmp_path):
        """Three episodes → chain ordered by created timestamp."""

        fp = _write_jsonl(str(tmp_path), "triple", [
            _episode_doc("E-003", "2026-01-01T00:02:00Z"),  # newest (out of order in file)
            _episode_doc("E-001", "2026-01-01T00:00:00Z"),  # oldest
            _episode_doc("E-002", "2026-01-01T00:01:00Z"),  # middle
        ])
        result = stitch_local(episodes_dir=str(tmp_path))
        assert result == 2

        docs = _read_jsonl(fp)
        # Original file order preserved, but prev_episode_id follows timestamp order
        by_id = {d["@id"]: d for d in docs}
        assert "memory:prev_episode_id" not in by_id["episode/E-001"]  # oldest, no prev
        assert by_id["episode/E-002"]["memory:prev_episode_id"] == "episode/E-001"
        assert by_id["episode/E-003"]["memory:prev_episode_id"] == "episode/E-002"

    def test_already_stitched_skipped(self, tmp_path):
        """File with existing prev_episode_id → skipped entirely."""

        doc1 = _episode_doc("E-001", "2026-01-01T00:00:00Z")
        doc2 = _episode_doc("E-002", "2026-01-01T00:01:00Z")
        doc2["memory:prev_episode_id"] = "episode/E-001"  # already stitched

        _write_jsonl(str(tmp_path), "done", [doc1, doc2])
        result = stitch_local(episodes_dir=str(tmp_path))
        assert result == 0  # nothing to do

    def test_dry_run_no_modification(self, tmp_path):
        """Dry run reports count but doesn't modify files."""

        fp = _write_jsonl(str(tmp_path), "dryrun", [
            _episode_doc("E-001", "2026-01-01T00:00:00Z"),
            _episode_doc("E-002", "2026-01-01T00:01:00Z"),
        ])
        mtime_before = os.path.getmtime(fp)

        result = stitch_local(episodes_dir=str(tmp_path), dry_run=True)
        assert result == 1  # would patch 1

        mtime_after = os.path.getmtime(fp)
        assert mtime_before == mtime_after  # file untouched

        docs = _read_jsonl(fp)
        assert "memory:prev_episode_id" not in docs[1]  # not actually patched

    def test_gzip_files_stitched(self, tmp_path):
        """Gzipped JSONL files → stitched correctly."""

        fp = _write_jsonl(str(tmp_path), "gztest", [
            _episode_doc("E-001", "2026-01-01T00:00:00Z"),
            _episode_doc("E-002", "2026-01-01T00:01:00Z"),
        ], gz=True)
        result = stitch_local(episodes_dir=str(tmp_path))
        assert result == 1

        docs = _read_jsonl(fp)
        assert docs[1]["memory:prev_episode_id"] == "episode/E-001"

    def test_non_episode_docs_preserved(self, tmp_path):
        """Non-episode docs (ToolActions, etc.) in the same file → preserved."""

        fp = _write_jsonl(str(tmp_path), "mixed", [
            _episode_doc("E-001", "2026-01-01T00:00:00Z"),
            {"@type": "memory:ToolAction", "@id": "resource/R-001", "tool": "grep"},
            _episode_doc("E-002", "2026-01-01T00:01:00Z"),
        ])
        result = stitch_local(episodes_dir=str(tmp_path))
        assert result == 1

        docs = _read_jsonl(fp)
        assert len(docs) == 3
        assert docs[1]["@type"] == "memory:ToolAction"  # preserved
        assert docs[2]["memory:prev_episode_id"] == "episode/E-001"

    def test_subdirectories_scanned(self, tmp_path):
        """Files in subdirectories (date dirs) → found and stitched."""

        subdir = os.path.join(str(tmp_path), "2026", "09", "08")
        _write_jsonl(subdir, "nested", [
            _episode_doc("E-001", "2026-01-01T00:00:00Z"),
            _episode_doc("E-002", "2026-01-01T00:01:00Z"),
        ])
        result = stitch_local(episodes_dir=str(tmp_path))
        assert result == 1

    def test_multiple_files_same_session_cross_stitched(self, tmp_path):
        """Files with same session_id get cross-file chains."""

        _write_jsonl(str(tmp_path), "file_a", [
            _episode_doc("E-A1", "2026-01-01T00:00:00Z"),
            _episode_doc("E-A2", "2026-01-01T00:01:00Z"),
        ])
        _write_jsonl(str(tmp_path), "file_b", [
            _episode_doc("E-B1", "2026-01-02T00:00:00Z"),
            _episode_doc("E-B2", "2026-01-02T00:01:00Z"),
        ])
        result = stitch_local(episodes_dir=str(tmp_path))
        # E-A2→E-A1 (within file_a), E-B1→E-A2 (cross-file), E-B2→E-B1 (within file_b)
        assert result == 3

    def test_multiple_files_different_sessions_independent(self, tmp_path):
        """Files with different session_ids stay independent."""

        _write_jsonl(str(tmp_path), "file_a", [
            _episode_doc("E-A1", "2026-01-01T00:00:00Z", session_id="s-alpha"),
            _episode_doc("E-A2", "2026-01-01T00:01:00Z", session_id="s-alpha"),
        ])
        _write_jsonl(str(tmp_path), "file_b", [
            _episode_doc("E-B1", "2026-01-02T00:00:00Z", session_id="s-beta"),
            _episode_doc("E-B2", "2026-01-02T00:01:00Z", session_id="s-beta"),
        ])
        result = stitch_local(episodes_dir=str(tmp_path))
        # E-A2→E-A1 (within file_a), E-B2→E-B1 (within file_b), no cross-file
        assert result == 2

    def test_idempotent_rerun(self, tmp_path):
        """Running stitch twice → second run does nothing."""

        _write_jsonl(str(tmp_path), "idem", [
            _episode_doc("E-001", "2026-01-01T00:00:00Z"),
            _episode_doc("E-002", "2026-01-01T00:01:00Z"),
        ])
        result1 = stitch_local(episodes_dir=str(tmp_path))
        assert result1 == 1

        result2 = stitch_local(episodes_dir=str(tmp_path))
        assert result2 == 0  # already stitched

    def test_cross_file_order_by_timestamp_not_mtime(self, tmp_path):
        """Files with misleading mtimes are ordered by dcterms:created, not mtime."""

        # File "older" has episodes from Jan 2 but a NEWER mtime
        _write_jsonl(str(tmp_path), "older_mtime_newer", [
            _episode_doc("E-B1", "2026-01-02T00:00:00Z"),
            _episode_doc("E-B2", "2026-01-02T00:01:00Z"),
        ])
        # File "newer" has episodes from Jan 1 but an OLDER mtime
        _write_jsonl(str(tmp_path), "newer_mtime_older", [
            _episode_doc("E-A1", "2026-01-01T00:00:00Z"),
            _episode_doc("E-A2", "2026-01-01T00:01:00Z"),
        ])

        # Set mtimes to be the REVERSE of the episode timestamps
        import pathlib
        for f in pathlib.Path(tmp_path).rglob("older_mtime_newer.jsonl"):
            os.utime(f, (1000000, 1000000))  # very old mtime
        for f in pathlib.Path(tmp_path).rglob("newer_mtime_older.jsonl"):
            os.utime(f, (9999999, 9999999))  # very new mtime

        result = stitch_local(episodes_dir=str(tmp_path))
        # Should stitch 3: E-A2→E-A1 (within file), E-B1→E-A2 (cross-file by timestamp), E-B2→E-B1 (within file)
        assert result == 3

        # Verify E-B1 links back to E-A2 (not E-B2 — that would be mtime ordering)
        for f in pathlib.Path(tmp_path).rglob("older_mtime_newer.jsonl"):
            with open(f) as fh:
                docs = [json.loads(l) for l in fh if l.strip()]
                b1 = [d for d in docs if d.get("@id") == "episode/E-B1"][0]
                assert b1.get("memory:prev_episode_id") == "episode/E-A2"


# ── stitch_graph integration tests ────────────────────────────────────

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")


@pytest.fixture(scope="class")
def graph_env():
    """Check the target is a local test graph and import the harness.

    Scoped to TestStitchGraph only: the stitch_local cases above need no
    graph and must keep running without one. This file is in the graph-free
    PYTEST set (test_all.py), so with NEPTUNE_GRAPH_ID unset the class is
    skipped, as before. A set graph id fails the class when it is a real
    g- id or the endpoint is not local.
    os.environ, sys.path, graph.py's module caches and the server scope
    resolver the harness patches are restored afterwards: another file may
    share the pytest process.
    """
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"TestStitchGraph requires a local endpoint; got {ep!r}", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    import neptune_memory.graph as _g
    import neptune_memory.server as _s
    saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
    saved_scope = _s._current_scope_iri
    sys.path.insert(0, os.path.join(PROJECT, "test"))
    import harness
    try:
        yield harness
    finally:
        _s._current_scope_iri = saved_scope
        for k, v in saved_caches.items():
            setattr(_g, k, v)
        sys.path[:] = saved_path
        os.environ.clear()
        os.environ.update(saved_env)


GRAPH_ID = os.environ.get("NEPTUNE_GRAPH_ID")


@pytest.mark.skipif(not GRAPH_ID, reason="NEPTUNE_GRAPH_ID not set")
class TestStitchGraph:
    """Integration tests for stitch_graph against local Neptune container."""

    @pytest.fixture(autouse=True)
    def setup_graph(self, graph_env):
        """Bootstrap the graph and clean up after each test."""
        _preamble = graph_env._preamble
        from neptune_memory.graph import _query, CypherBatch
        from neptune_memory.vocab import (
            MEMORY_SESSION, MEMORY_EPISODE, MEMORY_PRECEDED_BY,
            MEMORY_CHAIN_HEAD, DCTERMS_IS_PART_OF, DCTERMS_CREATED,
        )
        _preamble()
        self._query = _query
        self.CypherBatch = CypherBatch
        self.MEMORY_SESSION = MEMORY_SESSION
        self.MEMORY_EPISODE = MEMORY_EPISODE
        self.MEMORY_PRECEDED_BY = MEMORY_PRECEDED_BY
        self.MEMORY_CHAIN_HEAD = MEMORY_CHAIN_HEAD
        self.DCTERMS_IS_PART_OF = DCTERMS_IS_PART_OF
        self.DCTERMS_CREATED = DCTERMS_CREATED

        # Create a unique session for this test
        import uuid
        self._pfx = uuid.uuid4().hex[:8]
        self.sid = f"session/s-test-{self._pfx}"
        yield
        # Cleanup: delete test session and its episodes
        try:
            self._query(
                f"MATCH (e)-[r:`{self.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
                f"OPTIONAL MATCH (e)-[p:`{self.MEMORY_PRECEDED_BY}`]->() "
                f"OPTIONAL MATCH (s)-[h:`{self.MEMORY_CHAIN_HEAD}`]->() "
                f"DELETE r, p, h, e, s",
                {"sid": self.sid})
        except Exception:
            pass

    def _create_episode(self, eid, created):
        """Helper: create an Episode linked to the test session."""
        from neptune_memory.graph import _now
        batch = self.CypherBatch()
        batch.add(
            f"MERGE (s:`{self.MEMORY_SESSION}` {{id: $sid}}) "
            f"ON CREATE SET s.`{self.DCTERMS_CREATED}` = datetime($ts)",
            {"sid": self.sid, "ts": _now()})
        batch.add(
            f"MATCH (s:`{self.MEMORY_SESSION}` {{id: $sid}}) "
            f"CREATE (e:`{self.MEMORY_EPISODE}` {{id: $eid, `{self.DCTERMS_CREATED}`: datetime($created)}}) "
            f"CREATE (e)-[:`{self.DCTERMS_IS_PART_OF}`]->(s)",
            {"sid": self.sid, "eid": eid, "created": created})
        batch.execute()

    def test_graph_stitch_creates_chain(self):
        """Three episodes → precededBy chain + chainHead."""
        p = self._pfx
        self._create_episode(f"episode/E-g1-{p}", "2026-01-01T00:00:00Z")
        self._create_episode(f"episode/E-g2-{p}", "2026-01-01T00:01:00Z")
        self._create_episode(f"episode/E-g3-{p}", "2026-01-01T00:02:00Z")

        edges, heads = stitch_graph(dry_run=False)
        assert edges >= 2
        assert heads >= 1

        # Verify chain: E-g3 → E-g2 → E-g1
        chain = self._query(
            f"MATCH (e {{id: $eid}})-[:`{self.MEMORY_PRECEDED_BY}`*1..5]->(prev) "
            f"RETURN prev.id AS pid ORDER BY prev.`{self.DCTERMS_CREATED}`",
            {"eid": f"episode/E-g3-{p}"})
        prev_ids = [r["pid"] for r in chain]
        assert f"episode/E-g2-{p}" in prev_ids
        assert f"episode/E-g1-{p}" in prev_ids

        # Verify chainHead
        head = self._query(
            f"MATCH (s {{id: $sid}})-[:`{self.MEMORY_CHAIN_HEAD}`]->(h:`{self.MEMORY_EPISODE}`) "
            f"RETURN h.id AS hid",
            {"sid": self.sid})
        assert len(head) == 1
        assert head[0]["hid"] == f"episode/E-g3-{p}"

    def test_graph_stitch_idempotent(self):
        """Running stitch twice → same result, no duplicate edges."""
        p = self._pfx
        self._create_episode(f"episode/E-i1-{p}", "2026-01-01T00:00:00Z")
        self._create_episode(f"episode/E-i2-{p}", "2026-01-01T00:01:00Z")

        stitch_graph(dry_run=False)
        stitch_graph(dry_run=False)  # second run

        # Count precededBy edges FROM E-i2 → E-i1 — should be exactly 1
        result = self._query(
            f"MATCH (e {{id: $eid}})-[r:`{self.MEMORY_PRECEDED_BY}`]->(prev {{id: $prev}}) "
            f"RETURN count(r) AS cnt",
            {"eid": f"episode/E-i2-{p}", "prev": f"episode/E-i1-{p}"})
        assert result[0]["cnt"] == 1

    def test_graph_stitch_single_episode_gets_head(self):
        """Single episode → chainHead set, no precededBy."""
        p = self._pfx
        self._create_episode(f"episode/E-solo-{p}", "2026-01-01T00:00:00Z")

        stitch_graph(dry_run=False)

        head = self._query(
            f"MATCH (s {{id: $sid}})-[:`{self.MEMORY_CHAIN_HEAD}`]->(h:`{self.MEMORY_EPISODE}`) "
            f"RETURN h.id AS hid",
            {"sid": self.sid})
        assert len(head) == 1
        assert head[0]["hid"] == f"episode/E-solo-{p}"

    def test_graph_stitch_dry_run(self):
        """Dry run → no edges created."""
        p = self._pfx
        self._create_episode(f"episode/E-dry1-{p}", "2026-01-01T00:00:00Z")
        self._create_episode(f"episode/E-dry2-{p}", "2026-01-01T00:01:00Z")

        stitch_graph(dry_run=True)

        # No edges actually created for E-dry2
        result = self._query(
            f"MATCH (e {{id: $eid}})-[r:`{self.MEMORY_PRECEDED_BY}`]->() "
            f"RETURN count(r) AS cnt",
            {"eid": f"episode/E-dry2-{p}"})
        assert result[0]["cnt"] == 0


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
