#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-run-directory agent scope.

Unit tests for neptune_memory.run_scope; subprocess tests that run the real
userPromptSubmit and stop hooks (no graph) and read the scope they report;
graph-mode stop-hook tests with the graph mocked; and bin/setup's git
excludes handling. No graph, no container, no network.
"""
import gzip
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SELF_DIR)
sys.path.insert(0, PROJECT_DIR)

from neptune_memory import run_scope  # noqa: E402
from neptune_memory.run_scope import (  # noqa: E402
    parse_scope_id, read_scope_id, resolve_scope_id, scope_file_path)
sys.path.insert(0, SELF_DIR)
from _run_state import write_scope_id, nm_run_state, NM_RUN_STATE  # noqa: E402

SUBMIT_HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")
STOP_HOOK = os.path.join(PROJECT_DIR, "hooks", "stop")
A = "scope/S-0000abcd"
B = "scope/S-00008003"
IRI_A = "https://g-abc.us-east-1.neptune-graph.amazonaws.com/" + A
OTHER = "scope/S-0000f007"   # planted in the old host-wide file


def _put(run_dir, text):
    d = os.path.join(run_dir, run_scope.STATE_DIRNAME)
    os.makedirs(d, mode=0o700, exist_ok=True)
    p = os.path.join(d, run_scope.SCOPE_FILENAME)
    with open(p, "w") as f:
        f.write(text)
    os.chmod(p, 0o600)  # umask-independent: the reader refuses group/world-writable
    return p


# ── parse / read / resolve / write ───────────────────────────────────

class TestParse:
    @pytest.mark.parametrize("text,want", [
        (A, A), ("S-0000abcd", A), ("S-0000ABCD", A), (IRI_A, A),
        ("  " + A + "\r\n", A), ("scope/S-00008000abcd", "scope/S-00008000abcd"),
        ("http://localhost:8182/" + A, A)])
    def test_normalises_to_path_form(self, text, want):
        assert parse_scope_id(text) == want

    @pytest.mark.parametrize("text", [
        "", "\n", "scope/S-0000abc", "scope/S-0000abcde", "task/T-00008000",
        "ftp://h/scope/S-0000abcd", A + "\n" + B, A + "; rm -rf /", A + "/",
        "\ufeff" + A, None, 42])
    def test_rejects(self, text):
        assert parse_scope_id(text) is None


class TestRead:
    def test_missing_dir(self, tmp_path):
        assert read_scope_id(str(tmp_path)) is None

    def test_missing_file(self, tmp_path):
        os.makedirs(tmp_path / run_scope.STATE_DIRNAME)
        assert read_scope_id(str(tmp_path)) is None

    @pytest.mark.parametrize("text", [A + "\n", "S-0000abcd\n", IRI_A + "\n"])
    def test_valid_forms(self, tmp_path, text):
        _put(str(tmp_path), text)
        assert read_scope_id(str(tmp_path)) == A

    @pytest.mark.parametrize("text", ["", "garbage", "scope/S-12"])
    def test_malformed_is_no_scope(self, tmp_path, text):
        _put(str(tmp_path), text)
        assert read_scope_id(str(tmp_path)) is None

    def test_oversized(self, tmp_path):
        _put(str(tmp_path), A + " " * 1024)
        assert read_scope_id(str(tmp_path)) is None

    def test_symlinked_file_refused(self, tmp_path):
        real = tmp_path / "elsewhere"
        real.write_text(A + "\n")
        d = tmp_path / run_scope.STATE_DIRNAME
        d.mkdir()
        os.symlink(real, d / run_scope.SCOPE_FILENAME)
        assert read_scope_id(str(tmp_path)) is None

    @pytest.mark.parametrize("mode", [0o620, 0o602])
    def test_group_or_world_writable_file_refused(self, tmp_path, mode):
        p = _put(str(tmp_path), A + "\n")
        os.chmod(p, mode)
        assert read_scope_id(str(tmp_path)) is None

    @pytest.mark.parametrize("mode", [0o770, 0o707])
    def test_group_or_world_writable_dir_refused(self, tmp_path, mode):
        _put(str(tmp_path), A + "\n")
        os.chmod(tmp_path / run_scope.STATE_DIRNAME, mode)
        assert read_scope_id(str(tmp_path)) is None

    def test_foreign_owner_refused(self, tmp_path, monkeypatch):
        """A file or dir not owned by the reader is not this agent's scope."""
        _put(str(tmp_path), A + "\n")
        real_uid = os.getuid()
        monkeypatch.setattr(run_scope.os, "getuid", lambda: real_uid + 1)
        assert read_scope_id(str(tmp_path)) is None

    def test_symlinked_dir_refused(self, tmp_path):
        real = tmp_path / "realstate"
        real.mkdir()
        (real / run_scope.SCOPE_FILENAME).write_text(A + "\n")
        os.symlink(real, tmp_path / run_scope.STATE_DIRNAME)
        assert read_scope_id(str(tmp_path)) is None

    def test_fifo_does_not_block(self, tmp_path):
        d = tmp_path / run_scope.STATE_DIRNAME
        d.mkdir()
        os.mkfifo(d / run_scope.SCOPE_FILENAME)
        r = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, sys.argv[1]);"
             "from neptune_memory.run_scope import read_scope_id;"
             "print(read_scope_id(sys.argv[2]))", PROJECT_DIR, str(tmp_path)],
            capture_output=True, text=True, timeout=10)
        assert r.stdout.strip() == "None"

    def test_bad_run_dir(self):
        assert read_scope_id("") is None
        assert read_scope_id(None) is None

    def test_change_seen_on_next_read(self, tmp_path):
        write_scope_id(str(tmp_path), A)
        assert read_scope_id(str(tmp_path)) == A
        write_scope_id(str(tmp_path), B)
        assert read_scope_id(str(tmp_path)) == B


class TestResolve:
    def test_env_wins_when_valid(self, tmp_path):
        write_scope_id(str(tmp_path), A)
        env = {"NEPTUNE_MEMORY_SCOPE_ID": "https://g.example/" + B}
        assert resolve_scope_id(str(tmp_path), env) == B

    @pytest.mark.parametrize("bad", ["", "garbage", "scope/S-XYZ"])
    def test_invalid_env_falls_through(self, tmp_path, bad):
        write_scope_id(str(tmp_path), A)
        assert resolve_scope_id(str(tmp_path), {"NEPTUNE_MEMORY_SCOPE_ID": bad}) == A

    def test_env_alone(self, tmp_path):
        assert resolve_scope_id(str(tmp_path), {"NEPTUNE_MEMORY_SCOPE_ID": B}) == B

    def test_nothing(self, tmp_path):
        assert resolve_scope_id(str(tmp_path), {}) is None


class TestWrite:
    def test_modes_and_normalised_content(self, tmp_path):
        write_scope_id(str(tmp_path), "S-0000ABCD")
        d = tmp_path / run_scope.STATE_DIRNAME
        p = d / run_scope.SCOPE_FILENAME
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        assert p.read_text() == A + "\n"
        assert [n for n in os.listdir(d) if n.startswith(".")] == []

    def test_rejects_invalid(self, tmp_path):
        with pytest.raises(ValueError):
            write_scope_id(str(tmp_path), "nope")
        assert not os.path.exists(scope_file_path(str(tmp_path)))

    def test_refuses_symlinked_dir(self, tmp_path):
        (tmp_path / "real").mkdir()
        os.symlink(tmp_path / "real", tmp_path / run_scope.STATE_DIRNAME)
        with pytest.raises(OSError):
            write_scope_id(str(tmp_path), A)

    def test_replaces_symlinked_file_without_following(self, tmp_path):
        d = tmp_path / run_scope.STATE_DIRNAME
        d.mkdir(mode=0o700)
        victim = tmp_path / "victim"
        victim.write_text("keep\n")
        os.symlink(victim, d / run_scope.SCOPE_FILENAME)
        write_scope_id(str(tmp_path), A)
        assert victim.read_text() == "keep\n"
        assert not os.path.islink(d / run_scope.SCOPE_FILENAME)
        assert read_scope_id(str(tmp_path)) == A


# ── Hook wiring (static) ─────────────────────────────────────────────

class TestHookWiring:
    def test_no_host_wide_scope_file(self):
        for hook in (SUBMIT_HOOK, STOP_HOOK):
            with open(hook) as f:
                assert "current-scope" not in f.read(), hook

    def test_hooks_use_the_shared_resolver(self):
        """Both hooks resolve the scope from the same run dir: the project
        root a Claude Code hook gets in NEPTUNE_MEMORY_PROJECT_DIR (its input
        cwd follows a `cd`), else the input cwd."""
        for hook in (SUBMIT_HOOK, STOP_HOOK):
            with open(hook) as f:
                src = f.read()
            assert ('state_root = os.environ.get("NEPTUNE_MEMORY_PROJECT_DIR") or cwd'
                    in src), hook
            assert "resolve_scope_id(state_root)" in src, hook


# ── Subprocess runs (no graph) ───────────────────────────────────────
# Every run also plants the old host-wide file with OTHER, so a test that
# passes on the older hooks (which read that file first) fails.

def _home(tmp_path):
    home = tmp_path / "home"
    nm = home / ".neptune-memory"
    nm.mkdir(parents=True, exist_ok=True)
    (nm / "current-scope").write_text(OTHER + "\n")
    return home


def _env(home, extra):
    (home / "tmux").mkdir(exist_ok=True)  # tmux ignores a missing TMUX_TMPDIR
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
           "NEPTUNE_MEMORY_TELEMETRY_DIR": str(home / "telemetry"),
           # No real tmux server: the hooks' PID walk would find the pane
           # this test runs in and take its turn owner.
           "TMUX_TMPDIR": str(home / "tmux")}
    env.update(extra or {})
    return env


def _hook_record(r, hook_name, home):
    """The newest HookExecution record for hook_name. Hooks write telemetry to
    the local JSONL only, never stderr (kiro-cli injects hook stderr into the
    model context, 2.41.10)."""
    recs = []
    for root, _dirs, files in os.walk(home / "telemetry"):
        for name in files:
            if name.endswith(".jsonl"):
                with open(os.path.join(root, name)) as f:
                    recs += [json.loads(l) for l in f if '"HookExecution"' in l]
    recs = [x for x in recs if x.get("hook_name") == hook_name]
    assert recs, f"no HookExecution record:\n{r.stdout}\n{r.stderr}"
    assert '"HookExecution"' not in r.stderr, "hook telemetry leaked to stderr"
    rec = max(recs, key=lambda x: x.get("_aws", {}).get("Timestamp", 0))
    assert rec.get("hook_name") == hook_name and rec.get("Status") == "success", rec
    return rec


def _run_submit(tmp_path, run_dir, extra_env=None, prompt="hi"):
    home = _home(tmp_path)
    payload = {"hook_event_name": "userPromptSubmit", "cwd": str(run_dir), "prompt": prompt}
    r = subprocess.run([sys.executable, SUBMIT_HOOK], input=json.dumps(payload),
                       capture_output=True, text=True, env=_env(home, extra_env),
                       timeout=60, cwd=str(run_dir))
    assert r.returncode == 0, r.stderr
    return _hook_record(r, "userPromptSubmit", home)


def _episodes(home):
    eps = []
    for root, _dirs, files in os.walk(home / ".local" / "share" / "neptune-memory" / "episodes"):
        for name in sorted(files):
            path = os.path.join(root, name)
            if name.endswith(".jsonl"):
                with open(path) as f:
                    eps += [json.loads(l) for l in f if l.strip()]
            elif name.endswith(".jsonl.gz"):  # rotated by a later session
                with gzip.open(path, "rt") as f:
                    eps += [json.loads(l) for l in f if l.strip()]
    eps.sort(key=lambda e: e.get("dcterms:created", ""))
    return eps


def _run_stop(tmp_path, run_dir, extra_env=None, saved=None):
    """Run the stop hook. ``saved`` is the last-prompt.json content to plant
    (default: a prompt only, as written by an older userPromptSubmit)."""
    home = _home(tmp_path)
    agent_dir = run_dir / "neptune-memory-state" / "default"  # USI state tree
    agent_dir.mkdir(parents=True, exist_ok=True)
    if saved is not False:
        (agent_dir / "last-prompt.json").write_text(json.dumps(saved or {"prompt": "hello"}))
    payload = {"hook_event_name": "stop", "cwd": str(run_dir), "assistant_response": "hi there"}
    before = len(_episodes(home))
    r = subprocess.run([sys.executable, STOP_HOOK], input=json.dumps(payload),
                       capture_output=True, text=True, env=_env(home, extra_env),
                       timeout=120, cwd=str(run_dir))
    assert r.returncode == 0, r.stderr
    _hook_record(r, "stop", home)
    eps = _episodes(home)
    assert len(eps) == before + 1, f"no local episode written:\n{r.stderr}"
    return eps[-1]


@pytest.fixture
def run(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    # USI launch requirement: an agent run dir has its session file.
    import secrets
    from neptune_memory import session_identity
    session_identity.write_session_file(d, "s-" + secrets.token_hex(6))
    return d


class TestSubmitHook:
    def test_reads_run_dir_file(self, tmp_path, run):
        write_scope_id(str(run), A)
        assert _run_submit(tmp_path, run).get("scope_id") == A

    def test_no_file_no_scope(self, tmp_path, run):
        assert "scope_id" not in _run_submit(tmp_path, run)

    def test_malformed_file_no_scope(self, tmp_path, run):
        _put(str(run), "not-a-scope")
        assert "scope_id" not in _run_submit(tmp_path, run)

    def test_worker_env_wins(self, tmp_path, run):
        write_scope_id(str(run), A)
        assert _run_submit(tmp_path, run, {"NEPTUNE_MEMORY_SCOPE_ID": B}).get("scope_id") == B

    def test_malformed_env_falls_through_to_file(self, tmp_path, run):
        write_scope_id(str(run), A)
        rec = _run_submit(tmp_path, run, {"NEPTUNE_MEMORY_SCOPE_ID": "garbage"})
        assert rec.get("scope_id") == A

    def test_saves_turn_scope_with_prompt(self, tmp_path, run):
        write_scope_id(str(run), A)
        _run_submit(tmp_path, run, prompt="do it")
        saved = json.loads((run / "neptune-memory-state" / "default" / "last-prompt.json").read_text())
        # started_at: the turn's start (epoch ms), for the Stop's TurnUsage
        started_at = saved.pop("started_at")
        assert isinstance(started_at, int) and started_at > 0
        assert saved == {"prompt": "do it", "scope_id": A}


class TestStopHook:
    def test_reads_run_dir_file(self, tmp_path, run):
        write_scope_id(str(run), A)
        assert _run_stop(tmp_path, run).get("memory:scope_id") == A

    def test_no_file_no_scope(self, tmp_path, run):
        assert "memory:scope_id" not in _run_stop(tmp_path, run)

    def test_malformed_file_no_scope(self, tmp_path, run):
        _put(str(run), "not-a-scope")
        assert "memory:scope_id" not in _run_stop(tmp_path, run)

    def test_worker_env_wins(self, tmp_path, run):
        write_scope_id(str(run), A)
        ep = _run_stop(tmp_path, run, {"NEPTUNE_MEMORY_SCOPE_ID": "https://g.example/" + B})
        assert ep.get("memory:scope_id") == B

    def test_malformed_env_falls_through_to_file(self, tmp_path, run):
        write_scope_id(str(run), A)
        ep = _run_stop(tmp_path, run, {"NEPTUNE_MEMORY_SCOPE_ID": "garbage"})
        assert ep.get("memory:scope_id") == A

    def test_saved_turn_scope_wins_over_file(self, tmp_path, run):
        write_scope_id(str(run), B)  # changed after the prompt was saved
        ep = _run_stop(tmp_path, run, saved={"prompt": "hello", "scope_id": A})
        assert ep.get("memory:scope_id") == A

    def test_saved_none_means_unscoped_locally(self, tmp_path, run):
        write_scope_id(str(run), B)
        ep = _run_stop(tmp_path, run, saved={"prompt": "hello", "scope_id": None})
        assert "memory:scope_id" not in ep


class TestTurnsEndToEnd:
    """submit then stop, scope changed between turns: both hooks follow."""

    def test_scope_change_between_turns(self, tmp_path, run):
        write_scope_id(str(run), A)
        assert _run_submit(tmp_path, run, prompt="turn one").get("scope_id") == A
        assert _run_stop(tmp_path, run, saved=False).get("memory:scope_id") == A
        write_scope_id(str(run), B)
        assert _run_submit(tmp_path, run, prompt="turn two").get("scope_id") == B
        assert _run_stop(tmp_path, run, saved=False).get("memory:scope_id") == B


# ── stop hook, graph mode (graph mocked) ─────────────────────────────

def _load_stop():
    loader = importlib.machinery.SourceFileLoader("stop_hook_run_scope", STOP_HOOK)
    spec = importlib.util.spec_from_loader("stop_hook_run_scope", loader, origin=STOP_HOOK)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = STOP_HOOK
    spec.loader.exec_module(mod)
    return mod


_GRAPH_PATCHES = {
    "neptune_memory.graph._redact_secrets": lambda t: (t, []),
    "neptune_memory.graph._tier_to_s3": lambda t, eid, tag: (t, None),
    # Full IRIs, as the graph mints them: a path-form id is one the Stop made
    # without the graph (hooks/stop _graph_id_or_local), which never reaches it.
    "neptune_memory.graph._get_session_id": lambda: "https://g-test.example/session/s-test123",
    "neptune_memory.graph._episode_id": lambda: "https://g-test.example/episode/E-test123",
    "neptune_memory.graph._generate_abstract": lambda *a, **kw: "abstract",
    "neptune_memory.graph._create_interaction_deferred": lambda batch, **kw: "interaction/int-1",
    "neptune_memory.graph.chain_append_episode": lambda *a, **kw: None,
    "neptune_memory.graph._query_read": lambda *a, **kw: [],
    "neptune_memory.graph._graph_endpoint": lambda: "https://g-test.example",
}


def _stop_graph(tmp_path, monkeypatch, *, scopes_in_graph, session_scope=None,
                saved=None, env_scope=None, task_id=None, payload_extra=None,
                storage="graph", local_docs=None, query_error=None, resolve_error=None):
    """Run hooks/stop with the graph mocked; return (isPartOf, queries)."""
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    # USI launch requirement: the stop hook captures only with a session file.
    import secrets
    from neptune_memory import session_identity
    session_identity.write_session_file(run, "s-" + secrets.token_hex(6))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:9876")
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_STORAGE", storage)
    monkeypatch.setenv("NEPTUNE_MEMORY_MCA", "0")  # no MCA submission (would reach AWS)
    monkeypatch.delenv("NEPTUNE_MEMORY_AWS_PROFILE", raising=False)
    for _v in ("TMUX", "TMUX_PANE", "NEPTUNE_MEMORY_BELL"):  # no real pane / turn owner
        monkeypatch.delenv(_v, raising=False)
    (tmp_path / "tmux").mkdir(exist_ok=True)  # tmux ignores a missing TMUX_TMPDIR
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "tmux"))  # nor one by the PID walk
    if env_scope is None:
        monkeypatch.delenv("NEPTUNE_MEMORY_SCOPE_ID", raising=False)
    else:
        monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", env_scope)
    if task_id is None:
        monkeypatch.delenv("NEPTUNE_TASK_ID", raising=False)
    else:
        monkeypatch.setenv("NEPTUNE_TASK_ID", task_id)
    for _v in ("KIRO_SESSION_ID", "NEPTUNE_MEMORY_PROJECT_DIR", "NEPTUNE_MEMORY_AGENT",
               "NEPTUNE_MEMORY_CLIENT"):  # a kiro-cli Stop with no session id
        monkeypatch.delenv(_v, raising=False)
    # The prompt the prompt hook saved: input with no session id reads the
    # folder-wide file (neptune_memory.prompt_file.LEGACY_NAME).
    from neptune_memory import prompt_file
    agent_dir = run / "neptune-memory-state" / "default"
    agent_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    prompt_file.save(str(agent_dir / prompt_file.LEGACY_NAME), saved or {"prompt": "test"})
    queries, docs = [], []

    def fake_query(cypher, params=None, **kw):
        queries.append((cypher, params or {}))
        if query_error:
            raise query_error
        if "count(s)" in cypher:
            return [{"n": 1 if params.get("sid") in scopes_in_graph else 0}]
        if "sc.id CONTAINS '/scope/'" in cypher:
            return [{"scid": session_scope}] if session_scope else []
        return []

    def fake_store(doc, batch, **kw):
        docs.append(doc)
        return {"id": "episode/E-test123", "type": "memory:Episode"}

    with patch.multiple("neptune_memory.graph", **{k.rsplit(".", 1)[1]: MagicMock(side_effect=v)
                                                    for k, v in _GRAPH_PATCHES.items()}), \
         patch("neptune_memory.graph._query", side_effect=fake_query), \
         patch("neptune_memory.graph._resolve_id",
               side_effect=resolve_error or (lambda i: i if i.startswith("http")
                                              else "https://g-test.example/" + i)), \
         patch("neptune_memory.graph._store_jsonld_deferred", side_effect=fake_store), \
         patch("neptune_memory.graph.CypherBatch", side_effect=lambda *a, **k: MagicMock()), \
         patch("neptune_memory.episodes.episode_write",
               side_effect=lambda doc, *a, **k: (local_docs if local_docs is not None
                                                 else []).append(doc)), \
         patch("neptune_memory.episode_index.client.daemon_index"), \
         patch("neptune_memory.tmux_pane.owned_pane", return_value=""):
        # No pane: run inside a tmux agent window, owned_pane() finds that
        # window by ancestry and owns_turn() says "not this turn".
        hook = _load_stop()
        payload = {"hook_event_name": "stop", "cwd": str(run), "assistant_response": "Done."}
        payload.update(payload_extra or {})
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch.object(hook, "_safe_write"), \
             patch("os.unlink"):
            hook.main()
    if storage == "local":
        return None, queries
    assert docs, "episode not stored"
    return docs[-1].get("dcterms:isPartOf"), queries


GA = "https://g-test.example/" + A


class TestStopHookGraphMode:
    def test_file_scope_expanded_and_verified(self, tmp_path, monkeypatch):
        write_scope_id(str(tmp_path / "run"), "S-0000abcd")
        part_of, queries = _stop_graph(tmp_path, monkeypatch, scopes_in_graph={GA})
        assert part_of == GA
        assert any("count(s)" in c and p.get("sid") == GA for c, p in queries)

    def test_file_scope_missing_from_graph_is_dropped(self, tmp_path, monkeypatch):
        write_scope_id(str(tmp_path / "run"), A)
        part_of, _ = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set())
        assert part_of is None

    def test_worker_env_scope_trusted_without_lookup(self, tmp_path, monkeypatch):
        part_of, queries = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                       env_scope="https://g-test.example/" + B,
                                       task_id="task/T-00008000")
        assert part_of == "https://g-test.example/" + B
        assert not any("count(s)" in c for c, _ in queries)

    def test_env_scope_outside_a_worker_run_is_verified(self, tmp_path, monkeypatch):
        """An inherited env scope (no NEPTUNE_TASK_ID) is checked like a file scope."""
        part_of, queries = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                       env_scope="https://g-test.example/" + B)
        assert part_of is None
        assert any("count(s)" in c for c, _ in queries)

    def test_session_fallback_only_without_saved_scope_or_file(self, tmp_path, monkeypatch):
        part_of, queries = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                       session_scope=GA)
        assert part_of == GA
        assert any("sc.id CONTAINS '/scope/'" in c for c, _ in queries)

    def test_file_scope_skips_session_fallback(self, tmp_path, monkeypatch):
        write_scope_id(str(tmp_path / "run"), A)
        _, queries = _stop_graph(tmp_path, monkeypatch, scopes_in_graph={GA},
                                 session_scope="https://g-test.example/" + B)
        assert not any("sc.id CONTAINS '/scope/'" in c for c, _ in queries)

    def test_local_storage_keeps_scope_without_graph_check(self, tmp_path, monkeypatch):
        """Local-only storage never writes isPartOf: no check, and a graph
        failure must not strip the local episode's scope."""
        write_scope_id(str(tmp_path / "run"), A)
        local_docs = []
        _, queries = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                 storage="local", local_docs=local_docs,
                                 query_error=RuntimeError("graph down"))
        assert not any("count(s)" in c for c, _ in queries)
        assert local_docs and local_docs[-1].get("memory:scope_id") == A

    def test_local_storage_needs_no_graph_client(self, tmp_path, monkeypatch):
        write_scope_id(str(tmp_path / "run"), A)
        local_docs = []
        _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(), storage="local",
                    local_docs=local_docs, resolve_error=RuntimeError("no credentials"))
        assert local_docs and local_docs[-1].get("memory:scope_id") == A

    def test_worker_resolve_failure_keeps_the_episode(self, tmp_path, monkeypatch):
        part_of, _ = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                 env_scope=B, task_id="task/T-00008000",
                                 resolve_error=RuntimeError("no credentials"))
        assert part_of is None

    def test_both_storage_keeps_local_scope_when_graph_check_drops_it(self, tmp_path,
                                                                      monkeypatch):
        write_scope_id(str(tmp_path / "run"), A)
        local_docs = []
        part_of, _ = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                 storage="both", local_docs=local_docs)
        assert part_of is None
        assert local_docs and local_docs[-1].get("memory:scope_id") == A

    def test_saved_none_falls_back_to_session_scope(self, tmp_path, monkeypatch):
        """No scope-id file at prompt time: the episode takes the session's scope."""
        part_of, queries = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                       session_scope=GA,
                                       saved={"prompt": "test", "scope_id": None})
        assert part_of == GA
        assert any("sc.id CONTAINS '/scope/'" in c for c, _ in queries)

    def test_saved_none_and_no_session_scope_is_unscoped(self, tmp_path, monkeypatch):
        part_of, _ = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                 saved={"prompt": "test", "scope_id": None})
        assert part_of is None

    def test_file_scope_missing_from_graph_falls_back_to_session(self, tmp_path,
                                                                 monkeypatch):
        write_scope_id(str(tmp_path / "run"), A)
        gb = "https://g-test.example/" + B
        part_of, _ = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                 session_scope=gb)
        assert part_of == gb

    def test_local_storage_never_queries_session_fallback(self, tmp_path, monkeypatch):
        local_docs = []
        _, queries = _stop_graph(tmp_path, monkeypatch, scopes_in_graph=set(),
                                 session_scope=GA, storage="local", local_docs=local_docs,
                                 saved={"prompt": "test", "scope_id": None})
        assert queries == []
        assert local_docs and "memory:scope_id" not in local_docs[-1]


# ── bin/setup: git excludes and the stale host-wide file ─────────────

_setup_path = os.path.join(PROJECT_DIR, "bin", "setup")
_loader = importlib.machinery.SourceFileLoader("bin_setup_run_scope", _setup_path)
_spec = importlib.util.spec_from_loader("bin_setup_run_scope", _loader)
setup_mod = importlib.util.module_from_spec(_spec)
sys.modules["bin_setup_run_scope"] = setup_mod
_spec.loader.exec_module(setup_mod)

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@pytest.fixture
def git_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    gitconfig = home / ".gitconfig"
    gitconfig.write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return home


def _git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True, text=True)


class TestStateGitignore:
    def test_no_git_falls_back_to_xdg(self, git_home, monkeypatch):
        monkeypatch.setenv("PATH", "/nonexistent")
        setup_mod._ensure_state_gitignore()
        assert (git_home / ".config" / "git" / "ignore").read_text() == "neptune-memory-state/\n"

    @requires_git
    def test_uses_core_excludesfile(self, git_home):
        custom = git_home / ".gitignore_global"
        custom.write_text("checkpoint-*.json")  # no trailing newline
        _git("config", "--global", "core.excludesfile", "~/.gitignore_global")
        setup_mod._ensure_state_gitignore()
        assert custom.read_text() == "checkpoint-*.json\nneptune-memory-state/\n"
        assert not (git_home / ".config" / "git" / "ignore").exists()

    def test_idempotent(self, git_home, monkeypatch):
        monkeypatch.setenv("PATH", "/nonexistent")
        setup_mod._ensure_state_gitignore()
        setup_mod._ensure_state_gitignore()
        assert (git_home / ".config" / "git" / "ignore").read_text() == "neptune-memory-state/\n"

    def test_refuses_non_regular_target(self, git_home, monkeypatch, capsys):
        monkeypatch.setenv("PATH", "/nonexistent")
        target = git_home / ".config" / "git" / "ignore"
        target.parent.mkdir(parents=True)
        os.mkfifo(target)
        setup_mod._ensure_state_gitignore()  # must not block or raise
        assert "not a regular file" in capsys.readouterr().out

    def test_refuses_dangling_symlink(self, git_home, monkeypatch, capsys, tmp_path):
        monkeypatch.setenv("PATH", "/nonexistent")
        target = git_home / ".config" / "git" / "ignore"
        target.parent.mkdir(parents=True)
        nowhere = tmp_path / "nowhere" / "file"
        os.symlink(nowhere, target)
        setup_mod._ensure_state_gitignore()
        assert "dangling symlink" in capsys.readouterr().out
        assert not nowhere.exists()

    def test_appends_through_symlink_to_existing_file(self, git_home, monkeypatch, tmp_path):
        """A dotfiles-managed excludes file (a link to a real file) is updated."""
        monkeypatch.setenv("PATH", "/nonexistent")
        real = tmp_path / "dotfiles-ignore"
        real.write_text("*.swp\n")
        target = git_home / ".config" / "git" / "ignore"
        target.parent.mkdir(parents=True)
        os.symlink(real, target)
        setup_mod._ensure_state_gitignore()
        assert real.read_text() == "*.swp\nneptune-memory-state/\n"

    @requires_git
    def test_git_actually_ignores(self, git_home, tmp_path):
        custom = git_home / ".gitignore_global"
        _git("config", "--global", "core.excludesfile", str(custom))
        setup_mod._ensure_state_gitignore()
        repo = tmp_path / "repo"
        repo.mkdir()
        _git("-C", str(repo), "init", "-q")
        write_scope_id(str(repo), A)
        r = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q",
                            "neptune-memory-state/scope-id"])
        assert r.returncode == 0


class TestStaleHostScopeWarning:
    def test_warns_when_host_file_exists(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".neptune-memory").mkdir()
        (tmp_path / ".neptune-memory" / "current-scope").write_text(OTHER)
        setup_mod._warn_stale_host_scope()
        out = capsys.readouterr().out
        assert "current-scope" in out and "no longer read" in out

    def test_silent_without_host_file(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HOME", str(tmp_path))
        setup_mod._warn_stale_host_scope()
        assert capsys.readouterr().out == ""


# ── local episode scope filter ───────────────────────────────────────

class TestEpisodeScopeFilter:
    @pytest.mark.parametrize("stored", ["S-0000abcd", A, IRI_A])
    @pytest.mark.parametrize("wanted", ["S-0000abcd", A, IRI_A])
    def test_forms_match(self, stored, wanted):
        from neptune_memory.episodes import _doc_matches
        assert _doc_matches({"memory:scope_id": stored}, wanted, None, None, None)

    def test_other_scope_does_not_match(self):
        from neptune_memory.episodes import _doc_matches
        assert not _doc_matches({"memory:scope_id": A}, B, None, None, None)

    def test_unparseable_values_compare_as_given(self):
        from neptune_memory.episodes import _doc_matches
        assert _doc_matches({"memory:scope_id": "legacy"}, "legacy", None, None, None)
        assert not _doc_matches({"memory:scope_id": "legacy"}, A, None, None, None)


# ── nm-run-state scope-id: the one writer, run by every launch path ──

def _ws(tmp_path, entries):
    p = tmp_path / "workspace.json"
    p.write_text(json.dumps({"windows": entries}))
    return str(p)


def _run_state(*args):
    return subprocess.run([sys.executable, NM_RUN_STATE, *args],
                          capture_output=True, text=True, timeout=30)


class TestRunStateScopeId:
    def test_writes_entry_scope_normalised(self, tmp_path):
        run = tmp_path / "run"
        run.mkdir()
        ws = _ws(tmp_path, [{"label": "a", "scope_id": "S-0000ABCD"}])
        r = _run_state("scope-id", "--dir", str(run), "--label", "a", "--workspace", ws)
        assert r.returncode == 0, r.stderr
        p = run / run_scope.STATE_DIRNAME / run_scope.SCOPE_FILENAME
        assert p.read_text() == A + "\n"
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(p.parent).st_mode) == 0o700
        assert read_scope_id(str(run)) == A

    def test_relaunch_repairs_and_updates(self, tmp_path):
        run = tmp_path / "run"
        run.mkdir()
        _put(str(run), "garbage\n")
        ws = _ws(tmp_path, [{"label": "a", "scope_id": IRI_A}])
        assert _run_state("scope-id", "--dir", str(run), "--label", "a",
                          "--workspace", ws).returncode == 0
        assert read_scope_id(str(run)) == A
        ws = _ws(tmp_path, [{"label": "a", "scope_id": B}])
        _run_state("scope-id", "--dir", str(run), "--label", "a", "--workspace", ws)
        assert read_scope_id(str(run)) == B

    @pytest.mark.parametrize("entries", [[], [{"label": "a"}], [{"label": "a", "scope_id": ""}]])
    def test_no_scope_in_entry_leaves_existing_file(self, tmp_path, entries):
        run = tmp_path / "run"
        run.mkdir()
        _put(str(run), B + "\n")
        r = _run_state("scope-id", "--dir", str(run), "--label", "a",
                       "--workspace", _ws(tmp_path, entries))
        assert r.returncode == 0
        assert read_scope_id(str(run)) == B

    def test_malformed_entry_warns_and_leaves_file(self, tmp_path):
        run = tmp_path / "run"
        run.mkdir()
        _put(str(run), B + "\n")
        r = _run_state("scope-id", "--dir", str(run), "--label", "a",
                       "--workspace", _ws(tmp_path, [{"label": "a", "scope_id": "junk"}]))
        assert r.returncode == 0 and "malformed scope_id" in r.stderr
        assert read_scope_id(str(run)) == B

    def test_refuses_symlinked_state_dir(self, tmp_path):
        run = tmp_path / "run"
        run.mkdir()
        (tmp_path / "elsewhere").mkdir()
        os.symlink(tmp_path / "elsewhere", run / run_scope.STATE_DIRNAME)
        r = _run_state("scope-id", "--dir", str(run), "--label", "a",
                       "--workspace", _ws(tmp_path, [{"label": "a", "scope_id": A}]))
        assert r.returncode == 1
        assert os.listdir(tmp_path / "elsewhere") == []

    def test_unreadable_workspace_warns_exit_zero(self, tmp_path):
        r = _run_state("scope-id", "--dir", str(tmp_path), "--label", "a",
                       "--workspace", str(tmp_path / "missing.json"))
        assert r.returncode == 0 and "cannot read" in r.stderr

    def test_normaliser_matches_the_reader(self):
        for text in ["S-0000abcd", "S-0000ABCD", A, IRI_A, "S-00008000abcd",
                     "", "garbage", "scope/S-12", "S-0000abcd0"]:
            assert nm_run_state.normalise_scope(text) == parse_scope_id(text), text

    @pytest.mark.parametrize("script", ["tmux-agent-start", "tmux-window-create",
                                        "tmux-setup-v3.sh", "tmux-dispatch-task"])
    def test_every_launch_path_writes_scope_id_beside_agent_iri(self, script):
        src = open(os.path.join(PROJECT_DIR, "bin", "tmux", script)).read()
        assert src.count("agent-iri --dir") == src.count("scope-id --dir"), script
        if src.count("agent-iri --dir") == 0:
            # USI: the launch goes through write_launch_state, which writes both.
            assert "write_launch_state " in src, script
            lib = open(os.path.join(PROJECT_DIR, "bin", "tmux",
                                    "lib-launch-command.sh")).read()
            body = lib.split("write_launch_state()", 1)[1].split("\n}\n", 1)[0]
            assert body.count("agent-iri --dir") == body.count("scope-id --dir") == 1
