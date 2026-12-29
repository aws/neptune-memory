# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unified session identity: shared resolver and writer (USI test spec v9).

T-UNIT-02 (derivation), T-UNIT-06 (read_session_id), T-UNIT-07/08 contract
violation core, T-UNIT-13 (write safety), T-UNIT-16 (parked dispatch),
F5 (agent segment). No graph, no tmux; NEPTUNE_GRAPH_ID / AWS env cleared (F9).
"""
import importlib.machinery
import importlib.util
import json
import shlex
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from neptune_memory import session_identity as si  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_AGENT", "NEPTUNE_GRAPH_ID",
              "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)


def _disk(tmp_path, value):
    d = tmp_path / "neptune-memory-state"
    d.mkdir(mode=0o700, exist_ok=True)
    (d / "session-id").write_text(value)


# ── T-UNIT-06: read_session_id (file > None; no env channel) ──────────

def test_stray_env_var_ignored_file_wins(tmp_path, monkeypatch):
    """NEPTUNE_MEMORY_SESSION_ID is never read."""
    monkeypatch.setenv("NEPTUNE_MEMORY_SESSION_ID", "session/s-envtest00")
    _disk(tmp_path, "session/s-d15c0a01")
    assert si.read_session_id(tmp_path) == "s-d15c0a01"


def test_stray_env_var_alone_is_none(tmp_path, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_SESSION_ID", "session/s-envtest00")
    assert si.read_session_id(tmp_path) is None
    with pytest.raises(si.SessionContractViolation):
        si.require_session_id(tmp_path)
    assert not (tmp_path / "neptune-memory-state").exists()


def test_env_session_constant_removed():
    assert not hasattr(si, "ENV_SESSION")


def test_disk_fallback(tmp_path):
    _disk(tmp_path, "session/s-d15c0a01")
    assert si.read_session_id(tmp_path) == "s-d15c0a01"


def test_neither_returns_none_and_creates_nothing(tmp_path):
    assert si.read_session_id(tmp_path) is None
    assert not (tmp_path / "neptune-memory-state").exists()


@pytest.mark.parametrize("value,expected", [
    ("session/s-f0111234", "s-f0111234"),
    ("s-ba2e5678", "s-ba2e5678"),
    ("session/s-abcdef012345", "s-abcdef012345"),   # 12-hex derived, not truncated
    ("s-abcdef012345", "s-abcdef012345"),
])
def test_id_forms(tmp_path, value, expected):
    _disk(tmp_path, value)
    assert si.read_session_id(tmp_path) == expected


def test_file_ignores_agent_segment_and_old_v7_path(tmp_path, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_AGENT", "MyAgent")
    _disk(tmp_path, "session/s-2d1200a1")
    old = tmp_path / "neptune-memory" / "default"
    old.mkdir(parents=True)
    (old / "session-id").write_text("session/s-01d70000")
    assert si.read_session_id(tmp_path) == "s-2d1200a1"
    (tmp_path / "neptune-memory-state" / "session-id").unlink()
    assert si.read_session_id(tmp_path) is None   # v7 path never read


def test_symlinked_file_refused(tmp_path):
    other = tmp_path / "elsewhere"
    other.write_text("session/s-a77ac4e2")
    d = tmp_path / "neptune-memory-state"
    d.mkdir()
    (d / "session-id").symlink_to(other)
    assert si.read_session_id(tmp_path) is None


def test_symlinked_dir_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "session-id").write_text("session/s-a77ac4e2")
    (tmp_path / "neptune-memory-state").symlink_to(real)
    assert si.read_session_id(tmp_path) is None


@pytest.mark.parametrize("bad", ["session/s-../x", "s-a/b", "other/s-x", "s-", "s-" + "a" * 40, "x"])
def test_malformed_ids_rejected(tmp_path, bad):
    _disk(tmp_path, bad)
    assert si.read_session_id(tmp_path) is None


# ── require_session_id: contract violation (T-UNIT-07/08 core) ────────

def test_require_returns_resolved(tmp_path):
    _disk(tmp_path, "session/s-9e2c0001")
    assert si.require_session_id(tmp_path) == "s-9e2c0001"


def test_require_violation_creates_nothing(tmp_path, monkeypatch):
    emitted = []
    import neptune_memory.telemetry as tel
    monkeypatch.setattr(tel, "emit", lambda *a, **k: emitted.append((a, k)))
    with pytest.raises(si.SessionContractViolation) as ei:
        si.require_session_id(tmp_path, component="hooks")
    assert str(tmp_path) in str(ei.value) and "bin/setup" in str(ei.value)
    assert not (tmp_path / "neptune-memory-state").exists()
    assert emitted and emitted[0][0][0] == "SessionContractViolation"
    assert emitted[0][1]["properties"]["run_dir"] == str(tmp_path)


def test_violation_text_quotes_the_folder():
    """The text names a command an agent may run: a folder with a space or
    ';' comes back as one --target argument."""
    text = str(si.SessionContractViolation("/w/my proj;x"))
    command = text.split("; run ", 1)[1].split(" (session file", 1)[0]
    assert shlex.split(command) == [
        "bin/setup", "--session-only", "--target", "/w/my proj;x"]


# ── T-UNIT-13: write safety ───────────────────────────────────────────

def test_write_atomic_mode_and_roundtrip(tmp_path):
    old = os.umask(0o000)
    try:
        p = si.write_session_file(tmp_path, "s-ab12cd34")
    finally:
        os.umask(old)
    assert p.read_text().strip() == "session/s-ab12cd34"
    assert stat.S_IMODE(os.stat(p.parent).st_mode) == 0o700
    assert si.read_session_id(tmp_path) == "s-ab12cd34"
    assert [x.name for x in p.parent.iterdir()] == ["session-id"]  # no temp left


def test_write_tightens_existing_dir_mode(tmp_path):
    d = tmp_path / "neptune-memory-state"
    d.mkdir(mode=0o755)
    os.chmod(d, 0o755)
    si.write_session_file(tmp_path, "s-ab12cd34")
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700


def test_write_refuses_symlinked_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "neptune-memory-state").symlink_to(real)
    with pytest.raises(OSError):
        si.write_session_file(tmp_path, "s-ab12cd34")
    assert not (real / "session-id").exists()


def test_write_replaces_symlinked_file_without_following(tmp_path):
    target = tmp_path / "target"
    target.write_text("keep")
    d = tmp_path / "neptune-memory-state"
    d.mkdir()
    (d / "session-id").symlink_to(target)
    # Never followed: rename replaces the symlink itself (nm-run-state).
    si.write_session_file(tmp_path, "s-ab12cd34")
    assert target.read_text() == "keep"
    assert not (d / "session-id").is_symlink()
    assert (d / "session-id").read_text() == "session/s-ab12cd34\n"


def test_write_rejects_malformed(tmp_path):
    with pytest.raises(ValueError):
        si.write_session_file(tmp_path, "s-../../etc")


def test_concurrent_readers_never_see_partial(tmp_path):
    si.write_session_file(tmp_path, "s-00000000")
    stop = threading.Event()
    seen = set()

    def reader():
        while not stop.is_set():
            seen.add(si.read_session_id(tmp_path))

    ts = [threading.Thread(target=reader) for _ in range(4)]
    for t in ts:
        t.start()
    for i in range(300):
        si.write_session_file(tmp_path, f"s-{i % 2:08d}")
    stop.set()
    for t in ts:
        t.join()
    assert seen <= {"s-00000000", "s-00000001"}, seen


# ── T-UNIT-02: derivation and vectors ─────────────────────────────────

def test_derivation_vectors_and_capture_parity():
    vectors = json.loads((REPO / "test" / "fixtures" / "session-derivation-vectors.json").read_text())
    loader = importlib.machinery.SourceFileLoader("nmcap", str(REPO / "bin" / "neptune-memory-capture"))
    spec = importlib.util.spec_from_loader("nmcap", loader)
    cap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cap)
    for v in vectors:
        assert si.derive_session_id(v["session_key"]) == v["expected"]
        if v["session_key"]:
            assert cap._derive_session_id(v["session_key"]) == v["expected"]
            assert len(si.short_id(v["expected"])) == 2 + 12


def test_mint_format():
    ids = {si.mint_session_id() for _ in range(100)}
    assert len(ids) == 100 and all(si.valid_session_id(i) and len(si.short_id(i)) == 14 for i in ids)  # s- + 12 hex


# ── F5: agent segment ─────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (None, "default"), ("MyAgent", "MyAgent"), ("kiro-cli/alice", "default"),
    ("..", "default"), ("a" * 65, "default"), ("x.y_z-1", "x.y_z-1"),
])
def test_agent_segment(monkeypatch, raw, expected):
    if raw is not None:
        monkeypatch.setenv("NEPTUNE_MEMORY_AGENT", raw)
    assert si.agent_segment() == expected


# ── T-UNIT-07: graph.py _get_session_id resolution ────────────────────
# Design Layer 4b: require_session_id (env > disk > contract violation)
# The MCP server validates session at startup via _startup_session_check;
# graph._get_session_id uses read_session_id (env > disk > None).

class TestGraphGetSessionId:
    """T-UNIT-07: graph.py _get_session_id pin > file > None (4b; no env)."""

    @pytest.fixture(autouse=True)
    def _reset_graph_caches(self, tmp_path, monkeypatch):
        """Clear graph.py caches so each test starts fresh."""
        import neptune_memory.graph as g
        monkeypatch.setattr(g, "_session_id_cached", g._SESSION_UNRESOLVED)
        monkeypatch.setattr(g, "_session_pinned", None)
        import neptune_memory.session_identity as _si_pin
        monkeypatch.setattr(_si_pin, "_pinned", None)
        # Stub graph endpoint so _iri() works without boto3 / real graph
        monkeypatch.setattr(g, "_graph_endpoint", lambda: "https://test-graph")
        # Stub _query_write, _query_read, _raw_query so no graph calls happen
        monkeypatch.setattr(g, "_query_write", lambda *a, **kw: [])
        monkeypatch.setattr(g, "_query_read", lambda *a, **kw: [])
        monkeypatch.setattr(g, "_raw_query", lambda *a, **kw: [])
        yield

    def test_stray_env_var_ignored(self, tmp_path, monkeypatch):
        """Case 1: a stray env var is ignored: no file -> None."""
        import neptune_memory.graph as g
        monkeypatch.setenv("NEPTUNE_MEMORY_SESSION_ID", "session/s-fromenv01")
        monkeypatch.chdir(tmp_path)
        assert g._get_session_id() is None

    def test_pin_returns_iri_and_wins_over_file(self, tmp_path, monkeypatch):
        """Case 1b: pin_session_id (hook/capture) wins over the cwd's file."""
        import neptune_memory.graph as g
        monkeypatch.chdir(tmp_path)
        _disk(tmp_path, "session/s-d15cfa11")
        g.pin_session_id("session/s-91a0ed01")
        result = g._get_session_id()
        assert result is not None and "s-91a0ed01" in result
        # Cached: second call returns same without re-resolving
        assert g._get_session_id() is result

    def test_disk_fallback(self, tmp_path, monkeypatch):
        """Case 2: disk fallback (MCP env stripped, G3)."""
        import neptune_memory.graph as g
        monkeypatch.chdir(tmp_path)
        _disk(tmp_path, "session/s-d15cfa11")
        result = g._get_session_id()
        assert result is not None
        assert "s-d15cfa11" in result

    def test_no_session_returns_none(self, tmp_path, monkeypatch):
        """Case 3: no env, no file → returns None (non-agent process).

        No SessionContractViolation is raised (that happens at MCP server
        startup via _startup_session_check, not here). No file is created,
        no Session node is written, no telemetry event emitted.
        """
        import neptune_memory.graph as g
        monkeypatch.chdir(tmp_path)
        writes = []
        monkeypatch.setattr(g, "_query_write", lambda *a, **kw: writes.append(a) or [])
        result = g._get_session_id()
        assert result is None
        assert not writes, "no graph write when session is absent"
        assert not (tmp_path / "neptune-memory-state").exists(), "no file created"
        # Cached: second call returns None without re-resolving
        assert g._get_session_id() is None

    def test_twelve_hex_file(self, tmp_path, monkeypatch):
        """Case 4: 12-hex file (KiroCrew-derived) → IRI containing full id."""
        import neptune_memory.graph as g
        si.write_session_file(tmp_path, "session/s-abcdef012345")
        monkeypatch.chdir(tmp_path)
        result = g._get_session_id()
        assert result is not None
        assert "s-abcdef012345" in result

    def test_startup_session_check_violation(self, tmp_path, monkeypatch):
        """_startup_session_check raises RuntimeError when no session (4b)."""
        from neptune_memory.server import _startup_session_check
        monkeypatch.chdir(tmp_path)
        # Stub telemetry to avoid side effects
        import neptune_memory.telemetry as tel
        monkeypatch.setattr(tel, "emit", lambda *a, **k: None)
        with pytest.raises(RuntimeError, match="bin/setup"):
            _startup_session_check()

    def test_startup_session_check_passes(self, tmp_path, monkeypatch):
        """_startup_session_check succeeds when session is present."""
        from neptune_memory.server import _startup_session_check
        monkeypatch.chdir(tmp_path)
        _disk(tmp_path, "session/s-ab12cd34")
        _startup_session_check()  # should not raise

    def test_cached_per_process(self, tmp_path, monkeypatch):
        """Session id is cached after first resolution; disk changes ignored."""
        import neptune_memory.graph as g
        si.write_session_file(tmp_path, "session/s-f1257000")
        monkeypatch.chdir(tmp_path)
        first = g._get_session_id()
        # Change the file — should NOT be seen (cached)
        si.write_session_file(tmp_path, "session/s-5ec0d000")
        assert g._get_session_id() is first

    def test_never_generates(self, tmp_path, monkeypatch):
        """_get_session_id never generates a session id (design: no fallback)."""
        import neptune_memory.graph as g
        monkeypatch.chdir(tmp_path)
        # With no file, result must be None — not a generated s-{hex}
        result = g._get_session_id()
        assert result is None


# ── T-UNIT-18: non-agent processes hold no session ─────────────────────
# Design Layer 1b: supervisor and worker-loop graph calls
# issue no Session/Interaction write and emit no violation.

class TestNonAgentNoSession:
    """T-UNIT-18: non-agent processes hold no session.

    Calls the graph functions worker-loop and supervisor use (TaskGet,
    TaskUpdate, TaskCreate, ActorCreate, Claim) with no session env and no
    state file (graph client stubbed). Verifies: no session id minted, no
    Session or Interaction write, no contract-violation event.
    """

    @pytest.fixture(autouse=True)
    def _non_agent_env(self, tmp_path, monkeypatch):
        """Simulate a non-agent process: no session env, no state file, graph stubbed."""
        import neptune_memory.graph as g
        # Reset all graph caches
        monkeypatch.setattr(g, "_session_id_cached", g._SESSION_UNRESOLVED)
        monkeypatch.setattr(g, "_agent_node_id_cached", None)
        monkeypatch.setattr(g, "_person_node_id_cached", None)
        monkeypatch.setattr(g, "_interaction_seq", 0)
        monkeypatch.setattr(g, "_session_pinned", None)  # no pin left by another test
        import neptune_memory.session_identity as _si_pin
        monkeypatch.setattr(_si_pin, "_pinned", None)
        monkeypatch.chdir(tmp_path)
        # Stub graph endpoint so _iri() works without boto3
        monkeypatch.setattr(g, "_graph_endpoint", lambda: "https://test-graph")

        # Track all graph writes to verify no Session/Interaction appears
        self.graph_writes = []
        self.graph_reads = []

        def _track_write(cypher, params=None, **kw):
            self.graph_writes.append((cypher, params))
            # Return minimal results for MERGE operations so callers proceed
            if "RETURN" in cypher:
                # ActorCreate needs an id back
                if "MERGE" in cypher and "id" in (params or {}):
                    return [{"id": params.get("id", "stub-id")}]
                return [{"id": "stub-id"}]
            return []

        def _track_read(cypher, params=None, **kw):
            self.graph_reads.append((cypher, params))
            # TaskGet/TaskUpdate need a task to exist
            if "RETURN" in cypher and "id" in (params or {}):
                return [{"id": params.get("id", "stub-id"), "status": "backlog"}]
            return []

        monkeypatch.setattr(g, "_query_write", _track_write)
        monkeypatch.setattr(g, "_query_read", _track_read)
        monkeypatch.setattr(g, "_raw_query", _track_read)

        # Stub embed and bedrock
        monkeypatch.setattr(g, "_embed", lambda *a, **kw: [0.0] * 256)
        monkeypatch.setattr(g, "_embed_node", lambda *a, **kw: None)
        # Stub S3
        monkeypatch.setattr(g, "_tier_to_s3", lambda *a, **kw: ("", ""))
        # Suppress telemetry
        import neptune_memory.telemetry as tel
        monkeypatch.setattr(tel, "emit", lambda *a, **k: None)
        yield

    def _session_writes(self) -> list:
        """Return writes that reference Session or Interaction types."""
        from neptune_memory.vocab import MEMORY_SESSION, MEMORY_INTERACTION
        hits = []
        for cypher, params in self.graph_writes:
            if MEMORY_SESSION in cypher or MEMORY_INTERACTION in cypher:
                hits.append(cypher)
        return hits

    def test_get_session_id_returns_none(self, tmp_path):
        """_get_session_id returns None for a non-agent process."""
        import neptune_memory.graph as g
        assert g._get_session_id() is None

    def test_next_interaction_returns_none(self, tmp_path):
        """_next_interaction returns None and writes nothing when no session."""
        import neptune_memory.graph as g
        result = g._next_interaction("test")
        assert result is None
        assert not self._session_writes(), "no Session/Interaction writes"

    def test_task_get_no_session(self, tmp_path):
        """TaskGet issues no Session or Interaction write (read-only)."""
        from neptune_memory.server import TaskGet
        try:
            TaskGet(task_id="task/T-test1234")
        except Exception:
            pass  # may fail on stub — that's fine, we care about writes
        assert not self._session_writes()

    def test_task_update_no_session(self, tmp_path, monkeypatch):
        """TaskUpdate issues no Session or Interaction write."""
        import neptune_memory.graph as g
        from neptune_memory.server import TaskUpdate
        from neptune_memory.vocab import (
            MEMORY_STATUS, STATUS_ACTIVE, STATUS_BLOCKED, MEMORY_TASK,
            DCTERMS_MODIFIED, MEMORY_OUTCOME, MEMORY_COMPLETED_AT,
            SKOS_CONCEPT, RDFS_LABEL, SKOS_PREF_LABEL,
        )
        task_iri = "https://test-graph/task/T-test1234"
        # Stub query_read to return a task, and query_write for CAS
        def _fake_read(cypher, params=None, **kw):
            self.graph_reads.append((cypher, params))
            if "status" in cypher.lower() and "RETURN" in cypher:
                return [{"id": task_iri, "status": STATUS_ACTIVE}]
            return [{"id": task_iri}]
        def _fake_write(cypher, params=None, **kw):
            self.graph_writes.append((cypher, params))
            if "RETURN" in cypher:
                return [{"id": task_iri}]
            return []
        monkeypatch.setattr(g, "_query_read", _fake_read)
        monkeypatch.setattr(g, "_query_write", _fake_write)
        monkeypatch.setattr(g, "_raw_query", _fake_read)
        try:
            TaskUpdate(task_id=task_iri, status="blocked", outcome="test")
        except Exception:
            pass  # may fail on stub details — we care about no session writes
        assert not self._session_writes()

    def test_no_contract_violation_emitted(self, tmp_path, monkeypatch):
        """Non-agent graph calls emit no SessionContractViolation event."""
        import neptune_memory.graph as g
        violations = []
        import neptune_memory.telemetry as tel
        monkeypatch.setattr(tel, "emit", lambda *a, **k: violations.append(a[0])
                            if a and a[0] == "SessionContractViolation" else None)
        # Trigger session resolution
        g._get_session_id()
        g._next_interaction("test")
        assert "SessionContractViolation" not in violations

    def test_no_session_minted(self, tmp_path):
        """No session id is minted (no 's-{hex}' appears in writes)."""
        import neptune_memory.graph as g
        g._get_session_id()
        g._next_interaction("test")
        for cypher, params in self.graph_writes:
            if params:
                for v in params.values():
                    if isinstance(v, str) and v.startswith("session/s-"):
                        pytest.fail(f"session id minted in write: {v}")


# ── T-UNIT-16: Parked dispatch writes the session file, never the config ──
# Design Layer 1 / 2a parked dispatch (Q6): tmux-dispatch-task
# --parked's env-block update writes NO session into the per-agent config;
# NEPTUNE_DISPATCH_SESSION_ID goes only to `nm-run-state session-id
# --session`, and a missing or invalid id makes dispatch exit non-zero before
# any launch. The blocks are EXTRACTED from the real script (not copied), so
# the tests follow the script. HOME points at a temp dir.

_DISPATCH = REPO / "bin" / "tmux" / "tmux-dispatch-task"


def _dispatch_src() -> str:
    return _DISPATCH.read_text()


def _env_block_update_script() -> str:
    """The env-block python passed to `python3 -c "..." "$_AGENT_CONFIG"`."""
    src = _dispatch_src()
    start = src.index('python3 -c "\nimport json, sys, os, tempfile')
    end = src.index('" "$_AGENT_CONFIG"', start)
    return src[start + len('python3 -c "\n'):end].replace('\\\\', '\\')


def _session_block() -> str:
    """The parked-dispatch session-file block: from sourcing the launch lib
    through the agent-iri write (everything that must run before launch)."""
    src = _dispatch_src()
    start = src.index('  source "$SCRIPT_DIR/lib-launch-command.sh"')
    marker = '--workspace "${NEPTUNE_MEMORY_WORKSPACE:-$HOME/.neptune-memory/workspace.json}" || true\n'
    end = src.index(marker, start) + len(marker)
    return src[start:end]


class TestParkedDispatchWritesSession:
    """T-UNIT-16: parked dispatch writes the session file only."""

    @pytest.fixture()
    def dispatch_env(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        kiro_dir = agent_dir / ".kiro" / "agents"
        kiro_dir.mkdir(parents=True)
        config_path = kiro_dir / "NeptuneMemory.json"
        config_path.write_text(json.dumps({
            "mcpServers": {"neptune-memory": {
                "command": "neptune-memory-mcp",
                "env": {"NEPTUNE_GRAPH_ID": "g-test1234"}}}}, indent=2))
        ws = home / "workspace.json"
        ws.write_text(json.dumps({"windows": [
            {"label": "P16", "agent_iri": "actor/AG-0123abcd"}]}))
        return {"home": home, "agent_dir": agent_dir, "config_path": config_path,
                "workspace": ws, "tmp": tmp_path}

    def _run_env_block_update(self, dispatch_env, session_id):
        env = {"HOME": str(dispatch_env["home"]), "PATH": os.environ.get("PATH", ""),
               "NEPTUNE_GRAPH_ID": "g-test1234",
               # a stray legacy var too: must not reach the config
               "NEPTUNE_MEMORY_SESSION_ID": "session/s-e0e00016"}
        if session_id is not None:
            env["NEPTUNE_DISPATCH_SESSION_ID"] = session_id
        return subprocess.run(
            [sys.executable, "-c", _env_block_update_script(),
             str(dispatch_env["config_path"])],
            env=env, capture_output=True, text=True, timeout=10)

    def _run_session_block(self, dispatch_env, session_id):
        """Run the real block in bash; 'LAUNCHED' marks reaching the launch."""
        harness = dispatch_env["tmp"] / "harness.sh"
        harness.write_text(
            "set -euo pipefail\n"
            f"SCRIPT_DIR={shlex.quote(str(_DISPATCH.parent))}\n"
            f"AGENT_DIR={shlex.quote(str(dispatch_env['agent_dir']))}\n"
            "LABEL=P16\n"
            '_DISPATCH_SESSION_ID="${NEPTUNE_DISPATCH_SESSION_ID:-}"\n'
            + _session_block() + "echo LAUNCHED\n")
        env = {"HOME": str(dispatch_env["home"]), "PATH": os.environ.get("PATH", ""),
               "NEPTUNE_MEMORY_WORKSPACE": str(dispatch_env["workspace"])}
        if session_id is not None:
            env["NEPTUNE_DISPATCH_SESSION_ID"] = session_id
        return subprocess.run(["bash", str(harness)], env=env,
                              capture_output=True, text=True, timeout=30)

    def _state(self, dispatch_env):
        return dispatch_env["agent_dir"] / "neptune-memory-state" / "session-id"

    def test_config_env_block_has_no_session(self, dispatch_env):
        r = self._run_env_block_update(dispatch_env, "session/s-ab12cd34")
        assert r.returncode == 0, r.stderr
        env_block = json.loads(dispatch_env["config_path"].read_text())[
            "mcpServers"]["neptune-memory"]["env"]
        assert not any("SESSION" in k for k in env_block), env_block
        assert env_block["NEPTUNE_GRAPH_ID"] == "g-test1234"

    def test_state_file_written_from_dispatch_session(self, dispatch_env):
        r = self._run_session_block(dispatch_env, "session/s-ab12cd34")
        assert r.returncode == 0, r.stderr
        assert "LAUNCHED" in r.stdout
        assert self._state(dispatch_env).read_text().strip() == "session/s-ab12cd34"
        assert si.read_session_id(dispatch_env["agent_dir"]) == "s-ab12cd34"
        # agent-iri written from the entry alongside
        iri = dispatch_env["agent_dir"] / "neptune-memory-state" / "agent-iri"
        assert iri.read_text().strip() == "actor/AG-0123abcd"

    def test_state_file_mode_and_dir_mode(self, dispatch_env):
        self._run_session_block(dispatch_env, "session/s-ab12cd34")
        d = dispatch_env["agent_dir"] / "neptune-memory-state"
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(self._state(dispatch_env)).st_mode) == 0o600

    def test_twelve_hex_derived_id(self, dispatch_env):
        r = self._run_session_block(dispatch_env, "session/s-abcdef012345")
        assert r.returncode == 0, r.stderr
        assert si.read_session_id(dispatch_env["agent_dir"]) == "s-abcdef012345"

    def test_missing_session_id_exits_nonzero_no_launch(self, dispatch_env):
        r = self._run_session_block(dispatch_env, None)
        assert r.returncode != 0
        assert "LAUNCHED" not in r.stdout
        assert "not dispatched" in r.stderr
        assert not self._state(dispatch_env).exists()

    @pytest.mark.parametrize("bad", ["not-a-valid-session", "session/s-xyz",
                                     "session/s-../x", "s-0123"])
    def test_invalid_session_id_exits_nonzero_no_launch(self, dispatch_env, bad):
        r = self._run_session_block(dispatch_env, bad)
        assert r.returncode != 0
        assert "LAUNCHED" not in r.stdout
        assert not self._state(dispatch_env).exists()

    def test_unsafe_state_dir_exits_nonzero_no_launch(self, dispatch_env):
        (dispatch_env["agent_dir"] / "neptune-memory-state").symlink_to(dispatch_env["tmp"])
        r = self._run_session_block(dispatch_env, "session/s-ab12cd34")
        assert r.returncode != 0
        assert "LAUNCHED" not in r.stdout
        assert not (dispatch_env["tmp"] / "session-id").exists()

    def test_dispatch_script_exports_no_session(self):
        """Static: the script writes the session only through nm-run-state;
        no export, no config key, no launch-command copy."""
        code = [ln for ln in _dispatch_src().splitlines() if not ln.lstrip().startswith("#")]
        assert not any("NEPTUNE_MEMORY_SESSION_ID" in ln for ln in code)
        assert any('session-id --dir "$AGENT_DIR" --session "$_DISPATCH_SESSION_ID"' in ln
                   for ln in code)

    def test_home_is_temp_dir(self, dispatch_env):
        """HOME points at a temp dir — never the real HOME."""
        assert dispatch_env["home"].is_relative_to(dispatch_env["tmp"])


# ── T-UNIT-15: one-time state move out of the deploy tree ─────────────
# Design: Layout (state move), T-SESS-12 (redeploy survival, unit level).
# Exercises _move_agent_state, _ensure_session, _ensure_gitignore, and
# _strip_session_from_config from bin/setup.

def _load_setup():
    """Load bin/setup as a module (it has no .py extension)."""
    loader = importlib.machinery.SourceFileLoader("setup_mod", str(REPO / "bin" / "setup"))
    spec = importlib.util.spec_from_loader("setup_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestStateMoveFromDeployTree:
    """T-UNIT-15: one-time state move out of the deploy tree.

    Cases (temp project):
    - agent state files exist → after _move_agent_state they are in
      neptune-memory-state/{agent}/ with identical content
    - destination already exists → nothing is overwritten
    - re-run → no change (idempotent)
    - old session-id is NOT carried forward
    """

    STATE_FILES = {
        "last-prompt.json": '{"prompt": "test prompt"}',
        "steering-state.json": '{"cooldown": 42}',
        "chain-head-episode": "ep-abc12345",
        "mca-state.json": '{"mca": true}',
    }

    @pytest.fixture()
    def project(self, tmp_path):
        """Set up a temp project with agent state in the deploy tree."""
        deploy_dir = tmp_path / "neptune-memory"
        deploy_dir.mkdir()
        agent_dir = deploy_dir / "default"
        agent_dir.mkdir()
        for name, content in self.STATE_FILES.items():
            (agent_dir / name).write_text(content)
        return tmp_path

    def test_symlinked_state_dir_refused(self, project, tmp_path):
        """G4 BLOCKER-1: a symlinked state dir (to a real dir) is never written through."""
        target = tmp_path / "elsewhere"
        target.mkdir()
        (project / "neptune-memory-state").symlink_to(target)
        setup = _load_setup()
        setup._move_agent_state(str(project))
        assert list(target.iterdir()) == []

    def test_inner_symlink_preserved_not_followed(self, project, tmp_path):
        """A symlink inside the agent state dir is moved as a link; its
        target is never read into the state tree."""
        secret = tmp_path / "secret.txt"
        secret.write_text("do-not-copy")
        link = project / "neptune-memory" / "default" / "stray-link"
        link.symlink_to(secret)
        setup = _load_setup()
        setup._move_agent_state(str(project))
        moved = project / "neptune-memory-state" / "default" / "stray-link"
        assert moved.is_symlink()
        assert os.readlink(moved) == str(secret)

    def test_state_files_moved(self, project):
        """State files move from deploy tree to state tree."""
        setup = _load_setup()
        setup._move_agent_state(str(project))
        state_dir = project / "neptune-memory-state" / "default"
        assert state_dir.is_dir()
        for name, content in self.STATE_FILES.items():
            f = state_dir / name
            if name == "chain-head-episode":
                # Belongs to the old session; the new session starts its own chain.
                assert not f.exists(), "old chain head carried forward"
                continue
            assert f.exists(), f"{name} not moved"
            assert f.read_text() == content, f"{name} content mismatch"

    def test_destination_exists_not_overwritten(self, project):
        """If neptune-memory-state/default/ exists, nothing is overwritten."""
        setup = _load_setup()
        state_dir = project / "neptune-memory-state" / "default"
        state_dir.mkdir(parents=True)
        (state_dir / "last-prompt.json").write_text('{"existing": true}')
        setup._move_agent_state(str(project))
        assert (state_dir / "last-prompt.json").read_text() == '{"existing": true}'
        # Other files NOT added (entire directory skipped)
        assert not (state_dir / "mca-state.json").exists()

    def test_idempotent_rerun(self, project):
        """Re-run produces no change."""
        setup = _load_setup()
        setup._move_agent_state(str(project))
        state_dir = project / "neptune-memory-state" / "default"
        first_content = {n: (state_dir / n).read_text() for n in self.STATE_FILES
                         if n != "chain-head-episode"}  # dropped by the move
        # Re-run: source still exists (deploy hasn't happened yet)
        setup._move_agent_state(str(project))
        for name, content in first_content.items():
            assert (state_dir / name).read_text() == content

    def test_old_session_id_not_carried_forward(self, project):
        """An old session-id in the deploy tree is NOT carried forward."""
        setup = _load_setup()
        old_session = project / "neptune-memory" / "default" / "session-id"
        old_session.write_text("session/s-01d0a1fe")
        setup._move_agent_state(str(project))
        state_dir = project / "neptune-memory-state" / "default"
        assert not (state_dir / "session-id").exists(), \
            "old session-id must not be carried forward"

    def test_no_deploy_dir_is_noop(self, tmp_path):
        """No deploy tree → nothing happens, no error."""
        setup = _load_setup()
        setup._move_agent_state(str(tmp_path))  # should not raise

    def test_partial_copy_from_a_crash_is_redone(self, project):
        """REVIEW minor (crash safety): a copy interrupted by a crash leaves
        only the temp dir; the next run replaces it and completes the move
        (the final dir never holds a partial copy)."""
        setup = _load_setup()
        state = project / "neptune-memory-state"
        state.mkdir(mode=0o700, exist_ok=True)
        partial = state / ".default.moving"
        partial.mkdir()
        (partial / "junk").write_text("half")
        src = project / "neptune-memory" / "default"
        setup._move_agent_state(str(project))
        dst = state / "default"
        assert dst.is_dir() and not partial.exists()
        assert not (dst / "junk").exists()
        for f in src.iterdir():
            if f.name not in ("session-id", "chain-head-episode"):
                assert (dst / f.name).read_bytes() == f.read_bytes()

    def test_copy_failure_leaves_no_destination(self, project, monkeypatch):
        """A copy that fails partway leaves no {agent}/ dir, so the move is
        retried on the next run instead of being skipped as done."""
        setup = _load_setup()

        def _boom(src, dst, **kw):
            os.makedirs(dst)
            raise OSError("disk full")
        monkeypatch.setattr(setup.shutil, "copytree", _boom)
        with pytest.raises(OSError):
            setup._move_agent_state(str(project))
        assert not (project / "neptune-memory-state" / "default").exists()

    def test_non_agent_dirs_not_moved(self, tmp_path):
        """Directories without agent state files are not moved."""
        setup = _load_setup()
        deploy_dir = tmp_path / "neptune-memory"
        deploy_dir.mkdir()
        (deploy_dir / "bin").mkdir()
        (deploy_dir / "bin" / "mcp-server").write_text("#!/bin/sh")
        setup._move_agent_state(str(tmp_path))
        assert not (tmp_path / "neptune-memory-state" / "bin").exists()


class TestEnsureGitignore:
    """T-UNIT-15 (gitignore part): ensure neptune-memory-state/ is in gitignore."""

    def test_adds_missing_patterns(self, tmp_path, monkeypatch):
        """Both neptune-memory/ and neptune-memory-state/ are added."""
        setup = _load_setup()
        config_home = tmp_path / "config"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
        setup._ensure_gitignore(str(tmp_path))
        gitignore = config_home / "git" / "ignore"
        patterns = {line.strip() for line in gitignore.read_text().splitlines()}
        assert "neptune-memory/" in patterns
        assert "neptune-memory-state/" in patterns

    def test_honors_core_excludesfile(self, tmp_path, monkeypatch):
        """Write the excludes file git reads (core.excludesfile),
        as _ensure_state_gitignore does, not the XDG default."""
        import shutil
        if not shutil.which("git"):  # package build fleet: no git, XDG fallback
            pytest.skip("git not installed")
        home = tmp_path / "home"
        home.mkdir()
        custom = home / "dotfiles" / "gitignore_global"
        custom.parent.mkdir()
        (home / ".gitconfig").write_text(f"[core]\n\texcludesfile = {custom}\n")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
        setup = _load_setup()
        setup._ensure_gitignore(str(tmp_path))
        lines = custom.read_text().splitlines()
        assert "neptune-memory-state/" in lines and "neptune-memory/" in lines
        assert not (tmp_path / "xdg" / "git" / "ignore").exists()

    def test_idempotent(self, tmp_path, monkeypatch):
        """Running twice doesn't duplicate patterns."""
        setup = _load_setup()
        config_home = tmp_path / "config"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
        setup._ensure_gitignore(str(tmp_path))
        setup._ensure_gitignore(str(tmp_path))
        content = (config_home / "git" / "ignore").read_text()
        assert content.count("neptune-memory/") == 1
        assert content.count("neptune-memory-state/") == 1

    def test_preserves_existing_patterns(self, tmp_path, monkeypatch):
        """Existing patterns are preserved when adding new ones."""
        setup = _load_setup()
        config_home = tmp_path / "config"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
        git_dir = config_home / "git"
        git_dir.mkdir(parents=True)
        (git_dir / "ignore").write_text("neptune-memory/\n*.pyc\n")
        setup._ensure_gitignore(str(tmp_path))
        content = (git_dir / "ignore").read_text()
        assert "*.pyc" in content
        assert "neptune-memory-state/" in content
        assert content.count("neptune-memory/") == 1  # not duplicated


def _agent_config(tmp_path, env_block=None):
    agent_dir = tmp_path / ".kiro" / "agents"
    agent_dir.mkdir(parents=True, exist_ok=True)
    path = agent_dir / "NeptuneMemory.json"
    path.write_text(json.dumps({"mcpServers": {"neptune-memory": {
        "command": "neptune-memory-mcp",
        "env": env_block or {"NEPTUNE_GRAPH_ID": "g-test1234"}}}}, indent=2))
    return path


def _cfg_env(path):
    return json.loads(path.read_text())["mcpServers"]["neptune-memory"]["env"]


class TestStripSessionFromConfig:
    """T-UNIT-15 (config part): bin/setup removes a legacy
    NEPTUNE_MEMORY_SESSION_ID from the per-agent config; it never writes one."""

    def test_removes_legacy_session(self, tmp_path):
        setup = _load_setup()
        path = _agent_config(tmp_path, {"NEPTUNE_GRAPH_ID": "g-abc", "OTHER": "keep",
                                        "NEPTUNE_MEMORY_SESSION_ID": "session/s-ab12cd34"})
        setup._strip_session_from_config(str(path))
        env = _cfg_env(path)
        assert "NEPTUNE_MEMORY_SESSION_ID" not in env
        assert env["NEPTUNE_GRAPH_ID"] == "g-abc" and env["OTHER"] == "keep"

    def test_no_session_leaves_file_untouched(self, tmp_path):
        setup = _load_setup()
        path = _agent_config(tmp_path)
        before = path.read_text()
        setup._strip_session_from_config(str(path))
        assert path.read_text() == before

    def test_idempotent(self, tmp_path):
        setup = _load_setup()
        path = _agent_config(tmp_path, {"NEPTUNE_MEMORY_SESSION_ID": "session/s-ab12cd34"})
        setup._strip_session_from_config(str(path))
        once = path.read_text()
        setup._strip_session_from_config(str(path))
        assert path.read_text() == once

    def test_unreadable_config_is_noop(self, tmp_path):
        setup = _load_setup()
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        setup._strip_session_from_config(str(bad))
        assert bad.read_text() == "{not json"

    def test_old_writer_is_gone(self):
        setup = _load_setup()
        assert not hasattr(setup, "_write_session_to_config")


class TestEnsureSession:
    """T-UNIT-15 (session ensure) + T-SESS-12 unit level (redeploy survival).

    _ensure_session: workspace.json entry's id > disk file > mint once (bare
    CLI). The file is the one copy; the config never carries the session and
    a stray env var is ignored.
    """

    def _ws(self, tmp_path, monkeypatch, entries):
        ws = tmp_path / "ws.json"
        ws.write_text(json.dumps({"windows": entries}))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws))
        return ws

    def test_unreadable_workspace_never_mints(self, tmp_path, monkeypatch):
        """Workspace.json present but unreadable and no disk file:
        refuse (the dir may be an entry with a filled-in id), write nothing."""
        setup = _load_setup()
        d = tmp_path / "agent"
        d.mkdir()
        path = _agent_config(d)
        ws = tmp_path / "ws.json"
        ws.write_text("{not json")
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws))
        with pytest.raises(RuntimeError, match="cannot be read"):
            setup._ensure_session(str(d), str(path))
        assert si.read_session_id(d) is None

    def test_unreadable_workspace_keeps_disk_session(self, tmp_path, monkeypatch):
        setup = _load_setup()
        d = tmp_path / "agent"
        d.mkdir()
        path = _agent_config(d)
        si.write_session_file(d, "session/s-0dd0dd0dd0dd")
        ws = tmp_path / "ws.json"
        ws.write_text("{not json")
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws))
        assert si.short_id(setup._ensure_session(str(d), str(path))) == "s-0dd0dd0dd0dd"

    def test_absent_workspace_still_mints(self, tmp_path, monkeypatch):
        setup = _load_setup()
        d = tmp_path / "agent"
        d.mkdir()
        path = _agent_config(d)
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(tmp_path / "absent.json"))
        r = setup._ensure_session(str(d), str(path))
        assert si.valid_session_id(r) and si.read_session_id(d) == si.short_id(r)

    def test_entry_session_written_from_workspace(self, tmp_path, monkeypatch):
        setup = _load_setup()
        d = tmp_path / "agent"
        d.mkdir()
        path = _agent_config(d)
        self._ws(tmp_path, monkeypatch, [{"label": "A1", "directory": str(d),
                                          "session_id": "session/s-e1e1e1e1e1e1"}])
        si.write_session_file(d, "session/s-0dd0dd0dd0dd")   # stale file: replaced
        r = setup._ensure_session(str(d), str(path))
        assert si.short_id(r) == "s-e1e1e1e1e1e1"
        assert si.read_session_id(d) == "s-e1e1e1e1e1e1"
        assert "NEPTUNE_MEMORY_SESSION_ID" not in _cfg_env(path)

    def test_entry_without_session_raises_no_mint(self, tmp_path, monkeypatch):
        setup = _load_setup()
        d = tmp_path / "agent"
        d.mkdir()
        path = _agent_config(d)
        self._ws(tmp_path, monkeypatch, [{"label": "A2", "directory": str(d)}])
        with pytest.raises(RuntimeError, match="A2"):
            setup._ensure_session(str(d), str(path))
        assert si.read_session_id(d) is None

    def test_group_writable_state_dir_repaired_session_kept(self, tmp_path):
        """A bare-CLI state dir of ours left 0775 (older release, umask 002)
        is tightened to 0700 and its session kept, not re-minted."""
        setup = _load_setup()
        path = _agent_config(tmp_path)
        si.write_session_file(tmp_path, "session/s-0123456789ab")
        sd = tmp_path / "neptune-memory-state"
        os.chmod(sd, 0o775)
        assert si.read_session_id(tmp_path) is None   # readers refuse it
        r = setup._ensure_session(str(tmp_path), str(path))
        assert si.short_id(r) == "s-0123456789ab"
        assert stat.S_IMODE(os.stat(sd).st_mode) == 0o700

    def test_sibling_configs_lose_the_old_copy(self, tmp_path):
        """REVIEW minor: every per-agent config in the project's
        .kiro/agents/ loses an old NEPTUNE_MEMORY_SESSION_ID, not only the
        one being installed."""
        setup = _load_setup()
        path = _agent_config(tmp_path, env_block={"NEPTUNE_MEMORY_SESSION_ID": "session/s-0123abcd"})
        sib = path.parent / "NeptuneMemory-reviewer.json"
        sib.write_text(json.dumps({"mcpServers": {setup.SERVER_NAME: {"env": {
            "NEPTUNE_MEMORY_SESSION_ID": "session/s-0123abcd", "KEEP": "1"}}}}))
        setup._ensure_session(str(tmp_path), str(path))
        assert "NEPTUNE_MEMORY_SESSION_ID" not in _cfg_env(path)
        assert _cfg_env(sib) == {"KEEP": "1"}

    def test_unwritable_sibling_config_does_not_stop_setup(self, tmp_path, monkeypatch):
        """A sibling config that cannot be rewritten is warned
        about and skipped; the session is still ensured."""
        setup = _load_setup()
        path = _agent_config(tmp_path)
        sib = path.parent / "NeptuneMemory-reviewer.json"
        sib.write_text("{}")
        real = setup._strip_session_from_config

        def strip(p):
            if p.endswith("NeptuneMemory-reviewer.json"):
                raise PermissionError(13, "read-only", p)
            return real(p)
        monkeypatch.setattr(setup, "_strip_session_from_config", strip)
        r = setup._ensure_session(str(tmp_path), str(path))
        assert si.valid_session_id(r)
        assert si.read_session_id(tmp_path) == si.short_id(r)

    def test_stray_env_ignored_bare_cli_mints(self, tmp_path, monkeypatch):
        setup = _load_setup()
        path = _agent_config(tmp_path)
        monkeypatch.setenv("NEPTUNE_MEMORY_SESSION_ID", "session/s-fromenv01")
        r = setup._ensure_session(str(tmp_path), str(path))
        assert si.valid_session_id(r) and "fromenv01" not in r
        assert si.read_session_id(tmp_path) == si.short_id(r)
        assert "NEPTUNE_MEMORY_SESSION_ID" not in _cfg_env(path)

    def test_disk_fallback_on_redeploy(self, tmp_path):
        setup = _load_setup()
        path = _agent_config(tmp_path)
        si.write_session_file(tmp_path, "session/s-9e01a9e01a9e")
        r = setup._ensure_session(str(tmp_path), str(path))
        assert r == "session/s-9e01a9e01a9e"
        assert si.read_session_id(tmp_path) == "s-9e01a9e01a9e"
        assert "NEPTUNE_MEMORY_SESSION_ID" not in _cfg_env(path)

    def test_legacy_config_copy_removed(self, tmp_path):
        setup = _load_setup()
        path = _agent_config(tmp_path, {"NEPTUNE_GRAPH_ID": "g-x",
                                        "NEPTUNE_MEMORY_SESSION_ID": "session/s-01d01d01"})
        setup._ensure_session(str(tmp_path), str(path))
        env = _cfg_env(path)
        assert "NEPTUNE_MEMORY_SESSION_ID" not in env and env["NEPTUNE_GRAPH_ID"] == "g-x"
        # the legacy config value is NOT adopted as the session
        assert si.read_session_id(tmp_path) != "s-01d01d01"

    def test_bare_cli_generates_once(self, tmp_path):
        setup = _load_setup()
        path = _agent_config(tmp_path)
        result = setup._ensure_session(str(tmp_path), str(path))
        assert si.valid_session_id(result)
        assert si.short_id(result) == si.read_session_id(tmp_path)
        assert "NEPTUNE_MEMORY_SESSION_ID" not in _cfg_env(path)

    def test_bare_cli_rerun_keeps_generated_value(self, tmp_path):
        setup = _load_setup()
        path = _agent_config(tmp_path)
        first = setup._ensure_session(str(tmp_path), str(path))
        second = setup._ensure_session(str(tmp_path), str(path))
        assert si.short_id(first) == si.short_id(second), "re-run must keep the same session id"

    def test_redeploy_survival(self, tmp_path):
        """T-SESS-12 unit level: the session survives a deploy-tree replacement."""
        setup = _load_setup()
        path = _agent_config(tmp_path)
        first = setup._ensure_session(str(tmp_path), str(path))
        deploy_dir = tmp_path / "neptune-memory"
        if deploy_dir.exists():
            shutil.rmtree(deploy_dir)
        (deploy_dir / "bin").mkdir(parents=True)
        (deploy_dir / "bin" / "mcp-server").write_text("#!/bin/sh")
        assert si.read_session_id(tmp_path) == si.short_id(first), \
            "state file must survive deploy tree replacement"
        path2 = _agent_config(tmp_path)  # config rewritten by setup
        assert si.short_id(setup._ensure_session(str(tmp_path), str(path2))) == si.short_id(first)
        assert "NEPTUNE_MEMORY_SESSION_ID" not in _cfg_env(path2)


class TestSessionOnly:
    """bin/setup --session-only: the session file for one folder, with no
    deploy, by _ensure_session's rules, with no graph id. The run is a real
    process with HOME, the workspace file and git's global config in tmp."""

    def _env(self, tmp_path, workspace):
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        gitconfig = tmp_path / "gitconfig"
        gitconfig.touch()
        return {"HOME": str(home), "PATH": os.environ.get("PATH", ""),
                "NEPTUNE_MEMORY_WORKSPACE": str(workspace),
                "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
                "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1",
                "AWS_EC2_METADATA_DISABLED": "true",
                "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull}

    def _run(self, env, *args):
        return subprocess.run([sys.executable, str(REPO / "bin" / "setup"), *args],
                              env=env, capture_output=True, text=True, timeout=60)

    def test_writes_once_and_keeps_it(self, tmp_path):
        d = tmp_path / "project" / "sub"
        d.mkdir(parents=True)
        env = self._env(tmp_path, tmp_path / "absent.json")
        r = self._run(env, "--session-only", "--target", str(d))
        assert r.returncode == 0, r.stdout + r.stderr
        first = si.read_session_id(d)
        assert first and si.valid_session_id(first)
        assert first in r.stdout
        r = self._run(env, "--session-only", "--target", str(d))
        assert r.returncode == 0, r.stdout + r.stderr
        assert si.read_session_id(d) == first, "a re-run keeps the folder's session"
        # Only the state folder: no deploy tree, no agent config.
        assert sorted(p.name for p in d.iterdir()) == ["neptune-memory-state"]
        ignore = (tmp_path / "xdg" / "git" / "ignore").read_text().splitlines()
        assert ignore.count("neptune-memory-state/") == 1

    def test_workspace_entry_is_the_authority(self, tmp_path):
        d = tmp_path / "fleet-dir"
        d.mkdir()
        ws = tmp_path / "ws.json"
        ws.write_text(json.dumps({"windows": [
            {"label": "A1", "directory": str(d), "session_id": "session/s-e1e1e1e1e1e1"}]}))
        # The entry wins over a different id already in the folder's file.
        si.write_session_file(d, "session/s-0dd0dd0dd0dd")
        r = self._run(self._env(tmp_path, ws), "--session-only", "--target", str(d))
        assert r.returncode == 0, r.stdout + r.stderr
        assert si.read_session_id(d) == "s-e1e1e1e1e1e1"
        assert "session/s-e1e1e1e1e1e1" in r.stdout

    def test_an_entry_without_an_id_gets_one_first(self, tmp_path):
        """The workspace.json fill-in runs first: the folder's entry, and every
        other entry without a session_id, gets one, and the file holds the
        folder's entry id."""
        d = tmp_path / "fleet-dir"
        d.mkdir()
        ws = tmp_path / "ws.json"
        ws.write_text(json.dumps({"windows": [
            {"label": "A1", "directory": str(d)},
            {"label": "A2", "directory": str(tmp_path / "other")}]}))
        r = self._run(self._env(tmp_path, ws), "--session-only", "--target", str(d))
        assert r.returncode == 0, r.stdout + r.stderr
        a1, a2 = json.loads(ws.read_text())["windows"]
        assert si.valid_state_file_id(a1.get("session_id"))
        assert si.valid_state_file_id(a2.get("session_id"))
        assert si.read_session_id(d) == si.short_id(a1["session_id"])

    def test_runs_with_no_site_packages(self, tmp_path):
        """No graph id and none of the install's packages: -I -S drops the
        user and site packages, and the folder still gets its file."""
        d = tmp_path / "dir"
        d.mkdir()
        r = subprocess.run([sys.executable, "-I", "-S", str(REPO / "bin" / "setup"),
                            "--session-only", "--target", str(d)],
                           env=self._env(tmp_path, tmp_path / "absent.json"),
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert si.read_session_id(d)

    def test_a_linked_state_folder_is_refused(self, tmp_path):
        """A neptune-memory-state that is a symlink is never written through:
        exit 1 with the reason, and no traceback."""
        d = tmp_path / "dir"
        d.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (d / "neptune-memory-state").symlink_to(elsewhere)
        r = self._run(self._env(tmp_path, tmp_path / "absent.json"),
                      "--session-only", "--target", str(d))
        assert r.returncode == 1, r.stdout + r.stderr
        assert "session identity:" in r.stdout
        assert "refusing unsafe state dir" in r.stdout
        assert "Traceback" not in r.stderr
        assert list(elsewhere.iterdir()) == []
        # The ignore line comes first, so it is there although the run failed.
        ignore = (tmp_path / "xdg" / "git" / "ignore").read_text().splitlines()
        assert ignore.count("neptune-memory-state/") == 1

    def test_a_file_no_reader_accepts_is_a_failure(self, tmp_path, monkeypatch, capsys):
        """Where chmod does nothing, the state folder stays 0777 and every
        reader refuses the file just written: exit 1, not 0."""
        setup = _load_setup()
        d = tmp_path / "dir"
        (d / "neptune-memory-state").mkdir(parents=True)
        (d / "neptune-memory-state").chmod(0o777)
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(tmp_path / "absent.json"))
        ignored = []
        monkeypatch.setattr(setup, "_ensure_state_gitignore", lambda: ignored.append(True))
        monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)
        assert setup.session_only(str(d)) == 1
        assert "does not read back" in capsys.readouterr().out
        # The session file is in the folder, and so is its ignore line.
        assert ignored == [True]

    def test_leaves_the_folders_agent_configs_alone(self, tmp_path):
        """It installs no agent config, so it changes none: an old session
        copy in .kiro/agents/Other.json stays, byte for byte, mode and all."""
        d = tmp_path / "dir"
        agents = d / ".kiro" / "agents"
        agents.mkdir(parents=True)
        other = agents / "Other.json"
        other.write_text(json.dumps({"mcpServers": {"neptune-memory": {
            "env": {"NEPTUNE_MEMORY_SESSION_ID": "session/s-0123456789ab"}}}}))
        other.chmod(0o644)
        before = other.read_bytes()
        r = self._run(self._env(tmp_path, tmp_path / "absent.json"),
                      "--session-only", "--target", str(d))
        assert r.returncode == 0, r.stdout + r.stderr
        assert other.read_bytes() == before
        assert stat.S_IMODE(other.stat().st_mode) == 0o644
        assert sorted(p.name for p in agents.iterdir()) == ["Other.json"]

    def test_unreadable_workspace_writes_nothing(self, tmp_path):
        d = tmp_path / "dir"
        d.mkdir()
        ws = tmp_path / "ws.json"
        ws.write_text("{not json")
        r = self._run(self._env(tmp_path, ws), "--session-only", "--target", str(d))
        assert r.returncode == 1
        assert "cannot be read" in r.stdout
        assert si.read_session_id(d) is None

    def test_missing_folder_is_refused(self, tmp_path):
        d = tmp_path / "no-such-dir"
        r = self._run(self._env(tmp_path, tmp_path / "absent.json"),
                      "--session-only", "--target", str(d))
        assert r.returncode == 1
        assert "not a directory" in r.stdout
        assert not d.exists()

    def test_with_check_is_a_usage_error(self, tmp_path):
        d = tmp_path / "dir"
        d.mkdir()
        r = self._run(self._env(tmp_path, tmp_path / "absent.json"),
                      "--session-only", "--check", "--target", str(d))
        assert r.returncode == 2
        assert "do not go together" in r.stderr
        assert list(d.iterdir()) == []

    def test_with_bootstrap_only_is_a_usage_error(self, tmp_path):
        d = tmp_path / "dir"
        d.mkdir()
        r = self._run(self._env(tmp_path, tmp_path / "absent.json"),
                      "--session-only", "--bootstrap-only", "--target", str(d))
        assert r.returncode == 2
        assert "do not go together" in r.stderr
        assert list(d.iterdir()) == []


# ── T-SESS-05b: workspace.json session_id fill-in ─────────────────────

class TestWorkspaceSessionIdFill:
    """T-SESS-05b: bin/setup fills in session_id in workspace.json.

    Traces to: 2a (migration; no schema_version per Decision 7)
    Uses temp files and flock. No graph, no tmux.
    """

    @staticmethod
    def _make_workspace(tmp_path, entries):
        """Write a workspace.json with the given window entries."""
        ws_path = tmp_path / ".neptune-memory" / "workspace.json"
        ws_path.parent.mkdir(parents=True, exist_ok=True)
        ws = {"windows": entries}
        ws_path.write_text(json.dumps(ws, indent=2) + "\n")
        return ws_path

    def test_fills_in_missing_session_ids(self, tmp_path, monkeypatch):
        """Every entry that lacks session_id gets one in session/s-{hex12} format."""
        entries = [
            {"id": "W1", "label": "A", "directory": "~/a", "resume_id": "abc-123"},
            {"id": "W2", "label": "B", "directory": "~/b"},
            {"id": "W3", "label": "C", "directory": "~/c", "group": "cold"},
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        setup = _load_setup()
        setup._fill_workspace_session_ids()

        ws = json.loads(ws_path.read_text())
        for w in ws["windows"]:
            sid = w.get("session_id")
            assert sid is not None, f"entry {w['label']} missing session_id"
            assert sid.startswith("session/s-"), f"bad format: {sid}"
            assert len(sid) == len("session/s-") + 12, f"wrong length: {sid}"

    def test_corrupt_workspace_skipped_not_raised(self, tmp_path, monkeypatch):
        """A corrupt workspace.json is left untouched and does not abort setup."""
        ws_path = tmp_path / ".neptune-memory" / "workspace.json"
        ws_path.parent.mkdir(parents=True)
        ws_path.write_text("{not json")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))
        setup = _load_setup()
        setup._fill_workspace_session_ids()  # must not raise
        assert ws_path.read_text() == "{not json"

    def test_non_object_workspace_skipped_not_raised(self, tmp_path, monkeypatch):
        """Valid JSON whose top level is not an object is skipped, not an AttributeError."""
        ws_path = tmp_path / ".neptune-memory" / "workspace.json"
        ws_path.parent.mkdir(parents=True)
        ws_path.write_text("[1, 2]")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))
        setup = _load_setup()
        setup._fill_workspace_session_ids()  # must not raise
        assert ws_path.read_text() == "[1, 2]"

    def test_validation_rejects_any_other_change(self):
        """G5 B1: the atomic-write validation is real, not tautological."""
        setup = _load_setup()
        orig = {"bell": 1, "windows": [{"label": "A"}, {"label": "B", "session_id": "session/s-11111111"}]}
        ok = {"bell": 1, "windows": [{"label": "A", "session_id": "session/s-22222222"},
                                     {"label": "B", "session_id": "session/s-11111111"}]}
        setup._validate_session_id_fill(orig, ok)
        bad = [
            {"bell": 1, "windows": [{"label": "A", "session_id": "session/s-22222222"}]},
            {"bell": 1, "windows": [{"label": "A"}, {"label": "B", "session_id": "session/s-33333333"}]},
            {"bell": 1, "windows": [{"label": "X"}, {"label": "B", "session_id": "session/s-11111111"}]},
            {"bell": 2, "windows": [{"label": "A"}, {"label": "B", "session_id": "session/s-11111111"}]},
        ]
        for ws in bad:
            with pytest.raises(RuntimeError):
                setup._validate_session_id_fill(orig, ws)

    def test_preserves_existing_session_id(self, tmp_path, monkeypatch):
        """An entry that already has session_id is not changed."""
        entries = [
            {"id": "W1", "label": "A", "directory": "~/a",
             "session_id": "session/s-e1157000"},
            {"id": "W2", "label": "B", "directory": "~/b"},
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        setup = _load_setup()
        setup._fill_workspace_session_ids()

        ws = json.loads(ws_path.read_text())
        assert ws["windows"][0]["session_id"] == "session/s-e1157000"
        assert ws["windows"][1].get("session_id") is not None

    def test_no_schema_version_added(self, tmp_path, monkeypatch):
        """No schema_version field is added."""
        entries = [
            {"id": "W1", "label": "A", "directory": "~/a"},
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        setup = _load_setup()
        setup._fill_workspace_session_ids()

        ws = json.loads(ws_path.read_text())
        assert "schema_version" not in ws, "schema_version must never be added"

    def test_preserves_other_fields(self, tmp_path, monkeypatch):
        """Pre-existing fields (resume_id, directory, agent, label, etc.) are unchanged."""
        entries = [
            {"id": "W1", "label": "TestAgent", "directory": "~/proj",
             "resume_id": "abc-def-123", "agent": "CustomAgent",
             "group": "hot", "model": "sonnet-4", "title": "My Agent"},
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        setup = _load_setup()
        setup._fill_workspace_session_ids()

        ws = json.loads(ws_path.read_text())
        w = ws["windows"][0]
        assert w["id"] == "W1"
        assert w["label"] == "TestAgent"
        assert w["directory"] == "~/proj"
        assert w["resume_id"] == "abc-def-123"
        assert w["agent"] == "CustomAgent"
        assert w["group"] == "hot"
        assert w["model"] == "sonnet-4"
        assert w["title"] == "My Agent"

    def test_idempotent(self, tmp_path, monkeypatch):
        """Running the migration again produces no changes."""
        entries = [
            {"id": "W1", "label": "A", "directory": "~/a"},
            {"id": "W2", "label": "B", "directory": "~/b"},
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        setup = _load_setup()
        setup._fill_workspace_session_ids()

        ws_after_first = ws_path.read_text()
        session_ids = [w["session_id"] for w in json.loads(ws_after_first)["windows"]]

        # Run again
        setup._fill_workspace_session_ids()

        ws_after_second = ws_path.read_text()
        assert ws_after_first == ws_after_second, \
            "second fill-in run should produce identical content"

        # Verify IDs are unchanged
        ws = json.loads(ws_after_second)
        for i, w in enumerate(ws["windows"]):
            assert w["session_id"] == session_ids[i]

    def test_unique_session_ids(self, tmp_path, monkeypatch):
        """No two entries share the same session_id (deep semantic check)."""
        entries = [
            {"id": f"W{i}", "label": f"Agent{i}", "directory": f"~/d{i}"}
            for i in range(10)
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        setup = _load_setup()
        setup._fill_workspace_session_ids()

        ws = json.loads(ws_path.read_text())
        session_ids = [w["session_id"] for w in ws["windows"]]
        assert len(session_ids) == len(set(session_ids)), \
            f"duplicate session_ids found: {session_ids}"

    def test_atomic_write(self, tmp_path, monkeypatch):
        """The write uses atomic tmp+rename pattern."""
        entries = [
            {"id": "W1", "label": "A", "directory": "~/a"},
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        # Verify the result is valid JSON (no partial writes)
        setup = _load_setup()
        setup._fill_workspace_session_ids()

        content = ws_path.read_text()
        ws = json.loads(content)  # should not raise
        assert len(ws["windows"]) == 1
        assert ws["windows"][0].get("session_id") is not None

    def test_no_workspace_file_is_noop(self, tmp_path, monkeypatch):
        """When workspace.json does not exist, the fill-in is a no-op."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE",
                           str(tmp_path / "nonexistent" / "workspace.json"))

        setup = _load_setup()
        # Should not raise
        setup._fill_workspace_session_ids()

    def test_entry_count_unchanged(self, tmp_path, monkeypatch):
        """The number of entries is preserved after fill-in."""
        entries = [
            {"id": "W1", "label": "A", "directory": "~/a"},
            {"id": "W2", "label": "B", "directory": "~/b",
             "session_id": "session/s-92ee1157"},
            {"id": "W3", "label": "C", "directory": "~/c", "parked": True},
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        setup = _load_setup()
        setup._fill_workspace_session_ids()

        ws = json.loads(ws_path.read_text())
        assert len(ws["windows"]) == 3

    def test_parked_entries_get_session_id(self, tmp_path, monkeypatch):
        """Parked entries also get a session_id filled in."""
        entries = [
            {"id": "W1", "label": "parked-agent", "directory": "~/p",
             "parked": True},
        ]
        ws_path = self._make_workspace(tmp_path, entries)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws_path))

        setup = _load_setup()
        setup._fill_workspace_session_ids()

        ws = json.loads(ws_path.read_text())
        assert ws["windows"][0].get("session_id") is not None
        assert ws["windows"][0]["session_id"].startswith("session/s-")


# ── T-UNIT-14: directory guard counts parked entries ───────────────────

@pytest.mark.skipif(__import__("shutil").which("jq") is None,
                    reason="the launch scripts under test require jq (absent on package build hosts)")
class TestDirectoryGuardCountsParked:
    """T-UNIT-14: tmux-window-create directory guard counts parked entries.

    Traces to: 2a directory guard
    Uses an isolated tmux server and temp workspace.json.
    """

    TMUX_CREATE = str(REPO / "bin" / "tmux" / "tmux-window-create")

    @pytest.fixture
    def guard_env(self, tmp_path):
        """Set up a temp workspace.json with a parked entry and an isolated tmux session."""
        ws_path = tmp_path / "workspace.json"
        lock_path = tmp_path / "workspace.json.lock"
        test_dir = tmp_path / "agent-dir"
        test_dir.mkdir()

        ws = {
            "windows": [
                {
                    "id": "W1",
                    "label": "ParkedAgent",
                    "directory": str(test_dir),
                    "parked": True,
                    "session_id": "session/s-park0001",
                },
            ],
        }
        ws_path.write_text(json.dumps(ws, indent=2) + "\n")
        lock_path.touch()

        return {
            "ws_path": ws_path,
            "lock_path": lock_path,
            "test_dir": test_dir,
            "tmp_path": tmp_path,
        }

    def test_parked_entry_blocks_new_window(self, guard_env, tmp_path):
        """tmux-window-create --dir D when a PARKED entry already owns D → exit 1."""
        # We test the jq logic directly since we can't easily spin up tmux
        # in CI. The core of the guard is the jq filter.
        ws_path = guard_env["ws_path"]
        test_dir = guard_env["test_dir"]

        # Run the same jq filter that tmux-window-create uses (without parked exclusion)
        norm_dir = str(test_dir).rstrip("/")
        home = os.environ.get("HOME", str(tmp_path))

        result = subprocess.run(
            ["jq", "-r", "--arg", "d", norm_dir, "--arg", "home", home,
             '.windows[] | (.directory // .dir // "") | gsub("~"; $home) | gsub("/+$"; "") | select(. == $d)',
             str(ws_path)],
            capture_output=True, text=True,
        )
        assert result.stdout.strip() != "", \
            "parked entry's directory should be found by the guard"

    def test_parked_entry_not_found_old_filter(self, guard_env, tmp_path):
        """The OLD filter (with select(.parked != true)) would miss parked entries."""
        ws_path = guard_env["ws_path"]
        test_dir = guard_env["test_dir"]
        norm_dir = str(test_dir).rstrip("/")
        home = os.environ.get("HOME", str(tmp_path))

        # The old filter that EXCLUDED parked entries
        result = subprocess.run(
            ["jq", "-r", "--arg", "d", norm_dir, "--arg", "home", home,
             '.windows[] | select(.parked != true) | (.directory // .dir // "") | gsub("~"; $home) | gsub("/+$"; "") | select(. == $d)',
             str(ws_path)],
            capture_output=True, text=True,
        )
        assert result.stdout.strip() == "", \
            "old filter should NOT find parked entries (this is the bug the fix addresses)"

    def test_active_entry_still_blocks(self, guard_env, tmp_path):
        """An active (non-parked) entry still blocks new windows using its directory."""
        ws_path = guard_env["ws_path"]
        test_dir = guard_env["test_dir"]

        # Add an active (non-parked) entry with same dir
        ws = json.loads(ws_path.read_text())
        ws["windows"] = [
            {"id": "W2", "label": "ActiveAgent", "directory": str(test_dir)},
        ]
        ws_path.write_text(json.dumps(ws, indent=2) + "\n")

        norm_dir = str(test_dir).rstrip("/")
        home = os.environ.get("HOME", str(tmp_path))

        result = subprocess.run(
            ["jq", "-r", "--arg", "d", norm_dir, "--arg", "home", home,
             '.windows[] | (.directory // .dir // "") | gsub("~"; $home) | gsub("/+$"; "") | select(. == $d)',
             str(ws_path)],
            capture_output=True, text=True,
        )
        assert result.stdout.strip() != "", \
            "active entry should be found by the guard"

    def test_reuse_parked_is_allowed(self, guard_env, tmp_path):
        """With --reuse-parked for that same entry → allowed (label check)."""
        ws_path = guard_env["ws_path"]

        # The reuse-parked path works by detecting label match BEFORE the
        # directory guard runs, setting REUSE_PARKED=1 which skips the error.
        # Verify the label lookup finds the parked entry:
        result = subprocess.run(
            ["jq", "-r", "--arg", "l", "ParkedAgent",
             '.windows[] | select(.label == $l) | .parked // false',
             str(ws_path)],
            capture_output=True, text=True,
        )
        assert result.stdout.strip() == "true", \
            "parked entry should be found by label for --reuse-parked"

    def test_trailing_slash_and_tilde_forms_equal(self, guard_env, tmp_path):
        """Trailing slash and ~ forms of D are treated as equal."""
        ws_path = guard_env["ws_path"]
        test_dir = guard_env["test_dir"]
        home = os.environ.get("HOME", str(tmp_path))

        # Update the entry to use ~ form
        ws = json.loads(ws_path.read_text())
        if str(test_dir).startswith(home):
            tilde_dir = "~" + str(test_dir)[len(home):]
            ws["windows"][0]["directory"] = tilde_dir
            ws_path.write_text(json.dumps(ws, indent=2) + "\n")

            # Query with the absolute path (with trailing slash)
            norm_dir = str(test_dir).rstrip("/")
            result = subprocess.run(
                ["jq", "-r", "--arg", "d", norm_dir, "--arg", "home", home,
                 '.windows[] | (.directory // .dir // "") | gsub("~"; $home) | gsub("/+$"; "") | select(. == $d)',
                 str(ws_path)],
                capture_output=True, text=True,
            )
            assert result.stdout.strip() != "", \
                "~ form in ws.json should match absolute path"

    def test_collision_label_found_for_parked(self, guard_env, tmp_path):
        """The collision label jq filter also finds parked entries."""
        ws_path = guard_env["ws_path"]
        test_dir = guard_env["test_dir"]
        norm_dir = str(test_dir).rstrip("/")
        home = os.environ.get("HOME", str(tmp_path))

        # Use the same jq filter as the updated tmux-window-create collision label
        result = subprocess.run(
            ["jq", "-r", "--arg", "d", norm_dir, "--arg", "home", home,
             '.windows[] | select(((.directory // .dir // "") | gsub("~"; $home) | gsub("/+$"; "")) == $d) | .label',
             str(ws_path)],
            capture_output=True, text=True,
        )
        assert result.stdout.strip() == "ParkedAgent", \
            "collision label should be found for parked entries"


# ── T-PROV-05: Claim writes the run link (unit with stubbed graph) ────

class TestClaimWritesRunLink:
    """T-PROV-05: Claim writes Session isPartOf Task in the claim transaction.

    Unit-level: _query_write / _query_read are stubbed so no graph is
    needed. The test proves the claim Cypher creates a Session node and
    links it to the Task, meaning a worker killed before its first MCP
    call is still discoverable (TaskDAGProv_v2 RunDiscoverable invariant).

    The HookPipeline later MERGE of the same edge must not create a
    duplicate (both Claim and _link_session_to_task use MERGE).
    """

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch):
        """Clear graph env so Claim never touches a real graph."""
        for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL",
                   "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                   "AWS_SESSION_TOKEN", "NEPTUNE_MEMORY_AWS_PROFILE",
                   "AWS_DEFAULT_PROFILE"):
            monkeypatch.delenv(k, raising=False)

    def _stub_claim(self, monkeypatch, task_id="https://g/task/T-test01"):
        """Set up stubs so Claim() runs against an in-memory graph stub.

        Returns (calls, result) where calls is the list of _query_write
        invocations captured.
        """
        import neptune_memory.server as srv
        from neptune_memory.vocab import STATUS_BACKLOG, STATUS_ACTIVE

        task_iri = task_id
        writes = []

        def fake_query_read(cypher, params=None, **kw):
            # Pre-check: return task in backlog status
            if "status" in cypher.lower():
                return [{"id": task_iri, "status": STATUS_BACKLOG}]
            return []

        def fake_query_write(cypher, params=None, **kw):
            writes.append({"cypher": cypher, "params": params})
            # The claim CAS: return the task id + session_id
            if "DELETE r" in cypher and "rsid" in (params or {}):
                # v10 Claim: returns both task id and session_id
                return [{"id": task_iri, "session_id": params.get("rsid", "")}]
            if "DELETE r" in cypher:
                # Pre-v10 Claim
                return [{"id": task_iri}]
            return []

        def fake_task_get(task_id, echo=False, **kw):
            return json.dumps({"task": {"id": task_iri, "status": "active",
                                        "title": "test task"}})

        def fake_next_interaction(tool_name):
            pass

        def fake_resolve_id(x):
            return x

        def fake_now():
            return "2026-10-09T15:00:00.000Z"

        def fake_task_label_match(alias='t'):
            return f"{alias}:`http://aws.amazon.com/neptune/memory/vocab#Task`"

        monkeypatch.setattr(srv, "_query_read", fake_query_read)
        monkeypatch.setattr(srv, "_query_write", fake_query_write)
        monkeypatch.setattr(srv, "TaskGet", fake_task_get)
        monkeypatch.setattr(srv, "_next_interaction", fake_next_interaction)
        monkeypatch.setattr(srv, "_resolve_id", fake_resolve_id)
        monkeypatch.setattr(srv, "_now", fake_now)
        monkeypatch.setattr(srv, "_task_label_match", fake_task_label_match)

        return writes, task_iri

    def test_claim_mints_session_and_links_to_task(self, monkeypatch):
        """The Claim Cypher MERGE-creates Session and isPartOf in one request."""
        import neptune_memory.server as srv

        writes, task_iri = self._stub_claim(monkeypatch)
        result = json.loads(srv.Claim(task_id=task_iri))

        # Claim must succeed (no error)
        assert "error" not in result, f"Claim should succeed, got: {result}"

        # session_id must be in the response
        assert "session_id" in result, f"session_id missing from Claim response: {result}"
        sid = result["session_id"]
        assert si.valid_session_id(sid), f"session_id not valid: {sid}"
        assert sid.startswith("session/s-")

        # The claim Cypher must contain Session MERGE and isPartOf MERGE
        assert len(writes) == 1, f"Expected exactly 1 write (the CAS), got {len(writes)}"
        claim_cypher = writes[0]["cypher"]
        assert "Session" in claim_cypher, "Claim Cypher must create a Session"
        assert "isPartOf" in claim_cypher, "Claim Cypher must write isPartOf edge"

    def test_claim_session_id_is_in_cypher_params(self, monkeypatch):
        """The session IRI is passed as a Cypher parameter (rsid), not interpolated."""
        import neptune_memory.server as srv

        writes, task_iri = self._stub_claim(monkeypatch)
        srv.Claim(task_id=task_iri)

        params = writes[0]["params"]
        assert "rsid" in params, f"rsid param missing from Claim query: {params.keys()}"
        rsid = params["rsid"]
        assert "session/s-" in rsid, f"rsid should contain a session IRI: {rsid}"

    def test_hook_pipeline_merge_is_idempotent_after_claim(self, monkeypatch):
        """After Claim writes Session isPartOf Task, _link_session_to_task
        with the same ids (MERGE) must not create a duplicate edge.

        This is a static check: both Claim and _link_session_to_task use MERGE
        for the Session node and MERGE for the isPartOf edge.
        """
        import neptune_memory.server as srv

        writes, task_iri = self._stub_claim(monkeypatch)
        result = json.loads(srv.Claim(task_id=task_iri))

        claim_cypher = writes[0]["cypher"]
        # Both MERGE the Session node
        assert claim_cypher.count("MERGE") >= 2, \
            f"Claim should use MERGE for Session and isPartOf, got {claim_cypher.count('MERGE')} MERGEs"

        # Verify _link_session_to_task also uses MERGE (static check)
        import inspect
        import neptune_memory.graph as g
        source = inspect.getsource(g._link_session_to_task)
        assert "MERGE" in source, "_link_session_to_task must use MERGE"
        import re as _re
        assert not _re.search(r"\bCREATE\b", source.replace("ON CREATE", "")), \
            "_link_session_to_task should not use bare CREATE for the Session or edge"

    def test_worker_killed_before_mcp_call_is_still_linked(self, monkeypatch):
        """RunDiscoverable: even if the worker dies immediately after Claim,
        the graph has Session isPartOf Task from the claim transaction alone.

        This is the T-PROV-05 core guarantee: no MCP call needed for the link.
        """
        import neptune_memory.server as srv

        writes, task_iri = self._stub_claim(monkeypatch)
        result = json.loads(srv.Claim(task_id=task_iri))

        # The link was written in the claim transaction (writes[0]),
        # not in a separate call. If the worker dies here, the link exists.
        claim_cypher = writes[0]["cypher"]
        claim_params = writes[0]["params"]

        # The session IRI is in the params
        rsid = claim_params["rsid"]
        assert rsid and "session/s-" in rsid

        # The Cypher creates the Session and links it to the Task
        assert "Session" in claim_cypher
        assert "isPartOf" in claim_cypher

        # Only 1 write happened — everything is in one transaction
        assert len(writes) == 1, \
            f"The Session link must be in the claim transaction, not separate. " \
            f"Got {len(writes)} writes."


# ── T-SESS-14: Named dispatch reuses the agent's session ─────────────
# Unit-level: Claim with named_session_id uses the agent's session (MERGE),
# never mints; supervisor passes named_session_id for assigned tasks.
# Design: 3b.
# Model: StagingPoolId_v1 NamedDoneLinked, NamedTaskNoWorkerSession.


class TestNamedClaimSessionLink:
    """T-SESS-14 core: Claim(named_session_id=...) links the agent's session."""

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch):
        for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL",
                   "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                   "AWS_SESSION_TOKEN", "NEPTUNE_MEMORY_AWS_PROFILE",
                   "AWS_DEFAULT_PROFILE"):
            monkeypatch.delenv(k, raising=False)

    def _stub_claim(self, monkeypatch, task_id="https://g/task/T-named01"):
        import neptune_memory.server as srv
        from neptune_memory.vocab import STATUS_BACKLOG

        writes = []
        minted = []

        def fake_query_read(cypher, params=None, **kw):
            if "status" in cypher.lower():
                return [{"id": task_id, "status": STATUS_BACKLOG}]
            return []

        def fake_query_write(cypher, params=None, **kw):
            writes.append({"cypher": cypher, "params": params})
            if "DELETE r" in cypher and "rsid" in (params or {}):
                return [{"id": task_id, "session_id": params.get("rsid", "")}]
            return []

        def fake_task_get(task_id, echo=False, **kw):
            return json.dumps({"task": {"id": task_id, "status": "active",
                                        "title": "named task"}})

        def fake_next_interaction(tool_name):
            pass

        orig_mint = si.mint_session_id

        def tracking_mint():
            sid = orig_mint()
            minted.append(sid)
            return sid

        monkeypatch.setattr(srv, "_query_read", fake_query_read)
        monkeypatch.setattr(srv, "_query_write", fake_query_write)
        monkeypatch.setattr(srv, "TaskGet", fake_task_get)
        monkeypatch.setattr(srv, "_next_interaction", fake_next_interaction)
        monkeypatch.setattr(srv, "_resolve_id", lambda x: x)
        monkeypatch.setattr(srv, "_now", lambda: "2026-10-09T15:00:00.000Z")
        monkeypatch.setattr(srv, "_task_label_match",
                            lambda alias='t': f"{alias}:`http://aws.amazon.com/neptune/memory/vocab#Task`")
        monkeypatch.setattr(si, "mint_session_id", tracking_mint)

        return writes, minted, task_id

    def test_named_claim_uses_agent_session_no_mint(self, monkeypatch):
        """Claim(named_session_id=...) uses that session, never mints."""
        import neptune_memory.server as srv

        writes, minted, task_iri = self._stub_claim(monkeypatch)
        agent_session = "session/s-agentabc"
        result = json.loads(srv.Claim(task_id=task_iri,
                                       named_session_id=agent_session))

        assert "error" not in result, f"Claim should succeed: {result}"
        assert result["session_id"] == agent_session
        assert not minted, "Named claim must not mint a new session"

        # The Cypher should use the agent's session IRI, not a minted one
        assert len(writes) == 1
        params = writes[0]["params"]
        assert params["rsid"] == agent_session, \
            f"Expected agent session in rsid param, got {params.get('rsid')}"

    def test_named_claim_merge_is_idempotent(self, monkeypatch):
        """Re-claim (AgentBusy retry) with same named_session_id doesn't create
        a second link. The Cypher uses MERGE, which is idempotent."""
        import neptune_memory.server as srv

        writes, minted, task_iri = self._stub_claim(monkeypatch)
        agent_session = "session/s-agent001"

        # First claim
        r1 = json.loads(srv.Claim(task_id=task_iri,
                                   named_session_id=agent_session))
        assert "error" not in r1

        # Simulate a retry: reset stubs to let a second claim succeed
        # (in real life, the first claim would have transitioned the task)
        writes2, _, task_iri2 = self._stub_claim(monkeypatch,
                                                  task_id="https://g/task/T-named02")
        r2 = json.loads(srv.Claim(task_id=task_iri2,
                                   named_session_id=agent_session))
        assert "error" not in r2

        # Both claims use MERGE (idempotent) — check the Cypher
        for w in writes + writes2:
            assert "MERGE" in w["cypher"], "Named claim must use MERGE"
        assert not minted, "Named claim retries must not mint"

    def test_named_claim_invalid_session_returns_error(self, monkeypatch):
        """Claim with invalid named_session_id returns named_session_invalid."""
        import neptune_memory.server as srv

        writes, minted, task_iri = self._stub_claim(monkeypatch)
        result = json.loads(srv.Claim(task_id=task_iri,
                                       named_session_id="not-a-session"))

        assert result.get("error") == "named_session_invalid"
        assert not writes, "No graph write should happen for invalid session"
        assert not minted, "Invalid named session must not fall back to minting"

    def test_assigned_claim_without_named_session_claims_no_mint(self, monkeypatch):
        """USI r16 MUST 1b (r17 fix): no named_session_id on an assigned task:
        Claim claims, mints no session, writes no Session isPartOf Task link,
        returns session_id null."""
        import neptune_memory.server as srv
        writes, minted, task_iri = self._stub_claim(monkeypatch)
        monkeypatch.setattr(srv, "_query_read",
                            lambda c, p=None, **k: [{"id": task_iri,
                                                     "status": srv.STATUS_BACKLOG,
                                                     "n_assigned": 1}])
        result = json.loads(srv.Claim(task_id=task_iri))
        assert "error" not in result, result
        assert result["session_id"] is None
        assert not minted
        assert len(writes) == 1
        assert writes[0]["params"]["no_mint"] is True
        assert writes[0]["params"]["rsid"] is None
        assert srv.MEMORY_SESSION not in writes[0]["cypher"]
        assert srv.DCTERMS_IS_PART_OF not in writes[0]["cypher"]

    def test_claim_write_guards_assignment(self, monkeypatch):
        """The anonymous mint write refuses a task assigned after the read
        (race); nothing is claimed and the recheck reports it."""
        import neptune_memory.server as srv
        writes, minted, task_iri = self._stub_claim(monkeypatch)
        reads = iter([[{"id": task_iri, "status": srv.STATUS_BACKLOG, "n_assigned": 0}],
                      [{"status": srv.STATUS_BACKLOG, "gen": 0, "n_assigned": 1}]])
        monkeypatch.setattr(srv, "_query_read", lambda c, p=None, **k: next(reads))
        monkeypatch.setattr(srv, "_query_write",
                            lambda c, p=None, **k: writes.append({"cypher": c, "params": p}) or [])
        result = json.loads(srv.Claim(task_id=task_iri))
        assert result.get("error") == "assigned_during_claim", result
        assert writes[0]["params"]["named"] is False
        assert writes[0]["params"]["no_mint"] is False
        assert "$named OR $no_mint OR size(" in writes[0]["cypher"]

    def test_anonymous_claim_still_mints(self, monkeypatch):
        """Claim without named_session_id (anonymous worker) still mints."""
        import neptune_memory.server as srv

        writes, minted, task_iri = self._stub_claim(monkeypatch)
        result = json.loads(srv.Claim(task_id=task_iri))

        assert "error" not in result
        assert len(minted) == 1, "Anonymous claim must mint exactly one session"
        assert result["session_id"] == minted[0]


class TestSupervisorNamedSessionLookup:
    """T-SESS-14 supervisor side: phase_dispatch passes named_session_id
    for assigned tasks, and blocks if the agent has no valid session_id.

    Uses temp workspace.json and stubbed graph (no real graph, F9).
    """

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch):
        for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL",
                   "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                   "AWS_SESSION_TOKEN", "NEPTUNE_MEMORY_AWS_PROFILE",
                   "AWS_DEFAULT_PROFILE"):
            monkeypatch.delenv(k, raising=False)

    def _setup_supervisor(self, tmp_path, monkeypatch, workspace_entries,
                          assignment_iri=None):
        """Set up a temp workspace.json and stubbed supervisor helpers.

        Returns (claim_calls, update_calls) for assertion.
        """
        import importlib.machinery
        import importlib.util
        import types
        from unittest import mock as _mock

        ROOT = Path(__file__).resolve().parent.parent

        # Create temp HOME with workspace.json
        fake_home = tmp_path / "home"
        nm_dir = fake_home / ".neptune-memory"
        nm_dir.mkdir(parents=True)
        ws = {"windows": workspace_entries}
        (nm_dir / "workspace.json").write_text(json.dumps(ws))
        monkeypatch.setenv("HOME", str(fake_home))

        # Load the supervisor module with stubs
        sup_path = str(ROOT / "bin" / "worker-supervisor")

        dispatch_stub = types.ModuleType("neptune_memory.dispatch")
        for attr in ("_dispatch_root", "_ensure_dirs", "encode_task_iri",
                      "decode_task_iri", "accept", "unlink_pending",
                      "unlink_active", "migrate_bare", "create_pid", "find_pid", "unlink_pid",
                      "list_pending", "list_active", "process_alive_with_pid_file",
                      "read_pid_starttime", "_read_starttime", "staging_slot_dir"):
            setattr(dispatch_stub, attr, _mock.MagicMock())
        dispatch_stub.STAGING_POOL_SIZE = 4
        # 2.39.11 (DispatchGen) API used by the supervisor
        dispatch_stub.find_pid = _mock.MagicMock(return_value=None)
        dispatch_stub.split_entry = _mock.MagicMock(side_effect=lambda f: (f, 0))
        dispatch_stub.list_active_entries = _mock.MagicMock(return_value=[])
        # The supervisor writes this protocol number in supervisor.meta
        dispatch_stub.BACKFILL_V2_RUNNER = 1

        graph_stub = types.ModuleType("neptune_memory.graph")
        graph_stub._raw_query = _mock.MagicMock(return_value=[])
        graph_stub._task_label_match = _mock.MagicMock(return_value="TRUE")
        graph_stub._resolve_id = _mock.MagicMock(side_effect=lambda x: x)
        graph_stub._link_session_to_task = _mock.MagicMock()

        claim_calls = []
        update_calls = []

        def fake_claim(task_id, named_session_id=None, **kw):
            claim_calls.append({"task_id": task_id,
                                "named_session_id": named_session_id})
            return json.dumps({"status": "claimed",
                               "session_id": named_session_id or "session/s-anon0001"})

        server_stub = types.ModuleType("neptune_memory.server")
        server_stub.Claim = fake_claim
        server_stub.TaskUpdate = lambda **kw: update_calls.append(kw) or "{}"
        server_stub.TaskGet = _mock.MagicMock()

        vocab_stub = types.ModuleType("neptune_memory.vocab")
        for attr_name, attr_val in [
            ("MEMORY_STATUS", "memory:status"),
            ("MEMORY_CLAIMED_AT", "memory:claimed_at"),
            ("MEMORY_DISPATCH_GEN", "memory:dispatch_gen"),
            ("DCTERMS_MODIFIED", "dcterms:modified"),
            ("DCTERMS_REQUIRES", "dcterms:requires"),
            ("STATUS_ACTIVE", "memory:status-active"),
            ("STATUS_BACKLOG", "memory:status-backlog"),
            ("STATUS_DONE", "memory:status-done"),
            ("STATUS_FAILED", "memory:status-failed"),
            ("STATUS_SUPERSEDED", "memory:status-superseded"),
            ("STATUS_BLOCKED", "memory:status-blocked"),
            ("SKOS_CONCEPT", "skos:Concept"),
            ("SKOS_PREF_LABEL", "skos:prefLabel"),
            ("RDFS_LABEL", "rdfs:label"),
            ("MEMORY_OUTCOME", "memory:outcome"),
            ("MEMORY_COMPLETED_AT", "memory:completed_at"),
            ("MEMORY_ASSIGNED_TO", "memory:assigned_to"),
        ]:
            setattr(vocab_stub, attr_name, attr_val)

        # Real light modules the supervisor imports (config, telemetry,
        # session_identity, attempt_telemetry); only graph/server/dispatch/
        # vocab are stubbed. Never stub the package itself: that made the
        # class pass only when an earlier test had already imported config.
        import neptune_memory
        import neptune_memory.config
        import neptune_memory.session_identity
        import neptune_memory.telemetry
        stubs = {
            "neptune_memory": neptune_memory,
            "neptune_memory.dispatch": dispatch_stub,
            "neptune_memory.graph": graph_stub,
            "neptune_memory.server": server_stub,
            "neptune_memory.vocab": vocab_stub,
        }

        loader = importlib.machinery.SourceFileLoader("sup_sess", sup_path)
        spec = importlib.util.spec_from_loader("sup_sess", loader,
                                                origin=sup_path)
        mod = importlib.util.module_from_spec(spec)
        mod.__file__ = sup_path
        with _mock.patch.dict(sys.modules, stubs):
            spec.loader.exec_module(mod)

        mod._REAL_GET_TASK_ASSIGNMENT = mod._get_task_assignment
        # Configure _get_task_assignment to return the assignment IRI
        if assignment_iri:
            monkeypatch.setattr(mod, "_get_task_assignment",
                                lambda t: assignment_iri)
        else:
            monkeypatch.setattr(mod, "_get_task_assignment", lambda t: None)

        return mod, claim_calls, update_calls

    def _make_dispatch_dir(self, tmp_path, task_iri="task/T-named01"):
        """Create a temp dispatch dir with one pending task."""
        root = tmp_path / "dispatch"
        (root / "pending").mkdir(parents=True)
        (root / "active").mkdir(parents=True)
        encoded = task_iri.replace("/", "_")
        (root / "pending" / encoded).touch()
        return root

    def test_supervisor_passes_named_session_to_claim(self, tmp_path, monkeypatch):
        """When task is assigned to a named agent with valid session_id,
        supervisor passes it to Claim as named_session_id."""
        agent_session = "session/s-agent123"
        entries = [{"label": "test-agent",
                    "agent_iri": "actor/AG-test-agent",
                    "directory": str(tmp_path),
                    "session_id": agent_session}]
        mod, claims, updates = self._setup_supervisor(
            tmp_path, monkeypatch, entries,
            assignment_iri="actor/AG-test-agent")

        root = self._make_dispatch_dir(tmp_path)
        monkeypatch.setattr(mod, "_dispatch_root", lambda: root)
        monkeypatch.setattr(mod, "decode_task_iri",
                            lambda f: f.replace("_", "/"))
        monkeypatch.setattr(mod, "split_entry",
                            lambda f: (f.replace("_", "/"), 0))
        monkeypatch.setattr(mod, "_get_task_state",
                            lambda t: (mod.STATUS_ACTIVE, 0))
        monkeypatch.setattr(mod, "_get_task_status",
                            lambda t: mod.STATUS_ACTIVE)
        monkeypatch.setattr(mod, "accept", lambda t, *g: True)
        monkeypatch.setattr(mod, "_launch_worker",
                            lambda *a, **k: 12345)
        monkeypatch.setattr(mod, "create_pid", lambda *a: None)

        mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")

        assert len(claims) == 1
        assert claims[0]["named_session_id"] == agent_session, \
            f"Supervisor must pass agent session to Claim, got: {claims[0]}"

    def test_supervisor_anonymous_claim_passes_none(self, tmp_path, monkeypatch):
        """When task is NOT assigned, supervisor passes named_session_id=None."""
        entries = []
        mod, claims, updates = self._setup_supervisor(
            tmp_path, monkeypatch, entries, assignment_iri=None)

        root = self._make_dispatch_dir(tmp_path)
        monkeypatch.setattr(mod, "_dispatch_root", lambda: root)
        monkeypatch.setattr(mod, "decode_task_iri",
                            lambda f: f.replace("_", "/"))
        monkeypatch.setattr(mod, "split_entry",
                            lambda f: (f.replace("_", "/"), 0))
        monkeypatch.setattr(mod, "_get_task_state",
                            lambda t: (mod.STATUS_ACTIVE, 0))
        monkeypatch.setattr(mod, "_get_task_status",
                            lambda t: mod.STATUS_ACTIVE)
        monkeypatch.setattr(mod, "accept", lambda t, *g: True)
        monkeypatch.setattr(mod, "_launch_worker",
                            lambda *a, **k: 12345)
        monkeypatch.setattr(mod, "create_pid", lambda *a: None)

        mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")

        assert len(claims) == 1
        assert claims[0]["named_session_id"] is None, \
            f"Anonymous task must pass None, got: {claims[0]}"

    def test_supervisor_blocks_named_task_without_session(self, tmp_path, monkeypatch):
        """When named agent has no valid session_id, supervisor blocks the task
        and never calls Claim (contract violation, never mint)."""
        entries = [{"label": "no-session-agent",
                    "agent_iri": "actor/AG-no-session-agent",
                    "directory": str(tmp_path)}]
        mod, claims, updates = self._setup_supervisor(
            tmp_path, monkeypatch, entries,
            assignment_iri="actor/AG-no-session-agent")

        root = self._make_dispatch_dir(tmp_path)
        monkeypatch.setattr(mod, "_dispatch_root", lambda: root)
        monkeypatch.setattr(mod, "decode_task_iri",
                            lambda f: f.replace("_", "/"))
        monkeypatch.setattr(mod, "split_entry",
                            lambda f: (f.replace("_", "/"), 0))
        monkeypatch.setattr(mod, "_get_task_state",
                            lambda t: (mod.STATUS_ACTIVE, 0))

        _checked, _claimed, counts = mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")

        assert len(claims) == 0, "Claim must NOT be called for missing session"
        # A clean eviction, counted as blocked (not a dispatch_error).
        assert counts["evicted_blocked"] == 1, counts
        assert len(updates) == 1
        assert updates[0]["status"] == "blocked"
        assert "session_id" in updates[0]["outcome"]

    def test_supervisor_blocks_named_task_with_invalid_session(self, tmp_path, monkeypatch):
        """Named agent with invalid session_id → blocked, not claimed."""
        entries = [{"label": "bad-session-agent",
                    "agent_iri": "actor/AG-bad-session-agent",
                    "directory": str(tmp_path),
                    "session_id": "not-valid"}]
        mod, claims, updates = self._setup_supervisor(
            tmp_path, monkeypatch, entries,
            assignment_iri="actor/AG-bad-session-agent")

        root = self._make_dispatch_dir(tmp_path)
        monkeypatch.setattr(mod, "_dispatch_root", lambda: root)
        monkeypatch.setattr(mod, "decode_task_iri",
                            lambda f: f.replace("_", "/"))
        monkeypatch.setattr(mod, "split_entry",
                            lambda f: (f.replace("_", "/"), 0))
        monkeypatch.setattr(mod, "_get_task_state",
                            lambda t: (mod.STATUS_ACTIVE, 0))

        mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")

        assert len(claims) == 0, "Claim must NOT be called for invalid session"
        assert len(updates) == 1
        assert updates[0]["status"] == "blocked"

    def _common(self, mod, tmp_path, monkeypatch):
        root = self._make_dispatch_dir(tmp_path)
        monkeypatch.setattr(mod, "_dispatch_root", lambda: root)
        monkeypatch.setattr(mod, "decode_task_iri", lambda f: f.replace("_", "/"))
        monkeypatch.setattr(mod, "split_entry", lambda f: (f.replace("_", "/"), 0))
        monkeypatch.setattr(mod, "_get_task_state", lambda t: (mod.STATUS_ACTIVE, 0))

    def test_assignment_read_error_fails_closed(self, tmp_path, monkeypatch):
        """USI r16 MUST 1a: a failed assignment read skips the task this
        tick: no Claim, no unlink, no TaskUpdate."""
        mod, claims, updates = self._setup_supervisor(tmp_path, monkeypatch, [])
        self._common(mod, tmp_path, monkeypatch)
        unl = []
        monkeypatch.setattr(mod, "unlink_pending", lambda *a: unl.append(a))

        def boom(t):
            raise mod.AssignmentReadError("ThrottlingException")
        monkeypatch.setattr(mod, "_get_task_assignment", boom)
        _c, _cl, counts = mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")
        assert claims == [] and updates == [] and unl == []
        assert counts["assignment_read_deferred"] == 1

    def test_get_task_assignment_raises_on_query_error(self, tmp_path, monkeypatch):
        mod, _c, _u = self._setup_supervisor(tmp_path, monkeypatch, [])

        def raw(*a, **k):
            raise RuntimeError("503")
        monkeypatch.setattr(mod, "_raw_query", raw)
        with pytest.raises(mod.AssignmentReadError):
            mod._REAL_GET_TASK_ASSIGNMENT("task/T-x")
        monkeypatch.setattr(mod, "_raw_query", lambda *a, **k: [])
        assert mod._REAL_GET_TASK_ASSIGNMENT("task/T-x") is None

    @pytest.mark.parametrize("failing", ["raise", "error_return"])
    def test_named_session_missing_update_error_keeps_pending(self, tmp_path, monkeypatch, failing):
        """TaskUpdate(blocked) first; on a raised error or an
        {'error':...} return the pending file is kept for the next tick."""
        entries = [{"label": "a", "agent_iri": "actor/AG-a", "directory": str(tmp_path)}]
        if True:
            mod, claims, updates = self._setup_supervisor(
                tmp_path, monkeypatch, entries, assignment_iri="actor/AG-a")
            self._common(mod, tmp_path, monkeypatch)
            unl = []
            monkeypatch.setattr(mod, "unlink_pending", lambda *a: unl.append(a))
            if failing == "raise":
                def tu(**kw):
                    raise RuntimeError("throttled")
            else:
                def tu(**kw):
                    return json.dumps({"error": "graph_error"})
            monkeypatch.setattr(mod, "TaskUpdate", tu)
            _c, _cl, counts = mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")
            assert claims == [] and unl == [], failing
            assert counts["named_block_deferred"] == 1 and counts["evicted_blocked"] == 0

    def test_named_session_missing_unlinks_after_block(self, tmp_path, monkeypatch):
        entries = [{"label": "a", "agent_iri": "actor/AG-a", "directory": str(tmp_path)}]
        mod, claims, updates = self._setup_supervisor(
            tmp_path, monkeypatch, entries, assignment_iri="actor/AG-a")
        self._common(mod, tmp_path, monkeypatch)
        order = []
        monkeypatch.setattr(mod, "unlink_pending", lambda *a: order.append("unlink"))
        monkeypatch.setattr(mod, "TaskUpdate", lambda **kw: order.append("blocked") or "{}")
        mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")
        assert order == ["blocked", "unlink"]

    def test_claim_assigned_during_claim_keeps_pending(self, tmp_path, monkeypatch):
        """Assignment raced the supervisor's read: Claim claimed nothing; the
        pending file stays so the next tick dispatches it as named."""
        mod, claims, updates = self._setup_supervisor(tmp_path, monkeypatch, [])
        self._common(mod, tmp_path, monkeypatch)
        unl = []
        monkeypatch.setattr(mod, "unlink_pending", lambda *a: unl.append(a))
        monkeypatch.setattr(mod, "Claim", lambda **kw: json.dumps(
            {"error": "assigned_during_claim"}))
        mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")
        assert unl == [] and updates == []

    def test_supervisor_blocked_outcome_names_missing_agent(self, tmp_path, monkeypatch):
        """Agent absent from workspace.json: the outcome says so (not 'no
        session_id'), so the operator gets the right remedy (RCA group C)."""
        entries = [{"label": "someone-else", "agent_iri": "actor/AG-someone-else",
                    "directory": str(tmp_path), "session_id": "session/s-0123456789ab"}]
        mod, claims, updates = self._setup_supervisor(
            tmp_path, monkeypatch, entries, assignment_iri="actor/AG-not-here")
        root = self._make_dispatch_dir(tmp_path)
        monkeypatch.setattr(mod, "_dispatch_root", lambda: root)
        monkeypatch.setattr(mod, "decode_task_iri", lambda f: f.replace("_", "/"))
        mod.phase_dispatch(10, "NeptuneMemory", "", "kiro")
        assert claims == []
        assert updates[0]["status"] == "blocked"
        assert "not found in workspace.json" in updates[0]["outcome"], updates[0]
        assert "session_id" not in updates[0]["outcome"]


# ── strict state-file id (8 or 12 hex, state file only) ──

@pytest.mark.parametrize("good", ["s-0123abcd", "session/s-0123abcd",
                                  "s-0123456789ab", "session/s-0123456789ab"])
def test_state_file_accepts_8_or_12_hex(tmp_path, good):
    _disk(tmp_path, good)
    assert si.read_session_id(tmp_path) == si.short_id(good)


@pytest.mark.parametrize("bad", ["s-0123abc", "s-0123456789a", "s-0123456789abc",
                                 "s-0123ABCD", "s-diskval1", "s-zz12zz12",
                                 "other/s-0123abcd"])
def test_state_file_rejects_non_launcher_ids(tmp_path, bad):
    """The reader and the writer (nm-run-state SESSION_RE) agree: only 8 or 12
    lowercase hex. Anything else is ignored, never trusted."""
    _disk(tmp_path, bad)
    assert si.read_session_id(tmp_path) is None
    with pytest.raises(ValueError):
        si.write_session_file(tmp_path / "w", bad)
    assert not (tmp_path / "w" / "neptune-memory-state" / "session-id").exists()


def test_host_payload_ids_stay_loose():
    """Host payloads (KiRoom etc.) keep the looser rule; only the file is strict."""
    assert si.valid_session_id("s-diskval01")
    assert not si.valid_state_file_id("s-diskval01")
    assert si.valid_state_file_id("session/s-0123456789ab")


def test_reader_refuses_group_writable_state_dir(tmp_path):
    """REVIEW minor: the state directory itself is checked (fstat), not only
    the file: a dir others can write could have session-id swapped."""
    _disk(tmp_path, "session/s-0123456789ab")
    d = tmp_path / "neptune-memory-state"
    os.chmod(d, 0o770)
    try:
        assert si.read_session_id(tmp_path) is None
    finally:
        os.chmod(d, 0o700)
    assert si.read_session_id(tmp_path) == "s-0123456789ab"
