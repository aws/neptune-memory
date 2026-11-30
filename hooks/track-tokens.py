#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Token tracking hook — append-only time series log.

Fires on: postToolUse, userPromptSubmit, stop (kiro-cli), or
PostToolUse, PostToolUseFailure, UserPromptSubmit, Stop (Claude Code)
Writes to: ~/.local/state/neptune-memory/tokens.log

Format (TSV): timestamp cwd window pane session task_id category tool est_tokens
"""
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_MAX_STDIN = 1_000_000  # 1MB max input to prevent OOM
_MAX_LOG_BYTES = 1_000_000  # 1MB rotation threshold
_HEADER = "#ts\tcwd\twindow\tpane\tsession\ttask_id\tcategory\ttool\t~tokens\n"


def _sanitize(value: str) -> str:
    """Strip control characters that would break TSV format."""
    return value.replace("\t", " ").replace("\n", " ").replace("\r", "")


def _nm_session() -> str:
    """USI 4e: NeptuneMemory's session (the state file), never the
    host's. The run directory is the project folder Claude Code's hook command
    passes (NEPTUNE_MEMORY_PROJECT_DIR), else the process cwd, as in
    hooks/tooltrap.py."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from neptune_memory.session_identity import read_session_id
        return read_session_id(os.environ.get("NEPTUNE_MEMORY_PROJECT_DIR") or None) or "?"
    except Exception:  # noqa: BLE001  (hook must never fail the turn)
        return "?"


SESSION = _sanitize(_nm_session())
PANE = _sanitize(os.environ.get("TMUX_PANE", "-"))
TASK_ID = _sanitize(os.environ.get("NEPTUNE_TASK_ID", "-"))


def _state_dir() -> Path:
    """Create and validate state directory. Refuses symlinks."""
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "neptune-memory"
    state.mkdir(parents=True, exist_ok=True)
    if state.is_symlink():
        sys.exit(1)
    if state.stat().st_uid != os.getuid():
        sys.exit(1)
    return state


def _log_path(state_dir: Path) -> Path:
    return state_dir / "tokens.log"


def get_window_name():
    """Resolve pane ID to tmux window name."""
    if PANE == "-":
        return "-"
    try:
        r = subprocess.run(["tmux", "display", "-t", PANE, "-p", "#{window_name}"],
                           capture_output=True, text=True, timeout=2)
        return _sanitize(r.stdout.strip()) or "-"
    except Exception:
        return "-"


def _rotate(log: Path, state_dir: Path):
    """Rotate log file if > 1MB. Atomic under flock with O_NOFOLLOW on lock."""
    try:
        sz = log.stat().st_size
    except FileNotFoundError:
        return
    if sz <= _MAX_LOG_BYTES:
        return

    lock_path = state_dir / "tokens.lock"
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except OSError:
        return  # lock file is symlink or inaccessible
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Re-check under lock — another process may have rotated already
        try:
            if log.stat().st_size > _MAX_LOG_BYTES:
                log.replace(log.with_suffix(".1"))
        except FileNotFoundError:
            pass  # Already rotated by another process
    except OSError:
        pass  # Another process holds lock, skip rotation
    finally:
        os.close(fd)


def _v3_turn_text(cwd, session_id):
    """The current kiro-cli V3 turn's assistant text, or None. Silent: this
    hook writes nothing to stderr (kiro-cli puts hook stderr in the model's
    context), so the reader's own messages are discarded."""
    import contextlib
    import io
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from neptune_memory import kiro_v3_turn
        with contextlib.redirect_stderr(io.StringIO()):
            return kiro_v3_turn.turn_response(cwd, session_id)
    except Exception:  # noqa: BLE001  (hook must never fail the turn)
        return None


def main():
    raw = sys.stdin.read(_MAX_STDIN)
    try:
        event = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return

    # kiro-cli V3 and Claude Code send PascalCase event names (UserPromptSubmit,
    # PostToolUse, Stop; Claude Code also SubagentStop, and PostToolUseFailure
    # for a tool call that failed, with "error" in place of tool_response).
    # Unknown names map to "" and are ignored: a newly handled event must be
    # added to this map as well as to the branches below.
    hook = {"userpromptsubmit": "userPromptSubmit", "posttooluse": "postToolUse",
            "posttoolusefailure": "postToolUse",
            "stop": "stop", "subagentstop": "stop"}.get(str(event.get("hook_event_name", "")).lower(), "")
    cwd = _sanitize(event.get("cwd", "") or os.getcwd())
    ts = int(time.time())
    tool = "-"
    tokens = 0

    if hook == "userPromptSubmit":
        cat = "prompt"
        text = event.get("prompt")
        tokens = len(text) // 4 if isinstance(text, str) else 0

    elif hook == "postToolUse":
        cat = "tool"
        tool = _sanitize(event.get("tool_name", "") or "?")
        inp = event.get("tool_input")
        resp = event.get("tool_response", event.get("error"))
        tokens = (len(json.dumps(inp)) if inp else 0) + (len(json.dumps(resp)) if resp else 0)
        tokens //= 4

    elif hook == "stop":
        cat = "response"
        text = event.get("assistant_response") or event.get("last_assistant_message")
        # kiro-cli V3's Stop carries neither key: the turn's text is in its
        # session log, which hooks/stop reads the same way (_v3_turn_response).
        if ("assistant_response" not in event and "last_assistant_message" not in event
                and os.environ.get("NEPTUNE_MEMORY_CLIENT") != "claude-code"):
            text = _v3_turn_text(event.get("cwd", "") or os.getcwd(), event.get("session_id"))
        tokens = len(text) // 4 if isinstance(text, str) else 0

    else:
        return

    if tokens == 0:
        return

    # Shorten home prefix
    home = str(Path.home())
    if cwd.startswith(home):
        cwd = "~" + cwd[len(home):]

    window = get_window_name()

    state_dir = _state_dir()
    log = _log_path(state_dir)

    # Rotate if needed
    _rotate(log, state_dir)

    # Append with O_NOFOLLOW, 0o600 permissions, header via f.tell()
    try:
        fd = os.open(str(log), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        return  # log file is symlink or inaccessible
    with os.fdopen(fd, "a") as f:
        if f.tell() == 0:
            f.write(_HEADER)
        f.write(f"{ts}\t{cwd}\t{window}\t{PANE}\t{SESSION}\t{TASK_ID}\t{cat}\t{tool}\t{tokens}\n")


if __name__ == "__main__":
    main()
