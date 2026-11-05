# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every capture opt-out keeps the turn's words off disk AND out of the graph.

One row per opt-out, driven through the real hook script as subprocesses
(UserPromptSubmit -> PreToolUse -> PostToolUse -> Stop) against an isolated
data dir. The graph is never reached: the capture CLI is not on the isolated
PATH, so a row that wrongly tried to capture shows up as a log line without
the ``excluded by`` reason, never as a graph write.

The disk check is the point of this file. Before ``capture_enabled=false``
counted as an exclusion, the prompt and every tool's input/output were spooled
in plain text under the app data dir for the whole turn, even though nothing
was ever going to be captured.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import nmcore  # noqa: E402
from test_kirocrew_app import _fire  # noqa: E402

SCOPE = "scope/S-0000aa11"
SECRET_PROMPT = "prompt-canary-" + "7f3a"
SECRET_INPUT = "input-canary-91be"
SECRET_OUTPUT = "output-canary-c04d"


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    return d


def _setup(case: str, key: str) -> None:
    if case == "unbound":
        return
    if case == "none":
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {key: SCOPE}})
        assert nmcore.unbind_session(key)["ok"]
        return
    nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {key: SCOPE}})
    if case == "private":
        assert nmcore.set_private(key, True)["ok"]
    elif case == "capture_disabled":
        assert nmcore.save_config({**nmcore.load_config(), "capture_enabled": False})
    elif case == "bound":
        # The control opts in to tool capture (off by default) so it can show
        # the tool output reaching the spool.
        assert nmcore.save_config({**nmcore.load_config(), "capture_tool_actions": True})


def _disk_text(d: Path) -> str:
    """Everything under the data dir except the log (which records lengths)."""
    out = []
    for p in d.rglob("*"):
        if p.is_file() and p.name != "nm-kirocrew.log":
            try:
                out.append(p.read_text(errors="replace"))
            except OSError:
                pass
    return "\n".join(out)


def _run_turn_until_stop(key: str, d: Path) -> None:
    for payload in (
        {"hook_event_name": "UserPromptSubmit", "prompt": SECRET_PROMPT},
        {"hook_event_name": "PreToolUse", "tool_name": "shell",
         "tool_input": {"command": SECRET_INPUT}},
        {"hook_event_name": "PostToolUse", "tool_name": "shell",
         "tool_response": {"stdout": SECRET_OUTPUT}},
    ):
        r = _fire({**payload, "parent_session_key": key}, d)
        assert r.returncode == 0, r.stderr


def _stop(key: str, d: Path) -> str:
    r = _fire({"hook_event_name": "Stop", "assistant_text": "reply",
               "parent_session_key": key}, d)
    assert r.returncode == 0, r.stderr
    log = d / "nm-kirocrew.log"
    return log.read_text() if log.exists() else ""


EXCLUDED = {
    # case -> expected Stop log reason ("" = silent: no spool, no log line)
    "unbound": "",
    "none": "",
    "private": "captured=no (excluded by private mode)",
    "capture_disabled": "captured=no (excluded by capture disabled)",
}


class TestOptOutMatrix:
    @pytest.mark.parametrize("case", sorted(EXCLUDED))
    def test_no_turn_text_on_disk_during_the_turn(self, data_dir, case):
        key = f"slot:{case}/1"
        _setup(case, key)
        _run_turn_until_stop(key, data_dir)
        text = _disk_text(data_dir)
        for canary in (SECRET_PROMPT, SECRET_INPUT, SECRET_OUTPUT):
            assert canary not in text, f"{case}: {canary} spooled to disk"

    @pytest.mark.parametrize("case", sorted(EXCLUDED))
    def test_stop_captures_nothing_and_says_why(self, data_dir, case):
        key = f"slot:{case}/2"
        _setup(case, key)
        _run_turn_until_stop(key, data_dir)
        log = _stop(key, data_dir)
        if EXCLUDED[case]:
            assert EXCLUDED[case] in log
        # Never attempted a capture: an attempt logs captured= without a reason.
        for line in log.splitlines():
            if line.startswith("stop:") or " stop:" in line:
                assert "excluded by" in line, f"{case}: capture attempted: {line}"
        # The tool spool is drained either way, so nothing leaks into a later turn.
        assert not nmcore.take_tool_events(key)

    def test_bound_control_does_spool_and_attempts_capture(self, data_dir):
        """The complement proves the harness can see a spool: a bound chat with
        no opt-out spools the prompt and the tool output, then tries to capture."""
        key = "slot:bound/1"
        _setup("bound", key)
        _run_turn_until_stop(key, data_dir)
        text = _disk_text(data_dir)
        assert SECRET_PROMPT in text and SECRET_OUTPUT in text
        log = _stop(key, data_dir)
        assert "captured=" in log and "excluded by" not in log
        assert SECRET_PROMPT not in _disk_text(data_dir)  # consumed at Stop

    def test_capture_disabled_tells_the_agent_capture_is_off(self, data_dir):
        key = "slot:off/notice"
        _setup("capture_disabled", key)
        r = _fire({"hook_event_name": "UserPromptSubmit", "prompt": "hi",
                   "parent_session_key": key}, data_dir)
        out = r.stdout.decode()
        assert SCOPE in out                         # context still flows in
        assert "capture is turned OFF" in out
        assert "Episodes are captured here" not in out

    def test_reenabling_capture_mid_turn_does_not_capture_that_turn(self, data_dir):
        """Same asymmetry as private mode: the prompt ran under 'not recorded'."""
        key = "slot:off/optin"
        _setup("capture_disabled", key)
        _run_turn_until_stop(key, data_dir)
        assert nmcore.save_config({**nmcore.load_config(), "capture_enabled": True})
        log = _stop(key, data_dir)
        assert "excluded by exclusion at prompt time" in log


class TestExclusionReason:
    def test_reasons(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"c": SCOPE}})
        assert nmcore.capture_exclusion_reason("c") == ""
        nmcore.set_private("c", True)
        assert nmcore.capture_exclusion_reason("c") == "private mode"
        nmcore.unbind_session("c")
        assert nmcore.capture_exclusion_reason("c") == "explicit none binding"
        nmcore.save_config({**nmcore.load_config(), "capture_enabled": False})
        assert nmcore.capture_exclusion_reason("c") == "capture disabled"
        assert nmcore.capture_excluded("c")

    def test_capture_disabled_excludes_even_a_never_bound_chat(self, data_dir):
        nmcore.save_config({**nmcore.load_config(), "capture_enabled": False})
        assert nmcore.capture_excluded("chat-never-seen")

    def test_explicit_cfg_wins_over_disk(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"c": SCOPE}})
        assert nmcore.capture_excluded("c", {"capture_enabled": False})
        assert not nmcore.capture_excluded("c", {"capture_enabled": True})
