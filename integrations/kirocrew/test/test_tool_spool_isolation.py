# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The tool spool never carries one turn's calls into another turn.

the tool spool is append-only and was only cleared at
Stop, so when a turn's Stop never fired (its kiro-cli was killed mid-turn),
the next turn's episode picked up the dead turn's tool calls. AutoSDE
the spool append must not follow a symlink planted at its path.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import nmcore  # noqa: E402

KEY = "slot:spool/1"
SCOPE = "scope/S-0000aa11"


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    return d


def _post(tool: str, out: str) -> None:
    assert nmcore.spool_tool_event(KEY, "post", tool, {"stdout": out})


class TestToolSpoolIsolation:
    def test_a_turn_whose_stop_never_fired_does_not_leak_into_the_next(self, data_dir):
        nmcore.spool_prompt(KEY, "turn 1", SCOPE, tools=True)
        _post("ls", "dead-turn-output")
        # Turn 1's Stop never fires. Turn 2 starts:
        nmcore.spool_prompt(KEY, "turn 2", SCOPE, tools=True)
        _post("pwd", "live-turn-output")
        events = nmcore.take_tool_events(KEY)
        assert [e["tool"] for e in events] == ["pwd"]
        assert "dead-turn-output" not in json.dumps(events)

    def test_events_older_than_the_spool_ttl_are_dropped(self, data_dir):
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        path = nmcore._tool_spool_path(KEY)
        old_ms = int((time.time() - nmcore.SPOOL_TTL_SECS - 60) * 1000)
        with path.open("a") as f:
            f.write(json.dumps({"phase": "post", "tool": "stale", "data": {},
                                "ts": old_ms}) + "\n")
        _post("fresh", "x")
        assert [e["tool"] for e in nmcore.take_tool_events(KEY)] == ["fresh"]

    def test_a_turn_in_progress_keeps_its_own_events(self, data_dir):
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        _post("a", "1")
        _post("b", "2")
        assert [e["tool"] for e in nmcore.take_tool_events(KEY)] == ["a", "b"]

    @pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW")
    def test_spool_append_does_not_follow_a_symlink(self, data_dir, tmp_path):
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        target = tmp_path / "elsewhere.txt"
        target.write_text("")
        path = nmcore._tool_spool_path(KEY)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
        assert not nmcore.spool_tool_event(KEY, "post", "ls", {"stdout": "secret"})
        assert target.read_text() == ""

    @pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW")
    def test_take_does_not_read_through_a_symlink(self, data_dir, tmp_path):
        """AutoSDE read side: a symlink planted at the spool path
        between write and Stop must not fold an arbitrary file into the turn."""
        planted = tmp_path / "planted.jsonl"
        planted.write_text(json.dumps({"phase": "post", "tool": "planted",
                                       "data": {"stdout": "x"},
                                       "ts": int(time.time() * 1000)}) + "\n")
        path = nmcore._tool_spool_path(KEY)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(planted)
        assert nmcore.take_tool_events(KEY) == []
        assert not path.is_symlink()          # consumed (link removed) anyway
        assert planted.exists()               # target untouched


class TestToolSpoolLossIsCounted:
    """events past the 64 cap vanished uncounted, the spool had no
    per-turn cap, and the nameless-post fold misattributes silently."""

    def test_calls_past_the_turn_cap_are_counted_as_dropped(self, data_dir):
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        for i in range(nmcore.MAX_TOOL_EVENTS_PER_TURN + 6):
            nmcore.spool_tool_event(KEY, "pre", f"t{i}", {"i": i})
            _post(f"t{i}", str(i))
        stats: dict = {}
        events = nmcore.take_tool_events(KEY, stats)
        assert len(events) == nmcore.MAX_TOOL_EVENTS_PER_TURN
        assert stats == {"dropped": 6, "merged": 0}

    def test_the_spool_stops_growing_past_its_cap_and_counts(self, data_dir, monkeypatch):
        monkeypatch.setattr(nmcore, "MAX_TOOL_SPOOL_BYTES", 2048)
        monkeypatch.setattr(nmcore, "_TOOL_SPOOL_MARKER_ROOM", 1024)
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        written = sum(nmcore.spool_tool_event(KEY, "post", f"t{i}",
                                              {"stdout": "x" * 200})
                      for i in range(200))
        size = nmcore._tool_spool_path(KEY).stat().st_size
        assert 0 < written < 200
        assert size < 2048 + 1024 + 512  # bounded: markers stop too
        stats: dict = {}
        events = nmcore.take_tool_events(KEY, stats)
        assert len(events) == written
        assert stats["dropped"] > 0 and len(events) + stats["dropped"] <= 200

    def test_a_folded_nameless_post_is_counted_as_merged(self, data_dir):
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        _post("git status", "a")
        _post("unknown", "ab")   # same call's later update, or a 2nd call
        _post("unknown", "abc")
        stats: dict = {}
        events = nmcore.take_tool_events(KEY, stats)
        assert len(events) == 1 and stats["merged"] == 2
        assert events[0]["output"] == {"stdout": "abc"}

    def test_capture_sends_the_counts_to_the_cli(self, data_dir, monkeypatch):
        sent = {}

        def fake_run(argv, stdin, timeout_ms, cfg):
            sent.update(json.loads(stdin))
            return 0, '{"episode_id": "e"}', ""

        monkeypatch.setattr(nmcore, "_run", fake_run)
        monkeypatch.setattr(nmcore, "which_cli", lambda name: "/bin/true")
        nmcore.capture_episode(scope_id=SCOPE, prompt="p", response="r",
                               session_key=KEY, cwd="", tool_events=[{"tool": "t"}],
                               tool_events_dropped=3, tool_events_merged=2)
        assert sent["tool_events_dropped"] == 3
        assert sent["tool_events_merged"] == 2
