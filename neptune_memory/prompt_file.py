# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The prompt hand-off between hooks/userPromptSubmit and hooks/stop.

userPromptSubmit saves a turn's prompt in
<state folder>/last-prompt-<session>.json; that turn's Stop reads the file and
deletes it. Both hooks use this module, so the file name, the read and the
write have one definition. Both hold the state folder's lock while they read
and change the file: Claude Code runs the prompt hook for a message sent while
a turn runs, possibly while that turn's Stop runs.

A record is {"prompt": text} or, after Claude Code added a message to a saved
prompt, {"prompt": earlier + "\\n\\n" + message, "newest": message}.

Standard library only: the hooks import it on every turn.
"""
import contextlib
import errno
import json
import os
import re
import stat
import sys
import tempfile
import time

#: The name for hook input with no session id; hooks before 2.44 used it for
#: every session in the folder.
LEGACY_NAME = "last-prompt.json"


def file_name(hook_input):
    """The session's prompt file name: from the input's session_id, else
    KIRO_SESSION_ID; LEGACY_NAME without either."""
    session = hook_input.get("session_id") or os.environ.get("KIRO_SESSION_ID", "")
    key = re.sub(r"[^A-Za-z0-9._-]", "_", str(session))[:64]
    return f"last-prompt-{key}.json" if key else LEGACY_NAME


def is_prompt_file(name):
    """True for a file name file_name() gives."""
    return name == LEGACY_NAME or (name.startswith("last-prompt-") and name.endswith(".json"))


#: The temp file of save(), renamed to the prompt file when it is written.
_TEMP_PREFIX, _TEMP_SUFFIX = ".last-prompt-", ".tmp"


def is_save_temp(name):
    """True for the name of save()'s temp file. A save that was killed
    before its rename leaves one, with the prompt in it."""
    return name.startswith(_TEMP_PREFIX) and name.endswith(_TEMP_SUFFIX)


#: The state folder's lock file (see locked).
LOCK_NAME = ".state.lock"
#: How long locked() waits for the lock. A holder keeps it while it reads and
#: writes one small file. The limit keeps one that hangs, or is stopped, from
#: holding up the hooks of the folder: the Stop has 15 s (bin/setup).
LOCK_WAIT = 2.0


class LockBusy(Exception):
    """Raised by locked(folder, skip_if_busy=True) when another process held
    the folder's lock longer than LOCK_WAIT: the block did not run."""


def _report_busy(skipped):
    """The telemetry event StateLockBusy, for a lock another process held
    longer than LOCK_WAIT. Imported here only: the hooks import this module on
    every turn, and the lock is rarely held that long."""
    try:
        from neptune_memory.telemetry import emit
        emit("StateLockBusy", int(LOCK_WAIT * 1000), "timeout", component="hooks",
             properties={"skipped": skipped})
    except Exception:
        pass  # telemetry must never break the hook


def _say(msg):
    """A lock message. In a hook process it goes to the hook diagnostics log
    (steering._diag), not to stderr: kiro-cli puts a hook's stderr in the
    model's context. Elsewhere (tests, CLI) it goes to stderr."""
    try:
        from neptune_memory.steering import _diag
    except Exception:
        print(msg, file=sys.stderr)
        return
    _diag(msg)


@contextlib.contextmanager
def locked(folder, skip_if_busy=False):
    """Hold an exclusive flock on <folder>/.state.lock while the block runs.

    The lock is on a regular file open for writing: NFS takes flock() locks
    as fcntl() locks, and an exclusive one needs a file open for writing (a
    lock on the folder, which opens for reading only, failed there). When the
    file cannot be made or the file system takes no locks, the block runs
    without the lock, and a line says so (_say: the hook diagnostics log in a
    hook process). (Not for a folder that does not exist: it has nothing to
    guard.)

    When another process holds the lock longer than LOCK_WAIT, the block runs
    without it too, unless skip_if_busy: then the block does not run, and
    LockBusy is raised. A change to a state file (read, change, write) passes
    skip_if_busy: without the lock it could undo what the holder writes. A
    prompt saved or taken goes on: without it the turn has no prompt. Both
    cases are said (_say) and recorded as the telemetry event
    StateLockBusy."""
    fd = None
    busy = False
    try:
        import fcntl
        fd = os.open(os.path.join(folder, LOCK_NAME),
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                # EACCES: what some NFS servers give for a held lock
                held = isinstance(e, BlockingIOError) or e.errno in (errno.EACCES, errno.EAGAIN)
                if not held:
                    raise
                if time.monotonic() >= deadline:
                    busy = True
                    break
                time.sleep(0.01)
    except (ImportError, OSError) as e:
        if fd is not None:
            os.close(fd)
            fd = None
        if not isinstance(e, (ImportError, FileNotFoundError)):
            _say(f"[NeptuneMemory] {folder}: going on without the folder's lock: {e}")
    if busy:
        os.close(fd)
        fd = None
        _report_busy(skip_if_busy)
        held_for = f"another process held it for {LOCK_WAIT:g} s"
        if skip_if_busy:
            _say(f"[NeptuneMemory] {folder}: state file not saved: {held_for}")
            raise LockBusy(held_for)
        _say(f"[NeptuneMemory] {folder}: going on without the folder's lock: {held_for}")
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def load(path):
    """The record saved at path, or None (no file, a symlink, not a regular
    file we own, not a JSON object with a text prompt)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        with os.fdopen(fd, "r") as f:
            fd = -1  # closed by the with block
            data = json.load(f)
    except (OSError, ValueError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(data, dict) or not isinstance(data.get("prompt"), str):
        return None
    if not isinstance(data.get("newest", ""), str):
        data.pop("newest")
    return data


def save(path, record):
    """Write the record atomically: a temp file (mode 0600) in the same folder,
    then a rename, so a reader never sees half a file. A symlink at path is
    replaced, not followed. Raises OSError."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=_TEMP_PREFIX, suffix=_TEMP_SUFFIX)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(record, f)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def take(path):
    """load(path), then delete the file if it was ours to read."""
    record = load(path)
    if record is not None:
        with contextlib.suppress(OSError):
            os.unlink(path)
    return record


def shorten(text, newest, cap):
    """text cut to cap characters. When text ends with newest (the message
    Claude Code added last), the older text is cut instead: the answer
    replies to that message. The older text keeps at least its first tenth
    of cap, the start of the turn (often a short request), so a newest
    message too long for the rest is cut itself."""
    if len(text) <= cap or not newest or not text.endswith(newest):
        return text[:cap]
    older = text[:len(text) - len(newest)]
    head = min(len(older), cap // 10)
    if len(newest) <= cap - head - 1:
        return older[:cap - len(newest) - 1] + "…" + newest
    if not head:
        return newest[:cap - 1] + "…"
    return older[:head] + "…" + newest[:cap - head - 2] + "…"
