# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local episode storage and search.

Episodes record full conversation turns (human_input + agent_response)
to local JSONL files. Directory structure:
  {base}/{graph}/{user}/{host}/{YYYY-MM-DD}/{cwd_slug}_{session}.jsonl[.gz]

Search scans the directory tree with optional filters (date, cwd, session,
query substring). O_NOFOLLOW + fstat enforced on all file reads (CN-034).
"""

import errno, gzip, json, os, re, stat as stat_mod, time, zlib
from datetime import datetime, timezone
from pathlib import Path
import platform

_HOST = platform.node().split(".")[0]
_DESC_TRUNCATE = 200


def _safe_component(value: str) -> str:
    """Sanitize a value for use as a single path component."""
    if not value or "/" in value or "\\" in value or ".." in value or value in (".", ".."):
        return "unknown"
    return value


def _cwd_slug(cwd: str | None = None) -> str:
    """Munge the working folder to a safe filename component.

    When *cwd* is given, derives the slug from its last path component, so
    callers can write episodes on behalf of another logical directory (e.g.
    a room run directory) without chdir. Otherwise the project folder a
    Claude Code hook gets in NEPTUNE_MEMORY_PROJECT_DIR (its cwd follows a
    `cd` the agent ran), else the current directory.
    """
    if cwd is not None:
        name = Path(cwd).name
    else:
        name = Path(os.environ.get("NEPTUNE_MEMORY_PROJECT_DIR") or os.getcwd()).name
    slug = re.sub(r'[^a-zA-Z0-9._-]', '_', name)
    slug = re.sub(r'_+', '_', slug).strip('._-')
    return (slug[:64] if slug else "root")


def _base_dir() -> Path:
    return Path(os.environ.get(
        "NEPTUNE_MEMORY_EPISODE_DIR",
        str(Path.home() / ".local" / "share" / "neptune-memory" / "episodes"),
    ))


def _resolve_dir() -> Path:
    """Resolve full directory path for writing."""
    base = _base_dir()
    graph = _safe_component(os.environ.get("NEPTUNE_GRAPH_ID", "unknown"))
    user = _safe_component(os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER", "unknown")))
    host = _safe_component(_HOST)
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    d = base / graph / user / host / date
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    for p in [base, base / graph, base / graph / user, base / graph / user / host, d]:
        try:
            os.chmod(str(p), 0o700)
        except OSError:
            pass
    return d


def _filename(session_id: str | None = None, *, cwd: str | None = None) -> str:
    """Build the JSONL filename for a session in a cwd.

    When *cwd* is given, the slug is derived from its last path component
    instead of os.getcwd() — see ``_cwd_slug``.  When *session_id* is given
    explicitly, it is used directly (after stripping any IRI prefix).
    """
    if session_id is None:
        # USI 4f: pinned session (stop hook: the payload cwd's file; capture:
        # the host's session) > process-cwd state file > SessionContractViolation
        # (never a fresh id), so the episode file and the graph Session agree.
        from neptune_memory import session_identity as _si
        _pinned = _si.pinned_session_id()
        if _pinned is None:
            import sys as _sys
            _g = _sys.modules.get("neptune_memory.graph")  # never imported here
            _pinned = getattr(_g, "_session_pinned", None) if _g else None
        session_id = _pinned or _si.require_session_id(cwd)
    else:
        session_id = session_id.split("/")[-1]
    return f"{_cwd_slug(cwd)}_{_safe_component(session_id)}.jsonl"


# ── Write ─────────────────────────────────────────────────────────────
# audit.episode_close compresses the files, under the lock described below.

#: The episode files this process appended to, for audit.episode_close.
_written: list[Path] = []

#: How long an append waits for the episode file's lock, which
#: audit.episode_close holds while it compresses the file. An append that
#: would wait longer (the holder hangs, or is stopped) writes to a file of
#: this process's own instead, {name}-p{pid}.jsonl, as a second audit writer
#: does: the episode is kept, and the hook does not wait for ever.
_APPEND_LOCK_WAIT = 2.0


def _lock(fd, seconds) -> str:
    """Take LOCK_EX on fd, waiting at most seconds: "locked"; "busy" when
    another holder keeps it (EWOULDBLOCK, or the EACCES some NFS servers
    give for a conflicting lock); "none" where the file system takes no
    locks."""
    import fcntl
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "locked"
        except OSError as e:
            if not (isinstance(e, BlockingIOError)
                    or e.errno in (errno.EACCES, errno.EAGAIN)):
                return "none"
            if time.monotonic() >= deadline:
                return "busy"
            time.sleep(0.01)


def episode_write(doc: dict, *, cwd: str | None = None, session_id: str | None = None):
    """Append one episode to local JSONL. O_NOFOLLOW + fstat for symlink safety.

    Each append holds an exclusive flock on the file. audit.episode_close
    holds the same lock while it compresses and deletes the file, so an
    append never lands in a file that is being compressed: sessions of one
    project folder share the folder's session id, and with it this file.
    An append that waited for a compression opens the path again: once it
    holds the lock it checks that the path still names the file it has open
    (NFS renames a deleted file that is still open, so its link count stays
    1). It waits at most _APPEND_LOCK_WAIT, then writes {name}-p{pid}.jsonl
    (see there), and so does an append whose file was compressed while it
    waited: in a burst of Stops of one folder each new file can be
    compressed again before the append gets its lock, so waiting in line
    again could go on until the append gave up. Where the file system takes
    no locks it appends unlocked, and no close or clean-up compresses the
    file (audit.episode_close).

    Once io.open (inside os.fdopen) has taken the descriptor, the file
    object owns it: a SIGTERM's SystemExit after that closes the file, and
    with it the lock, once. One that comes before leaves an unlocked
    descriptor open until the process exits. The path is listed for
    audit.episode_close before the line is written, so a SIGTERM after the
    write cannot leave a written file that no close compresses.

    Parameters
    ----------
    doc : dict
        The episode document to write.
    cwd : str, optional
        A room file (many writers; written by the server for a room post):
        derives the filename slug from this directory path instead of the
        process working directory (see ``_cwd_slug``), and appends under
        the room lock with a blocking flock (:func:`_append_line`). Room
        files are not listed for audit.episode_close, which compresses only
        this process's session files.
    session_id : str, optional
        Explicit session id for the filename.  When omitted, the pinned
        session, else the cwd's session file (USI Layer 1b).
    """
    try:
        line = json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n"
    except (TypeError, ValueError):
        raise
    if cwd is not None:
        # Room file (many writers): hold the room lock across date
        # resolution AND the append, so append order matches date order.
        # Without it a writer that resolved yesterday's directory just
        # before UTC midnight could append after a writer already in
        # today's file; a reader that stopped at the cursor in today's file
        # would never see that post (r20 SHOULD 14).
        lock_fd = _open_room_lock(session_id, cwd)
        try:
            import fcntl
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            _append_line(line, session_id, cwd)
        finally:
            os.close(lock_fd)  # releases the flock
        return
    own = None  # {name}-p{pid}.jsonl, once the shared file was busy or compressed
    for _ in range(5):
        path = own or (_resolve_dir() / _filename(session_id))
        # Read access too, for the last byte (see below).
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as f:
            st = os.fstat(fd)
            if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise OSError("episode file failed safety check (not regular file or wrong owner)")
            if _lock(fd, _APPEND_LOCK_WAIT) == "busy" and own is None:
                own = path.with_name(f"{path.name[:-len('.jsonl')]}-p{os.getpid()}.jsonl")
                continue
            # Unlocked where the file system takes no locks, and on our own
            # file still busy: only this process writes that one.
            try:
                now = os.stat(path)
            except FileNotFoundError:
                now = None  # compressed and deleted while we waited
            if now is None or (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
                # Compressed meanwhile (the path names another file, or none)
                if own is None:
                    own = path.with_name(f"{path.name[:-len('.jsonl')]}-p{os.getpid()}.jsonl")
                continue
            if path not in _written:
                _written.append(path)
            # An append that stopped part-way (a full disk, a kill) left a line
            # with no newline. This line would be joined to it, and readers
            # skip the joined line: start on a new line.
            size = os.fstat(fd).st_size
            gap = "\n" if size and os.pread(fd, 1, size - 1) != b"\n" else ""
            f.write(gap + line)
            f.flush()
            os.fsync(f.fileno())
        return
    raise OSError("the episode file was replaced 5 times while this append waited")


def _open_room_lock(session_id: str | None, cwd: str) -> int:
    """Open (creating) the room file family's append lock.

    The lock lives in the host directory, next to the date directories
    (the room run directory holds no files, §3.5), named after the file
    family: ``.{cwd_slug}_{session}.lock``.  O_NOFOLLOW + fstat (CN-034).
    """
    host_dir = _resolve_dir().parent
    name = "." + _filename(session_id, cwd=cwd)[: -len(".jsonl")] + ".lock"
    fd = os.open(str(host_dir / name),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    st = os.fstat(fd)
    if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        os.close(fd)
        raise OSError("room lock failed safety check (not regular file or wrong owner)")
    return fd


def _append_line(line: str, session_id: str | None, cwd: str | None) -> None:
    """Append one serialized episode line (see :func:`episode_write`)."""
    try:
        path = _resolve_dir() / _filename(session_id, cwd=cwd)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            raise OSError("episode file failed safety check (not regular file or wrong owner)")
        import fcntl
        # When cwd is given (room file, many writers), always take flock.
        # Otherwise only above PIPE_BUF where O_APPEND atomicity is not guaranteed.
        if cwd is not None or len(line) > 4096:
            fcntl.flock(fd, fcntl.LOCK_EX)
        with os.fdopen(fd, "a") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        raise


# ── Room file reader ──────────────────────────────────────────────────

def _read_jsonl_reverse(
    path: Path | str,
    *,
    limit: int = 0,
    stop_at_id: str | None = None,
    dir_fd: int | None = None,
) -> tuple[list[dict], bool]:
    """Read a .jsonl file back-to-front with O_NOFOLLOW, returning docs newest-first.

    Reads from the file end incrementally (design §3.6 item 5).  Stops as
    soon as *limit* parsed records have been collected **or** a record
    whose ``@id`` equals *stop_at_id* is encountered (that record is **not**
    included).  When *limit* is 0 (the default), all records are returned
    (backward-compatible with old callers).

    Returns ``(docs, hit_stop)`` where *hit_stop* is True when the walk
    stopped because *stop_at_id* was found or *limit* was reached.

    Lines that fail to parse (partial writes, corruption) are skipped.
    Returns ``([], False)`` on any OS error or safety-check failure.

    When *dir_fd* is given, *path* is a bare filename opened relative to
    that (already O_NOFOLLOW-verified) directory descriptor.
    """
    _CHUNK = 8192  # bytes to read per backward step

    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return [], False
    except (OSError, FileNotFoundError):
        return [], False

    try:
        size = st.st_size
        if size == 0:
            return [], False

        docs: list[dict] = []
        # Buffered tail: bytes we have read but not yet consumed as full lines.
        tail = b""
        pos = size  # current read position (moves backward)

        while pos > 0:
            read_size = min(_CHUNK, pos)
            pos -= read_size
            os.lseek(fd, pos, os.SEEK_SET)
            chunk = os.read(fd, read_size)
            tail = chunk + tail

            # Split into lines; the first element may be incomplete
            # (split at a random byte boundary), so keep it in tail.
            lines = tail.split(b"\n")
            # If we haven't reached the start of the file, the first
            # element is a partial line — keep it for the next iteration.
            if pos > 0:
                tail = lines[0]
                lines = lines[1:]
            # else pos == 0: all lines are complete.

            # Process lines from the end (newest first within this chunk).
            for raw_bytes in reversed(lines):
                raw = raw_bytes.strip()
                if not raw:
                    continue
                try:
                    doc = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    continue
                doc_id = doc.get("@id", "")
                if stop_at_id is not None and doc_id == stop_at_id:
                    return docs, True
                docs.append(doc)
                if limit > 0 and len(docs) >= limit:
                    return docs, True

        return docs, False
    finally:
        os.close(fd)


def read_room_file_family(
    cwd: str,
    session_id: str,
    *,
    stop_at_id: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """Return records from a cwd/session file family, newest-first.

    Walks the date directories newest-first, reads plain ``.jsonl`` files
    from their end, and stops as soon as *stop_at_id* is found **or**
    *limit* records have been collected.  The record matching *stop_at_id*
    is **not** included in the result.

    Room files are never compressed (§3.5), so only ``.jsonl`` files are
    read.  Unparseable lines are silently skipped.  A missing file family
    (no matching files anywhere) returns an empty list.

    Parameters
    ----------
    cwd : str
        The room's run directory (its name gives the filename slug via
        ``_cwd_slug``).
    session_id : str
        Session id component of the filename.
    stop_at_id : str, optional
        Stop walking as soon as this ``@id`` is encountered.
    limit : int
        Maximum number of records to return (default 100).
    """
    fname = _filename(session_id, cwd=cwd)

    base = _base_dir()
    graph = _safe_component(os.environ.get("NEPTUNE_GRAPH_ID", "unknown"))
    user = _safe_component(
        os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER", "unknown"))
    )
    host = _safe_component(_HOST)

    # Traverse graph/user/host/date with directory fds opened
    # O_DIRECTORY|O_NOFOLLOW relative to their parent (openat-style), so a
    # symlinked component anywhere below the base dir is never followed
    # (CN-034).  No is_symlink() pre-check: the open itself is the check.
    _DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    opened: list[int] = []
    try:
        try:
            fd = os.open(str(base), os.O_RDONLY | os.O_DIRECTORY)
            opened.append(fd)
            for comp in (graph, user, host):
                fd = os.open(comp, _DIR_FLAGS, dir_fd=fd)
                opened.append(fd)
            host_fd = fd
            names = sorted(os.listdir(host_fd), reverse=True)
        except OSError:
            return []

        results: list[dict] = []
        for name in names:
            try:
                date_fd = os.open(name, _DIR_FLAGS, dir_fd=host_fd)
            except OSError:
                continue  # not a directory, or a symlink: skipped
            try:
                remaining = limit - len(results)
                docs, hit_stop = _read_jsonl_reverse(
                    fname, limit=remaining, stop_at_id=stop_at_id,
                    dir_fd=date_fd,
                )
            finally:
                os.close(date_fd)
            results.extend(docs)
            if hit_stop or len(results) >= limit:
                return results

        return results
    finally:
        for o in reversed(opened):
            os.close(o)


# ── Search ────────────────────────────────────────────────────────────

def _is_traversal(value: str) -> bool:
    """Reject path traversal attempts."""
    return ".." in value or "/" in value or "\\" in value or "\x00" in value


def _read_jsonl_safe(path: Path) -> list[dict]:
    """Read a .jsonl file with O_NOFOLLOW. Returns parsed docs, skipping bad lines."""
    docs = []
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return []
        # A write cut inside a character leaves bytes that are not UTF-8: they
        # spoil only their own line, which then is not JSON and is skipped.
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    docs.append(json.loads(line))
                except (json.JSONDecodeError, ValueError):
                    pass
    except (OSError, FileNotFoundError):
        pass
    return docs


def _read_gz_safe(path: Path) -> list[dict]:
    """Read a .jsonl.gz file with O_NOFOLLOW. Returns parsed docs, skipping bad lines/files."""
    docs = []
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return []
        with gzip.open(os.fdopen(fd, "rb"), "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    docs.append(json.loads(line))
                except (json.JSONDecodeError, ValueError):
                    pass
    except (OSError, gzip.BadGzipFile, EOFError):
        pass
    return docs


def _format_result(doc: dict) -> dict:
    """Format a raw episode doc for search results (truncate, strip large fields)."""
    r = {}
    if "@id" in doc:
        r["@id"] = doc["@id"]
    if "@type" in doc:
        r["@type"] = doc["@type"]
    created = doc.get("dcterms:created", doc.get("created"))
    if created:
        r["created"] = created
    desc = doc.get("dcterms:description", doc.get("description", ""))
    r["description"] = desc[:_DESC_TRUNCATE] if len(desc) > _DESC_TRUNCATE else desc
    abstract = doc.get("dcterms:abstract", doc.get("abstract"))
    if abstract:
        r["abstract"] = abstract
    session = doc.get("memory:session_id", doc.get("session_id"))
    if session:
        r["session_id"] = session
    return r


def _parse_utc(s: str) -> datetime:
    """Parse ISO datetime with Z suffix to UTC datetime."""
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _dir_in_range(dirname: str, since: datetime | None, until: datetime | None) -> bool:
    """Check if a YYYY-MM-DD directory could contain episodes in range.

    Conservative: includes the dir if any part of that day overlaps the range.
    """
    try:
        day_start = datetime.strptime(dirname, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return True  # non-date dir, don't skip
    day_end = day_start.replace(hour=23, minute=59, second=59, microsecond=999999)
    if since and day_end < since:
        return False
    if until and day_start >= until:
        return False
    return True


def _doc_matches(doc: dict, scope_id: str | None, since_dt: datetime | None,
                 until_dt: datetime | None, query: str | None) -> bool:
    """Return True if doc passes all content filters."""
    if scope_id:
        # Episodes store scope as a bare S-, path or full-IRI form; compare
        # normalised. Unparseable values compare as given.
        from neptune_memory.run_scope import parse_scope_id
        stored = doc.get("memory:scope_id", doc.get("scope_id"))
        if (parse_scope_id(stored) or stored) != (parse_scope_id(scope_id) or scope_id):
            return False
    if since_dt or until_dt:
        created = doc.get("dcterms:created", doc.get("created", ""))
        if created:
            doc_dt = _parse_utc(created)
            if since_dt and doc_dt < since_dt:
                return False
            if until_dt and doc_dt >= until_dt:
                return False
        elif since_dt:
            return False
    if query:
        desc = doc.get("dcterms:description", doc.get("description", ""))
        abstract = doc.get("dcterms:abstract", doc.get("abstract", ""))
        if query.lower() not in desc.lower() and query.lower() not in abstract.lower():
            return False
    return True


def episode_search(*, query: str | None = None, date: str | None = None,
                   cwd: str | None = None, session: str | None = None,
                   scope_id: str | None = None,
                   since: str | None = None, until: str | None = None,
                   limit: int = 100) -> tuple[list[dict], bool]:
    """Search local episodes with optional filters.

    Returns (results, has_more). Results are newest-first, truncated to limit.
    since: inclusive (>=), until: exclusive (<). Both ISO datetime with Z suffix.
    """
    # Reject path traversal
    if date and _is_traversal(date):
        return [], False
    if cwd and _is_traversal(cwd):
        return [], False
    if session and _is_traversal(session):
        return [], False

    since_dt = _parse_utc(since) if since else None
    until_dt = _parse_utc(until) if until else None

    base = _base_dir()
    graph = _safe_component(os.environ.get("NEPTUNE_GRAPH_ID", "unknown"))
    user = _safe_component(os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER", "unknown")))
    host = _safe_component(_HOST)
    graph_dir = base / graph / user / host

    if not graph_dir.exists():
        return [], False

    # Collect matching date directories
    date_dirs = []
    try:
        for d in sorted(graph_dir.iterdir(), reverse=True):
            if d.is_symlink() or not d.is_dir():
                continue
            if date and not d.name.startswith(date):
                continue
            if not _dir_in_range(d.name, since_dt, until_dt):
                continue
            date_dirs.append(d)
    except OSError:
        return [], False

    # Collect and filter episodes
    all_docs = []
    for d in date_dirs:
        try:
            files = sorted(d.iterdir())
        except OSError:
            continue
        for f in files:
            name = f.name
            if cwd and not name.startswith(cwd):
                continue
            if session and session not in name:
                continue
            if name.endswith(".jsonl.gz"):
                docs = _read_gz_safe(f)
            elif name.endswith(".jsonl"):
                docs = _read_jsonl_safe(f)
            else:
                continue
            for doc in docs:
                if _doc_matches(doc, scope_id, since_dt, until_dt, query):
                    all_docs.append(doc)

    # Sort by created descending
    all_docs.sort(key=lambda d: d.get("dcterms:created", d.get("created", "")), reverse=True)

    has_more = len(all_docs) > limit
    results = [_format_result(d) for d in all_docs[:limit]]
    return results, has_more


# ── Read by id (EpisodeGet) ───────────────────────────────

_EPISODE_ID_FORMS_RE = re.compile(
    r"^(?:(?:https?://[A-Za-z0-9.-]+(?::[0-9]+)?/)?episode/)?(E-[a-f0-9]{8})$")


def _episode_suffix(episode_id: str) -> str | None:
    """'E-xxxxxxxx' from a bare id, 'episode/E-…' or a full IRI; else None."""
    m = _EPISODE_ID_FORMS_RE.match((episode_id or "").strip())
    return m.group(1) if m else None


# Same bounds as the episode-index rebuild reader (daemon._read_jsonl).
_GET_MAX_LINE_CHARS = 36 * 1024 * 1024
_GET_MAX_FILE_CHARS = 256 * 1024 * 1024


def _scan_lines(dir_fd: int, name: str, needle: str):
    """Yield parsed docs from lines of *name* (in *dir_fd*) containing *needle*.

    Opened O_NOFOLLOW relative to the directory fd; regular owner-only files.
    """
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return
        raw = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return
    try:
        f = gzip.open(raw, "rt", encoding="utf-8", errors="replace") if name.endswith(".gz") \
            else open(raw.fileno(), "r", encoding="utf-8", errors="replace", closefd=False)
        with f:
            total = 0
            while total <= _GET_MAX_FILE_CHARS:
                # Bounded read: one oversized line (corrupt file, gzip bomb) is
                # skipped in chunks, never held whole (matches the daemon).
                line = f.readline(_GET_MAX_LINE_CHARS + 1)
                if not line:
                    break
                total += len(line)
                if len(line) > _GET_MAX_LINE_CHARS and not line.endswith("\n"):
                    while True:
                        rest = f.readline(_GET_MAX_LINE_CHARS)
                        total += len(rest)
                        if not rest or rest.endswith("\n") or total > _GET_MAX_FILE_CHARS:
                            break
                    continue
                if needle not in line:
                    continue
                try:
                    doc = json.loads(line)
                except (json.JSONDecodeError, ValueError, RecursionError):
                    continue   # RecursionError: deeply nested JSON
                if isinstance(doc, dict):
                    yield doc
    except (OSError, gzip.BadGzipFile, EOFError, UnicodeDecodeError, zlib.error):
        return
    finally:
        raw.close()


def episode_get(episode_id: str) -> dict | None:
    """Return the full local record for one episode, or None.

    Local episodes live under ``{base}/{graph}/{user}/{host}/{date}/``, shared
    by every run directory of this user on this host, so a process in any cwd
    (e.g. an anonymous worker) finds episodes written elsewhere. Every date
    directory and file (``.jsonl`` and ``.jsonl.gz``) is scanned, newest date
    first, stopping at the first date directory with a match. When a repair appended a later record with the same id, the record
    with the greatest ``memory:revised`` wins (unrevised records rank lowest).
    Other hosts' episodes are not reachable here.
    """
    suffix = _episode_suffix(episode_id)
    if suffix is None:
        return None
    base = _base_dir()
    graph = _safe_component(os.environ.get("NEPTUNE_GRAPH_ID", "unknown"))
    user = _safe_component(os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER", "unknown")))
    host = _safe_component(_HOST)
    # graph/user/host/date opened O_DIRECTORY|O_NOFOLLOW relative to the
    # parent fd, as read_room_file_family does: a symlinked component
    # anywhere below the base dir is never followed (CN-034).
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    opened: list[int] = []
    best = None
    try:
        try:
            fd = os.open(str(base), os.O_RDONLY | os.O_DIRECTORY)
            opened.append(fd)
            for comp in (graph, user, host):
                fd = os.open(comp, dir_flags, dir_fd=fd)
                opened.append(fd)
            date_names = sorted(os.listdir(fd), reverse=True)
        except OSError:
            return None
        host_fd = fd
        needle = suffix
        for dname in date_names:
            try:
                dfd = os.open(dname, dir_flags, dir_fd=host_fd)
            except OSError:
                continue   # a symlink, a file, or gone
            try:
                names = sorted(n for n in os.listdir(dfd)
                               if n.endswith(".jsonl") or n.endswith(".jsonl.gz"))
                for name in names:
                    for doc in _scan_lines(dfd, name, needle):
                        if _episode_suffix(doc.get("@id", "") or doc.get("id", "")) != suffix:
                            continue
                        if best is None or str(doc.get("memory:revised", "")) > str(best.get("memory:revised", "")):
                            best = doc
            except OSError:
                pass
            finally:
                os.close(dfd)
            if best is not None:
                # A repair record is appended after the original, so it is in
                # this or a newer date dir, all already scanned (newest first).
                break
    finally:
        for o in opened:
            os.close(o)
    return best
