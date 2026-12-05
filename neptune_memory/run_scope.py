# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-run-directory agent scope: {cwd}/neptune-memory-state/scope-id.

Scope is a mutable, optional property of an agent. It lives in the agent's
run directory, beside USI's session-id, so the deploy swap of
{cwd}/neptune-memory/ never touches it and it survives restarts.

File format: one line naming the scope as ``S-{8 or 12 hex}``,
``scope/S-...`` or a full scope IRI (``https://.../scope/S-...``). Readers
normalise every form to the path form ``scope/S-...`` (lowercase hex), so
an IRI's base is dropped and the local graph's base applies when the id is
resolved. Anything else -- missing, empty, malformed, or a symlinked or
non-regular directory or file, one not owned by the user or writable by
others, or one git tracks (a repository that commits a scope-id gives every
clone a copy owned by the cloner) --
means "no scope" here; the stop hook then falls back to the
session's scope edge in the graph.

Readers call :func:`read_scope_id` fresh on every turn; the value is never
cached or exported, so a scope change takes effect on the next turn.

The one writer is ``bin/tmux/nm-run-state scope-id``, run by every launch
path from the workspace.json entry's ``scope_id`` (the same writer and
safety rules as agent-iri). This module only reads. Stopgap ahead of USI
v10.2, which takes over the worker side.
"""

import os
import re
import stat

STATE_DIRNAME = "neptune-memory-state"
SCOPE_FILENAME = "scope-id"
_MAX_BYTES = 512

# S-{8|12 hex}, optionally as scope/S-... or under an http(s) base ending in
# '/'. The base is dropped, so a local container's http:// base is harmless.
_SCOPE_RE = re.compile(
    r"(?:(?:https?://[A-Za-z0-9.\-:]+(?:/[A-Za-z0-9._\-]+)*/)?scope/)?"
    r"(S-(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{12}))")


def scope_file_path(run_dir):
    """Path of the scope-id file for a run directory."""
    return os.path.join(run_dir, STATE_DIRNAME, SCOPE_FILENAME)


def parse_scope_id(text):
    """Return ``scope/S-...`` (lowercase hex) for a valid scope line, else None."""
    if not isinstance(text, str):
        return None
    m = _SCOPE_RE.fullmatch(text.strip())
    if not m:
        return None
    return "scope/S-" + m.group(1)[2:].lower()


def read_scope_id(run_dir):
    """Read the agent's scope from its run directory, or None.

    The state directory is opened O_DIRECTORY|O_NOFOLLOW and the file is
    opened relative to that descriptor (O_NOFOLLOW|O_NONBLOCK), so neither
    a symlinked directory nor a symlinked file is followed, and the
    directory cannot be swapped between the check and the open. Both must be
    owned by the current user and not group- or world-writable: another
    local user must not be able to steer this agent's scope. Whether git
    tracks the file is not asked here: :func:`resolve_scope_id` (the hooks)
    and the MCP server refuse a committed file, while the registry, whose
    binding record is the authority for a directory the user bound, reads
    the file as it is, so a git that cannot answer never turns a bound
    directory "changed". Never raises.
    """
    if not isinstance(run_dir, str) or not run_dir:
        return None
    uid = os.getuid()
    try:
        dfd = os.open(os.path.join(run_dir, STATE_DIRNAME),
                      os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        dst = os.fstat(dfd)
        if dst.st_uid != uid or dst.st_mode & 0o022:
            return None
        # O_NONBLOCK: a FIFO or device here must not stall the hook.
        fd = os.open(SCOPE_FILENAME,
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=dfd)
    except OSError:
        return None
    finally:
        os.close(dfd)
    try:
        fst = os.fstat(fd)
        if (not stat.S_ISREG(fst.st_mode) or fst.st_uid != uid
                or fst.st_mode & 0o022):
            return None
        data = os.read(fd, _MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > _MAX_BYTES:
        return None
    try:
        scope = parse_scope_id(data.decode("utf-8"))
    except UnicodeDecodeError:
        return None
    return scope


def resolve_scope_id(run_dir, environ=None):
    """The scope both hooks use for this turn, or None.

    1. NEPTUNE_MEMORY_SCOPE_ID -- a worker's run scope, set by worker-loop
       per task, or the scope the control center's launcher decided for a
       bound directory -- if it is a valid scope reference.
    2. This pane's AgentAssume scope (neptune_memory.agent_runs), when the
       pane has one. Only consulted for the real process environment: a
       caller passing ``environ`` skips this step.
    3. Otherwise the run directory's scope-id file, unless git tracks it
       (``state_trust.committed``, the rule the MCP server applies), so a
       hostile repository cannot steer the hooks' scope.

    Both hooks call this, so a prompt turn and its stop turn always agree.
    """
    env = os.environ if environ is None else environ
    scope = parse_scope_id(env.get("NEPTUNE_MEMORY_SCOPE_ID", ""))
    if scope:
        return scope
    if environ is None:
        scope = _pane_scope_id()
        if scope:
            return scope
    scope = read_scope_id(run_dir)
    if scope is None:
        return None
    try:
        from neptune_memory import state_trust

        if state_trust.committed(run_dir, SCOPE_FILENAME):
            return None
    except Exception:  # noqa: BLE001 — never raises; unknown is untrusted
        return None
    return scope


def _pane_scope_id():
    """The scope this pane was bound to by AgentAssume, or None. Never raises."""
    try:
        from neptune_memory import agent_runs
        return parse_scope_id(agent_runs.read_binding("scope") or "")
    except Exception:  # noqa: BLE001 - a hook must never fail on this
        return None
