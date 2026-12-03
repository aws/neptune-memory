# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tool-call capture and token tracking through the control center.

bin/setup registers five hook scripts: the prompt and stop hooks, token
tracking (track-tokens.py: prompt, every tool result, stop) and tool-call
capture (tooltrap.py: before and after each tool call, plus Claude Code's
PostToolUseFailure). The launch contract knew only prompt and stop, so under
the recommended install episodes had no ToolAction records and tokens.log
stayed empty.

The parity tests run the REAL bin/setup install (``render``, from
test_claude_parity) and compare its hook sets, event by event, with what the
control center's adapters register and the launcher runs. The end-to-end test
runs the real tooltrap.py and track-tokens.py through ``launch.run_hook``.

Run: ``.venv/bin/python -m pytest -q test/test_control_tool_hooks.py``
"""
from __future__ import annotations

import io
import json
import os
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from _control_env import cc_env  # noqa: F401  (pytest fixture)
from neptune_memory.control import launch, registry, workeragent
from neptune_memory.control.adapters import base, claude_code, kiro_cli
from test_claude_parity import _frontmatter, render  # noqa: F401  (pytest fixture)

#: The hook scripts this comparison is about (bin/setup's NeptuneMemory set).
SCRIPTS = {"userPromptSubmit", "stop", "track-tokens.py", "tooltrap.py"}


def _scripts_in(command: str) -> set:
    return {os.path.basename(w) for w in shlex.split(command)} & SCRIPTS


def _bin_setup_kiro_sets(home: Path) -> dict:
    cfg = json.loads((home / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
    out = {}
    for event, hooks in (cfg.get("hooks") or {}).items():
        names = set()
        for h in hooks:
            if str(h.get("description", "")).startswith("NeptuneMemory"):
                names |= _scripts_in(h["command"])
        if names:
            out[event] = names
    return out


def _control_sets(events: dict) -> dict:
    return {ev: set(launch.EVENT_SCRIPTS[canon]) for ev, canon in events.items()}


def test_kiro_cli_hook_sets_match_bin_setup(render):
    home = render()
    want = _bin_setup_kiro_sets(home)
    assert set(want) == {"userPromptSubmit", "stop", "preToolUse", "postToolUse"}, want
    assert _control_sets(kiro_cli.EVENTS) == want
    # The supervisor's worker agent config runs the same set.
    assert _control_sets(workeragent.HOOK_EVENTS) == want


def test_claude_code_hook_sets_match_bin_setup(render):
    home = render()
    front, _ = _frontmatter(home / ".claude" / "agents" / "NeptuneMemory.md")
    want = {}
    for event, groups in (front.get("hooks") or {}).items():
        names = set()
        for g in groups:
            for h in g["hooks"]:
                names |= _scripts_in(h["command"])
        if names:
            want[event] = names
    assert set(want) == {"UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse", "PostToolUseFailure"}, want
    assert _control_sets(claude_code.EVENTS) == want


@pytest.mark.parametrize("name,canon", [
    ("preToolUse", "tool-pre"), ("PreToolUse", "tool-pre"), ("postToolUse", "tool-post"),
    ("PostToolUse", "tool-post"), ("PostToolUseFailure", "tool-post"), ("tool-pre", "tool-pre"),
])
def test_harness_tool_event_names_are_accepted(name, canon):
    assert launch.EVENT_ALIASES[name.lower()] == canon


# --------------------------------------------------------- adapters write them


def _claude_env(cc_env, monkeypatch):
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: None)
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})
    return cc_env.claude_dir / "settings.json"


def test_claude_adapter_registers_tool_hooks_for_every_tool(cc_env, monkeypatch):
    settings = _claude_env(cc_env, monkeypatch)
    opts = SimpleNamespace(yes=True, dry_run=False, no_hooks=False, no_mcp=False, project="", scope="user",
                           allow_read_tools=False, takeover=False, graph="", repoint_only=False)
    assert claude_code.ADAPTER.install(opts)["ok"]
    hooks = json.loads(settings.read_text())["hooks"]
    for event, canon in claude_code.EVENTS.items():
        groups = [g for g in hooks[event] if any(base.is_our_hook_command(h["command"]) for h in g["hooks"])]
        assert len(groups) == 1, (event, hooks[event])
        cmd = shlex.split(groups[0]["hooks"][0]["command"])
        assert cmd[1:3] == ["hook", canon]
        if event in claude_code.TOOL_EVENTS:
            assert groups[0]["matcher"] == "*"
        else:
            assert "matcher" not in groups[0]


def test_kiro_doctor_names_agents_bound_before_tool_hooks(cc_env, monkeypatch):
    """An agent bound before tool-call capture was wired has only the
    prompt/stop pair: doctor says so, and the refresh it names adds the tool
    hooks."""
    monkeypatch.setattr(kiro_cli, "_kiro_exe", lambda: None)
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9"})
    agents = cc_env.home / ".kiro" / "agents"
    agents.mkdir(parents=True)
    (agents / "old.json").write_text(json.dumps({"name": "old"}))
    with monkeypatch.context() as m:  # an install made by older code
        m.setattr(kiro_cli, "EVENTS", {"userPromptSubmit": "prompt", "stop": "stop"})
        assert kiro_cli.ADAPTER.install(base.make_opts(yes=True))["ok"]
    rows = [r for r in kiro_cli.ADAPTER.doctor() if r["name"].startswith("tool-call capture")]
    assert len(rows) == 1 and rows[0]["status"] == "warn" and "harness refresh kiro-cli" in rows[0]["remedy"]
    assert kiro_cli.ADAPTER.refresh(base.make_opts(yes=True))["ok"]
    assert not [r for r in kiro_cli.ADAPTER.doctor() if r["name"].startswith("tool-call capture")]
    doc = json.loads((agents / "old.json").read_text())
    assert all(kiro_cli._our_hooks(doc, ev) for ev in kiro_cli.EVENTS)


# -------------------------------------------------- the launcher runs them


def _bound(cc_env, tmp_path, monkeypatch) -> Path:
    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                               "episode_storage": "local"})
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: False)
    monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_EVENTS_DIR", str(tmp_path / "tool-events"))
    proj = tmp_path / "proj"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "loc")
    return proj


def _tool_post(cwd: Path, harness="kiro-cli", event="postToolUse") -> int:
    doc = {"hook_event_name": event, "cwd": str(cwd), "session_id": "s-1", "tool_name": "fs_read",
           "tool_input": {"path": "/x"}, "tool_response": {"ok": True}}
    return launch.run_hook(event, harness=harness, agent="t" if harness == "kiro-cli" else "",
                           stdin=io.StringIO(json.dumps(doc)), stdout=io.StringIO())


def test_a_tool_call_in_a_bound_dir_is_captured_and_its_tokens_logged(cc_env, tmp_path, monkeypatch):
    """The real tooltrap.py writes the tool-events JSONL the stop hook stages
    as ToolAction records, and the real track-tokens.py appends to tokens.log."""
    proj = _bound(cc_env, tmp_path, monkeypatch)
    assert _tool_post(proj) == 0
    events = list((tmp_path / "tool-events").rglob("*.jsonl"))
    assert len(events) == 1, list((tmp_path / "tool-events").rglob("*"))
    rec = json.loads(events[0].read_text().splitlines()[-1])
    assert rec["tool"] == "fs_read" and rec["event"] == "postToolUse"
    tokens = cc_env.state_dir / "neptune-memory" / "tokens.log"
    assert tokens.is_file() and "fs_read" in tokens.read_text()


def test_a_failed_claude_tool_call_is_captured(cc_env, tmp_path, monkeypatch):
    proj = _bound(cc_env, tmp_path, monkeypatch)
    assert _tool_post(proj, harness="claude-code", event="PostToolUseFailure") == 0
    assert len(list((tmp_path / "tool-events").rglob("*.jsonl"))) == 1


def test_no_tool_capture_in_an_unbound_dir(cc_env, tmp_path, monkeypatch):
    _bound(cc_env, tmp_path, monkeypatch)
    other = tmp_path / "unbound"
    other.mkdir()
    assert _tool_post(other) == 0
    assert not (tmp_path / "tool-events").exists()
    assert not (cc_env.state_dir / "neptune-memory" / "tokens.log").exists()


def test_tool_hook_scripts_share_one_budget_and_relay_nothing(cc_env, tmp_path, monkeypatch):
    proj = _bound(cc_env, tmp_path, monkeypatch)
    budgets, ran = [], []

    class _P:
        returncode, stdout, stderr = 0, b"would-be-output", b""

    def fake_run(argv, **kw):
        ran.append(os.path.basename(argv[-1]))
        budgets.append(kw["timeout"])
        return _P()

    monkeypatch.setattr(launch.subprocess, "run", fake_run)
    out = io.StringIO()
    doc = {"hook_event_name": "postToolUse", "cwd": str(proj), "tool_name": "x"}
    assert launch.run_hook("tool-post", harness="kiro-cli", agent="t", stdin=io.StringIO(json.dumps(doc)),
                           stdout=out) == 0
    assert ran == list(launch.EVENT_SCRIPTS["tool-post"])
    assert all(b <= launch.TOOL_HOOK_TIMEOUT_S for b in budgets)
    assert out.getvalue() == ""  # a tool hook's stdout never reaches the harness


def test_a_slow_host_skips_token_tracking_not_the_tool_record(cc_env, tmp_path, monkeypatch):
    """tool-post ran track-tokens.py first under the one budget, so on a slow
    host the tool record (what the stop hook stages as a ToolAction) was the
    script skipped. It runs first;
    a first script that eats the budget costs only the token counter."""
    proj = _bound(cc_env, tmp_path, monkeypatch)
    ran = []
    clock = [100.0]

    class _P:
        returncode, stdout, stderr = 0, b"", b""

    def fake_run(argv, **kw):
        ran.append(os.path.basename(argv[-1]))
        clock[0] += launch.TOOL_HOOK_TIMEOUT_S   # the first script used it all
        return _P()

    monkeypatch.setattr(launch.subprocess, "run", fake_run)
    monkeypatch.setattr(launch.time, "monotonic", lambda: clock[0])
    doc = {"hook_event_name": "postToolUse", "cwd": str(proj), "tool_name": "x"}
    assert launch.run_hook("tool-post", harness="kiro-cli", agent="t", stdin=io.StringIO(json.dumps(doc)),
                           stdout=io.StringIO()) == 0
    assert ran == ["tooltrap.py"], ran
