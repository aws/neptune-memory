# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The launcher's half of Unified Session Identity.

Since USI the MCP server, the stop hook, episodes and capture refuse to run
without ``{cwd}/neptune-memory-state/session-id``: "the session
file is a launch requirement". The launcher is ``bin/neptune-memory mcp serve
|hook``, so it is what guarantees the file, in the order ``bin/setup``'s
``_ensure_session`` uses for the bare CLI:

1. a tmux fleet entry for this directory is the authority (Layer 1: "every
   launch rewrites the file from the store"): the file is written from its
   ``session_id`` (``nm-run-state session-id --label``) unless it already
   holds that id;
2. else a valid file already there is kept (a re-spawn, another agent in the
   same run directory, a file ``bin/setup``, worker-loop or ``nm-run-state``
   wrote) — unless it holds the id git has committed here: a committed
   session file arrives in every clone, so ``mcp serve`` gives it a fresh id
   (once, recorded outside the tree; see ``ensure``), or every clone would
   share one session;
3. else a workspace.json that exists but cannot be read means the directory
   may be a fleet entry, so nothing is minted (that would fork its identity);
4. else one id is minted and written.

Every write runs under the control center's lock for that directory, so two
control-center launchers spawning in one directory at once mint one id, not
two. The lock serializes only control-center launchers: ``bin/setup``,
``worker-loop`` and ``nm-run-state`` still write the file without it. When the
launcher writes the file inside a git work tree it adds ``neptune-memory-state/``
to that repository's local exclude (``.git/info/exclude``, never committed),
as ``scope bind`` does, so the file never shows up in ``git status``. The file is
written only through ``session_identity.write_session_file`` (the one writer,
``nm-run-state``): 0700 dir, no symlink followed, atomic rename. Nothing is
written into any agent config and no session env var is set.

Worker turns are not ours to launch: worker-loop writes the run dir's file
before it spawns the agent (Layer 3), so the launcher never mints for one.

@module neptune_memory.control.session
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

from . import fsutil

_UNREADABLE = object()

# The git calls here go through this name, so a test that replaces
# ``subprocess.run`` to record a launcher's children does not catch them.
_run = subprocess.run


class SessionError(RuntimeError):
    """The session file could not be ensured; the message says why."""


def _si():
    from neptune_memory import session_identity

    return session_identity


def workspace_path() -> Path:
    return Path(os.environ.get("NEPTUNE_MEMORY_WORKSPACE")
                or os.path.expanduser("~/.neptune-memory/workspace.json"))


def _fleet_entry(cwd: str):
    """The tmux workspace.json entry whose directory is *cwd*: ``(label,
    session_id)``; ``(None, "")`` when there is none (or no workspace.json);
    ``(_UNREADABLE, "")`` when the file exists but cannot be read. Same rule as
    bin/setup's ``_workspace_label_for``."""
    data, err = fsutil.read_json(workspace_path(), own=False)
    if data is None and not err:
        return None, ""
    if err or not isinstance(data, dict):
        return _UNREADABLE, ""
    want = os.path.realpath(cwd)
    for w in data.get("windows") or []:
        if not isinstance(w, dict):
            continue
        d = w.get("directory") or w.get("dir")
        if isinstance(d, str) and d and w.get("label") and \
                os.path.realpath(os.path.expanduser(d)) == want:
            return str(w["label"]), str(w.get("session_id") or "")
    return None, ""


def _in_git_tree(cwd: str) -> bool:
    """A ``.git`` entry in *cwd* or an ancestor: only then is git asked
    anything, so a launch outside any repository spawns no git at all."""
    d = os.path.realpath(cwd)
    while True:
        if os.path.lexists(os.path.join(d, ".git")):
            return True
        parent = os.path.dirname(d)
        if parent == d:
            return False
        d = parent


def _git(cwd: str, *args):
    """Hardened git in *cwd*: stdout bytes, or None on any failure. A parent's
    repository selection never redirects it: ``git_env`` drops
    ``checkout.GIT_LOCATION_ENV``."""
    from .checkout import git_argv, git_env

    try:
        r = _run(git_argv(cwd, *args), capture_output=True, timeout=5, check=False, env=git_env())
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


#: ``_committed_id``'s answer when the session file belongs to some
#: repository but its committed id cannot be read: a submodule (or a nested
#: repository) at ``neptune-memory-state``, or the state directory committed
#: in another letter case, which a case-insensitive filesystem opens as ours.
#: Whatever id the file holds counts as the committed one.
COMMITTED_ANY = "*"


def _committed_id(cwd: str) -> str | None:
    """The short session id git has committed for ``neptune-memory-state/session-id``
    here, :data:`COMMITTED_ANY`, or None (not a repo, not tracked, a conflict,
    unparseable).

    A committed session file arrives in every clone, so its id is shared by all
    of them. Only ``git ls-files`` and ``git cat-file blob`` run (hardened: no
    fsmonitor, no hooks; neither applies a clean/smudge filter or an eol
    conversion), and ids are compared, not bytes, so a CRLF checkout of the
    same id still matches. What says the id came with the clone without
    naming it exactly is :data:`COMMITTED_ANY`: a gitlink at or under the
    state directory (a submodule there), a ``.git`` inside it, or
    ``session-id`` committed in another letter case
    (``Neptune-Memory-State/Session-Id``, which macOS opens as ours). Other
    tracked files there (a committed ``scope-id`` alone) say nothing about
    this file: the user's own untracked ``session-id`` beside them is kept,
    or ``serve`` would fork the session a running server already cached.
    ``state_trust.committed`` keeps the directory-wide rule for ``scope-id`` and ``agent-iri``."""
    from neptune_memory import state_trust

    if os.path.lexists(os.path.join(cwd, _si().STATE_DIR_NAME, ".git")):
        return COMMITTED_ANY
    if not _in_git_tree(cwd):
        return None
    rel = f"{_si().STATE_DIR_NAME}/session-id"
    out = _git(cwd, "ls-files", "--stage", "-z", "--", *state_trust.STATE_PATHSPECS)
    if not out:
        return None
    want = rel.encode()
    entries = []
    for e in (e for e in out.split(b"\0") if e):
        meta, _, path = e.partition(b"\t")
        if meta.split()[:1] == [b"160000"] or (path != want and path.lower() == want.lower()):
            return COMMITTED_ANY  # a submodule there, or session-id in another letter case
        if path == want:
            entries.append(e)
    if not entries:
        return None
    if len(entries) != 1:
        return None  # a conflict (stages 1-3): nothing settled to compare with
    meta = entries[0].split(b"\t", 1)[0].split()
    if len(meta) != 3 or meta[2] != b"0":
        return None
    blob = _git(cwd, "cat-file", "blob", meta[1].decode("ascii", "replace"))
    if blob is None or len(blob) > 4096:
        return None
    text = blob.decode("utf-8", "replace").strip()
    si = _si()
    return si.short_id(text) if si.valid_state_file_id(text) else None


def replacement_path(cwd: str) -> Path:
    """Where ``mcp serve`` records which committed id it replaced in *cwd*, and
    with what: outside the tree, so a clone never carries it."""
    import hashlib

    from . import paths

    key = hashlib.sha256(os.path.realpath(cwd).encode("utf-8", "surrogateescape")).hexdigest()[:40]
    return paths.state_dir() / "sessions" / key


def _replacement(cwd: str, committed: str) -> str | None:
    """The id that replaced *committed* in *cwd*, if serve recorded one."""
    data = fsutil.read_regular_bytes(replacement_path(cwd), 512)
    parts = data.decode("utf-8", "replace").split() if data else []
    si = _si()
    if len(parts) == 2 and parts[0] == committed and si.valid_state_file_id(parts[1]):
        return si.short_id(parts[1])
    return None


def _is_ours(cwd: str, sid: str) -> bool:
    """*sid* is the id serve gave this directory (it was then committed here
    too): it is this directory's session, not a clone's inherited one."""
    data = fsutil.read_regular_bytes(replacement_path(cwd), 512)
    parts = data.decode("utf-8", "replace").split() if data else []
    return len(parts) == 2 and _si().short_id(parts[1]) == sid


def _record_replacement(cwd: str, committed: str, ours: str) -> None:
    rec = replacement_path(cwd)
    fsutil.ensure_private_dir(rec.parent)
    fsutil.atomic_write_text(rec, f"{committed} {ours}\n", own=True, mode=0o600)


def git_exclude(directory: str, lines: tuple = ("neptune-memory/", "neptune-memory-state/")) -> str | None:
    """Keep the per-directory state out of `git status` (local exclude, never
    committed). Returns a note when the exclude was skipped, else None; a
    directory outside any git work tree (or no git) is not an error.

    The tree may be an extracted tarball carrying its own ``.git``: git runs hardened (``checkout.GIT_HARDENING``: no fsmonitor, no
    hooks), and the exclude file is appended to only when it really lives in
    the repository's git dir — a symlinked ``info/exclude`` (or ``info``)
    pointing elsewhere is skipped, and the final open refuses a symlink
    (``O_NOFOLLOW``). Both opens are ``O_NONBLOCK`` and anything but a
    regular file (a planted FIFO, a directory) is refused with a note, so the
    exclude step can never hang a launcher spawn.
    """
    from .checkout import git_argv, git_env

    try:
        top = _run(git_argv(directory, "rev-parse", "--git-path", "info/exclude",
                                      "--git-common-dir"),
                             capture_output=True, text=True, timeout=5, check=False, env=git_env())
    except (OSError, subprocess.SubprocessError):
        return None
    out = top.stdout.strip().splitlines() if top.returncode == 0 else []
    if len(out) != 2 or not all(s.strip() for s in out):
        return None
    exclude, common = (s.strip() for s in out)
    if not os.path.isabs(exclude):
        exclude = os.path.join(directory, exclude)
    if not os.path.isabs(common):
        common = os.path.join(directory, common)
    real_common = os.path.realpath(common)

    def _inside(p: str) -> bool:
        real = os.path.realpath(p)
        return real == real_common or os.path.commonpath([real, real_common]) == real_common

    if not (_inside(exclude) and _inside(os.path.dirname(exclude))):
        return (f"{exclude} resolves outside the git dir ({os.path.realpath(exclude)}) — "
                "not adding the neptune-memory excludes")
    def _regular(fd: int) -> None:
        # A FIFO, device or directory planted at info/exclude is never read
        # from or appended to (the opens are O_NONBLOCK, so they cannot hang).
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError(0, "not a regular file")

    try:
        existing = []
        if os.path.lexists(exclude):
            fd = os.open(exclude, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            _regular(fd)
            with os.fdopen(fd, encoding="utf-8") as fh:
                existing = fh.read().splitlines()
        missing = [ln for ln in lines if ln not in existing]
        if missing:
            os.makedirs(os.path.dirname(exclude), exist_ok=True)
            fd = os.open(exclude, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
                         | os.O_CLOEXEC, 0o644)
            _regular(fd)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(("\n" if existing and existing[-1] else "") + "\n".join(missing) + "\n")
    except (OSError, UnicodeDecodeError) as exc:
        return f"cannot update {exclude}: {getattr(exc, 'strerror', None) or exc}"
    return None


def fleet_label(cwd: str):
    """The fleet label for *cwd*, None, or ``_UNREADABLE`` (see _fleet_entry)."""
    return _fleet_entry(cwd)[0]


def _repair_own_dir(cwd: str) -> None:
    """A state dir of ours left group/other-writable (an older release under
    umask 002) is ignored by every reader; tighten it, as bin/setup does.
    Opened without following a link and changed through the descriptor, so a
    swap between the check and the chmod cannot redirect it."""
    d = os.path.join(cwd, _si().STATE_DIR_NAME)
    try:
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if st.st_uid == os.getuid() and st.st_mode & 0o022:
            os.fchmod(fd, 0o700)
    except OSError:
        pass
    finally:
        os.close(fd)


def _committed_action(cwd: str, sid: str | None, replace_committed: bool) -> tuple:
    """What to do with the session file *sid* found in *cwd* (no fleet entry):
    ``("keep", sid)``, ``("restore", ours)`` or ``("replace", None)``; with no
    *sid*, ``("absent", None)``.

    The one copy of this decision: ``ensure`` asks it before the
    lock, only to skip the lock when the answer is "keep", and again under the
    lock, where its answer is the one acted on.

    A file is kept unless it holds the id git has committed here and that id
    is not the one serve gave this directory. Such a shared copy is restored
    to the recorded replacement if there is one; else serve
    (*replace_committed*) replaces it, while a hook keeps it — a hook must
    never fork the session its running server already cached."""
    if not sid:
        return "absent", None
    committed = _committed_id(cwd)
    if (committed != sid and committed != COMMITTED_ANY) or _is_ours(cwd, sid):
        return "keep", sid
    ours = _replacement(cwd, sid)
    if ours:
        return "restore", ours
    return ("replace", None) if replace_committed else ("keep", sid)


def ensure(cwd: str, *, replace_committed: bool = False) -> tuple:
    """Make sure *cwd* has a session file. ``(short id, how)``; *how* is
    ``kept``, ``fleet``, ``minted``, ``replaced`` or ``restored``. Raises
    :class:`SessionError`.

    A file holding the id git has committed here is shared with every clone.
    With *replace_committed* (``mcp serve``, which starts a session) it gets
    a fresh id, recorded outside the tree; a later spawn that finds the
    committed copy back (``git commit -a``, ``checkout --``, ``stash``)
    restores the recorded id instead of minting again, and a hook (which
    must never fork the session its server already cached) only restores,
    never mints.

    The order is bin/setup's ``_ensure_session``: a fleet entry is the
    authority and the file is rewritten from it when it differs; else a valid
    file is kept; else an unreadable workspace.json refuses; else mint."""
    si = _si()
    label, fleet_sid = _fleet_entry(cwd)
    sid = si.read_session_id(cwd)
    if sid and (label is None or label is _UNREADABLE) and \
            _committed_action(cwd, sid, replace_committed)[0] == "keep":
        return sid, "kept"
    if sid and label and label is not _UNREADABLE and fleet_sid and si.short_id(fleet_sid) == sid:
        return sid, "kept"
    if not os.path.isdir(cwd):
        raise SessionError(f"{cwd} is not a directory")
    _repair_own_dir(cwd)
    target = Path(cwd) / si.STATE_DIR_NAME / "session-id"
    try:
        with fsutil.locked(target):
            label, fleet_sid = _fleet_entry(cwd)  # re-read under the lock
            if label and label is not _UNREADABLE:
                rc, err = _write_from_fleet(cwd, label)
                sid = si.read_session_id(cwd)
                if rc != 0 or not sid:
                    raise SessionError(f"session file not written from workspace.json entry {label!r}: "
                                       f"{err or f'nm-run-state exited {rc}'}")
                _exclude_quietly(cwd)
                return sid, "fleet"
            sid = si.read_session_id(cwd)  # another spawn may have written it meanwhile
            action, ours = _committed_action(cwd, sid, replace_committed)  # authoritative
            if action == "keep":
                return sid, "kept"
            if action == "restore":  # the committed copy came back: our id, not a new one
                si.write_session_file(cwd, si.to_iri(ours))
                how = "restored"
            elif action == "replace":
                new = si.to_iri(si.mint_session_id())
                try:
                    _record_replacement(cwd, sid, si.short_id(new))
                except OSError as exc:  # still replace; only a later restore is lost
                    from .launch import _log

                    _log(f"session file in {cwd}: replacement not recorded: {exc}")
                si.write_session_file(cwd, new)
                how = "replaced"
            else:
                if label is _UNREADABLE:
                    raise SessionError(f"{workspace_path()} exists but cannot be read, so whether {cwd} is a "
                                       "tmux fleet directory is unknown — not minting a session (fix "
                                       "workspace.json)")
                si.write_session_file(cwd, si.to_iri(si.mint_session_id()))
                how = "minted"
            _exclude_quietly(cwd)
    except (OSError, ValueError) as exc:
        raise SessionError(f"cannot write {target}: {exc}") from exc
    sid = si.read_session_id(cwd)
    if not sid:
        raise SessionError(f"{target} was written but does not read back (an unsafe directory?)")
    return sid, how


def _exclude_quietly(cwd: str) -> None:
    """git_exclude for a file the launcher just wrote; a skipped exclude is
    logged, never printed (a hook never writes stderr)."""
    note = git_exclude(cwd, lines=("neptune-memory-state/",))
    if note:
        from .launch import _log

        _log(f"session file in {cwd}: {note}")


def _write_from_fleet(cwd: str, label: str) -> tuple:
    """``nm-run-state session-id --dir CWD --label LABEL``, in-process, through
    the same loaded writer ``write_session_file`` uses. ``(rc, stderr)``."""
    import contextlib
    import io

    si = _si()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            rc = si._writer().main(["session-id", "--dir", str(cwd), "--label", label,  # noqa: SLF001
                                    "--workspace", str(workspace_path())])
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 2
    return int(rc or 0), err.getvalue().strip()


__all__ = ["SessionError", "ensure", "fleet_label", "git_exclude", "replacement_path", "workspace_path"]
