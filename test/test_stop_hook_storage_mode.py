# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for NEPTUNE_MEMORY_EPISODE_STORAGE gating and redaction in hooks/stop."""
import contextlib
import importlib, json, os, sys, types
from unittest.mock import patch, MagicMock
import pytest

pytestmark = pytest.mark.usefixtures("home_of_its_own")  # the Stop writes under HOME

# Import hooks/stop as a module (it has no .py extension)
HOOK_PATH = os.path.join(os.path.dirname(__file__), "..", "hooks", "stop")


def _load_hook():
    """Load hooks/stop as a module."""
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("stop_hook", HOOK_PATH)
    spec = importlib.util.spec_from_loader("stop_hook", loader, origin=HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = HOOK_PATH
    spec.loader.exec_module(mod)
    return mod


# Shared fixtures
_PROMPT = "What is the weather?"
_RESPONSE = "It is sunny."


@pytest.fixture(autouse=True)
def _guard_no_real_graph():
    """CN-035: prevent accidental graph access during unit tests."""
    with patch.dict(os.environ, {
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9876",
        "NEPTUNE_GRAPH_ID": "test-guard",
    }):
        yield



SESSION = "session/s-51d10001"

# USI v10.1: the stop hook reads its session ONLY from the payload
# cwd's state file (no env channel). Each test gets a run dir holding one.
_RUN_DIR = None


@pytest.fixture(autouse=True)
def _payload_run_dir(tmp_path):
    global _RUN_DIR
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from neptune_memory.session_identity import write_session_file
    import neptune_memory.graph as _graph
    run = tmp_path / "run"
    run.mkdir()
    write_session_file(run, SESSION)
    _RUN_DIR = str(run)
    yield
    _RUN_DIR = None
    _graph.pin_session_id(None)   # the hook pins in-process
    _graph._session_id_cached = _graph._SESSION_UNRESOLVED


@pytest.fixture(autouse=True)
def _no_tmux_pane(monkeypatch):
    """Run as if outside tmux. The stop hook's turn-owner guard
     finds the pane by process ancestry, so under an agent's
    pane pytest reads as a foreign subprocess and the episode is skipped."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr("neptune_memory.tmux_pane.owned_pane",
                        lambda *a, **k: "")


def _stdin_payload(prompt=_PROMPT, response=_RESPONSE):
    return json.dumps({
        "hook_event_name": "stop",
        "cwd": _RUN_DIR,
        "assistant_response": response,
    })


def _setup_env(mode, tmp_path):
    """Return env dict with required vars set."""
    env = os.environ.copy()
    env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = mode
    env["NEPTUNE_GRAPH_ID"] = "test-graph"
    return env


@pytest.fixture
def hook_mod():
    return _load_hook()



@contextlib.contextmanager
def _patch_prompt(hook, return_value):
    """The turn's saved prompt. The stop hook takes it with
    neptune_memory.prompt_file; _safe_read returns the same text for the
    hook's other files (session id, chain head), as before."""
    with patch.object(hook, "_safe_read", return_value=return_value), \
         patch.object(hook.prompt_file, "take",
                      return_value=json.loads(return_value) if return_value else None):
        yield

class TestStorageModeLocal:
    """mode=local: local write + daemon_index, NO graph write."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._redact_secrets", side_effect=lambda t: (t, []))
    @patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, eid, tag: (t, None))
    @patch("neptune_memory.graph._get_session_id", return_value="https://g-test.example/session/s-00000001")
    @patch("neptune_memory.graph._episode_id", return_value="https://g-test.example/episode/E-00000001")
    @patch("neptune_memory.graph._generate_abstract", return_value="abstract")
    @patch("neptune_memory.graph.CypherBatch")
    def test_local_skips_graph(self, MockBatch, _abs, _eid, _sid, _tier, _redact,
                               mock_query, mock_daemon, mock_ep_write):
        hook = _load_hook()
        import io
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook, return_value=json.dumps({"prompt": _PROMPT})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            hook.main()
        mock_ep_write.assert_called_once()
        mock_daemon.assert_called_once()
        # Local mode must NOT create any CypherBatch (no graph writes)
        MockBatch.assert_not_called()


class TestStorageModeGraph:
    """mode=graph: graph write only, NO local write or daemon_index."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._store_jsonld_deferred")
    @patch("neptune_memory.graph._create_interaction_deferred",
           return_value="interaction/int-test")
    @patch("neptune_memory.graph.chain_append_episode", return_value=None)
    @patch("neptune_memory.graph.CypherBatch")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._redact_secrets", side_effect=lambda t: (t, []))
    @patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, eid, tag: (t, None))
    @patch("neptune_memory.graph._get_session_id", return_value="https://g-test.example/session/s-00000001")
    @patch("neptune_memory.graph._episode_id", return_value="https://g-test.example/episode/E-00000001")
    @patch("neptune_memory.graph._generate_abstract", return_value="abstract")
    def test_graph_skips_local(self, _abs, _eid, _sid, _tier, _redact,
                               mock_query, MockBatch, mock_chain,
                               _int_deferred, mock_store_deferred,
                               mock_daemon, mock_ep_write):
        hook = _load_hook()
        import io
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook, return_value=json.dumps({"prompt": _PROMPT})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            hook.main()
        mock_ep_write.assert_not_called()
        mock_daemon.assert_not_called()
        mock_store_deferred.assert_called_once()  # Episode creation via batch
        mock_chain.assert_called_once_with(  # the graph chain, after the batch
            "https://g-test.example/session/s-00000001",
            "https://g-test.example/episode/E-00000001")


class TestStorageModeBoth:
    """mode=both: all writes happen."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._store_jsonld_deferred")
    @patch("neptune_memory.graph._create_interaction_deferred",
           return_value="interaction/int-test")
    @patch("neptune_memory.graph.chain_append_episode", return_value=None)
    @patch("neptune_memory.graph.CypherBatch")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._redact_secrets", side_effect=lambda t: (t, []))
    @patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, eid, tag: (t, None))
    @patch("neptune_memory.graph._get_session_id", return_value="https://g-test.example/session/s-00000001")
    @patch("neptune_memory.graph._episode_id", return_value="https://g-test.example/episode/E-00000001")
    @patch("neptune_memory.graph._generate_abstract", return_value="abstract")
    def test_both_does_all(self, _abs, _eid, _sid, _tier, _redact,
                           mock_query, MockBatch, mock_chain,
                           _int_deferred, mock_store_deferred,
                           mock_daemon, mock_ep_write):
        hook = _load_hook()
        import io
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook, return_value=json.dumps({"prompt": _PROMPT})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            hook.main()
        mock_ep_write.assert_called_once()
        mock_daemon.assert_called_once()
        mock_store_deferred.assert_called_once()  # Episode creation via batch
        mock_chain.assert_called_once_with(  # the graph chain, after the batch
            "https://g-test.example/session/s-00000001",
            "https://g-test.example/episode/E-00000001")


class TestDaemonRedaction:
    """daemon_index must receive content with secrets redacted."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._redact_secrets", side_effect=lambda t: (t, []))
    @patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, eid, tag: (t, None))
    @patch("neptune_memory.graph._get_session_id", return_value="https://g-test.example/session/s-00000001")
    @patch("neptune_memory.graph._episode_id", return_value="https://g-test.example/episode/E-00000001")
    @patch("neptune_memory.graph._generate_abstract", return_value="abstract")
    def test_redacts_secrets_before_daemon(self, _abs, _eid, _sid, _tier, _redact,
                                           _query, mock_daemon, mock_ep_write):
        secret_prompt = "Use key AKIAIOSFODNN7EXAMPLE to access"
        hook = _load_hook()
        import io
        with patch("sys.stdin", io.StringIO(_stdin_payload(prompt=secret_prompt))):
            with _patch_prompt(hook,
                              return_value=json.dumps({"prompt": secret_prompt})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            hook.main()
        # daemon_index should have been called with redacted doc
        assert mock_daemon.called
        doc_arg = mock_daemon.call_args[0][0]
        doc_str = json.dumps(doc_arg)
        assert "AKIAIOSFODNN7EXAMPLE" not in doc_str
        assert "[REDACTED]" in doc_str

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._redact_secrets", side_effect=lambda t: (t, []))
    @patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, eid, tag: (t, None))
    @patch("neptune_memory.graph._get_session_id", return_value="https://g-test.example/session/s-00000001")
    @patch("neptune_memory.graph._episode_id", return_value="https://g-test.example/episode/E-00000001")
    @patch("neptune_memory.graph._generate_abstract", return_value="abstract")
    def test_redacts_multiple_secret_patterns(self, _abs, _eid, _sid, _tier, _redact,
                                              _query, mock_daemon, mock_ep_write):
        secret_prompt = "token sk-abc123 and ghp_xxxx and xoxb-foo"
        hook = _load_hook()
        import io
        with patch("sys.stdin", io.StringIO(_stdin_payload(prompt=secret_prompt))):
            with _patch_prompt(hook,
                              return_value=json.dumps({"prompt": secret_prompt})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            hook.main()
        assert mock_daemon.called
        doc_str = json.dumps(mock_daemon.call_args[0][0])
        assert "sk-abc123" not in doc_str
        assert "ghp_xxxx" not in doc_str
        assert "xoxb-foo" not in doc_str


def test_kiro_api_key_redacted_by_stop_hook():
    """_SECRET_RE (used by _redact_for_daemon and the local fallback) scrubs ksk_ keys."""
    mod = _load_hook()
    key = "ksk_" + "Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z"
    out = mod._redact_for_daemon({"agent_response": f"env shows KIRO_API_KEY={key}", "n": 1})
    assert key not in out["agent_response"]
    assert "[REDACTED]" in out["agent_response"]
    assert out["n"] == 1


def test_stateless_ghs_redacted_by_stop_hook():
    """_SECRET_RE masks a stateless installation token (ghs_<APPID>_<JWT>) whole."""
    from _gh_tokens import leaked_windows, stateless_ghs
    mod = _load_hook()
    tok = stateless_ghs()
    out = mod._redact_for_daemon({"agent_response": f"push failed: {tok}. retrying"})
    assert leaked_windows(tok, out["agent_response"]) == [], out
    assert out["agent_response"] == "push failed: [REDACTED]. retrying"


class TestBothModeChainAfterALocalOnlyEpisode:
    """NEPTUNE_MEMORY_EPISODE_STORAGE=both. A Stop that writes only the local
    copy (no time was left for the graph copy, or the graph ids could not be
    made) moves the local chain head file to an episode the graph does not
    have. The next Stop's graph copy must still join the graph's chain:
    (new)-[:precededBy]->(the Session's chainHead in the graph), and the new
    episode becomes the chainHead. The local copy keeps its own chain."""

    SID = "https://g-test.example/session/s-00000001"
    E0 = "https://g-test.example/episode/E-00000000"  # the graph's chainHead
    E2 = "https://g-test.example/episode/E-00000002"

    def _stop(self, tmp_path, eid, chain_append, out_of_time=False, hook_patches=None,
              cypher_batch=None):
        """Run one Stop; return (the local episode doc, stderr). hook_patches:
        {name: object} put in place of hooks/stop's own names; cypher_batch:
        the graph's CypherBatch class (a plain mock by default)."""
        import io
        from neptune_memory import session_identity
        if not session_identity.read_session_id(tmp_path):  # as bin/setup leaves it
            session_identity.write_session_file(tmp_path, self.SID.rsplit("/", 1)[-1])
        hook = _load_hook()
        err = io.StringIO()
        with contextlib.ExitStack() as st:
            st.enter_context(patch.dict(os.environ, {
                "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
                "NEPTUNE_GRAPH_ID": "g",
                "NEPTUNE_MEMORY_PROJECT_DIR": str(tmp_path)}))  # the head file
            ep_write = st.enter_context(patch("neptune_memory.episodes.episode_write"))
            st.enter_context(patch("neptune_memory.episode_index.client.daemon_index"))
            st.enter_context(patch("neptune_memory.graph._store_jsonld_deferred"))
            st.enter_context(patch("neptune_memory.graph._create_interaction_deferred",
                                   return_value="interaction/int-test"))
            st.enter_context(patch("neptune_memory.graph.CypherBatch",
                                   cypher_batch or MagicMock()))
            st.enter_context(patch("neptune_memory.graph._query", return_value=[]))
            st.enter_context(patch("neptune_memory.graph._redact_secrets",
                                   side_effect=lambda t: (t, [])))
            st.enter_context(patch("neptune_memory.graph._tier_to_s3",
                                   side_effect=lambda t, eid, tag: (t, None)))
            st.enter_context(patch("neptune_memory.graph._get_session_id",
                                   return_value=self.SID))
            st.enter_context(patch("neptune_memory.graph._episode_id", return_value=eid))
            st.enter_context(patch("neptune_memory.graph._generate_abstract",
                                   return_value="abstract"))
            st.enter_context(patch("neptune_memory.graph.chain_append_episode",
                                   side_effect=chain_append))
            st.enter_context(patch.object(hook.prompt_file, "take",
                                          return_value={"prompt": _PROMPT}))
            st.enter_context(patch.object(hook, "_out_of_time",
                                          return_value=out_of_time))
            st.enter_context(patch("sys.stdin", io.StringIO(_stdin_payload())))
            st.enter_context(patch("sys.stderr", err))
            for name, obj in (hook_patches or {}).items():
                st.enter_context(patch.object(hook, name, obj))
            hook.main()
        ep_write.assert_called_once()
        return ep_write.call_args[0][0], err.getvalue()

    @pytest.mark.parametrize("skip", ["no time left", "graph ids not made"])
    def test_next_graph_copy_links_to_the_graph_head(self, tmp_path, skip):
        from neptune_memory import graph
        # Bare sibling import (conftest puts test/ on sys.path): test/ has no
        # __init__.py, so "test.test_capture_cli" resolves into the stdlib
        # "test" package on Pythons that ship it (actions/setup-python).
        from test_capture_cli import _FakeChainGraph, _with_fake
        real_append = graph.chain_append_episode
        g = _FakeChainGraph(head=self.E0)

        def append(sid, eid, **kw):
            return _with_fake(g, lambda: real_append(sid, eid, **kw))

        if skip == "no time left":
            e1 = "https://g-test.example/episode/E-00000001"
            self._stop(tmp_path, e1, append, out_of_time=True)
        else:  # the endpoint lookup failed: a path-form id, kept local
            e1 = "episode/E-00000001"
            self._stop(tmp_path, "/" + e1, append)
        assert (g.head, g.preceded) == (self.E0, []), "the first Stop reached the graph"

        doc, err = self._stop(tmp_path, self.E2, append)

        assert g.head == self.E2, err
        assert g.preceded == [(self.E2, self.E0)], err
        assert doc.get("memory:prev_episode_id") == e1  # the local chain

    @pytest.mark.parametrize("skip", ["no time left", "graph ids not made"])
    def test_a_skipped_graph_copy_is_reported(self, tmp_path, skip):
        """The local copy is written and the graph copy is not tried: stderr,
        EpisodeCreated status=error, and (graph ids only) graph health false."""
        emit, health = MagicMock(), MagicMock()
        patches = {"_telemetry_emit": emit, "_write_graph_health": health}
        if skip == "no time left":
            _, err = self._stop(tmp_path, self.E2, None, out_of_time=True,
                                hook_patches=patches)
        else:
            _, err = self._stop(tmp_path, "/episode/E-00000001", None, hook_patches=patches)
        assert "graph copy not written:" in err
        events = [c for c in emit.call_args_list if c.args[0] == "EpisodeCreated"]
        assert len(events) == 1 and events[0].args[2] == "error", emit.call_args_list
        assert events[0].kwargs["properties"]["skipped"] is True
        if skip == "no time left":
            assert events[0].kwargs["error_type"] == "timeout"
            health.assert_not_called()
        else:
            health.assert_called_once()
            assert health.call_args.args[0] is False

    def test_a_failed_graph_copy_is_reported(self, tmp_path):
        """The episode's graph write fails: EpisodeCreated status=error, graph
        health false, and stderr says so, as for a copy that is not tried."""
        from neptune_memory.graph import GraphError
        batch = MagicMock()
        batch.return_value.execute.side_effect = GraphError("graph write failed")
        emit, health = MagicMock(), MagicMock()
        _, err = self._stop(tmp_path, self.E2, None, cypher_batch=batch,
                            hook_patches={"_telemetry_emit": emit,
                                          "_write_graph_health": health})
        batch.return_value.execute.assert_called_once()
        events = [c for c in emit.call_args_list if c.args[0] == "EpisodeCreated"]
        assert len(events) == 1 and events[0].args[2] == "error", emit.call_args_list
        assert "skipped" not in events[0].kwargs["properties"]
        assert [c.args[0] for c in health.call_args_list] == [False]
        assert "graph copy not written: graph write failed" in err, err

    def test_a_chain_failure_is_reported_not_fatal(self, tmp_path):
        from neptune_memory.graph import GraphError

        def append(sid, eid, **kw):
            raise GraphError("head kept moving")

        _, err = self._stop(tmp_path, self.E2, append)
        assert "episode chain not linked: head kept moving" in err
