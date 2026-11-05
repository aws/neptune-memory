# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local audit log and episode storage for recovery.

Audit: records all graph-mutating MCP tool calls to local JSONL.
Episodes: records full conversation turns (human_input + agent_response):
episodes.episode_write appends them, and episode_close here compresses the
files.

Both use the same directory structure:
  {base}/{graph}/{user}/{host}/{YYYY-MM-DD}/{cwd_slug}_{session}.jsonl[.gz]

Kill switch: set NEPTUNE_MEMORY_AUDIT=0 to disable audit writes.
"""

import atexit, contextlib, errno, gzip, json, os, platform, re, signal, stat as stat_mod, sys
import tempfile, threading, time
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # no flock (Windows): live files are told apart by age only
    fcntl = None

_audit_file = None
_audit_path_active = None
# Reentrant: the SIGTERM handler runs audit_close() on the main thread, which
# may be inside audit_write() or audit_close() holding the lock already.
_audit_lock = threading.RLock()
_audit_seq = 0
_ROTATION_THRESHOLD = 10 * 1024 * 1024  # 10MB
_HOST = platform.node().split(".")[0]  # short hostname


def _safe_component(value: str) -> str:
    """Sanitize a value for use as a single path component."""
    if not value or "/" in value or "\\" in value or ".." in value or value in (".", ".."):
        return "unknown"
    return value


def _cwd_slug() -> str:
    """Munge the working folder to a safe filename component: [a-zA-Z0-9._-]
    only, max 64 chars. The project folder a Claude Code hook gets in
    NEPTUNE_MEMORY_PROJECT_DIR (its cwd follows a `cd`), else the cwd."""
    try:
        name = Path(os.environ.get("NEPTUNE_MEMORY_PROJECT_DIR") or os.getcwd()).name
    except (FileNotFoundError, OSError):
        return "unknown"
    slug = re.sub(r'[^a-zA-Z0-9._-]', '_', name)
    slug = re.sub(r'_+', '_', slug).strip('._-')
    return (slug[:64] if slug else "root")


def _base_dir(kind: str) -> Path:
    """Base directory for audit or episodes."""
    if kind == "audit":
        return Path(os.environ.get(
            "NEPTUNE_MEMORY_AUDIT_DIR",
            str(Path.home() / ".local" / "share" / "neptune-memory" / "audit"),
        ))
    else:
        return Path(os.environ.get(
            "NEPTUNE_MEMORY_EPISODE_DIR",
            str(Path.home() / ".local" / "share" / "neptune-memory" / "episodes"),
        ))


def _resolve_dir(kind: str) -> Path:
    """Resolve full directory path: {base}/{graph}/{user}/{host}/{YYYY-MM-DD}/"""
    base = _base_dir(kind)
    graph = _safe_component(os.environ.get("NEPTUNE_GRAPH_ID", "unknown"))
    user = _safe_component(os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER", "unknown")))
    host = _safe_component(_HOST)
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    d = base / graph / user / host / date
    d.mkdir(parents=True, exist_ok=True)
    # Secure all directories in the chain
    for p in [base, base / graph, base / graph / user, base / graph / user / host, d]:
        try:
            os.chmod(str(p), 0o700)
        except OSError:
            pass
    return d


def _filename(session_id: str | None = None) -> str:
    """Filename: {cwd_slug}_{session}.jsonl"""
    if session_id is None:
        from neptune_memory.graph import _get_session_id
        # A non-agent process (supervisor, worker-loop) has no session (USI
        # Layer 1b); its mutating calls are still audited.
        session_id = (_get_session_id() or "nosession").split("/")[-1]
    return f"{_cwd_slug()}_{session_id}.jsonl"


# ── Audit log (MCP server, long-lived process) ───────────────────────────

def _audit_path() -> Path:
    return _resolve_dir("audit") / _filename()


def _redact_req(req: dict) -> dict:
    """Redact secrets in request values, including nested dicts/lists
    (e.g. GraphQuery params) — not just top-level strings."""
    from neptune_memory.graph import _redact_secrets
    redacted = {}
    for k, v in req.items():
        if isinstance(v, str):
            # No length gate: short secrets must be redacted too, and this
            # keeps top-level and nested values consistent.
            redacted[k] = _redact_secrets(v)[0]
        elif isinstance(v, (dict, list, tuple)):
            s = json.dumps(v, ensure_ascii=False, default=str)
            redacted[k] = json.loads(_redact_secrets(s)[0])
        else:
            redacted[k] = v
    return redacted


def _redact_res(res: dict) -> dict:
    from neptune_memory.graph import _redact_secrets
    serialized = json.dumps(res, ensure_ascii=False, default=str)
    redacted, _ = _redact_secrets(serialized)
    return json.loads(redacted)


def audit_write(op: str, req: dict, res: dict | None,
                err: str | None = None, dur_ms: int = 0,
                extra: dict | None = None):
    """Append one audit entry. Thread-safe, best-effort.

    extra: optional additional top-level fields (e.g. session, agent_iri)
    merged into the entry without overriding the core fields.
    """
    global _audit_file, _audit_path_active, _audit_seq
    if os.environ.get("NEPTUNE_MEMORY_AUDIT", "1") == "0":
        return
    try:
        safe_req = _redact_req(req)
        safe_res = _redact_res(res) if res else None
    except Exception:
        # Fail closed: never write unredacted content to disk.
        safe_req = {"_redaction_failed": True, "keys": sorted(map(str, req))}
        safe_res = {"_redaction_failed": True} if res else None

    with _audit_lock:
        _audit_seq += 1
        try:
            entry = {
                "$v": 1,
                "ts": datetime.now(timezone.utc).isoformat(),
                "seq": _audit_seq,
                "op": op,
                "caller": os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli"),
                "graph": os.environ.get("NEPTUNE_GRAPH_ID", "unknown"),
                "cwd": os.getcwd(),
                "req": safe_req,
                "dur_ms": dur_ms,
            }
            if extra:
                for k, v in extra.items():
                    entry.setdefault(k, v)
            if err:
                from neptune_memory.graph import _redact_secrets
                try:
                    entry["err"], _ = _redact_secrets(err[:500])
                except Exception:
                    entry["err"] = "[redaction failed]"
            elif safe_res is not None:
                entry["res"] = safe_res

            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"),
                              default=str) + "\n"
        except Exception:
            return  # best-effort: auditing must never break the caller

        try:
            if _audit_file is not None and not _still_ours(_audit_file, _audit_path_active):
                # Another process compressed and deleted the file: an older
                # NeptuneMemory, from before the lock, compresses every other
                # .jsonl when it loads this module. Entries written to the
                # deleted file would be lost, so open a new one.
                old, _ = _detach()
                try:
                    old.close()
                except OSError:
                    pass
            if _audit_file is None:
                opened = _open_live(_audit_path())
                if opened is None:
                    return
                fd, path = opened
                _audit_file = os.fdopen(fd, "a", encoding="utf-8")
                _audit_path_active = path

            _audit_file.write(line)
            _audit_file.flush()
            if _audit_file.tell() > _ROTATION_THRESHOLD:
                _rotate()
        except Exception:
            pass


def _open_live(path: Path):
    """Open the audit file for appending, and hold an flock on it for as long
    as it is open: _recover_partial() in another process leaves a locked file
    alone. Returns (fd, path), or None if the file is not a regular file we
    own. The file is open for reading too: _compress reads it through fd.

    _recover_partial() deletes a file only while it holds that lock. If it
    did so between our open and our lock, path no longer names our file, and
    it is opened again.

    A lock that another process holds means another live writer of the same
    name: the same project folder name and session id, as when two servers
    run in one project folder (they read one session file). That writer compresses and
    deletes the file when it closes, so this process writes a file of its
    own, {name}-p{pid}.jsonl, instead. (_recover_partial() locks only files
    last written a day ago or more, and this file is in today's folder.)
    """
    stem = path.name[:-len(".jsonl")] if path.name.endswith(".jsonl") else path.name
    own = path.with_name(f"{stem}-p{os.getpid()}.jsonl")
    for _ in range(3):
        fd = os.open(str(path),
                     os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return None
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                if _held(e):
                    os.close(fd)
                    if path == own:
                        return None
                    path = own
                    continue
                # no flock on this filesystem: write unlocked
        if _names(path, st):
            return fd, path
        os.close(fd)
    return None


def _held(e: OSError) -> bool:
    """True when a refused flock(LOCK_NB) means that another holder has the
    lock: EWOULDBLOCK, or the EACCES some NFS servers give for a conflicting
    lock. Other errors (ENOLCK, EBADF) mean that the lock cannot be had."""
    return isinstance(e, BlockingIOError) or e.errno in (errno.EACCES, errno.EAGAIN)


def _names(path: Path, st) -> bool:
    """True while path names the file whose fstat() is st."""
    try:
        now = os.stat(str(path))
    except OSError:
        return False
    return (now.st_dev, now.st_ino) == (st.st_dev, st.st_ino)


def _still_ours(f, path) -> bool:
    """True while path still names the file f has open."""
    try:
        return _names(path, os.fstat(f.fileno()))
    except (OSError, ValueError):
        return False


def _detach():
    """Take the open audit file out of the module state and return it with
    its path, or (None, None). Callers compress and close it after this, so
    a SIGTERM that runs audit_close() again in the meantime (see
    _sigterm_handler) finds no open file and leaves the compression alone."""
    global _audit_file, _audit_path_active
    f, path = _audit_file, _audit_path_active
    _audit_file = None
    _audit_path_active = None
    return f, path


def _rotate():
    """Compress current file and start a new one. The file is compressed
    and deleted before it is closed, while its lock is still held."""
    f, path = _detach()
    if f is None:
        return
    try:
        f.flush()
        _compress(path, f.fileno())
    finally:
        f.close()


def _compress(path: Path, fd: int, stop: threading.Event | None = None) -> bool:
    """Gzip the file open on fd into an archive beside path, then delete
    path. True when it did.

    The caller opened fd with O_NOFOLLOW, checked that it is a regular file
    we own, and holds its flock where the file system takes locks. The
    content is read through fd and path is not opened again, so a file put
    at path after that check is not read. Nothing is done when path no
    longer names fd's file (another process compressed it, or put a new file
    there), and path is deleted only while it still does.

    The archive is written to a new file with a random name (mkstemp opens
    it O_CREAT|O_EXCL|O_NOFOLLOW, mode 0600), so nothing planted at a name
    known in advance is followed or written through; _place_archive then
    names it without replacing a file.

    stop: set when the process exits (see start_recovery). A compression on
    the recovery thread then leaves its file for a later start.
    """
    st = os.fstat(fd)
    if (not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or not _names(path, st)):
        return False
    # Built as strings: Path.with_suffix() cuts at the last dot, so a folder
    # name with a dot (foo.github.io) gave every session the same archive name.
    stem = path.name[:-len(".jsonl")] if path.name.endswith(".jsonl") else path.name
    tmp_fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f"{stem}.",
                                   suffix=".jsonl.gz.tmp")
    try:
        with os.fdopen(tmp_fd, "wb") as raw:
            with gzip.open(raw, "wb") as f_out:
                f_out.writelines(_chunks(fd))
            raw.flush()
            os.fsync(raw.fileno())
        # A signal between these two would leave the .jsonl next to its
        # archive, still listed, and the close at exit would compress it
        # again: two archives, and every line in them found twice. An exit
        # by SIGTERM, Ctrl-C or a normal end takes _audit_lock (audit_close),
        # so it waits for the two on the recovery thread, where no signal is
        # held; a SIGHUP, which has no handler, ends the process at once.
        with _audit_lock, _signals_held():
            if stop is not None and stop.is_set():
                return False  # the process exits: a later start compresses it
            _place_archive(Path(tmp), path.parent, stem)
            if _names(path, st):
                path.unlink()
        return True
    finally:
        try:
            os.unlink(tmp)  # the archive is a second name for it now, or unfinished
        except FileNotFoundError:
            pass  # named by os.rename


def _chunks(fd, size=1 << 20):
    """The bytes of the file open on fd, from its start, in pieces."""
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, size)
        if not chunk:
            return
        yield chunk


def _place_archive(tmp: Path, parent: Path, stem: str) -> Path:
    """Give the finished archive at tmp its name, {stem}.jsonl.gz, or
    {stem}.{n}.jsonl.gz with the lowest n that is free, and return it.

    os.link fails on a name that exists, a symlink too: two compressions
    that pick one name at the same moment keep both archives (a rename would
    replace the first), and nothing at the name is followed. The caller
    deletes tmp. Where the file system has no hard links, os.rename to a
    name that does not exist yet: a short window remains there."""
    links = True
    for n in range(10_000):
        gz = parent / (f"{stem}.jsonl.gz" if n == 0 else f"{stem}.{n}.jsonl.gz")
        if links:
            try:
                os.link(tmp, gz)
                return gz
            except FileExistsError:
                if _same_file(gz, tmp):
                    return gz  # NFS: a link sent again that had worked the first time
                continue
            except OSError:
                links = False  # no hard links on this file system
        if not os.path.lexists(gz):
            os.rename(tmp, gz)
            return gz
    raise FileExistsError(f"no free archive name for {stem} in {parent}")


def _same_file(a: Path, b: Path) -> bool:
    try:
        sa, sb = os.lstat(a), os.lstat(b)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


_HELD_SIGNALS = {getattr(signal, name) for name in ("SIGTERM", "SIGINT", "SIGHUP")
                 if hasattr(signal, name)}


@contextlib.contextmanager
def _signals_held():
    """SIGTERM, SIGINT and SIGHUP wait until the block ends: blocked on this
    thread, then delivered (Python runs their handlers on the main thread).
    That holds them for the process only when it has one thread: the system
    gives a signal to a thread that does not block it, and Python then runs
    the handler during the block. Where pthread_sigmask is missing, they are
    not held."""
    try:
        old = signal.pthread_sigmask(signal.SIG_BLOCK, _HELD_SIGNALS)
    except (AttributeError, OSError, ValueError):
        old = None
    try:
        yield
    finally:
        if old is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)


#: _recover_partial() compresses a .jsonl only when no writer holds its lock
#: and it was last written at least this long ago: a server from before the
#: lock may still be writing to a younger file, and an episode append holds
#: the lock only while it writes.
_ORPHAN_AGE_SECONDS = 24 * 3600
#: A younger .gz.tmp may be a compression that is still running.
_TMP_AGE_SECONDS = 3600
#: A legacy room file (episode-search-local.md §3.5): the episode folder
#: holds it, but bin/rooms-migrate-to-graph reads it only as this plain
#: .jsonl (episodes.read_room_file_family), so _recover_partial leaves it.
#: Session ids are s-<hex> (session_identity), so no session file matches.
_ROOM_FILE_RE = re.compile(r"ORG-[0-9a-f]{8}_ORG-[0-9a-f]{8}\.jsonl\Z")


def _recover_partial(stop: threading.Event | None = None) -> list:
    """Finish what dead writers left in the audit and the episode folders:
    delete interrupted compressions (.gz.tmp) and compress the .jsonl files
    no live writer holds. Returns the errors met, other than files that went
    away meanwhile. Once stop is set, it compresses no more files.

    bin/mcp-server runs this once at start, on a thread (start_recovery).
    It does not run on import: the hooks import this module too, and
    compressing on import deleted the live file of every other running
    server, so their later entries were lost.

    The episode folder is swept too: a Stop or capture killed between its
    append and its close, or a close that could not take the file's lock
    (_compress_episode), leaves a .jsonl that no later close names. Legacy
    room files are left as they are (_ROOM_FILE_RE): the room migration
    reads them only uncompressed.
    """
    errors, seen = [], set()
    now = time.time()
    for kind in ("audit", "episodes"):
        d = _base_dir(kind)
        if not d.is_dir() or d.resolve() in seen:
            continue
        seen.add(d.resolve())
        for tmp in list(d.rglob("*.jsonl.gz.tmp")):
            try:
                if tmp.lstat().st_mtime < now - _TMP_AGE_SECONDS:
                    tmp.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                errors.append(e)
        # A live writer's file is kept by its lock (each server holds one on
        # its audit file, an append on its episode file) and by its age, not
        # by name: the name of this server's audit file asks the graph for the
        # session (graph._get_session_id), which can fail or wait here.
        for jsonl in list(d.rglob("*.jsonl")):
            if stop is not None and stop.is_set():
                return errors
            if _ROOM_FILE_RE.match(jsonl.name):
                continue
            try:
                _compress_orphan(jsonl, now - _ORPHAN_AGE_SECONDS, stop)
            except FileNotFoundError:
                pass
            except OSError as e:
                errors.append(e)
    return errors


def _compress_orphan(path: Path, cutoff: float, stop: threading.Event | None = None):
    """Compress path if it is a regular file we own, last written before
    cutoff, and not locked by a live writer (see _open_live and
    episodes.episode_write). A file whose lock cannot be had at all (no
    flock on the file system) is left as it is: nothing would then keep
    another server's clean-up from compressing it at the same time, and the
    two archives would hold every line twice. Where there is no fcntl, the
    age alone tells."""
    # Open for writing: NFS takes flock() locks as fcntl() locks, and an
    # exclusive one needs a file open for writing (else EBADF). A file this
    # user may only read (mode 0400) is opened for reading: on NFS its lock
    # then fails, and the file is left.
    try:
        fd = os.open(str(path), os.O_RDWR | os.O_NOFOLLOW)
    except PermissionError:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if (not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mtime >= cutoff):
            return
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return  # a live writer holds it, or no lock can be had
        _compress(path, fd, stop)
    finally:
        os.close(fd)


#: Set when the process exits (_sigterm_handler, atexit): the recovery
#: thread then compresses no more files. The exit then takes _audit_lock in
#: audit_close, so it also waits for a compression on that thread that is
#: naming its archive and deleting its .jsonl (see _compress; not on SIGHUP).
_recovery_stop = threading.Event()


def start_recovery() -> threading.Thread:
    """Run _recover_partial on a daemon thread, and return the thread: a
    large backlog then does not hold up the MCP handshake. What goes wrong
    is printed to stderr, which the MCP client logs, in one line."""
    def run():
        try:
            errors = _recover_partial(_recovery_stop)
        except Exception as e:
            print(f"[NeptuneMemory audit] the clean-up of old audit and episode files "
                  f"stopped: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return
        if errors:
            print(f"[NeptuneMemory audit] {len(errors)} old audit or episode file(s) "
                  f"were not cleaned up. The first error: "
                  f"{type(errors[0]).__name__}: {errors[0]}", file=sys.stderr, flush=True)
    thread = threading.Thread(target=run, name="neptune-memory-recovery", daemon=True)
    thread.start()
    return thread


def audit_close():
    """Flush and compress on session end (before the close, while the
    file's lock is held; see _rotate)."""
    with _audit_lock:
        f, path = _detach()
        if f is None:
            return
        try:
            f.flush()
            _compress(path, f.fileno())
        except OSError:
            pass
        finally:
            try:
                f.close()
            except OSError:
                pass


# ── Episode files (episodes.episode_write appends to them) ────────────────

_episode_closing = False


def episode_close():
    """Compress the episode files this process wrote, on session end. A
    SIGTERM that arrives during the compression runs this again (see
    _sigterm_handler); that second call returns at once instead of
    compressing the same file a second time.

    The files are the ones episodes.episode_write appended to, so the close
    names no file itself: it needs no session lookup, and no graph client in
    a hook with no graph id.

    The compression holds an exclusive flock on the file, the lock that
    episodes.episode_write takes for each append: sessions of one project
    folder share a session id and so this file, and without the lock one
    session deleted the file while another appended to it. A file whose lock
    it cannot take stays listed, for a later close, and on disk: the startup
    recovery (_recover_partial) compresses it once it is a day old, if it can
    take the lock then. Where the file system takes no locks, nothing
    compresses it (_compress_orphan leaves a file it cannot lock)."""
    global _episode_closing
    if _episode_closing:
        return
    _episode_closing = True
    try:
        episodes = sys.modules.get("neptune_memory.episodes")
        written = getattr(episodes, "_written", [])
        for path in list(written):
            try:
                if _compress_episode(path) is False:
                    continue  # an append holds the lock: a later close tries again
            except Exception:
                pass
            try:
                written.remove(path)
            except ValueError:
                pass  # a close on another thread took it out
    finally:
        _episode_closing = False


#: How long episode_close waits for an append to the episode file to end. An
#: append holds the lock for one write. A SIGTERM that arrives during one runs
#: episode_close on the same thread (_sigterm_handler), which must not wait for
#: ever on that append; the file stays listed, and the close at exit compresses
#: it once the append has let go of the lock.
_EPISODE_LOCK_WAIT = 1.0


def _compress_episode(path: Path):
    """_compress under the file's flock (see episode_close). Returns False
    when it cannot take the lock: an append still holds it after
    _EPISODE_LOCK_WAIT, or the file system takes no locks, and then nothing
    keeps another session's append out of the file."""
    try:
        # Open for writing: NFS takes flock() locks as fcntl() locks, and an
        # exclusive one needs a file open for writing.
        fd = os.open(str(path), os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return
        if fcntl is None or not _lock_within(fd, _EPISODE_LOCK_WAIT):
            return False  # an append holds the lock, or there is no lock
        if os.fstat(fd).st_size == 0 or not _names(path, st):
            return  # empty, or another session compressed it while we waited
        _compress(path, fd)
    finally:
        os.close(fd)


def _lock_within(fd, seconds) -> bool:
    """Take LOCK_EX on fd, waiting at most seconds. False when another holder
    keeps it that long, and where the file system takes no locks."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as e:
            if not _held(e) or time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


# ── Shared utilities ──────────────────────────────────────────────────────
#
# Encryption at rest: the local audit directory inherits the host's at-rest
# boundary (Cloud Desktop: EBS encryption). There is deliberately no disk
# check here. The former findmnt "crypt" probe could never see EBS
# encryption, so it printed a false-positive warning to stderr on every
# server start, and the MCP server's stderr reaches the agent's context.

def _sigterm_handler(*_args):
    _recovery_stop.set()
    audit_close()
    episode_close()
    sys.exit(0)


# Module-level initialization
atexit.register(audit_close)
atexit.register(episode_close)
atexit.register(_recovery_stop.set)  # atexit runs the last one registered first
try:
    signal.signal(signal.SIGTERM, _sigterm_handler)
except (OSError, ValueError):
    pass
