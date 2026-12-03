# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local filesystem dispatch queue for async task execution (v4).

The dispatch queue is the local mechanism by which submitted tasks are
communicated to the supervisor. It uses the filesystem as a durable,
atomic message queue — no HMAC. The only graph state it relies on is the
task's status and memory:dispatch_gen (bumped by Submit).

Queue layout:
    ~/.local/share/neptune-memory/dispatch/{graph-id}/
    ├── pending/          # Empty files, base64url(IRI).g{dispatch_gen}
    ├── active/           # Empty files, base64url(IRI).g{dispatch_gen}
    ├── pids/             # T-xxx.{pid} containing starttime (O_CREAT|O_EXCL)
    └── supervisor.lock   # flock(LOCK_EX|LOCK_NB), CLOEXEC

Filenames are the URL-safe base64 encoding (RFC 4648 §5, no padding) of
the task's full IRI, plus ".g<n>": the task's memory:dispatch_gen at the
Submit that created the file. Every Submit bumps the generation
in the graph and creates its OWN file, so Submit is never a no-op, and every
unlink/rename names one exact generation: a decision made on stale state can
only remove the file it was about, never a later Submit's
(features/tlaplus/dispatch/DispatchGen_v1/DispatchGen_v1.tla). A bare base64url name (no suffix) is a
legacy file and is treated as generation 0 (claimed gen-blind). Submit
writes the legacy name while the last supervisor to start is not gen-aware
(supervisor_reads_gen; mixed-version rollout). Files are empty — the
filename IS the identity. base64url never contains ".", so the split is
unambiguous.
"""

import base64
import errno
import json
import os
import re
import stat
from pathlib import Path
from typing import Optional


# ── Configuration ─────────────────────────────────────────────────────

def _dispatch_root() -> Path:
    """Return the dispatch queue root directory (per-graph for isolation).

    Uses NEPTUNE_GRAPH_ID to namespace the queue. For local containers
    (NEPTUNE_ANALYTICS_ENDPOINT_URL set), appends the port to distinguish
    multiple containers. Each graph gets its own dispatch directory.
    NEPTUNE_GRAPH_ID is mandatory — absence is a configuration error.
    """
    return Path.home() / ".local" / "share" / "neptune-memory" / "dispatch" / partition_name()


def partition_name(environ=None) -> str:
    """The per-graph directory name of :func:`_dispatch_root` (the backfill's
    local files used it in an older layout; they now use the graph id,
    ``notify.graph_key``, and this name is ``notify.alias_key``): ``<host>_<port>`` when
    NEPTUNE_ANALYTICS_ENDPOINT_URL is set, else the graph id. Raises
    RuntimeError when NEPTUNE_GRAPH_ID is unset or holds a path separator."""
    env = os.environ if environ is None else environ
    graph_id = env.get("NEPTUNE_GRAPH_ID")
    if not graph_id:
        raise RuntimeError("NEPTUNE_GRAPH_ID is required for dispatch queue operations")
    # Guard: reject path separators and traversal sequences
    if "/" in graph_id or "\\" in graph_id or ".." in graph_id:
        raise RuntimeError(f"NEPTUNE_GRAPH_ID contains invalid characters: {graph_id!r}")

    # For local containers, include port in the directory name to avoid
    # collisions between multiple test containers (all use GRAPH_ID=local)
    ep = env.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if ep:
        from urllib.parse import urlparse
        parsed = urlparse(ep)
        host = parsed.hostname or "localhost"
        port = parsed.port or 8182
        dir_name = f"{host}_{port}"
    else:
        dir_name = graph_id

    return dir_name


# ── Staging Pool ──────────────────────────────────────────────────────

#: Maximum concurrent live (shadow) dispatches. Each slot is a separate
#: tmux staging session. Slot N uses session name work-staging-N and lock
#: dir staging/slot-N/ under the dispatch root.
STAGING_POOL_SIZE = int(os.environ.get("NEPTUNE_STAGING_POOL_SIZE")
                       or os.environ.get("NEPTUNE_WORKER_MAX") or "32")


def _staging_root() -> Path:
    """Return the staging pool root directory (under dispatch root)."""
    root = _dispatch_root() / "staging"
    old_umask = os.umask(0o077)
    try:
        root.mkdir(parents=True, exist_ok=True)
        root.chmod(0o700)
    finally:
        os.umask(old_umask)
    return root


def staging_slot_dir(slot: int) -> Path:
    """Return the lock directory for a staging pool slot."""
    return _staging_root() / f"slot-{slot}"


# ── Filename encoding ─────────────────────────────────────────────────

def encode_task_iri(task_iri: str) -> str:
    """Encode a full task IRI to a URL-safe base64 filename (no padding)."""
    return base64.urlsafe_b64encode(task_iri.encode()).rstrip(b"=").decode()


_GEN_SUFFIX = re.compile(r"g[1-9][0-9]*")


def split_entry(filename: str) -> tuple[str, int]:
    """Split a pending/active filename into (task IRI, dispatch generation).

    ``<b64>.g<n>`` -> (iri, n); a bare ``<b64>`` (legacy) -> (iri, 0).
    Canonical names only: ``entry_name(*split_entry(f)) == f`` holds for
    every accepted name (no ``g0``/``g01``, no non-canonical base64), so two
    different filenames can never denote the same (task, generation).
    Raises ValueError on anything else.
    """
    b64, sep, suffix = filename.partition(".")
    gen = 0
    if sep:
        if not _GEN_SUFFIX.fullmatch(suffix):
            raise ValueError(f"not a dispatch entry: {filename!r}")
        gen = int(suffix[1:])
    padded = b64 + "=" * (-len(b64) % 4)
    try:
        iri = base64.urlsafe_b64decode(padded.encode()).decode()
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError(f"not a dispatch entry: {filename!r}") from e
    if entry_name(iri, gen) != filename:
        raise ValueError(f"not a canonical dispatch entry: {filename!r}")
    return iri, gen


def entry_name(task_iri: str, gen: int = 0) -> str:
    """Filename for a task's pending/active entry of generation ``gen``."""
    return encode_task_iri(task_iri) + (f".g{int(gen)}" if gen else "")


def decode_task_iri(filename: str) -> str:
    """Decode a pending/active filename back to a full task IRI (any gen)."""
    return split_entry(filename)[0]


# ── Directory initialization ──────────────────────────────────────────

def _ensure_dirs() -> Path:
    """Ensure dispatch directories exist with correct permissions (0o700).

    Returns the dispatch root path.
    Uses restricted umask during creation to prevent permission window.
    """
    root = _dispatch_root()
    old_umask = os.umask(0o077)  # Ensure new dirs are created as 0o700
    try:
        for subdir in ("pending", "active", "pids"):
            path = root / subdir
            path.mkdir(parents=True, exist_ok=True)
            # Enforce 0o700 even if dir already existed with different perms
            os.chmod(path, 0o700)
    finally:
        os.umask(old_umask)
    return root


# ── Dispatch queue operations ─────────────────────────────────────────

MAX_PENDING = int(os.environ.get("NEPTUNE_DISPATCH_MAX_PENDING", "1000"))  # Capacity cap (import-time default)


def max_pending() -> int:
    """Capacity cap, read at call time (env override wins over the import-time value)."""
    v = os.environ.get("NEPTUNE_DISPATCH_MAX_PENDING")
    return int(v) if v else MAX_PENDING


def _pending_task_keys() -> set:
    """Encoded-task prefixes of pending/ entries (never decodes filenames,
    so a malformed entry cannot break the capacity check)."""
    try:
        names = os.listdir(str(_dispatch_root() / "pending"))
    except (OSError, RuntimeError):
        return set()
    return {n.partition(".")[0] for n in names}


def pending_count() -> int:
    """Number of TASKS queued in pending/: a task re-submitted while an older
    generation's file is still queued holds one slot, not two (DispatchGen)."""
    return len(_pending_task_keys())


def enqueue(task_iri: str, gen: int = 0) -> bool:
    """Create pending/<iri>.g<gen>. Returns True if created, False if that
    exact name already exists in pending/.

    Submit creates the file BEFORE bumping memory:dispatch_gen to <gen>
    (file first); a concurrent Submit of the same generation
    gets False (EEXIST) and relies on this file. O_CREAT|O_EXCL|O_NOFOLLOW.
    Raises OSError ENOSPC if pending/ is at capacity (MAX_PENDING).
    """
    root = _ensure_dirs()
    name = entry_name(task_iri, gen)
    pending_path = root / "pending" / name

    # Capacity counts TASKS, not files (same count and limit as Submit's
    # precheck, read at call time).
    queued = _pending_task_keys()
    limit = max_pending()
    if len(queued) >= limit and encode_task_iri(task_iri) not in queued:
        raise OSError(errno.ENOSPC, f"Dispatch queue full ({len(queued)}/{limit})")
    # No "already active" short-cut: for a .g<n> name it can never match (a
    # generation is claimed at most once), and for a legacy bare name an old
    # active/ entry left by an exiting worker would make this Submit queue
    # nothing while reporting success — the task would sit in backlog with no
    # pending file (CONTRIBUTORS r2 review).
    try:
        fd = os.open(str(pending_path),
                     os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                     0o600)
        os.close(fd)
        return True
    except OSError as e:
        if e.errno == errno.EEXIST:
            return False
        raise


def migrate_bare(task_iri: str, gen: int) -> str:
    """Rename a legacy bare pending/<iri> to pending/<iri>.g<gen> (gen >= 1).

    The supervisor calls this under its lock with the task's current
    memory:dispatch_gen, so the claim mark applies to the file.
    link() then unlink() keeps the ask on disk at every
    point: a crash between the two leaves both names, and the next call
    finishes the move. Returns "migrated", "merged" (the .g<gen> name
    already existed: same ask, the bare name is removed) or "gone" (the
    bare file was already removed).
    """
    if gen < 1:
        raise ValueError("migrate_bare needs a generation >= 1")
    root = _dispatch_root()
    bare = root / "pending" / entry_name(task_iri, 0)
    target = root / "pending" / entry_name(task_iri, gen)
    outcome = "migrated"
    try:
        os.link(str(bare), str(target), follow_symlinks=False)
    except FileNotFoundError:
        return "gone"
    except FileExistsError:
        outcome = "merged"
    try:
        os.unlink(str(bare))
    except FileNotFoundError:
        pass
    return outcome


def accept(task_iri: str, gen: int = 0) -> bool:
    """Rename pending/<iri>.g<gen> to active/ (atomic, same filesystem).

    Returns True on success, False if that generation's pending file is gone.
    """
    root = _dispatch_root()
    name = entry_name(task_iri, gen)
    try:
        os.rename(str(root / "pending" / name), str(root / "active" / name))
        return True
    except FileNotFoundError:
        return False


def _entries(subdir: str, task_iri: Optional[str] = None) -> list[tuple[str, int, str]]:
    """(iri, gen, filename) for every well-formed entry in subdir."""
    try:
        root = _dispatch_root()
        names = os.listdir(str(root / subdir))
    except (OSError, RuntimeError):
        return []
    prefix = encode_task_iri(task_iri) if task_iri else None
    out = []
    for name in names:
        if prefix is not None and name.partition(".")[0] != prefix:
            continue
        try:
            iri, gen = split_entry(name)
        except (ValueError, UnicodeDecodeError):
            continue
        out.append((iri, gen, name))
    return out


def _unlink(subdir: str, task_iri: str, gen: Optional[int]) -> bool:
    """Remove one generation's entry, or (gen=None) every entry of the task."""
    root = _dispatch_root()
    names = ([entry_name(task_iri, gen)] if gen is not None
             else [n for _i, _g, n in _entries(subdir, task_iri)])
    removed = False
    for name in names:
        try:
            os.unlink(str(root / subdir / name))
            removed = True
        except FileNotFoundError:
            pass
    return removed


def unlink_pending(task_iri: str, gen: Optional[int] = None) -> bool:
    """Remove pending/<iri>.g<gen>. gen=None removes EVERY generation — only
    for cleanup/tests; dispatch decisions must name the generation they saw."""
    return _unlink("pending", task_iri, gen)


def unlink_active(task_iri: str, gen: Optional[int] = None) -> bool:
    """Remove active/<iri>.g<gen> (gen=None: every generation)."""
    return _unlink("active", task_iri, gen)


def is_pending(task_iri: str) -> bool:
    """True if the task has a pending file of any generation."""
    return bool(_entries("pending", task_iri))


def is_active(task_iri: str) -> bool:
    """True if the task has an active file of any generation."""
    return bool(_entries("active", task_iri))


def list_pending() -> list[str]:
    """Task IRIs with a pending file (deduplicated across generations)."""
    return sorted({iri for iri, _g, _n in _entries("pending")})


def list_active() -> list[str]:
    """Task IRIs with an active file (deduplicated across generations)."""
    return sorted({iri for iri, _g, _n in _entries("active")})


def list_pending_entries() -> list[tuple[str, int, str]]:
    """(iri, gen, filename) for each pending file."""
    return _entries("pending")


def list_active_entries(task_iri: Optional[str] = None) -> list[tuple[str, int, str]]:
    """(iri, gen, filename) for each active file (of one task, if given)."""
    return _entries("active", task_iri)


def supervisor_running() -> bool:
    """Check if a supervisor process holds the lock.

    Attempts a non-blocking flock on supervisor.lock. If it succeeds,
    no supervisor is running (we release immediately). If LOCK_EX raises
    BlockingIOError, a supervisor holds the lock.

    Works on Linux and macOS (both support fcntl.flock). Returns False
    if the lock file doesn't exist or can't be opened.
    """
    import fcntl
    try:
        root = _dispatch_root()
    except RuntimeError:
        return False
    lock_path = root / "supervisor.lock"
    if not lock_path.exists():
        return False
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # We got the lock — no supervisor running
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            return False
        except BlockingIOError:
            os.close(fd)
            return True
    except OSError:
        return False


#: Written by bin/worker-supervisor in the dispatch root after AUTH_FAIL_TICKS
#: ticks whose graph calls failed on sign-in; removed by its next successful
#: graph call and at its start (Backfill v2).
AUTH_FAILED_MARKER = "auth-failed"


def supervisor_auth_failed() -> Optional[dict]:
    """The supervisor's sign-in failure record (``since``, ``error``,
    ``ticks``), or None when there is none. An unreadable or malformed
    marker still means "failing" and reads as ``{}``. It says nothing unless
    a supervisor is running: callers check :func:`supervisor_running` first."""
    try:
        path = _dispatch_root() / AUTH_FAILED_MARKER
    except RuntimeError:
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    try:
        doc = json.loads(raw)
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


# ── PID file operations ───────────────────────────────────────────────

def create_pid(task_iri: str, pid: int) -> str:
    """Create a PID tracking file. Contains the worker's starttime.

    Filename: base64url(IRI).{pid}
    Content: starttime from /proc/{pid}/stat field 22

    Uses O_CREAT|O_EXCL for atomicity.
    Returns the pid file path.
    """
    root = _ensure_dirs()
    filename = encode_task_iri(task_iri)
    pid_filename = f"{filename}.{pid}"
    pid_path = root / "pids" / pid_filename

    # Record THIS process's starttime (uncached — see _read_starttime).
    starttime = _read_starttime(pid)

    fd = os.open(str(pid_path),
                 os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                 0o600)
    try:
        os.write(fd, str(starttime).encode())
    finally:
        os.close(fd)

    return str(pid_path)


def find_pid(task_iri: str) -> Optional[tuple[int, str]]:
    """Find the PID file for a task.

    Returns (pid, pid_file_path) or None if not found.
    """
    root = _dispatch_root()
    pids_dir = root / "pids"
    if not pids_dir.exists():
        return None

    filename_prefix = encode_task_iri(task_iri) + "."
    for entry in os.listdir(str(pids_dir)):
        if entry.startswith(filename_prefix):
            try:
                pid = int(entry[len(filename_prefix):])
                return (pid, str(pids_dir / entry))
            except ValueError:
                continue
    return None


def unlink_pid(task_iri: str, pid: Optional[int] = None) -> bool:
    """Remove the PID file for a task. Returns True if removed.

    With ``pid``, remove it only if it is THAT worker's file: a cleanup about
    one (dead) worker must never remove a newer worker's pid, which is what
    holds back the next Claim (DispatchGen_v1 SupRSUnPid).
    """
    if pid is not None:
        # The exact file, not the first match: with an old and a new worker's
        # pid both present, find_pid's pick is listdir order.
        pid_path = str(_dispatch_root() / "pids" / f"{encode_task_iri(task_iri)}.{int(pid)}")
    else:
        result = find_pid(task_iri)
        if result is None:
            return False
        _found, pid_path = result
    try:
        os.unlink(pid_path)
        return True
    except FileNotFoundError:
        return False


# ── Process liveness ──────────────────────────────────────────────────

import platform
import subprocess
import time

_IS_LINUX = platform.system() == "Linux"


def _read_starttime(pid: int, ps_run=None) -> int:
    """Process start time as an opaque integer, for PID-recycling defense.

    Linux: /proc/{pid}/stat field 22 (clock ticks since boot). Elsewhere
    (macOS/BSD — no procfs): ``ps -o lstart=`` parsed to epoch seconds.
    Both are stable for the life of the process and differ for a recycled
    pid, which is all process_alive compares. The two are not comparable to
    each other, but a pid file is only ever read on the host that wrote it.

    Returns 0 when the process does not exist or the value is unreadable.
    0 is the "unknown" sentinel, NOT "dead": process_alive treats a stored 0
    as "no recycling defense available" and falls back to existence.

    Deliberately NOT cached. Every caller is an identity check — create_pid
    records the launched process, process_alive verifies the reaped one,
    _kill_worker verifies before killpg — and a cached value for a pid that
    died and was reused would falsify all three in different directions
    (record the ghost's starttime; keep an old pid file "alive" on a recycled
    pid; refuse to kill). The cost is one short-lived ps per live worker per
    reap tick on macOS only (~ms each; a hung ps is bounded by _PS_TIMEOUT,
    not 5s), which is cheap next to a wrong kill or a wrong reap.

    ``ps_run`` is injectable for tests (canned ps output off procfs).
    """
    if _IS_LINUX:
        try:
            stat_content = Path(f"/proc/{pid}/stat").read_text()
            # Field 22 (0-indexed from after the comm field which is in parens)
            after_comm = stat_content[stat_content.rfind(")") + 2:]
            fields = after_comm.split()
            # starttime is field 22 in the overall stat, which is index 19
            # after comm (fields 1-2 are pid and comm)
            return int(fields[19])
        except (OSError, IndexError, ValueError):
            return 0
    run = ps_run or (lambda argv: subprocess.run(
        argv, capture_output=True, text=True, timeout=_PS_TIMEOUT,
        env={**os.environ, "LC_ALL": "C"}))
    try:
        # -ww: no column truncation (see procinfo.py). LC_ALL=C pins the
        # lstart format to "Sun Sep  7 17:32:07 2026".
        r = run(["ps", "-ww", "-o", "lstart=", "-p", str(int(pid))])
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0
    if getattr(r, "returncode", 1) != 0:
        return 0
    text = (r.stdout or "").strip()
    if not text:
        return 0
    try:
        return int(time.mktime(time.strptime(text, "%a %b %d %H:%M:%S %Y")))
    except (ValueError, OverflowError):
        return 0


_PS_TIMEOUT = 2


def process_alive(pid: int, expected_starttime: Optional[int] = None) -> bool:
    """Check if a process is alive, with optional PID recycling defense.

    If expected_starttime is a nonzero value, verifies both PID existence
    AND that the process's starttime matches. Mismatch = PID was recycled.

    expected_starttime of None OR 0 means "no recycling defense": 0 is what
    write_pid stores when the starttime could not be read at launch (and
    what every pid file written before macOS support held), so it must
    degrade to the existence check — treating it as "dead" reaped every
    live macOS worker one tick after launch (worker_crashed on a healthy
    worker, the bug behind "async tools half-working").
    """
    if pid <= 0:
        return False

    # Cross-platform existence check
    if _IS_LINUX:
        if not Path(f"/proc/{pid}").exists():
            return False
    else:
        # macOS/BSD: os.kill(pid, 0) raises OSError if process doesn't exist
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass  # Process exists but we don't own it — still alive

    # No starttime recorded (None, or the 0 "unknown" sentinel): existence is
    # all we can check.
    if not expected_starttime:
        return True

    # PID recycling defense: verify starttime matches.
    actual_starttime = _read_starttime(pid)
    if actual_starttime == 0:
        # Existence was confirmed above, yet the starttime is unreadable.
        # Linux: /proc/{pid} existed a moment ago and /proc/{pid}/stat is now
        # gone — same procfs, so the process just exited: dead. macOS: the
        # read is a `ps` subprocess that can fail transiently (timeout, fork
        # pressure); reaping a live worker on a hiccup would mark a running
        # task worker_crashed. Degrade to the existence answer
        # instead — this tick loses recycling protection, the next tick
        # re-checks.
        return not _IS_LINUX
    return actual_starttime == expected_starttime


def read_pid_starttime(pid_path: str) -> int:
    """Read the expected starttime from a PID file."""
    try:
        return int(Path(pid_path).read_text().strip())
    except (OSError, ValueError):
        return 0


def process_alive_with_pid_file(pid: int, pid_path: str) -> bool:
    """Check if a process is alive using the starttime stored in its pid file."""
    expected = read_pid_starttime(pid_path)
    return process_alive(pid, expected)


# ── Supervisor capability (mixed-version rollout) ─────────────────────

#: First release whose supervisor reads ``.g<n>`` entries (2.39.11).
DISPATCH_GEN_MIN_VERSION = "2.39.11"
# First supervisor that keeps future-generation files and never soft-evicts.
# File-first Submit is safe only then: an older gen-aware
# supervisor drops a g(n+1) file whose Submit has not bumped yet.
FILE_FIRST_MIN_VERSION = "2.42.1"


def _version_tuple(v: str) -> tuple:
    out = []
    for part in str(v).split("."):
        m = re.match(r"\d+", part)
        if not m:
            break
        out.append(int(m.group()))
    return tuple(out)


def supervisor_reads_gen() -> bool:
    """True iff the partition's most recently started supervisor reads ``.g<n>``.

    Submit names its file ``.g<n>`` only when this is True; otherwise it
    writes the bare legacy name, which every supervisor claims (gen-blind).
    Every supervisor — old releases too — rewrites ``supervisor.meta`` when it
    takes the partition lock; only gen-aware ones put a ``version`` in it. So
    the meta's version answers for the last supervisor to start, whether or
    not it is running right now: a Submit during a restart still names its
    generation. Liveness is deliberately not checked — a bare name written
    while a gen-aware supervisor restarts would reopen the stranding race.
    A rollback to an older supervisor rewrites the meta (no version), so
    later Submits go bare. ``.g<n>`` files already queued are NOT kept: an
    older supervisor cannot decode the name and deletes it (or mis-decodes
    it), so after a supervisor rollback re-Submit tasks left in backlog
    (CHANGELOG).
    """
    return _last_supervisor_at_least(DISPATCH_GEN_MIN_VERSION)


def supervisor_keeps_future_gen() -> bool:
    """True iff the partition's most recently started supervisor keeps
    future-generation pending files, so Submit may create
    pending/<iri>.g(n+1) before bumping dispatch_gen. Same meta rules as
    supervisor_reads_gen; False selects the bump-first order."""
    return _last_supervisor_at_least(FILE_FIRST_MIN_VERSION)


#: The ``backfill_v2`` field bin/worker-supervisor writes in supervisor.meta:
#: its checkout's worker-loop runs ``backfill-v2 ...`` tasks with the backfill
#: executor, never as an assistant prompt. A protocol number, not a version, so a mainline release
#: that predates backfill v2 never reads as one that runs it.
BACKFILL_V2_RUNNER = 1


def supervisor_runs_backfill_v2() -> bool:
    """True iff the partition's most recently started supervisor says its
    worker-loop runs backfill v2 tasks (``supervisor.meta`` ``backfill_v2``
    >= :data:`BACKFILL_V2_RUNNER`). Same meta rules as
    :func:`supervisor_reads_gen`: every supervisor rewrites the file when it
    takes the partition lock, so an older one (no field) reads False. Liveness
    is checked separately (:func:`supervisor_running`)."""
    try:
        meta = json.loads((_dispatch_root() / "supervisor.meta").read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return False
    n = meta.get("backfill_v2") if isinstance(meta, dict) else None
    return isinstance(n, int) and not isinstance(n, bool) and n >= BACKFILL_V2_RUNNER


def running_supervisor_too_old_for_backfill_v2() -> bool:
    """True iff a supervisor is running and it does not run backfill v2 tasks
    (:func:`supervisor_running` and not :func:`supervisor_runs_backfill_v2`):
    the rule ``step`` and the retries apply, shared by
    Submit, the v2 planner and the requeue sweep. With no
    supervisor running it is False: the next one to start rewrites the meta
    before it claims anything."""
    return supervisor_running() and not supervisor_runs_backfill_v2()


def _last_supervisor_at_least(minimum: str) -> bool:
    try:
        meta = json.loads((_dispatch_root() / "supervisor.meta").read_text(encoding="utf-8"))
        version = meta.get("version", "") if isinstance(meta, dict) else ""
    except (OSError, ValueError, RuntimeError):
        return False
    return bool(version) and _version_tuple(version) >= _version_tuple(minimum)


# ── Anonymous worker run state (USI v10.2 Layer 3a; decision row 27) ──
#
# Only ANONYMOUS workers have a run dir here. Named workers keep their state in
# their project dir (.worker-logs, session) and live workers in their pane;
# nothing below ever touches those.
#
#   <YYYY-MM-DD>/<HH>/<enc(task)>.<session-hex>/
#       created once by worker-loop at start (UTC bucket of its creation) and
#       never moved or removed by worker-loop or the supervisor. Holds the
#       task file, output.log, outcome.json, the staged agent config, the
#       session file, and ".alive" -- flock'd by worker-loop for its whole
#       life (CLOEXEC: kiro does not hold it).
#
# Named by the claim-minted run session, not the pid: a retry of the same task
# that gets a reused pid in the same hour cannot collide.
# "Finished" is derived (.alive free and outcome.json present); a crash is
# .alive free with no outcome.json. The root is persistent
# (~/.local/share/neptune-memory/runs/workers). Retention, age-out and S3
# tiering are out of scope. Resolved from HOME at call time,
# like _dispatch_root().

import fcntl as _fcntl
import time as _time

ALIVE_FILE = ".alive"

_SESSION_HEX_RE = re.compile(r"^(?:session/)?s-([A-Za-z0-9]{1,32})$")


def _data_root() -> Path:
    return Path.home() / ".local" / "share" / "neptune-memory"


def run_root() -> Path:
    return _data_root() / "runs" / "workers"


def run_bucket(now: Optional[float] = None) -> Path:
    """The UTC date/hour bucket a run dir created at `now` lives in."""
    t = _time.gmtime(_time.time() if now is None else now)
    return run_root() / _time.strftime("%Y-%m-%d", t) / _time.strftime("%H", t)


def session_hex(session_id: str) -> str:
    """'session/s-abc' or 's-abc' -> 'abc'. ValueError if not a session id."""
    m = _SESSION_HEX_RE.match((session_id or "").strip())
    if not m:
        raise ValueError(f"not a session id: {session_id!r}")
    return m.group(1)


def run_dir_name(task_iri: str, session_id: str) -> str:
    """<enc(task)>.<session-hex>: unique per run (one session per run)."""
    return f"{encode_task_iri(task_iri)}.{session_hex(session_id)}"


def iter_run_dirs(root: Optional[Path] = None):
    """Every run dir under the date/hour buckets (sorted; no symlinks)."""
    root = run_root() if root is None else root
    if not root.is_dir():
        return
    for day in sorted(root.iterdir()):
        if day.is_symlink() or not day.is_dir():
            continue
        for hour in sorted(day.iterdir()):
            if hour.is_symlink() or not hour.is_dir():
                continue
            for d in sorted(hour.iterdir()):
                if d.is_dir() and not d.is_symlink():
                    yield d


def find_run_dirs(task_iri: str, root: Optional[Path] = None) -> list:
    """This task's run dirs, in bucket order."""
    prefix = encode_task_iri(task_iri) + "."
    return [d for d in iter_run_dirs(root) if d.name.startswith(prefix)]


def _check_run_root(leaf: Path) -> None:
    """Refuse a run dir chain (below ~/.local/share) that is a symlink or
    not ours."""
    stop = _data_root().parent
    p = leaf
    while p != stop and p != p.parent:
        if p.exists() or os.path.islink(str(p)):
            if os.path.islink(str(p)):
                raise RuntimeError(f"Symlink detected: {p}")
            if os.stat(str(p)).st_uid != os.getuid():
                raise RuntimeError(f"Directory {p} not owned by current user")
        p = p.parent


def create_run_dir(task_iri: str, session_id: str, now: Optional[float] = None):
    """worker-loop: create the run dir and hold its .alive flock.

    Path: run_root()/<YYYY-MM-DD>/<HH>/<enc(task)>.<session-hex>/ (UTC).
    Returns (path, alive_fd). Keep the fd open for the process lifetime.
    Only anonymous runs have a run dir (named/live workers get none, design
    3a), and each anonymous run has its own session, so the name is unique.
    An existing dir with that name is a session-reuse bug: FileExistsError,
    never a suffix and never a reused or overwritten dir.
    Raises ValueError for a malformed session id, RuntimeError for an unsafe
    root, OSError on other filesystem errors.
    """
    name = run_dir_name(task_iri, session_id)
    bucket = run_bucket(now)
    _check_run_root(bucket)
    bucket.mkdir(parents=True, mode=0o700, exist_ok=True)
    _check_run_root(bucket)  # re-check: nothing swapped in a symlink meanwhile
    d = bucket / name
    try:
        d.mkdir(mode=0o700)
    except FileExistsError:
        raise FileExistsError(
            f"run dir already exists (session reused?): {d}") from None
    fd = os.open(str(d / ALIVE_FILE), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    os.set_inheritable(fd, False)
    return d, fd


def run_dir_alive(d: Path) -> bool:
    """True while some process holds the run dir's .alive flock."""
    try:
        fd = os.open(str(d / ALIVE_FILE), os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False   # never got its lock file: creator died during setup
    except OSError:
        return True
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
