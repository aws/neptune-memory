# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Portable process ancestry: ``(ppid, comm)`` for a pid.

Linux answers from ``/proc/<pid>/stat``; macOS and the BSDs have no procfs, so
the fallback is ``ps -o ppid=,comm= -p <pid>`` — POSIX ``ps`` options, the
same on BSD ps as on procps. Callers that walk parents to classify a session
(``tmux_pane.owned_pane``, ``tmux_pane.resolve_pane``) previously broke out of the walk
on the first ``FileNotFoundError`` and silently failed open on macOS.
"""
from __future__ import annotations

import os
import subprocess

_PROC = "/proc"


def parent_and_comm(pid: int, proc_root: str = _PROC, ps_run=None) -> tuple[int, str]:
    """``(ppid, comm)`` for *pid*, or ``(0, "")`` when it cannot be determined.

    ``proc_root`` and ``ps_run`` are injectable for tests: the /proc parse is
    exercised against a fake layout, the ps parse against canned output.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return 0, ""
    if os.path.isdir(proc_root):
        try:
            with open(os.path.join(proc_root, str(pid), "stat")) as fh:
                raw = fh.read()
            # comm is in parens and may contain spaces; ppid is the 2nd field after ')'
            after = raw[raw.rfind(")") + 2:].split()
            comm = raw[raw.find("(") + 1:raw.rfind(")")]
            return int(after[1]), comm
        except (OSError, ValueError, IndexError):
            return 0, ""
    run = ps_run or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=5))
    try:
        # -ww disables ps column-width truncation (see daemon.py): comm is
        # usually short so the risk is lower here, but a long executable path
        # in comm could be truncated before os.path.basename runs — keep both
        # ps call sites consistent.
        r = run(["ps", "-ww", "-o", "ppid=,comm=", "-p", str(pid)])
    except (OSError, subprocess.SubprocessError):
        return 0, ""
    if getattr(r, "returncode", 1) != 0:
        return 0, ""
    parts = (r.stdout or "").strip().split(None, 1)
    if len(parts) < 2:
        return 0, ""
    try:
        ppid = int(parts[0])
    except ValueError:
        return 0, ""
    # BSD ps prints the executable's full path in comm; callers compare the basename.
    return ppid, os.path.basename(parts[1].strip())


def argv(pid: int, proc_root: str = _PROC, ps_run=None) -> list[str]:
    """The argument vector of *pid*, or [] if unknown."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return []
    if os.path.isdir(proc_root):
        try:
            with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as fh:
                raw = fh.read()
            return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
        except OSError:
            return []
    run = ps_run or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=5))
    try:
        r = run(["ps", "-ww", "-o", "args=", "-p", str(pid)])
    except (OSError, subprocess.SubprocessError):
        return []
    if getattr(r, "returncode", 1) != 0:
        return []
    return (r.stdout or "").split()


def subcommand(pid: int, prog: str, proc_root: str = _PROC, ps_run=None) -> str:
    """The argument right after *prog* in *pid*'s argv, or "".

    ``kiro-cli-chat chat …`` and ``kiro-cli-chat acp …`` share a comm; the
    subcommand tells an agent session from its backend. Matching on the
    basename of an argv element (not argv[1]) also covers a script wrapper,
    whose argv is ``<interpreter> <path>/kiro-cli-chat chat …``.
    """
    args = argv(pid, proc_root=proc_root, ps_run=ps_run)
    for i, a in enumerate(args[:3]):
        if os.path.basename(a) == prog:
            return args[i + 1] if i + 1 < len(args) else ""
    return ""
