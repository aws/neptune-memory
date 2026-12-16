# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The harness session id of a run directory: the id that resumes it.

The prompt hook writes ``{run dir}/neptune-memory-state/harness-session`` on
every turn from the hook input's ``session_id``, which every harness that runs
our hook sends (kiro-cli, Claude Code). The fleet scripts copy it into the
window's workspace.json ``resume_id`` (``bin/tmux/tmux-agent-resume-id``), so
nothing has to read the id off the screen. One file per run directory: each
fleet agent has its own run directory.

@module neptune_memory.harness_session
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time

#: The file name under ``neptune-memory-state/``.
FILE_NAME = "harness-session"

#: The ids a resume flag may take (the fleet scripts' existing check).
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.-]{0,127}$")


#: The harness when the hook cannot tell which one ran it. The fleet copies
#: only kiro-cli records into resume_id, so an unknown one is never resumed.
UNKNOWN = "unknown"


def harness_of(session_id: str, env=None) -> str:
    """The harness that sent this hook its session_id.

    kiro-cli exports KIRO_SESSION_ID to every hook; it is kiro-cli only when
    that equals the payload's id. Otherwise NEPTUNE_MEMORY_CLIENT, which
    bin/setup bakes into Claude Code's hook commands; else UNKNOWN, never a
    guess (a Claude Code started by hand in a fleet folder has neither)."""
    env = os.environ if env is None else env
    if session_id and env.get("KIRO_SESSION_ID") == session_id:
        return "kiro-cli"
    return (env.get("NEPTUNE_MEMORY_CLIENT") or "").strip() or UNKNOWN


def path(run_dir: str) -> str:
    return os.path.join(run_dir, "neptune-memory-state", FILE_NAME)


def read(run_dir: str) -> dict | None:
    """The record, or None when it is missing or malformed."""
    try:
        with open(path(run_dir)) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    sid, harness = doc.get("session_id"), doc.get("harness")
    if not (isinstance(sid, str) and SESSION_ID_RE.match(sid) and isinstance(harness, str) and harness):
        return None
    return doc


def write(run_dir: str, harness: str, session_id: str) -> bool:
    """Record session_id for run_dir. True when the file was written; False
    when the id is invalid or already recorded. Raises OSError on I/O."""
    if not (isinstance(session_id, str) and SESSION_ID_RE.match(session_id) and harness):
        return False
    old = read(run_dir)
    if old and old["session_id"] == session_id and old["harness"] == harness:
        return False
    target = path(run_dir)
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    doc = {"harness": harness, "session_id": session_id,
           "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".harness-session-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.rename(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True
