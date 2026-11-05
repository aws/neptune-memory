#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory tool-call capture hook (tooltrap).

Logs every tool call to a per-agent JSONL file. Always exits 0 (allow).
This is the integration point for Dogwood runtime verification —
currently a pass-through NOP that collects event history.

Reads kiro-cli hook JSON from STDIN:
  {"hook_event_name": "preToolUse"|"postToolUse",
   "session_id": "...", "tool_name": "...", "tool_input": {...},
   "tool_response": {...}}   (tool_response on postToolUse only)
Claude Code sends the same keys with PascalCase event names, and
PostToolUseFailure for a tool call that failed, with "error" (and
"is_interrupt" when the user stopped it) in place of tool_response.

Writes to:
  ~/.local/share/neptune-memory/tool-events/{graph}/{user}/{host}/{date}/{cwd_slug}_{session}.jsonl

Follows the same directory structure as neptune_memory/audit.py.

Secret redaction: NOT done at this layer. These files are local,
owner-only (0o600/0o700), same privilege as the agent process itself.
Redaction happens at the upload boundary — when the stop hook or
episode integration uploads events as Resources via graph.py
_redact_secrets (detect-secrets based, entropy + pattern detection).

Kill switch: set NEPTUNE_MEMORY_TOOLTRAP=0 (or false/no/off) to disable.
"""

import time

# Hook-process entry time: ToolActionCaptured Duration measures from here to
# the completed write (F5), not just the write itself.
_HOOK_T0 = time.monotonic()

import json
import os
import platform
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # no flock (Windows)
    fcntl = None

# Kill switch
if os.environ.get("NEPTUNE_MEMORY_TOOLTRAP", "1") in ("0", "false", "no", "off"):
    sys.exit(0)

# Host-owned capture (KiroCrew app records tool calls through its own hooks
# and hands them to neptune-memory-capture). The env pre-check keeps the
# common case (no KiroCrew) free of any import; the full test also checks that
# THIS kiro-cli is one the gateway spawned (neptune_memory.host_capture).
if os.environ.get("NM_KIROCREW_DATA_DIR"):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        from neptune_memory.host_capture import host_managed_capture
        if host_managed_capture():
            sys.exit(0)
    except ImportError:
        pass

_MAX_STDIN = 2_000_000  # 2MB cap, matching track-tokens.py pattern
_CLAUDE_EVENTS = {"PreToolUse": "preToolUse", "PostToolUse": "postToolUse",
                  "PostToolUseFailure": "postToolUse"}

# Telemetry import — used for hooks integration per design doc §"Integration Point 4"
# Must be after sys.path would be set (tooltrap.py does NOT manipulate sys.path,
# so telemetry module must be on PYTHONPATH or installed as a package).
try:
    # Resolve parent directory to find neptune_memory package
    _hook_dir = os.path.dirname(os.path.abspath(__file__))
    _repo_dir = os.path.dirname(_hook_dir)
    if _repo_dir not in sys.path:
        sys.path.insert(0, _repo_dir)
    from neptune_memory.telemetry import emit as _telemetry_emit
except ImportError:
    _telemetry_emit = None  # graceful degradation if telemetry module not available


# hook_event normalization for telemetry: runtimes disagree on casing
# (kiro-cli sends camelCase, Claude Code sends PascalCase). Telemetry always
# reports the kiro-cli camelCase form (F5).
_HOOK_EVENT_NAMES = {
    "pretooluse": "preToolUse",
    "posttooluse": "postToolUse",
    "userpromptsubmit": "userPromptSubmit",
    "agentspawn": "agentSpawn",
    "stop": "stop",
}


def _normalize_hook_event(name) -> str:
    """Map any casing/separator variant of a hook event to its canonical name.
    A missing name maps to "unknown"; an unrecognized one to "other" —
    hook_event is a telemetry property, and passing arbitrary runtime
    strings through would grow its cardinality."""
    if not isinstance(name, str) or name in ("", "unknown"):
        return "unknown"
    key = re.sub(r"[^a-z]", "", name.lower())
    return _HOOK_EVENT_NAMES.get(key, "other")


def _safe(value: str) -> str:
    """Sanitize a value for use as a single path component.
    Matches audit.py _safe_component() behavior."""
    if not value or "/" in value or "\\" in value or ".." in value \
            or value in (".", "..") or "\x00" in value:
        return "unknown"
    return value[:64]


def _cwd_slug() -> str:
    """Munge the working folder to a safe filename component: the project
    folder a Claude Code hook gets in NEPTUNE_MEMORY_PROJECT_DIR (its cwd
    follows a `cd`), else the current directory."""
    try:
        name = Path(os.environ.get("NEPTUNE_MEMORY_PROJECT_DIR") or os.getcwd()).name
    except (FileNotFoundError, OSError):
        return "unknown"
    slug = re.sub(r'[^a-zA-Z0-9._-]', '_', name)
    slug = re.sub(r'_+', '_', slug).strip('._-')
    return (slug[:64] if slug else "root")


def _log_dir() -> Path:
    """Resolve tool-events log directory, matching audit.py pattern."""
    base = Path(os.environ.get(
        "NEPTUNE_MEMORY_TOOL_EVENTS_DIR",
        str(Path.home() / ".local" / "share" / "neptune-memory" / "tool-events"),
    ))
    graph = _safe(os.environ.get("NEPTUNE_GRAPH_ID", "unknown"))
    user = _safe(os.environ.get("NEPTUNE_MEMORY_USER_LOGIN",
                                os.environ.get("USER", "unknown")))
    host = _safe(platform.node().split(".")[0])
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    d = base / graph / user / host / date
    d.mkdir(parents=True, exist_ok=True)
    # Secure all path components (matches audit.py)
    for p in [base, base / graph, base / graph / user,
              base / graph / user / host, d]:
        try:
            p.chmod(0o700)
        except OSError:
            pass
    return d


def _exit_dropped():
    """Exit for every path where the tool record is NOT written.

    strands-worker sets NEPTUNE_MEMORY_HOOK_STRICT=1 and counts a non-zero
    exit as a capture failure, so no drop is silent. kiro-cli keeps exit 0:
    a non-zero preToolUse could interfere with the tool call.
    """
    sys.exit(1 if os.environ.get("NEPTUNE_MEMORY_HOOK_STRICT") == "1" else 0)


def _append(log_path: str, line: str) -> bool:
    """Append one line to log_path. Returns False if log_path is not a
    regular file we own; raises OSError if the line could not be written.

    The stop hook claims a session's file: it renames the file away, then
    locks it and reads it (hooks/tooltrap_stage.py, find_tooltrap_events).
    So this holds a shared lock from the check that log_path still names
    the open file to the end of the write. The line is then either in what
    the stop hook reads or in a new file at log_path. The stop hook takes
    its lock only after the rename, so a lock this cannot get means the
    file was claimed, and the check that follows sends the line to a new
    file.
    """
    for _ in range(3):
        # Secure file open: O_NOFOLLOW prevents symlink attacks,
        # 0o600 ensures owner-only access. fstat verifies regular file
        # owned by us (not a pre-created FIFO/special file). Open for
        # reading too: NFS takes flock() locks as fcntl() locks, and a
        # shared one needs a file open for reading.
        fd = os.open(log_path,
                     os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
                     0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                return False
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError:
                    pass  # claimed (checked next), or no flock here
            try:
                now = os.stat(log_path)
            except FileNotFoundError:
                continue  # claimed: open log_path again
            if (now.st_dev, now.st_ino) == (st.st_dev, st.st_ino):
                os.write(fd, line.encode("utf-8"))
                return True
        finally:
            os.close(fd)
    # The reason first: telemetry keeps the first 256 characters of it.
    raise OSError(f"claimed three times while this hook wrote to {log_path}")


def main():
    try:
        raw = sys.stdin.read(_MAX_STDIN)
        if not raw.strip():
            _exit_dropped()
        event = json.loads(raw)
    except (json.JSONDecodeError, ValueError, OSError):
        _exit_dropped()
    if not isinstance(event, dict):
        _exit_dropped()

    hook_event = event.get("hook_event_name", "unknown")
    failed = hook_event == "PostToolUseFailure"
    # Claude Code sends PascalCase event names; store kiro's names so
    # tooltrap_stage finds the events (track-tokens.py maps them the same way).
    hook_event = _CLAUDE_EVENTS.get(hook_event, hook_event)
    # USI 4a: NeptuneMemory's own session (the state file only), never the
    # host's hook-JSON session_id (HookPipeline mutant H1). The run directory
    # is the project folder Claude Code's hook command passes
    # (NEPTUNE_MEMORY_PROJECT_DIR; its process cwd follows a `cd` the agent
    # ran), else the process cwd. No session -> skip quietly.
    try:
        from neptune_memory.session_identity import read_session_id
        session_id = read_session_id(os.environ.get("NEPTUNE_MEMORY_PROJECT_DIR") or None) or ""
    except ImportError:
        session_id = ""
    if not session_id:
        # No stderr line: this runs on every tool call and stderr reaches the
        # model. The exit code reports the drop; the stop hook reports the
        # missing session once per turn (SessionContractViolation).
        _exit_dropped()  # No session = no way to correlate events at staging time
    tool_name = event.get("tool_name", "unknown")
    tool_input = event.get("tool_input", {})

    try:
        cwd = os.getcwd()
    except (FileNotFoundError, OSError):
        cwd = "unknown"

    entry = {
        "ts": int(time.time() * 1000),  # epoch millis for sub-second ordering
        "event": hook_event,
        "tool": tool_name,
        "input": tool_input,
        "session": session_id,
        "cwd": cwd,
    }

    # PostToolUse includes tool_response — capture it.
    # No redaction here — local files are owner-only. Redaction happens
    # at the upload boundary (graph.py _redact_secrets).
    tool_response = event.get("tool_response")
    if tool_response is not None:
        entry["output"] = tool_response

    # Optional fields from runtimes that provide them (strands-worker's
    # CaptureBridge): the runtime's own tool-use id pairs pre/post records
    # under parallel calls; tool_error carries a raised exception.
    for key in ("tool_use_id", "tool_error"):
        if event.get(key):
            entry[key] = event[key]
    # Claude Code's PostToolUseFailure: the error stands for the output, so
    # the stop hook stages the call (hooks/tooltrap_stage.py).
    if failed:
        entry["tool_error"] = str(event.get("error") or "the tool call failed")
        if event.get("is_interrupt") is True:
            entry["is_interrupt"] = True

    try:
        log_dir = _log_dir()
        slug = _cwd_slug()
        safe_session = re.sub(r'[^a-zA-Z0-9._-]', '_', session_id)[:32]
        log_path = str(log_dir / f"{slug}_{safe_session}.jsonl")

        line = json.dumps(entry, separators=(",", ":")) + "\n"
        if not _append(log_path, line):
            _exit_dropped()

        # Emit ToolActionCaptured telemetry (soft-failure)
        try:
            if _telemetry_emit:
                _capture_dur = int((time.monotonic() - _HOOK_T0) * 1000)
                _telemetry_emit(
                    "ToolActionCaptured", _capture_dur, "success",
                    component="hooks",
                    properties={"tool_name": tool_name,
                                "hook_event": _normalize_hook_event(hook_event),
                                "session_id": session_id},
                )
        except Exception:
            pass  # telemetry must never break tool execution
    except OSError as _capture_err:
        # Emit ToolActionCaptured failure telemetry (soft-failure)
        try:
            if _telemetry_emit:
                _telemetry_emit(
                    "ToolActionCaptured",
                    int((time.monotonic() - _HOOK_T0) * 1000), "error",
                    error_type="other",
                    component="hooks",
                    properties={"tool_name": tool_name,
                                "hook_event": _normalize_hook_event(hook_event),
                                "error_message": str(_capture_err)[:256]},
                )
        except Exception:
            pass  # telemetry must never break tool execution
        _exit_dropped()

    sys.exit(0)


def _mark_hook_process():
    """Keep telemetry off stderr (it reaches the model). Called only from
    the __main__ entrypoint, so importing this module (tests) never marks."""
    try:
        from neptune_memory import telemetry as _t
        _t.mark_hook_process()
    except Exception:
        pass


if __name__ == "__main__":
    _mark_hook_process()  # hook entrypoint only: keep telemetry off stderr
    try:
        main()
    except Exception:
        # Absolute last resort — NEVER block a tool call (kiro); strict
        # callers still learn the record was dropped.
        _exit_dropped()
