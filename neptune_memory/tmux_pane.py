# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared tmux pane resolution for hooks.

Resolves the current pane ID from TMUX_PANE env var, falling back
to a parent PID walk through /proc when TMUX_PANE is unavailable
(kiro-cli sanitizes the environment).
"""
import os
import re
import subprocess


def resolve_pane() -> str:
    """Return the tmux pane ID (%NN) for this process, or "" if not found.

    Resolution order:
    1. TMUX_PANE env var (set by tmux for direct children)
    2. PID walk: walk the parent chain (procfs, or `ps` on macOS) up to 10 levels,
       matching against tmux list-panes output.
    """
    pane = os.environ.get("TMUX_PANE", "")
    # Validate format — tmux pane IDs are always %NN
    if pane and not re.fullmatch(r'%\d+', pane):
        pane = ""
    if pane:
        return pane

    try:
        pane_map: dict[str, str] = {}
        panes_out = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", "#{pane_pid} #{pane_id}"],
            capture_output=True, text=True, timeout=5
        ).stdout
        for line in panes_out.strip().split("\n"):
            parts = line.split()
            if len(parts) == 2:
                pane_map[parts[0]] = parts[1]

        from neptune_memory.procinfo import parent_and_comm

        pid = os.getpid()
        for _ in range(10):  # depth 7+ for kiro-cli-term→zsh→kiro-cli→wrapper→chat
            if str(pid) in pane_map:
                return pane_map[str(pid)]
            pid, _comm = parent_and_comm(pid)
            if pid <= 1:
                break
    except Exception:
        pass

    return ""


# Processes that are an agent SESSION (one per conversation). A kiro-cli-chat
# ``acp`` backend and the ``kiro-cli`` and sandbox wrappers belong to the session
# above them and are not counted. A wrapper launcher for Claude Code runs
# three nested ``claude`` processes for one session, so a run of ``claude``
# parents counts once (owned_pane).
def _is_agent_session(pid: int, comm: str) -> bool:
    if comm == "claude":
        return True
    if comm != "kiro-cli-chat":
        return False
    from neptune_memory.procinfo import subcommand
    return subcommand(pid, "kiro-cli-chat") == "chat"


# ── Turn owner: the engine that launched this pane's top-level turn ─────────
# kiro-cli spawns every hook directly from its engine process (V3: the kas
# node/bun process; V2: kiro-cli-chat), so a turn's userPromptSubmit and its
# Stop share one parent PID (observed live, kiro-cli 2.27.1/2.30/2.31). Claude
# Code runs a hook command through sh, and setup's command ends in `|| exit 1`,
# so sh forks Python and the parent is a short-lived sh: that command passes
# the engine as NEPTUNE_MEMORY_ENGINE_PID=$PPID (bin/setup
# _claude_hook_env_prefix), which _engine_id takes when it names this
# process's parent or grandparent. userPromptSubmit records that engine and its start time
# (against PID reuse) on the pane; Stop acts only when its own engine matches.
# A hook script run by a tool subprocess (pytest of hooks/stop, a script, any
# shell) has that subprocess as parent and never matches -- whatever the shell
# or launcher is called. Subagents fired neither hook live, on any version.
# The session id is deliberately not part of the decision: one engine moves
# between sessions (/chat new, /chat load, Claude /clear), and a session check
# locked such panes out. Stored as a pane option: it follows the pane through
# window swaps/moves.
_OWNER_OPT = "@nm_turn_owner"


def _start_time(pid: int) -> str:
    """Process start time (clock ticks since boot) from /proc, or "" if
    unavailable (non-Linux, exited): the record then compares PIDs only."""
    try:
        s = open(f"/proc/{pid}/stat").read()
        return s[s.rindex(")") + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        return ""


def _env_engine_pid() -> int | None:
    """NEPTUNE_MEMORY_ENGINE_PID, the engine a Claude Code hook command names
    ($PPID of the sh that runs it), when it is this process's parent or
    grandparent. Any other value (unset, malformed, or inherited by a deeper
    descendant of a hook) is ignored. A hook command copied with its prefix
    and run from Claude Code's Bash tool also passes: that tool's shell is a
    child of the engine too, the same shape as the hook's sh."""
    raw = os.environ.get("NEPTUNE_MEMORY_ENGINE_PID", "")
    if not (raw.isascii() and raw.isdigit()) or int(raw) <= 1:
        return None
    pid, parent = int(raw), os.getppid()
    if pid == parent:
        return pid
    from neptune_memory.procinfo import parent_and_comm
    return pid if parent_and_comm(parent)[0] == pid else None


def _engine_id(engine_pid: int | None = None) -> tuple[int, str]:
    ppid = engine_pid if engine_pid else (_env_engine_pid() or os.getppid())
    return ppid, _start_time(ppid)


def _read_owner(pane: str):
    try:
        r = subprocess.run(["tmux", "show-option", "-pqv", "-t", pane, _OWNER_OPT],
                           capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    parts = r.stdout.strip().split(":")
    if len(parts) < 2 or not (parts[0].isascii() and parts[0].isdigit()):
        return None
    return int(parts[0]), parts[1]


def _alive(pid: int, start: str) -> bool:
    """Is the recorded engine still running? Only provable with a start time
    (Linux): without one a reused PID is indistinguishable, so report dead
    and let the caller fail open rather than lock the pane out."""
    return bool(start) and _start_time(pid) == start


def claim_turn(pane: str, engine_pid: int | None = None) -> bool:
    """userPromptSubmit: record this hook's engine as *pane*'s turn owner.

    Returns True if this hook now owns the turn. A live recorded owner is
    replaced only by itself (a new prompt, in whatever session); a process
    that is not the recorded engine -- a tool subprocess running
    hooks/userPromptSubmit -- does not take the pane over. A dead, unprovable
    or absent owner is replaced: that is how an agent restart re-records.
    """
    ppid, start = _engine_id(engine_pid)
    cur = _read_owner(pane)
    if cur is not None:
        cpid, cstart = cur
        same = cpid == ppid and (not cstart or not start or cstart == start)
        if not same and _alive(cpid, cstart):
            return False
    try:
        subprocess.run(["tmux", "set-option", "-p", "-t", pane, _OWNER_OPT,
                        f"{ppid}:{start}"], capture_output=True, timeout=5)
    except Exception:
        pass
    return True


def owns_turn(pane: str, engine_pid: int | None = None):
    """Stop: is this hook the end of *pane*'s top-level turn?

    True: same engine (PID + start time) as the recorded owner.
    False: another process while the recorded engine lives -- a tool
    subprocess running hooks/stop.
    None: unknown -- no record (pane predates the upgrade, tmux unreadable),
    or the recorded engine is dead or unprovable (restarted since its last
    prompt; no /proc). Callers fail open.

    *engine_pid*: the process that spawned the hook, when it is not this
    process's parent (a shell hook script running Python passes its $PPID).
    """
    cur = _read_owner(pane)
    if cur is None:
        return None
    cpid, cstart = cur
    ppid, start = _engine_id(engine_pid)
    if ppid == cpid and (not cstart or not start or cstart == start):
        return True
    return False if _alive(cpid, cstart) else None


# ── Turn-start marker: the cron's missed-bell backstop ─────────
# userPromptSubmit stamps turn-<key> (epoch) in the bell state dir for the
# pane's window. tmux-bell-check rings any window whose pane reads idle
# (lib-pane-idle.sh) when no bell has fired since that stamp, after a grace
# period for the Stop hook. So a Stop that never comes, or one that does not
# match the turn owner, costs a late bell instead of an agent idle for days.
def mark_turn_start(pane: str) -> None:
    import time
    try:
        def q(fmt):
            return subprocess.run(["tmux", "display-message", "-p", "-t", pane, fmt],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
        # Keyed by @nm_id only: a window index is not unique across the work
        # and staging sessions, and is reused after renumbering.
        key = q("#{@nm_id}")
        if not key or not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
            return
        d = os.path.join(os.environ.get("XDG_STATE_HOME",
                                        os.path.expanduser("~/.local/state")), "tmux-bell")
        if os.path.islink(d):
            return
        os.makedirs(d, mode=0o700, exist_ok=True)
        path = os.path.join(d, f"turn-{key}")
        tmp = os.path.join(d, f".turn-{key}.{os.getpid()}.tmp")  # dot: outside the cron sweep's turn-* glob
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(f"{int(time.time())}\n")
            os.replace(tmp, path)  # replaces a symlink at path, never follows it
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except Exception:
        pass


def owned_pane(_max_depth: int = 40, strict: bool = False) -> str:
    """The tmux pane this hook's agent session runs in, or "" if it has none.

    A pane is owned when the pane's own process (``#{pane_pid}``, its shell) is
    an ancestor of this hook AND exactly one agent session sits between them.
    That excludes, without relying on process-depth counts that change with
    every kiro-cli launch layout (sandbox wrapper, kas vs v2 engine):

    - pool workers started by the supervisor (or cron) — they inherit some
      other pane's TMUX_PANE but are not descendants of that pane;
    - headless ``kiro-cli chat --no-interactive`` runs an agent starts from
      its own shell — two agent sessions between hook and pane;

    Hook scripts run by a tool subprocess and in-process subagents DO pass
    this check (one agent session above them); the turn-owner record
    (``claim_turn``/``owns_turn``) is what tells them apart.

    If ancestry cannot be read at any hop, falls back to ``resolve_pane()`` (the
    previous behavior) so bells keep working rather than vanish. Accepted
    trade-off: on Linux a hop can also read as unreadable when an intermediate
    process exits mid-walk (reparent race); an inherited-pane worker then fails
    open and may ring the foreign window. Rare and transient, by design.

    ``strict=True`` (the Slack bridge) fails CLOSED instead: every path that
    cannot prove ownership (tmux unreachable, an unreadable hop, any error)
    returns "". A missed bell is a nuisance; a reply posted as another
    window is a leak.
    """
    fail_open = "" if strict else None
    pane = resolve_pane()
    if not pane:
        return ""
    try:
        from neptune_memory.procinfo import parent_and_comm
        r = subprocess.run(
            ["tmux", "display-message", "-p", "-t", pane, "#{pane_pid}"],
            capture_output=True, text=True, timeout=5)
        pane_pid = (r.stdout or "").strip()
        if r.returncode == 0 and not pane_pid:
            return ""  # tmux answered: no such pane (closed window) owns nothing
        if not (pane_pid.isascii() and pane_pid.isdigit()):
            # tmux itself failed (server busy/unreachable): fail open like an
            # unreadable hop rather than drop a bell.
            return pane if fail_open is None else fail_open
        pane_pid = int(pane_pid)
        pid, sessions, prev = os.getpid(), 0, ""
        for _ in range(_max_depth):
            ppid, comm = parent_and_comm(pid)
            if not comm:
                # Ancestry unreadable at this hop (first or mid-walk, e.g. a
                # transient ps failure on macOS): fail open, the old behavior,
                # rather than drop a legitimate bell.
                return pane if fail_open is None else fail_open
            if _is_agent_session(pid, comm) and not (comm == prev == "claude"):
                sessions += 1
            prev = comm
            if pid == pane_pid:
                return pane if sessions == 1 else ""
            if ppid <= 1:
                break
            pid = ppid
        return ""  # pane's process is not an ancestor: inherited TMUX_PANE
    except Exception:
        return pane if fail_open is None else fail_open
