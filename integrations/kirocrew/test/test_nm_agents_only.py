# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the ``nm_agents_only`` opt-out.

With the setting on, an agent that is not ``NeptuneMemory*`` gets no
neptune-memory MCP entry, no context injection and no capture. With it off
(the default) the MCP keeps reaching every agent.

Run: ``python3 -m pytest integrations/kirocrew/test/test_nm_agents_only.py -q``
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

import nmcore  # noqa: E402
from nmcore import wiring  # noqa: E402

SHIM = Path("/opt/nm/bin/nm-kirocrew-mcp-shim")
HOOK = APP_ROOT / "bin" / "nm-kirocrew-hook"
SCOPE = "scope/S-0000aa11"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """HOME, KIROCREW_HOME and the app data dir, all under tmp."""
    h = Path(os.path.realpath(tmp_path)) / "home"
    crew = h / ".kiro" / "crew"
    data = crew / "apps" / "neptune-memory" / "data"
    for d in (h / ".kiro" / "agents", h / ".kiro" / "sessions" / "cli", data):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("KIROCREW_HOME", str(crew))
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
    return h


def _agents(home: Path) -> Path:
    return home / ".kiro" / "agents"


def _write_agent(home: Path, stem: str, **extra) -> Path:
    p = _agents(home) / f"{stem}.json"
    p.write_text(json.dumps({"name": stem, "mcpServers": {}, **extra}), encoding="utf-8")
    return p


def _servers(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}


def _opt_out(on: bool) -> None:
    nmcore.save_config({**nmcore.load_config(), "nm_agents_only": on})


def _register_session(home: Path, key: str, agent: str, sid: str) -> None:
    """Fake what KiroCrew and kiro-cli write for a running chat."""
    crew = home / ".kiro" / "crew"
    sm = nmcore.read_json(crew / "session_map.json", {})
    sm[key] = {"sid": sid, "provider": "acp"}
    (crew / "session_map.json").write_text(json.dumps(sm), encoding="utf-8")
    (home / ".kiro" / "sessions" / "cli" / f"{sid}.json").write_text(
        json.dumps({"session_id": sid, "session_state": {"agent_name": agent}}),
        encoding="utf-8",
    )


# ============================================================================
# Agent identity
# ============================================================================


class TestSessionAgent:
    def test_reads_the_agent_through_session_map_and_kiro_session(self, home):
        _register_session(home, "dashboard:chat-1-1", "other-builder",
                          "11111111-2222-3333-4444-555555555555")
        assert nmcore.session_agent("dashboard:chat-1-1") == "other-builder"
        # The dashboard spells the same chat without its surface prefix.
        assert nmcore.session_agent("chat-1-1") == "other-builder"

    def test_falls_back_to_the_discarded_sid(self, home):
        sid = "aaaaaaaa-2222-3333-4444-555555555555"
        _register_session(home, "dashboard:chat-2-1", "NeptuneMemory", sid)
        crew = home / ".kiro" / "crew"
        sm = json.loads((crew / "session_map.json").read_text())
        sm["dashboard:chat-2-1"] = {"sid": "", "discarded_sid": sid}
        (crew / "session_map.json").write_text(json.dumps(sm))
        assert nmcore.session_agent("dashboard:chat-2-1") == "NeptuneMemory"

    def test_a_payload_hint_wins(self, home):
        assert nmcore.session_agent("anything", "NeptuneMemoryBuilder") == "NeptuneMemoryBuilder"

    def test_an_unsafe_sid_is_never_used_as_a_path(self, home):
        crew = home / ".kiro" / "crew"
        (crew / "session_map.json").write_text(
            json.dumps({"k": {"sid": "../../../etc/passwd"}}))
        assert nmcore.session_agent("k") == ""

    def test_unknown_session_is_empty(self, home):
        assert nmcore.session_agent("nope") == ""


class TestAgentOptedOut:
    def test_off_by_default_for_every_agent(self, home):
        _register_session(home, "k", "other-builder", "bbbbbbbb-2222-3333-4444-555555555555")
        assert nmcore.load_config()["nm_agents_only"] is False
        assert not nmcore.agent_opted_out("k")

    def test_on_excludes_other_agents_only(self, home):
        _opt_out(True)
        _register_session(home, "other", "kirocrew", "cccccccc-2222-3333-4444-555555555555")
        _register_session(home, "nm", "NeptuneMemoryReviewer",
                          "dddddddd-2222-3333-4444-555555555555")
        assert nmcore.agent_opted_out("other")
        assert not nmcore.agent_opted_out("nm")

    def test_on_an_unidentified_agent_is_treated_as_other(self, home):
        """The user asked for the other agents to be left alone; an agent we
        cannot name must not be silently recorded."""
        _opt_out(True)
        assert nmcore.agent_opted_out("never-seen")


# ============================================================================
# Hook behaviour
# ============================================================================


def _hook_env(home: Path) -> dict:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": os.environ.get("LANG") or "C.UTF-8",
        "HOME": str(home),
        "KIROCREW_HOME": os.environ["KIROCREW_HOME"],
        "NM_KIROCREW_DATA_DIR": os.environ["NM_KIROCREW_DATA_DIR"],
        "AWS_EC2_METADATA_DISABLED": "true",
    }


def _fire(home: Path, payload: dict):
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload).encode(),
        capture_output=True,
        env=_hook_env(home),
        timeout=60,
        check=False,
    )


class TestHookOptOut:
    def _bound(self, home, key, agent, sid):
        _register_session(home, key, agent, sid)
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {key: SCOPE}})

    def test_an_opted_out_agent_is_silent_even_when_bound(self, home):
        _opt_out(True)
        key = "dashboard:chat-5-1"
        self._bound(home, key, "other-builder", "eeeeeeee-2222-3333-4444-555555555555")
        r = _fire(home, {"hook_event_name": "UserPromptSubmit", "prompt": "hi",
                         "parent_session_key": key})
        assert r.returncode == 0
        assert r.stdout == b""
        assert nmcore.take_prompt(key) == {}
        r = _fire(home, {"hook_event_name": "Stop", "assistant_text": "reply",
                         "parent_session_key": key})
        assert r.returncode == 0
        log_path = nmcore.data_dir() / "nm-kirocrew.log"
        assert not log_path.exists() or key not in log_path.read_text()

    def test_a_neptune_memory_agent_still_gets_its_context(self, home):
        _opt_out(True)
        key = "dashboard:chat-6-1"
        self._bound(home, key, "NeptuneMemory", "ffffffff-2222-3333-4444-555555555555")
        r = _fire(home, {"hook_event_name": "UserPromptSubmit", "prompt": "hi",
                         "parent_session_key": key})
        assert r.returncode == 0
        assert f"[NeptuneMemory · {SCOPE}]".encode() in r.stdout
        assert nmcore.take_prompt(key)["prompt"] == "hi"

    def test_off_the_other_agents_keep_working(self, home):
        key = "dashboard:chat-7-1"
        self._bound(home, key, "other-builder", "12345678-2222-3333-4444-555555555555")
        r = _fire(home, {"hook_event_name": "UserPromptSubmit", "prompt": "hi",
                         "parent_session_key": key})
        assert f"[NeptuneMemory · {SCOPE}]".encode() in r.stdout


# ============================================================================
# MCP wiring
# ============================================================================


class TestShimPins:
    def test_unpinned_when_off(self, home):
        assert wiring.shim_agent_pins() == ()

    def test_pins_every_nm_config_plus_the_static_list_when_on(self, home):
        _write_agent(home, "NeptuneMemoryCustom")
        _opt_out(True)
        pins = wiring.shim_agent_pins()
        assert "NeptuneMemoryCustom" in pins
        assert set(wiring.NM_AGENTS) <= set(pins)
        assert all(p.startswith("NeptuneMemory") for p in pins)


class TestAgentFanOut:
    def test_toggling_on_strips_the_shim_from_other_agents_only(self, home):
        nm = _write_agent(home, "NeptuneMemory")
        other = _write_agent(home, "other-builder", tools=["fs_read"])
        data = nmcore.data_dir()
        wiring.install_agent_mcp(SHIM, data)
        assert "neptune-memory" in _servers(nm)
        assert "neptune-memory" in _servers(other)

        _opt_out(True)
        wiring.install_agent_mcp(SHIM, data)
        assert "neptune-memory" in _servers(nm)
        assert "neptune-memory" not in _servers(other)
        assert "@neptune-memory" not in json.loads(other.read_text())["tools"]

        _opt_out(False)
        wiring.install_agent_mcp(SHIM, data)
        assert "neptune-memory" in _servers(other)

    def test_a_foreign_server_of_the_same_name_is_never_stripped(self, home):
        other = _agents(home) / "other-builder.json"
        foreign = {"command": "/usr/bin/other", "args": ["serve"]}
        other.write_text(json.dumps({"mcpServers": {"neptune-memory": foreign}}))
        _opt_out(True)
        wiring.install_agent_mcp(SHIM, nmcore.data_dir())
        assert _servers(other)["neptune-memory"] == foreign

    def test_the_repair_notices_a_toggle(self, home):
        """The pin is part of the stamp, so a flip with no directory change
        still makes the per-turn repair run."""
        other = _write_agent(home, "other-builder")
        data = nmcore.data_dir()
        wiring.repair_agent_mcp(SHIM, data)
        assert "neptune-memory" in _servers(other)
        _opt_out(True)
        assert wiring.repair_agent_mcp(SHIM, data)["repaired"] is True
        assert "neptune-memory" not in _servers(other)

    def test_teardown_still_reaches_configs_outside_the_pin(self, home):
        """An entry written before the opt-out sits outside today's pin; the
        uninstall must still take it out."""
        other = _write_agent(home, "other-builder")
        data = nmcore.data_dir()
        wiring.install_agent_mcp(SHIM, data)
        _opt_out(True)
        # Simulate a strip that never landed (e.g. a denied write).
        assert "neptune-memory" in _servers(other)
        wiring.remove_agent_mcp()
        assert "neptune-memory" not in _servers(other)


class TestCrewMcp:
    def test_sync_removes_the_shim_from_crew_mcp_when_on(self, home):
        data = nmcore.data_dir()
        assert wiring.sync_crew_mcp(SHIM, data)
        mcp = nmcore.kirocrew_config_dir() / "mcp.json"
        assert "neptune-memory" in json.loads(mcp.read_text())["mcpServers"]
        _opt_out(True)
        assert wiring.sync_crew_mcp(SHIM, data)
        assert "neptune-memory" not in json.loads(mcp.read_text())["mcpServers"]
        # Already gone: nothing changed, so no rebuild is asked for.
        assert not wiring.sync_crew_mcp(SHIM, data)


# ============================================================================
# ============================================================================

LOCAL_SHIM = APP_ROOT / "bin" / "nm-kirocrew-mcp-shim"  # the real script, run as a subprocess


class TestQuietRepair:
    def test_quiet_logs_silences_wiring_and_restores(self, home, monkeypatch):
        seen = []
        monkeypatch.setattr(wiring, "log", seen.append)
        with wiring.quiet_logs():
            wiring.log("hidden")
        wiring.log("shown")
        assert seen == ["shown"]

    def test_an_unbound_turn_still_repairs_but_logs_nothing(self, home):
        """the repair is instance-wide, so an unbound turn still
        restores a dropped entry; only its log lines are gated on binding."""
        cfg = _write_agent(home, "NeptuneMemory")
        assert "neptune-memory" not in _servers(cfg)
        key = "dashboard:chat-quiet-1"
        r = _fire(home, {"hook_event_name": "UserPromptSubmit", "prompt": "hi",
                         "parent_session_key": key})
        assert r.returncode == 0
        assert r.stdout == b""
        assert "neptune-memory" in _servers(cfg)
        assert nmcore.take_prompt(key) == {}
        log_path = nmcore.data_dir() / "nm-kirocrew.log"
        assert not log_path.exists() or log_path.read_text() == ""


class TestShimLogging:
    def _run(self, home, extra):
        # NEPTUNE_MEMORY_HOME: the shim prepares the server's session file from
        # this checkout's session_identity (USI launcher contract). Without it
        # the stub server's root (/usr) has no install and the shim logs the
        # failed preparation, so the launch would not be "clean".
        env = {**_hook_env(home), "NM_NEPTUNE_MEMORY_MCP": "/usr/bin/true",
               "NEPTUNE_MEMORY_HOME": str(APP_ROOT.parent.parent), **extra}
        return subprocess.run([sys.executable, str(LOCAL_SHIM)], env=env, input=b"",
                              capture_output=True, timeout=60, check=False)

    def _log(self):
        p = nmcore.data_dir() / "nm-kirocrew.log"
        return p.read_text() if p.exists() else ""

    def test_an_unbound_clean_launch_logs_nothing(self, home):
        r = self._run(home, {})
        assert r.returncode == 0
        assert "mcp-shim:" not in self._log()

    def test_a_dropped_passthrough_var_is_logged_even_unbound(self, home):
        """the dropped-unexpanded line is the diagnostic for the
        sandbox credential failure, so it survives the unbound-quiet rule."""
        r = self._run(home, {"AWS_CONFIG_FILE": "${AWS_CONFIG_FILE}"})
        assert r.returncode == 0
        line = [ln for ln in self._log().splitlines() if "mcp-shim:" in ln][-1]
        assert "scope=unbound" in line
        assert "dropped-unexpanded=AWS_CONFIG_FILE" in line
