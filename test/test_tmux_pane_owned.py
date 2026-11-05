# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""owned_pane(): a hook only owns the tmux pane its own agent session runs in.

Process trees below are the real shapes observed on a fleet host (2026-10-12,
kiro-cli 2.29.1):

- interactive agent (kas engine, sandbox-wrapped):
    pane zsh → kiro-cli → wrapper → kiro-cli → kiro-cli-chat chat → node → hook
- pool worker started by worker-supervisor (TMUX_PANE inherited from the
  pane the supervisor was launched in):
    supervisor → kiro-cli-chat chat --no-interactive → kiro-cli-chat acp → hook
- headless kiro-cli run started from an agent's shell tool:
    pane zsh → … → kiro-cli-chat chat → node → zsh → kiro-cli-chat chat
      --no-interactive → kiro-cli-chat acp → hook
"""
import os
import pytest
import sys
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import neptune_memory.tmux_pane as tp  # noqa: E402

PANE, PANE_PID = "%57", 100
# argv[1] of the kiro-cli V3 kas engine, which launches hooks (observed live)
KAS = "/home/u/.local/share/kiro-cli/kas/2.27.1-c1e7/index.js"


def _run(tree, self_pid=1, pane=PANE, pane_pid=PANE_PID, tmux_rc=0, strict=False, tmux_raises=False):
    """tree: {pid: (ppid, comm, arg1)}; unknown pids read as unreadable."""
    def pac(pid, proc_root=None, ps_run=None):
        t = tree.get(pid)
        return (t[0], t[1]) if t else (0, "")

    def sub(pid, prog, proc_root=None, ps_run=None):
        t = tree.get(pid)
        return t[2] if t else ""

    def av(pid, proc_root=None, ps_run=None):
        t = tree.get(pid)
        return [t[1], t[2]] if t else []

    tmux = MagicMock(returncode=tmux_rc, stdout=f"{pane_pid}\n" if pane_pid != "" else "")
    run_patch = (patch.object(tp.subprocess, "run", side_effect=OSError("tmux gone"))
                 if tmux_raises else patch.object(tp.subprocess, "run", return_value=tmux))
    with patch.object(tp, "resolve_pane", return_value=pane), \
         patch("neptune_memory.procinfo.parent_and_comm", pac), \
         patch("neptune_memory.procinfo.subcommand", sub), \
         patch("neptune_memory.procinfo.argv", av), \
         run_patch, \
         patch.object(tp.os, "getpid", return_value=self_pid):
        return tp.owned_pane(strict=strict)


INTERACTIVE = {
    1: (2, "python3", "hooks/stop"),
    2: (3, "node", KAS),
    3: (4, "kiro-cli-chat", "chat"),
    4: (5, "kiro-cli", "chat"),
    5: (6, "wrapper", "sandbox"),
    6: (PANE_PID, "kiro-cli", "chat"),
    PANE_PID: (90, "zsh", ""),
    90: (1, "tmux: server", ""),
}


def test_interactive_agent_owns_its_pane():
    assert _run(INTERACTIVE) == PANE


def test_v2_engine_chat_plus_acp_is_one_session():
    """chat + acp backend (the old '2 kiro-cli-chat' main agent) is ONE session."""
    tree = {
        1: (2, "python3", "hooks/stop"),
        2: (3, "kiro-cli-chat", "acp"),
        3: (PANE_PID, "kiro-cli-chat", "chat"),
        PANE_PID: (90, "zsh", ""),
        90: (1, "tmux: server", ""),
    }
    assert _run(tree) == PANE


def test_pool_worker_with_inherited_tmux_pane_owns_nothing():
    """The dogwood/trident bell bursts: a supervisor-launched worker is not a
    descendant of the pane whose TMUX_PANE it inherited."""
    tree = {
        1: (2, "python3", "hooks/stop"),
        2: (3, "kiro-cli-chat", "acp"),
        3: (4, "kiro-cli-chat", "chat"),
        4: (5, "python", "bin/worker-supervisor"),
        5: (1, "systemd", ""),
    }
    assert _run(tree) == ""


def test_headless_run_nested_in_agent_shell_owns_nothing():
    tree = {
        1: (2, "python3", "hooks/stop"),
        2: (3, "kiro-cli-chat", "acp"),
        3: (4, "kiro-cli-chat", "chat"),      # nested --no-interactive session
        4: (5, "zsh", "-c"),                  # the agent's shell tool
        5: (6, "node", KAS),
        6: (7, "kiro-cli-chat", "chat"),      # the pane's own agent
        7: (PANE_PID, "kiro-cli", "chat"),
        PANE_PID: (90, "zsh", ""),
        90: (1, "tmux: server", ""),
    }
    assert _run(tree) == ""


def test_claude_in_pane_owns_it():
    tree = {
        1: (2, "python3", "hooks/stop"),
        2: (PANE_PID, "claude", ""),
        PANE_PID: (90, "zsh", ""),
        90: (1, "tmux: server", ""),
    }
    assert _run(tree) == PANE


def test_claude_through_a_wrapper_launcher_owns_its_pane():
    """A wrapper launcher runs three nested claude processes for one
    session (seen on a dev desktop, 2026-10-14)."""
    tree = {
        1: (2, "python3", "hooks/stop"),
        2: (3, "claude", ""),
        3: (4, "claude", ""),
        4: (PANE_PID, "claude", ""),
        PANE_PID: (90, "zsh", ""),
        90: (1, "tmux: server", ""),
    }
    assert _run(tree) == PANE


def test_headless_claude_from_a_claude_shell_owns_nothing():
    """claude -p started from a Claude Code session's shell tool: two
    sessions between hook and pane, so it rings nobody's window."""
    tree = {
        1: (2, "python3", "hooks/stop"),
        2: (3, "claude", ""),
        3: (4, "zsh", ""),
        4: (5, "claude", ""),
        5: (6, "claude", ""),
        6: (PANE_PID, "claude", ""),
        PANE_PID: (90, "zsh", ""),
        90: (1, "tmux: server", ""),
    }
    assert _run(tree) == ""


def test_agent_run_directly_as_pane_process():
    """Pane started with the agent as its command: pane_pid IS the session."""
    tree = {
        1: (2, "python3", "hooks/stop"),
        2: (PANE_PID, "node", KAS),
        PANE_PID: (90, "kiro-cli-chat", "chat"),
        90: (1, "tmux: server", ""),
    }
    assert _run(tree) == PANE


def test_no_pane_resolved():
    assert _run(INTERACTIVE, pane="") == ""


def test_dead_pane_owns_nothing():
    """Inherited TMUX_PANE of a pane that no longer exists."""
    assert _run(INTERACTIVE, pane_pid="") == ""


def test_unreadable_ancestry_keeps_old_behavior():
    """No procfs/ps answer at all: fall back to resolve_pane() rather than
    silently dropping every bell."""
    assert _run({}) == PANE


def test_mid_walk_read_failure_fails_open():
    """A transient read failure part-way up (e.g. ps under fork pressure on
    macOS) falls back to resolve_pane() like a first-hop failure, instead of
    dropping a legitimate bell."""
    tree = {k: v for k, v in INTERACTIVE.items() if k != 4}  # hop 4 unreadable
    assert _run(tree) == PANE


def test_walk_reaching_init_without_pane_owns_nothing():
    """Fully readable ancestry that ends at init without meeting the pane is a
    definite 'not mine' — still rings nothing (unchanged by the fail-open)."""
    tree = {
        1: (2, "python3", "hooks/stop"),
        2: (3, "kiro-cli-chat", "chat"),
        3: (1, "systemd", ""),
    }
    assert _run(tree) == ""


def test_tmux_unreachable_fails_open():
    """tmux itself failed (rc!=0, no output): fail open like an unreadable
    hop instead of dropping the bell."""
    assert _run(INTERACTIVE, pane_pid="", tmux_rc=1) == PANE


# ── strict=True (Slack bridge): every unproven path owns nothing ───────────
@pytest.mark.parametrize("case", ["unreadable", "mid_walk", "tmux_rc", "tmux_raises"])
def test_strict_fails_closed_where_default_fails_open(case):
    kw = {"unreadable": dict(tree={}),
          "mid_walk": dict(tree={k: v for k, v in INTERACTIVE.items() if k != 4}),
          "tmux_rc": dict(tree=INTERACTIVE, pane_pid="", tmux_rc=1),
          "tmux_raises": dict(tree=INTERACTIVE, tmux_raises=True)}[case]
    assert _run(**kw) == PANE            # bells: unchanged, fail open
    assert _run(**kw, strict=True) == ""  # bridge: fail closed


def test_strict_still_owns_a_proven_pane():
    assert _run(INTERACTIVE, strict=True) == PANE


# ── Turn owner (claim_turn / owns_turn) ─────────────────────────
# Agents spawn hooks directly from their engine, so a turn's userPromptSubmit
# and Stop share one parent PID (observed live: kas node 3421020 for both on
# 2.30; kiro-cli-chat 1446808 for both on 2.31). A hook script run by a tool
# subprocess has that subprocess as parent, whatever it is called (zsh, bash,
# sh, python): the bellfire S9 pytest of hooks/stop rang its agent's window
# 14 times in 20 s under the old ancestry-only check.

class FakePane:
    """A pane option store standing in for tmux show-option/set-option -p."""
    def __init__(self, value=None):
        self.value = value

    def run(self, cmd, **kw):
        if cmd[:2] == ["tmux", "show-option"]:
            if self.value is None:
                return MagicMock(returncode=0, stdout="")
            return MagicMock(returncode=0, stdout=self.value + "\n")
        if cmd[:2] == ["tmux", "set-option"]:
            self.value = cmd[-1]
            return MagicMock(returncode=0, stdout="")
        raise AssertionError(cmd)


ENGINE, ENGINE_START = 3421020, "777"
STARTS = {ENGINE: ENGINE_START, 5000: "900", 6000: "901"}


def _as(pane, ppid, fn, starts=STARTS, env_pid=None, parents=None):
    """Run fn(PANE) as a hook whose parent is ppid. env_pid: the
    NEPTUNE_MEMORY_ENGINE_PID its command passes (Claude Code); parents:
    {pid: ppid} for the ancestry check of that value."""
    env = {"NEPTUNE_MEMORY_ENGINE_PID": str(env_pid)} if env_pid else {}
    with patch.object(tp.subprocess, "run", pane.run), \
         patch.object(tp.os, "getppid", return_value=ppid), \
         patch.dict(tp.os.environ, env, clear=False), \
         patch("neptune_memory.procinfo.parent_and_comm",
               lambda pid, **kw: ((parents or {}).get(pid, 0), "sh")), \
         patch.object(tp, "_start_time", lambda pid: starts.get(pid, "")):
        if not env_pid:
            tp.os.environ.pop("NEPTUNE_MEMORY_ENGINE_PID", None)
        return fn(PANE)


OWNER = f"{ENGINE}:{ENGINE_START}"


def test_prompt_then_stop_from_same_engine_owns_turn():
    pane = FakePane()
    assert _as(pane, ENGINE, tp.claim_turn) is True
    assert pane.value == OWNER
    assert _as(pane, ENGINE, tp.owns_turn) is True


def test_stop_from_tool_subprocess_does_not_own_turn():
    """Any shell or runner: the parent is not the engine (zsh, bash, sh alike)."""
    pane = FakePane(OWNER)
    for tool_parent in (5000, 6000):
        assert _as(pane, tool_parent, tp.owns_turn) is False


def test_session_switch_in_same_engine_keeps_ownership():
    """/chat new, /chat load, Claude /clear: one engine, a new session id.
    Ownership is the engine, so the pane is not locked out (review r10)."""
    pane = FakePane(OWNER + ":sess_old")       # legacy 3-field record parses too
    assert _as(pane, ENGINE, tp.claim_turn) is True
    assert pane.value == OWNER
    assert _as(pane, ENGINE, tp.owns_turn) is True


def test_reused_pid_is_not_the_recorded_engine():
    """Same PID, other start time: the recorded engine is gone (PID reused).
    Not a match -- and, the record being stale, unknown rather than False."""
    pane = FakePane(f"{ENGINE}:111")
    assert _as(pane, ENGINE, tp.owns_turn) is None


def test_dead_owner_is_unknown_not_false():
    pane = FakePane("6000:111")                # 6000 now has start time 901
    assert _as(pane, ENGINE, tp.owns_turn) is None


def test_no_start_time_never_locks_out():
    """No /proc (macOS): liveness is unprovable, so a reused PID cannot pin a
    stale record -- another engine replaces it and Stop fails open."""
    nostart = {}
    pane = FakePane("6000:")
    assert _as(pane, ENGINE, tp.owns_turn, nostart) is None
    assert _as(pane, ENGINE, tp.claim_turn, nostart) is True
    assert _as(pane, ENGINE, tp.owns_turn, nostart) is True


def test_no_record_is_unknown():
    assert _as(FakePane(), ENGINE, tp.owns_turn) is None
    assert _as(FakePane("garbage"), ENGINE, tp.owns_turn) is None


def test_tool_subprocess_prompt_does_not_take_over_live_owner():
    pane = FakePane(OWNER)
    assert _as(pane, 5000, tp.claim_turn) is False
    assert pane.value == OWNER


def test_restarted_agent_replaces_dead_owner():
    pane = FakePane(f"{ENGINE}:111")           # start time no longer matches: dead
    assert _as(pane, 6000, tp.claim_turn) is True
    assert pane.value == "6000:901"
    assert _as(pane, 6000, tp.owns_turn) is True


SH = 8000  # the short-lived sh Claude Code runs a hook command in


def test_claude_code_hook_under_sh_names_its_engine():
    """Claude Code: `<prefix> python hook || exit 1` makes sh fork Python, so
    the hook's parent is a fresh sh each time. The command passes the engine
    ($PPID of that sh) as NEPTUNE_MEMORY_ENGINE_PID."""
    pane = FakePane()
    assert _as(pane, SH, tp.claim_turn, env_pid=ENGINE, parents={SH: ENGINE}) is True
    assert pane.value == OWNER
    assert _as(pane, SH + 1, tp.owns_turn, env_pid=ENGINE, parents={SH + 1: ENGINE}) is True
    # Without the variable the record is the sh, which the next hook never matches
    pane = FakePane()
    assert _as(pane, SH, tp.claim_turn, parents={SH: ENGINE}) is True
    assert pane.value == f"{SH}:"


def test_engine_pid_not_a_parent_or_grandparent_is_ignored():
    """A deeper descendant of a hook inherits the variable: it is not the
    hook, so its own parent counts (and does not own the turn)."""
    pane = FakePane(OWNER)
    assert _as(pane, 5000, tp.owns_turn, env_pid=ENGINE, parents={5000: 6000}) is False
    assert _as(pane, 5000, tp.claim_turn, env_pid=ENGINE, parents={5000: 6000}) is False
    assert pane.value == OWNER
    for bad in ("1", "abc", "-5", "", "\u00b2", "\u0663"):  # last two: non-ASCII digits
        with patch.dict(tp.os.environ, {"NEPTUNE_MEMORY_ENGINE_PID": bad}):
            assert tp._env_engine_pid() is None


def test_real_sh_hook_command_shape_gives_the_engine():
    """The exact shape setup writes, run for real: sh -c '<prefix> python ... || exit 1'.
    The engine it names is this test process (the sh's parent)."""
    import subprocess as sp
    repo = os.path.join(os.path.dirname(__file__), "..")
    code = "from neptune_memory.tmux_pane import _engine_id; print(_engine_id()[0])"
    cmd = (f"NEPTUNE_MEMORY_ENGINE_PID=$PPID {sys.executable} -c '{code}' || exit 1")
    env = {k: v for k, v in os.environ.items() if k != "NEPTUNE_MEMORY_ENGINE_PID"}
    env["PYTHONPATH"] = os.path.abspath(repo)
    out = sp.run(["sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=30)
    assert out.returncode == 0, out.stderr
    assert int(out.stdout.strip()) == os.getpid()


def test_start_time_reads_proc_self():
    assert tp._start_time(os.getpid()).isdigit()
    assert tp._start_time(2 ** 30) == ""


def test_mark_turn_start_writes_epoch_keyed_by_nm_id(tmp_path, monkeypatch):
    """userPromptSubmit's stamp for tmux-bell-check's missed-bell backstop."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    out = {"#{@nm_id}": "W13"}
    run = lambda cmd, **k: MagicMock(returncode=0, stdout=out[cmd[-1]] + "\n")
    with patch.object(tp.subprocess, "run", run):
        tp.mark_turn_start(PANE)
    f = tmp_path / "tmux-bell" / "turn-W13"
    assert f.read_text().strip().isdigit()
    assert oct(f.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("nm_id", ["../x", ""])
def test_mark_turn_start_needs_a_valid_nm_id(tmp_path, monkeypatch, nm_id):
    """No @nm_id (or an unsafe one): no stamp. An index is not a durable key."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    out = {"#{@nm_id}": nm_id}
    run = lambda cmd, **k: MagicMock(returncode=0, stdout=out[cmd[-1]] + "\n")
    with patch.object(tp.subprocess, "run", run):
        tp.mark_turn_start(PANE)
    assert not (tmp_path / "tmux-bell").exists() or list((tmp_path / "tmux-bell").iterdir()) == []


def test_mark_turn_start_stamps_now(tmp_path, monkeypatch):
    import time
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    run = lambda cmd, **k: MagicMock(returncode=0, stdout="W13\n")
    with patch.object(tp.subprocess, "run", run):
        tp.mark_turn_start(PANE)
    assert abs(int((tmp_path / "tmux-bell" / "turn-W13").read_text()) - time.time()) < 5


def test_mark_turn_start_never_follows_a_symlink(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    d = tmp_path / "tmux-bell"; d.mkdir()
    victim = tmp_path / "victim"; victim.write_text("keep")
    (d / "turn-W13").symlink_to(victim)
    out = {"#{@nm_id}": "W13"}
    run = lambda cmd, **k: MagicMock(returncode=0, stdout=out[cmd[-1]] + "\n")
    with patch.object(tp.subprocess, "run", run):
        tp.mark_turn_start(PANE)
    assert victim.read_text() == "keep" and not (d / "turn-W13").is_symlink()
