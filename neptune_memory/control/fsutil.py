# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Safe file primitives for every config file the control center touches.

Two kinds of files, two policies:

* **Our own state** (``control.json``, backups, daemon files, locks): 0600
  files in 0700 dirs, owned by the user, never followed if a symlink — a
  planted symlink must not redirect a read or a write (``own=True``).
* **A harness's config** (``~/.kiro/agents/*.json``, ``~/.claude.json``,
  ``~/.claude/settings.json``): owned by the user and often symlinked into a
  dotfiles repo. The symlink is preserved (the write lands in its target) and
  the file's mode is kept. We never chmod a directory we do not own.

Every read-merge-write is serialized by a reentrant thread lock plus an
``fcntl`` lock on a SEPARATE lock file — never on the data file, whose inode
``os.replace`` swaps (a lock on a replaced inode guards nothing).

@module neptune_memory.control.fsutil
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import secrets
import stat
import threading
import time
from pathlib import Path

from . import paths

_THREAD_LOCK = threading.RLock()
_HELD: dict[str, int] = {}

#: Refuse to parse a config larger than this; a runaway file is not ours to fix.
MAX_JSON_BYTES = 16 * 1024 * 1024

#: Backup runs kept (oldest pruned first).
BACKUP_RETENTION = 5


class UnsafePath(OSError):
    """A path we refuse to read or write (symlinked own state, wrong owner, ...)."""


# --------------------------------------------------------------------- locks


def _lock_path_for(target: Path) -> Path:
    # Keyed on the realpath: two writers naming one dir by different paths
    # (a symlinked ~/.kiro, a relative path) must take the same lock.
    digest = hashlib.sha256(os.path.realpath(os.fspath(target)).encode("utf-8")).hexdigest()[:16]
    return paths.state_dir() / "locks" / f"{digest}.lock"


def ensure_private_dir(d: Path) -> Path:
    """Create *d* (and parents) 0700; refuse a symlinked or foreign-owned leaf.

    Every component this call CREATES is 0700:
    ``Path.mkdir(parents=True, mode=...)`` applies the mode to the leaf only,
    so the missing chain is created top-down here, each one chmod-ed past the
    umask. A component that already exists is left alone (for
    ``~/.local/state`` that is the XDG rule: not ours to tighten).

    Trust boundary: the first component that exists when the call starts is
    opened by path and FOLLOWED if it is a symlink (a symlinked ``~/.local``
    or ``XDG_STATE_HOME`` is legitimate), and it and its ancestors are not
    ownership-checked; pointing state under a directory other users can write
    is out of scope. From there on every component is opened ``O_NOFOLLOW``
    through its parent's fd: a symlink or non-directory there is refused, and
    a component someone else created concurrently is accepted only when it is
    ours and not group/world writable.
    """
    d = Path(d)
    missing = []
    p = d
    while not os.path.lexists(p) and p != p.parent:
        missing.append(p)
        p = p.parent
    if missing:
        # Create each component through its parent's dir fd and reopen it with
        # O_NOFOLLOW, so a symlink swapped in at a component we just created is
        # refused instead of followed.
        dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        fd = os.open(p, dflags)
        try:
            for comp in reversed(missing):
                created = True
                try:
                    os.mkdir(comp.name, 0o700, dir_fd=fd)
                except FileExistsError:
                    created = False  # a concurrent creator won; its mode is its own
                try:
                    nfd = os.open(comp.name, dflags | os.O_NOFOLLOW, dir_fd=fd)
                except OSError as e:
                    if e.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise UnsafePath(f"refusing non-directory or symlink {comp}") from e
                    raise
                os.close(fd)
                fd = nfd
                if created:
                    os.fchmod(fd, 0o700)  # the umask masked mkdir's mode
                else:
                    # A component we meant to create and someone else made:
                    # fine if it is ours and not writable by others (another
                    # of our processes racing us), refused otherwise, so our
                    # chain is never built inside a directory another user
                    # can rename it out of.
                    st = os.fstat(fd)
                    if st.st_uid != os.getuid() or st.st_mode & 0o022:
                        raise UnsafePath(f"refusing {comp}: created concurrently by another "
                                         f"user or writable by others")
        finally:
            os.close(fd)
    # No by-path mkdir here: it would recreate a chain renamed away after the
    # fd walk with Path.mkdir's semantics (parents at the umask, symlinks
    # followed), the race the walk closes.
    if not os.path.lexists(d):
        raise UnsafePath(f"{d} disappeared while it was being created")
    st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise UnsafePath(f"refusing non-directory or symlink {d}")
    if st.st_uid != os.getuid():
        raise UnsafePath(f"{d} is not owned by the current user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)
    return d


def _open_lock(path: str) -> int:
    ensure_private_dir(Path(path).parent)
    return os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)


@contextlib.contextmanager
def locked(*targets: Path, extra_lock_files: tuple = ()):
    """Hold the RMW lock for every target (sorted, so two callers never deadlock).

    *extra_lock_files* are lock files owned by ANOTHER writer of the same data
    (e.g. the KiroCrew app's ``.wiring.lock`` for ``~/.kiro/agents``); taking them
    too serializes us with that writer. A lock whose parent dir does not exist
    is skipped: that writer is not installed, so there is nothing to race.
    One whose dir exists but which we cannot open (a planted symlink → ELOOP,
    EACCES) REFUSES the write with :class:`UnsafePath` naming the file
: skipping it would race that writer.
    """
    ours = {str(_lock_path_for(Path(t))) for t in targets}
    theirs = {str(p) for p in extra_lock_files if Path(p).parent.is_dir()}
    with _THREAD_LOCK:
        acquired: list[tuple[str, int, bool]] = []
        try:
            for lf in sorted(ours | theirs):
                if lf in _HELD:  # reentrant within this process
                    acquired.append((lf, _HELD[lf], False))
                    continue
                if lf in ours:
                    fd = _open_lock(lf)
                else:
                    try:
                        fd = os.open(lf, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
                    except OSError as exc:
                        raise UnsafePath(
                            f"cannot open another writer's lock {lf}: {exc.strerror or exc} — "
                            f"refusing to write without it (remove or fix that file)") from exc
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except OSError:
                    os.close(fd)
                    raise
                _HELD[lf] = fd
                acquired.append((lf, fd, True))
            yield
        finally:
            for lf, fd, owner in reversed(acquired):
                if not owner:
                    continue
                _HELD.pop(lf, None)
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)


# --------------------------------------------------------------------- reads


def _read_own_bytes(path: Path) -> bytes | None:
    """Read our own state file: no symlinks anywhere at the leaf, owned by us,
    not group/world writable. Opened relative to the parent dir fd so the dir
    cannot be swapped between check and open. ``None`` when missing."""
    p = Path(path)
    try:
        dfd = os.open(str(p.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UnsafePath(f"cannot open {p.parent}: {exc.strerror or exc}") from exc
    try:
        dst = os.fstat(dfd)
        if dst.st_uid != os.getuid() or dst.st_mode & 0o022:
            raise UnsafePath(f"{p.parent} must be owned by you and not group/world writable")
        try:
            fd = os.open(p.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise UnsafePath(f"refusing {p}: {exc.strerror or exc}") from exc
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise UnsafePath(f"{p} must be a regular file owned by you, not group/world writable")
        if st.st_size > MAX_JSON_BYTES:
            raise UnsafePath(f"{p} is larger than {MAX_JSON_BYTES} bytes")
        chunks = []
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            chunks.append(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def open_private_append(path: Path):
    """Open one of our own log files for appending, as a binary file object.

    Neither the parent directory nor the file is followed through a symlink
    (O_NOFOLLOW, opened relative to the directory's descriptor), the directory
    must be the user's and writable by nobody else, the file is created 0600
    and must be the user's own regular file with a single link (a hard link to
    another file is refused), and the open never blocks (a planted FIFO fails
    instead of hanging). A planted link cannot redirect or discard
    (``-> /dev/null``) the log. Raises OSError (UnsafePath for an unsafe
    directory or file).
    """
    p = Path(path)
    dfd = os.open(str(p.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        dst = os.fstat(dfd)
        if dst.st_uid != os.getuid():
            raise UnsafePath(f"{p.parent} is not owned by you")
        if dst.st_mode & 0o022:
            raise UnsafePath(f"{p.parent} is writable by other users")
        fd = os.open(p.name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
                     | os.O_CLOEXEC, 0o600, dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafePath(f"{p} is not a regular file")
        if st.st_uid != os.getuid() or st.st_nlink != 1:
            raise UnsafePath(f"{p} is not a file of yours with a single link")
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "ab")


def open_regular_readonly(path: Path):
    """Open a log or state file for reading, as a binary file object.

    The read-side twin of the writers' ``O_NOFOLLOW``: the final component is
    never followed, the open never blocks (a planted FIFO fails instead of
    hanging ``logs``), and only a regular file is returned, so a link planted
    at a log path cannot make a reader show another file. Raises OSError
    (UnsafePath for a non-regular file).
    """
    fd = os.open(os.fspath(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafePath(f"{path} is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def open_regular_below(root: Path, path: Path):
    """Open *path* for reading (binary file object) without following any
    symlink between the known *root* and the leaf (c6 #2).

    The root is opened normally (it may be a relocated, symlinked dir); each
    component below it with ``O_NOFOLLOW|O_DIRECTORY`` relative to its parent's
    descriptor, and the leaf with ``O_NOFOLLOW|O_NONBLOCK`` (a planted FIFO
    fails instead of hanging) and must be a regular file. A *path* not
    lexically under *root* falls back to the leaf-only guard
    (:func:`open_regular_readonly`). Raises OSError.
    """
    try:
        parts = Path(path).relative_to(root).parts
    except ValueError:
        parts = ()
    if not parts:
        return open_regular_readonly(path)
    dfd = os.open(os.fspath(root), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for comp in parts[:-1]:
            nxt = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                          dir_fd=dfd)
            os.close(dfd)
            dfd = nxt
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafePath(f"{path} is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def read_regular_bytes(path: Path, limit: int) -> bytes | None:
    """*path*'s bytes when it is a regular file of at most *limit* bytes, else
    None (missing, a symlink, a FIFO or device, too large, unreadable).

    For files other writers own (telemetry cursors, dispatch pid files): the
    final component is never followed (O_NOFOLLOW) and the open never blocks
    (O_NONBLOCK), so a planted FIFO or symlink cannot hang or redirect the
    caller. Never raises.
    """
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        # One os.read may return fewer bytes than asked (a signal): loop
        # until EOF, still capped at limit + 1 so oversize is seen.
        chunks: list = []
        remaining = limit + 1
        while remaining > 0:
            b = os.read(fd, min(remaining, 1 << 20))
            if not b:
                break
            chunks.append(b)
            remaining -= len(b)
        data = b"".join(chunks)
        return data if len(data) <= limit else None
    except OSError:
        return None
    finally:
        os.close(fd)


def read_text_file(path: Path, *, limit: int = MAX_JSON_BYTES) -> tuple[str | None, str]:
    """Read a config file that is not our own state. Returns ``(text, error)``;
    a missing file is ``(None, "")``. Never raises, never blocks.

    The path is opened ONCE, with ``O_NONBLOCK``, and the descriptor is checked
    (a regular file, at most *limit* bytes) before reading, so a FIFO or device
    at the path, or swapped in at any moment, cannot hang the reader. Symlinks are followed (dotfiles setups). Callers that
    need both the parsed document and its text use :func:`read_json_text`, so
    both come from the same open.
    """
    p = Path(path)
    try:
        try:
            fd = os.open(str(p), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            return None, ""
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None, f"{p} is not a regular file"
            if st.st_size > limit:
                return None, f"{p} is larger than {limit} bytes"
            raw = fh.read(limit + 1)
        if len(raw) > limit:
            return None, f"{p} is larger than {limit} bytes"
        return raw.decode("utf-8"), ""
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"cannot read {p}: {getattr(exc, 'strerror', None) or exc}"


def read_json_text(path: Path, *, own: bool = False) -> tuple[object, str, str]:
    """Parse a JSON file. Returns ``(data, text, error)``; a missing file is
    ``(None, "", "")``. The text is the exact bytes that were parsed (one open).

    Never raises. An unreadable or malformed file is reported, not fixed — and
    a harness config we cannot parse is never overwritten by any caller.
    """
    p = Path(path)
    try:
        if own:
            raw = _read_own_bytes(p)
            if raw is None:
                return None, "", ""
            text = raw.decode("utf-8")
        else:
            text, err = read_text_file(p)
            if err:
                return None, "", err
            if text is None:
                return None, "", ""
    except UnsafePath as exc:
        return None, "", str(exc)
    except (OSError, UnicodeDecodeError) as exc:
        return None, "", f"cannot read {p}: {getattr(exc, 'strerror', None) or exc}"
    if not text.strip():
        return None, text, f"{p} is empty"
    try:
        return json.loads(text), text, ""
    except ValueError as exc:
        return None, text, f"{p} is not valid JSON ({exc.msg} at line {exc.lineno})"


def read_json(path: Path, *, own: bool = False) -> tuple[object, str]:
    """Parse a JSON file. Returns ``(data, error)``; a missing file is ``(None, "")``.

    Never raises; see :func:`read_json_text`.
    """
    data, _text, err = read_json_text(path, own=own)
    return data, err


# -------------------------------------------------------------------- writes


def resolve_write_target(path: Path, *, own: bool) -> Path:
    """The file a write to *path* must land in.

    ``own``: a symlink is refused. Otherwise a symlink is followed to its
    target so a dotfiles-managed link survives the write.
    """
    p = Path(path)
    if p.is_symlink():
        if own:
            raise UnsafePath(f"refusing to write through symlink {p}")
        return Path(os.path.realpath(p))
    return p


def atomic_write_text(path: Path, text: str, *, own: bool, mode: int | None = None) -> Path:
    """Write *text* to *path* atomically (temp file in the same dir + rename).

    Own state: the dir is created/verified 0700 and owned by us, the file is
    0600, and symlinks are refused. Harness config: the existing file mode is
    kept (new files get 0600 unless *mode* says otherwise) and the parent
    directory's mode is never changed.
    @returns the path actually written (a symlink's target)
    """
    target = resolve_write_target(Path(path), own=own)
    parent = target.parent
    if own:
        ensure_private_dir(parent)
        file_mode = 0o600
    else:
        parent.mkdir(parents=True, exist_ok=True)
        try:
            file_mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            file_mode = 0o600 if mode is None else mode
    tmp = parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, file_mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(parent)
    return target


# fsync on a directory descriptor is unsupported on some filesystems/platforms;
# those errors mean "no durability to add", not a failed write.
_DIR_FSYNC_UNSUPPORTED = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EBADF, errno.EROFS}


def _fsync_dir(parent: Path) -> None:
    """fsync *parent* after a rename so the new directory entry survives a
    crash: the content fsync alone does not persist the
    rename. A directory we cannot open, or a filesystem that does not support
    fsync on a directory, is skipped — the write itself already landed."""
    try:
        dfd = os.open(str(parent), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError as exc:
        if exc.errno not in _DIR_FSYNC_UNSUPPORTED:
            raise
    finally:
        os.close(dfd)


def atomic_write_json(path: Path, data: object, *, own: bool, mode: int | None = None) -> Path:
    """JSON flavour of :func:`atomic_write_text` (2-space indent, trailing newline)."""
    return atomic_write_text(path, json.dumps(data, indent=2) + "\n", own=own, mode=mode)


# ------------------------------------------------------------------- backups


class Backup:
    """One run's backup set: each file is saved at most once, before its first edit.

    Backups are 0600 files in a 0700 chain under ``control_dir/backups``;
    only the newest :data:`BACKUP_RETENTION` runs are kept. A file that may
    hold account material (``~/.claude.json``) is backed up by subtree only —
    the keys we are about to change — via :meth:`save_subtree`.
    """

    def __init__(self, label: str):
        # One clock read: a UTC second stamp plus its nanosecond fraction, so
        # names sort in creation order even within one second.
        now_ns = time.time_ns()
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(now_ns // 1_000_000_000))
        self.run_dir = paths.backups_dir() / f"{stamp}.{now_ns % 1_000_000_000:09d}Z-{os.getpid()}"
        self.label = label
        self._done: set[str] = set()

    def _dest(self, src: Path) -> Path:
        rel = Path(str(src).lstrip(os.sep))
        dest = self.run_dir / self.label / rel
        d = paths.backups_dir()
        ensure_private_dir(d)
        cur = d
        for part in dest.parent.relative_to(d).parts:
            cur = cur / part
            ensure_private_dir(cur)
        return dest

    def _write_new(self, dest: Path, data: bytes) -> None:
        fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)

    def save(self, path: Path) -> Path | None:
        """Copy *path* (if it is a regular file) into the backup set.

        Bounded by :data:`MAX_JSON_BYTES` like the module's other readers: a
        larger file raises :class:`UnsafePath` (an OSError) so the caller
        refuses the edit instead of writing it without a backup.
        """
        src = Path(os.path.realpath(path))
        key = str(src)
        if key in self._done or not src.is_file():
            return None
        with open(src, "rb") as fh:
            if os.fstat(fh.fileno()).st_size > MAX_JSON_BYTES:
                raise UnsafePath(f"{src} is larger than {MAX_JSON_BYTES} bytes — not backed up")
            data = fh.read(MAX_JSON_BYTES + 1)
        if len(data) > MAX_JSON_BYTES:  # grew between the stat and the read
            raise UnsafePath(f"{src} is larger than {MAX_JSON_BYTES} bytes — not backed up")
        dest = self._dest(src)
        self._write_new(dest, data)
        self._done.add(key)
        _prune_backups(keep=self.run_dir)
        return dest

    def save_subtree(self, path: Path, doc: dict, keys) -> Path | None:
        """Back up only ``{k: doc[k]}`` for *keys* (as JSON) — never the whole file."""
        src = Path(os.path.realpath(path))
        key = f"{src}#subtree"
        if key in self._done:
            return None
        dest = self._dest(src).with_name(src.name + ".subtree.json")
        payload = {k: doc.get(k) for k in keys if isinstance(doc, dict)}
        self._write_new(dest, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
        self._done.add(key)
        _prune_backups(keep=self.run_dir)
        return dest


#: Record keys that name a backup file uninstall restores from.
_REFERENCED_BACKUP_KEYS = ("orig_backup", "settings_backup", "backup_file")


def _referenced_runs() -> set | None:
    """Backup run dirs control.json still points at, or ``None`` when the
    registry cannot be read (then nothing may be pruned: we cannot tell)."""
    data, err = read_json(paths.control_file(), own=True)
    if err:
        return None
    root = os.path.realpath(paths.backups_dir())
    found: set = set()

    def _walk(obj) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in _REFERENCED_BACKUP_KEYS and isinstance(v, str) and v:
                    real = os.path.realpath(v)
                    if real != root and os.path.commonpath([real, root]) == root:
                        found.add(os.path.relpath(real, root).split(os.sep)[0])
                else:
                    _walk(v)
        elif isinstance(obj, list):
            for v in obj:
                _walk(v)

    _walk(data or {})
    return found


def _prune_backups(keep: Path | None = None) -> None:
    """Keep the newest :data:`BACKUP_RETENTION` runs — and every run a recorded
    ``orig_backup`` / ``settings_backup`` / ``backup_file`` points at, the
    pristine pre-install file uninstall restores."""
    d = paths.backups_dir()
    try:
        runs = sorted((p for p in d.iterdir() if p.is_dir() and not p.is_symlink()), key=lambda p: p.name)
    except OSError:
        return
    import shutil

    old_runs = runs[:-BACKUP_RETENTION]
    if not old_runs:
        return
    referenced = _referenced_runs()  # read lazily: only when something would go
    if referenced is None:
        return
    for old in old_runs:
        if (keep is not None and old == keep) or old.name in referenced:
            continue
        shutil.rmtree(old, ignore_errors=True)
