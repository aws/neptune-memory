#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test suite for local audit log and replay.

Phases 1-5: Unit tests (no graph required)
Phase 6: Decorator integration (requires local container port 9876)
Phases 7-12: Replay integration (requires port 9876 + 9877)
"""
import gzip, json, os, sys, tempfile, threading, time
from pathlib import Path
from unittest.mock import patch

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)
sys.path.insert(0, _project)

# ── Helpers ───────────────────────────────────────────────────────────────

_counts = {"pass": 0, "fail": 0}

def test(name):
    def decorator(fn):
        try:
            fn()
            print(f"  ✓ {name}")
            _counts["pass"] += 1
        except Exception as e:
            import traceback
            print(f"  ✗ {name}: {e}")
            traceback.print_exc()
            _counts["fail"] += 1
    return decorator


def _fresh_audit_env(tmpdir):
    """Return env dict for isolated audit testing."""
    return {
        "NEPTUNE_MEMORY_AUDIT": "1",
        "NEPTUNE_MEMORY_AUDIT_DIR": str(tmpdir),
        "NEPTUNE_MEMORY_EPISODE_DIR": str(Path(tmpdir) / "ep"),
        "NEPTUNE_GRAPH_ID": "test-graph",
        "NEPTUNE_MEMORY_AGENT_NAME": "test-agent",
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:9876"),
    }


def _reset_audit_module():
    """Reset audit module globals between tests."""
    import neptune_memory.audit as aud
    import neptune_memory.graph as _graph
    with aud._audit_lock:
        if aud._audit_file:
            try:
                aud._audit_file.close()
            except Exception:
                pass
        aud._audit_file = None
        aud._audit_path_active = None
        aud._audit_seq = 0
    # Reset session cache so _get_session_id re-reads env
    _graph._session_id_cached = _graph._SESSION_UNRESOLVED
    # USI v10.1: no session env var; pin the in-process session.
    _graph.pin_session_id("s-test1234")
    # Reset client cache so endpoint URL is re-read from env
    _graph._client = None
    _graph._endpoint = None


def _read_audit_lines(base_dir):
    """Read all .jsonl lines from audit dir tree (recursive)."""
    lines = []
    d = Path(base_dir)
    if not d.exists():
        return lines
    for f in sorted(d.rglob("*.jsonl")):
        lines.extend(f.read_text().strip().splitlines())
    for f in sorted(d.rglob("*.jsonl.gz")):
        with gzip.open(f, "rt") as gz:
            lines.extend(gz.read().strip().splitlines())
    return lines


def _run_child(tmpdir, code, timeout=60):
    """Run code in a new python process with the test's audit folder and no AWS
    access. A hang there fails the test after timeout; a thread stuck in this
    process would keep the audit lock and hang every later test.

    The child gets a short list of variables from this process, and a HOME and
    episode-index socket in tmpdir: nothing that names the caller's project,
    episode-index daemon or runtime folder reaches it. It runs in a run folder
    in tmpdir with its session file, as bin/setup leaves one: an episode file
    is named by that session (USI)."""
    import subprocess
    from neptune_memory import session_identity
    run = Path(tmpdir) / "run"
    if not session_identity.read_session_id(run):
        run.mkdir(exist_ok=True)
        session_identity.write_session_file(run, "s-0000c41d0000")
    env = {k: os.environ[k] for k in ("PATH", "USER", "LANG", "LC_ALL", "PYTHONPATH")
           if k in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(p for p in (_project, env.get("PYTHONPATH")) if p)
    env.update(_fresh_audit_env(tmpdir))
    env.update({"HOME": str(Path(tmpdir) / "home"), "PYTHONDONTWRITEBYTECODE": "1",
                "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": str(Path(tmpdir) / "no-daemon.sock"),
                "AWS_EC2_METADATA_DISABLED": "true", "AWS_CONFIG_FILE": "/dev/null",
                "AWS_SHARED_CREDENTIALS_FILE": "/dev/null"})
    try:
        return subprocess.run([sys.executable, "-c", code], cwd=str(run), env=env,
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AssertionError(f"the child process hung for {timeout} s")


# A gzip writer for the child processes below: halfway through a compression it
# runs CALL_INSIDE once, the way a SIGTERM that arrives then runs the handler.
_WRITER_SHIM = '''
import gzip, types
import neptune_memory.audit as aud
_real_open = gzip.open
_called = []
class _Writer:
    def __init__(self, f): self.f = f
    def __enter__(self): return self
    def __exit__(self, *exc): return self.f.__exit__(*exc)
    def writelines(self, lines):
        lines = list(lines)
        self.f.writelines(lines[:len(lines) // 2])
        if not _called:
            _called.append(1)
            CALL_INSIDE()
        self.f.writelines(lines[len(lines) // 2:])
aud.gzip = types.SimpleNamespace(open=lambda *a, **k: _Writer(_real_open(*a, **k)))
'''


# ══════════════════════════════════════════════════════════════════════════
# PHASE 1: Audit Writer — Unit Tests
# ══════════════════════════════════════════════════════════════════════════
print("\n── Phase 1: Audit Writer ──")


@test("1.1 Single call produces JSONL with all fields")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("TaskCreate", {"title": "test"}, {"id": "task/T-1"}, dur_ms=42)
            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            assert len(lines) == 1
            entry = json.loads(lines[0])
            for field in ("$v", "ts", "seq", "op", "caller", "graph", "cwd", "req", "res", "dur_ms"):
                assert field in entry, f"Missing field: {field}"
            assert entry["op"] == "TaskCreate"
            assert entry["dur_ms"] == 42
            assert entry["$v"] == 1


@test("1.2 Entry is valid JSON")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Test", {"key": "val"}, {"id": "x"})
            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            json.loads(lines[0])  # should not raise


@test("1.3 NEPTUNE_MEMORY_AUDIT=0 disables writes")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        env["NEPTUNE_MEMORY_AUDIT"] = "0"
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("TaskCreate", {"title": "test"}, {"id": "x"})
            d = Path(tmpdir) / "test-graph"
            assert not d.exists() or not list(d.rglob("*.jsonl"))


@test("1.4 Sequential calls increment seq")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            for i in range(3):
                audit_write("Op", {"i": i}, {"id": f"x{i}"})
            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            seqs = [json.loads(l)["seq"] for l in lines]
            assert seqs == [1, 2, 3]


@test("1.5 Error entry has err field, no res")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("TaskCreate", {"title": "x"}, None, err="something broke")
            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            entry = json.loads(lines[0])
            assert "err" in entry
            assert "res" not in entry


@test("1.6 Redaction of secrets in req")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            # AKIA pattern is a known AWS key pattern
            audit_write("CreateEntity", {"body": "AKIAIOSFODNN7EXAMPLE_long_enough"}, {"id": "x"})
            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            entry = json.loads(lines[0])
            assert "AKIAIOSFODNN7EXAMPLE" not in entry["req"].get("body", "")


@test("1.9 graph field from NEPTUNE_GRAPH_ID")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        env["NEPTUNE_GRAPH_ID"] = "g-custom123"
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Op", {}, {"id": "x"})
            lines = _read_audit_lines(Path(tmpdir) / "g-custom123")
            entry = json.loads(lines[0])
            assert entry["graph"] == "g-custom123"


@test("1.11 cwd field matches os.getcwd()")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Op", {}, {"id": "x"})
            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            entry = json.loads(lines[0])
            assert entry["cwd"] == os.getcwd()


# ══════════════════════════════════════════════════════════════════════════
# PHASE 2: File Permissions and Security
# ══════════════════════════════════════════════════════════════════════════
print("\n── Phase 2: Permissions ──")


@test("2.1 Directory created with mode 0o700")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Op", {}, {"id": "x"})
            # Check that the graph-level dir has 0o700
            d = Path(tmpdir) / "test-graph"
            mode = d.stat().st_mode & 0o777
            assert mode == 0o700, f"Expected 0o700, got {oct(mode)}"


@test("2.2 File created with mode 0o600")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Op", {}, {"id": "x"})
            d = Path(tmpdir) / "test-graph"
            jsonl_files = list(d.rglob("*.jsonl"))
            assert jsonl_files
            mode = jsonl_files[0].stat().st_mode & 0o777
            assert mode == 0o600, f"Expected 0o600, got {oct(mode)}"


@test("2.3 Symlink at expected path is rejected")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            # Pre-create the full directory structure and a symlink where the file would go
            d = aud._resolve_dir("audit")
            target = d / "evil.txt"
            target.write_text("trap")
            expected = d / aud._filename()
            expected.symlink_to(target)
            from neptune_memory.audit import audit_write
            audit_write("Op", {}, {"id": "x"})
            # Should not have written through the symlink
            assert target.read_text() == "trap"


# ══════════════════════════════════════════════════════════════════════════
# PHASE 3: Rotation and Compression
# ══════════════════════════════════════════════════════════════════════════
print("\n── Phase 3: Rotation ──")


@test("3.1 Rotation creates .gz and removes .jsonl")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write, audit_close
            audit_write("Op", {"data": "x"}, {"id": "y"})
            audit_close()
            d = Path(tmpdir) / "test-graph"
            assert list(d.rglob("*.jsonl.gz"))
            assert not list(d.rglob("*.jsonl"))


@test("3.2 Compressed file is valid gzip with correct content")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write, audit_close
            audit_write("Op", {"key": "val"}, {"id": "z"})
            audit_close()
            d = Path(tmpdir) / "test-graph"
            gz_files = list(d.rglob("*.jsonl.gz"))
            with gzip.open(gz_files[0], "rt") as f:
                entry = json.loads(f.read().strip())
            assert entry["op"] == "Op"


def _age(path, seconds):
    """Set path's mtime `seconds` in the past."""
    t = time.time() - seconds
    os.utime(path, (t, t))


@test("3.4 _recover_partial cleans up old .gz.tmp files, not a running compression's")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            # Create a .gz.tmp (simulating interrupted rotation)
            old = d / "agent_s-x_999_1000.jsonl.gz.tmp"
            old.write_bytes(b"partial")
            _age(old, 2 * 3600)
            running = d / "agent_s-y_999_1000.jsonl.gz.tmp"
            running.write_bytes(b"in progress")
            from neptune_memory.audit import _recover_partial
            _recover_partial()
            assert not old.exists()
            assert running.exists()


@test("3.5 _recover_partial compresses orphaned .jsonl")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            # Create orphaned .jsonl (different PID), last written two days ago
            orphan = d / "agent_s-x_99999_1000.jsonl"
            orphan.write_text('{"$v":1,"op":"Test"}\n')
            _age(orphan, 2 * 86400)
            from neptune_memory.audit import _recover_partial
            _recover_partial()
            assert list(d.rglob("*.jsonl.gz"))
            assert not orphan.exists()


@test("3.5b _recover_partial leaves a .jsonl written in the last day alone")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            # A server from before the lock may still be writing to it
            live = d / "agent_s-live_1.jsonl"
            live.write_text('{"$v":1,"op":"Test"}\n')
            from neptune_memory.audit import _recover_partial
            _recover_partial()
            assert live.exists() and not list(d.rglob("*.jsonl.gz"))


@test("3.5c _recover_partial leaves a .jsonl a live writer holds")
def _():
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            held = d / "agent_s-held_1.jsonl"
            held.write_text('{"$v":1,"op":"Test"}\n')
            _age(held, 2 * 86400)  # an idle server, quiet for two days
            fd = os.open(str(held), os.O_WRONLY | os.O_APPEND)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                from neptune_memory.audit import _recover_partial
                _recover_partial()
                assert held.exists() and not list(d.rglob("*.jsonl.gz"))
            finally:
                os.close(fd)


@test("3.5d audit_write holds a lock on its file until it is closed")
def _():
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write
            audit_write("Op", {}, {"id": "x"})
            [path] = list((Path(tmpdir) / "test-graph").rglob("*.jsonl"))
            fd = os.open(str(path), os.O_RDONLY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = False
                except BlockingIOError:
                    locked = True
                assert locked, "the live audit file is not locked"
            finally:
                os.close(fd)


@test("3.5e Importing the module compresses no other file (hooks import it)")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir) / "test-graph"
        d.mkdir(parents=True)
        other = d / "agent_s-other_1.jsonl"
        other.write_text('{"$v":1,"op":"Test"}\n')
        _age(other, 2 * 86400)
        r = _run_child(tmpdir, "import neptune_memory.graph, neptune_memory.audit", timeout=120)
        assert r.returncode == 0, r.stderr[-500:]
        assert other.exists() and not list(d.rglob("*.jsonl.gz"))


@test("3.5f A second live writer of one file name writes a file of its own, at once")
def _():
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            shared = aud._audit_path()
            shared.write_text('{"$v":1,"op":"Other"}\n')
            # The other writer: a second open file holds the lock, as another
            # server with the same folder name and session id does.
            fd = os.open(str(shared), os.O_WRONLY | os.O_APPEND)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # A writer that waits for the lock would wait for ever: run it in
            # a thread, and release the lock below if it is stuck.
            th = threading.Thread(target=aud.audit_write, args=("Op", {}, {"id": "x"}),
                                  daemon=True)
            th.start()
            try:
                th.join(5)
                assert not th.is_alive(), "the second writer waited on the other writer's lock"
                own = shared.with_name(f"{shared.name[:-len('.jsonl')]}-p{os.getpid()}.jsonl")
                assert own.exists(), "the second writer appended to the other writer's file"
                assert '"op":"Op"' in own.read_text()
                assert shared.read_text() == '{"$v":1,"op":"Other"}\n'
            finally:
                os.close(fd)
                th.join(10)
            _reset_audit_module()


@test("3.5h A writer that finds both its file names locked writes nothing, at once")
def _():
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            shared = aud._audit_path()
            own = shared.with_name(f"{shared.name[:-len('.jsonl')]}-p{os.getpid()}.jsonl")
            fds = []
            for p in (shared, own):
                p.write_text('{"$v":1,"op":"Other"}\n')
                fds.append(os.open(str(p), os.O_WRONLY | os.O_APPEND))
                fcntl.flock(fds[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            th = threading.Thread(target=aud.audit_write, args=("Op", {}, {"id": "x"}),
                                  daemon=True)
            th.start()
            try:
                th.join(5)
                assert not th.is_alive(), "the writer waited on another writer's lock"
                assert aud._audit_file is None
                assert [p.read_text() for p in (shared, own)] == ['{"$v":1,"op":"Other"}\n'] * 2
            finally:
                for fd in fds:
                    os.close(fd)
                th.join(10)
            _reset_audit_module()


def _fcntl_without_locks():
    """A stand-in for the fcntl module on a file system without locks (some
    network file systems): flock raises ENOLCK."""
    import errno, fcntl, types

    def flock(fd, op):
        raise OSError(errno.ENOLCK, "No locks available")
    return types.SimpleNamespace(LOCK_SH=fcntl.LOCK_SH, LOCK_EX=fcntl.LOCK_EX,
                                 LOCK_NB=fcntl.LOCK_NB, LOCK_UN=fcntl.LOCK_UN, flock=flock)


@test("3.5i audit_write writes where there is no flock")
def _():
    for no_locks in (None, _fcntl_without_locks()):  # Windows; a network file system
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                import neptune_memory.audit as aud
                with patch.object(aud, "fcntl", no_locks):
                    aud.audit_write("Op", {}, {"id": "x"})
                    ops = [json.loads(line)["op"] for line in _read_audit_lines(tmpdir)]
                    assert ops == ["Op"], (no_locks, ops)
                _reset_audit_module()


@test("3.5g audit_write starts a new file when its file is deleted under it")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            aud.audit_write("First", {}, {"id": "1"})
            path = aud._audit_path_active
            # What an older NeptuneMemory's clean-up does to a live file.
            fd = os.open(str(path), os.O_RDWR | os.O_NOFOLLOW)
            try:
                assert aud._compress(path, fd)
            finally:
                os.close(fd)
            assert not path.exists()
            aud.audit_write("Second", {}, {"id": "2"})
            ops = [json.loads(line)["op"] for line in _read_audit_lines(tmpdir)]
            assert sorted(ops) == ["First", "Second"], f"the second entry went to the deleted file: {ops}"
            assert path.exists(), "no new live file"
            _reset_audit_module()


@test("3.5j _recover_partial leaves a legacy room file plain, so the room migration still reads it")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory import episodes
            d = episodes._resolve_dir()
            room = d / "ORG-0123abcd_ORG-0123abcd.jsonl"
            room.write_text('{"@id": "episode/E-00000001", "description": "post"}\n')
            session = d / "proj_s-0123456789ab.jsonl"
            session.write_text('{"@id": "episode/E-00000002"}\n')
            _age(room, 2 * 86400)
            _age(session, 2 * 86400)
            from neptune_memory.audit import _recover_partial
            _recover_partial()
            assert room.exists(), "the room file was compressed"
            assert not session.exists() and list(d.glob("proj_s-0123456789ab*.jsonl.gz"))
            posts = episodes.read_room_file_family(
                cwd=str(Path(tmpdir) / "ORG-0123abcd"), session_id="ORG-0123abcd")
            assert [p["@id"] for p in posts] == ["episode/E-00000001"], posts


@test("3.6 _recover_partial leaves this server's live audit file: its writer holds the lock")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            aud.audit_write("Op", {}, {"id": "x"})
            current = aud._audit_path_active
            _age(current, 2 * 86400)  # old, so only the writer's lock keeps it
            errors = aud._recover_partial()
            assert current.exists() and errors == [], errors  # not compressed
            _reset_audit_module()


@test("3.6b _recover_partial asks the graph for nothing")
def _():
    """Naming this server's own audit file asks the graph for the session,
    which can fail or wait at start (no credentials yet): the clean-up goes by
    the files' locks and ages alone, and still sweeps the episode folder."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            import neptune_memory.graph as graph
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            old_audit = d / "agent_s-other_1.jsonl"
            old_audit.write_text('{"$v":1,"op":"Test"}\n')
            ep = Path(tmpdir) / "ep" / "test-graph"
            ep.mkdir(parents=True)
            old_episode = ep / "proj_s-other.jsonl"
            old_episode.write_text('{"id":"e1"}\n')
            for f in (old_audit, old_episode):
                _age(f, 2 * 86400)

            def no_graph(*a, **k):
                raise RuntimeError("the graph did not answer")

            with patch.object(aud, "_filename", no_graph), \
                    patch.object(graph, "_get_session_id", no_graph), \
                    patch.object(graph, "_get_client", no_graph):
                errors = aud._recover_partial()
            assert errors == [], errors
            assert not old_audit.exists() and list(d.glob("*.jsonl.gz"))
            assert not old_episode.exists() and list(ep.glob("*.jsonl.gz"))


@test("3.7 Rotation triggers at >10MB")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            # Lower threshold for test speed
            old_thresh = aud._ROTATION_THRESHOLD
            aud._ROTATION_THRESHOLD = 1024  # 1KB
            try:
                from neptune_memory.audit import audit_write
                for i in range(50):
                    audit_write("Op", {"data": "x" * 100}, {"id": f"y{i}"})
                d = Path(tmpdir) / "test-graph"
                assert list(d.rglob("*.jsonl.gz"))
            finally:
                aud._ROTATION_THRESHOLD = old_thresh


@test("3.8 A project folder name with a dot keeps the session in the archive name")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = {**_fresh_audit_env(tmpdir), "NEPTUNE_MEMORY_PROJECT_DIR": "/srv/foo.github.io"}
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            aud.audit_write("Op", {}, {"id": "x"})
            aud.audit_close()
            names = [p.name for p in (Path(tmpdir) / "test-graph").rglob("*.jsonl.gz")]
            assert names == ["foo.github.io_s-test1234.jsonl.gz"], names


def _stand_in_fcntl(flock):
    """A stand-in for the fcntl module whose flock is the one given."""
    import fcntl, types
    return types.SimpleNamespace(LOCK_SH=fcntl.LOCK_SH, LOCK_EX=fcntl.LOCK_EX,
                                 LOCK_NB=fcntl.LOCK_NB, LOCK_UN=fcntl.LOCK_UN, flock=flock)


def _nfs_flock(fd, op):
    """flock as NFS takes it, as an fcntl() lock: an exclusive one needs a
    file open for writing (flock(2)), else EBADF."""
    import errno, fcntl
    if op & fcntl.LOCK_EX and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
        raise OSError(errno.EBADF, "Bad file descriptor")
    return fcntl.flock(fd, op)


@test("3.9 A file put at the path after the orphan check is neither archived nor deleted")
def _():
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            orphan, moved, secret = d / "agent_s-x_1.jsonl", d / "moved", Path(tmpdir) / "secret"
            orphan.write_text('{"$v":1,"op":"Test"}\n')
            secret.write_text("not for the archive\n")
            _age(orphan, 2 * 86400)

            def swap_after_lock(fd, op):
                fcntl.flock(fd, op)
                os.rename(orphan, moved)  # the checked file goes; a symlink takes its name
                orphan.symlink_to(secret)

            with patch.object(aud, "fcntl", _stand_in_fcntl(swap_after_lock)):
                aud._recover_partial()
            for archive in d.glob("*.jsonl.gz"):
                with gzip.open(archive, "rt") as f:
                    assert "not for the archive" not in f.read(), "the symlink was followed"
            assert moved.read_text() == '{"$v":1,"op":"Test"}\n'
            assert orphan.is_symlink() and secret.read_text() == "not for the archive\n"


@test("3.9b _compress reads the file it has open, even when the path changes after its check")
def _():
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        import neptune_memory.audit as aud
        d = Path(tmpdir)
        path, secret = d / "a_s-1.jsonl", d / "secret"
        path.write_text('{"op":"mine"}\n')
        secret.write_text("not for the archive\n")
        fd = os.open(str(path), os.O_RDWR | os.O_NOFOLLOW)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # as a caller holds it
        real_names, swapped = aud._names, []

        def names(p, st):
            ok = real_names(p, st)
            if not swapped:  # the path changes just after _compress checked it
                swapped.append(1)
                os.rename(path, d / "moved")
                path.symlink_to(secret)
            return ok

        try:
            with patch.object(aud, "_names", names):
                assert aud._compress(path, fd)
        finally:
            os.close(fd)
        [archive] = d.glob("*.jsonl.gz")
        with gzip.open(archive, "rt") as f:
            assert f.read() == '{"op":"mine"}\n'
        assert path.is_symlink(), "a path that names another file now was deleted"
        assert secret.read_text() == "not for the archive\n"


@test("3.10 A .gz.tmp planted at the old fixed name is not written through")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            aud.audit_write("Op", {}, {"id": "x"})
            path = aud._audit_path_active
            target = Path(tmpdir) / "target"
            target.write_text("keep")
            planted = path.with_name(path.name + ".gz.tmp")  # {name}.jsonl.gz.tmp
            planted.symlink_to(target)
            aud.audit_close()
            assert target.read_bytes() == b"keep", "the compression wrote through the symlink"
            assert planted.is_symlink()
            archive = path.with_name(path.name + ".gz")
            assert archive.is_file() and not archive.is_symlink()
            with gzip.open(archive, "rt") as f:
                assert json.loads(f.read())["op"] == "Op"


@test("3.11 Two compressions that pick one archive name keep both archives")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            aud.audit_write("Op", {}, {"id": "x"})
            path = aud._audit_path_active
            name = str(path.with_name(path.name + ".gz"))  # {name}.jsonl.gz, free when picked
            real_link, real_rename, planted = os.link, os.rename, []

            def other_compression(dst):
                if not planted and os.fspath(dst) == name:
                    planted.append(1)
                    with gzip.open(name, "wt") as f:  # its archive takes the name first
                        f.write('{"op":"Other"}\n')

            def link(src, dst, *a, **k):
                other_compression(dst)
                return real_link(src, dst, *a, **k)

            def rename(src, dst, *a, **k):
                other_compression(dst)
                return real_rename(src, dst, *a, **k)

            with patch("os.link", link), patch("os.rename", rename):
                aud.audit_close()
            assert planted, "the archive was not named"
            ops = sorted(json.loads(line)["op"] for line in _read_audit_lines(tmpdir))
            assert ops == ["Op", "Other"], f"an archive was replaced: {ops}"


@test("3.12 _recover_partial also compresses an old episode file, not a young or a held one")
def _():
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        # The audit folder beside the episode folder, not above it.
        env = {**_fresh_audit_env(tmpdir), "NEPTUNE_MEMORY_AUDIT_DIR": str(Path(tmpdir) / "audit")}
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            d = Path(tmpdir) / "ep" / "test-graph" / "u" / "h" / "2026-10-01"
            d.mkdir(parents=True)
            old, young, held = (d / f"p_s-{n}.jsonl" for n in ("old", "young", "held"))
            for p in (old, young, held):
                p.write_text(json.dumps({"id": p.stem}) + "\n")
            _age(old, 2 * 86400)   # a Stop killed before its close, two days ago
            _age(held, 2 * 86400)
            fd = os.open(str(held), os.O_RDWR)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # an append in progress
            try:
                errors = aud._recover_partial()
            finally:
                os.close(fd)
            assert not old.exists(), "the old episode file was not compressed"
            assert young.exists() and held.exists()
            assert [p.name for p in d.glob("*.jsonl.gz")] == ["p_s-old.jsonl.gz"]
            assert errors == [], errors


@test("3.13 _recover_partial takes its lock on NFS, and leaves a file whose lock cannot be had")
def _():
    """Where the file system takes no locks, nothing would keep another
    server's clean-up from compressing the file at the same time (two
    archives, every line twice), so it is left as it is."""
    for stand_in in (_stand_in_fcntl(_nfs_flock), _fcntl_without_locks()):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                import neptune_memory.audit as aud
                d = Path(tmpdir) / "test-graph"
                d.mkdir(parents=True)
                orphan = d / "agent_s-x_1.jsonl"
                orphan.write_text('{"$v":1,"op":"Test"}\n')
                _age(orphan, 2 * 86400)
                with patch.object(aud, "fcntl", stand_in):
                    errors = aud._recover_partial()
                if stand_in.flock is _nfs_flock:
                    assert not orphan.exists() and list(d.glob("*.jsonl.gz")), \
                        "not compressed on NFS"
                else:
                    assert orphan.exists() and not list(d.glob("*.jsonl.gz")), \
                        "compressed with no lock"
                assert errors == [], errors


@test("3.13b A lock that an NFS server refuses with EACCES is a live writer's")
def _():
    import errno, fcntl
    held = set()

    def refused(fd, op):  # some NFS servers give EACCES for a conflicting lock
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) in held:
            raise OSError(errno.EACCES, "Permission denied")
        return fcntl.flock(fd, op)

    def hold(path):
        st = os.stat(path)
        held.add((st.st_dev, st.st_ino))

    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            orphan = d / "agent_s-x_1.jsonl"
            orphan.write_text('{"$v":1,"op":"Test"}\n')
            _age(orphan, 2 * 86400)
            hold(orphan)
            shared = aud._audit_path()
            shared.write_text('{"$v":1,"op":"Other"}\n')
            hold(shared)
            with patch.object(aud, "fcntl", _stand_in_fcntl(refused)):
                aud._recover_partial()
                assert orphan.exists() and not list(d.rglob("*.jsonl.gz"))
                # A second live writer of one name writes a file of its own.
                aud.audit_write("Op", {}, {"id": "x"})
                own = shared.with_name(f"{shared.name[:-len('.jsonl')]}-p{os.getpid()}.jsonl")
                assert aud._audit_path_active == own, aud._audit_path_active
            assert shared.read_text() == '{"$v":1,"op":"Other"}\n'
            _reset_audit_module()


@test("3.14 bin/mcp-server cleans up on a thread, and the errors are printed")
def _():
    import io
    from contextlib import redirect_stderr
    src = Path(_project, "bin", "mcp-server").read_text()
    assert "start_recovery()" in src and "_recover_partial()" not in src, \
        "bin/mcp-server cleans up before it answers the MCP handshake"
    import neptune_memory.audit as aud
    release = threading.Event()

    def stopped(stop=None):
        release.wait(10)
        raise OSError("disk gone")

    buf = io.StringIO()
    with patch.object(aud, "_recover_partial", stopped), redirect_stderr(buf):
        thread = aud.start_recovery()
        assert thread.daemon and thread.is_alive(), "start_recovery waited for the clean-up"
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    assert "the clean-up of old audit and episode files stopped: OSError: disk gone" \
        in buf.getvalue(), buf.getvalue()
    # Files it cannot clean up are counted, and the first error shown.
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            target = Path(tmpdir) / "target"
            target.write_text("keep")
            (d / "agent_s-x_1.jsonl").symlink_to(target)  # O_NOFOLLOW refuses it
            buf = io.StringIO()
            with redirect_stderr(buf):
                thread = aud.start_recovery()
                thread.join(10)
            assert "1 old audit or episode file(s) were not cleaned up" in buf.getvalue(), \
                buf.getvalue()
            assert target.read_text() == "keep"


@test("3.15 A clean-up the exit stops leaves its file whole; the exit waits for its last step")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            d = Path(tmpdir) / "test-graph"
            d.mkdir(parents=True)
            orphan = d / "agent_s-x_1.jsonl"
            orphan.write_text('{"$v":1,"op":"Test"}\n')
            _age(orphan, 2 * 86400)
            stop = threading.Event()
            stop.set()
            aud._compress_orphan(orphan, time.time() - 86400, stop)
            assert [p.name for p in d.iterdir()] == [orphan.name], list(d.iterdir())
            # A clean-up between naming its archive and deleting the .jsonl:
            # audit_close, which the exit runs, waits for it.
            inside, go_on, real_link = threading.Event(), threading.Event(), os.link

            def link(src, dst, *a, **k):
                out = real_link(src, dst, *a, **k)
                inside.set()
                go_on.wait(10)
                return out

            with patch("os.link", link):
                cleanup = threading.Thread(target=aud._compress_orphan, daemon=True,
                                           args=(orphan, time.time() - 86400, threading.Event()))
                cleanup.start()
                assert inside.wait(10), "the clean-up did not reach its archive's name"
                closer = threading.Thread(target=aud.audit_close, daemon=True)
                closer.start()
                closer.join(0.3)
                waited = closer.is_alive()
                go_on.set()
                cleanup.join(10)
                closer.join(10)
            assert waited, "audit_close did not wait for the clean-up's last step"
            assert not closer.is_alive() and not cleanup.is_alive()
            assert [p.name for p in d.iterdir()] == [orphan.name + ".gz"], list(d.iterdir())


# ══════════════════════════════════════════════════════════════════════════
# PHASE 4: Session Lifecycle
# ══════════════════════════════════════════════════════════════════════════
print("\n── Phase 4: Session Lifecycle ──")


@test("4.2 audit_close called twice is safe")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write, audit_close
            audit_write("Op", {}, {"id": "x"})
            audit_close()
            audit_close()  # should not raise


@test("4.2b audit_close from a signal handler while the lock is held returns")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        # SIGTERM's handler runs audit_close() on the thread that may be inside
        # audit_write() holding the lock. Run in a child: if this hangs, the
        # stuck thread holds the lock and the child is killed, not this file.
        r = _run_child(tmpdir, '''
import os, threading
import neptune_memory.audit as aud
aud.audit_write("Op", {}, {"id": "x"})
def close_inside_write():
    with aud._audit_lock:
        aud.audit_close()
th = threading.Thread(target=close_inside_write, daemon=True)
th.start()
th.join(10)
os._exit(1 if th.is_alive() else 0)
''')
        assert r.returncode == 0, "audit_close() hung on the audit lock " + r.stderr[-300:]
        assert list((Path(tmpdir) / "test-graph").rglob("*.jsonl.gz"))


# Runs CALL_INSIDE once, after a compression put its archive in place and
# before it deletes the .jsonl: a second compression of the file then makes a
# second archive.
_AFTER_ARCHIVE_SHIM = '''
import os
import neptune_memory.audit as aud
_real_link = os.link
_called = []
def _link(src, dst, *a, **k):
    out = _real_link(src, dst, *a, **k)
    if os.fspath(src).endswith(".jsonl.gz.tmp") and not _called:
        _called.append(1)
        CALL_INSIDE()
    return out
os.link = _link
'''


@test("4.2c The audit_close a SIGTERM runs during audit_close's compression leaves one whole archive")
def _():
    for shim in (_WRITER_SHIM, _AFTER_ARCHIVE_SHIM):  # while it writes; after the archive
        with tempfile.TemporaryDirectory() as tmpdir:
            r = _run_child(tmpdir, shim.replace("CALL_INSIDE()", "aud.audit_close()") + '''
for i in range(50):
    aud.audit_write("Op", {"i": i}, {"id": str(i)})
aud.audit_close()
print(len(_called))
''')
            assert r.returncode == 0, r.stderr[-500:]
            assert r.stdout.strip() == "1", "the SIGTERM was not sent"
            d = Path(tmpdir) / "test-graph"
            archives = list(d.rglob("*.jsonl.gz"))
            assert len(archives) == 1 and not list(d.rglob("*.jsonl")), list(d.rglob("*"))
            with gzip.open(archives[0], "rt") as gz:
                assert len(gz.read().splitlines()) == 50


@test("4.2d A SIGTERM during a rotation stops the server and keeps the entries")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        r = _run_child(tmpdir, _WRITER_SHIM.replace("CALL_INSIDE()", "aud._sigterm_handler()") + '''
import os
aud.audit_write("Op", {"i": 0}, {"id": "0"})
aud._ROTATION_THRESHOLD = 0  # the next write rotates
try:
    aud.audit_write("Op", {"i": 1}, {"id": "1"})
except SystemExit:
    os._exit(7)  # the SIGTERM reached the caller
os._exit(0)
''')
        assert r.returncode == 7, f"the SIGTERM was swallowed (rc {r.returncode}) " + r.stderr[-300:]
        # The compression did not finish, so the .jsonl stays for a later recovery.
        d = Path(tmpdir) / "test-graph"
        kept = [l for p in d.rglob("*.jsonl") for l in p.read_text().splitlines()]
        assert len(kept) == 2, list(d.rglob("*"))


@test("4.2e A SIGTERM during episode_close's compression does not compress twice")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        r = _run_child(tmpdir, '''
import neptune_memory.audit as aud
from neptune_memory import episodes
episodes.episode_write({"id": "e1"})
real, calls = aud._compress, []
def compress(*args, **kwargs):
    calls.append(args[0])
    if len(calls) == 1:
        aud.episode_close()  # what SIGTERM's handler runs
    return real(*args, **kwargs)
aud._compress = compress
aud.episode_close()
print(len(calls))
''')
        assert r.returncode == 0, r.stderr[-300:]
        assert r.stdout.strip() == "1", f"compressed {r.stdout.strip()} times"
        ep = Path(tmpdir) / "ep"
        archives = list(ep.rglob("*.jsonl.gz"))
        assert len(archives) == 1 and not list(ep.rglob("*.jsonl")), list(ep.rglob("*"))
        with gzip.open(archives[0], "rt") as gz:
            assert [json.loads(line)["id"] for line in gz] == ["e1"]


@test("4.2e2 ... and where flock does not work the close compresses nothing, so none twice")
def _():
    # Without a lock nothing keeps another session's append out of a file
    # that is being compressed and deleted: the startup recovery compresses
    # it once it is a day old (4.2i).
    with tempfile.TemporaryDirectory() as tmpdir:
        r = _run_child(tmpdir, '''
import neptune_memory.audit as aud
from neptune_memory import episodes
episodes.episode_write({"id": "e1"})
aud.fcntl = None
real, calls = aud._compress, []
def compress(*args, **kwargs):
    calls.append(args[0])
    if len(calls) == 1:
        aud.episode_close()  # what SIGTERM's handler runs
    return real(*args, **kwargs)
aud._compress = compress
aud.episode_close()
print(len(calls), len(episodes._written))
''')
        assert r.returncode == 0, r.stderr[-300:]
        assert r.stdout.strip() == "0 1", f"compressions, files still listed: {r.stdout.strip()}"
        ep = Path(tmpdir) / "ep"
        assert not list(ep.rglob("*.jsonl.gz")), list(ep.rglob("*"))
        [kept] = list(ep.rglob("*.jsonl"))
        assert [json.loads(line)["id"] for line in kept.read_text().splitlines()] == ["e1"]


def _episode_ids(ep_dir):
    """The episode ids in the .jsonl and .jsonl.gz files under ep_dir."""
    ids = []
    for p in Path(ep_dir).rglob("*.jsonl*"):
        opener = gzip.open if p.name.endswith(".gz") else open
        with opener(p, "rt") as f:
            ids += [json.loads(line)["id"] for line in f if line.strip()]
    return sorted(ids)


@test("4.2f An episode written during another session's compression goes to a new file")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        r = _run_child(tmpdir, _WRITER_SHIM.replace("CALL_INSIDE()", "start_writer()") + '''
import fcntl, os, threading
from neptune_memory.episodes import episode_write
episode_write({"id": "e1"})
writer = threading.Thread(target=episode_write, args=({"id": "e2"},))
at_lock = threading.Event()
_real_flock = fcntl.flock
def _flock(fd, op):
    if threading.current_thread() is writer:
        at_lock.set()  # the writer has the shared file open
    return _real_flock(fd, op)
fcntl.flock = _flock
def start_writer():
    # Another session's Stop appends while this one compresses the shared file.
    writer.start()
    if not at_lock.wait(10):
        os._exit(3)
aud.episode_close()
writer.join(10)
''')
        assert r.returncode != 3, "the writer did not reach the lock during the compression"
        assert r.returncode == 0, r.stderr[-300:]
        ids = _episode_ids(Path(tmpdir) / "ep")
        assert ids == ["e1", "e2"], f"episodes kept: {ids}"


@test("4.2f2 A real SIGTERM between the archive's rename and the .jsonl's delete leaves one archive")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        r = _run_child(tmpdir, "import os, signal\n" + _AFTER_ARCHIVE_SHIM.replace(
            "CALL_INSIDE()", "os.kill(os.getpid(), signal.SIGTERM)") + '''
from neptune_memory import episodes
episodes.episode_write({"id": "e1"})
aud.episode_close()  # what hooks/stop runs at its end
print("not ended by the SIGTERM")
''')
        assert r.returncode == 0, r.stderr[-300:]
        assert "not ended" not in r.stdout, "the SIGTERM did not end the process"
        ep = Path(tmpdir) / "ep"
        archives = sorted(p.name for p in ep.rglob("*.jsonl.gz"))
        assert len(archives) == 1 and not list(ep.rglob("*.jsonl")), archives
        assert _episode_ids(ep) == ["e1"]


@test("4.2f3 An append after one that stopped part-way starts on a new line")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        r = _run_child(tmpdir, '''
from neptune_memory import episodes
episodes.episode_write({"id": "e1"})
with open(episodes._written[0], "a") as f:
    f.write('{"id": "e2", "dcterms:descr')  # what a write cut short (disk full) leaves
episodes.episode_write({"id": "e3"})
''')
        assert r.returncode == 0, r.stderr[-300:]
        [path] = list((Path(tmpdir) / "ep").rglob("*.jsonl*"))  # the child closes no file
        with (gzip.open if path.name.endswith(".gz") else open)(path, "rt") as f:
            lines = f.read().splitlines()
        ids = []
        for line in lines:
            try:
                ids.append(json.loads(line)["id"])
            except ValueError:
                pass  # the cut line, which readers skip
        assert ids == ["e1", "e3"], lines


@test("4.2f4 A line cut inside a character costs only that line, in every reader")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        r = _run_child(tmpdir, '''
from neptune_memory import episodes
episodes.episode_write({"id": "e1"})
with open(episodes._written[0], "ab") as f:  # a write cut inside a dash (U+2014)
    f.write('{"id": "e2", "dcterms:description": "a \\u2014'.encode()[:-1])
episodes.episode_write({"id": "e3"})
''')
        assert r.returncode == 0, r.stderr[-300:]
        [path] = list((Path(tmpdir) / "ep").rglob("*.jsonl*"))
        assert path.name.endswith(".jsonl"), path.name
        gz = Path(tmpdir) / "archive.jsonl.gz"  # the same lines, as an archive
        with open(path, "rb") as src, gzip.open(gz, "wb") as dst:
            dst.write(src.read())
        from neptune_memory import episodes
        from neptune_memory.episode_index import daemon
        for p, read in ((path, episodes._read_jsonl_safe), (gz, episodes._read_gz_safe)):
            assert [d["id"] for d in read(p)] == ["e1", "e3"], p.name
            assert [d["id"] for d in daemon._read_jsonl(str(p))] == ["e1", "e3"], p.name


@test("4.2g episode_close leaves an empty episode file alone")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            from neptune_memory import episodes
            path = aud._resolve_dir("episodes") / aud._filename()
            path.write_text("")
            episodes._written[:] = [path]  # as episode_write lists it
            aud.episode_close()
            assert path.exists() and not list((Path(tmpdir) / "ep").rglob("*.gz"))


@test("4.2h An episode append whose file is compressed while it waits writes a file of its own")
def _():
    """In a burst of Stops of one folder, each new shared file can be
    compressed again before this append gets its lock: waiting in line again
    on every new file can last until the append gives up, and the turn is
    lost. After one such compression the append goes to {name}-p{pid}.jsonl."""
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            from neptune_memory import episodes
            episodes._written[:] = []
            path = episodes._resolve_dir() / episodes._filename()
            real_flock, deleted = fcntl.flock, []

            def compressed_before_the_lock(fd, op):
                # another session's episode_close, each time the shared file
                # is about to be locked
                if path.exists() and os.fstat(fd).st_ino == path.stat().st_ino:
                    deleted.append(1)
                    path.unlink()
                return real_flock(fd, op)

            with patch("fcntl.flock", compressed_before_the_lock):
                episodes.episode_write({"id": "e1"})
            own = path.with_name(f"{path.name[:-len('.jsonl')]}-p{os.getpid()}.jsonl")
            assert deleted == [1] and own.exists() and not path.exists()
            assert [json.loads(l)["id"] for l in own.read_text().splitlines()] == ["e1"]
            assert episodes._written == [own]
            episodes._written[:] = []


@test("4.2i Where there is no flock, episodes are written and kept; without fcntl the clean-up compresses them a day later")
def _():
    no_locks = _fcntl_without_locks()
    for stand_in in (None, no_locks):  # Windows; a network file system
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                import neptune_memory.audit as aud
                from neptune_memory import episodes
                episodes._written[:] = []
                with patch("fcntl.flock", no_locks.flock):  # episode_write imports fcntl itself
                    episodes.episode_write({"id": "e1"})
                [path] = episodes._written
                with patch.object(aud, "fcntl", stand_in):
                    aud.episode_close()
                    assert path.exists() and episodes._written == [path], \
                        f"compressed at close with fcntl={stand_in}"
                    _age(path, 2 * 86400)
                    errors = aud._recover_partial()
                ep = Path(tmpdir) / "ep"
                if stand_in is None:  # no fcntl at all: the age alone tells
                    assert len(list(ep.rglob("*.jsonl.gz"))) == 1 and not list(ep.rglob("*.jsonl"))
                else:  # no lock can be had: another clean-up could compress it too
                    assert path.exists() and not list(ep.rglob("*.jsonl.gz"))
                assert _episode_ids(ep) == ["e1"] and errors == [], errors
                episodes._written[:] = []


@test("4.2j episode_close does not wait long for an append in progress")
def _():
    import fcntl
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            from neptune_memory import episodes
            path = aud._resolve_dir("episodes") / aud._filename()
            path.write_text('{"id":"e1"}\n')
            episodes._written[:] = [path]  # as episode_write lists it
            fd = os.open(str(path), os.O_WRONLY | os.O_APPEND)
            fcntl.flock(fd, fcntl.LOCK_EX)  # an append in progress
            th = threading.Thread(target=aud.episode_close, daemon=True)
            th.start()
            try:
                th.join(5)
                assert not th.is_alive(), "episode_close waited for the append"
                assert path.exists() and not list((Path(tmpdir) / "ep").rglob("*.gz"))
                assert episodes._written == [path], "the busy file left the list"
            finally:
                os.close(fd)
                th.join(10)


@test("4.2j2 episode_close takes an NFS server's EACCES for a held lock")
def _():
    import errno

    def refused(fd, op):  # some NFS servers give EACCES for a conflicting lock
        raise OSError(errno.EACCES, "Permission denied")

    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            from neptune_memory import episodes
            episodes._written[:] = []
            episodes.episode_write({"id": "e1"})
            [path] = episodes._written
            with patch.object(aud, "_EPISODE_LOCK_WAIT", 0.05), \
                 patch.object(aud, "fcntl", _stand_in_fcntl(refused)):
                aud.episode_close()
            assert path.exists() and episodes._written == [path], "compressed under a held lock"
            episodes._written[:] = []


@test("4.2j3 An append that cannot get the episode file's lock in time writes a file of its own")
def _():
    import errno, fcntl
    for holder in ("a lock", "EACCES"):  # a close that hangs; an NFS server's refusal
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            with patch.dict(os.environ, env, clear=False):
                from neptune_memory import episodes
                episodes._written[:] = []
                shared = episodes._resolve_dir() / episodes._filename()
                shared.write_text('{"id":"other"}\n')
                fd = os.open(str(shared), os.O_RDWR)
                real_flock = fcntl.flock

                def refused(f, op):
                    if os.fstat(f).st_ino == os.fstat(fd).st_ino:  # the shared file only
                        raise OSError(errno.EACCES, "Permission denied")
                    return real_flock(f, op)

                if holder == "a lock":
                    fcntl.flock(fd, fcntl.LOCK_EX)
                writer = threading.Thread(target=episodes.episode_write, args=({"id": "e1"},),
                                          daemon=True)
                try:
                    with patch.object(episodes, "_APPEND_LOCK_WAIT", 0.2, create=True), \
                         patch("fcntl.flock", refused if holder == "EACCES" else real_flock):
                        writer.start()
                        writer.join(5)
                        assert not writer.is_alive(), f"the append waited for {holder}"
                    own = shared.with_name(f"{shared.name[:-len('.jsonl')]}-p{os.getpid()}.jsonl")
                    assert own.exists(), f"{holder}: the line went to the shared file"
                    assert [json.loads(l)["id"] for l in own.read_text().splitlines()] == ["e1"]
                    assert shared.read_text() == '{"id":"other"}\n'
                    assert episodes._written == [own], episodes._written
                finally:
                    os.close(fd)
                    if writer.ident is not None:
                        writer.join(10)
                episodes._written[:] = []


@test("4.2j4 Episodes have one writer and one close, and both take the file's lock")
def _():
    import neptune_memory.audit as aud
    from neptune_memory import episodes
    assert not hasattr(aud, "episode_write"), "audit.episode_write appends with no lock"
    assert not hasattr(episodes, "episode_close"), "episodes.episode_close compresses with no lock"


@test("4.2k A SIGTERM during an episode append ends the process")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        # The handler runs episode_close on the thread whose append holds the
        # lock. In a child: if that hangs, the child is killed, not this file.
        r = _run_child(tmpdir, '''
import os
import neptune_memory.audit as aud
from neptune_memory import episodes
_real_fsync, _sent = os.fsync, []
def _fsync(fd):
    _real_fsync(fd)
    if not _sent:
        _sent.append(1)
        aud._sigterm_handler()  # the SIGTERM arrives during the append
os.fsync = _fsync
episodes.episode_write({"id": "e1"})
os._exit(3)  # not reached: the handler exits
''', timeout=20)
        assert r.returncode == 0, f"rc {r.returncode}: " + r.stderr[-300:]
        assert _episode_ids(Path(tmpdir) / "ep") == ["e1"]


@test("4.2l episode_close gets its lock on NFS")
def _():
    import errno, fcntl, types
    refused = []

    def nfs_flock(fd, op):
        # NFS takes flock() as an fcntl() lock: an exclusive one needs a file
        # open for writing (flock(2)), else EBADF.
        if op & fcntl.LOCK_EX and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            refused.append(op)
            raise OSError(errno.EBADF, "Bad file descriptor")
        return fcntl.flock(fd, op)

    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            import neptune_memory.audit as aud
            from neptune_memory import episodes
            episodes.episode_write({"id": "e1"})
            nfs = types.SimpleNamespace(LOCK_SH=fcntl.LOCK_SH, LOCK_EX=fcntl.LOCK_EX,
                                        LOCK_NB=fcntl.LOCK_NB, LOCK_UN=fcntl.LOCK_UN,
                                        flock=nfs_flock)
            with patch.object(aud, "fcntl", nfs):
                aud.episode_close()
            assert refused == [], "the lock was taken on a file open for reading only"
            assert _episode_ids(Path(tmpdir) / "ep") == ["e1"]


@test("4.2m episode_close compresses the file the process wrote, with no graph id or graph client")
def _():
    # A local-only Stop: the hook pins the folder's session and has no graph
    # id. episode_close must not ask the graph for the file name.
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            for name in ("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL"):
                del os.environ[name]
            _reset_audit_module()
            import neptune_memory.audit as aud
            import neptune_memory.graph as graph
            from neptune_memory import episodes
            graph.pin_session_id("s-local123")  # what the Stop pins
            with patch.object(graph, "_graph_id", None):  # as in a new process
                episodes.episode_write({"id": "e1"})
                aud.episode_close()
            ep = Path(tmpdir) / "ep"
            assert [p.name.split(".")[0].rsplit("_", 1)[-1]
                    for p in ep.rglob("*.jsonl.gz")] == ["s-local123"], list(ep.rglob("*"))
            assert not list(ep.rglob("*.jsonl")), list(ep.rglob("*.jsonl"))
            assert graph._client is None, "episode_close built a graph client to name a local file"


@test("4.3 audit_close with no active file is safe")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_close
            audit_close()  # no file ever opened


# ══════════════════════════════════════════════════════════════════════════
# PHASE 5: Thread Safety
# ══════════════════════════════════════════════════════════════════════════
print("\n── Phase 5: Thread Safety ──")


@test("5.1 Concurrent writes produce valid JSON lines")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write

            def writer(tid):
                for i in range(100):
                    audit_write("Op", {"tid": tid, "i": i}, {"id": f"x{tid}_{i}"})

            threads = [threading.Thread(target=writer, args=(t,)) for t in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            assert len(lines) == 1000
            for line in lines:
                json.loads(line)  # all must be valid JSON


@test("5.2 Concurrent writes produce unique monotonic seq")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        env = _fresh_audit_env(tmpdir)
        with patch.dict(os.environ, env, clear=False):
            _reset_audit_module()
            from neptune_memory.audit import audit_write

            def writer(tid):
                for i in range(50):
                    audit_write("Op", {"tid": tid}, {"id": f"x{tid}_{i}"})

            threads = [threading.Thread(target=writer, args=(t,)) for t in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            lines = _read_audit_lines(Path(tmpdir) / "test-graph")
            seqs = sorted(json.loads(l)["seq"] for l in lines)
            assert seqs == list(range(1, 251))  # no gaps, no duplicates


# ══════════════════════════════════════════════════════════════════════════
# PHASE 6: Decorator Integration (requires graph)
# ══════════════════════════════════════════════════════════════════════════

_has_graph = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "").startswith("http://localhost")

if _has_graph:
    print("\n── Phase 6: Decorator Integration ──")

    from test.harness import _preamble, _clear
    import neptune_memory.server as _server

    @test("6.1 TaskCreate produces audit entry")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            env["NEPTUNE_GRAPH_ID"] = os.environ["NEPTUNE_GRAPH_ID"]
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                _aud_scope = json.loads(_server.ScopeCreate(
                    name="test-scope-091-audit", kind="project", echo=False, validate=True))
                _aud_scope_id = _aud_scope["id"]
                result = _server.TaskCreate(title="audit test task", priority="low", echo=False, validate=True,
                                            scope_id=_aud_scope_id)
                lines = _read_audit_lines(Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"])
                assert len(lines) >= 1
                # Filter to the TaskCreate entry (ScopeCreate also produces one)
                tc_entries = [json.loads(l) for l in lines if '"TaskCreate"' in l]
                assert tc_entries, f"No TaskCreate audit entry found in {len(lines)} lines"
                entry = tc_entries[0]
                assert entry["op"] == "TaskCreate"
                assert entry["req"]["title"] == "audit test task"
                assert "id" in entry.get("res", {})

    @test("6.2 IBISCreateIssue produces audit entry")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            env["NEPTUNE_GRAPH_ID"] = os.environ["NEPTUNE_GRAPH_ID"]
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                _server.IBISCreateIssue(text="test issue?", echo=False, validate=True)
                lines = _read_audit_lines(Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"])
                entry = json.loads(lines[0])
                assert entry["op"] == "IBISCreateIssue"
                assert "id" in entry.get("res", {})

    @test("6.3 ScopeCreate produces audit entry")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            env["NEPTUNE_GRAPH_ID"] = os.environ["NEPTUNE_GRAPH_ID"]
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                _server.ScopeCreate(name="test-scope", kind="project", echo=False, validate=True)
                lines = _read_audit_lines(Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"])
                entry = json.loads(lines[0])
                assert entry["op"] == "ScopeCreate"

    @test("6.4 echo/validate stripped from req")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            env["NEPTUNE_GRAPH_ID"] = os.environ["NEPTUNE_GRAPH_ID"]
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                _aud_scope2 = json.loads(_server.ScopeCreate(
                    name="test-scope-091-strip", kind="project", echo=False, validate=True))
                _server.TaskCreate(title="strip test", echo=True, validate=True,
                                   scope_id=_aud_scope2["id"])
                lines = _read_audit_lines(Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"])
                # Filter to the TaskCreate entry (ScopeCreate also produces one)
                tc_entries = [json.loads(l) for l in lines if '"TaskCreate"' in l]
                assert tc_entries, f"No TaskCreate audit entry found"
                entry = tc_entries[0]
                assert "echo" not in entry["req"]
                assert "validate" not in entry["req"]

    @test("6.5 EpisodeCreate NOT audited")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            env["NEPTUNE_GRAPH_ID"] = os.environ["NEPTUNE_GRAPH_ID"]
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                _server.EpisodeCreate(
                    human_input="test input", agent_response="test response",
                    echo=False, validate=True)
                d = Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"]
                lines = _read_audit_lines(d) if d.exists() else []
                ops = [json.loads(l)["op"] for l in lines]
                assert "EpisodeCreate" not in ops

else:
    print("\n── Phase 6: SKIPPED (no local graph) ──")


# ══════════════════════════════════════════════════════════════════════════
# PHASE 7-12: Replay Integration (requires graph)
# ══════════════════════════════════════════════════════════════════════════

if _has_graph:
    print("\n── Phase 7: Prepare ──")

    sys.path.insert(0, os.path.join(_project, "bin"))
    # Import prepare/replay from the script
    import importlib.util
    _replay_spec = importlib.util.spec_from_file_location(
        "replay_audit", os.path.join(_project, "bin", "replay-audit.py"))
    _replay_mod = importlib.util.module_from_spec(_replay_spec)
    _replay_spec.loader.exec_module(_replay_mod)

    @test("7.1 Prepare merges two .gz files in timestamp order")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            d = Path(tmpdir) / "input"
            d.mkdir()
            # File 1: ts=2026-05-01
            e1 = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 1, "op": "TaskCreate",
                   "graph": "g-test", "req": {"title": "first"}, "res": {"id": "task/T-1"}}
            with gzip.open(d / "a.jsonl.gz", "wt") as f:
                f.write(json.dumps(e1) + "\n")
            # File 2: ts=2026-04-30 (earlier)
            e2 = {"$v": 1, "ts": "2026-04-30T10:00:00Z", "seq": 1, "op": "ScopeCreate",
                   "graph": "g-test", "req": {"name": "s1", "kind": "project"}, "res": {"id": "scope/S-1"}}
            with gzip.open(d / "b.jsonl.gz", "wt") as f:
                f.write(json.dumps(e2) + "\n")

            out = Path(tmpdir) / "merged.jsonl"
            _replay_mod.prepare(str(d), str(out))
            lines = out.read_text().strip().splitlines()
            assert len(lines) == 2
            # Earlier timestamp should come first
            assert json.loads(lines[0])["op"] == "ScopeCreate"
            assert json.loads(lines[1])["op"] == "TaskCreate"

    @test("7.3 Prepare skips corrupt JSON lines")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            d = Path(tmpdir) / "input"
            d.mkdir()
            e1 = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 1, "op": "TaskCreate",
                   "graph": "g-test", "req": {"title": "ok"}, "res": {"id": "task/T-1"}}
            with open(d / "a.jsonl", "w") as f:
                f.write(json.dumps(e1) + "\n")
                f.write("NOT VALID JSON\n")
            out = Path(tmpdir) / "merged.jsonl"
            _replay_mod.prepare(str(d), str(out))
            lines = out.read_text().strip().splitlines()
            assert len(lines) == 1

    @test("7.4 Prepare topologically sorts position after issue")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            d = Path(tmpdir) / "input"
            d.mkdir()
            # Position references issue (but has earlier timestamp due to clock skew)
            pos = {"$v": 1, "ts": "2026-05-01T09:00:00Z", "seq": 1, "op": "IBISAddPosition",
                    "graph": "g-test", "req": {"text": "pos", "addresses": "issue/I-1"},
                    "res": {"id": "position/P-1"}}
            issue = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 2, "op": "IBISCreateIssue",
                      "graph": "g-test", "req": {"text": "q?"},
                      "res": {"id": "issue/I-1"}}
            with open(d / "a.jsonl", "w") as f:
                f.write(json.dumps(pos) + "\n")
                f.write(json.dumps(issue) + "\n")
            out = Path(tmpdir) / "merged.jsonl"
            _replay_mod.prepare(str(d), str(out))
            lines = out.read_text().strip().splitlines()
            ops = [json.loads(l)["op"] for l in lines]
            assert ops.index("IBISCreateIssue") < ops.index("IBISAddPosition")

    print("\n── Phase 8: Replay Filtering ──")

    @test("8.1 --after skips entries at or before timestamp")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.jsonl"
            e1 = {"$v": 1, "ts": "2026-04-30T10:00:00+00:00", "seq": 1, "op": "TaskCreate",
                   "graph": "g-test", "req": {"title": "old"}, "res": {"id": "task/T-old"}}
            e2 = {"$v": 1, "ts": "2026-05-05T10:00:00+00:00", "seq": 2, "op": "TaskCreate",
                   "graph": "g-test", "req": {"title": "new"}, "res": {"id": "task/T-new"}}
            f.write_text(json.dumps(e1) + "\n" + json.dumps(e2) + "\n")
            _replay_mod.replay(str(f), dry_run=True, after="2026-04-30T10:00:00+00:00")
            # Just verify it doesn't crash — dry-run prints to stdout

    @test("8.4 --graph filters to matching graph ID only")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.jsonl"
            e1 = {"$v": 1, "ts": "2026-05-01T10:00:00+00:00", "seq": 1, "op": "TaskCreate",
                   "graph": "g-abc", "req": {"title": "yes"}, "res": {"id": "task/T-1"}}
            e2 = {"$v": 1, "ts": "2026-05-01T11:00:00+00:00", "seq": 2, "op": "TaskCreate",
                   "graph": "g-xyz", "req": {"title": "no"}, "res": {"id": "task/T-2"}}
            f.write_text(json.dumps(e1) + "\n" + json.dumps(e2) + "\n")
            # Dry-run with graph filter — should only show g-abc entry
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                _replay_mod.replay(str(f), dry_run=True, graph="g-abc")
            output = buf.getvalue()
            assert "T-1" in output
            assert "T-2" not in output

    @test("8.6 --dry-run prints operations without writing")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.jsonl"
            e1 = {"$v": 1, "ts": "2026-05-01T10:00:00+00:00", "seq": 1, "op": "ScopeCreate",
                   "graph": "local", "req": {"name": "s", "kind": "project"}, "res": {"id": "scope/S-1"}}
            f.write_text(json.dumps(e1) + "\n")
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                _replay_mod.replay(str(f), dry_run=True)
            assert "DRY-RUN" in buf.getvalue()

    print("\n── Phase 12: Round-Trip Integration ──")

    from test.harness import _preamble, _clear
    import neptune_memory.server as _server
    import neptune_memory.graph as _graph

    @test("12.1-12.11 Full round-trip: create → audit → prepare → replay → verify")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            env["NEPTUNE_GRAPH_ID"] = os.environ["NEPTUNE_GRAPH_ID"]
            env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"]
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()

                # 12.1: Create entities
                scope_r = json.loads(_server.ScopeCreate(name="rt-scope", kind="project", echo=False, validate=True))
                scope_id = scope_r["id"]

                task_r = json.loads(_server.TaskCreate(title="rt-task", priority="high",
                                                       scope_id=scope_id, echo=False, validate=True))
                task_id = task_r["id"]

                issue_r = json.loads(_server.IBISCreateIssue(text="rt-question?",
                                                             scope_id=scope_id, echo=False, validate=True))
                issue_id = issue_r["id"]

                pos_r = json.loads(_server.IBISAddPosition(text="rt-answer",
                                                           addresses=issue_id, echo=False, validate=True))
                pos_id = pos_r["id"]

                arg_r = json.loads(_server.IBISAddArgument(claim="rt-claim",
                                                           supports=pos_id, echo=False, validate=True))
                arg_id = arg_r["id"]

                dec_r = json.loads(_server.DecisionRecord(question="rt-q?", answer="rt-a",
                                                          human_statement="Round-trip test decision for audit replay verification",
                                                          scope_id=scope_id, echo=False, validate=True))
                dec_id = dec_r["id"]

                tag_r = json.loads(_server.TagCreate(label="rt-tag", facet="domain", echo=False, validate=True))
                tag_id = tag_r["id"]

                # Resource + update (metadata-only)
                res_r = json.loads(_server.ResourceCreate(
                    source="https://example.com/doc", title="rt-resource",
                    summary="round-trip resource", echo=False, validate=True))
                res_id = res_r["id"]
                _server.ResourceUpdate(resource_id=res_id, expected_version=0, title="rt-resource-updated",  # just created: unversioned
                                       echo=False, validate=True)

                # 12.2: Collect audit file
                from neptune_memory.audit import audit_close
                audit_close()

                audit_dir = Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"]
                gz_files = list(audit_dir.rglob("*.jsonl.gz"))
                assert gz_files, "No audit .gz file produced"

                # 12.3: Prepare
                merged = Path(tmpdir) / "merged.jsonl"
                _replay_mod.prepare(str(audit_dir), str(merged))
                merged_lines = merged.read_text().strip().splitlines()
                assert len(merged_lines) >= 7  # at least 7 create ops

                # 12.11: Verify no EpisodeCreate in audit
                ops_in_log = [json.loads(l)["op"] for l in merged_lines]
                assert "EpisodeCreate" not in ops_in_log

                # 12.4: Clear graph (simulates fresh target)
                _clear()
                import neptune_memory.bootstrap as _bs
                _bs.bootstrap(_server._raw_query)
                # Reset caches
                _graph._session_id_cached = _graph._SESSION_UNRESOLVED
                _graph._agent_node_id_cached = None

                # 12.5: Replay
                _replay_mod.replay(str(merged), dry_run=False)

                # 12.6: Verify nodes exist
                # Check task
                rows = _graph._raw_query("MATCH (t {id: $id}) RETURN t.id AS id",
                                         {"id": task_id})
                assert rows, f"Task {task_id} not found after replay"

                # Check scope
                rows = _graph._raw_query("MATCH (s {id: $id}) RETURN s.id AS id",
                                         {"id": scope_id})
                assert rows, f"Scope {scope_id} not found after replay"

                # Check issue
                rows = _graph._raw_query("MATCH (i {id: $id}) RETURN i.id AS id",
                                         {"id": issue_id})
                assert rows, f"Issue {issue_id} not found after replay"

                # 12.8: Spot-check content
                from neptune_memory.vocab import DCTERMS_TITLE
                rows = _graph._raw_query(
                    f"MATCH (t {{id: $id}}) RETURN t.`{DCTERMS_TITLE}` AS title",
                    {"id": task_id})
                assert rows[0]["title"] == "rt-task"

                # 12.9: Check IBIS structure (position responds-to issue)
                from neptune_memory.vocab import IBIS_RESPONDS_TO
                rows = _graph._raw_query(
                    f"MATCH (p {{id: $pid}})-[:`{IBIS_RESPONDS_TO}`]->(i {{id: $iid}}) RETURN p.id AS pid",
                    {"pid": pos_id, "iid": issue_id})
                assert rows, "Position→Issue edge missing after replay"

                # Check argument supports position
                from neptune_memory.vocab import IBIS_SUPPORTS
                rows = _graph._raw_query(
                    f"MATCH (a {{id: $aid}})-[:`{IBIS_SUPPORTS}`]->(p {{id: $pid}}) RETURN a.id AS aid",
                    {"aid": arg_id, "pid": pos_id})
                assert rows, "Argument→Position edge missing after replay"

                # 12.10: Verify DecisionRecord scaffold survived replay
                rows = _graph._raw_query("MATCH (d {id: $id}) RETURN d.id AS id",
                                         {"id": dec_id})
                assert rows, f"Decision {dec_id} not found after replay"

                # Scaffold entities (from original response)
                for key in ["scaffold_issue", "scaffold_position",
                            "scaffold_argument", "scaffold_evidence"]:
                    sid = dec_r[key]
                    rows = _graph._raw_query("MATCH (n {id: $id}) RETURN n.id AS id",
                                             {"id": sid})
                    assert rows, f"Scaffold {key}={sid} not found after replay"

                # Scaffold edges
                from neptune_memory.vocab import MEMORY_RATIONALE_IN, MEMORY_GROUNDS
                rows = _graph._raw_query(
                    f"MATCH (d {{id: $did}})-[:`{MEMORY_RATIONALE_IN}`]->(i {{id: $iid}}) RETURN i.id AS iid",
                    {"did": dec_id, "iid": dec_r["scaffold_issue"]})
                assert rows, "Decision→Issue rationaleIn edge missing after replay"

                rows = _graph._raw_query(
                    f"MATCH (ev {{id: $evid}})-[:`{MEMORY_GROUNDS}`]->(a {{id: $aid}}) RETURN a.id AS aid",
                    {"evid": dec_r["scaffold_evidence"], "aid": dec_r["scaffold_argument"]})
                assert rows, "Evidence→Argument grounds edge missing after replay"

                # 12.11: Verify ResourceUpdate metadata survived replay
                from neptune_memory.vocab import DCTERMS_TITLE
                rows = _graph._raw_query(
                    f"MATCH (r {{id: $id}}) RETURN r.`{DCTERMS_TITLE}` AS title",
                    {"id": res_id})
                assert rows, f"Resource {res_id} not found after replay"
                assert rows[0]["title"] == "rt-resource-updated", \
                    f"Resource title not updated after replay: {rows[0]['title']}"

else:
    print("\n── Phases 7-12: SKIPPED (no local graph) ──")


# ══════════════════════════════════════════════════════════════════════════
# Summary
# ══════════════════════════════════════════════════════════════════════════
print(f"\n{'═' * 60}")
print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
print(f"{'═' * 60}")
if _counts["fail"]:
    sys.exit(1)
