# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for bin/neptune-memory-capture — stateless episode capture CLI.

Runs the CLI as a subprocess (its real interface) in local-only storage mode
so no graph/S3/Bedrock infrastructure is required. Covers:
  - happy path: episode written, session derived from session_key, exit 0
  - determinism: same session_key → same session id across invocations
  - concurrency: parallel invocations with distinct payloads never swap halves
  - redaction: secrets never reach the local JSONL
  - promptless turns: an empty prompt is captured; an absent one is rejected
  - validation: non-string prompt / missing response / bad JSON → exit 2
  - tools_used propagation
"""
import gzip
import json
import os
import subprocess
import sys
import concurrent.futures
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "bin" / "neptune-memory-capture"
PYTHON = sys.executable


def _run(payload, tmp_path, extra_env=None, raw_stdin=None):
    """Run the CLI with a payload dict (or raw stdin), local-only storage."""
    env = os.environ.copy()
    env.pop("NEPTUNE_GRAPH_ID", None)  # force local-only downgrade
    env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "local"
    env["NEPTUNE_MEMORY_EPISODE_DIR"] = str(tmp_path / "episodes")
    if extra_env:
        env.update(extra_env)
    stdin = raw_stdin if raw_stdin is not None else json.dumps(payload)
    return subprocess.run(
        [PYTHON, str(CLI)], input=stdin, capture_output=True, text=True,
        env=env, cwd=str(ROOT), timeout=60)


def _episode_docs(tmp_path):
    """Read back every episode JSON doc written under the tmp episode dir."""
    docs = []
    base = tmp_path / "episodes"
    for f in sorted(base.rglob("*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                docs.append(json.loads(line))
    for f in sorted(base.rglob("*.jsonl.gz")):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                if line.strip():
                    docs.append(json.loads(line))
    return docs


def _payload(**overrides):
    p = {
        "contract_version": 1,
        "prompt": "How should auth tokens be managed?",
        "assistant_response": "Use short-lived tokens with rotation.",
        "agent": "TestAgent",
        "session_key": "kiroom/room-abc/14",
        "tools_used": ["GraphSearch", "TaskCreate"],
        "end_reason": "completed",
    }
    p.update(overrides)
    return p


class TestHappyPath:
    def test_captures_episode_locally(self, tmp_path):
        proc = _run(_payload(), tmp_path)
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["episode_id"].startswith("episode/E-")
        assert out["session_id"].startswith("session/s-")
        assert out["mode"] == "local"

        docs = _episode_docs(tmp_path)
        assert len(docs) == 1
        doc = docs[0]
        assert doc["dcterms:description"] == _payload()["prompt"]
        assert doc["memory:agentResponse"] == _payload()["assistant_response"]
        assert doc["memory:session_id"] == out["session_id"]
        assert doc["memory:tools_used"] == ["GraphSearch", "TaskCreate"]

    def test_long_turn_keeps_full_text_locally(self, tmp_path):
        """like hooks/stop, the local copy is not cut at 2000/4000."""
        prompt = "p" * 12_000 + "PEND"
        response = "r" * 20_000 + "REND"
        r = _run(_payload(prompt=prompt, assistant_response=response), tmp_path)
        assert r.returncode == 0, r.stderr
        docs = _episode_docs(tmp_path)
        assert len(docs) == 1
        assert docs[0]["dcterms:description"] == prompt
        assert docs[0]["memory:agentResponse"] == response
        assert len(docs[0]["dcterms:abstract"]) <= 300

    def test_tools_used_keeps_only_command_names(self, tmp_path):
        """A host may report a shell call's name as its full command line;
        the Episode's tools_used keeps the command only (deduped, ordered)."""
        p = _run(_payload(tools_used=[
            "curl -H 'Authorization: Bearer s3cr3t' https://x",
            "GraphSearch", "curl https://y",
            "PGPASSWORD=hunter2 psql -h db"]), tmp_path)
        assert p.returncode == 0, p.stderr
        doc = _episode_docs(tmp_path)[0]
        assert doc["memory:tools_used"] == ["curl", "GraphSearch", "psql"]
        assert "s3cr3t" not in json.dumps(doc)
        assert "hunter2" not in json.dumps(doc)

    def test_dropped_and_merged_tool_events_flag_the_episode(self, tmp_path):
        """Calls past the CLI's 64 cap plus the host's own losses are counted
        on the Episode instead of vanishing (graph-only ToolActions aside)."""
        events = [{"tool": f"t{i}", "output": {}} for i in range(70)]
        p = _run(_payload(tool_events=events, tool_events_dropped=4,
                          tool_events_merged=2), tmp_path)
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        assert out["tool_events_dropped"] == 10 and out["tool_events_merged"] == 2
        doc = _episode_docs(tmp_path)[0]
        assert doc["memory:tool_events_dropped"] == 10
        assert doc["memory:tool_events_merged"] == 2

    def test_no_loss_adds_no_flags(self, tmp_path):
        p = _run(_payload(), tmp_path)
        doc = _episode_docs(tmp_path)[0]
        assert "memory:tool_events_dropped" not in doc
        assert "tool_events_dropped" not in json.loads(p.stdout)

    def test_tool_events_in_local_mode_are_reported_as_skipped(self, tmp_path):
        """ToolActions are graph-only; local mode used to drop them silently."""
        p = _run(_payload(tool_events=[{"tool": "t", "output": {}}]), tmp_path)
        assert p.returncode == 0, p.stderr
        assert json.loads(p.stdout)["tool_actions_skipped"] == "local storage mode"
        assert "not written as ToolActions" in p.stderr

    def test_no_tool_events_reports_nothing_skipped(self, tmp_path):
        p = _run(_payload(), tmp_path)
        assert "tool_actions_skipped" not in json.loads(p.stdout)

    def test_session_key_is_deterministic(self, tmp_path):
        p1 = _run(_payload(prompt="turn one q"), tmp_path)
        p2 = _run(_payload(prompt="turn two q"), tmp_path)
        assert p1.returncode == 0 and p2.returncode == 0
        sid1 = json.loads(p1.stdout)["session_id"]
        sid2 = json.loads(p2.stdout)["session_id"]
        assert sid1 == sid2  # same session_key → same session

        other = _run(_payload(session_key="kiroom/room-abc/15"), tmp_path)
        sid3 = json.loads(other.stdout)["session_id"]
        assert sid3 != sid1  # different thread → different session

    def test_explicit_session_id_wins(self, tmp_path):
        p = _run(_payload(session_id="session/s-feedf00d"), tmp_path)
        assert p.returncode == 0, p.stderr
        assert json.loads(p.stdout)["session_id"] == "session/s-feedf00d"


class TestConcurrency:
    def test_parallel_invocations_never_swap_halves(self, tmp_path):
        """The race that motivated this CLI: same cwd, same agent, N
        concurrent turns. Every episode must pair its own prompt/response."""
        n = 8
        payloads = [
            _payload(prompt=f"question-{i}",
                     assistant_response=f"answer-{i}",
                     session_key=f"kiroom/room-abc/{i}")
            for i in range(n)
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
            procs = list(ex.map(lambda p: _run(p, tmp_path), payloads))
        assert all(p.returncode == 0 for p in procs), \
            [p.stderr for p in procs if p.returncode != 0]

        docs = _episode_docs(tmp_path)
        assert len(docs) == n
        for doc in docs:
            i = doc["dcterms:description"].split("-")[1]
            assert doc["memory:agentResponse"] == f"answer-{i}", \
                f"episode paired {doc['dcterms:description']} with {doc['memory:agentResponse']}"


class TestRedaction:
    def test_secrets_never_reach_local_store(self, tmp_path):
        p = _run(_payload(
            prompt="Use key AKIA123456EXAMPLE000 please",
            assistant_response="Done, also token ghp_abcd1234 configured"),
            tmp_path)
        assert p.returncode == 0, p.stderr
        raw = ""
        for f in (tmp_path / "episodes").rglob("*.jsonl"):
            raw += f.read_text()
        for f in (tmp_path / "episodes").rglob("*.jsonl.gz"):
            with gzip.open(f, "rt") as fh:
                raw += fh.read()
        assert raw, "no episode file found (checked .jsonl and .jsonl.gz)"
        assert "AKIA123456EXAMPLE000" not in raw
        assert "ghp_abcd1234" not in raw
        assert "[REDACTED]" in raw

    def test_stateless_ghs_never_reaches_local_store(self, tmp_path):
        from _gh_tokens import leaked_windows, stateless_ghs
        tok = stateless_ghs()
        p = _run(_payload(assistant_response=f"clone failed with {tok}. retrying"), tmp_path)
        assert p.returncode == 0, p.stderr
        raw = ""
        for f in (tmp_path / "episodes").rglob("*.jsonl"):
            raw += f.read_text()
        for f in (tmp_path / "episodes").rglob("*.jsonl.gz"):
            with gzip.open(f, "rt") as fh:
                raw += fh.read()
        assert raw, "no episode file found (checked .jsonl and .jsonl.gz)"
        assert leaked_windows(tok, raw) == []
        assert "[REDACTED]. retrying" in raw


class TestPromptlessTurn:
    """A host that owns the turn lifecycle produces turns with no user prompt
    (auto-continue, tool loop, retry after a cancel). The assistant response is
    still worth remembering, and rejecting it would force the host to invent a
    placeholder prompt, writing a fabricated human utterance into the graph."""

    def test_empty_prompt_is_captured(self, tmp_path):
        p = _run(_payload(prompt=""), tmp_path)
        assert p.returncode == 0, p.stderr
        docs = _episode_docs(tmp_path)
        assert len(docs) == 1
        assert docs[0]["dcterms:description"] == ""
        assert docs[0]["memory:agentResponse"]
        # The abstract is the retrieval surface: a promptless episode written
        # with an empty one is stored with nothing to find it by.
        assert docs[0]["dcterms:abstract"]

    def test_promptless_abstract_falls_back_to_the_response(self, tmp_path):
        """The assistant response is the only half with content, so it is what
        the abstract must be derived from when there is no prompt."""
        p = _run(_payload(prompt="", assistant_response="Rotate tokens hourly."),
                 tmp_path)
        assert p.returncode == 0, p.stderr
        docs = _episode_docs(tmp_path)
        assert docs[0]["dcterms:abstract"] == "Rotate tokens hourly."

    def test_abstract_still_derives_from_the_prompt_when_one_is_present(self, tmp_path):
        """The fallback must not change the prompt-present behaviour."""
        p = _run(_payload(prompt="How should auth tokens be managed?",
                          assistant_response="Use short-lived tokens."), tmp_path)
        assert p.returncode == 0, p.stderr
        docs = _episode_docs(tmp_path)
        assert docs[0]["dcterms:abstract"] == "How should auth tokens be managed?"

    def test_absent_prompt_key_still_rejected(self, tmp_path):
        payload = _payload()
        del payload["prompt"]
        p = _run(payload, tmp_path)
        assert p.returncode == 2
        assert "prompt" in p.stderr

    def test_whitespace_only_prompt_is_captured(self, tmp_path):
        p = _run(_payload(prompt="   \n"), tmp_path)
        assert p.returncode == 0, p.stderr
        assert len(_episode_docs(tmp_path)) == 1

    def test_whitespace_only_prompt_is_normalized_to_empty(self, tmp_path):
        """A host truncation bug yielding "  " must not be storable as a
        distinct, non-empty description: it is a promptless turn, and storing
        the whitespace verbatim makes the two indistinguishable while counting
        as a healthy capture."""
        p = _run(_payload(prompt="   \n"), tmp_path)
        assert p.returncode == 0, p.stderr
        docs = _episode_docs(tmp_path)
        assert docs[0]["dcterms:description"] == ""
        # ... and it inherits the promptless abstract fallback, not whitespace.
        assert docs[0]["dcterms:abstract"].strip()

    def test_empty_prompt_with_empty_response_still_rejected(self, tmp_path):
        # Neither half present is nothing to remember.
        p = _run(_payload(prompt="", assistant_response=""), tmp_path)
        assert p.returncode == 2
        assert "assistant_response" in p.stderr
        assert _episode_docs(tmp_path) == []


class TestValidation:
    def test_non_string_prompt_exit_2(self, tmp_path):
        # A truthy non-string must still exit 2, not raise an AttributeError
        # (which Python reports as exit 1, the code reserved for capture
        # failures the host retries differently).
        p = _run(_payload(prompt=["a", "b"]), tmp_path)
        assert p.returncode == 2
        assert "prompt" in p.stderr

    def test_missing_response_exit_2(self, tmp_path):
        p = _run(_payload(assistant_response="  "), tmp_path)
        assert p.returncode == 2
        assert "assistant_response" in p.stderr

    def test_bad_json_exit_2(self, tmp_path):
        p = _run(None, tmp_path, raw_stdin="{not json")
        assert p.returncode == 2
        assert "invalid JSON" in p.stderr

    def test_bad_cwd_exit_2(self, tmp_path):
        p = _run(_payload(cwd="/nonexistent/dir/xyz"), tmp_path)
        assert p.returncode == 2
        assert "cwd" in p.stderr

    def test_tools_used_not_list_exit_2(self, tmp_path):
        p = _run(_payload(tools_used="GraphSearch"), tmp_path)
        assert p.returncode == 2
        assert "tools_used" in p.stderr

    def test_nothing_written_on_validation_failure(self, tmp_path):
        # The exit code assertion is what makes this test about validation:
        # without it, an accepted empty assistant_response whose local write
        # merely failed for an unrelated reason would pass here.
        p = _run(_payload(assistant_response=""), tmp_path)
        assert p.returncode == 2
        assert "assistant_response" in p.stderr
        assert _episode_docs(tmp_path) == []


class TestScopeBinding:
    def test_payload_binding_lands_on_local_doc(self, tmp_path):
        p = _run(_payload(binding="scope/S-room4242"), tmp_path)
        assert p.returncode == 0, p.stderr
        docs = _episode_docs(tmp_path)
        assert docs[0]["memory:scope_id"] == "scope/S-room4242"

    def test_env_binding_used_when_payload_lacks_it(self, tmp_path):
        p = _run(_payload(), tmp_path,
                 extra_env={"NEPTUNE_MEMORY_SCOPE_ID": "scope/S-envbound"})
        assert p.returncode == 0, p.stderr
        docs = _episode_docs(tmp_path)
        assert docs[0]["memory:scope_id"] == "scope/S-envbound"

    def test_no_binding_no_scope_field(self, tmp_path):
        p = _run(_payload(), tmp_path)
        assert p.returncode == 0, p.stderr
        docs = _episode_docs(tmp_path)
        assert "memory:scope_id" not in docs[0]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


class TestTruncationMarker:
    """The local JSONL is the documented disaster-recovery source of truth, so
    a head-truncated payload must be marked there too — not only in the graph
    doc. In local-only mode (this harness) the JSONL is the ONLY copy."""

    def test_truncated_true_is_mirrored_into_the_local_doc(self, tmp_path):
        p = _run(_payload(truncated=True), tmp_path)
        assert p.returncode == 0, p.stderr
        docs = _episode_docs(tmp_path)
        assert len(docs) == 1
        assert docs[0].get("memory:truncated") is True

    def test_absent_when_not_truncated(self, tmp_path):
        p = _run(_payload(truncated=False), tmp_path)
        assert p.returncode == 0, p.stderr
        assert "memory:truncated" not in _episode_docs(tmp_path)[0]

    def test_absent_when_field_omitted(self, tmp_path):
        payload = _payload()
        payload.pop("truncated", None)
        p = _run(payload, tmp_path)
        assert p.returncode == 0, p.stderr
        assert "memory:truncated" not in _episode_docs(tmp_path)[0]


class TestDerivedSessionIdWidth:
    """48-bit digest. At the previous 8-hex/32-bit width the birthday bound
    gives ~39% collision at 65K keys (1 - e**-0.5), not the ~0.05% the
    docstring used to claim."""

    def _derive(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("capture_cli", str(CLI))
        spec = importlib.util.spec_from_loader("capture_cli", loader, origin=str(CLI))
        mod = importlib.util.module_from_spec(spec)
        mod.__file__ = str(CLI)
        loader.exec_module(mod)
        return mod._derive_session_id

    def test_id_is_12_hex_chars(self):
        sid = self._derive()("kiroom/room-abc/7")
        assert sid.startswith("session/s-")
        digest = sid[len("session/s-"):]
        assert len(digest) == 12, sid
        assert all(c in "0123456789abcdef" for c in digest), sid

    def test_still_deterministic(self):
        d = self._derive()
        assert d("kiroom/room-abc/7") == d("kiroom/room-abc/7")
        assert d("kiroom/room-abc/7") != d("kiroom/room-abc/8")

    def test_end_to_end_id_matches_the_derivation(self, tmp_path):
        p = _run(_payload(session_key="kiroom/room-abc/7"), tmp_path)
        assert p.returncode == 0, p.stderr
        assert json.loads(p.stdout)["session_id"] == self._derive()("kiroom/room-abc/7")


class TestExplicitBindingNeverFallsBackToStaleScope:
    """An explicit binding that fails to MATCH must leave the episode
    scope-less, as the warning says. The session→scope fallback exists for the
    hooks-era no-binding case; letting it run after a failed binding filed the
    episode under whatever scope that session was previously linked to. A
    rebound room hits this directly — the session id is deterministic per
    room/thread, so the old edge is still there.

    Runs in-process with the graph mocked: NEPTUNE_GRAPH_ID makes has_graph
    true (so scope resolution runs) while storage=local skips the graph write.
    """

    STALE = "scope/S-stale00"

    def _run(self, tmp_path, binding=None, scope_matches=False):
        import importlib.machinery, importlib.util, io
        from unittest.mock import patch
        loader = importlib.machinery.SourceFileLoader("capture_cli", str(CLI))
        spec = importlib.util.spec_from_loader("capture_cli", loader, origin=str(CLI))
        mod = importlib.util.module_from_spec(spec)
        mod.__file__ = str(CLI)
        loader.exec_module(mod)

        def fake_query(q, params=None):
            params = params or {}
            if "$scid" in q and "scid" in params:      # the binding MATCH
                return [{"scid": params["scid"]}] if scope_matches else []
            if "$sid" in q and "sid" in params:        # session -> scope edge
                return [{"scid": self.STALE}]
            return []

        payload = _payload()
        payload.pop("binding", None)
        if binding:
            payload["binding"] = binding

        out, err = io.StringIO(), io.StringIO()
        env = {
            "NEPTUNE_GRAPH_ID": "g-test",
            "NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
            "NEPTUNE_MEMORY_EPISODE_DIR": str(tmp_path / "episodes"),
        }
        with patch.dict(os.environ, env):
            with patch("sys.stdin", io.StringIO(json.dumps(payload))):
                with patch("neptune_memory.graph._query", side_effect=fake_query):
                    with patch("neptune_memory.graph._resolve_id",
                               side_effect=lambda s: s):
                        # _get_session_id and _episode_id reach the graph to
                        # resolve its endpoint; stub them so the test stays
                        # offline (only scope resolution is under test here).
                        with patch("neptune_memory.graph._get_session_id",
                                   return_value="session/s-abcdef123456"), \
                             patch("neptune_memory.graph._episode_id",
                                   return_value="episode/E-test0001"):
                            with patch("sys.stdout", out), patch("sys.stderr", err):
                                try:
                                    mod.main()
                                except SystemExit as e:
                                    assert e.code in (0, None), (e.code, err.getvalue())
        return _episode_docs(tmp_path), err.getvalue()

    def test_unmatched_binding_leaves_the_episode_scope_less(self, tmp_path):
        docs, stderr = self._run(tmp_path, binding="scope/S-missing", scope_matches=False)
        assert len(docs) == 1
        assert "memory:scope_id" not in docs[0], (
            f"episode was filed under {docs[0].get('memory:scope_id')!r} despite "
            "the binding failing to match")
        assert "does not match an existing scope" in stderr

    def test_positive_control_no_binding_still_uses_the_session_fallback(self, tmp_path):
        # Proves the harness actually reaches the fallback — without this the
        # assertion above could pass simply because the mock never fired.
        docs, _ = self._run(tmp_path, binding=None)
        assert docs[0].get("memory:scope_id") == self.STALE

    def test_matched_binding_wins(self, tmp_path):
        docs, _ = self._run(tmp_path, binding="scope/S-real01", scope_matches=True)
        assert docs[0].get("memory:scope_id") == "scope/S-real01"


# ── Episode chain (precededBy + Session chainHead) ───────────────────────────

class _FakeChainGraph:
    """In-memory Session chainHead + precededBy, honouring the CAS guards.

    `race` moves the head to a foreign episode right after the next head read,
    the way a concurrent capture on the same session would.
    """

    def __init__(self, head=None):
        self.head = head
        self.preceded = []        # (curr, prev)
        self.race = None

    def read(self, q, params=None):
        out = [{"hid": self.head}] if self.head else []
        if self.race:
            self.head, self.race = self.race, None
        return out

    def write(self, q, params=None, retry_on_conflict=False):
        p = params or {}
        if "DELETE old" in q:                      # head -> new, link to prev
            if self.head != p["prev"]:
                return [{"n": 0}]
            self.head = p["eid"]
            if (p["eid"], p["prev"]) not in self.preceded:
                self.preceded.append((p["eid"], p["prev"]))
            return [{"n": 1}]
        if "WHERE NOT" in q:                       # first episode of the session
            if self.head is not None:
                return [{"n": 0}]
            self.head = p["eid"]
            return [{"n": 1}]
        raise AssertionError(f"unexpected write: {q}")


def _with_fake(fake, fn):
    from unittest.mock import patch
    with patch("neptune_memory.graph._query_read", side_effect=fake.read), \
         patch("neptune_memory.graph._query_write", side_effect=fake.write):
        return fn()


class TestChainAppendEpisode:
    S = "https://g/session/s-1"

    def test_first_episode_becomes_the_head(self):
        from neptune_memory.graph import chain_append_episode
        g = _FakeChainGraph()
        assert _with_fake(g, lambda: chain_append_episode(self.S, "E1")) is None
        assert g.head == "E1" and g.preceded == []

    def test_next_episode_links_to_the_previous_head(self):
        from neptune_memory.graph import chain_append_episode
        g = _FakeChainGraph()
        _with_fake(g, lambda: chain_append_episode(self.S, "E1"))
        assert _with_fake(g, lambda: chain_append_episode(self.S, "E2")) == "E1"
        _with_fake(g, lambda: chain_append_episode(self.S, "E3"))
        assert g.head == "E3"
        assert g.preceded == [("E2", "E1"), ("E3", "E2")]

    def test_reappending_the_head_is_a_no_op(self):
        from neptune_memory.graph import chain_append_episode
        g = _FakeChainGraph(head="E1")
        assert _with_fake(g, lambda: chain_append_episode(self.S, "E1")) is None
        assert g.head == "E1" and g.preceded == []

    def test_lost_race_rereads_and_links_to_the_new_head(self):
        # Another capture appends EX between our read and our write: the CAS
        # must refuse the stale swap and chain onto EX instead of forking.
        from neptune_memory.graph import chain_append_episode
        g = _FakeChainGraph(head="E1")
        g.race = "EX"
        assert _with_fake(g, lambda: chain_append_episode(self.S, "E2")) == "EX"
        assert g.head == "E2" and g.preceded == [("E2", "EX")]

    def test_gives_up_with_graph_error(self):
        from neptune_memory.graph import GraphError, chain_append_episode

        class Always(_FakeChainGraph):
            def write(self, q, params=None, retry_on_conflict=False):
                return [{"n": 0}]

        with pytest.raises(GraphError):
            _with_fake(Always(), lambda: chain_append_episode(self.S, "E1", attempts=2))


class TestCaptureChainsEpisodes:
    """Graph-mode main(): each captured Episode is appended to its Session."""

    def _capture(self, tmp_path, eid, chain=None):
        import importlib.machinery, importlib.util, io
        from unittest.mock import patch
        loader = importlib.machinery.SourceFileLoader("capture_cli", str(CLI))
        spec = importlib.util.spec_from_loader("capture_cli", loader, origin=str(CLI))
        mod = importlib.util.module_from_spec(spec)
        mod.__file__ = str(CLI)
        loader.exec_module(mod)

        calls = []

        def fake_chain(sid, e):
            calls.append((sid, e))
            if chain:
                chain()

        payload = _payload()
        payload.pop("binding", None)
        out, err = io.StringIO(), io.StringIO()
        env = {"NEPTUNE_GRAPH_ID": "g-test",
               "NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
               "NEPTUNE_MEMORY_EPISODE_DIR": str(tmp_path / "episodes")}
        with patch.dict(os.environ, env), \
             patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("neptune_memory.graph._query", return_value=[]), \
             patch("neptune_memory.graph._resolve_id",
                   side_effect=lambda s: s if s.startswith("https://") else "https://g/" + s), \
             patch("neptune_memory.graph._get_session_id",
                   return_value="session/s-abcdef123456"), \
             patch("neptune_memory.graph._episode_id", return_value=eid), \
             patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, *a: (t, None)), \
             patch("neptune_memory.graph._generate_abstract", side_effect=lambda t: t[:50]), \
             patch("neptune_memory.graph._store_jsonld", return_value={"id": eid}), \
             patch("neptune_memory.graph.chain_append_episode", side_effect=fake_chain), \
             patch("sys.stdout", out), patch("sys.stderr", err):
            try:
                mod.main()
            except SystemExit as e:
                assert e.code in (0, None), (e.code, err.getvalue())
        return calls, json.loads(out.getvalue().strip().splitlines()[-1]), err.getvalue()

    def test_episode_is_appended_with_full_iris(self, tmp_path):
        eid = "https://g/episode/E-chain001"
        calls, result, _ = self._capture(tmp_path, eid)
        assert calls == [("https://g/session/s-abcdef123456", eid)], calls
        assert "episode_chain_error" not in result

    def test_chain_failure_is_reported_not_fatal(self, tmp_path):
        def boom():
            raise RuntimeError("head kept moving")
        calls, result, err = self._capture(tmp_path, "https://g/episode/E-chain002",
                                           chain=boom)
        assert len(calls) == 1
        assert "head kept moving" in result["episode_chain_error"]
        assert result["episode_id"] == "https://g/episode/E-chain002"
        assert "episode chain not linked" in err
