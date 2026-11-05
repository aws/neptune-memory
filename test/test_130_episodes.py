#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for episode-search-local feature.

Tests episode_write, episode_close, episode_search (filesystem),
EpisodeSearch MCP tool, GraphSearch Episode type warning, and
EpisodeCreate removal.
"""
import gzip, json, os, shutil, sys, tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

# ── Filesystem test helpers ───────────────────────────────────────────

def _make_ep_dir(base, date="2026-05-14"):
    from neptune_memory.episodes import _HOST
    d = base / "test-graph" / "testuser" / _HOST / date
    d.mkdir(parents=True, exist_ok=True)
    return d

def _write_jsonl(path, docs):
    with open(path, "w") as f:
        for doc in docs:
            f.write(json.dumps(doc) + "\n")

def _write_gz(path, docs):
    data = "".join(json.dumps(d) + "\n" for d in docs)
    with gzip.open(path, "wb") as f:
        f.write(data.encode())

def _with_ep_env(fn):
    """Run fn with isolated episode env vars."""
    with tempfile.TemporaryDirectory() as tmp:
        old = os.environ.copy()
        os.environ["NEPTUNE_MEMORY_EPISODE_DIR"] = tmp
        os.environ["NEPTUNE_GRAPH_ID"] = "test-graph"
        os.environ["USER"] = "testuser"
        os.environ.pop("NEPTUNE_MEMORY_USER_LOGIN", None)
        # USI v10.1: no session env var. episode_write resolves
        # the session from the process cwd's state file, so run in a run dir
        # that has one (kept apart from the episode dir).
        from neptune_memory.session_identity import write_session_file
        run = tempfile.mkdtemp()
        write_session_file(run, "session/s-7e57f1ed0000")
        old_cwd = os.getcwd()
        os.chdir(run)
        try:
            fn(Path(tmp))
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(run, ignore_errors=True)
            os.environ.clear()
            os.environ.update(old)

# ── Test 1: episode_write creates JSONL ───────────────────────────────

@test("episode_write creates JSONL in correct path", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_write
        episode_write({"dcterms:description": "hello", "dcterms:created": "2026-05-14T10:00:00Z"})
        # Find the written file
        files = list(Path(tmp).rglob("*.jsonl"))
        assert len(files) >= 1, f"No .jsonl files found in {tmp}"
        content = files[0].read_text()
        assert "hello" in content
    _with_ep_env(_inner)

# ── Test 2: episode_close compresses ──────────────────────────────────

@test("episode_close compresses to .gz", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_write
        from neptune_memory.audit import episode_close
        episode_write({"dcterms:description": "compress me", "dcterms:created": "2026-05-14T10:00:00Z"})
        episode_close()
        jsonl_files = list(Path(tmp).rglob("*.jsonl"))
        gz_files = list(Path(tmp).rglob("*.jsonl.gz"))
        assert len(jsonl_files) == 0, "jsonl should be removed after close"
        assert len(gz_files) >= 1, "gz file should exist"
        data = gzip.decompress(gz_files[0].read_bytes()).decode()
        assert "compress me" in data
    _with_ep_env(_inner)

@test("episode_close keeps the session in the archive name of a dotted folder", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_write
        from neptune_memory.audit import episode_close
        os.environ["NEPTUNE_MEMORY_PROJECT_DIR"] = "/work/foo.github.io"
        episode_write({"dcterms:description": "dotted", "dcterms:created": "2026-05-14T10:00:00Z"})
        episode_close()
        names = [p.name for p in Path(tmp).rglob("*.jsonl.gz")]
        assert names == ["foo.github.io_s-7e57f1ed0000.jsonl.gz"], names
    _with_ep_env(_inner)

# ── Test 3: Date filter exact ─────────────────────────────────────────

@test("episode_search date filter exact day", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d1 = _make_ep_dir(Path(tmp), "2026-05-14")
        d2 = _make_ep_dir(Path(tmp), "2026-05-13")
        _write_jsonl(d1 / "proj_s1.jsonl", [{"dcterms:description": "day14", "dcterms:created": "2026-05-14T10:00:00Z"}])
        _write_jsonl(d2 / "proj_s1.jsonl", [{"dcterms:description": "day13", "dcterms:created": "2026-05-13T10:00:00Z"}])
        results, _ = episode_search(date="2026-05-14")
        assert len(results) == 1
        assert "day14" in results[0]["description"]
    _with_ep_env(_inner)

# ── Test 4: Date filter prefix ────────────────────────────────────────

@test("episode_search date filter prefix (month)", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d1 = _make_ep_dir(Path(tmp), "2026-05-14")
        d2 = _make_ep_dir(Path(tmp), "2026-04-01")
        _write_jsonl(d1 / "proj_s1.jsonl", [{"dcterms:description": "may", "dcterms:created": "2026-05-14T10:00:00Z"}])
        _write_jsonl(d2 / "proj_s1.jsonl", [{"dcterms:description": "april", "dcterms:created": "2026-04-01T10:00:00Z"}])
        results, _ = episode_search(date="2026-05")
        assert len(results) == 1
        assert "may" in results[0]["description"]
    _with_ep_env(_inner)

# ── Test 5: CWD filter ────────────────────────────────────────────────

@test("episode_search cwd filter", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        _write_jsonl(d / "myproject_s1.jsonl", [{"dcterms:description": "found", "dcterms:created": "2026-05-14T10:00:00Z"}])
        _write_jsonl(d / "other_s1.jsonl", [{"dcterms:description": "nope", "dcterms:created": "2026-05-14T09:00:00Z"}])
        results, _ = episode_search(cwd="myproject")
        assert len(results) == 1
        assert "found" in results[0]["description"]
    _with_ep_env(_inner)

# ── Test 6: Query substring ───────────────────────────────────────────

@test("episode_search query substring match", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        _write_jsonl(d / "proj_s1.jsonl", [
            {"dcterms:description": "fix the login bug", "dcterms:created": "2026-05-14T10:00:00Z"},
            {"dcterms:description": "add tests", "dcterms:created": "2026-05-14T09:00:00Z"},
        ])
        results, _ = episode_search(query="login")
        assert len(results) == 1
        assert "login" in results[0]["description"]
    _with_ep_env(_inner)

# ── Test 7: Session filter ────────────────────────────────────────────

@test("episode_search session filter", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        _write_jsonl(d / "proj_sess-aaa.jsonl", [{"dcterms:description": "a", "dcterms:created": "2026-05-14T10:00:00Z"}])
        _write_jsonl(d / "proj_sess-bbb.jsonl", [{"dcterms:description": "b", "dcterms:created": "2026-05-14T09:00:00Z"}])
        results, _ = episode_search(session="sess-aaa")
        assert len(results) == 1
        assert "a" in results[0]["description"]
    _with_ep_env(_inner)

# ── Test 8: Limit and has_more ────────────────────────────────────────

@test("episode_search limit and has_more", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        docs = [{"dcterms:description": f"ep{i}", "dcterms:created": f"2026-05-14T{i:02d}:00:00Z"} for i in range(5)]
        _write_jsonl(d / "proj_s1.jsonl", docs)
        results, has_more = episode_search(limit=3)
        assert len(results) == 3
        assert has_more is True
        results2, has_more2 = episode_search(limit=10)
        assert len(results2) == 5
        assert has_more2 is False
    _with_ep_env(_inner)

# ── Test 9: EpisodeSearch — removed ───────────────────────────────────
# EpisodeSearch was never implemented as a separate MCP tool.
# Episode search is handled by GraphSearch(types=["Episode"]) + local daemon.
# See test_140_episode_index.py for daemon search tests.

# ── Test 10: GraphSearch Episode type warning ─────────────────────────

@test("GraphSearch types=['Episode'] queries dual-backend without error")
def _():
    result = json.loads(GraphSearch("test", types=["Episode"]))  # noqa: F405
    # With dual-backend, Episode type is now supported (no warning)
    # Result may be empty (no episodes in test graph) but should not error
    assert "error" not in result

# ── Test 11: Corrupted gzip skipped ───────────────────────────────────

@test("episode_search skips corrupted gzip", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        (d / "proj_s1.jsonl.gz").write_bytes(b"not valid gzip")
        _write_jsonl(d / "proj_s2.jsonl", [{"dcterms:description": "valid", "dcterms:created": "2026-05-14T10:00:00Z"}])
        results, _ = episode_search()
        assert len(results) == 1
        assert "valid" in results[0]["description"]
    _with_ep_env(_inner)

# ── Test 12: Malformed JSONL line skipped ─────────────────────────────

@test("episode_search skips malformed JSONL lines", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        content = '{"dcterms:description":"good","dcterms:created":"2026-05-14T10:00:00Z"}\nnot json\n'
        (d / "proj_s1.jsonl").write_text(content)
        results, _ = episode_search()
        assert len(results) == 1
        assert "good" in results[0]["description"]
    _with_ep_env(_inner)

# ── Test 13: Missing directory returns empty ──────────────────────────

@test("episode_search returns empty for missing directory", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        results, has_more = episode_search()
        assert results == []
        assert has_more is False
    _with_ep_env(_inner)

# ── Test 14: FileNotFoundError race ───────────────────────────────────

@test("episode_search handles FileNotFoundError (compress race)", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        _write_jsonl(d / "proj_s1.jsonl", [{"dcterms:description": "exists", "dcterms:created": "2026-05-14T10:00:00Z"}])
        orig_open = os.open
        def _flaky(path, *a, **kw):
            if "proj_s1.jsonl" in str(path):
                raise FileNotFoundError("race")
            return orig_open(path, *a, **kw)
        import neptune_memory.episodes as _ep
        with patch.object(_ep, "os") as mock_os:
            mock_os.open = _flaky
            mock_os.O_RDONLY = os.O_RDONLY
            mock_os.O_NOFOLLOW = os.O_NOFOLLOW
            mock_os.fstat = os.fstat
            mock_os.getuid = os.getuid
            mock_os.fdopen = os.fdopen
            mock_os.close = os.close
            mock_os.environ = os.environ
            results, _ = episode_search()
        assert results == []
    _with_ep_env(_inner)

# ── Test 15: Path traversal rejected ──────────────────────────────────

@test("episode_search rejects path traversal", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        results, _ = episode_search(date="../../../etc")
        assert results == []
        results, _ = episode_search(cwd="../../secrets")
        assert results == []
        results, _ = episode_search(session="../hack")
        assert results == []
    _with_ep_env(_inner)

# ── Test 16: Symlink rejected ─────────────────────────────────────────

@test("episode_search rejects symlinks (O_NOFOLLOW)", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        real = d / "real_data.jsonl"
        _write_jsonl(real, [{"dcterms:description": "secret", "dcterms:created": "2026-05-14T10:00:00Z"}])
        link = d / "proj_s1.jsonl"
        link.symlink_to(real)
        results, _ = episode_search()
        # real_data.jsonl is readable, symlink proj_s1.jsonl is rejected
        # Both match *.jsonl but symlink fails O_NOFOLLOW
        descs = [r.get("description", "") for r in results]
        assert any("secret" in d for d in descs)  # real file works
        assert len(results) == 1  # symlink was rejected, not double-counted
    _with_ep_env(_inner)

# ── Test 17: Response format ──────────────────────────────────────────

@test("episode_search response format matches design", preamble=False)
def _():
    def _inner(tmp):
        from neptune_memory.episodes import episode_search
        d = _make_ep_dir(Path(tmp))
        _write_jsonl(d / "proj_s1.jsonl", [{
            "@id": "episode/E-00008001", "@type": "memory:Episode",
            "dcterms:created": "2026-05-14T10:00:00Z",
            "dcterms:description": "x" * 300,
            "dcterms:abstract": "summary",
            "memory:session_id": "session/s-abcdef12",
            "memory:agentResponse": "should not appear",
        }])
        results, has_more = episode_search()
        assert isinstance(results, list)
        assert isinstance(has_more, bool)
        r = results[0]
        assert r["@id"] == "episode/E-00008001"
        assert r["@type"] == "memory:Episode"
        assert "created" in r
        assert len(r["description"]) == 200  # truncated
        assert r["abstract"] == "summary"
        assert r["session_id"] == "session/s-abcdef12"
        assert "agentResponse" not in json.dumps(r)
    _with_ep_env(_inner)

# ── Test 18: EpisodeCreate removed ────────────────────────────────────

# EpisodeCreate remains — the stop hook calls it for graph-mode episodes.
# Removal was never decided (see episode refactor design).
