# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Detect sessions whose capture is owned by a host integration."""

import os
import subprocess
import sys

#: Exported by the NeptuneMemory KiroCrew app into the gateway's own
#: environment (backend/hooks.py on_startup), next to NM_KIROCREW_DATA_DIR.
GATEWAY_PID_ENV = "NM_KIROCREW_GATEWAY_PID"

#: Shells kiro-cli (or a user's hook config) may wrap a hook in. They are
#: skipped while walking up from the hook to the kiro-cli that ran it. Python
#: is deliberately absent: a Python parent is a subprocess runner (Strands'
#: CaptureBridge), not kiro-cli, and must not be walked through.
_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash", "fish", "env", "timeout"})

_MAX_DEPTH = 16


def _base(comm: str) -> str:
    return os.path.basename(comm.strip()).lstrip("-")  # login shells show as "-bash"


def _proc_table() -> dict:
    """Linux: read ``/proc`` directly (slim images may not ship ``ps``)."""
    table = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return table
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as f:
                stat = f.read()
            # comm is parenthesised and may contain spaces or ')'.
            ppid = int(stat[stat.rindex(")") + 2:].split()[1])
            with open(f"/proc/{name}/cmdline", "rb") as f:
                argv0 = f.read().split(b"\0", 1)[0].decode("utf-8", "replace")
        except (OSError, ValueError, IndexError):
            continue
        # /proc/<pid>/comm is cut at 15 chars ("kiro-cli-chat" fits, but use
        # argv[0] like ps does on macOS; fall back to the stat comm).
        comm = argv0 or stat[stat.index("(") + 1:stat.rindex(")")]
        table[int(name)] = (ppid, _base(comm))
    return table


def _process_table() -> dict:
    """``{pid: (ppid, basename(comm))}`` for every process, or {} on failure."""
    if os.path.isdir("/proc/self"):
        table = _proc_table()
        if table:
            return table
    table = {}
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "comm="],
                             capture_output=True, text=True, timeout=3).stdout
    except Exception:  # noqa: BLE001 — no ps: undecidable, treated as not hooked
        return table
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), _base(parts[2]))
    return table


def hooked_by_gateway(gateway_pid: int, start_pid: int, table: dict) -> bool:
    """Is the kiro-cli that ran this hook one the KiroCrew gateway spawned?

    Walks up from ``start_pid`` (the hook's parent): skip wrapper shells, the
    first other ancestor must be kiro-cli (``kiro-cli`` / ``kiro-cli-chat``),
    skip the rest of that kiro-cli chain, and the next ancestor must be the
    gateway itself. A kiro-cli started from a KiroCrew agent's shell (or a
    terminal opened from one) inherits the gateway's environment but fails
    this test: its parent is a shell, not the gateway. So does a plain
    subprocess runner (Strands' CaptureBridge): its nearest non-shell ancestor
    is not kiro-cli.
    """
    pid, depth = start_pid, 0
    while depth < _MAX_DEPTH and pid in table and table[pid][1] in _WRAPPERS:
        pid, depth = table[pid][0], depth + 1
    if pid not in table or not table[pid][1].startswith("kiro-cli"):
        return False
    while depth < _MAX_DEPTH and pid in table and table[pid][1].startswith("kiro-cli"):
        pid, depth = table[pid][0], depth + 1
    return pid == gateway_pid


_LOGGED = False


def _log_stand_down(reason: str) -> None:
    global _LOGGED
    if _LOGGED:
        return
    _LOGGED = True
    print(f"[NeptuneMemory] kiro-cli hooks standing down: {reason} "
          f"(NEPTUNE_MEMORY_HOST_CAPTURE=0 to override)", file=sys.stderr)


def host_managed_capture(start_pid: int | None = None, table: dict | None = None) -> bool:
    """True when the KiroCrew app owns capture for THIS kiro-cli session.

    In a kiro-cli the gateway spawned, the app captures episodes, tool calls
    and context itself (through ``neptune-memory-capture`` /
    ``neptune-memory-context``), so the kiro-cli hooks must stand down:
    running both wrote every turn twice, once scoped by the app, once unscoped
    by ``hooks/stop``.

    The environment alone is not enough: every process under the gateway
    inherits ``NM_KIROCREW_DATA_DIR``, including a kiro-cli launched from an
    agent's shell, which KiroCrew does not hook. Standing down there would
    capture nothing and skip steering/constraint injection. So this also
    requires the hook's kiro-cli to be a direct child of the gateway
    (:func:`hooked_by_gateway`). When the gateway pid is not exported (an app
    older than this check) or the process table can't be read, the answer is
    False: the hooks run, at worst capturing a turn twice, never silently
    skipping one.

    ``NEPTUNE_MEMORY_HOST_CAPTURE=0`` forces the kiro-cli hooks back on.
    """
    if os.environ.get("NEPTUNE_MEMORY_HOST_CAPTURE", "") in ("0", "false", "no", "off"):
        return False
    d = os.environ.get("NM_KIROCREW_DATA_DIR", "")
    if not (d and os.path.isdir(d)):
        return False
    try:
        gateway_pid = int(os.environ.get(GATEWAY_PID_ENV, ""))
    except ValueError:
        return False
    if table is None:
        table = _process_table()
    if hooked_by_gateway(gateway_pid, start_pid or os.getppid(), table):
        _log_stand_down(f"KiroCrew gateway {gateway_pid} owns capture")
        return True
    return False
