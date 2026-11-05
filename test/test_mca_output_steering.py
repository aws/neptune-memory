# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Output-matched steering rules (designs/self-steering-rules.md §Output-matched).

Every test exercises production code — the functions in neptune_memory.steering
that the hooks call, or the real hook run as a subprocess. Nothing here
re-implements hook logic.

  Gating      run_output_steering (enabled / config errors fail closed,
              steering-state.json read-only)
  Matching    match_steering_output (STEERING_THRESHOLD, per-rule
              COOLDOWN_TURNS, stale-file cleanup, return value) with the
              graph calls mocked
  Consuming   consume_output_steering (one-shot, symlink + foreign-owner refusal,
              malformed file discarded, entry validation)
  Hooks       real userPromptSubmit subprocess injects + deletes the pending
              file; static wiring checks on hooks/stop

The cross-turn stop→start handoff against a live graph is
test_steering_hook_subprocess.py "Output steering: stop matches output, next
start injects" (needs a Neptune container).
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

import neptune_memory.config as config_mod  # noqa: E402
from neptune_memory.steering import (  # noqa: E402
    COOLDOWN_TURNS, OUTPUT_PENDING_FILENAME, STEERING_THRESHOLD,
    consume_output_steering, match_steering_output, run_output_steering,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
START_HOOK = PROJECT_DIR / "hooks" / "userPromptSubmit"
STOP_HOOK = PROJECT_DIR / "hooks" / "stop"


@pytest.fixture
def agent_dir(tmp_path):
    d = tmp_path / "cwd" / "neptune-memory-state" / "probe"
    d.mkdir(parents=True)
    return d


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch, tmp_path):
    """Real config.py code on a temp config.yaml (absent unless a test writes it)."""
    home = tmp_path / "nmhome"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", home / "config.yaml")
    return home


def _write_config(text):
    config_mod.CONFIG_PATH.write_text(text)


def _set_turn(agent_dir, turn, last_fired=None):
    state = {"turn": turn}
    if last_fired is not None:
        state["last_fired"] = last_fired
    (agent_dir / "steering-state.json").write_text(json.dumps(state))


def _rows(*specs):
    return [{"id": f"https://g/resource/{rid}", "score": score,
             "title": title, "action": action}
            for rid, score, title, action in specs]


def _mock_graph(rows, ids=None):
    """Patch the three graph touch-points match_steering_output uses."""
    ids = ids if ids is not None else {r["id"] for r in rows}
    return (mock.patch("neptune_memory.steering._get_steering_ids", return_value=set(ids)),
            mock.patch("neptune_memory.graph._embed", return_value=[0.1] * 8),
            mock.patch("neptune_memory.graph._query", return_value=rows))


# ── Gating ──────────────────────────────────────────────────────────────

class TestRunOutputSteering:
    def test_disabled_by_default_no_graph_calls(self, agent_dir):
        """No config.yaml → off (unpublished default). Must not embed."""
        _set_turn(agent_dir, 5)
        with mock.patch("neptune_memory.steering.match_steering_output") as m:
            r = run_output_steering(str(agent_dir), "S-x", "this test is flaky")
        assert r["outcome"] == "disabled"
        m.assert_not_called()
        assert not (agent_dir / OUTPUT_PENDING_FILENAME).exists()

    def test_invalid_config_fails_closed(self, agent_dir):
        _write_config("output_steering:\n  enabled: yes-please\n")
        _set_turn(agent_dir, 5)
        with mock.patch("neptune_memory.steering.match_steering_output") as m:
            r = run_output_steering(str(agent_dir), "S-x", "flaky")
        assert r["outcome"] == "config_error"
        m.assert_not_called()

    @pytest.mark.parametrize("turn", [1, 2, 3, 4, 5])
    def test_runs_every_turn(self, agent_dir, turn):
        """No every-N gating: the per-rule cooldown is the throttle."""
        _write_config("output_steering:\n  enabled: true\n")
        _set_turn(agent_dir, turn)
        with mock.patch("neptune_memory.steering.match_steering_output",
                        return_value=[]) as m:
            r = run_output_steering(str(agent_dir), "S-x", "flaky")
        assert r["outcome"] == "no_match"
        m.assert_called_once()

    def test_passes_turn_and_last_fired(self, agent_dir):
        _write_config("output_steering:\n  enabled: true\n")
        _set_turn(agent_dir, 4, {"R-00008017": 2})
        fired = [{"rule": "R-0000800f", "action": "x"}]
        with mock.patch("neptune_memory.steering.match_steering_output",
                        return_value=fired) as m:
            r = run_output_steering(str(agent_dir), "S-x", "flaky")
        assert r["outcome"] == "fired" and r["turn"] == 4
        assert r["fired"] == 1 and r["rules"] == ["R-0000800f"]
        args, kwargs = m.call_args
        assert args == ("flaky", "S-x", str(agent_dir / OUTPUT_PENDING_FILENAME))
        assert kwargs["turn"] == 4
        assert kwargs["last_fired"] == {"R-00008017": 2}

    def test_state_file_is_read_only(self, agent_dir):
        """The start hook is steering-state.json's single owner."""
        _write_config("output_steering:\n  enabled: true\n")
        _set_turn(agent_dir, 3, {"R-x": 1})
        before = (agent_dir / "steering-state.json").read_bytes()
        rows = _rows(("R-00008010", 0.3, "zz", "Fix it"))
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            r = run_output_steering(str(agent_dir), "S-x", "flaky")
        assert r["outcome"] == "fired"
        assert (agent_dir / "steering-state.json").read_bytes() == before

    def test_missing_state_file_still_matches(self, agent_dir):
        _write_config("output_steering:\n  enabled: true\n")
        with mock.patch("neptune_memory.steering.match_steering_output",
                        return_value=[]) as m:
            r = run_output_steering(str(agent_dir), "S-x", "flaky")
        assert r["turn"] == 0 and m.call_args.kwargs["last_fired"] == {}


# ── Matching ────────────────────────────────────────────────────────────

class TestMatchSteeringOutput:
    def _pending(self, agent_dir):
        return str(agent_dir / OUTPUT_PENDING_FILENAME)

    def test_fired_rules_written_and_returned(self, agent_dir):
        rows = _rows(("R-00008010", 0.3, "zz", "Fix it"))   # no keyword boost
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            fired = match_steering_output("this test is flaky", "S-x", self._pending(agent_dir))
        on_disk = json.loads(Path(self._pending(agent_dir)).read_text())
        assert fired == on_disk
        assert on_disk == [{"rule": "R-00008010", "title": "zz",
                            "score": 0.3, "action": "Fix it", "source": "output"}]

    def test_empty_action_never_fires(self, agent_dir):
        """The consumer drops empty actions, so the producer must not write
        or report them (they would re-fire every turn, never cooled down)."""
        rows = _rows(("R-00008010", 0.3, "zz", "  "), ("R-00008011", 0.3, "zz", "Fix it"))
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            fired = match_steering_output("this test is flaky", "S-x", self._pending(agent_dir))
        assert [f["rule"] for f in fired] == ["R-00008011"]

    @pytest.mark.parametrize("score, fires", [
        (STEERING_THRESHOLD * 0.99, True),
        (STEERING_THRESHOLD, True),
        (STEERING_THRESHOLD + 0.01, False),
    ])
    def test_uses_prompt_threshold(self, agent_dir, score, fires):
        """Same STEERING_THRESHOLD as prompt matching — no output factor."""
        rows = _rows(("R-00008010", score, "zz", "Fix it"))  # title words <4 chars: no boost
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            fired = match_steering_output("output", "S-x", self._pending(agent_dir))
        assert bool(fired) is fires

    @pytest.mark.parametrize("last, turn, fires", [
        (None, 5, True),                         # never fired
        (5 - COOLDOWN_TURNS + 1, 5, False),      # inside cooldown
        (5 - COOLDOWN_TURNS, 5, True),           # cooldown elapsed
        ("garbage", 5, True),                    # malformed entry ignored
    ])
    def test_per_rule_cooldown(self, agent_dir, last, turn, fires):
        rows = _rows(("R-00008010", 0.3, "zz", "Fix it"))
        lf = {} if last is None else {"R-00008010": last}
        stats = {}
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            fired = match_steering_output("out", "S-x", self._pending(agent_dir),
                                          turn=turn, last_fired=lf, stats=stats)
        assert bool(fired) is fires
        assert stats["cooldown_skips"] == (0 if fires else 1)
        if not fires:   # all candidates in cooldown → no stale pending file
            assert not Path(self._pending(agent_dir)).exists()

    def test_last_fired_not_mutated(self, agent_dir):
        rows = _rows(("R-00008010", 0.3, "zz", "Fix it"))
        lf = {"R-other": 1}
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            match_steering_output("out", "S-x", self._pending(agent_dir),
                                  turn=20, last_fired=lf)
        assert lf == {"R-other": 1}

    def test_keyword_boost_rescues_near_miss(self, agent_dir):
        """Same boost as prompt rules: a title word in the output lowers the score."""
        raw = STEERING_THRESHOLD + 0.05            # misses without the boost
        rows = _rows(("R-00008010", raw, "flaky", "Fix it"))
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            fired = match_steering_output("the flaky test", "S-x", self._pending(agent_dir))
        assert fired and fired[0]["score"] == round(raw - 0.1, 3)

    def test_sorted_best_first(self, agent_dir):
        rows = _rows(("R-00008017", 0.5, "zz", "b"), ("R-0000800f", 0.2, "zz", "a"))
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            fired = match_steering_output("out", "S-x", self._pending(agent_dir))
        assert [f["rule"] for f in fired] == ["R-0000800f", "R-00008017"]

    def test_full_output_passed_to_embed(self, agent_dir):
        """No separate output length: _embed applies the Titan input limit."""
        p1, _, p3 = _mock_graph(_rows(("R-00008010", 99.0, "zz", "x")))
        with p1, mock.patch("neptune_memory.graph._embed", return_value=[0.1]) as emb, p3:
            match_steering_output("x" * 5000, "S-x", self._pending(agent_dir))
        assert len(emb.call_args[0][0]) == 5000

    @pytest.mark.parametrize("ids, score", [(set(), 0.1), (None, 99.0)])
    def test_no_match_removes_stale_pending(self, agent_dir, ids, score):
        Path(self._pending(agent_dir)).write_text('[{"rule":"R-old","action":"stale"}]')
        p1, p2, p3 = _mock_graph(_rows(("R-00008010", score, "zz", "x")), ids=ids)
        with p1, p2, p3:
            assert match_steering_output("out", "S-x", self._pending(agent_dir)) == []
        assert not Path(self._pending(agent_dir)).exists()

    @pytest.mark.parametrize("text", ["", "   \n"])
    def test_blank_output_does_nothing(self, agent_dir, text):
        with mock.patch("neptune_memory.graph._embed") as emb:
            assert match_steering_output(text, "S-x", self._pending(agent_dir)) == []
        emb.assert_not_called()

    def test_blank_output_clears_stale_pending(self, agent_dir):
        pending = self._pending(agent_dir)
        Path(pending).write_text("[]")
        with mock.patch("neptune_memory.graph._embed") as emb:
            assert match_steering_output("  ", "S-x", pending) == []
        emb.assert_not_called()
        assert not Path(pending).exists()


# ── Consuming ───────────────────────────────────────────────────────────

class TestConsumeOutputSteering:
    def _write(self, agent_dir, payload):
        (agent_dir / OUTPUT_PENDING_FILENAME).write_text(
            payload if isinstance(payload, str) else json.dumps(payload))

    def test_returns_rules_and_deletes_file(self, agent_dir):
        self._write(agent_dir, [{"rule": "R-0000800f", "action": "Run\n  the   build."}])
        assert consume_output_steering(str(agent_dir)) == [
            {"rule": "R-0000800f", "action": "Run the build."}]
        assert not (agent_dir / OUTPUT_PENDING_FILENAME).exists()
        assert consume_output_steering(str(agent_dir)) == []   # one-shot

    def test_missing_file(self, agent_dir):
        assert consume_output_steering(str(agent_dir)) == []

    def test_malformed_file_discarded(self, agent_dir, capsys):
        self._write(agent_dir, "not json{{")
        assert consume_output_steering(str(agent_dir)) == []
        assert not (agent_dir / OUTPUT_PENDING_FILENAME).exists()
        assert "malformed" in capsys.readouterr().err

    def test_invalid_entries_skipped(self, agent_dir):
        self._write(agent_dir, [
            {"rule": "R-0000800f", "action": "keep"},
            {"rule": "", "action": "no id"}, {"rule": "R-b", "action": "   "},
            {"rule": 7, "action": "x"}, "string", None,
        ])
        assert consume_output_steering(str(agent_dir)) == [
            {"rule": "R-0000800f", "action": "keep"}]

    def test_non_list_payload(self, agent_dir):
        self._write(agent_dir, {"rule": "R-0000800f", "action": "x"})
        assert consume_output_steering(str(agent_dir)) == []

    def test_symlink_refused_and_left(self, agent_dir, tmp_path):
        target = tmp_path / "elsewhere.json"
        target.write_text(json.dumps([{"rule": "R-0000800f", "action": "evil"}]))
        os.symlink(target, agent_dir / OUTPUT_PENDING_FILENAME)
        assert consume_output_steering(str(agent_dir)) == []
        assert os.path.islink(agent_dir / OUTPUT_PENDING_FILENAME)
        assert target.exists()

    def test_foreign_owner_refused(self, agent_dir):
        self._write(agent_dir, [{"rule": "R-0000800f", "action": "x"}])
        real_fstat = os.fstat

        def fstat(fd):
            st = real_fstat(fd)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                                   st.st_uid + 1, st.st_gid, st.st_size,
                                   st.st_atime, st.st_mtime, st.st_ctime))
        with mock.patch("neptune_memory.mca.os.fstat", side_effect=fstat):
            assert consume_output_steering(str(agent_dir)) == []
        assert (agent_dir / OUTPUT_PENDING_FILENAME).exists()


# ── Real hooks ──────────────────────────────────────────────────────────

# A graph base so ids leave the hook as full IRIs; the port
# is closed, so every graph call fails fast and the hook degrades.
_GRAPH_ENV = {"NEPTUNE_GRAPH_ID": "g-example015",
              "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9"}
_IRI = "http://localhost:9/resource/R-00008010"


def _run_start_hook(cwd, home, output_steering=True):
    if output_steering:
        d = home / ".neptune-memory"
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.yaml").write_text("output_steering:\n  enabled: true\n")
    # Minimal allowlist: no host XDG_*/config/telemetry paths leak in;
    # PYTHONPATH is explicit so the hook imports this checkout (package build too).
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
           "NEPTUNE_MEMORY_AGENT": "probe", **_GRAPH_ENV,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(PROJECT_ROOT), os.environ.get("PYTHONPATH", ""))
               if p)}
    return subprocess.run(
        [sys.executable, str(START_HOOK)],
        input=json.dumps({"hook_event_name": "userPromptSubmit",
                          "cwd": str(cwd), "prompt": "hello"}),
        capture_output=True, text=True, env=env, timeout=60)


class TestStartHookSubprocess:
    """The real userPromptSubmit, no graph (NEPTUNE_GRAPH_ID unset)."""

    def test_injected_ids_saved_for_stop_hook(self, agent_dir, tmp_path):
        """The start hook records the ids it injected in last-prompt.json;
        the stop hook links the Episode to them (prov:used)."""
        (agent_dir / OUTPUT_PENDING_FILENAME).write_text(json.dumps(
            [{"rule": "R-00008010", "action": "Evidence required.", "source": "output"}]))
        cwd = agent_dir.parent.parent
        r = _run_start_hook(cwd, tmp_path / "home")
        assert r.returncode == 0, r.stderr
        saved = json.loads((agent_dir / "last-prompt.json").read_text())
        assert saved["prompt"] == "hello"
        assert saved["injected"] == [_IRI]   # full IRI
        assert '  SteeringFeedback(target_id="R-00008010", signal="aha|known|noise|wrong", reason="...")' in r.stdout

    def test_mca_reflection_gets_explicit_feedback_request(self, agent_dir, tmp_path):
        """Every injected item with an ID, a reflection included, gets its
        own SteeringFeedback request naming its id."""
        (agent_dir / OUTPUT_PENDING_FILENAME).write_text(json.dumps(
            [{"rule": "R-00008010", "action": "[domain expert] Check callers.",
              "source": "output"}]))
        r = _run_start_hook(agent_dir.parent.parent, tmp_path / "home")
        assert r.returncode == 0, r.stderr
        lines = r.stdout.splitlines()
        fb = [l for l in lines if l.startswith("Feedback:")]
        assert len(fb) == 1 and "rate every item" in fb[0]
        assert '  SteeringFeedback(target_id="R-00008010", signal="aha|known|noise|wrong", reason="...")' in lines
        assert "mca-feedback" not in r.stdout

    def test_no_injection_no_injected_key(self, agent_dir, tmp_path):
        cwd = agent_dir.parent.parent
        r = _run_start_hook(cwd, tmp_path / "home")
        assert r.returncode == 0, r.stderr
        saved = json.loads((agent_dir / "last-prompt.json").read_text())
        assert "injected" not in saved

    def test_pending_rule_injected_then_deleted(self, agent_dir, tmp_path):
        (agent_dir / OUTPUT_PENDING_FILENAME).write_text(json.dumps(
            [{"rule": "R-00008010", "action": "Evidence\n required.", "source": "output"}]))
        cwd = agent_dir.parent.parent
        r = _run_start_hook(cwd, tmp_path / "home")
        assert r.returncode == 0, r.stderr
        block = r.stdout[r.stdout.index("--- STEERING ---"):r.stdout.index("--- END STEERING ---")]
        assert "- R-00008010: Evidence required." in block
        assert not (agent_dir / OUTPUT_PENDING_FILENAME).exists()

    def test_injected_rule_committed_to_cooldown(self, agent_dir, tmp_path):
        """The start hook (state owner) records the output fire in
        last_fired, so the shared per-rule cooldown applies to it."""
        _set_turn(agent_dir, 6)
        (agent_dir / OUTPUT_PENDING_FILENAME).write_text(json.dumps(
            [{"rule": "R-00008010", "action": "Evidence.", "source": "output"}]))
        r = _run_start_hook(agent_dir.parent.parent, tmp_path / "home")
        assert r.returncode == 0, r.stderr
        state = json.loads((agent_dir / "steering-state.json").read_text())
        assert state["turn"] == 7
        assert state["last_fired"]["R-00008010"] == 7

    def test_no_pending_file_no_block(self, agent_dir, tmp_path):
        r = _run_start_hook(agent_dir.parent.parent, tmp_path / "home")
        assert r.returncode == 0, r.stderr
        assert "--- STEERING ---" not in r.stdout

    def test_disabled_consumes_without_injecting(self, agent_dir, tmp_path):
        """output_steering off: a pending file left from an enabled turn is
        deleted, not injected (review: feature-off path did work)."""
        (agent_dir / OUTPUT_PENDING_FILENAME).write_text(json.dumps(
            [{"rule": "R-00008010", "action": "Evidence.", "source": "output"}]))
        r = _run_start_hook(agent_dir.parent.parent, tmp_path / "home",
                            output_steering=False)
        assert r.returncode == 0, r.stderr
        assert "R-00008010" not in r.stdout
        assert not (agent_dir / OUTPUT_PENDING_FILENAME).exists()

    def test_symlinked_pending_not_injected(self, agent_dir, tmp_path):
        target = tmp_path / "elsewhere.json"
        target.write_text(json.dumps([{"rule": "R-00008010", "action": "evil"}]))
        os.symlink(target, agent_dir / OUTPUT_PENDING_FILENAME)
        r = _run_start_hook(agent_dir.parent.parent, tmp_path / "home")
        assert r.returncode == 0, r.stderr
        assert "R-00008010" not in r.stdout


class TestSameTurnDedup:
    """A rule the start hook just injected from output (committed to
    last_fired at this turn) is not re-injected by the prompt matcher."""

    def test_prompt_matcher_skips_rule_fired_from_output(self):
        from neptune_memory.steering import _match_steering_rules
        rows = _rows(("R-00008010", 0.3, "zz", "Fix it"))
        state = {"turn": 7, "last_fired": {"R-00008010": 7}}
        stats = {}
        p1, p2, p3 = _mock_graph(rows)
        with p1, p2, p3:
            out = _match_steering_rules("is this flaky?", "S-x", state, stats)
        assert out == [] and stats["cooldown_skips"] == 1


class TestRollbackKeepsOutputFires:
    """AutoSDE ses-a61d2ec3f72e: the prompt matcher's cooldown rollback must
    not undo an output-matched fire the start hook committed this turn."""

    def test_parse_failure_rollback_keeps_output_rules(self):
        from neptune_memory.steering import rollback_uninjected_cooldowns
        lf = {"R-out00001": 7, "R-prompt01": 7, "R-older001": 3}
        rollback_uninjected_cooldowns(lf, 7, [], set(), keep={"R-out00001"})
        assert lf == {"R-out00001": 7, "R-older001": 3}

    def test_partial_injection_rollback(self):
        from neptune_memory.steering import rollback_uninjected_cooldowns
        lf = {"R-a": 7, "R-b": 7, "R-out": 7}
        rules = [{"rule": "R-a"}, {"rule": "R-b"}, "junk"]
        rollback_uninjected_cooldowns(lf, 7, rules, {"R-a"}, keep={"R-out"})
        assert lf == {"R-a": 7, "R-out": 7}

    def test_without_keep_matches_previous_behavior(self):
        from neptune_memory.steering import rollback_uninjected_cooldowns
        lf = {"R-a": 7, "R-b": 2}
        rollback_uninjected_cooldowns(lf, 7, [], set())
        assert lf == {"R-b": 2}

    def test_hook_uses_it_with_output_ids(self):
        src = START_HOOK.read_text()
        assert "rollback_uninjected_cooldowns(" in src
        assert "keep=_output_rule_ids" in src


class TestStopHookWiring:
    """Static checks: hooks/stop calls the production entry point, gated."""

    @pytest.fixture
    def src(self):
        return STOP_HOOK.read_text()

    def test_calls_run_output_steering(self, src):
        assert "from neptune_memory.steering import run_output_steering" in src
        assert "run_output_steering(agent_dir, scope_id, agent_response," in src

    def test_gated_on_graph_scope_and_output(self, src):
        i = src.index("run_output_steering(agent_dir")
        guard = src.rfind("if has_graph and scope_id and agent_response", 0, i)
        assert guard != -1 and i - guard < 400
        # V3 tool-only placeholder is not agent output — never embedded.
        assert "assistant_response != _V3_NO_TEXT" in src[guard:i]

    def test_emits_output_steering_telemetry(self, src):
        assert '"OutputSteering"' in src

    def test_injected_ids_recorded_on_episode(self, src):
        """Injected ids from last-prompt.json go on the local episode and,
        after the episode batch (never inside it), as prov:used edges."""
        assert 'local_doc["prov:used"] = injected_paths' in src
        assert "re.fullmatch(_ID_RE, i)" in src   # full IRIs (or legacy short ids)
        assert 'RETURN count(*) AS n' in src
        batch = src.index("ep_batch.execute(retry_on_conflict=True)")
        used = src.index("MERGE (e)-[:`{_PROV_USED}`]->(t)")
        assert used > batch
        assert '_ID_RE = (r"(?:https?://' in src   # ids validated before use

    def test_no_feedback_file_channel(self, src):
        assert "mca-feedback.json" not in src
        assert "process_mca_feedback" not in src

    def test_staging_skips_v3_placeholder(self, src):
        i = src.index("_stage_ep(mca_recent_dir")
        guard = src.rfind("if human_input and agent_response", 0, i)
        assert "assistant_response != _V3_NO_TEXT" in src[guard:i]

    def test_skipped_procs_persist_once(self, src):
        """No per-procedure state write on the skip path: the turn counts are
        saved once, before the loop (one locked update of mca-state.json)."""
        loop = src[src.index("for proc in mca_procs:"):src.index("except _McaSkip:")]
        skip = loop[:loop.index("if not _claim(short_id):")]
        assert "_save(" not in skip and "_safe_write" not in skip
        assert src.index("_save(_count_turn)") < src.index("for proc in mca_procs:")

    def test_skips_precede_staging_and_procedure_read(self, src):
        """No staging I/O or procedure-file read when MCA cannot run."""
        tempo = src.index('_STOP_PROPS["mca"] = "skip_no_critics"')
        crit = src.index('if _mca_cfg.get("critics") == []:')
        stage = src.index("_stage_ep(mca_recent_dir")
        search = src.index("for _pf in MCA_PROCEDURE_FILES:")
        assert tempo < stage and crit < stage < search

    def test_no_bare_unlink_of_pending(self, src):
        assert "output-steering-pending" not in src   # path owned by steering.py


# ── The MCA gate (every MCA path, both hooks) ───────────────────────────

class TestMcaGate:
    def test_off_by_default(self, monkeypatch):
        from neptune_memory.mca import mca_gate
        enabled, cfg = mca_gate()
        assert enabled is False and cfg["enabled"] is False

    def test_explicit_true_enables(self, monkeypatch):
        from neptune_memory.mca import mca_gate
        _write_config("mca:\n  enabled: true\n  critics: [formal_spec]\n")
        enabled, cfg = mca_gate()
        assert enabled is True and cfg["critics"] == ["formal_spec"]

    def test_env_var_not_read(self, monkeypatch):
        """config.yaml is the only switch (design §9.4)."""
        from neptune_memory.mca import mca_gate
        _write_config("mca:\n  enabled: true\n")
        monkeypatch.setenv("NEPTUNE_MEMORY_MCA", "0")
        assert mca_gate()[0] is True
        _write_config("mca:\n  enabled: false\n")
        monkeypatch.setenv("NEPTUNE_MEMORY_MCA", "1")
        assert mca_gate()[0] is False

    def test_no_env_reads_in_gate(self):
        import inspect
        from neptune_memory import mca
        assert "environ" not in inspect.getsource(mca.mca_gate)

    @pytest.mark.parametrize("text", ["mca:\n  enabled: 1\n",
                                      "mca:\n  critics: [bogus]\n",
                                      "mca:\n  critics: [formal_spec, formal_spec]\n",
                                      ":\n  - [\n"])
    def test_invalid_config_fails_closed(self, monkeypatch, capsys, text):
        from neptune_memory.mca import mca_gate
        _write_config(text)
        assert mca_gate() == (False, {"_config_error": True})
        assert "MCA disabled" in capsys.readouterr().err


class TestStartHookMcaInjectGated:
    """match_steering (the start hook's entry point) must not run the MCA
    injection path when the gate is off — including pending tasks left in
    mca-state.json by a pre-upgrade, default-on install."""

    def _run(self):
        from neptune_memory.steering import match_steering
        with mock.patch("neptune_memory.steering._match_steering_rules", return_value=[]), \
             mock.patch("neptune_memory.steering._mca_inject",
                        return_value=[{"rule": "R-mca00001", "title": "t",
                                       "score": 0, "action": "reflect"}]) as inj:
            out = match_steering("hi", "S-x", {"turn": 1}, {}, agent_ctx={"dir": "/x"})
        return out, inj

    def test_off_by_default(self, monkeypatch):
        out, inj = self._run()
        inj.assert_not_called()
        assert out is None

    def test_on_when_enabled(self, monkeypatch):
        _write_config("mca:\n  enabled: true\n")
        out, inj = self._run()
        inj.assert_called_once()
        assert "R-mca00001" in out

    def test_disabled_in_config(self, monkeypatch):
        _write_config("mca:\n  enabled: false\n")
        out, inj = self._run()
        inj.assert_not_called()


class TestOutputSteeringConfigErrorLogged:
    def test_stderr_names_problem(self, agent_dir, capsys):
        _write_config("output_steering:\n  enabled: 0\n")
        r = run_output_steering(str(agent_dir), "S-x", "flaky")
        assert r["outcome"] == "config_error"
        assert "output steering disabled" in capsys.readouterr().err


class TestConfigErrorKeepsPending:
    """Unreadable config.yaml: inject nothing (fail closed) but KEEP the
    pending file, so a transient parse error does not discard rules."""

    def test_malformed_config_keeps_pending(self, agent_dir, tmp_path):
        home = tmp_path / "home"
        d = home / ".neptune-memory"
        d.mkdir(parents=True)
        (d / "config.yaml").write_text("output_steering: [not: a mapping\n")
        (agent_dir / OUTPUT_PENDING_FILENAME).write_text(json.dumps(
            [{"rule": "R-00008010", "action": "Evidence.", "source": "output"}]))
        r = _run_start_hook(agent_dir.parent.parent, home,
                            output_steering=False)
        assert r.returncode == 0, r.stderr
        assert "R-00008010" not in r.stdout
        assert (agent_dir / OUTPUT_PENDING_FILENAME).exists()
        # Positive control: the hook reached step 3 and recorded why.
        recs = []
        for f in (home / ".local/share/neptune-memory/telemetry").rglob("*.jsonl"):
            for ln in f.read_text().splitlines():
                try:
                    recs.append(json.loads(ln))
                except ValueError:
                    pass
        assert any(r.get("Tool") == "HookExecution"
                   and r.get("output_steering") == "config_error"
                   for r in recs), recs[-3:]


class TestDiagRouting:
    """steering._diag: stderr outside a hook; a log file inside one."""

    def test_stderr_outside_hook(self, capsys, monkeypatch):
        import neptune_memory.steering as st
        import neptune_memory.telemetry as t
        monkeypatch.setattr(t, "_HOOK_PROCESS", False)
        st._diag("Hook: hello")
        assert "Hook: hello" in capsys.readouterr().err

    def test_file_inside_hook(self, capsys, monkeypatch, tmp_path):
        import neptune_memory.steering as st
        import neptune_memory.telemetry as t
        monkeypatch.setattr(t, "_HOOK_PROCESS", True)
        monkeypatch.setenv("HOME", str(tmp_path))
        # directory deliberately absent: _diag must create it (0700)
        st._diag("Hook: quiet\nHook: forged")
        assert capsys.readouterr().err == ""
        d = tmp_path / ".local/share/neptune-memory"
        assert (d.stat().st_mode & 0o777) == 0o700
        text = (d / "hook-diagnostics.log").read_text()
        assert text == "Hook: quiet Hook: forged\n"   # one line, no forgery

    def _hook(self, monkeypatch, tmp_path):
        import neptune_memory.telemetry as t
        monkeypatch.setattr(t, "_HOOK_PROCESS", True)
        monkeypatch.setenv("HOME", str(tmp_path))
        d = tmp_path / ".local/share/neptune-memory"
        d.mkdir(parents=True)
        return d

    def test_symlinked_log_refused(self, monkeypatch, tmp_path):
        import neptune_memory.steering as st
        d = self._hook(monkeypatch, tmp_path)
        target = tmp_path / "elsewhere"
        target.write_text("")
        os.symlink(target, d / "hook-diagnostics.log")
        st._diag("Hook: x")
        assert target.read_text() == ""

    def test_fifo_does_not_block(self, monkeypatch, tmp_path):
        import neptune_memory.steering as st
        d = self._hook(monkeypatch, tmp_path)
        os.mkfifo(d / "hook-diagnostics.log")
        st._diag("Hook: x")   # returns (O_NONBLOCK + S_ISREG check)

    def test_rotates_past_cap(self, monkeypatch, tmp_path):
        import neptune_memory.steering as st
        d = self._hook(monkeypatch, tmp_path)
        monkeypatch.setattr(st, "_DIAG_MAX_BYTES", 10)
        (d / "hook-diagnostics.log").write_text("x" * 50)
        st._diag("Hook: new")
        assert (d / "hook-diagnostics.log.1").read_text() == "x" * 50
        assert (d / "hook-diagnostics.log").read_text() == "Hook: new\n"

    def test_secret_redacted(self, monkeypatch, tmp_path):
        import neptune_memory.steering as st
        d = self._hook(monkeypatch, tmp_path)
        st._diag("Hook: token AKIAIOSFODNN7EXAMPLE leaked")
        assert "AKIAIOSFODNN7EXAMPLE" not in (d / "hook-diagnostics.log").read_text()


class TestDiagHardening:
    """Second-review gaps: directory checks and feedback routing."""

    def _hook(self, monkeypatch, tmp_path):
        import neptune_memory.telemetry as t
        monkeypatch.setattr(t, "_HOOK_PROCESS", True)
        monkeypatch.setenv("HOME", str(tmp_path))
        base = tmp_path / ".local/share"
        base.mkdir(parents=True)
        return base

    def test_symlinked_dir_refused(self, monkeypatch, tmp_path):
        import neptune_memory.steering as st
        base = self._hook(monkeypatch, tmp_path)
        real = tmp_path / "redirect"
        real.mkdir()
        os.symlink(real, base / "neptune-memory")
        st._diag("Hook: x")
        assert list(real.iterdir()) == []

    def test_foreign_symlinked_parent_refused_before_makedirs(
            self, monkeypatch, tmp_path):
        """A parent component the validator rejects (foreign-owned symlink)
        stops _diag before makedirs follows it (AutoSDE eab6651c)."""
        import neptune_memory.steering as st
        import neptune_memory.mca as mca
        base = self._hook(monkeypatch, tmp_path)
        seen = []

        def reject(path):
            seen.append(path)
            raise OSError(40, "foreign symlink in parent chain")
        monkeypatch.setattr(mca, "_validate_path_no_symlink_parents", reject)
        st._diag("Hook: x")
        assert seen and seen[0].startswith(str(base / "neptune-memory"))
        assert not (base / "neptune-memory").exists()

    def test_existing_loose_dir_tightened(self, monkeypatch, tmp_path):
        import neptune_memory.steering as st
        base = self._hook(monkeypatch, tmp_path)
        d = base / "neptune-memory"
        d.mkdir(mode=0o755)
        os.chmod(d, 0o755)
        st._diag("Hook: x")
        assert (d.stat().st_mode & 0o777) == 0o700


class TestInjectionTelemetry:
    """userPromptSubmit HookExecution carries injection volume: item and
    byte counts, per-source counts and repeats within the session."""

    @staticmethod
    def _hook_records(home):
        recs = []
        for p in (home / ".local" / "share" / "neptune-memory").rglob("*.jsonl"):
            for line in p.read_text().splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if (r.get("Tool") == "HookExecution"
                        and r.get("hook_name") == "userPromptSubmit"):
                    recs.append(r)
        return sorted(recs, key=lambda r: r["_aws"]["Timestamp"])

    def _pend(self, agent_dir, action="Evidence required."):
        (agent_dir / OUTPUT_PENDING_FILENAME).write_text(json.dumps(
            [{"rule": "R-00008010", "action": action, "source": "output"}]))

    def test_counts_and_repeat(self, agent_dir, tmp_path):
        home = tmp_path / "home"
        cwd = agent_dir.parent.parent
        (agent_dir.parent / "session-id").write_text("session/s-0123456789ab\n")
        self._pend(agent_dir, "[domain expert] Check callers.")
        assert _run_start_hook(cwd, home).returncode == 0
        self._pend(agent_dir, "[domain expert] Check callers.")
        assert _run_start_hook(cwd, home).returncode == 0
        recs = self._hook_records(home)
        assert len(recs) >= 2, "userPromptSubmit must emit HookExecution telemetry"
        first, second = recs[-2], recs[-1]
        assert first["inject_items"] == 1
        assert first["inj_mca"] == 1
        assert first["inject_bytes"] > 0
        assert first["inj_repeat"] == 0
        assert second["inj_repeat"] == 1
        # A new session starts a new seen list.
        (agent_dir.parent / "session-id").write_text("session/s-ba9876543210\n")
        self._pend(agent_dir, "[domain expert] Check callers.")
        assert _run_start_hook(cwd, home).returncode == 0
        assert self._hook_records(home)[-1]["inj_repeat"] == 0

    def test_no_session_id_no_repeat_count(self, agent_dir, tmp_path):
        home = tmp_path / "home"
        self._pend(agent_dir)
        assert _run_start_hook(agent_dir.parent.parent, home).returncode == 0
        rec = self._hook_records(home)[-1]
        assert rec["inj_repeat_session"] == "unknown"
        assert "inj_repeat" not in rec
        assert rec["inject_items"] == 1

    @pytest.mark.parametrize("bad", ["abc", {"x": 1}, 7, [1, None, _IRI]])
    def test_corrupt_seen_state_never_fails_the_turn(self, agent_dir, tmp_path, bad):
        home = tmp_path / "home"
        cwd = agent_dir.parent.parent
        (agent_dir.parent / "session-id").write_text("session/s-0123456789ab\n")
        (agent_dir / "steering-state.json").write_text(json.dumps(
            {"turn": 3, "last_fired": {}, "inj_seen_session": "s-0123456789ab",
             "inj_seen": bad}))
        self._pend(agent_dir)
        r = _run_start_hook(cwd, home)
        assert r.returncode == 0, r.stderr
        state = json.loads((agent_dir / "steering-state.json").read_text())
        assert state["turn"] == 4
        assert all(isinstance(i, str) for i in state["inj_seen"])
        rec = self._hook_records(home)[-1]
        assert rec["inj_repeat"] == (1 if isinstance(bad, list) else 0)


class TestInjRepeatSessionReset:
    """A session change clears the PERSISTED seen list even on a turn with no
    graph IRIs (AutoSDE r22): ids never count as repeats across sessions."""

    @staticmethod
    def _hook():
        import importlib.machinery
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), os.pardir,
                            "hooks", "userPromptSubmit")
        loader = importlib.machinery.SourceFileLoader("_ups_under_test", path)
        spec = importlib.util.spec_from_loader("_ups_under_test", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_session_change_without_iris_clears_persisted_list(
            self, monkeypatch, tmp_path):
        mod = self._hook()
        import neptune_memory.rooms as rooms
        monkeypatch.setattr(rooms, "_session_id_from_file", lambda cwd: "s-new")
        monkeypatch.delenv("NEPTUNE_GRAPH_ID", raising=False)  # no iris
        state = {"inj_seen_session": "s-old",
                 "inj_seen": ["https://g/resource/R-00008000"]}
        mod._record_injection(["- R-00008000: x"], set(), "x", state, {},
                              str(tmp_path), "", lambda ids: None)
        assert state["inj_seen_session"] == "s-new"
        assert state["inj_seen"] == []


class TestRecordInjectionPerIdResolve:
    """One id that fails to resolve drops only itself (AutoSDE r23)."""

    def test_bad_id_keeps_others_aligned(self, monkeypatch, tmp_path):
        mod = TestInjRepeatSessionReset._hook()
        import neptune_memory.graph as g
        monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-x")
        def res(i):
            if i == "R-00008017":
                raise ValueError("bad")
            return "https://g/" + i
        monkeypatch.setattr(g, "_resolve_id", res)
        import neptune_memory.rooms as rooms
        monkeypatch.setattr(rooms, "_session_id_from_file", lambda cwd: "")
        props, saved = {}, []
        mod._record_injection(
            ["- R-0000800f: x", "- R-00008017: y", "- CN-00008000: z"],
            {"R-0000800f"}, "blk", {}, props, str(tmp_path), "p",
            lambda ids: saved.append(ids), src={"CN-00008000": "constraint"})
        assert props["injected"] == ["https://g/R-0000800f", "https://g/CN-00008000"]
        assert props["injected_src"] == ["mca", "constraint"]
        assert props["steering_injected_ids"] == 3
        assert saved == [props["injected"]]
