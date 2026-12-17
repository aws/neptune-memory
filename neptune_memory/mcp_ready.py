# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP readiness marker.

kiro-cli V3 shows its prompt before its MCP servers connect, so a named
dispatch must not send the prompt until kiro has this server's tools. kiro
fills its tool catalog from the answer to ``tools/list``, which it sends
after ``notifications/initialized``; so this server writes its marker when it
answers its FIRST ``tools/list`` (the answer is computed, then the marker is
written, then the answer is sent):

    <cwd>/neptune-memory-state/mcp-ready.<server pid>

holding this boot's id (``/proc/sys/kernel/random/boot_id``), this server's
pid and start time, and its parent's pid and start time (``/proc/<pid>/stat``
field 22, clock ticks since boot). Start times reset at every boot, so pid +
start time names one process only within one boot; the boot id rules out a
marker left from an earlier boot whose pid and start time recur. The dispatcher (``bin/tmux/kiro-mcp-ready``) accepts a marker only
while its server is alive (same pid and start time, still a child of the
named parent) and its parent is a process in the staging pane's tree, so a
marker from an earlier launch, or from a server that has since exited, never
counts. One file per server pid: a kiro restarting its server briefly has
two. Markers are never cleaned up here; stale ones are ignored (the
dispatcher may delete them). Linux only: without /proc no marker is written,
and V3 parked dispatch times out (exit 5) rather than guessing.

What the marker guarantees: this server has computed its tools/list answer
and is about to send it. It does not prove kiro has received or processed
that answer; the gap is one local pipe write.

Rollout: a run dir whose neptune-memory/ predates this change writes no
marker, or one without boot_id, which never counts. V3 parked dispatch to
such a run dir exits 5 until bin/setup redeploys it.

The file is written to a temp name and renamed, through a descriptor of the
state directory opened with O_NOFOLLOW, so a symlinked state directory is
never followed. Mode 0600. Every failure is swallowed: readiness bookkeeping
must never break the MCP server.
"""
from __future__ import annotations

import os
import sys

STATE_DIRNAME = "neptune-memory-state"
PREFIX = "mcp-ready."
_PROC = "/proc"


def start_time(pid: int, proc_root: str = _PROC) -> "int | None":
    """Start time of *pid* (``/proc/<pid>/stat`` field 22), or None."""
    try:
        with open(os.path.join(proc_root, str(int(pid)), "stat")) as fh:
            raw = fh.read()
        # comm (field 2) is in parens and may hold spaces: split after the last ')'.
        return int(raw[raw.rfind(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def boot_id(proc_root: str = _PROC) -> "str | None":
    """This boot's id (``/proc/sys/kernel/random/boot_id``), or None.

    Start times count clock ticks since boot, so pid + start time names one
    process only within one boot; the boot id ties a marker to its boot.
    """
    try:
        with open(os.path.join(proc_root, "sys", "kernel", "random", "boot_id")) as fh:
            v = fh.read().strip()
    except OSError:
        return None
    return v if v and all(c in "0123456789abcdef-" for c in v) else None


def marker_text(server_pid: int, server_start: int, parent_pid: int,
                parent_start: int, boot: str) -> str:
    return (f"boot_id={boot}\n"
            f"server_pid={int(server_pid)}\n"
            f"server_start={int(server_start)}\n"
            f"parent_pid={int(parent_pid)}\n"
            f"parent_start={int(parent_start)}\n")


def write_marker(run_dir: str, server_pid: "int | None" = None,
                 parent_pid: "int | None" = None,
                 proc_root: str = _PROC) -> "str | None":
    """Write this server's marker; return its path, or None if not written."""
    server_pid = os.getpid() if server_pid is None else int(server_pid)
    parent_pid = os.getppid() if parent_pid is None else int(parent_pid)
    pstart = start_time(parent_pid, proc_root)
    sstart = start_time(server_pid, proc_root)
    boot = boot_id(proc_root)
    if pstart is None or sstart is None or boot is None or parent_pid <= 1:
        return None
    sdir = os.path.join(run_dir, STATE_DIRNAME)
    try:
        os.mkdir(sdir, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(sdir, flags)
    except OSError:
        return None
    name = f"{PREFIX}{server_pid}"
    tmp = f".{name}.tmp"
    try:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600, dir_fd=dfd)
        try:
            os.write(fd, marker_text(server_pid, sstart, parent_pid, pstart, boot).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        return os.path.join(sdir, name)
    except OSError:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        return None
    finally:
        os.close(dfd)


def install(mcp, run_dir: "str | None" = None) -> None:
    """Write the marker once, when the server answers its first tools/list."""
    from mcp import types

    lowlevel = mcp._mcp_server
    state = {"done": False}

    def _mark() -> None:
        if state["done"]:
            return
        try:
            # Done only once a marker is written, so a transient failure is
            # retried on the next tools/list.
            state["done"] = write_marker(run_dir or os.getcwd()) is not None
        except Exception as e:  # never break the server
            print(f"[NeptuneMemory] readiness marker not written: {type(e).__name__}",
                  file=sys.stderr)

    prev_list = lowlevel.request_handlers.get(types.ListToolsRequest)
    if prev_list is None:
        return

    async def _on_list_tools(req):
        result = await prev_list(req)   # the answer exists before the marker
        _mark()
        return result

    lowlevel.request_handlers[types.ListToolsRequest] = _on_list_tools
