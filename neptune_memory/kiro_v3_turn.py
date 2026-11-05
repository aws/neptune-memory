# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The current kiro-cli V3 turn's assistant text, from kiro's session log.

V3's Stop hook payload has no ``assistant_response``. kiro
writes each turn to ``~/.kiro/sessions/<sha256(cwd)[:16]>/<session_id>/
messages.jsonl`` and runs Stop hooks before that turn's ``turn_end``, so the
current turn is everything after the last ``turn_start``. The log is read
backwards from EOF: the cost is the size of the current turn, not of the
conversation.

Stdlib only. Shared by ``hooks/stop`` and the Slack bridge's Stop hook
(``agent-bridge-for-slack/notify-idle.sh``); bin/setup copies this file next
to the bridge scripts in ~/.kiro/hooks. Keep it the single reader.
"""

import errno
import hashlib
import json
import os
import re
import stat as stat_mod
import sys

TURN_MAX_BYTES = 8 * 1024 * 1024
READ_BLOCK = 64 * 1024
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")

#: Why the last turn_response() call returned None (None after a hit):
#: "bad_input", "no_log:<errno name>", "not_regular", "not_owner",
#: "no_turn_start". The stop hook records it in its StopEarlyReturn
#: telemetry; fixed words only, never a path or log content.
last_miss = None


def iter_lines_reverse(f, max_bytes):
    """Complete lines of binary file ``f``, newest first, scanning at most
    ``max_bytes`` back from EOF. A line cut by the bound is not yielded."""
    pos = os.fstat(f.fileno()).st_size
    floor = max(0, pos - max_bytes)
    pending = []
    while pos > floor:
        step = min(READ_BLOCK, pos - floor)
        pos -= step
        f.seek(pos)
        block = f.read(step)
        end = len(block)
        while True:
            i = block.rfind(b"\n", 0, end)
            if i == -1:
                pending.append(block[:end])
                break
            line = block[i + 1:end] + b"".join(reversed(pending))
            pending = []
            if line:
                yield line
            end = i
    if pos == 0 and pending:
        line = b"".join(reversed(pending))
        if line:
            yield line


def session_root(cwd):
    """kiro's session folder for *cwd*: ~/.kiro/sessions/<sha256(cwd)[:16]>.
    The single place that layout is spelled (hooks/stop counts folders in it)."""
    return os.path.join(os.path.expanduser("~"), ".kiro", "sessions",
                        hashlib.sha256(cwd.encode()).hexdigest()[:16])


def _open_log(root, parts):
    """Open root/<parts...> for reading without following a symlink at any
    component below ``root`` (each directory is opened O_NOFOLLOW relative
    to its parent), so a planted link cannot redirect the reader. The leaf
    is opened O_NONBLOCK: a FIFO there must not hang the hook."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dirfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in parts[:-1]:
            nxt = os.open(name, os.O_RDONLY | os.O_DIRECTORY | nofollow, dir_fd=dirfd)
            os.close(dirfd)
            dirfd = nxt
        return os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | nofollow, dir_fd=dirfd)
    finally:
        os.close(dirfd)


def turn_response(cwd, session_id, log_prefix="[NeptuneMemory hook] stop"):
    """The current V3 turn's assistant text (its Say segments, in order;
    "" for a turn with no Say, e.g. tool calls only), or None when this
    session has no readable log or its turn start is not within bound.
    A None sets ``last_miss`` to the reason."""
    global last_miss
    last_miss = None
    sid = str(session_id or "")
    if not isinstance(cwd, str) or not cwd or not SESSION_ID_RE.fullmatch(sid):
        last_miss = "bad_input"
        return None
    try:
        root = session_root(cwd)
        fd = _open_log(os.path.dirname(root),
                       (os.path.basename(root), sid, "messages.jsonl"))
    except OSError as e:
        last_miss = "no_log:" + errno.errorcode.get(e.errno, "OSError")
        return None
    except (ValueError, UnicodeEncodeError):
        last_miss = "bad_input"
        return None
    parts = []
    try:
        f = os.fdopen(fd, "rb")   # owns fd from here: closed on every path
    except OSError as e:
        os.close(fd)
        last_miss = "no_log:" + errno.errorcode.get(e.errno, "OSError")
        return None
    with f:
        try:
            st = os.fstat(fd)
        except OSError as e:
            last_miss = "no_log:" + errno.errorcode.get(e.errno, "OSError")
            return None
        if not stat_mod.S_ISREG(st.st_mode):
            last_miss = "not_regular"
            return None
        if st.st_uid != os.getuid():
            last_miss = "not_owner"
            return None
        for line in iter_lines_reverse(f, TURN_MAX_BYTES):
            if b'"turn_start"' not in line and b'"Say"' not in line:
                continue
            try:
                p = json.loads(line).get("payload")
            except Exception:  # noqa: BLE001 — malformed line
                continue
            if not isinstance(p, dict):
                continue
            if p.get("type") == "turn_start":
                return "\n\n".join(x.strip() for x in reversed(parts) if x.strip())
            if (p.get("type") == "assistant" and p.get("operationType") == "Say"
                    and isinstance(p.get("content"), str)):
                parts.append(p["content"])
    print(f"{log_prefix}: V3 turn start not found within "
          f"{TURN_MAX_BYTES >> 20} MiB of the session log", file=sys.stderr)
    last_miss = "no_turn_start"
    return None
