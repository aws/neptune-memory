# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``capture_tool_actions``: tool calls become ToolActions only when opted in.

Off by default. Off means the tool hooks write nothing to disk and Stop
attaches no tool events; the episode itself is still captured. Like the
capture exclusions, the setting latches OFF: it must be on both when the
prompt is submitted and at Stop.

Driven through the real hook script against an isolated data dir, with the
same harness as test_capture_optout_matrix.py (the capture CLI is not on the
isolated PATH, so a capture attempt is a log line, never a graph write).
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import nmcore  # noqa: E402
from test_capture_optout_matrix import (  # noqa: E402
    SCOPE, SECRET_INPUT, SECRET_OUTPUT, SECRET_PROMPT, _disk_text, _stop,
)
from test_kirocrew_app import _fire  # noqa: E402


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    return d


def _bind(key: str, tools: bool | None = None) -> None:
    nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {key: SCOPE}})
    if tools is not None:
        _set_tools(tools)


def _set_tools(on: bool) -> None:
    assert nmcore.save_config({**nmcore.load_config(), "capture_tool_actions": on})


def _prompt(key: str, d: Path) -> None:
    r = _fire({"hook_event_name": "UserPromptSubmit", "prompt": SECRET_PROMPT,
               "parent_session_key": key}, d)
    assert r.returncode == 0, r.stderr


def _tools(key: str, d: Path) -> None:
    for payload in (
        {"hook_event_name": "PreToolUse", "tool_name": "shell",
         "tool_input": {"command": SECRET_INPUT}},
        {"hook_event_name": "PostToolUse", "tool_name": "shell",
         "tool_response": {"stdout": SECRET_OUTPUT}},
    ):
        r = _fire({**payload, "parent_session_key": key}, d)
        assert r.returncode == 0, r.stderr


def _stop_line(log: str) -> str:
    lines = [ln for ln in log.splitlines() if "stop:" in ln]
    assert lines, log
    return lines[-1]


def _tool_events(line: str) -> int:
    m = re.search(r"tool_events=(\d+)", line)
    assert m, line
    return int(m.group(1))


class TestDefault:
    def test_default_is_off(self, data_dir):
        assert nmcore.DEFAULT_CONFIG["capture_tool_actions"] is False
        assert nmcore.load_config()["capture_tool_actions"] is False

    def test_schema_declares_it_off(self):
        app = json.loads((Path(__file__).resolve().parents[1] / "app.json").read_text())
        found = []

        def walk(o):
            if isinstance(o, dict):
                if "capture_tool_actions" in o and isinstance(o["capture_tool_actions"], dict):
                    found.append(o["capture_tool_actions"])
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)

        walk(app)
        assert found and found[0]["type"] == "boolean" and found[0]["default"] is False


class TestOffByDefault:
    def test_tool_io_never_reaches_disk_but_the_prompt_does(self, data_dir):
        key = "slot:cta/1"
        _bind(key)
        _prompt(key, data_dir)
        _tools(key, data_dir)
        text = _disk_text(data_dir)
        assert SECRET_PROMPT in text  # the episode is still being captured
        assert SECRET_INPUT not in text and SECRET_OUTPUT not in text
        assert not nmcore._tool_spool_path(key).exists()

    def test_stop_still_captures_the_episode_with_no_tool_events(self, data_dir):
        key = "slot:cta/2"
        _bind(key)
        _prompt(key, data_dir)
        _tools(key, data_dir)
        line = _stop_line(_stop(key, data_dir))
        assert "excluded by" not in line and "captured=" in line
        assert _tool_events(line) == 0


class TestOptedIn:
    def test_tool_events_are_spooled_and_attached(self, data_dir):
        key = "slot:cta/3"
        _bind(key, tools=True)
        _prompt(key, data_dir)
        _tools(key, data_dir)
        assert SECRET_OUTPUT in _disk_text(data_dir)
        assert _tool_events(_stop_line(_stop(key, data_dir))) == 1


class TestLatchesOff:
    def test_switched_off_mid_turn_drops_the_turns_tool_events(self, data_dir):
        key = "slot:cta/4"
        _bind(key, tools=True)
        _prompt(key, data_dir)
        _tools(key, data_dir)
        _set_tools(False)
        line = _stop_line(_stop(key, data_dir))
        assert _tool_events(line) == 0
        assert SECRET_OUTPUT not in _disk_text(data_dir)  # drained, not left behind

    def test_switched_on_mid_turn_does_not_start_spooling(self, data_dir):
        key = "slot:cta/5"
        _bind(key, tools=False)
        _prompt(key, data_dir)
        _set_tools(True)
        _tools(key, data_dir)
        assert not nmcore._tool_spool_path(key).exists()
        assert _tool_events(_stop_line(_stop(key, data_dir))) == 0


class TestSpoolGate:
    def test_record_without_tools_key_counts_as_off(self, data_dir):
        """A prompt spooled before the setting existed must not admit tool I/O."""
        key = "slot:cta/6"
        nmcore.spool_prompt(key, "p", SCOPE)
        rec = nmcore.read_json(nmcore._spool_path(key), {})
        rec.pop("tools", None)
        nmcore.write_json(nmcore._spool_path(key), rec)
        assert not nmcore.spool_tool_event(key, "post", "shell", {"stdout": "x"})

    def test_excluded_turn_never_records_tools_on(self, data_dir):
        key = "slot:cta/7"
        nmcore.spool_prompt(key, "p", SCOPE, excluded=True, tools=True)
        assert nmcore.read_json(nmcore._spool_path(key), {})["tools"] is False
