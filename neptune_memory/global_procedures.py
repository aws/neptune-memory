# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Globally deployed procedure files (MCA critic procedures, and later others).

bin/setup copies every ``*.md`` under ``resources/procedures/<group>/`` for each
group in GLOBAL_PROCEDURE_GROUPS to ``~/.neptune-memory/procedures/<group>/``.
Each file is installed atomically on its own: written to a temporary file in
the destination directory, fsynced, then renamed over the old file (rename is
atomic on POSIX), and the directory is fsynced. A reader therefore sees either
the complete old file or the complete new file, never a partial one. There is
no lock and no graph write.

Whichever checkout ran setup last wins: a downgrade is accepted, whether
deliberate or a side effect of fleet churn.

Readers (the stop hook) use ``procedure_path``/``read_procedure``. A missing or
unreadable file is an error the caller must report, never a silent skip.
"""

import errno
import os
import stat
import tempfile

# Groups of procedure files installed globally, one subdirectory each.
GLOBAL_PROCEDURE_GROUPS = ("mca",)
# Source directory, relative to the project/deploy root.
PROCEDURES_SRC_DIR = os.path.join("resources", "procedures")
# MCA critic procedures the stop hook submits, in order.
MCA_PROCEDURE_FILES = ("MCACriticProc.md",)
MCA_GROUP = "mca"
# Mode for installed files and directories (owner only).
_FILE_MODE = 0o600
_DIR_MODE = 0o700


def global_procedures_dir():
    """``$HOME/.neptune-memory/procedures`` (not probed for existence)."""
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".neptune-memory", "procedures")


def procedure_path(group, name, root=None):
    return os.path.join(root or global_procedures_dir(), group, name)


def procedure_id(name):
    """Stable id for a procedure file: its name without the extension."""
    return os.path.splitext(os.path.basename(name))[0]


def read_procedure(group, name, root=None):
    """Return the procedure text.

    Raises OSError if it is missing or unreadable, if any ancestor is a
    symlink owned by another user, or if the file is a symlink, not a regular
    file, or not owned by us (CN-034): its content becomes a critic's
    instructions, so a planted file must never be read.
    """
    from neptune_memory.mca import _validate_path_no_symlink_parents, safe_read
    path = procedure_path(group, name, root)
    _validate_path_no_symlink_parents(path)
    text = safe_read(path)
    if text is None:
        raise OSError(errno.EPERM, f"not a regular file owned by us: {path}")
    return text


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _current_bytes(dst):
    """dst's bytes if it is a regular file we own (read O_NOFOLLOW), else
    None. A symlink, foreign file or other type is replaced by the rename."""
    try:
        fd = os.open(dst, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        if stat.S_IMODE(st.st_mode) != _FILE_MODE:
            os.fchmod(fd, _FILE_MODE)
        chunks = []
        while True:
            b = os.read(fd, 1 << 16)
            if not b:
                return b"".join(chunks)
            chunks.append(b)
    finally:
        os.close(fd)


def install_file(src, dst):
    """Atomically install src at dst. Returns "current" or "installed".

    "installed (directory fsync failed: ...)" when the rename landed but the
    directory fsync did not: the file is in place, its durability across a
    crash is unconfirmed.

    Refuses (OSError) when an ancestor of dst is a symlink owned by another
    user. A "current" file still gets its mode tightened to _FILE_MODE.
    """
    from neptune_memory.mca import _validate_path_no_symlink_parents
    _validate_path_no_symlink_parents(dst)
    with open(src, "rb") as f:
        data = f.read()
    if _current_bytes(dst) == data:
        return "current"
    d = os.path.dirname(dst)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(dst) + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, _FILE_MODE)
        os.rename(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # The rename has landed: the new file is in place. A failed directory
    # fsync only leaves the rename's durability unconfirmed across a crash,
    # so report it with the result instead of as a failed install.
    try:
        _fsync_dir(d)
    except OSError as e:
        return f"installed (directory fsync failed: {e})"
    return "installed"


def install_global_procedures(project_dir, root=None):
    """Install every group's files. Returns [(relpath, action)] in order.

    action is "installed", "current", "installed (directory fsync failed:
    ...)", or "error: <reason>"; one file's error
    never stops the others.
    """
    root = root or global_procedures_dir()
    results = []
    for group in GLOBAL_PROCEDURE_GROUPS:
        src_dir = os.path.join(project_dir, PROCEDURES_SRC_DIR, group)
        dst_dir = os.path.join(root, group)
        try:
            names = sorted(n for n in os.listdir(src_dir) if n.endswith(".md"))
            # CN-034 before any mkdir/chmod: no foreign-symlink ancestor, and
            # neither root nor the group dir may itself be a symlink.
            from neptune_memory.mca import _validate_path_no_symlink_parents
            _validate_path_no_symlink_parents(os.path.join(dst_dir, "x"))
            for _d in (root, dst_dir):
                if os.path.islink(_d):
                    raise OSError(errno.ELOOP, f"symlinked directory: {_d}")
            os.makedirs(dst_dir, mode=_DIR_MODE, exist_ok=True)
            # mode is ignored for an existing dir (and umask-masked on
            # create): tighten it, it holds critic instructions.
            for _d in (root, dst_dir):
                if stat.S_IMODE(os.stat(_d).st_mode) != _DIR_MODE:
                    os.chmod(_d, _DIR_MODE)
        except OSError as e:
            results.append((group, f"error: {e}"))
            continue
        for name in names:
            rel = os.path.join(group, name)
            try:
                results.append((rel, install_file(os.path.join(src_dir, name),
                                                  os.path.join(dst_dir, name))))
            except OSError as e:
                results.append((rel, f"error: {e}"))
    return results
