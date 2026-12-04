# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Trust for launcher-owned run-directory state the MCP server reads.

``{run_dir}/neptune-memory-state/`` holds files a launcher writes for the
agent: ``scope-id`` (``bin/tmux/nm-run-state scope-id``, the control center's
``registry.bind``) and ``agent-iri`` (``nm-run-state agent-iri``). Both
writers create them 0600 in a 0700 directory. A repository can also COMMIT
such a file: git gives every clone a copy owned by the person who cloned it,
mode 0644, so the owner and not-writable-by-others checks the readers make
pass. A committed ``scope-id`` would route unscoped writes into any scope it
names, and a committed ``agent-iri`` would let RoomPost speak as another
agent.

"Tracked" covers the whole ``neptune-memory-state`` directory in any letter
case: a git submodule there (the superproject's index holds only the gitlink,
so a file pathspec matches nothing), a ``Neptune-Memory-State/Scope-Id`` that
a case-insensitive filesystem (macOS APFS) opens as ``scope-id``, and a
directory carrying its own ``.git`` all count as committed.

Not closed: a file that arrives without git (an archive, ``docker COPY``,
rsync) is ours and untracked, so it is trusted. Requiring mode 0600 would
close only part of that: a GitHub "Download ZIP" or ``git archive`` tarball
can carry only modes 0644/0755 (git stores no 0600), but a hand-made
archive keeps the 0600 it was built with (tar and unzip restore it), and
``docker COPY``/rsync copy whatever mode the source has. It would also break
the hand-written 0644 ``scope-id`` docs/DEPLOYMENT_TARGETS.md describes, so
the rule stays "ours, no group or other write bit" and the archive case is
a stated gap. The control center's
launcher trusts only a scope-id its registry recorded for the directory.

:func:`trusted_state_file` refuses a file git tracks in the repository
around *run_dir* (that is what closes the clone case), and a file or
directory that is not ours or that group or others can write. A file others
can only read is trusted: it is the shape a hand-written ``scope-id`` gets
under the default umask, as docs/DEPLOYMENT_TARGETS.md describes, and the
hooks (``run_scope.resolve_scope_id``) apply the same rule, so the server and
the hooks agree on the scope. ``session-id`` has its own, stronger
handling in ``control/session.py`` (a committed one is replaced at launch).

:data:`LAUNCHER_DECIDED_ENV` is set by the control center's ``mcp serve``:
it resolved the scope through the registry's trust-on-first-use rule and
passed it as ``NEPTUNE_MEMORY_SCOPE_ID`` (or left it out for an unbound or
untrusted directory), so the server must not read the file again.

Standard library only; never raises.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time

STATE_DIRNAME = "neptune-memory-state"

#: Set (to "1") by ``neptune-memory mcp serve`` for the server it execs.
LAUNCHER_DECIDED_ENV = "NEPTUNE_MEMORY_SCOPE_DECIDED"

# (realpath, name) -> (signature, tracked): a git call per tool call is avoided
# while neither the file nor the repository's index changed (`git add` or
# `git rm --cached` of an unchanged file changes only the index).
_TRACKED_CACHE: dict = {}

# How long a git that could not answer is not asked again for the same file
# and index: each try can take the full 5 s timeout, and the hooks ask on
# every turn. The answer meanwhile is "tracked" (fail closed).
UNKNOWN_TTL_S = 300.0

# The control center's git hardening (control/checkout.py GIT_HARDENING,
# GIT_LOCATION_ENV), repeated here so this module imports nothing. Only the
# part an `ls-files` needs: it runs no filter, credential or diff program.
_GIT_HARDENING = ("-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
                  "-c", "protocol.file.allow=never")
_GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                     "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
                     # Pathspec switches: GIT_LITERAL_PATHSPECS=1 would turn the
                     # ":(icase)" pathspec below into a literal name that matches
                     # nothing.
                     "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
                     "GIT_ICASE_PATHSPECS")

#: Both spellings of the state directory as git pathspecs: the plain one
#: matches the directory, everything under it and a gitlink at it; the icase
#: one adds every letter-case variant.
STATE_PATHSPECS = (STATE_DIRNAME, f":(icase){STATE_DIRNAME}")


def _dot_git(path: str) -> str:
    """The nearest ``.git`` at or above *path*, or ""."""
    d = os.path.realpath(path)
    while True:
        p = os.path.join(d, ".git")
        if os.path.lexists(p):
            return p
        parent = os.path.dirname(d)
        if parent == d:
            return ""
        d = parent


def _index_sig(dot_git: str) -> tuple:
    """Signature of the repository's index: ``.git/index``, or for a worktree
    (``.git`` is a ``gitdir: <dir>`` file) ``<dir>/index``. () when unknown."""
    git_dir = dot_git
    if os.path.isfile(dot_git):
        try:
            with open(dot_git, encoding="utf-8", errors="replace") as f:
                line = f.read(4096).strip()
        except OSError:
            return ()
        if not line.startswith("gitdir:"):
            return ()
        git_dir = line[len("gitdir:"):].strip()
        if not os.path.isabs(git_dir):
            git_dir = os.path.join(os.path.dirname(dot_git), git_dir)
    try:
        st = os.stat(os.path.join(git_dir, "index"))
    except OSError:
        return ()
    return (st.st_ino, st.st_mtime_ns, st.st_size)


#: What :func:`git_exe` returns when no absolute PATH entry has a git: a
#: path that cannot exist, so the call fails as a missing git does and never
#: falls back to a PATH search.
NO_GIT = "/nonexistent/git"


def git_exe() -> str:
    """The git to run: the first ``git`` on PATH's ABSOLUTE entries, as an
    absolute path. Hooks and the server run with the repository as their
    cwd, and an empty, ``.`` or relative PATH entry would make a bare
    ``git`` resolve to ``./git``, a program the repository chose, which can
    answer "not tracked" for a committed state file. :data:`NO_GIT` when
    there is none."""
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    found = shutil.which("git", path=os.pathsep.join(e for e in entries if os.path.isabs(e)))
    return os.path.abspath(found) if found else NO_GIT


def _git_tracks(run_dir: str) -> bool | None:
    """Whether git tracks anything at or under ``neptune-memory-state`` (any
    letter case, a submodule's gitlink included) in *run_dir*: True, False,
    or None when git could not answer (missing, refused the directory, timed
    out, failed)."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        r = subprocess.run([git_exe(), "-C", run_dir, *_GIT_HARDENING, "ls-files", "-z", "--stage", "--",
                            *STATE_PATHSPECS],
                           capture_output=True, timeout=5, check=False, env=env,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return bool(r.stdout.strip(b"\0"))


def own_repository(run_dir: str) -> bool:
    """``neptune-memory-state`` carries its own ``.git`` (a checked-out
    submodule or a nested repository): its files are some repository's
    content, never a launcher's."""
    return os.path.lexists(os.path.join(run_dir, STATE_DIRNAME, ".git"))


def committed(run_dir: str, name: str) -> bool:
    """Whether ``neptune-memory-state/<name>`` under *run_dir* is tracked by
    git: anything at or under the state directory in the index, in any letter
    case, or a ``.git`` inside it (see the module docstring). Inside a
    repository (a ``.git`` at or above *run_dir*) a git that
    cannot answer counts as tracked, so the file is not trusted: a slow index
    or a ``safe.directory`` refusal must not let a committed file through;
    that answer is kept for :data:`UNKNOWN_TTL_S` while the file and the index
    are unchanged, so a slow or broken git costs one try per interval, not one
    per turn. With no ``.git`` it is False."""
    path = os.path.join(run_dir, STATE_DIRNAME, name)
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if own_repository(run_dir):
        return True
    dot_git = _dot_git(run_dir)
    if not dot_git:
        return False
    key = (os.path.realpath(run_dir), name)
    sig = (st.st_ino, st.st_mtime_ns, st.st_size, _index_sig(dot_git))
    now = time.monotonic()
    hit = _TRACKED_CACHE.get(key)
    if hit is not None and hit[0] == sig and (hit[2] is None or now < hit[2]):
        return hit[1]
    tracked = _git_tracks(run_dir)
    if tracked is None:
        _TRACKED_CACHE[key] = (sig, True, now + UNKNOWN_TTL_S)   # unknown: tracked, asked again later
        return True
    _TRACKED_CACHE[key] = (sig, tracked, None)
    return tracked


def private_file(run_dir: str, name: str) -> bool:
    """A regular file of ours with no group or other write bit, in a state
    directory of ours with no group or other write bit (the hooks' rule)."""
    d = os.path.join(run_dir, STATE_DIRNAME)
    try:
        dst = os.lstat(d)
        fst = os.lstat(os.path.join(d, name))
    except OSError:
        return False
    uid = os.getuid()
    return (stat.S_ISDIR(dst.st_mode) and dst.st_uid == uid and not dst.st_mode & 0o022
            and stat.S_ISREG(fst.st_mode) and fst.st_uid == uid and not fst.st_mode & 0o022)


def trusted_state_file(run_dir, name: str) -> bool:
    """Whether a launcher (or the user, by hand) could have written
    ``neptune-memory-state/<name>`` under *run_dir*: ours, not writable by
    others, and not tracked by git."""
    if not isinstance(run_dir, str) or not run_dir:
        return False
    try:
        return private_file(run_dir, name) and not committed(run_dir, name)
    except Exception:  # noqa: BLE001 — never raises; unknown is untrusted
        return False
