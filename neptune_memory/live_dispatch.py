# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Live agent dispatch — tmux paste + graph poll.

Extracted from bin/worker-loop to make the dispatch helpers importable
and independently testable (F1/f-exec-markers). Worker-loop imports
from here; tests import directly.

The _shutdown check is injected via a callable (is_shutdown parameter)
rather than referencing a module-level global. Worker-loop passes
``lambda: _shutdown`` from its signal handler.
"""
from __future__ import annotations

import dataclasses
import enum
import json
import os
import re as _re
import subprocess
import subprocess as _sp
import sys
import time
from typing import Callable

from neptune_memory.server import TaskGet, TaskUpdate, GraphQuery
from neptune_memory.attempt_telemetry import (
    emit_attempt, KIND_NAMED, OUTCOME_LAUNCHED, OUTCOME_NO_SLOT,
    OUTCOME_AGENT_BUSY, OUTCOME_LAUNCH_FAILED, OUTCOME_TRUST_REFUSED)
from neptune_memory.vocab import (MEMORY_TASK, PROV_GENERATED_BY,
                                   PROV_ATTRIBUTED_TO, SCHEMA_NAME)


def _is_task_terminal(task_id: str) -> bool:
    """Check if task already reached a terminal state."""
    try:
        info = json.loads(TaskGet(task_id=task_id, brief=True))
        status = (info.get("task") or {}).get("status", "")
        return status in ("done", "blocked", "superseded", "failed")
    except Exception:
        return False

# ---------------------------------------------------------------------------

# Maximum time to wait for a live agent to complete a task (seconds).
# Default 0 = disabled (no timeout, matching headless workers).
# Set via env var for unattended operation. Fires → blocked, not failed.
LIVE_DISPATCH_TIMEOUT = int(os.environ.get("NEPTUNE_LIVE_DISPATCH_TIMEOUT", "0"))

# Time to wait for agent to Claim the task after paste (seconds).
# Poll interval for checking task status in the graph (seconds).
LIVE_POLL_INTERVAL = 10


def _swap_back(staging_pane_id: str, label: str,
               mirror_fifo: str, session: str,
               staging_session: str = "", staging_slot: str = "",
               parked: bool = False):
    """Swap agent pane back from staging to work via tmux-swap-back.

    Delegates to the shared tmux-swap-back script which implements the
    single canonical pane-return path (TLA+ SwapBack / SupCleanOrphanSlot).
    This runs on EVERY exit path — normal, error, timeout, crash, SIGTERM.
    """
    if not staging_session:
        staging_session = f"{session}-staging-0"

    # Find tmux-swap-back: this module is at neptune_memory/live_dispatch.py,
    # swap-back is at bin/tmux/tmux-swap-back (one level up from package dir)
    _repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    swap_back_script = os.path.join(_repo_root, "bin", "tmux", "tmux-swap-back")

    cmd = [swap_back_script,
           "--pane-id", staging_pane_id,
           "--label", label,
           "--session", session,
           "--staging-session", staging_session]
    if staging_slot:
        cmd.extend(["--slot", staging_slot])
        try:
            from neptune_memory.dispatch import staging_slot_dir
            cmd.extend(["--slot-dir", str(staging_slot_dir(int(staging_slot)))])
        except Exception as e:
            print(f"[worker] WARNING: could not resolve slot-dir for slot "
                  f"{staging_slot} ({type(e).__name__}: {e}) — slot may leak",
                  file=sys.stderr)
    if mirror_fifo:
        cmd.extend(["--mirror-fifo", mirror_fifo])
    if parked:
        cmd.extend(["--parked"])

    try:
        result = _sp.run(cmd, capture_output=True, text=True, timeout=30)
        if result.stderr:
            for line in result.stderr.strip().split("\n"):
                print(line, file=sys.stderr)
        # Exit codes: 0=moved, 1=pane_gone(slot released), 2=failed
        if result.returncode == 0:
            print(f"[worker] swap-back complete for '{label}' (slot {staging_slot})")
        elif result.returncode == 1:
            print(f"[worker] swap-back: slot {staging_slot} released "
                  f"(pane was destroyed externally)")
        elif result.returncode == 2:
            print(f"[worker] WARNING: swap-back failed for '{label}' "
                  f"(rc=2, slot {staging_slot}) — slot may leak, "
                  f"supervisor will recover via phase_reap_staging",
                  file=sys.stderr)
    except Exception as e:
        print(f"[worker] swap-back error: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Helper functions extracted from _execute_live (pure refactor)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class StagingInfo:
    """Parsed staging metadata from tmux-dispatch-task stdout."""
    pane_id: str | None = None
    slot: str | None = None
    session: str | None = None
    mirror_fifo: str | None = None


class PaneStatus(enum.Enum):
    """Result of a pane health check."""
    ALIVE = "alive"             # Pane exists, agent running
    DEAD = "dead"               # pane_dead=1 or "Session ended" detected
    DESTROYED = "destroyed"     # Pane gone (tmux cmd failed, ID recycled, empty output)
    CHECK_FAILED = "check_failed"  # Subprocess error — treat as destroyed
    UNKNOWN = "unknown"         # Non-subprocess error — continue polling


def _interruptible_sleep(seconds: float, is_shutdown: Callable[[], bool] = lambda: False) -> bool:
    """Sleep for ``seconds``, checking ``is_shutdown()`` every 0.5s.

    Returns True if interrupted by shutdown, False if slept fully.
    PEP 475 resumes sleep after signal — 0.5s chunking is the only
    reliable way to achieve <1s SIGTERM responsiveness.
    """
    for _ in range(int(seconds / 0.5)):
        if is_shutdown():
            return True
        time.sleep(0.5)
    return is_shutdown()  # final check


def _parse_staging_info(stdout: str) -> StagingInfo:
    """Parse STAGING_PANE_ID, STAGING_SLOT, STAGING_SESSION, MIRROR_FIFO
    from tmux-dispatch-task stdout.

    Returns StagingInfo with parsed values (any may be None).
    """
    info = StagingInfo()
    for line in stdout.strip().split("\n"):
        if line.startswith("STAGING_PANE_ID="):
            info.pane_id = line.split("=", 1)[1]
        elif line.startswith("STAGING_SLOT="):
            info.slot = line.split("=", 1)[1]
        elif line.startswith("STAGING_SESSION="):
            info.session = line.split("=", 1)[1]
        elif line.startswith("MIRROR_FIFO="):
            info.mirror_fifo = line.split("=", 1)[1]
    return info


def _build_dispatch_env(task_id: str, parked: bool) -> dict:
    """Build environment dict for tmux-dispatch-task subprocess.

    Resolves: NEPTUNE_WORKER_PID, NEPTUNE_STAGING_BASE,
    NEPTUNE_DISPATCH_SUBMITTER (via graph provenance query).

    Returns: dict — copy of os.environ with dispatch-specific vars added.
    Provenance query failure is non-fatal (fallback to "unknown").
    """
    env = os.environ.copy()
    env["NEPTUNE_WORKER_PID"] = str(os.getpid())
    # Pass canonical staging base to avoid bash re-derivation
    try:
        from neptune_memory.dispatch import _staging_root
        env["NEPTUNE_STAGING_BASE"] = str(_staging_root())
    except Exception:
        pass
    # Provenance: who created this task? Pass to dispatch instruction.
    try:
        import re as _re
        _tid = task_id  # already full IRI from Claim/TaskGet
        creator_info = json.loads(GraphQuery(cypher=
            f"MATCH (t:`{MEMORY_TASK}`)-[:`{PROV_GENERATED_BY}`]->(int)"
            f"-[:`{PROV_ATTRIBUTED_TO}`]->(a) "
            "WHERE t.id = $tid "
            f"RETURN a.`{SCHEMA_NAME}` AS name LIMIT 1",
            params={"tid": _tid}))
        rows = creator_info.get("results", [])
        submitter = rows[0]["name"] if rows else "unknown"
        # Sanitize: allowlist safe characters only
        sanitized = _re.sub(r'[^a-zA-Z0-9._/-]', '',
                            submitter.replace(' ', '-'))[:80]
        env["NEPTUNE_DISPATCH_SUBMITTER"] = sanitized if sanitized else "unknown"
    except Exception as e:
        print(f"[worker] provenance query failed (non-fatal): {e}",
              file=sys.stderr)
        env["NEPTUNE_DISPATCH_SUBMITTER"] = "unknown"
    return env


# tmux-dispatch-task parked readiness: prompt budget 60 s + V3 MCP budget
# 30 s; this kill must come after both (test_dispatch_budgets checks it).
_PARKED_DISPATCH_TIMEOUT_S = 120


def _run_dispatch_script(dispatch_script: str, label: str, task_id: str,
                         project_dir: str, parked: bool,
                         env: dict) -> "subprocess.CompletedProcess | None":
    """Run tmux-dispatch-task subprocess.

    Returns CompletedProcess on success, None on exception (after marking
    task failed).
    """
    # The parked path waits up to 60 s for the prompt and then, for V3, up
    # to 30 s for the MCP connect (separate budgets). The
    # subprocess timeout must exceed their sum to avoid SIGKILL mid-wait.
    _dispatch_timeout = _PARKED_DISPATCH_TIMEOUT_S if parked else 30
    try:
        dr = _sp.run(
            [dispatch_script, "--label", label, "--task", task_id]
            + (["--parked", "--agent-dir", project_dir] if parked else []),
            capture_output=True, text=True, timeout=_dispatch_timeout, env=env)
        return dr
    except Exception as e:
        print(f"[worker] live dispatch to '{label}' exception: {e}",
              file=sys.stderr)
        TaskUpdate(task_id=task_id, status="failed",
                   outcome=f"Live dispatch exception: {str(e)[:200]}")
        return None


def _attempt_outcome_for_rc(rc: int) -> str:
    """Map a tmux-dispatch-task exit code to a TaskAttempt outcome (3c).

    0 → launched (agent engaged); 2 → no_slot (StagingPool_v1 NoSlot);
    4/5/6 → agent_busy (AgentBusy: not running, not ready, EBUSY);
    7 → trust_refused (workspace trust; the task is set failed, no retry);
    anything else → launch_failed.
    """
    if rc == 0:
        return OUTCOME_LAUNCHED
    if rc == 2:
        return OUTCOME_NO_SLOT
    if rc in (4, 5, 6):
        return OUTCOME_AGENT_BUSY
    if rc == 7:
        return OUTCOME_TRUST_REFUSED
    return OUTCOME_LAUNCH_FAILED


def _emit_attempt(task_id: str, outcome: str,
                  run_session_id: str | None) -> None:
    try:
        emit_attempt(task_id, KIND_NAMED, outcome, run_session_id)
    except Exception:
        pass


#: Most of the dispatch script's stderr kept in an rc 5 outcome (chars).
_RC5_STDERR_CAP = 16384


def _rc5_outcome(label: str, stderr: str | None) -> str:
    """The blocked outcome for rc 5, followed by the dispatch script's stderr.

    On a parked agent's prompt timeout the script prints the staging pane's
    screen, its processes and kiro-cli's log tails before its rollback kills
    the pane, and the worker keeps no stderr of its own, so the outcome is
    the one place that record survives. Diagnostics only: the status and the
    first line are unchanged. The stderr's end is kept (the "Error:" line is
    last), cut to ``_RC5_STDERR_CAP`` chars; TaskUpdate redacts secrets."""
    out = f"Agent '{label}' starting — MCP not ready yet, retry shortly"
    err = (stderr or "").strip()
    if not err:
        return out
    if len(err) > _RC5_STDERR_CAP:
        err = (f"[first {len(err) - _RC5_STDERR_CAP} chars left out]\n"
               + err[-_RC5_STDERR_CAP:])
    return f"{out}\n--- dispatch stderr ---\n{err}"


def _handle_dispatch_exit_code(dr: "subprocess.CompletedProcess",
                               task_id: str, label: str) -> bool:
    """Map dispatch script exit codes to task status updates.

    Returns True if dispatch succeeded (rc=0), False if handled
    (caller should return).

    Exit code semantics:
    - rc=0 → success (continue to poll)
    - rc=2 → blocked ("staging slots busy") — recoverable
    - rc=4 → blocked ("not running kiro") — recoverable
    - rc=5 → blocked ("MCP not ready") — recoverable
    - rc=6 → blocked (EBUSY: human text or turn, undelivered bell, split
      window; the outcome carries the script's reason) — recoverable
    - rc=7 → failed (workspace trust not granted, or kiro's trust dialog
      shown; the outcome carries the first "Error:" line) — needs an agent
      or human
    - rc=1,3,other non-zero → failed ("dispatch failed") — infrastructure broken
    """
    if dr.returncode == 0:
        return True

    if dr.returncode == 2:
        print(f"[worker] live dispatch to '{label}': all staging slots busy",
              file=sys.stderr)
        TaskUpdate(task_id=task_id, status="blocked",
                   outcome=f"All staging slots busy — retry when a slot frees")
        return False
    elif dr.returncode == 4:
        print(f"[worker] live dispatch to '{label}': agent not ready (not running kiro)",
              file=sys.stderr)
        TaskUpdate(task_id=task_id, status="blocked",
                   outcome=f"Agent '{label}' not ready — kiro not running in pane")
        return False
    elif dr.returncode == 5:
        print(f"[worker] live dispatch to '{label}': agent starting (MCP not ready)",
              file=sys.stderr)
        TaskUpdate(task_id=task_id, status="blocked",
                   outcome=_rc5_outcome(label, dr.stderr))
        return False
    elif dr.returncode == 6:
        # EBUSY has several causes (human text on the prompt, a human turn,
        # an undelivered bell, a split window): report the script's reason.
        # The first "Error:" line is the cause; later lines are follow-ups
        # (the rollback's swap-back output, a second guard line).
        _why = next((ln.strip().removeprefix("Error: ")
                     for ln in (dr.stderr or "").splitlines()
                     if ln.strip().startswith("Error: ")), "agent busy")
        _why = _why.removesuffix("(EBUSY)").rstrip(" —-")[:200] or "agent busy"
        print(f"[worker] live dispatch to '{label}': EBUSY: {_why}",
              file=sys.stderr)
        TaskUpdate(task_id=task_id, status="blocked",
                   outcome=f"Agent '{label}' busy — deferred (EBUSY): {_why}")
        return False
    elif dr.returncode == 7:
        # Workspace trust (features/v3-workspace-trust.md): kiro-cli trust
        # could not be granted for the run dir, or kiro shows its dialog.
        # Retrying cannot help: an agent or human must act.
        _why = next((ln.strip().removeprefix("Error: ")
                     for ln in (dr.stderr or "").splitlines()
                     if ln.strip().startswith("Error: ")), "workspace trust")
        _why = _why.removesuffix("(workspace trust)").rstrip(" —-")[:200] or "workspace trust"
        print(f"[worker] live dispatch to '{label}': workspace trust: {_why}",
              file=sys.stderr)
        TaskUpdate(task_id=task_id, status="failed",
                   outcome=f"Agent '{label}' not launched — workspace trust: {_why}")
        return False
    else:
        print(f"[worker] live dispatch to '{label}' failed (rc={dr.returncode}): "
              f"{dr.stderr.strip()}", file=sys.stderr)
        TaskUpdate(task_id=task_id, status="failed",
                   outcome=f"Live dispatch failed: {dr.stderr.strip()[:200]}")
        return False


def _handle_shutdown(task_id: str, label: str,
                     staging_pane_id: str | None) -> None:
    """Handle SIGTERM: send ESC to agent, mark task blocked.

    Called when is_shutdown() returns True in poll loop.
    Returns — caller must ``return`` to trigger finally/swap-back.
    """
    # Send ESC to interrupt the agent before swap-back
    if staging_pane_id:
        try:
            _sp.run(["tmux", "send-keys", "-t", staging_pane_id, "Escape"],
                    capture_output=True, timeout=5)
        except Exception:
            pass
    # Mark task blocked so it doesn't stay active forever
    if not _is_task_terminal(task_id):
        TaskUpdate(task_id=task_id, status="blocked",
                   outcome=f"Live dispatch cancelled (SIGTERM) — "
                           f"agent '{label}' interrupted")


def _check_pane_health(staging_pane_id: str, staging_session: str | None,
                       label: str) -> PaneStatus:
    """Check if the agent's staging pane is still alive.

    Three-tier detection:
    1. Pane existence: returncode + empty stdout from display-message
    2. Pane ID recycling: #{session_name} mismatch
    3. Primary: #{pane_dead} tmux flag
    4. Secondary: "Session ended" text in last 3 lines

    Returns PaneStatus — caller decides flow (TaskUpdate + staging_pane_id
    nulling + return). This helper MUST NOT null staging_pane_id — only the
    caller can, because it affects the finally block's swap-back decision.
    """
    try:
        check = _sp.run(
            ["tmux", "display-message", "-t", staging_pane_id,
             "-p", "#{pane_dead}"],
            capture_output=True, text=True, timeout=5)

        if check.returncode != 0 or not check.stdout.strip():
            # Pane doesn't exist — PaneDestroyed (TLA+ PaneGoneExit)
            # tmux display-message can return rc=0 with empty output
            # for nonexistent panes — check both rc AND output.
            print(f"[worker] live agent '{label}' pane destroyed "
                  f"externally", file=sys.stderr)
            return PaneStatus.DESTROYED

        # Guard against pane ID recycling: verify pane is still
        # in the staging session. If tmux recycled the ID after
        # kill-pane, the new pane will be in a different session.
        loc = _sp.run(
            ["tmux", "display-message", "-t", staging_pane_id,
             "-p", "#{session_name}"],
            capture_output=True, text=True, timeout=5)
        if loc.returncode == 0 and staging_session and \
           loc.stdout.strip() and \
           loc.stdout.strip() != staging_session:
            print(f"[worker] live agent '{label}' pane {staging_pane_id} "
                  f"recycled (in '{loc.stdout.strip()}' not "
                  f"'{staging_session}') — treating as destroyed",
                  file=sys.stderr)
            return PaneStatus.DESTROYED
        elif loc.returncode != 0 or not loc.stdout.strip():
            # Pane gone — display-message returned empty
            print(f"[worker] live agent '{label}' pane gone "
                  f"(session_name empty) — treating as destroyed",
                  file=sys.stderr)
            return PaneStatus.DESTROYED

        pane_dead = check.stdout.strip() == "1"

        if not pane_dead:
            # Also check for "Session ended" text (kiro exit message)
            cap = _sp.run(
                ["tmux", "capture-pane", "-t", staging_pane_id,
                 "-p", "-S", "-3"],
                capture_output=True, text=True, timeout=5)
            if cap.returncode == 0 and any(
                    line.strip().startswith("Session ended")
                    for line in cap.stdout.strip().split("\n")[-3:]):
                pane_dead = True

        if pane_dead:
            print(f"[worker] live agent '{label}' appears crashed",
                  file=sys.stderr)
            return PaneStatus.DEAD

        return PaneStatus.ALIVE

    except _sp.TimeoutExpired:
        return PaneStatus.UNKNOWN  # tmux hung — skip this check, retry next poll
    except (FileNotFoundError, _sp.SubprocessError, OSError) as e:
        # Subprocess-related error — likely pane gone
        print(f"[worker] live agent '{label}' health check "
              f"error ({type(e).__name__}) — treating as pane gone",
              file=sys.stderr)
        return PaneStatus.CHECK_FAILED
    except Exception as e:
        # Non-subprocess error — log but continue polling
        print(f"[worker] live agent '{label}' health check "
              f"unexpected error ({type(e).__name__}: {e}) — "
              f"continuing", file=sys.stderr)
        return PaneStatus.UNKNOWN


# ---------------------------------------------------------------------------
# Main live dispatch orchestrator
# ---------------------------------------------------------------------------


def _execute_live(task_id: str, label: str, dispatch_script: str,
                  project_dir: str, parked: bool = False,
                  is_shutdown: Callable[[], bool] = lambda: False,
                  log_metric: Callable[..., None] = lambda *a, **k: None,
                  run_session_id: str | None = None):
    """Dispatch a task to a live tmux agent and poll until terminal.

    Staging session model (v2):
    1. tmux-dispatch-task breaks agent pane to staging (or creates pane
       in staging for parked agents), starts placeholder
    2. Poll graph for terminal state (task already active — supervisor Claimed)
    3. Health check: detect agent crash in staging pane
    4. Swap-back: return agent pane to work on EVERY exit path

    Observe and report — does NOT own the agent process.
    Infrastructure failures (dispatch crash, tmux errors) → 'failed'.
    Recoverable issues (agent crash, timeout) → 'blocked'.
    The caller (main) holds .worker-lock.
    """
    session_name = os.environ.get("NEPTUNE_TMUX_SESSION", "work")

    # Phase 1: Build env and dispatch
    env = _build_dispatch_env(task_id, parked)
    dr = _run_dispatch_script(dispatch_script, label, task_id, project_dir,
                              parked, env)
    if dr is None:
        _emit_attempt(task_id, OUTCOME_LAUNCH_FAILED, run_session_id)
        return
    _emit_attempt(task_id, _attempt_outcome_for_rc(dr.returncode),
                  run_session_id)
    if not _handle_dispatch_exit_code(dr, task_id, label):
        return

    # Phase 2: Parse staging info
    info = _parse_staging_info(dr.stdout)

    print(f"[worker] live dispatch to '{label}': pane {info.pane_id}, "
          f"slot {info.slot}")
    log_metric("live_dispatch", task_id, label=label)

    # If dispatch succeeded but we couldn't parse staging info, bail early.
    # The pane may be in staging — supervisor will recover via slot metadata.
    if not info.pane_id:
        print(f"[worker] WARNING: dispatch rc=0 but no STAGING_PANE_ID in output "
              f"— cannot track pane, marking blocked for supervisor recovery",
              file=sys.stderr)
        if not _is_task_terminal(task_id):
            TaskUpdate(task_id=task_id, status="blocked",
                       outcome=f"Dispatch succeeded but staging pane ID unknown — "
                               f"supervisor will recover")
        return

    # --- From here, EVERY exit path must call _swap_back ---
    try:
        # Phase 3: Poll graph for terminal state
        deadline = (time.time() + LIVE_DISPATCH_TIMEOUT
                    if LIVE_DISPATCH_TIMEOUT > 0 else float("inf"))

        while time.time() < deadline:
            if _interruptible_sleep(LIVE_POLL_INTERVAL, is_shutdown):
                _handle_shutdown(task_id, label, info.pane_id)
                return  # finally swaps back

            if _is_task_terminal(task_id):
                return  # Agent completed — normal exit

            # Health check — detect agent crash or pane destruction
            if info.pane_id:
                status = _check_pane_health(info.pane_id, info.session, label)

                if status == PaneStatus.ALIVE or status == PaneStatus.UNKNOWN:
                    continue

                if status == PaneStatus.DESTROYED:
                    if not _is_task_terminal(task_id):
                        TaskUpdate(task_id=task_id, status="blocked",
                                   outcome=f"Live agent '{label}' pane "
                                           f"destroyed externally")
                    info.pane_id = None  # skip swap-back in finally
                    return

                if status == PaneStatus.CHECK_FAILED:
                    if not _is_task_terminal(task_id):
                        TaskUpdate(task_id=task_id, status="blocked",
                                   outcome=f"Live agent '{label}' health check "
                                           f"failed — pane may be destroyed")
                    info.pane_id = None  # skip swap-back in finally
                    return

                if status == PaneStatus.DEAD:
                    # Grace period: agent may have called TaskUpdate(done)
                    # just before exiting. MVCC snapshot lag means our
                    # _is_task_terminal check could miss it. Wait briefly
                    # and re-check (IF-11).
                    time.sleep(2)
                    if not _is_task_terminal(task_id):
                        TaskUpdate(task_id=task_id, status="blocked",
                                   outcome=f"Live agent '{label}' session ended")
                    return  # pane exists — swap-back needed

        # Timeout (only if LIVE_DISPATCH_TIMEOUT > 0)
        if not _is_task_terminal(task_id):
            print(f"[worker] live dispatch to '{label}' timed out after "
                  f"{LIVE_DISPATCH_TIMEOUT}s", file=sys.stderr)
            TaskUpdate(task_id=task_id, status="blocked",
                       outcome=f"Live dispatch timed out ({LIVE_DISPATCH_TIMEOUT}s) — "
                               f"agent may still be working")

    finally:
        # --- ALWAYS swap back ---
        if info.pane_id:
            _swap_back(info.pane_id, label,
                       info.mirror_fifo or "", session_name,
                       staging_session=info.session or "",
                       staging_slot=info.slot or "",
                       parked=parked)


# ---------------------------------------------------------------------------
