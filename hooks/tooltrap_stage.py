#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tooltrap S3 staging — upload tool call events as Resources linked to Episodes.

Called from the stop hook after episode creation. Reads the tooltrap JSONL
for the current session, builds Resource documents for each PostToolUse
event (with output), and returns them for the stop hook to upload and link.

This module contains the pure logic (no graph I/O except _redact_secrets
for CN-005 compliance). The stop hook handles the actual S3 upload, graph
node creation, and Episode linkage using existing graph.py infrastructure.
"""

import contextlib
import errno
import glob
import hashlib
import json
import os
import platform
import re
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # no flock (Windows): a claim relies on the rename alone
    fcntl = None

from neptune_memory.vocab import (
    DCTERMS_IS_PART_OF,
    MEMORY_RESOURCE,
    MEMORY_TOOL_ACTION,
)

# ToolAction → Episode linkage uses dcterms:isPartOf (child → container),
# consistent with all other containment edges in the IA (ARCHITECTURE.md).
# The stop hook creates: _store_edge(rid, DCTERMS_IS_PART_OF, eid).
TOOLACTION_TO_EPISODE_EDGE = DCTERMS_IS_PART_OF

# Concurrent S3 PUTs while staging one turn's ToolActions.
_UPLOAD_WORKERS = 8


def _default_tool_events_dir() -> str:
    """Default tool-events directory, matching tooltrap.py."""
    return os.environ.get(
        "NEPTUNE_MEMORY_TOOL_EVENTS_DIR",
        str(Path.home() / ".local" / "share" / "neptune-memory" / "tool-events"),
    )


#: How long the stop hook waits for a tool-call hook to finish its write to a
#: file the stop hook claimed. A write holds its lock for microseconds, so the
#: wait ends at once unless a writer stopped in the middle of its write. The
#: limit keeps such a writer from stopping the Stop hook; the line it writes
#: after the limit is lost with the file.
_CLAIM_LOCK_WAIT = 1.0
_CLAIM_LOCK_STEP = 0.01

#: Claimed files this process read without their lock, because the file
#: system takes no locks (hooks/stop reports the number in telemetry): a line
#: a tool call writes during the read may then be lost.
unlocked_reads = 0


def _within(path: str, base: str) -> bool:
    """True if path resolves to base or to a path inside it."""
    try:
        real = os.path.realpath(path)
        real_base = os.path.realpath(base)
    except (OSError, ValueError):
        return False
    return real.startswith(real_base + os.sep) or real == real_base


#: The end of a claimed file's name: .claimed-<pid>-<time>.jsonl (see _claim).
_CLAIMED = re.compile(r"\.claimed-(\d+)-\d+(\.jsonl)?$")


def _claim(filepath: str, base: str) -> str | None:
    """Rename a session's event file to a name of this stop hook's own, so
    tool events written from now on go to a new file at filepath, for the
    next stop hook. Returns the new path, or None if the file is gone or
    outside base. The new name ends in .jsonl but not in _<session>.jsonl:
    find_tooltrap_events does not see it, unless the stop hook that claimed
    it no longer runs (_claimer_gone), and cleanup_stale_events removes it
    after a day if no caller consumed it."""
    if not _within(filepath, base):
        return None
    name = os.path.basename(filepath)
    stem = _CLAIMED.sub("", name) if _CLAIMED.search(name) else name
    stem = stem[:-len(".jsonl")] if stem.endswith(".jsonl") else stem
    claimed = os.path.join(os.path.dirname(filepath),
                           f"{stem}.claimed-{os.getpid()}-{time.time_ns()}.jsonl")
    try:
        os.rename(filepath, claimed)
    except OSError:
        return None
    # cleanup_stale_events goes by the time of the last write: the day it
    # keeps a claimed file starts now.
    with contextlib.suppress(OSError):
        os.utime(claimed, follow_symlinks=False)
    return claimed


def _this_host() -> str:
    """This host's folder name, as hooks/tooltrap.py makes it (_safe). That
    module is not imported: it exits on import when tooltrap is off."""
    host = platform.node().split(".")[0]
    if (not host or "/" in host or "\\" in host or ".." in host
            or host in (".", "..") or "\x00" in host):
        return "unknown"
    return host[:64]


def _claimer_gone(path: str) -> bool:
    """True when the stop hook that claimed path, whose pid is in the name,
    no longer runs. A stop hook that ends puts what it claimed in
    quarantine or deletes it; one that is killed (SIGKILL) leaves it. A pid
    names a process of this host only: the caller looks in this host's
    folders only. A pid that another user's process has now means the
    claimer is gone (the folder is this user's); one that a process of this
    user has again keeps the file until cleanup_stale_events deletes it."""
    m = _CLAIMED.search(os.path.basename(path))
    if not m:
        return False
    pid = int(m.group(1))
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def _wait_for_writers(fd: int) -> None:
    """Lock a claimed file before it is read. A tool-call hook holds a shared
    lock from its check that the path still names its file to the end of its
    write (hooks/tooltrap.py), so a line it writes to this file is in what is
    read next. Gives up after _CLAIM_LOCK_WAIT seconds. EACCES is a held
    lock too (some NFS servers give it for one); where the file system takes
    no locks, the read is counted in unlocked_reads."""
    global unlocked_reads
    if fcntl is None:
        return
    deadline = time.monotonic() + _CLAIM_LOCK_WAIT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as e:
            if not (isinstance(e, BlockingIOError) or e.errno in (errno.EACCES, errno.EAGAIN)):
                unlocked_reads += 1  # no flock on this filesystem
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(_CLAIM_LOCK_STEP)


def _safe_read_lines(filepath: str, base: str, exclusive: bool = False) -> list[str]:
    """Read lines from a file with O_NOFOLLOW + fstat + realpath validation (CN-034).

    exclusive: lock the file first (see _wait_for_writers); for claimed files.
    Returns empty list on any safety violation or I/O error.
    """
    # Validate resolved path stays within the base directory
    try:
        real = os.path.realpath(filepath)
        real_base = os.path.realpath(base)
        if not real.startswith(real_base + os.sep) and real != real_base:
            return []
    except (OSError, ValueError):
        return []

    try:
        # Open for writing too when it is locked: NFS takes flock() locks as
        # fcntl() locks, and an exclusive one needs a file open for writing.
        # A file this user may only read (mode 0400) is read all the same:
        # taken as empty, it would be deleted with its events.
        try:
            fd = os.open(filepath, (os.O_RDWR if exclusive else os.O_RDONLY) | os.O_NOFOLLOW)
        except PermissionError:
            if not exclusive:
                raise
            fd = os.open(filepath, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            fd = -1  # prevent double-close in finally
            return []
        if exclusive:
            _wait_for_writers(fd)
        f = os.fdopen(fd, "r", errors="replace")
        fd = -1  # ownership transferred to f
        with f:
            return f.readlines()
    except OSError:
        pass
    finally:
        if fd >= 0:
            os.close(fd)
    return []


def _safe_delete(filepath: str, base: str) -> bool:
    """Delete a file with O_NOFOLLOW + fstat + realpath validation.

    Renames the file to a .consumed name, then unlinks that name: if the
    unlink fails, find_tooltrap_events no longer sees the file, and
    cleanup_stale_events removes it later. The rename does not protect a
    writer that still has the file open: a line it writes now is lost. The
    stop hook therefore claims a file before it reads it
    (find_tooltrap_events with claim=True), which moves writers to a new file.

    O_NOFOLLOW + fstat before rename verifies the file is a regular file
    owned by us. Note: there is a residual TOCTOU gap between fstat and
    rename (fd is closed before rename operates on the path). This is
    acceptable — the attacker would need to replace the file between
    close and rename within the same owner-only directory (0o700).
    """
    try:
        real = os.path.realpath(filepath)
        real_base = os.path.realpath(base)
        if not real.startswith(real_base + os.sep) and real != real_base:
            return False
    except (OSError, ValueError):
        return False

    # Open with O_NOFOLLOW to verify it's a regular file we own
    try:
        fd = os.open(filepath, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return False
    finally:
        os.close(fd)

    consumed_path = filepath + ".consumed"
    try:
        os.rename(filepath, consumed_path)
    except OSError:
        return False
    # Rename succeeded — file is undiscoverable by find_tooltrap_events.
    # Unlink is best-effort cleanup; .consumed files caught by cleanup_stale_events.
    try:
        os.unlink(consumed_path)
    except OSError:
        pass
    return True


def find_tooltrap_events(
    session_id: str,
    tool_events_dir: str | None = None,
    claim: bool = False,
) -> tuple[list[dict], list[str]]:
    """Find PostToolUse events with output for the given session.

    Searches the tooltrap JSONL directory tree for files matching the
    session ID. Returns only postToolUse entries that have an output
    field, or a tool_error for a call that failed (Claude Code's
    PostToolUseFailure): the complete tool call records worth staging.

    Does NOT consume (delete) files — the caller is responsible for
    calling consume_tooltrap_files() after successful staging to
    avoid data loss on partial failure.

    claim=True (the stop hook) first renames each file to a name of its
    own (_claim), then reads it under an exclusive lock. Tool calls that
    run while the caller stages (a background subagent's, say) then write
    to a new file at the old name, for the next stop hook; without the
    claim, consuming the file deleted them. The returned paths are the
    claimed files, all of them: the caller must consume or quarantine each.
    It also claims the files of the session that a stop hook of this host
    claimed and then was killed with (_claimer_gone): their events go with
    this turn's episode, as do those of a turn that had no Stop.

    Args:
        session_id: kiro-cli session ID
        tool_events_dir: Override tool-events root dir (for testing)
        claim: Claim the files before reading them (see above)

    Returns:
        Tuple of (events, file_paths):
        - events: list of parsed event dicts, ordered by timestamp
        - file_paths: list of JSONL file paths that were read
          (pass to consume_tooltrap_files after successful staging)
    """
    base = tool_events_dir or _default_tool_events_dir()
    if not os.path.isdir(base):
        return [], []

    # Tooltrap filenames: {cwd_slug}_{session_prefix}.jsonl
    # Session prefix is first 32 chars of sanitized session ID
    safe_session = re.sub(r'[^a-zA-Z0-9._-]', '_', session_id)[:32]

    # Search today's and yesterday's date directories — covers midnight
    # rollover without the O(days × files) storm of recursive **.
    # Old files beyond yesterday should have been consumed on their day;
    # cleanup_stale_events handles stragglers after 24h.
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    dates = [now.strftime("%Y-%m-%d"),
             (now - timedelta(days=1)).strftime("%Y-%m-%d")]

    matches = []
    for date in dates:
        pattern = os.path.join(base, "**", date, f"*_{safe_session}.jsonl")
        matches.extend(glob.glob(pattern, recursive=True))
    if claim:
        host = _this_host()
        for date in dates:
            pattern = os.path.join(base, "**", date, f"*_{safe_session}.claimed-*.jsonl")
            matches.extend(p for p in glob.glob(pattern, recursive=True)
                           if Path(p).parent.parent.name == host and _claimer_gone(p))
        matches = [c for c in (_claim(p, base) for p in matches) if c]

    events = []
    read_files = []
    for filepath in matches:
        lines = _safe_read_lines(filepath, base, exclusive=claim)
        if not lines and not claim:
            continue

        read_files.append(filepath)
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue  # skip malformed lines

            # Only stage postToolUse events that have output, or the
            # tool_error of a failed call
            # kiro-cli V3 capitalizes event names (PostToolUse).
            if str(entry.get("event", "")).lower() != "posttooluse":
                continue
            if "output" not in entry and not entry.get("tool_error"):
                continue

            events.append(entry)

    # Sort by timestamp for consistent ordering
    events.sort(key=lambda e: e.get("ts", 0))
    return events, read_files


def consume_tooltrap_files(file_paths: list[str],
                           tool_events_dir: str | None = None) -> int:
    """Delete JSONL files after successful staging.

    Call ONLY after all events have been successfully staged to S3.
    Each file is deleted with _safe_delete.

    Args:
        file_paths: Paths returned by find_tooltrap_events
        tool_events_dir: Base directory for realpath validation

    Returns:
        Number of files consumed.
    """
    base = tool_events_dir or _default_tool_events_dir()
    consumed = 0
    for filepath in file_paths:
        if _safe_delete(filepath, base):
            consumed += 1
    return consumed


def quarantine_tooltrap_files(file_paths: list[str],
                              tool_events_dir: str | None = None) -> int:
    """Move JSONL files to a .failed/ sibling directory on staging failure.

    Prevents misattribution (files are no longer discoverable by
    find_tooltrap_events) while preserving data for manual recovery
    until cleanup_stale_events deletes it, a day after the quarantine.

    Args:
        file_paths: Paths returned by find_tooltrap_events
        tool_events_dir: Base directory for realpath validation

    Returns:
        Number of files quarantined.
    """
    base = tool_events_dir or _default_tool_events_dir()
    quarantined = 0
    for filepath in file_paths:
        try:
            real = os.path.realpath(filepath)
            real_base = os.path.realpath(base)
            if not real.startswith(real_base + os.sep) and real != real_base:
                continue
        except (OSError, ValueError):
            continue

        failed_dir = os.path.join(os.path.dirname(filepath), ".failed")
        try:
            # O_NOFOLLOW + fstat: verify not a symlink and owned by us
            # (consistent with _safe_delete / _safe_read_lines, CN-034)
            fd = -1
            try:
                fd = os.open(filepath, os.O_RDONLY | os.O_NOFOLLOW)
                st = os.fstat(fd)
                if st.st_uid != os.getuid():
                    continue  # not our file
            except OSError:
                continue
            finally:
                if fd >= 0:
                    os.close(fd)

            os.makedirs(failed_dir, mode=0o700, exist_ok=True)
            name = os.path.basename(filepath)
            # Insert timestamp+pid before .jsonl to keep extension for cleanup globs
            if name.endswith(".jsonl"):
                name = f"{name[:-6]}.{int(time.time())}.{os.getpid()}.jsonl"
            else:
                name = f"{name}.{int(time.time())}.{os.getpid()}"
            dest = os.path.join(failed_dir, name)
            os.rename(filepath, dest)
            quarantined += 1
            # cleanup_stale_events goes by the time of the last write
            with contextlib.suppress(OSError):
                os.utime(dest, follow_symlinks=False)
        except OSError:
            pass
    return quarantined


def cleanup_stale_events(
    tool_events_dir: str | None = None,
    max_age_hours: int = 24,
) -> int:
    """Remove stale tooltrap JSONL files older than max_age_hours.

    Called by hooks/stop at the end of every Stop and SubagentStop, at most
    once an hour, to clean up files no stop hook consumed (a session that
    ended mid-turn, a subagent that ran after the last stop, a stop hook
    that was stopped after its claim). These files contain unredacted tool
    I/O and should not persist.

    A session's file that tooltrap.py may still write to (an idle session
    can wake) is taken as a stop hook takes it (_delete_stale_event_file),
    so a line written during the clean-up is kept.

    Args:
        tool_events_dir: Override tool-events root dir (for testing)
        max_age_hours: Delete files older than this (default 24h)

    Returns:
        Number of files deleted.
    """
    base = tool_events_dir or _default_tool_events_dir()
    if not os.path.isdir(base):
        return 0

    cutoff = time.time() - (max_age_hours * 3600)
    deleted = 0

    for filepath in glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True) + \
                   glob.glob(os.path.join(base, "**", "*.jsonl.consumed"), recursive=True) + \
                   glob.glob(os.path.join(base, "**", ".failed", "*.jsonl"), recursive=True) + \
                   glob.glob(os.path.join(base, "**", ".failed", "*.jsonl.consumed"), recursive=True):
        # Validate path before operating on it
        try:
            real = os.path.realpath(filepath)
            real_base = os.path.realpath(base)
            if not real.startswith(real_base + os.sep):
                continue
        except (OSError, ValueError):
            continue

        try:
            # Use O_NOFOLLOW + fstat for safe mtime check
            fd = os.open(filepath, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                    continue
                if st.st_mtime < cutoff:
                    os.close(fd)
                    fd = -1
                    live = (os.path.basename(os.path.dirname(filepath)) != ".failed"
                            and filepath.endswith(".jsonl")
                            and not _CLAIMED.search(os.path.basename(filepath)))
                    if (_delete_stale_event_file(filepath, base, st.st_size) if live
                            else _safe_delete(filepath, base)):
                        deleted += 1
            finally:
                if fd >= 0:
                    os.close(fd)
        except OSError:
            continue

    # Remove the date folders (and their .failed folders) this emptied, but
    # only those dated before yesterday (UTC): tooltrap writes into today's
    # folder, and quarantine into the folder of a file it was given (today's
    # or yesterday's), so removing one of those could drop that write. The
    # graph, user and host folders above them stay.
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    for dirpath, _dirnames, _filenames in os.walk(base, topdown=False):
        date_dir = (os.path.dirname(dirpath) if os.path.basename(dirpath) == ".failed"
                    else dirpath)
        date = os.path.basename(date_dir)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or date >= yesterday:
            continue
        try:
            os.rmdir(dirpath)  # fails on a folder that is not empty
        except OSError:
            pass

    return deleted


def _delete_stale_event_file(filepath: str, base: str, size: int) -> bool:
    """Delete a session's stale event file (size bytes when it was found
    stale) as a stop hook takes one: rename it first (_claim), so a tool call
    from then on writes a new file at the path, then take its lock, so a
    write that began before the rename ends first (_wait_for_writers). A file
    that got a line meanwhile is kept under its claimed name: the next stop
    hook of the session takes it once this process has ended
    (_claimer_gone). True when the file was deleted."""
    claimed = _claim(filepath, base)
    if not claimed:
        return False
    try:
        try:
            fd = os.open(claimed, os.O_RDWR | os.O_NOFOLLOW)
        except PermissionError:
            fd = os.open(claimed, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        _wait_for_writers(fd)
        if os.fstat(fd).st_size != size:
            return False  # a line came in: keep it for the session
    finally:
        os.close(fd)
    return _safe_delete(claimed, base)


def build_resource_content(event: dict, redact: bool = False) -> str:
    """Build the JSON content body for a ToolAction Resource.

    The content is a JSON document containing the tool call metadata,
    input, and output. This gets uploaded to S3 as the Resource body.

    Args:
        event: A postToolUse event dict from tooltrap JSONL
        redact: If True, apply secret redaction via graph.py
            _redact_secrets (detect-secrets based, CN-005)

    Returns:
        JSON string of the tool action content.
    """
    content = {
        "tool": event.get("tool", "unknown"),
        "ts": event.get("ts"),
        "session": event.get("session"),
        "cwd": event.get("cwd"),
        "input": event.get("input", {}),
        "output": event.get("output", {}),
    }
    for key in ("tool_use_id", "tool_error", "is_interrupt"):
        if event.get(key):
            content[key] = event[key]

    text = json.dumps(content, indent=2, default=str)
    if redact:
        from neptune_memory.graph import _redact_secrets
        text, _warnings = _redact_secrets(text)
    return text


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def tool_title(name) -> str:
    """Return a node-safe title for a tool call: the command, not its arguments.

    Hosts like KiroCrew report a shell call's "name" as the whole command
    line, so ``curl -H 'Authorization: Bearer ...'`` or
    ``AWS_SECRET_ACCESS_KEY=... aws s3 ls`` would land verbatim in a
    searchable, embedded ``dcterms:title`` and in the Episode's
    ``tools_used``. Secret scanners miss many of these (bearer headers,
    ``mysql -p...``), so keep only the first token that is not an env
    assignment, with any ``=value`` dropped. The full line stays in the
    redacted S3 body. A plain tool name (``execute_bash``,
    ``@example-mcp/FetchPage``) comes through unchanged.
    """
    tokens = str(name or "").split()
    head = next((t for t in tokens if not _ENV_ASSIGN_RE.match(t)),
                tokens[0] if tokens else "")
    head = head.split("=", 1)[0].strip("'\"`")
    return head[:256] or "unknown"


def build_resource_doc(
    event: dict,
    seq: int,
    scope_id: str | None = None,
) -> dict:
    """Build the JSON-LD document for a ToolAction Resource node.

    This produces the doc dict that _store_jsonld expects. The caller
    is responsible for setting @id (resource ID) and source (S3 URI)
    after uploading the content.

    Args:
        event: A postToolUse event dict from tooltrap JSONL
        seq: Sequence number (call order within the turn)
        scope_id: Optional scope to assign the resource to

    Returns:
        JSON-LD document dict ready for _store_jsonld (minus @id and source).
    """
    doc = {
        "@type": [MEMORY_RESOURCE, MEMORY_TOOL_ACTION],
        "title": tool_title(event.get("tool")),
        "format": "application/json",
        "seq": seq,
        "creator": os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli"),
    }

    if scope_id:
        doc["dcterms:isPartOf"] = scope_id

    return doc


def stage_tool_actions(
    events: list[dict],
    episode_id: str,
    scope_id: str | None = None,
    interaction_id: str | None = None,
    on_upload_error=None,
    log=None,
    creator: str | None = None,
    out_of_time=None,
) -> int:
    """Upload tool events to S3 and link them to an Episode as ToolActions.

    Shared by ``hooks/stop`` (kiro-cli sessions) and ``neptune-memory-capture``
    (host integrations that own the turn lifecycle, e.g. KiroCrew), so both
    write the same shape: one ``memory:ToolAction`` per event, content in S3,
    ``dcterms:isPartOf`` the Episode (and the scope when given), chained with
    ``memory:precededBy`` and headed by the Episode's ``memory:chainHead``.

    All-or-nothing. S3 uploads run first: one probe PUT, then the rest in
    parallel (``_UPLOAD_WORKERS``). If any fails, uploads not yet started are
    cancelled and the already-uploaded objects are deleted and nothing is written to the
    graph. The parent Episode is checked first; a missing one raises before
    any upload. The graph writes are one CypherBatch (one transaction),
    MERGE-based on ToolAction ids derived from (episode, seq), so a retry
    converges instead of duplicating. If the batch raises, the ToolActions
    are read back first: committed -> success; absent -> the uploads are
    deleted; unknown -> the uploads are kept (never a node pointing at a
    deleted object).

    Args:
        events: postToolUse-shaped dicts (``tool``, ``input``, ``output``,
            ``ts``, optional ``session``/``cwd``), in call order
        episode_id: The parent Episode, which must already exist in the graph
        scope_id: Optional scope the ToolActions also belong to
        interaction_id: Optional Interaction for ``prov:wasGeneratedBy``
        on_upload_error: Optional ``callable(event, exc)`` for telemetry
        creator: ``dcterms:creator`` for every ToolAction (default: the
            ``NEPTUNE_MEMORY_AGENT_NAME`` env, else ``kiro-cli``)
        log: Optional ``callable(str)`` for diagnostics (default: stderr)
        out_of_time: Optional ``callable() -> bool``, True once the caller's
            time budget is spent. Checked before the first upload, before the
            rest fan out, and before the graph batch; when True, the uploads
            done so far are deleted and RuntimeError is raised, so the caller
            quarantines the events before its own time limit.

    Returns:
        Number of ToolActions written (0 on empty input).

    Raises:
        RuntimeError: when staging failed and nothing was written. The caller
            decides whether to quarantine the source events.
    """
    import sys

    if not events:
        return 0
    if log is None:
        def log(msg):
            print(f"[NeptuneMemory] {msg}", file=sys.stderr)

    from neptune_memory.graph import (
        _upload_resource_to_s3, _iri, _s3_client, _resolve_id, _query_read,
        CypherBatch, _now as _graph_now,
        chain_link_deferred, chain_head_swap_deferred,
    )
    from neptune_memory.vocab import (
        DCTERMS_CREATED, DCTERMS_TITLE, DCTERMS_FORMAT,
        DCTERMS_SOURCE, DCTERMS_CREATOR, MEMORY_SEQ,
        MEMORY_EPISODE, PROV_GENERATED_BY,
    )

    def _full(ref):
        try:
            return _resolve_id(ref)
        except Exception:
            return ref

    # Ids are full IRIs: the MATCHes below compare {id: $x} exactly, and a
    # caller handing over a short form ("episode/E-..", e.g. a _store_jsonld
    # result) would commit the ToolAction nodes while every edge MATCHed zero
    # rows, leaving orphans. Resolve once and confirm the Episode exists
    # before uploading or writing anything.
    episode_iri = _full(episode_id)
    scope_iri = _full(scope_id) if scope_id else None
    iid = _full(interaction_id) if interaction_id else None
    try:
        found = _query_read(
            f"MATCH (ep:`{MEMORY_EPISODE}` {{id: $eid}}) RETURN ep.id AS id",
            {"eid": episode_iri})
    except Exception as exc:
        raise RuntimeError(f"tool action episode check failed: {exc}") from exc
    if not found:
        raise RuntimeError(f"tool action parent episode not found: {episode_iri}")

    def _tool_action_id(seq: int) -> str:
        # Deterministic per (episode, call): a retried job MERGEs onto the
        # nodes a committed attempt wrote. 12 hex, like other derived ids.
        digest = hashlib.sha256(f"{episode_iri}#{seq}".encode()).hexdigest()
        return _iri("resource", f"R-{digest[:12]}")

    def _delete_uploaded(staged):
        for _rid, s3_uri in staged:
            if s3_uri and s3_uri.startswith("s3://"):
                parts = s3_uri[5:].split("/", 1)
                if len(parts) == 2:
                    try:
                        _s3_client().delete_object(Bucket=parts[0], Key=parts[1])
                    except Exception:
                        pass

    # Phase 1: S3 uploads (pre-batch), in parallel. One PUT per event, serially,
    # was the measured cost (~1s+ per event) that pushed a 19-34 event turn past
    # the host's capture budget. Content and ids are built up front on this
    # thread; only the PUTs fan out. The client is created once before the pool
    # (boto3 clients are thread-safe; their lazy creation is not).
    from concurrent.futures import ThreadPoolExecutor, as_completed

    prepared: list[tuple[int, dict, str, bytes, str]] = []
    try:
        for seq, evt in enumerate(events):
            tool_name = str(evt.get("tool", "unknown"))
            safe_tool = re.sub(r'[^a-zA-Z0-9._-]', '_', tool_name)[:64]
            content = build_resource_content(evt, redact=True)
            prepared.append((seq, evt, _tool_action_id(seq),
                             content.encode("utf-8", errors="replace"),
                             f"{safe_tool}_{seq}.json"))
    except Exception as exc:
        raise RuntimeError(f"tool action staging failed: {exc}") from exc

    def _put(item):
        _seq, _evt, rid, raw, filename = item
        return _upload_resource_to_s3(raw, rid, content_type="application/json",
                                      filename=filename)

    results: list = [None] * len(prepared)
    errors: list[tuple[dict, Exception]] = []

    def _record(i, exc):
        evt = prepared[i][1]
        errors.append((evt, exc))
        log(f"tooltrap S3 upload failed for {evt.get('tool', '?')}: {exc}")
        if on_upload_error:
            try:
                on_upload_error(evt, exc)
            except Exception:
                pass

    def _no_time(stage):
        if out_of_time is not None and out_of_time():
            log(f"tooltrap: no time left {stage}; staging of "
                f"{len(prepared)} events stops")
            return True
        return False

    if _no_time("to stage"):
        raise RuntimeError("tool action staging out of time")
    timed_out = False

    # Circuit breaker: the first PUT runs alone as a probe, so an S3 outage or
    # dead credentials costs one call, not one per event. Once it succeeds the
    # rest fan out; any failure cancels the uploads not yet started.
    # Everything in this phase raises RuntimeError on failure, per the
    # docstring: a botocore error from client setup (NoRegionError, credential
    # resolution) must not escape as another type, or hooks/stop's
    # `except RuntimeError` skips consume/quarantine and the event files are
    # attached to the next turn.
    try:
        _s3_client()
        try:
            results[0] = _put(prepared[0])
        except Exception as exc:
            _record(0, exc)
        timed_out = (not errors and len(prepared) > 1
                     and _no_time("after the first upload"))
        if not errors and not timed_out and len(prepared) > 1:
            workers = min(_UPLOAD_WORKERS, len(prepared) - 1)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(_put, prepared[i]): i
                           for i in range(1, len(prepared))}
                for fut in as_completed(futures):
                    i = futures[fut]
                    if fut.cancelled():
                        continue
                    try:
                        results[i] = fut.result()
                    except Exception as exc:
                        _record(i, exc)
                        for other in futures:
                            other.cancel()
    except Exception as exc:
        _delete_uploaded([(prepared[i][2], uri) for i, uri in enumerate(results)
                          if uri is not None])
        raise RuntimeError(f"tool action S3 staging failed: {exc}") from exc
    if errors:
        log(f"tooltrap: {len(errors)} S3 upload failure(s), bailing "
            f"({sum(r is None for r in results) - len(errors)} events not attempted)")

    staged: list[tuple[str, str, dict]] = []
    try:
        for (seq, evt, rid, _raw, _fn), s3_uri in zip(prepared, results):
            if s3_uri is not None:
                doc = build_resource_doc(evt, seq=seq, scope_id=scope_id)
                if creator:
                    doc["creator"] = creator
                staged.append((rid, s3_uri, doc))
    except Exception as exc:
        # Same contract as the upload phase: never a non-RuntimeError, and
        # never orphaned uploads.
        _delete_uploaded([(prepared[i][2], uri) for i, uri in enumerate(results)
                          if uri is not None])
        raise RuntimeError(f"tool action staging failed: {exc}") from exc

    uploaded = [(rid, uri) for rid, uri, _doc in staged]
    if errors:
        _delete_uploaded(uploaded)
        raise RuntimeError(f"tool action S3 staging failed "
                           f"({len(errors)}/{len(prepared)} uploads)")
    if timed_out or _no_time("for the graph batch"):
        _delete_uploaded(uploaded)
        raise RuntimeError("tool action staging out of time")

    # Phase 2: one atomic batch.
    rids = [rid for rid, _uri, _doc in staged]
    try:
        batch = CypherBatch()
        ts = _graph_now()
        chain_head = None
        for rid, s3_uri, doc in staged:
            # MERGE on the deterministic (episode, seq) id: re-running a job
            # that already committed converges instead of duplicating.
            batch.add(
                f"MATCH (ep:`{MEMORY_EPISODE}` {{id: $eid}}) "
                f"MERGE (n:`{MEMORY_RESOURCE}`:`{MEMORY_TOOL_ACTION}` {{id: $rid}}) "
                f"ON CREATE SET n.`{DCTERMS_TITLE}` = $title, "
                f"n.`{DCTERMS_FORMAT}` = $fmt, n.`{DCTERMS_SOURCE}` = $src, "
                f"n.`{MEMORY_SEQ}` = $seq, n.`{DCTERMS_CREATOR}` = $creator, "
                f"n.`{DCTERMS_CREATED}` = datetime($ts) "
                f"MERGE (n)-[:`{DCTERMS_IS_PART_OF}`]->(ep)",
                {"rid": rid, "eid": episode_iri,
                 "title": doc.get("title", "unknown"),
                 "fmt": "application/json", "src": s3_uri,
                 "seq": doc.get("seq", 0), "ts": ts,
                 "creator": doc.get("creator", "kiro-cli")})
            if iid:
                batch.add(
                    f"MATCH (ta:`{MEMORY_TOOL_ACTION}` {{id: $rid}}), (i {{id: $iid}}) "
                    f"MERGE (ta)-[:`{PROV_GENERATED_BY}`]->(i)",
                    {"rid": rid, "iid": iid})
            if scope_iri:
                batch.add(
                    f"MATCH (ta:`{MEMORY_TOOL_ACTION}` {{id: $rid}}), (sc {{id: $scid}}) "
                    f"MERGE (ta)-[:`{DCTERMS_IS_PART_OF}`]->(sc)",
                    {"rid": rid, "scid": scope_iri})
            if chain_head:
                chain_link_deferred(batch, rid, chain_head, MEMORY_TOOL_ACTION)
            chain_head = rid
        if chain_head:
            chain_head_swap_deferred(batch, episode_iri, chain_head,
                                     MEMORY_EPISODE, MEMORY_TOOL_ACTION)
        batch.execute(retry_on_conflict=True)  # MERGE-based: retry converges
    except Exception as exc:
        # Ambiguous: a client-side timeout can follow a server-side commit.
        # Deleting the S3 objects then would leave ToolActions whose
        # dcterms:source points nowhere, so read back first.
        log(f"tooltrap batch failed: {exc}")
        try:
            rows = _query_read(
                f"MATCH (ta:`{MEMORY_TOOL_ACTION}`) WHERE ta.id IN $rids "
                f"RETURN count(ta) AS n", {"rids": rids})
            present = int(rows[0]["n"]) if rows else 0
        except Exception as rexc:
            log(f"tooltrap batch outcome unknown ({rexc}); keeping S3 objects")
            raise RuntimeError(f"tool action graph batch failed: {exc}") from exc
        if present == len(rids):
            log("tooltrap batch reported failure but committed; keeping it")
            return len(staged)
        if present == 0:
            _delete_uploaded(uploaded)
        else:  # cannot happen for one transaction; never delete live sources
            log(f"tooltrap batch partially visible ({present}/{len(rids)}); "
                "keeping S3 objects")
        raise RuntimeError(f"tool action graph batch failed: {exc}") from exc
    return len(staged)

