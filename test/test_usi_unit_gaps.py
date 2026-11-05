# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""USI v10 Phase-1 unit gaps: T-UNIT-03, T-UNIT-10, T-UNIT-11, T-UNIT-12.

Spec: features/unified-session-identity-tests.md. Design sections: 2b, 4e, 4f,
Layer 1b / 4g. T-UNIT-01 lives in test_launch_command.py (TestBuildLaunchCommand,
tagged there). No graph, no tmux; NEPTUNE_GRAPH_ID / AWS env cleared (F9).
"""
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from neptune_memory import session_identity as si  # noqa: E402

_ENV_KEYS = ("NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_AGENT", "NEPTUNE_GRAPH_ID",
             "NEPTUNE_TASK_ID", "NEPTUNE_MEMORY_AWS_PROFILE", "AWS_PROFILE",
             "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


def _disk(tmp_path, value):
    d = tmp_path / si.STATE_DIR_NAME
    d.mkdir(mode=0o700, exist_ok=True)
    (d / "session-id").write_text(value)


# ── T-UNIT-03: capture_episode passes session_key (2b) ────────────────

class TestCaptureEpisodeSessionKey:
    """T-UNIT-03: the JSON payload on stdin carries session_key verbatim."""

    @pytest.fixture
    def nmcore(self, monkeypatch):
        monkeypatch.syspath_prepend(str(REPO / "integrations" / "kirocrew"))
        return importlib.import_module("nmcore")

    def test_payload_has_session_key(self, nmcore, monkeypatch):
        captured = []

        def fake_run(argv, stdin_text, timeout_ms, cfg):
            captured.append(stdin_text)
            return 0, "{}", ""

        monkeypatch.setattr(nmcore, "_run", fake_run)
        monkeypatch.setattr(nmcore, "which_cli", lambda name: "/bin/true")
        ok = nmcore.capture_episode(
            scope_id="scope/S-test0001", prompt="q", response="a",
            session_key="dashboard:chat-2-123", cwd="",
            cfg={"capture_enabled": True, "capture_timeout_ms": 1000})
        assert ok is True
        assert len(captured) == 1
        payload = json.loads(captured[0])
        assert payload["session_key"] == "dashboard:chat-2-123"


# ── T-UNIT-10: track-tokens.py session variable (4e) ──────────────────

class TestTrackTokensSession:
    """T-UNIT-10: the session via the shared resolver (state file only);
    no KIRO_SESSION_ID."""

    SRC = (REPO / "hooks" / "track-tokens.py").read_text()

    def test_no_kiro_session_id(self):
        assert "KIRO_SESSION_ID" not in self.SRC

    def test_reads_nm_session_via_resolver(self):
        """Since 4e the hook reads the session only through
        session_identity.read_session_id (the state file), so the static check
        is the shared-resolver import; the runtime check below proves a stray
        env var is ignored."""
        assert "from neptune_memory.session_identity import read_session_id" in self.SRC

    def test_runtime_disk_and_env_ignored(self, tmp_path, monkeypatch):
        """The module-level SESSION is the state file's; a stray env var is
        ignored (behavioural check)."""
        script = ("import runpy,sys; sys.argv=['track-tokens.py']; "
                  f"m=runpy.run_path({str(REPO / 'hooks' / 'track-tokens.py')!r}, "
                  "run_name='not_main'); print(m['SESSION'])")
        env = {k: v for k, v in os.environ.items() if k not in _ENV_KEYS}
        _disk(tmp_path, "session/s-d15c00000001")
        r = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env,
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().splitlines()[-1] == "s-d15c00000001"
        env["NEPTUNE_MEMORY_SESSION_ID"] = "session/s-e0e000000002"
        r = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env,
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().splitlines()[-1] == "s-d15c00000001"   # env ignored


# ── T-UNIT-11: episodes.py converges with graph Session (4f) ──────────

class TestEpisodesGraphConverge:
    """T-UNIT-11: _filename() and graph._get_session_id() agree."""

    @pytest.fixture(autouse=True)
    def _graph_stubs(self, tmp_path, monkeypatch):
        import neptune_memory.graph as g
        monkeypatch.setattr(g, "_session_id_cached", g._SESSION_UNRESOLVED)
        monkeypatch.setattr(g, "_session_pinned", None)
        import neptune_memory.session_identity as _si_pin
        monkeypatch.setattr(_si_pin, "_pinned", None)
        monkeypatch.setattr(g, "_graph_endpoint", lambda: "https://test-graph")
        self.writes = []
        monkeypatch.setattr(g, "_query_write", lambda *a, **k: self.writes.append(a) or [])
        monkeypatch.setattr(g, "_query_read", lambda *a, **k: [])
        monkeypatch.setattr(g, "_raw_query", lambda *a, **k: self.writes.append(a) or [])
        monkeypatch.chdir(tmp_path)
        yield

    @staticmethod
    def _file_short(name):
        m = re.search(r"_(s-[A-Za-z0-9]+)\.jsonl$", name)
        assert m, name
        return m.group(1)

    @pytest.mark.parametrize("order", ["episodes_first", "graph_first"])
    def test_same_id_both_orders(self, tmp_path, order):
        import neptune_memory.graph as g
        from neptune_memory import episodes
        _disk(tmp_path, "session/s-c0ffee123456")
        if order == "episodes_first":
            fname = episodes._filename()
            gid = g._get_session_id()
        else:
            gid = g._get_session_id()
            fname = episodes._filename()
        assert si.short_id(gid) == self._file_short(fname) == "s-c0ffee123456"

    def test_absent_both_contract_violation(self, tmp_path, monkeypatch):
        """No state file: episodes raises the violation; the graph side
        (MCP server, 4b) raises it at startup. Neither creates anything.

        Note: graph._get_session_id itself returns None here (non-agent
        callers, design Layer 1b 'Agents only'); the violation for the MCP
        server is raised by server._startup_session_check.
        """
        import neptune_memory.graph as g
        import neptune_memory.telemetry as tel
        from neptune_memory import episodes
        from neptune_memory.server import _startup_session_check
        monkeypatch.setattr(tel, "emit", lambda *a, **k: None)
        with pytest.raises(si.SessionContractViolation):
            episodes._filename()
        with pytest.raises(RuntimeError, match="bin/setup"):
            _startup_session_check()
        assert g._get_session_id() is None
        assert not self.writes
        assert not (tmp_path / si.STATE_DIR_NAME).exists()
        assert list(tmp_path.iterdir()) == []

    def test_twelve_hex_not_truncated(self, tmp_path):
        from neptune_memory import episodes
        si.write_session_file(tmp_path, "session/s-abcdef012345")
        assert "s-abcdef012345" in episodes._filename()

    def test_stray_env_var_ignored_by_both(self, tmp_path, monkeypatch):
        """NEPTUNE_MEMORY_SESSION_ID is never read. With no file,
        read_session_id and graph._get_session_id return None; with a file,
        both return the file's id, not the env's."""
        import neptune_memory.graph as g
        monkeypatch.setenv("NEPTUNE_MEMORY_SESSION_ID", "session/s-e0e000000006")
        assert si.read_session_id(tmp_path) is None
        assert si.read_session_id() is None             # cwd = tmp_path
        assert g._get_session_id() is None
        si.write_session_file(tmp_path, "session/s-f11e00000006")
        monkeypatch.setattr(g, "_session_id_cached", g._SESSION_UNRESOLVED)
        assert si.read_session_id() == "s-f11e00000006"
        assert g._get_session_id().endswith("/session/s-f11e00000006")
        assert not self.writes

    def test_pin_wins_over_file_and_resets_cache(self, tmp_path):
        import neptune_memory.graph as g
        si.write_session_file(tmp_path, "session/s-f11e00000007")
        assert g._get_session_id().endswith("/session/s-f11e00000007")
        g.pin_session_id("session/s-919900000007")
        assert g._get_session_id().endswith("/session/s-919900000007")


# ── T-UNIT-12: one shared resolver and derivation (1b, 4g) ────────────

_CONSUMERS = [
    "neptune_memory/graph.py", "neptune_memory/episodes.py", "hooks/stop",
    "hooks/tooltrap.py", "hooks/track-tokens.py", "bin/neptune-memory-capture",
]


class TestSharedResolver:
    """T-UNIT-12: every consumer uses neptune_memory.session_identity."""

    @pytest.mark.parametrize("rel", _CONSUMERS)
    def test_uses_session_identity(self, rel):
        src = (REPO / rel).read_text()
        assert re.search(r"from neptune_memory(\.session_identity import| import session_identity)",
                         src), f"{rel} does not use neptune_memory.session_identity"

    @pytest.mark.parametrize("rel", _CONSUMERS)
    def test_no_private_env_or_disk_resolver(self, rel):
        code = [ln for ln in (REPO / rel).read_text().splitlines()
                if not ln.lstrip().startswith("#")]
        for i, ln in enumerate(code, 1):
            assert not re.search(
                r"(environ\.get|getenv)\(\s*['\"]NEPTUNE_MEMORY_SESSION_ID", ln), \
                f"{rel}: private env resolver: {ln.strip()}"
            assert not re.search(r"['\"]session-id['\"]", ln), \
                f"{rel}: private disk resolver: {ln.strip()}"

    @pytest.mark.parametrize("rel", _CONSUMERS)
    def test_no_private_sha256_derivation(self, rel):
        for ln in (REPO / rel).read_text().splitlines():
            if ln.lstrip().startswith("#"):
                continue  # comments may name kiro's own sha256(cwd) path
            if "sha256" in ln:
                assert "session" not in ln.lower(), \
                    f"{rel}: own session sha256 derivation: {ln.strip()}"

    def test_derivation_matches_vectors(self):
        vectors = json.loads((REPO / "test" / "fixtures" /
                              "session-derivation-vectors.json").read_text())
        assert vectors
        for v in vectors:
            assert si.derive_session_id(v["session_key"]) == v["expected"], v

    def test_capture_derive_is_shared(self):
        """bin/neptune-memory-capture._derive_session_id == shared derivation."""
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader
        loader = SourceFileLoader("nm_capture_t12", str(REPO / "bin" / "neptune-memory-capture"))
        mod = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        for key in ("dashboard:chat-2-1787557359", "slot:dashboard/14", "kiroom/room/42"):
            assert mod._derive_session_id(key) == si.derive_session_id(key)

    def test_capture_output_and_filename_agree(self, tmp_path):
        env = {k: v for k, v in os.environ.items() if k not in _ENV_KEYS}
        env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "local"
        env["NEPTUNE_MEMORY_EPISODE_DIR"] = str(tmp_path / "episodes")
        payload = {"contract_version": 1, "prompt": "q", "assistant_response": "a",
                   "agent": "TestAgent", "session_key": "kiroom/room/42"}
        r = subprocess.run([sys.executable, str(REPO / "bin" / "neptune-memory-capture")],
                           input=json.dumps(payload), capture_output=True, text=True,
                           env=env, cwd=str(tmp_path), timeout=60)
        assert r.returncode == 0, r.stderr
        sid = json.loads(r.stdout)["session_id"]
        assert sid == si.derive_session_id("kiroom/room/42")
        files = [f for f in (tmp_path / "episodes").rglob("*")
                 if f.name.endswith((".jsonl", ".jsonl.gz"))]
        assert len(files) == 1, files
        assert re.search(rf"_{si.short_id(sid)}\.jsonl(\.gz)?$", files[0].name), files[0].name


def test_audit_filename_for_non_agent_process(monkeypatch):
    """Review finding: a process with no session (supervisor,
    worker-loop) still gets an audit file name, so its mutating calls are
    audited instead of the write being swallowed."""
    import neptune_memory.audit as _audit
    import neptune_memory.graph as _g
    monkeypatch.setattr(_g, "_get_session_id", lambda: None)
    assert _audit._filename().endswith("_nosession.jsonl")
    monkeypatch.setattr(_g, "_get_session_id", lambda: "session/s-0123456789ab")
    assert _audit._filename().endswith("_s-0123456789ab.jsonl")
