# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Procedure files shipped with a deploy (MCA critic procedures, and later others).

Each procedure ships in the package under ``resources/procedures/<group>/``.
bin/setup copies ``resources/`` into every ``<dir>/neptune-memory`` deploy, so
every agent reads the procedure that came with its own code (reversing the
2.43.0 host-global ``~/.neptune-memory/procedures`` design).
Nothing writes ``~/.neptune-memory/procedures`` any more. A file left there by
an older setup is not touched: agents still on older code keep reading it.

A critic task does not name the deploy's file. A relaunch or rollback replaces
the deploy and could change or remove the file while a worker
reads it. ``pin_procedure`` copies the text the stop hook read into the agent's
state folder, which deploys never replace, under a name carrying its sha256.
The task names that copy and its sha256.

Readers use ``procedure_path``/``read_procedure``. A missing or unreadable file
is an error the caller must report, never a silent skip.
"""

import errno
import hashlib
import os
import re

# Source directory, relative to the project/deploy root.
PROCEDURES_SRC_DIR = os.path.join("resources", "procedures")
# This deploy's root: the directory holding neptune_memory/ and resources/.
_DEPLOY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# MCA critic procedures the stop hook submits, in order, and the critics
# each one serves (one task per procedure). A procedure is
# submitted only when mca.critics names at least one of its critics.
MCA_PROCEDURE_CRITICS = {
    "MCACriticProc.md": ("domain_expert", "formal_spec", "ibis_connections"),
}
MCA_PROCEDURE_FILES = tuple(MCA_PROCEDURE_CRITICS)
MCA_GROUP = "mca"
# Pinned copies, in the agent's state folder (pin_procedure).
PINNED_DIR_NAME = "mca-procedures"
_PIN_SHA_CHARS = 12


def deploy_procedures_dir():
    """``<this deploy>/resources/procedures`` (not probed for existence)."""
    return os.path.join(_DEPLOY_ROOT, PROCEDURES_SRC_DIR)


def procedure_path(group, name, root=None):
    return os.path.join(root or deploy_procedures_dir(), group, name)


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


def procedure_sha256(text):
    """sha256 hex of the procedure text as written to disk (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# Pins kept per procedure besides the current one (by count, never by time,
#): a worker of the previous version may still be reading its
# pin, e.g. after a TaskCancel that failed or a blocked task re-dispatched.
PIN_KEEP_PREVIOUS = 1


def pin_procedure(state_dir, name, text):
    """Pin ``text`` for one critic task. Returns ``(path, sha256)``.

    Writes ``<state_dir>/mca-procedures/<id>.<sha12>.md`` atomically (tmp +
    replace, owner-only; reused when it already holds this text). sha256 is
    of the pinned file's text as written (UTF-8), which is what the worker
    reads. Then removes this procedure's pins beyond the current one and the
    ``PIN_KEEP_PREVIOUS`` newest others, and its leftover temp files.
    Removing an old pin is best-effort: a failure there is only disk space.
    Raises OSError like safe_write.

    Works only when imported from a deploy or a checkout: the procedures sit
    beside the package (``resources/`` is not in a wheel).
    """
    from neptune_memory.mca import safe_delete, safe_read, safe_write
    sha = procedure_sha256(text)
    pid = procedure_id(name)
    pin_dir = os.path.join(state_dir, PINNED_DIR_NAME)
    base = f"{pid}.{sha[:_PIN_SHA_CHARS]}.md"
    path = os.path.join(pin_dir, base)
    try:
        current = safe_read(path)
    except OSError:
        current = None
    if current != text:
        safe_write(path, text)
    pin_re = re.compile(rf"^{re.escape(pid)}\.[0-9a-f]{{{_PIN_SHA_CHARS}}}\.md$")
    tmp_re = re.compile(rf"^{re.escape(pid)}\.[0-9a-f]{{{_PIN_SHA_CHARS}}}\.md\.\d+\.tmp$")
    try:
        others = []
        for entry in os.listdir(pin_dir):
            full = os.path.join(pin_dir, entry)
            if entry == base:
                continue
            if tmp_re.match(entry):
                try:
                    safe_delete(full)
                except OSError:
                    pass
            elif pin_re.match(entry):
                try:
                    others.append((os.lstat(full).st_mtime, full))
                except OSError:
                    pass
        others.sort(reverse=True)
        for _, old in others[PIN_KEEP_PREVIOUS:]:
            try:
                safe_delete(old)
            except OSError:
                pass
    except OSError:
        pass
    return path, sha
