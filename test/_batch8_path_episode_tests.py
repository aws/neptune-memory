#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Batch 8: Path structure and episode tests.

Covers: _safe_component, _cwd_slug, _resolve_dir dimensions (user, host, date),
episode_write (create, accumulate, symlink, edge cases), episode_close, session-id persistence.
"""
import gzip, json, os, re, sys, tempfile, time
from pathlib import Path
from unittest.mock import patch

import pytest

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)
sys.path.insert(0, _project)


# Each @test case is registered here and runs as one pytest case
# (test_case at the end of the file), in definition order. A script run goes
# through pytest.main, so every lane runs and counts the same cases.
_CASES = []


def test(name):
    def decorator(fn):
        _CASES.append((name, fn))
    return decorator


test.__test__ = False  # the registering decorator, not a case


def _fresh_env(tmpdir):
    return {
        "NEPTUNE_MEMORY_AUDIT": "1",
        "NEPTUNE_MEMORY_AUDIT_DIR": str(tmpdir),
        "NEPTUNE_MEMORY_EPISODE_DIR": str(tmpdir),
        "NEPTUNE_GRAPH_ID": "test-graph",
        "NEPTUNE_MEMORY_AGENT_NAME": "test-agent",
        "NEPTUNE_MEMORY_USER_LOGIN": "testuser",
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9876",
    }

def _reset():
    import neptune_memory.audit as aud
    import neptune_memory.graph as _graph
    with aud._audit_lock:
        if aud._audit_file:
            try: aud._audit_file.close()
            except Exception: pass
        aud._audit_file = None
        aud._audit_path_active = None
        aud._audit_seq = 0
        aud._last_flush_ts = time.time()
    _graph._session_id_cached = _graph._SESSION_UNRESOLVED
    # USI v10.1: no session env var; pin the in-process session.
    _graph.pin_session_id("s-test1234")
    from neptune_memory import episodes
    episodes._written[:] = []  # the files audit.episode_close compresses


print("\n── Batch 8: Path structure and episode tests ──")

# ── _safe_component tests ──

@test("_safe_component: normal value passes through")
def _():
    from neptune_memory.audit import _safe_component
    assert _safe_component("g-example002") == "g-example002"

@test("_safe_component: path traversal (..) returns unknown")
def _():
    from neptune_memory.audit import _safe_component
    assert _safe_component("../../tmp") == "unknown"
    assert _safe_component("..") == "unknown"

@test("_safe_component: slash returns unknown")
def _():
    from neptune_memory.audit import _safe_component
    assert _safe_component("foo/bar") == "unknown"
    assert _safe_component("a\\b") == "unknown"

@test("_safe_component: empty returns unknown")
def _():
    from neptune_memory.audit import _safe_component
    assert _safe_component("") == "unknown"

@test("_safe_component: dot returns unknown")
def _():
    from neptune_memory.audit import _safe_component
    assert _safe_component(".") == "unknown"

# ── _cwd_slug tests ──

@test("_cwd_slug: normal directory name")
def _():
    from neptune_memory.audit import _cwd_slug
    with patch("os.getcwd", return_value="/home/user/my-project"):
        assert _cwd_slug() == "my-project"

@test("_cwd_slug: spaces become underscores")
def _():
    from neptune_memory.audit import _cwd_slug
    with patch("os.getcwd", return_value="/home/user/my project"):
        assert _cwd_slug() == "my_project"

@test("_cwd_slug: special chars sanitized")
def _():
    from neptune_memory.audit import _cwd_slug
    with patch("os.getcwd", return_value="/home/user/my*project|v2"):
        slug = _cwd_slug()
        assert "*" not in slug
        assert "|" not in slug
        assert all(c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in slug)

@test("_cwd_slug: root path returns 'root'")
def _():
    from neptune_memory.audit import _cwd_slug
    with patch("os.getcwd", return_value="/"):
        assert _cwd_slug() == "root"

@test("_cwd_slug: unicode chars sanitized")
def _():
    from neptune_memory.audit import _cwd_slug
    with patch("os.getcwd", return_value="/home/user/项目"):
        slug = _cwd_slug()
        assert slug  # not empty
        assert all(c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in slug)

@test("_cwd_slug: very long name truncated to 64 chars")
def _():
    from neptune_memory.audit import _cwd_slug
    long_name = "a" * 300
    with patch("os.getcwd", return_value=f"/home/user/{long_name}"):
        slug = _cwd_slug()
        assert len(slug) <= 64
        assert len(slug) == 64

# ── _resolve_dir dimension tests ──

@test("_resolve_dir: user appears in path")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        env["NEPTUNE_MEMORY_USER_LOGIN"] = "alice"
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.audit import _resolve_dir
            d = _resolve_dir("audit")
            assert "alice" in d.parts

@test("_resolve_dir: user falls back to $USER")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        del env["NEPTUNE_MEMORY_USER_LOGIN"]
        env["USER"] = "bob"
        with patch.dict(os.environ, env, clear=False):
            # Remove NEPTUNE_MEMORY_USER_LOGIN from actual env if present
            os.environ.pop("NEPTUNE_MEMORY_USER_LOGIN", None)
            _reset()
            from neptune_memory.audit import _resolve_dir
            d = _resolve_dir("audit")
            assert "bob" in d.parts

@test("_resolve_dir: host appears in path (short hostname)")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            with patch("neptune_memory.audit._HOST", "myhost"):
                _reset()
                from neptune_memory.audit import _resolve_dir
                d = _resolve_dir("audit")
                assert "myhost" in d.parts

@test("_resolve_dir: date directory matches UTC today")
def _():
    from datetime import datetime, timezone
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.audit import _resolve_dir
            d = _resolve_dir("audit")
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            assert today in d.parts

@test("_resolve_dir: path traversal in user rejected")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        env["NEPTUNE_MEMORY_USER_LOGIN"] = "../../etc"
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.audit import _resolve_dir
            d = _resolve_dir("audit")
            assert "unknown" in d.parts
            assert ".." not in str(d)

# ── episode_write tests (neptune_memory.episodes) ──

@test("episode_write: creates file at correct path with valid JSONL")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.episodes import episode_write
            episode_write({"human_input": "hi", "agent_response": "hello"})
            # Find the file
            files = list(Path(tmpdir).rglob("*.jsonl"))
            assert len(files) == 1, f"Expected 1 file, got {files}"
            line = files[0].read_text().strip()
            doc = json.loads(line)
            assert doc["human_input"] == "hi"
            assert doc["agent_response"] == "hello"

@test("episode_write: multiple calls accumulate in same file")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.episodes import episode_write
            episode_write({"turn": 1})
            episode_write({"turn": 2})
            episode_write({"turn": 3})
            files = list(Path(tmpdir).rglob("*.jsonl"))
            assert len(files) == 1
            lines = files[0].read_text().strip().splitlines()
            assert len(lines) == 3
            for i, line in enumerate(lines, 1):
                assert json.loads(line)["turn"] == i

@test("episode_write: None doc does not crash")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.episodes import episode_write
            episode_write(None)  # should not raise (json.dumps(None) → "null")
            # No assertion on file — just verifying no crash

@test("episode_write: unserializable field raises, and writes nothing")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.episodes import episode_write
            try:
                episode_write({"bad": object()})  # not JSON-serializable
                raise AssertionError("no TypeError")
            except TypeError:
                pass  # the caller (a hook) reports it
            files = list(Path(tmpdir).rglob("*.jsonl"))
            assert len(files) == 0  # nothing written

@test("episode_write: rejects symlink target")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.episodes import _resolve_dir, _filename
            # Create the directory structure
            d = _resolve_dir()
            fname = _filename()
            target = Path(tmpdir) / "evil.txt"
            target.write_text("original")
            # Place symlink where episode file would go
            link = d / fname
            link.symlink_to(target)
            from neptune_memory.episodes import episode_write
            try:
                episode_write({"human_input": "hi", "agent_response": "hello"})
                raise AssertionError("the append did not refuse the symlink")
            except OSError:
                pass  # O_NOFOLLOW: ELOOP
            # Target should NOT be modified
            assert target.read_text() == "original"

# ── episode_close tests ──

@test("episode_close: compresses episode file")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory.episodes import episode_write
            from neptune_memory.audit import episode_close
            episode_write({"human_input": "test", "agent_response": "response"})
            files = list(Path(tmpdir).rglob("*.jsonl"))
            assert len(files) == 1
            original_content = files[0].read_text()
            episode_close()
            # .jsonl gone, .gz exists
            jsonl_files = list(Path(tmpdir).rglob("*.jsonl"))
            gz_files = list(Path(tmpdir).rglob("*.jsonl.gz"))
            assert len(jsonl_files) == 0, f"JSONL still exists: {jsonl_files}"
            assert len(gz_files) == 1, f"Expected 1 gz, got {gz_files}"
            # Verify content
            with gzip.open(gz_files[0], "rt") as f:
                assert f.read() == original_content

# ── session-id persistence test ──

@test("session-id: pin > file > None, env ignored, never minted (USI v10.1)")
def _():
    import neptune_memory.graph as _graph
    from neptune_memory import session_identity as si
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        # A stray legacy env var must be IGNORED (no env channel).
        env["NEPTUNE_MEMORY_SESSION_ID"] = "session/s-aaaaaaaaaaaa"
        try:
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(si, "_cwd", lambda c=None: tmpdir), \
                    patch.object(_graph, '_endpoint', "http://localhost:9876"):
                _graph.pin_session_id(None)
                _graph._session_id_cached = _graph._SESSION_UNRESOLVED
                assert _graph._get_session_id() is None          # env ignored, nothing minted
                si.write_session_file(tmpdir, "session/s-0123456789ab")
                _graph._session_id_cached = _graph._SESSION_UNRESOLVED
                assert _graph._get_session_id().endswith("/session/s-0123456789ab")  # file
                _graph.pin_session_id("session/s-bbbbbbbbbbbb")
                assert _graph._get_session_id().endswith("/session/s-bbbbbbbbbbbb")  # pin wins
        finally:
            _graph.pin_session_id(None)
            _graph._session_id_cached = _graph._SESSION_UNRESOLVED


# ── date rollover test ──

@test("episode_write: date rollover creates file in new directory")
def _():
    from datetime import datetime as real_datetime, timezone
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset()
            from neptune_memory import episodes

            def _resolve_on(day):
                def resolve():
                    base = episodes._base_dir()
                    graph = episodes._safe_component(os.environ.get("NEPTUNE_GRAPH_ID", "unknown"))
                    user = episodes._safe_component(os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER", "unknown")))
                    host = episodes._safe_component(episodes._HOST)
                    d = base / graph / user / host / day
                    d.mkdir(parents=True, exist_ok=True)
                    return d
                return resolve

            # First write at "2026-05-13"
            with patch.object(episodes, '_resolve_dir', _resolve_on("2026-05-13")):
                episodes.episode_write({"turn": 1})

            with patch.object(episodes, '_resolve_dir', _resolve_on("2026-05-14")):
                episodes.episode_write({"turn": 2})

            # Should have files in two different date directories
            files = list(Path(tmpdir).rglob("*.jsonl"))
            dirs = set(f.parent.name for f in files)
            assert len(dirs) == 2, f"Expected 2 date dirs, got {dirs}"
            assert "2026-05-13" in dirs
            assert "2026-05-14" in dirs


@pytest.mark.parametrize("fn", [fn for _, fn in _CASES], ids=[name for name, _ in _CASES])
def test_case(fn):
    fn()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
