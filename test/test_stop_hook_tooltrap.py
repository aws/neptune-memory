# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for tooltrap staging in hooks/stop — storage mode gate + attribution.

Uses the same importlib pattern as test_stop_hook_storage_mode.py.
Tests the tooltrap section of the stop hook (tool action staging)
across local/graph/both modes, verifying consumption, attribution,
and S3 failure handling.
"""
import contextlib
import importlib.util
import importlib.machinery
import io
import json
import os
import sys
import tempfile
from unittest.mock import patch, MagicMock

import pytest

HOOK_PATH = os.path.join(os.path.dirname(__file__), "..", "hooks", "stop")
PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

pytestmark = pytest.mark.usefixtures("home_of_its_own")  # the Stop writes under HOME


@pytest.fixture(autouse=True)
def _cleanup_patches():
    """Ensure all patches are stopped even if a test assertion fails."""
    yield
    patch.stopall()


@pytest.fixture(autouse=True)
def _no_tmux_pane(monkeypatch):
    """Run inside a tmux agent window, owned_pane() finds that window by
    process ancestry and owns_turn() reports "not this turn", so the hook
    returns before capture. These tests are about capture."""
    for v in ("TMUX", "TMUX_PANE", "NEPTUNE_MEMORY_BELL", "NEPTUNE_TASK_ID"):
        monkeypatch.delenv(v, raising=False)
    with patch("neptune_memory.tmux_pane.owned_pane", return_value=""):
        yield


@pytest.fixture(autouse=True)
def _guard_no_real_graph():
    """CN-035: prevent accidental graph access during unit tests. Also stub
    the S3 client: the stager creates it up front, which needs a real AWS
    profile (absent under the isolated test HOME)."""
    with patch.dict(os.environ, {
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9876",
        "NEPTUNE_GRAPH_ID": "test-guard",
    }), patch("neptune_memory.graph._s3_client", return_value=MagicMock()):
        yield


sys.path.insert(0, PROJECT)

SESSION = "session/s-7e57a123"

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




def _load_hook():
    """Load hooks/stop as a module."""
    loader = importlib.machinery.SourceFileLoader("stop_hook", HOOK_PATH)
    spec = importlib.util.spec_from_loader("stop_hook", loader, origin=HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = HOOK_PATH
    spec.loader.exec_module(mod)
    return mod


def _stdin_payload():
    return json.dumps({
        "hook_event_name": "stop",
        "cwd": _RUN_DIR,
        "assistant_response": "Done.",
    })


def _write_tooltrap_jsonl(tmpdir, session_id, events):
    """Write a tooltrap JSONL file matching the stop hook's expected layout."""
    date_dir = os.path.join(tmpdir, "tooltrap", "2026", "09", "08")
    os.makedirs(date_dir, exist_ok=True)
    filepath = os.path.join(date_dir, f"tooltrap_{session_id}.jsonl")
    with open(filepath, "w") as f:
        for evt in events:
            f.write(json.dumps(evt) + "\n")
    return filepath


def _make_tool_event(tool="GraphSearch", output="results"):
    return {
        "event": "postToolUse",
        "tool": tool,
        "ts": 1725811200000,
        "input": {"query": "test"},
        "output": output,
    }


# ── Common patches for episode creation ────────────────────────────

_COMMON_PATCHES = {
    "neptune_memory.graph._redact_secrets": lambda t: (t, []),
    "neptune_memory.graph._tier_to_s3": lambda t, eid, tag: (t, None),
    "neptune_memory.graph._get_session_id": lambda: "https://g-test.example/session/s-test123",
    "neptune_memory.graph._episode_id": lambda: "https://g-test.example/episode/E-test123",
    "neptune_memory.graph._generate_abstract": lambda *a, **kw: "abstract",
    "neptune_memory.graph._store_jsonld_deferred": lambda doc, batch, **kw: {"id": "https://g-test.example/episode/E-test123", "type": "memory:Episode"},
    "neptune_memory.graph._create_interaction_deferred": lambda batch, **kw: "interaction/int-test123",
    "neptune_memory.graph.chain_append_episode": lambda *a, **kw: None,
    # stage_tool_actions confirms the parent Episode exists before writing.
    "neptune_memory.graph._query_read": lambda *a, **kw: [{"id": "episode/E-test123"}],
    "neptune_memory.graph._graph_endpoint": lambda: "https://g-test.example",
}



@contextlib.contextmanager
def _patch_prompt(hook, return_value):
    """The turn's saved prompt. The stop hook takes it with
    neptune_memory.prompt_file; _safe_read returns the same text for the
    hook's other files (session id, chain head), as before."""
    with patch.object(hook, "_safe_read", return_value=return_value), \
         patch.object(hook.prompt_file, "take",
                      return_value=json.loads(return_value) if return_value else None):
        yield

class TestTooltrapLocalMode:
    """mode=local: JSONL consumed, NO S3 upload."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    def test_local_consumes_jsonl(self, _query, _daemon, _ep_write):
        """In local mode, JSONL files should be consumed (deleted) without S3."""
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()

        # Create a mock tooltrap_stage module
        mock_consume = MagicMock()
        mock_stage = MagicMock()
        mock_stage.find_tooltrap_events.return_value = (
            [_make_tool_event()], ["/tmp/fake.jsonl"])
        mock_stage.consume_tooltrap_files = mock_consume
        mock_stage.build_resource_content.return_value = '{"test": true}'
        mock_stage.build_resource_doc.return_value = {
            "title": "GraphSearch", "seq": 0, "format": "application/json"}
        mock_stage.MEMORY_PRECEDED_BY = "http://aws.amazon.com/neptune/memory/vocab#precededBy"
        mock_stage.MEMORY_CHAIN_HEAD = "http://aws.amazon.com/neptune/memory/vocab#chainHead"

        hook = _load_hook()
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook,
                              return_value=json.dumps({"prompt": "test"})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            with patch.dict("sys.modules",
                                            {"hooks.tooltrap_stage": mock_stage}):
                                hook.main()

        # In local mode: consume should be called (JSONL deleted)
        mock_consume.assert_called_once()


class TestTooltrapGraphMode:
    """mode=graph: S3 upload + graph batch + consume."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._upload_resource_to_s3",
           return_value="s3://bucket/key.json")
    @patch("neptune_memory.graph._resource_id", return_value="resource/R-test1")
    @patch("neptune_memory.graph.CypherBatch")
    def test_graph_uploads_and_creates_nodes(self, MockBatch, _rid, _upload,
                                              _query, _daemon, _ep_write):
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()

        # CypherBatch is constructed multiple times (episode chain + tooltrap)
        mock_batches = []
        def make_batch():
            b = MagicMock()
            mock_batches.append(b)
            return b
        MockBatch.side_effect = make_batch

        hook = _load_hook()
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook,
                              return_value=json.dumps({"prompt": "test"})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            with patch("hooks.tooltrap_stage.find_tooltrap_events") as mock_find:
                                mock_find.return_value = (
                                    [_make_tool_event()], ["/tmp/fake.jsonl"])
                                with patch("hooks.tooltrap_stage.consume_tooltrap_files") as mock_consume:
                                    hook.main()

        # S3 upload should be called
        _upload.assert_called_once()
        # At least one batch should have ToolAction CREATE statements
        ta_batch = [b for b in mock_batches
                    if any("ToolAction" in str(c) or "creator" in str(c)
                           for c in b.add.call_args_list)]
        assert len(ta_batch) >= 1, f"No ToolAction batch found in {len(mock_batches)} batches"
        ta_batch[0].execute.assert_called_once()
        # Consume should be called after successful batch
        mock_consume.assert_called_once()

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g",
                             "NEPTUNE_MEMORY_AGENT_NAME": "test-agent"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._upload_resource_to_s3",
           return_value="s3://bucket/key.json")
    @patch("neptune_memory.graph._resource_id", return_value="resource/R-test1")
    @patch("neptune_memory.graph.CypherBatch")
    def test_graph_sets_creator_attribution(self, MockBatch, _rid, _upload,
                                             _query, _daemon, _ep_write):
        """ToolAction nodes should have dcterms:creator set."""
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()

        mock_batches = []
        def make_batch():
            b = MagicMock()
            mock_batches.append(b)
            return b
        MockBatch.side_effect = make_batch

        hook = _load_hook()
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook,
                              return_value=json.dumps({"prompt": "test"})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            with patch("hooks.tooltrap_stage.find_tooltrap_events") as mock_find:
                                mock_find.return_value = (
                                    [_make_tool_event()], ["/tmp/fake.jsonl"])
                                with patch("hooks.tooltrap_stage.consume_tooltrap_files", return_value=1):
                                    hook.main()

        # Find the batch that has CREATE with creator
        all_add_calls = []
        for b in mock_batches:
            all_add_calls.extend(b.add.call_args_list)
        create_calls = [c for c in all_add_calls
                        if len(c[0]) >= 2 and isinstance(c[0][1], dict)
                        and "creator" in c[0][1]]
        assert len(create_calls) >= 1, f"No CREATE with creator found in {len(all_add_calls)} statements"
        params = create_calls[0][0][1]
        assert params["creator"] == "test-agent"


class TestTooltrapS3Failure:
    """S3 upload failure: no consume, no batch."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._upload_resource_to_s3",
           side_effect=Exception("S3 error"))
    @patch("neptune_memory.graph._resource_id", return_value="resource/R-test1")
    @patch("neptune_memory.graph.CypherBatch")
    def test_s3_failure_quarantines_files(self, MockBatch, _rid, _upload,
                                      _query, _daemon, _ep_write):
        """When S3 upload fails, JSONL should be quarantined (not consumed) to preserve data."""
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()

        mock_batches = []
        def make_batch():
            b = MagicMock()
            mock_batches.append(b)
            return b
        MockBatch.side_effect = make_batch

        hook = _load_hook()
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook,
                              return_value=json.dumps({"prompt": "test"})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            with patch("hooks.tooltrap_stage.find_tooltrap_events") as mock_find:
                                mock_find.return_value = (
                                    [_make_tool_event()], ["/tmp/fake.jsonl"])
                                with patch("hooks.tooltrap_stage.consume_tooltrap_files") as mock_consume:
                                    with patch("hooks.tooltrap_stage.quarantine_tooltrap_files") as mock_quarantine:
                                        hook.main()

        # The episode chain batch may still execute, but the tooltrap batch should NOT
        ta_batches = [b for b in mock_batches
                      if any("ToolAction" in str(c) for c in b.add.call_args_list)]
        assert len(ta_batches) == 0, "ToolAction batch should not exist when S3 fails"
        # JSONL should be quarantined, NOT consumed
        mock_quarantine.assert_called_once_with(["/tmp/fake.jsonl"])
        mock_consume.assert_not_called()

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph.CypherBatch")
    def test_non_runtime_error_from_staging_still_quarantines(
            self, MockBatch, _query, _daemon, _ep_write):
        """any staging error, not only RuntimeError, must
        reach the quarantine step — otherwise the turn's JSONL stays on disk
        and is attached to the NEXT turn's episode."""
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()
        MockBatch.side_effect = lambda: MagicMock()

        hook = _load_hook()
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook,
                              return_value=json.dumps({"prompt": "test"})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            with patch("hooks.tooltrap_stage.find_tooltrap_events") as mock_find:
                                mock_find.return_value = (
                                    [_make_tool_event()], ["/tmp/fake.jsonl"])
                                with patch("hooks.tooltrap_stage.stage_tool_actions",
                                           side_effect=ValueError("unexpected")):
                                    with patch("hooks.tooltrap_stage.consume_tooltrap_files") as mock_consume:
                                        with patch("hooks.tooltrap_stage.quarantine_tooltrap_files") as mock_quarantine:
                                            hook.main()

        mock_quarantine.assert_called_once_with(["/tmp/fake.jsonl"])
        mock_consume.assert_not_called()


class TestTooltrapQuarantineIsReported:
    """Tool events that are not staged go to .failed/, where they are deleted
    a day later: the Stop names the real cause on stderr and emits telemetry."""

    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph.CypherBatch")
    def _stop(self, MockBatch, _query, _daemon, _ep_write, *, stage, payload=None,
              out_of_time=False):
        """Run the Stop with one tool event; stage_tool_actions does `stage`.
        Returns (telemetry emit mock, stderr, stdout, quarantine mock)."""
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()
        MockBatch.side_effect = lambda: MagicMock()
        hook = _load_hook()
        emit, err, out = MagicMock(), io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO(payload or _stdin_payload())), \
             _patch_prompt(hook, return_value=json.dumps({"prompt": "test"})), \
             patch.object(hook, "_safe_write"), patch.object(hook, "_telemetry_emit", emit), \
             patch.object(hook, "_out_of_time", return_value=out_of_time), \
             patch("os.path.exists", return_value=True), patch("os.unlink"), \
             patch("hooks.tooltrap_stage.find_tooltrap_events",
                   return_value=([_make_tool_event()], ["/tmp/fake.jsonl"])), \
             patch("hooks.tooltrap_stage.stage_tool_actions", side_effect=stage), \
             patch("hooks.tooltrap_stage.consume_tooltrap_files"), \
             patch("hooks.tooltrap_stage.quarantine_tooltrap_files") as mock_quarantine, \
             patch("sys.stderr", err), patch("sys.stdout", out):
            hook.main()
        return emit, err.getvalue(), out.getvalue(), mock_quarantine

    @staticmethod
    def _events(emit, name):
        return [c for c in emit.call_args_list if c.args[0] == name]

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"})
    def test_out_of_time_staging_is_reported(self):
        emit, err, _, mock_quarantine = self._stop(
            stage=RuntimeError("tool action staging out of time"))
        mock_quarantine.assert_called_once_with(["/tmp/fake.jsonl"])
        assert "1 tool events not written to the graph (tool action staging out of time)" in err, err
        assert "deleted a day later" in err and "S3 staging failed" not in err
        quarantined = self._events(emit, "ToolEventsQuarantined")
        assert len(quarantined) == 1 and quarantined[0].kwargs["error_type"] == "timeout"
        assert quarantined[0].kwargs["properties"]["quarantined"] == 1
        # No upload failed, so no per-upload event either.
        assert not self._events(emit, "ToolActionUploadFailed")

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"})
    def test_a_failed_upload_is_counted_once(self):
        """stage_tool_actions sends ToolActionUploadFailed for each failed
        upload, then raises; the quarantine is a separate event."""
        def stage(events, eid, **kw):
            kw["on_upload_error"](events[0], OSError("S3 said no"))
            raise RuntimeError("tool action S3 staging failed (1/1 uploads)")
        emit, err, _, mock_quarantine = self._stop(stage=stage)
        mock_quarantine.assert_called_once_with(["/tmp/fake.jsonl"])
        uploads = self._events(emit, "ToolActionUploadFailed")
        assert len(uploads) == 1, emit.call_args_list
        assert uploads[0].kwargs["properties"]["tool_name"] != "*"
        quarantined = self._events(emit, "ToolEventsQuarantined")
        assert len(quarantined) == 1 and quarantined[0].kwargs["error_type"] == "other"

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
                             "NEPTUNE_GRAPH_ID": "g"})
    def test_no_time_left_for_the_graph_copy_is_a_timeout(self):
        """In both mode a Stop with no time left skips the graph copy, so the
        tool events are never staged: the same cause as EpisodeCreated."""
        emit, err, _, mock_quarantine = self._stop(
            stage=AssertionError("not staged with no graph episode"), out_of_time=True)
        mock_quarantine.assert_called_once_with(["/tmp/fake.jsonl"])
        assert "(no time was left for the graph copy)" in err, err
        quarantined = self._events(emit, "ToolEventsQuarantined")
        assert len(quarantined) == 1 and quarantined[0].kwargs["error_type"] == "timeout"
        episode = self._events(emit, "EpisodeCreated")
        assert len(episode) == 1 and episode[0].kwargs["error_type"] == "timeout"

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
                             "NEPTUNE_GRAPH_ID": "g",
                             "NEPTUNE_MEMORY_CLIENT": "claude-code"})
    def test_claude_code_is_told_the_tool_calls_were_not_saved(self):
        """The episode is saved (local and graph) but its tool calls are not:
        Claude Code shows the user a systemMessage, kiro-cli prints none."""
        payload = json.dumps({"hook_event_name": "Stop", "cwd": _RUN_DIR,
                              "session_id": "0f6e2b1c-claude-code",
                              "last_assistant_message": "Done."})
        emit, err, out, _ = self._stop(stage=RuntimeError("tool action staging out of time"),
                                       payload=payload)
        assert json.loads(out) == {"systemMessage": (
            "NeptuneMemory: the graph copy of this turn's tool calls was not saved: "
            "tool action staging out of time")}, (out, err)

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
                             "NEPTUNE_GRAPH_ID": "g"})
    def test_kiro_cli_gets_no_system_message(self):
        _, _, out, _ = self._stop(stage=RuntimeError("tool action staging out of time"))
        assert out == ""


class TestTooltrapCircuitBreaker:
    """An S3 failure on the probe upload bails before the rest are attempted."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"})
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._query", return_value=[])
    @patch("neptune_memory.graph._upload_resource_to_s3",
           side_effect=Exception("S3 error"))
    @patch("neptune_memory.graph._resource_id", return_value="resource/R-test1")
    @patch("neptune_memory.graph.CypherBatch")
    def test_circuit_breaker_bails_after_3_failures(self, MockBatch, _rid, _upload,
                                                     _query, _daemon, _ep_write):
        """With 5 events and all S3 uploads failing, the first (probe) upload
        fails and the other 4 are never attempted."""
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()

        mock_batches = []
        def make_batch():
            b = MagicMock()
            mock_batches.append(b)
            return b
        MockBatch.side_effect = make_batch

        # 5 events — circuit breaker triggers after 3 consecutive S3 failures
        events = [_make_tool_event(tool=f"tool_{i}") for i in range(5)]

        hook = _load_hook()
        with patch("sys.stdin", io.StringIO(_stdin_payload())):
            with _patch_prompt(hook,
                              return_value=json.dumps({"prompt": "test"})):
                with patch.object(hook, "_safe_write"):
                    with patch("os.path.exists", return_value=True):
                        with patch("os.unlink"):
                            with patch("hooks.tooltrap_stage.find_tooltrap_events") as mock_find:
                                mock_find.return_value = (events, ["/tmp/fake.jsonl"])
                                with patch("hooks.tooltrap_stage.consume_tooltrap_files", return_value=1):
                                    with patch("hooks.tooltrap_stage.quarantine_tooltrap_files") as mock_quarantine:
                                        hook.main()

        # Only the probe upload runs (staging bails before the parallel phase)
        assert _upload.call_count == 1
        # No ToolAction batch should execute (all S3 failed)
        ta_batches = [b for b in mock_batches
                      if any("ToolAction" in str(c) for c in b.add.call_args_list)]
        assert len(ta_batches) == 0
        # Files should be quarantined (not consumed)
        mock_quarantine.assert_called_once()


class TestScopeResolution:
    """Verify scope_id resolves correctly with env var fast path and graph fallback."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"}, clear=False)
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._upload_resource_to_s3",
           return_value="s3://bucket/key.json")
    @patch("neptune_memory.graph._resource_id", return_value="resource/R-test1")
    @patch("neptune_memory.graph._now", return_value="2026-09-13T00:00:00Z")
    @patch("neptune_memory.graph.CypherBatch")
    def test_env_var_scope_used_when_set(self, MockBatch, _now, _rid, _upload,
                                          _daemon, _ep_write):
        """NEPTUNE_MEMORY_SCOPE_ID env var is the fast path — no graph query needed."""
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()

        mock_query = patch("neptune_memory.graph._query", return_value=[]).start()

        mock_batches = []
        def make_batch():
            b = MagicMock()
            mock_batches.append(b)
            return b
        MockBatch.side_effect = make_batch

        hook = _load_hook()
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_SCOPE_ID": "https://g-test.us-east-1.neptune-graph.amazonaws.com/scope/S-0000800e",
                                     "NEPTUNE_TASK_ID": "task/T-00008029"}):  # a worker run
            with patch("sys.stdin", io.StringIO(_stdin_payload())):
                with _patch_prompt(hook,
                                  return_value=json.dumps({"prompt": "test"})):
                    with patch.object(hook, "_safe_write"):
                        with patch("os.path.exists", return_value=True):
                            with patch("os.unlink"):
                                with patch("hooks.tooltrap_stage.find_tooltrap_events") as mock_find:
                                    mock_find.return_value = (
                                        [_make_tool_event()], ["/tmp/fake.jsonl"])
                                    with patch("hooks.tooltrap_stage.consume_tooltrap_files", return_value=1):
                                        hook.main()

        # With env var set, ToolAction batch should include scope MERGE with the env scope
        all_add_calls = []
        for b in mock_batches:
            all_add_calls.extend(b.add.call_args_list)
        scope_merges = [c for c in all_add_calls
                        if len(c[0]) >= 2 and isinstance(c[0][1], dict)
                        and "scope/S-0000800e" in str(c[0][1].get("scid", ""))]
        assert len(scope_merges) >= 1, "Env var scope should be used in ToolAction batch"

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                             "NEPTUNE_GRAPH_ID": "g"}, clear=False)
    @patch("neptune_memory.episodes.episode_write")
    @patch("neptune_memory.episode_index.client.daemon_index")
    @patch("neptune_memory.graph._upload_resource_to_s3",
           return_value="s3://bucket/key.json")
    @patch("neptune_memory.graph._resource_id", return_value="resource/R-test1")
    @patch("neptune_memory.graph.CypherBatch")
    def test_no_scope_when_env_and_graph_both_empty(self, MockBatch, _rid, _upload,
                                                      _daemon, _ep_write):
        """With no env var and no graph scope, scope_id should be None — no scope MERGE."""
        for name, fn in _COMMON_PATCHES.items():
            patch(name, side_effect=fn).start()

        # Ensure no NEPTUNE_MEMORY_SCOPE_ID in env
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)

            mock_query = patch("neptune_memory.graph._query", return_value=[]).start()

            mock_batches = []
            def make_batch():
                b = MagicMock()
                mock_batches.append(b)
                return b
            MockBatch.side_effect = make_batch

            hook = _load_hook()
            with patch("sys.stdin", io.StringIO(_stdin_payload())):
                with _patch_prompt(hook,
                                  return_value=json.dumps({"prompt": "test"})):
                    with patch.object(hook, "_safe_write"):
                        with patch("os.path.exists", return_value=True):
                            with patch("os.unlink"):
                                with patch("hooks.tooltrap_stage.find_tooltrap_events") as mock_find:
                                    mock_find.return_value = (
                                        [_make_tool_event()], ["/tmp/fake.jsonl"])
                                    with patch("hooks.tooltrap_stage.consume_tooltrap_files", return_value=1):
                                        hook.main()

        # No scope MERGE should occur
        all_add_calls = []
        for b in mock_batches:
            all_add_calls.extend(b.add.call_args_list)
        scope_merges = [c for c in all_add_calls
                        if len(c[0]) >= 2 and isinstance(c[0][1], dict)
                        and "scid" in c[0][1]]
        assert len(scope_merges) == 0, "No scope MERGE should occur when scope_id is None"
        # Non-vacuous: the ToolAction capture actually ran (an early return
        # would also produce zero scope MERGEs).
        assert _upload.called, "ToolAction body was never uploaded"
        assert mock_batches and all_add_calls, "no ToolAction batch was built"
