# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-SESS-13: every launch path satisfies the contract (unit level).
T-UNIT-01: build_launch_command TEMPLATE AGENT RESUME_ID MODEL carries no
session (v10.1: the run dir's session-id file is the one copy).
write_launch_state DIR WORKSPACE LABEL writes that file from the entry; a
missing entry or session_id returns 1 and nothing is launched.
T-UNIT-13 extension: concurrent minting under workspace.json flock.

These are unit tests: no tmux, no graph, no kiro-cli. They exercise the shell
library (lib-launch-command.sh) functions directly via subprocess, with a temp
HOME and temp workspace.json.

F9: NEPTUNE_GRAPH_ID and AWS env cleared.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BIN_TMUX = REPO / "bin" / "tmux"
LIB_LAUNCH_COMMAND = BIN_TMUX / "lib-launch-command.sh"
sys.path.insert(0, str(REPO))

# Host requirement (T162): bin/tmux/tmux-agent-start and
# lib-launch-command.sh's ensure_entry_session_id lock workspace.json with
# flock(1) from util-linux. Linux hosts and the Fargate shard have it; macOS
# does not, and there these cases fail at "flock: command not found" before
# they reach what they test. They are skipped, not passed, so a host without
# flock executes fewer cases than the registry floor and the count gate
# reports it. The host requirement is also noted on this file's registry
# entry.
requires_flock = pytest.mark.skipif(
    __import__("shutil").which("flock") is None,
    reason="needs flock(1) (util-linux): the tmux launch scripts lock workspace.json with it",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """F9: clear graph and AWS env."""
    for k in ("NEPTUNE_GRAPH_ID", "AWS_PROFILE", "AWS_ACCESS_KEY_ID",
              "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)


def _make_workspace(tmp_path, entries, commands=None):
    """Create a temp workspace.json with given entries and commands."""
    ws = {
        "$schema": "neptune-memory-workspace-v2",
        "session": "test",
        "commands": commands or {
            "kiro": "(creds && export FOO=bar && kiro-cli chat --agent ${AGENT} --trust-all-tools)"
        },
        "windows": entries,
    }
    ws_path = tmp_path / "workspace.json"
    ws_path.write_text(json.dumps(ws, indent=2) + "\n")
    lock_path = tmp_path / "workspace.json.lock"
    return str(ws_path), str(lock_path)


def _run_bash(script, env=None):
    """Run a bash script and return stdout, stderr, exit code."""
    merged_env = dict(os.environ)
    merged_env.pop("NEPTUNE_GRAPH_ID", None)
    merged_env.pop("AWS_PROFILE", None)
    if env:
        merged_env.update(env)
    r = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        capture_output=True, text=True, env=merged_env, timeout=30,
    )
    return r.stdout, r.stderr, r.returncode


# ── T-UNIT-01: build_launch_command (4 args, no session) ──────────────

class TestBuildLaunchCommand:
    """T-UNIT-01 unit level (v10.1): build_launch_command
    TEMPLATE AGENT RESUME_ID MODEL substitutes ${AGENT} and appends
    --resume-id/--model. It carries NO session (the file is the one copy)."""

    @staticmethod
    def _build(template, agent="NM", resume_id="", model="", extra=""):
        script = f"""
source {LIB_LAUNCH_COMMAND}
build_launch_command '{template}' '{agent}' '{resume_id}' '{model}' {extra}
"""
        return _run_bash(script)

    def test_full_command_has_no_session(self):
        out, err, rc = self._build("(creds && kiro-cli chat --agent ${AGENT} --trust-all-tools)",
                                   agent="NeptuneMemory")
        assert rc == 0, f"stderr: {err}"
        assert out == "(creds && kiro-cli chat --agent NeptuneMemory --trust-all-tools)"
        assert "NEPTUNE_MEMORY_SESSION_ID" not in out and "export" not in out

    def test_stray_fifth_arg_is_ignored(self):
        """An old caller passing a session as a 5th arg gets no export."""
        out, _, rc = self._build("(kiro-cli chat --agent ${AGENT})", extra="'session/s-ab12cd34'")
        assert rc == 0
        assert out == "(kiro-cli chat --agent NM)"
        assert "session/s-ab12cd34" not in out

    def test_stray_env_var_not_copied(self):
        script = f"""
source {LIB_LAUNCH_COMMAND}
build_launch_command '(kiro-cli chat --agent ${{AGENT}})' 'NM' '' ''
"""
        out, _, rc = _run_bash(script, env={"NEPTUNE_MEMORY_SESSION_ID": "session/s-ab12cd34"})
        assert rc == 0
        assert "NEPTUNE_MEMORY_SESSION_ID" not in out and "s-ab12cd34" not in out

    def test_agent_substitution(self):
        out, _, rc = self._build("(kiro-cli chat --agent ${AGENT})", agent="MyAgent")
        assert rc == 0
        assert "--agent MyAgent" in out and "${AGENT}" not in out

    def test_resume_id_injected_inside_subshell(self):
        out, _, rc = self._build("(kiro-cli chat --agent ${AGENT})",
                                 resume_id="abc12345-dead-beef-1234-567890abcdef")
        assert rc == 0
        assert out.endswith("--resume-id abc12345-dead-beef-1234-567890abcdef)")

    def test_model_injected_inside_subshell(self):
        out, _, rc = self._build("(kiro-cli chat --agent ${AGENT})", model="sonnet-4")
        assert rc == 0
        assert out.endswith("--model sonnet-4)")

    def test_resume_id_and_model_together(self):
        out, _, rc = self._build("(kiro-cli chat --agent ${AGENT})",
                                 resume_id="abc12345", model="opus-5")
        assert rc == 0
        assert "--resume-id abc12345" in out and out.endswith("--model opus-5)")

    def test_invalid_resume_id_rejected(self):
        """Shell metacharacters in resume_id: warning, no injection."""
        out, err, rc = self._build("(kiro-cli chat --agent ${AGENT})", resume_id="; rm -rf /")
        assert rc == 0
        assert "--resume-id" not in out
        assert "Warning" in err or "invalid" in err.lower()

    def test_non_subshell_command(self):
        out, _, rc = self._build("kiro-cli chat --agent ${AGENT}",
                                 resume_id="abc12345", model="sonnet-4")
        assert rc == 0
        assert out.endswith("--model sonnet-4") and "--resume-id abc12345" in out

    def test_builder_does_not_touch_home_kiro(self, tmp_path):
        """build_launch_command writes no file (no global config copy)."""
        home = tmp_path / "home"
        (home / ".kiro" / "agents").mkdir(parents=True)
        global_cfg = home / ".kiro" / "agents" / "NeptuneMemory.json"
        global_cfg.write_text("{}")
        script = f"""
source {LIB_LAUNCH_COMMAND}
build_launch_command '(kiro-cli chat --agent ${{AGENT}})' 'NM' '' ''
"""
        _, _, rc = _run_bash(script, env={"HOME": str(home)})
        assert rc == 0
        assert global_cfg.read_text() == "{}"


# ── T-SESS-13: write_launch_state (session-id required, agent-iri best effort)

class TestWriteLaunchState:
    """T-SESS-13 unit level: every tmux launch path calls write_launch_state
    DIR WORKSPACE LABEL before build_launch_command. It writes the entry's
    session_id to DIR/neptune-memory-state/session-id; a missing entry or
    session_id returns 1 and the caller launches nothing. agent-iri failure
    warns and never blocks."""

    LAUNCH = "echo LAUNCHED"

    def _run(self, d, ws_path, label, env=None):
        script = f"""
source {LIB_LAUNCH_COMMAND}
write_launch_state '{d}' '{ws_path}' '{label}' || exit 1
{self.LAUNCH}
"""
        return _run_bash(script, env=env)

    @staticmethod
    def _state(d, name="session-id"):
        return Path(d) / "neptune-memory-state" / name

    def _entry(self, d, **extra):
        e = {"id": "W1", "label": "TestAgent", "directory": str(d), "command": "kiro"}
        e.update(extra)
        return e

    def test_session_file_written_from_entry(self, tmp_path):
        d = tmp_path / "agent"
        d.mkdir()
        ws, _ = _make_workspace(tmp_path, [self._entry(
            d, session_id="session/s-ab12cd34ef56", agent_iri="actor/AG-0123abcd")])
        out, err, rc = self._run(d, ws, "TestAgent")
        assert rc == 0, err
        assert "LAUNCHED" in out
        assert self._state(d).read_text() == "session/s-ab12cd34ef56\n"
        assert self._state(d, "agent-iri").read_text().strip() == "actor/AG-0123abcd"
        assert oct(self._state(d).stat().st_mode & 0o777) == "0o600"
        assert oct(self._state(d).parent.stat().st_mode & 0o777) == "0o700"

    def test_rewrites_stale_file(self, tmp_path):
        d = tmp_path / "agent"
        d.mkdir()
        ws, _ = _make_workspace(tmp_path, [self._entry(d, session_id="session/s-ab12cd34ef56")])
        from neptune_memory.session_identity import write_session_file
        write_session_file(d, "session/s-0dd0dd0dd0dd")
        _, err, rc = self._run(d, ws, "TestAgent")
        assert rc == 0, err
        assert self._state(d).read_text().strip() == "session/s-ab12cd34ef56"

    def test_missing_entry_returns_1_no_launch(self, tmp_path):
        d = tmp_path / "agent"
        d.mkdir()
        ws, _ = _make_workspace(tmp_path, [self._entry(d, session_id="session/s-ab12cd34ef56")])
        out, err, rc = self._run(d, ws, "NoSuchLabel")
        assert rc == 1
        assert "LAUNCHED" not in out
        assert "not launching" in err
        assert not self._state(d).exists()

    def test_missing_session_id_returns_1_no_launch(self, tmp_path):
        d = tmp_path / "agent"
        d.mkdir()
        ws, _ = _make_workspace(tmp_path, [self._entry(d)])
        out, err, rc = self._run(d, ws, "TestAgent")
        assert rc == 1
        assert "LAUNCHED" not in out
        assert not self._state(d).exists()

    def test_malformed_session_id_returns_1_no_launch(self, tmp_path):
        d = tmp_path / "agent"
        d.mkdir()
        ws, _ = _make_workspace(tmp_path, [self._entry(d, session_id="session/s-existing")])
        out, _, rc = self._run(d, ws, "TestAgent")
        assert rc == 1 and "LAUNCHED" not in out
        assert not self._state(d).exists()

    def test_stray_env_var_does_not_supply_session(self, tmp_path):
        d = tmp_path / "agent"
        d.mkdir()
        ws, _ = _make_workspace(tmp_path, [self._entry(d)])
        out, _, rc = self._run(d, ws, "TestAgent",
                               env={"NEPTUNE_MEMORY_SESSION_ID": "session/s-ab12cd34ef56"})
        assert rc == 1 and "LAUNCHED" not in out
        assert not self._state(d).exists()

    def test_agent_iri_failure_does_not_block(self, tmp_path):
        """agent-iri cannot be written (its path is a directory): warning,
        session file still written, launch proceeds."""
        d = tmp_path / "agent"
        d.mkdir()
        (d / "neptune-memory-state" / "agent-iri").mkdir(parents=True)
        (d / "neptune-memory-state").chmod(0o700)
        ws, _ = _make_workspace(tmp_path, [self._entry(
            d, session_id="session/s-ab12cd34ef56", agent_iri="actor/AG-0123abcd")])
        out, err, rc = self._run(d, ws, "TestAgent")
        assert rc == 0, err
        assert "LAUNCHED" in out
        assert "agent-iri" in err
        assert self._state(d).read_text().strip() == "session/s-ab12cd34ef56"

    def test_agent_iri_absent_does_not_block(self, tmp_path):
        d = tmp_path / "agent"
        d.mkdir()
        ws, _ = _make_workspace(tmp_path, [self._entry(d, session_id="session/s-ab12cd34ef56")])
        out, err, rc = self._run(d, ws, "TestAgent")
        assert rc == 0, err
        assert "LAUNCHED" in out
        assert not self._state(d, "agent-iri").exists()

    def test_nm_run_state_missing_returns_1(self, tmp_path):
        """No nm-run-state beside the lib nor installed: refuse to launch."""
        lib = tmp_path / "lib" / "lib-launch-command.sh"
        lib.parent.mkdir()
        lib.write_text(LIB_LAUNCH_COMMAND.read_text())
        d = tmp_path / "agent"
        d.mkdir()
        ws, _ = _make_workspace(tmp_path, [self._entry(d, session_id="session/s-ab12cd34ef56")])
        home = tmp_path / "home"
        home.mkdir()
        script = f"""
source {lib}
write_launch_state '{d}' '{ws}' 'TestAgent' || exit 1
echo LAUNCHED
"""
        out, err, rc = _run_bash(script, env={"HOME": str(home)})
        assert rc == 1 and "LAUNCHED" not in out
        assert "nm-run-state not found" in err


# ── T-SESS-13: every tmux launch path uses the shared helpers ─────────

_LAUNCH_PATHS = ["tmux-window-create", "tmux-agent-start", "tmux-setup-v3.sh"]


class TestEachPathUsesSharedHelpers:
    """T-SESS-13 (static): each tmux path that starts kiro sources the lib,
    calls write_launch_state, builds with the 4-arg builder and exports no
    session."""

    @pytest.mark.parametrize("name", _LAUNCH_PATHS)
    def test_calls_write_launch_state(self, name):
        src = (BIN_TMUX / name).read_text()
        assert "lib-launch-command.sh" in src
        assert "write_launch_state" in src, f"{name} does not write the run-dir state"

    @pytest.mark.parametrize("name", _LAUNCH_PATHS + ["tmux-dispatch-task", "lib-launch-command.sh"])
    def test_no_session_export(self, name):
        code = [ln for ln in (BIN_TMUX / name).read_text().splitlines()
                if not ln.lstrip().startswith("#")]
        assert not any("NEPTUNE_MEMORY_SESSION_ID" in ln for ln in code), name

    @pytest.mark.parametrize("name", _LAUNCH_PATHS)
    def test_builder_called_with_four_args(self, name):
        for ln in (BIN_TMUX / name).read_text().splitlines():
            m = re.search(r"build_launch_command\s+([^)]*)", ln)
            if not m or ln.lstrip().startswith("#"):
                continue
            args = re.findall(r'"[^"]*"|\'[^\']*\'|\S+', m.group(1))
            assert len(args) == 4, f"{name}: {ln.strip()}"


# ── T-UNIT-13 extension: ensure_entry_session_id concurrent minting ───

class TestEnsureEntrySessionIdConcurrentMinting:
    """T-UNIT-13 (concurrent minting): 8 concurrent launches of the same
    workspace entry with no stored id → exactly one id is minted under
    the workspace.json flock; all 8 end up with the same value.
    """

    @requires_flock
    def test_single_mint_when_absent(self, tmp_path):
        """Missing session_id → minted once."""
        entry = {
            "id": "W1", "label": "TestAgent", "title": "TestAgent",
            "directory": str(tmp_path / "d"), "command": "kiro", "group": "cold",
        }
        ws_path, lock_path = _make_workspace(tmp_path, [entry])

        script = f"""
source {LIB_LAUNCH_COMMAND}
ensure_entry_session_id '{ws_path}' '{lock_path}' 'TestAgent'
"""
        _, err, rc = _run_bash(script)
        assert rc == 0, f"stderr: {err}"

        ws = json.loads(Path(ws_path).read_text())
        sid = ws["windows"][0].get("session_id", "")
        assert re.match(r"^session/s-[0-9a-f]{12}$", sid), f"bad id: {sid}"

    def test_idempotent_when_present(self, tmp_path):
        """Existing session_id → unchanged."""
        entry = {
            "id": "W1", "label": "TestAgent", "title": "TestAgent",
            "directory": str(tmp_path / "d"), "command": "kiro", "group": "cold",
            "session_id": "session/s-e1157000",
        }
        ws_path, lock_path = _make_workspace(tmp_path, [entry])

        script = f"""
source {LIB_LAUNCH_COMMAND}
ensure_entry_session_id '{ws_path}' '{lock_path}' 'TestAgent'
"""
        _, _, rc = _run_bash(script)
        assert rc == 0

        ws = json.loads(Path(ws_path).read_text())
        assert ws["windows"][0]["session_id"] == "session/s-e1157000"

    @requires_flock
    def test_concurrent_8_launches_same_id(self, tmp_path):
        """8 concurrent ensure_entry_session_id calls → exactly one id minted,
        all reads return the same value.
        """
        entry = {
            "id": "W1", "label": "TestAgent", "title": "TestAgent",
            "directory": str(tmp_path / "d"), "command": "kiro", "group": "cold",
        }
        ws_path, lock_path = _make_workspace(tmp_path, [entry])

        results = [None] * 8
        errors = [None] * 8

        def worker(idx):
            script = f"""
source {LIB_LAUNCH_COMMAND}
ensure_entry_session_id '{ws_path}' '{lock_path}' 'TestAgent'
read_entry_session_id '{ws_path}' 'TestAgent'
"""
            try:
                out, err, rc = _run_bash(script)
                if rc != 0:
                    errors[idx] = f"rc={rc}, stderr={err}"
                else:
                    results[idx] = out.strip()
            except Exception as e:
                errors[idx] = str(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        for i, err in enumerate(errors):
            assert err is None, f"worker {i} failed: {err}"

        # All must return the same session_id
        ids = set(results)
        assert len(ids) == 1, f"expected one id, got {ids}"
        sid = ids.pop()
        assert re.match(r"^session/s-[0-9a-f]{12}$", sid), f"bad id: {sid}"

        # workspace.json has exactly that id
        ws = json.loads(Path(ws_path).read_text())
        assert ws["windows"][0]["session_id"] == sid

    @requires_flock
    def test_preserves_other_fields(self, tmp_path):
        """Minting session_id doesn't clobber other entry fields."""
        entry = {
            "id": "W1", "label": "TestAgent", "title": "My Title",
            "directory": "~/mydir", "command": "kiro", "group": "ddl",
            "agent": "CustomAgent", "resume_id": "deadbeef-1234",
        }
        ws_path, lock_path = _make_workspace(tmp_path, [entry])

        script = f"""
source {LIB_LAUNCH_COMMAND}
ensure_entry_session_id '{ws_path}' '{lock_path}' 'TestAgent'
"""
        _, _, rc = _run_bash(script)
        assert rc == 0

        ws = json.loads(Path(ws_path).read_text())
        w = ws["windows"][0]
        assert w["title"] == "My Title"
        assert w["directory"] == "~/mydir"
        assert w["agent"] == "CustomAgent"
        assert w["resume_id"] == "deadbeef-1234"
        assert w["group"] == "ddl"
        assert re.match(r"^session/s-[0-9a-f]{12}$", w["session_id"])

    @requires_flock
    def test_no_two_entries_share_id(self, tmp_path):
        """Minting for two different entries produces different ids."""
        entries = [
            {"id": "W1", "label": "Agent1", "title": "A1",
             "directory": str(tmp_path / "d1"), "command": "kiro", "group": "cold"},
            {"id": "W2", "label": "Agent2", "title": "A2",
             "directory": str(tmp_path / "d2"), "command": "kiro", "group": "cold"},
        ]
        ws_path, lock_path = _make_workspace(tmp_path, entries)

        script = f"""
source {LIB_LAUNCH_COMMAND}
ensure_entry_session_id '{ws_path}' '{lock_path}' 'Agent1'
ensure_entry_session_id '{ws_path}' '{lock_path}' 'Agent2'
"""
        _, _, rc = _run_bash(script)
        assert rc == 0

        ws = json.loads(Path(ws_path).read_text())
        id1 = ws["windows"][0]["session_id"]
        id2 = ws["windows"][1]["session_id"]
        assert id1 != id2, f"two entries share the same id: {id1}"


# ── read_entry_session_id ─────────────────────────────────────────────

class TestReadEntrySessionId:
    """read_entry_session_id returns the session_id for the given label."""

    def test_reads_existing(self, tmp_path):
        entry = {
            "id": "W1", "label": "TestAgent", "title": "T",
            "directory": "~", "command": "kiro", "group": "cold",
            "session_id": "session/s-ab12cd34",
        }
        ws_path, _ = _make_workspace(tmp_path, [entry])

        script = f"""
source {LIB_LAUNCH_COMMAND}
read_entry_session_id '{ws_path}' 'TestAgent'
"""
        out, _, rc = _run_bash(script)
        assert rc == 0
        assert out.strip() == "session/s-ab12cd34"

    def test_empty_when_absent(self, tmp_path):
        entry = {
            "id": "W1", "label": "TestAgent", "title": "T",
            "directory": "~", "command": "kiro", "group": "cold",
        }
        ws_path, _ = _make_workspace(tmp_path, [entry])

        script = f"""
source {LIB_LAUNCH_COMMAND}
read_entry_session_id '{ws_path}' 'TestAgent'
"""
        out, _, rc = _run_bash(script)
        assert rc == 0
        assert out.strip() == ""

    def test_wrong_label_returns_empty(self, tmp_path):
        entry = {
            "id": "W1", "label": "OtherAgent", "title": "T",
            "directory": "~", "command": "kiro", "group": "cold",
            "session_id": "session/s-ab12cd34",
        }
        ws_path, _ = _make_workspace(tmp_path, [entry])

        script = f"""
source {LIB_LAUNCH_COMMAND}
read_entry_session_id '{ws_path}' 'TestAgent'
"""
        out, _, rc = _run_bash(script)
        assert rc == 0
        assert out.strip() == ""


class TestEnsureEntrySessionIdFailure:
    """AutoSDE r9: a mint failure is reported, releases the lock and does not
    abort a set -e caller; write_launch_state stays the launch gate."""

    @requires_flock
    def test_corrupt_workspace_warns_and_continues(self, tmp_path):
        ws_path = tmp_path / "workspace.json"
        ws_path.write_text("{not json")
        lock_path = tmp_path / "workspace.json.lock"
        script = f"""
set -euo pipefail
source {LIB_LAUNCH_COMMAND}
ensure_entry_session_id '{ws_path}' '{lock_path}' 'TestAgent'
flock -n 7 7>'{lock_path}' && echo LOCK_FREE
echo AFTER
"""
        out, err, rc = _run_bash(script)
        assert rc == 0, err
        assert "AFTER" in out and "LOCK_FREE" in out
        assert "session_id not minted for 'TestAgent'" in err
        assert ws_path.read_text() == "{not json"


class TestAgentNameRuleBeforeSideEffects:
    """AutoSDE r10: tmux-window-create and tmux-agent-start apply the launch
    builder's agent-name rule (valid_agent_name) before any window or
    workspace.json write. A '/' name that the old callers accepted is now
    refused up front, leaving workspace.json byte-identical."""

    BAD = ["team/agent", "../x", "a..b", "-lead"]

    def _env(self, tmp_path, ws_path):
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env.update(HOME=str(tmp_path), NEPTUNE_MEMORY_WORKSPACE=str(ws_path),
                   TMUX_TMPDIR=str(tmp_path / "tmux"))  # never the user's server
        (tmp_path / "tmux").mkdir(exist_ok=True)
        return env

    def test_builder_and_rule_agree(self):
        for name in self.BAD:
            _, err, rc = _run_bash(f"source {LIB_LAUNCH_COMMAND}\n"
                                   f"build_launch_command 'kiro --agent ${{AGENT}}' '{name}'")
            assert rc != 0, name
        out, _, rc = _run_bash(f"source {LIB_LAUNCH_COMMAND}\n"
                               "valid_agent_name NeptuneMemory && echo OK")
        assert rc == 0 and "OK" in out

    @pytest.mark.parametrize("name", BAD)
    def test_window_create_refuses_before_writing(self, tmp_path, name):
        ws_path = Path(_make_workspace(tmp_path, [])[0])
        before = ws_path.read_bytes()
        r = subprocess.run([str(BIN_TMUX / "tmux-window-create"), "--label", "NewAgent",
                            "--dir", str(tmp_path), "--agent", name],
                           capture_output=True, text=True, timeout=30,
                           env=self._env(tmp_path, ws_path))
        assert r.returncode != 0
        assert "not a valid agent name" in r.stderr, r.stderr
        assert ws_path.read_bytes() == before

    @pytest.mark.parametrize("name", BAD)
    @requires_flock
    def test_agent_start_refuses_before_writing(self, tmp_path, name):
        entry = {"id": "W1", "label": "TestAgent", "title": "T", "directory": str(tmp_path),
                 "command": "kiro", "group": "cold", "agent": name}
        ws_path = Path(_make_workspace(tmp_path, [entry])[0])
        before = ws_path.read_bytes()
        env = self._env(tmp_path, ws_path)
        env["TMUX_BELL_SESSION"] = "work"
        # tmux-agent-start only launches into a pane at a shell prompt; root's
        # default bash prompt ends in '#' (Fargate). An inherited PS1 did not
        # reach the pane's shell there (r14 IT), so the shell reads an rc file
        # that sets a '$ ' prompt.
        rc = tmp_path / "pane.bashrc"
        rc.write_text("PS1='$ '\n")
        # A throwaway server under the temp TMUX_TMPDIR holding the window.
        subprocess.run(["tmux", "new-session", "-d", "-s", "work", "-n", "TestAgent",
                        f"bash --noprofile --rcfile {rc} -i"],  # empty HOME: no zsh wizard
                       env=env, check=True, timeout=30)
        for _ in range(50):  # until the prompt is drawn
            out = subprocess.run(["tmux", "capture-pane", "-p", "-t", "work:=TestAgent"],
                                 capture_output=True, text=True, env=env).stdout
            if out.rstrip().endswith("$"):
                break
            time.sleep(0.2)
        try:
            r = subprocess.run([str(BIN_TMUX / "tmux-agent-start"), "TestAgent"],
                               capture_output=True, text=True, timeout=30, env=env)
            pane = subprocess.run(["tmux", "capture-pane", "-p", "-t", "work:=TestAgent"],
                                  capture_output=True, text=True, env=env).stdout
        finally:
            subprocess.run(["tmux", "kill-server"], env=env, timeout=30)
        assert "kiro" not in pane, "nothing may be sent to the window"
        assert r.returncode != 0
        assert "is not valid" in r.stderr, r.stderr
        assert ws_path.read_bytes() == before


class TestEnsureEntrySessionIdBoundedLock:
    """AutoSDE r11: a held workspace lock does not stall the launch forever;
    the mint is skipped with a warning and fd 8 is closed."""

    @requires_flock
    def test_busy_lock_times_out_and_continues(self, tmp_path):
        ws_path, _ = _make_workspace(tmp_path, [{"id": "W1", "label": "TestAgent",
                                                 "title": "T", "directory": "~",
                                                 "command": "kiro", "group": "cold"}])
        lock_path = tmp_path / "workspace.json.lock"
        holder = subprocess.Popen(["flock", str(lock_path), "sleep", "30"])
        try:
            time.sleep(0.5)
            t0 = time.time()
            out, err, rc = _run_bash(f"""
source {LIB_LAUNCH_COMMAND}
ensure_entry_session_id '{ws_path}' '{lock_path}' 'TestAgent'
[ -e /proc/$$/fd/8 ] && echo FD8_OPEN || echo FD8_CLOSED
""")
            took = time.time() - t0
        finally:
            holder.kill()
        assert rc == 0, err
        assert "workspace lock busy" in err
        assert "FD8_CLOSED" in out
        assert took < 25
        assert "session_id" not in Path(ws_path).read_text()


def test_every_sourcing_launcher_sets_strict_mode():
    """lib-launch-command.sh carries no set flags; each launcher that sources
    it must run under set -euo pipefail before sourcing. Only scripts (a
    shebang first line) are launchers: bin/tmux/README.md names the library
    too and is not one."""
    srcs = [p for p in BIN_TMUX.iterdir() if p.is_file() and p.name != "lib-launch-command.sh"
            and p.read_text(errors="replace").startswith("#!")
            and "lib-launch-command.sh" in p.read_text(errors="replace")
            and not p.name.startswith("test-")]
    assert {p.name for p in srcs} >= {"tmux-window-create", "tmux-agent-start",
                                      "tmux-setup-v3.sh", "tmux-dispatch-task"}
    for p in srcs:
        t = p.read_text()
        i = t.find("set -euo pipefail")
        assert 0 <= i < t.index("lib-launch-command.sh", t.index("\n")), p.name


# ── The deploy step a create runs when it does not launch ──

class TestDeployCommandFromTemplate:
    """deploy_command_from_template keeps the template through bin/setup and
    drops the kiro-cli launch after it."""

    def _deploy(self, template):
        out, err, rc = _run_bash(
            f'source "{LIB_LAUNCH_COMMAND}"; deploy_command_from_template "$T"',
            env={"T": template})
        assert rc == 0, err
        return out.strip()

    def test_fleet_template_subshell(self):
        t = ("(creds update --once && export NEPTUNE_GRAPH_ID=g-x A=$HOME/b"
             " && python3 ~/src/NeptuneMemory/bin/setup && kiro-cli chat --agent ${AGENT}"
             " --trust-all-tools)")
        assert self._deploy(t) == ("(creds update --once && export NEPTUNE_GRAPH_ID=g-x"
                                   " A=$HOME/b && python3 ~/src/NeptuneMemory/bin/setup)")

    def test_setup_with_args_kept(self):
        assert self._deploy("python3 /x/bin/setup --no-supervisor && kiro-cli chat") \
            == "python3 /x/bin/setup --no-supervisor"

    def test_setup_last_step(self):
        assert self._deploy("(export A=1 && python3 /x/bin/setup)") == "(export A=1 && python3 /x/bin/setup)"

    def test_no_setup_step_is_empty(self):
        assert self._deploy("echo kiro") == ""
        assert self._deploy("exec env -u KIRO_HOME kiro-cli chat --v3") == ""

    def test_never_includes_the_launch(self):
        for t in ("(a && python3 /x/bin/setup && kiro-cli chat)",
                  "python3 /x/bin/setup; kiro-cli chat",
                  "python3 /x/bin/setup || true; kiro-cli chat",
                  "python3 /x/bin/setup & kiro-cli chat",
                  "python3 /x/bin/setup\nkiro-cli chat"):
            assert "kiro-cli" not in self._deploy(t), t

    def _refused(self, template):
        out, err, rc = _run_bash(
            f'source "{LIB_LAUNCH_COMMAND}"; deploy_command_from_template "$T"',
            env={"T": template})
        return rc != 0 and out.strip() == "", err

    def test_launch_before_setup_is_refused(self):
        ok, err = self._refused("kiro-cli chat --agent X; python3 /x/bin/setup")
        assert ok and "before or inside" in err

    def test_quoted_separator_is_refused_not_cut(self):
        ok, err = self._refused('python3 /x/bin/setup --note "a && b" && kiro-cli chat')
        assert ok and "cannot cut" in err

    def test_open_brace_group_is_refused(self):
        ok, err = self._refused("{ export A=1 && python3 /x/bin/setup; } && kiro-cli chat")
        assert ok and "unbalanced" in err

    def test_piped_setup_is_refused_not_truncated(self):
        ok, err = self._refused("python3 /x/bin/setup 2>&1 | tee /tmp/l && kiro-cli chat")
        assert ok and "piped" in err

    def test_quoted_paren_is_not_a_subshell(self):
        assert self._deploy('python3 /x/bin/setup --msg "(hi" && kiro-cli chat') \
            == 'python3 /x/bin/setup --msg "(hi"'

    def test_setup_lookalike_paths_are_not_the_setup_step(self):
        assert self._deploy("python3 /x/bin/setup-tools/run && kiro-cli chat") == ""
        assert self._deploy("python3 /x/bin/setup.py && kiro-cli chat") == ""

    def test_redirections_are_not_separators(self):
        assert self._deploy("python3 /x/bin/setup >/tmp/l 2>&1 && kiro-cli chat") \
            == "python3 /x/bin/setup >/tmp/l 2>&1"
        assert self._deploy("python3 /x/bin/setup >&2 && kiro-cli chat") == "python3 /x/bin/setup >&2"
        assert self._deploy("python3 /x/bin/setup &>/tmp/l; kiro-cli chat") == "python3 /x/bin/setup &>/tmp/l"

    def test_separator_right_after_setup(self):
        assert self._deploy("python3 /x/bin/setup&&kiro-cli chat") == "python3 /x/bin/setup"
        assert self._deploy("(python3 /x/bin/setup;kiro-cli chat)") == "(python3 /x/bin/setup)"

    def test_quoted_setup_mention_is_refused_not_cut(self):
        # A quoted "bin/setup" before the real step must not become the cut
        # (it used to return the echo and drop the setup step; AutoSDE).
        ok, err = self._refused('echo "see bin/setup notes" && python3 /x/bin/setup && kiro-cli chat')
        assert ok and "quoted" in err

    def test_relative_setup_token_is_the_step(self):
        assert self._deploy("cd /x && ./bin/setup && kiro-cli chat") == "cd /x && ./bin/setup"
        assert self._deploy("cd /x && bin/setup && kiro-cli chat") == "cd /x && bin/setup"

    def test_real_fleet_template(self):
        t = ("(~/bin/creds update --profile neptune-memory --account=123456789012"
             " --provider=example --role=NeptuneMemory --once && export NEPTUNE_MEMORY_AWS_PROFILE=neptune-memory"
             " NEPTUNE_MEMORY_BELL=$HOME/bin/tmux-bell NEPTUNE_GRAPH_ID=g-000000000000"
             " NEPTUNE_MEMORY_AGENT_NAME=kiro-cli/example && python3 ~/src/NeptuneMemory-review/bin/setup"
             " && kiro-cli chat --agent ${AGENT} --require-mcp-startup --trust-all-tools --model claude-opus-5.5"
             " --effort low)")
        d = self._deploy(t)
        assert d.startswith("(~/bin/creds update")
        assert d.endswith("python3 ~/src/NeptuneMemory-review/bin/setup)")
        assert "kiro-cli chat" not in d and "--effort" not in d
