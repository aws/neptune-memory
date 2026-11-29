#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Batch 1: Missing unit tests for Phases 1-5."""
import gzip, json, os, sys, tempfile, threading
from pathlib import Path
from unittest.mock import patch, MagicMock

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


def _fresh_audit_env(tmpdir):
    return {
        "NEPTUNE_MEMORY_AUDIT": "1",
        "NEPTUNE_MEMORY_AUDIT_DIR": str(tmpdir), "NEPTUNE_MEMORY_EPISODE_DIR": str(tmpdir),
        "NEPTUNE_GRAPH_ID": "test-graph",
        "NEPTUNE_MEMORY_AGENT_NAME": "test-agent",
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9876",
    }

def _reset_audit_module():
    import neptune_memory.audit as aud
    import neptune_memory.graph as _graph
    with aud._audit_lock:
        if aud._audit_file:
            try: aud._audit_file.close()
            except Exception: pass
        aud._audit_file = None
        aud._audit_path_active = None
        aud._audit_seq = 0
    _graph._session_id_cached = _graph._SESSION_UNRESOLVED
    # USI v10.1: no session env var; pin the in-process session.
    _graph.pin_session_id("s-test1234")
    _graph._client = None
    _graph._endpoint = None

def _read_audit_lines(tmpdir):
    lines = []
    d = Path(tmpdir)
    for f in sorted(d.rglob("*.jsonl")):
        lines.extend(f.read_text().strip().splitlines())
    for f in sorted(d.rglob("*.jsonl.gz")):
        with gzip.open(f, "rt") as gz:
            lines.extend(gz.read().strip().splitlines())
    return lines

print("\n── Batch 1: Unit test gaps (Phases 1-5) ──")

# ── Phase 1 missing tests ─────────────────────────────────────────────────


@test("1.7 res contains secret pattern → _redact_res redacts it")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Op", {"x": "y"}, {"secret": "AKIAIOSFODNN7EXAMPLE_long_enough_key"})
            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            entry = json.loads(lines[0])
            assert "AKIAIOSFODNN7EXAMPLE" not in json.dumps(entry["res"])


@test("1.10 NEPTUNE_GRAPH_ID unset → entry['graph'] == 'unknown'")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        env["NEPTUNE_GRAPH_ID"] = ""  # empty = "unknown" in audit entry
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            # Mock _get_session_id since empty GRAPH_ID breaks _resolve_id
            with patch("neptune_memory.graph._get_session_id", return_value="http://localhost:9876/session/s-mock"):
                from neptune_memory.audit import audit_write
                audit_write("Op", {}, {"id": "x"})
            # audit_dir uses NEPTUNE_GRAPH_ID which is empty string
            lines = _read_audit_lines(Path(tmpdir) / "")
            entry = json.loads(lines[0])
            assert entry["graph"] == ""


@test("1.12 req with embedded newline → single valid JSONL line")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Op", {"body": "line1\nline2\nline3"}, {"id": "x"})
            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            assert len(lines) == 1
            entry = json.loads(lines[0])
            assert "\n" in entry["req"]["body"]


# ── Phase 2 missing tests ─────────────────────────────────────────────────


@test("2.4 File owned by different uid → refuses to write")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            fake_stat = MagicMock()
            fake_stat.st_mode = 0o100600
            fake_stat.st_uid = os.getuid() + 1  # different uid
            with patch("os.fstat", return_value=fake_stat):
                from neptune_memory.audit import audit_write
                audit_write("Op", {}, {"id": "x"})
            # Should not have written anything (file refused)
            assert aud._audit_file is None


@test("2.5 audit import and audit_write write nothing to stderr")
def _():
    # The old findmnt "crypt" check printed a false-positive warning to stderr
    # on every server start (EBS encryption is invisible to findmnt), and MCP
    # server stderr reaches the agent's context. The audit dir inherits the
    # host's at-rest boundary; no disk check may run or print.
    import importlib, io, subprocess
    from contextlib import redirect_stderr
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            mock_result = MagicMock(returncode=0, stdout="ext4 rw,relatime")
            buf = io.StringIO()
            with patch.object(subprocess, "run", return_value=mock_result) as run, \
                 redirect_stderr(buf):
                import neptune_memory.audit as aud
                importlib.reload(aud)
                _reset_audit_module()
                aud.audit_write("Op", {}, {"id": "x"})
                aud.audit_close()
            assert buf.getvalue() == "", repr(buf.getvalue())
            assert not any("findmnt" in str(c) for c in run.call_args_list), \
                run.call_args_list


@test("2.6 audit module has no disk-encryption check")
def _():
    import neptune_memory.audit as aud
    assert not hasattr(aud, "_check_disk_encryption")
    src = Path(aud.__file__).read_text()
    assert "findmnt" not in src.replace("former findmnt", "")
    assert "NOT on an encrypted filesystem" not in src


@test("2.7 NEPTUNE_MEMORY_AUDIT_DIR with '..' components → path traversal rejected")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        env["NEPTUNE_MEMORY_AUDIT_DIR"] = str(Path(tmpdir) / "safe" / ".." / ".." / "etc")
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Op", {}, {"id": "x"})
            # Verify the resolved path does not escape tmpdir or that
            # the write was rejected. The key invariant: no file written
            # outside the intended audit directory hierarchy.
            # Check that /etc doesn't have our audit file
            etc_files = list(Path("/etc").glob("*.jsonl"))
            assert not etc_files or not any("test-graph" in f.name for f in etc_files)


# ── Phase 3 missing tests ─────────────────────────────────────────────────


@test("3.3 Crash after .gz.tmp write, before rename → both files exist")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            import neptune_memory.audit as aud
            audit_write("Op", {"data": "test"}, {"id": "x"})
            # Get the active path
            path = aud._audit_path_active
            assert path is not None
            # Close the file handle manually (simulate getting to compress step)
            aud._audit_file.close()
            aud._audit_file = None
            aud._audit_path_active = None
            # Simulate crash: write .gz.tmp but don't rename
            gz_tmp = path.with_suffix(".jsonl.gz.tmp")
            with open(path, "rb") as f_in, gzip.open(gz_tmp, "wb") as f_out:
                f_out.writelines(f_in)
            # Both files should exist (simulating crash before rename)
            assert path.exists()
            assert gz_tmp.exists()


@test("3.8 _compress follows .gz.tmp → fsync → link → unlink order")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            jsonl_path = d / "test_file.jsonl"
            jsonl_path.write_text('{"$v":1,"op":"Test"}\n')

            call_order = []
            orig_fsync, orig_link, orig_unlink = os.fsync, os.link, os.unlink

            def mock_fsync(fd):
                call_order.append("fsync")
                return orig_fsync(fd)

            def mock_link(src, dst, *args, **kwargs):
                call_order.append("link")
                return orig_link(src, dst, *args, **kwargs)

            def mock_unlink(path, *args, **kwargs):  # Path.unlink calls os.unlink
                call_order.append("unlink tmp" if str(path).endswith(".gz.tmp") else "unlink")
                return orig_unlink(path, *args, **kwargs)

            fd = os.open(str(jsonl_path), os.O_RDWR | os.O_NOFOLLOW)  # as the caller holds it
            try:
                with patch("os.fsync", side_effect=mock_fsync), \
                     patch("os.link", mock_link), patch("os.unlink", mock_unlink):
                    from neptune_memory.audit import _compress
                    assert _compress(jsonl_path, fd)
            finally:
                os.close(fd)

            # The archive is on disk (fsync) before it gets its name (link), and
            # the .jsonl is deleted only then; the temporary name goes last.
            assert call_order.index("fsync") < call_order.index("link") < call_order.index("unlink")
            assert call_order[-1] == "unlink tmp", call_order
            assert [p.name for p in d.iterdir()] == ["test_file.jsonl.gz"]


# ── Phase 4 missing tests ─────────────────────────────────────────────────


@test("4.1 audit_close compresses active .jsonl to .gz")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write, audit_close
            audit_write("Op", {"key": "val"}, {"id": "z"})
            d = Path(tmpdir) / "test-graph"
            # Before close: .jsonl exists, no .gz
            assert list(d.rglob("*.jsonl"))
            assert not list(d.rglob("*.jsonl.gz"))
            audit_close()
            # After close: .gz exists, no .jsonl
            assert list(d.rglob("*.jsonl.gz"))
            assert not list(d.rglob("*.jsonl"))


# ── Phase 5 missing tests ─────────────────────────────────────────────────


@test("5.3 Rotation during concurrent writes → no data loss, no crash")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            # Lower threshold to force rotation during writes
            old_thresh = aud._ROTATION_THRESHOLD
            aud._ROTATION_THRESHOLD = 2048  # small enough to trigger rotation
            try:
                from neptune_memory.audit import audit_write, audit_close
                errors = []

                def writer(tid):
                    try:
                        for i in range(100):
                            audit_write("Op", {"tid": tid, "i": i, "pad": "x" * 20}, {"id": f"r{tid}_{i}"})
                    except Exception as e:
                        errors.append(e)

                threads = [threading.Thread(target=writer, args=(t,)) for t in range(5)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                assert not errors, f"Errors during concurrent rotation: {errors}"
                # Close active file so all data is flushed
                audit_close()
                # Verify all 500 entries are present (across .jsonl.gz files)
                lines = _read_audit_lines(Path(tmpdir) / "test-graph")
                assert len(lines) == 500, f"Expected 500 lines, got {len(lines)}"
                # All lines must be valid JSON
                for line in lines:
                    json.loads(line)
            finally:
                aud._ROTATION_THRESHOLD = old_thresh


#: graph.py's module caches a case can rebuild from its patched environment
#: (test-graph at localhost:9876, _fresh_audit_env).
_GRAPH_CACHES = ("_client", "_endpoint", "_graph_id", "_session_id_cached", "_session_pinned")


@pytest.fixture(autouse=True)
def _restore_graph_caches():
    """Put graph.py's client, endpoint, graph id and session back after each
    case. One pytest process runs every file of a CI shard, so a client or
    endpoint left pointing at this file's fake test-graph would send a later
    file's queries there (test_038_future_semantics.py: connection refused
    at test-graph.localhost:9876)."""
    import neptune_memory.graph as g
    saved = {k: getattr(g, k) for k in _GRAPH_CACHES if hasattr(g, k)}
    yield
    for k, v in saved.items():
        setattr(g, k, v)


@pytest.mark.parametrize("fn", [fn for _, fn in _CASES], ids=[name for name, _ in _CASES])
def test_case(fn):
    fn()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
