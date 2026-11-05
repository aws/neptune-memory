# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""neptune_memory.procinfo — parent/comm without procfs (macOS)."""
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from neptune_memory.procinfo import parent_and_comm  # noqa: E402
from neptune_memory.episode_index import daemon  # noqa: E402


def _fake_proc(tmp_path, pid, ppid, comm):
    d = tmp_path / "proc" / str(pid)
    d.mkdir(parents=True)
    (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 1 0 -1 4194560 0 0 0 0 0 0 0 0 20 0 1 0 12345 0 0")
    return str(tmp_path / "proc")


def test_proc_parse_handles_spaces_in_comm(tmp_path):
    root = _fake_proc(tmp_path, 42, 7, "kiro cli chat")
    assert parent_and_comm(42, proc_root=root) == (7, "kiro cli chat")


def test_ps_fallback_when_no_procfs(tmp_path):
    r = MagicMock(returncode=0, stdout="  7 /usr/local/bin/kiro-cli-chat\n")
    assert parent_and_comm(42, proc_root=str(tmp_path / "none"), ps_run=lambda argv: r) == (7, "kiro-cli-chat")


def test_ps_failure_is_unknown(tmp_path):
    r = MagicMock(returncode=1, stdout="")
    assert parent_and_comm(42, proc_root=str(tmp_path / "none"), ps_run=lambda argv: r) == (0, "")


def test_ps_fallback_uses_ww_to_avoid_truncation(tmp_path):
    """macOS ps truncates the command/comm column to ~80 cols under
    capture_output; -ww disables that. Keep both ps call sites consistent."""
    seen = {}

    def fake_ps(argv):
        seen["argv"] = argv
        return MagicMock(returncode=0, stdout="  7 kiro-cli-chat\n")

    parent_and_comm(42, proc_root=str(tmp_path / "none"), ps_run=fake_ps)
    assert "-ww" in seen["argv"], f"ps must use -ww, got {seen['argv']}"


def test_real_walk_reaches_init_from_this_process():
    pid, hops = os.getpid(), 0
    while pid > 1 and hops < 50:
        pid, _ = parent_and_comm(pid)
        hops += 1
    assert pid in (0, 1)


def test_daemon_identity_via_ps_when_no_procfs(tmp_path):
    r = MagicMock(returncode=0, stdout="/v/bin/python -m neptune_memory.episode_index\n")
    assert daemon._pid_is_daemon(9, proc_root=str(tmp_path / "none"), ps_run=lambda argv: r) is True
    r2 = MagicMock(returncode=0, stdout="bash\n")
    assert daemon._pid_is_daemon(9, proc_root=str(tmp_path / "none"), ps_run=lambda argv: r2) is False


# ── dispatch.process_alive: the macOS reaper bug ─────────────────────────

from neptune_memory import dispatch as _dispatch  # noqa: E402


def test_live_process_with_unknown_starttime_is_alive(tmp_path):
    """The reaper bug: write_pid stored starttime 0 wherever /proc is absent
    (macOS), and process_alive treated a stored 0 as "dead" — so Phase-2 reap
    marked EVERY live macOS worker worker_crashed one tick after launch. 0 is
    the unknown sentinel and must degrade to the existence check."""
    me = os.getpid()
    assert _dispatch.process_alive(me, 0) is True
    assert _dispatch.process_alive(me, None) is True
    pid_file = tmp_path / "w.pid"
    pid_file.write_text("0")
    assert _dispatch.process_alive_with_pid_file(me, str(pid_file)) is True, \
        "the exact reaper call, with the pid file macOS used to write"


def test_dead_pid_is_dead_regardless_of_starttime():
    assert _dispatch.process_alive(999999999, 0) is False
    assert _dispatch.process_alive(999999999, None) is False
    assert _dispatch.process_alive(0, 0) is False


def test_recycled_pid_is_dead_when_a_real_starttime_was_recorded():
    """A KNOWN starttime that does not match the live process = recycled pid.
    This is the Linux defense the 0-sentinel change must not weaken."""
    me = os.getpid()
    real = _dispatch._read_starttime(me)
    assert real != 0, "this host must be able to read its own starttime"
    assert _dispatch.process_alive(me, real) is True
    assert _dispatch.process_alive(me, real + 12345) is False


def test_starttime_via_ps_off_procfs(monkeypatch):
    """Without procfs, starttime comes from `ps -o lstart=` (epoch seconds),
    so macOS gets PID-recycling defense instead of a permanent 0."""
    import time
    monkeypatch.setattr(_dispatch, "_IS_LINUX", False)
    seen = {}

    def fake_ps(argv):
        seen["argv"] = argv
        return MagicMock(returncode=0, stdout="Sun Sep 27 17:32:07 2026\n")

    st = _dispatch._read_starttime(4242, ps_run=fake_ps)
    assert st == int(time.mktime(time.strptime("Sun Sep 27 17:32:07 2026", "%a %b %d %H:%M:%S %Y")))
    assert st != 0
    assert seen["argv"][:4] == ["ps", "-ww", "-o", "lstart="] and seen["argv"][-1] == "4242"


def test_starttime_ps_failure_is_unknown(monkeypatch):
    monkeypatch.setattr(_dispatch, "_IS_LINUX", False)
    assert _dispatch._read_starttime(4242, ps_run=lambda a: MagicMock(returncode=1, stdout="")) == 0
    assert _dispatch._read_starttime(4242, ps_run=lambda a: MagicMock(returncode=0, stdout="garbage")) == 0


@pytest.mark.skipif(shutil.which("ps") is None,
                    reason="no `ps` on this host (the Fargate image is python:3.12-slim "
                           "without procps); the canned-ps tests above cover the parse")
def test_real_starttime_readable_on_this_host_via_both_paths(monkeypatch):
    """procfs path (Linux) and ps path both yield a nonzero starttime for THIS
    process. The ps path is exercised for real here, not canned: `ps -o
    lstart=` is POSIX and present on Linux too, so the parse is verified
    against a live ps before it ever runs on a Mac."""
    import subprocess
    me = os.getpid()
    assert _dispatch._read_starttime(me) != 0
    r = subprocess.run(["ps", "-ww", "-o", "lstart=", "-p", str(me)], capture_output=True, text=True,
                       env={**os.environ, "LC_ALL": "C"})
    assert r.returncode == 0 and r.stdout.strip(), "ps lstart unavailable on this host"
    monkeypatch.setattr(_dispatch, "_IS_LINUX", False)
    assert _dispatch._read_starttime(me) != 0, f"could not parse real ps output {r.stdout!r}"


def test_ps_timeout_is_short():
    assert _dispatch._PS_TIMEOUT <= 2


def test_starttime_is_never_cached(monkeypatch):
    """Every caller of _read_starttime is an identity check (create_pid,
    process_alive, _kill_worker). A cache keyed by pid cannot know the pid was
    reused, and would falsify each of them in a different direction — so a
    changed ps answer must be seen on the very next read."""
    monkeypatch.setattr(_dispatch, "_IS_LINUX", False)
    out = ["Sun Sep 27 17:32:07 2026\n"]
    fake_ps = lambda argv: MagicMock(returncode=0, stdout=out[0])  # noqa: E731
    a = _dispatch._read_starttime(4242, ps_run=fake_ps)
    out[0] = "Sun Sep 27 17:40:00 2026\n"  # pid recycled
    b = _dispatch._read_starttime(4242, ps_run=fake_ps)
    assert a != b
    assert not hasattr(_dispatch, "_starttime_cache")
    src = open(_dispatch.__file__, encoding="utf-8").read()
    assert "use_cache" not in src


def test_create_pid_records_the_live_process(monkeypatch, tmp_path):
    monkeypatch.setattr(_dispatch, "_IS_LINUX", False)
    monkeypatch.setattr(_dispatch, "_dispatch_root", lambda: tmp_path)
    monkeypatch.setattr(_dispatch, "_ensure_dirs", lambda: (tmp_path / "pids").mkdir(exist_ok=True) or tmp_path)
    monkeypatch.setattr(_dispatch.subprocess, "run",
                        lambda argv, **kw: MagicMock(returncode=0, stdout="Sun Sep 27 18:00:00 2026\n"))
    path = _dispatch.create_pid("https://g/task/T-1", 4242)
    assert int(open(path).read()) == _dispatch._read_starttime(4242)


def test_transient_ps_failure_does_not_reap_a_live_macos_worker(monkeypatch):
    """AutoSDE: existence confirmed, then `ps` fails transiently (timeout, fork
    pressure) → starttime 0. Off Linux that must degrade to "alive" for this
    tick, not mark a running task worker_crashed. On Linux an unreadable
    /proc/<pid>/stat right after /proc/<pid> existed IS death."""
    me = os.getpid()
    monkeypatch.setattr(_dispatch, "_read_starttime", lambda pid, ps_run=None: 0)
    monkeypatch.setattr(_dispatch, "_IS_LINUX", False)
    monkeypatch.setattr(_dispatch.os, "kill", lambda pid, sig: None)  # exists
    assert _dispatch.process_alive(me, 12345) is True, "macOS: transient read failure → alive"
    monkeypatch.setattr(_dispatch, "_IS_LINUX", True)
    assert _dispatch.process_alive(me, 12345) is False, "Linux: procfs vanished → dead"


def _fake_cmdline(tmp_path, pid, args):
    d = tmp_path / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in args) + b"\0")
    return str(tmp_path)


def test_subcommand_direct_binary(tmp_path):
    from neptune_memory.procinfo import subcommand
    root = _fake_cmdline(tmp_path, 5, ["/home/u/.local/bin/kiro-cli-chat", "chat", "--agent", "X"])
    assert subcommand(5, "kiro-cli-chat", proc_root=root) == "chat"


def test_subcommand_acp_backend(tmp_path):
    from neptune_memory.procinfo import subcommand
    root = _fake_cmdline(tmp_path, 5, ["/opt/kiro-cli/2.29.1/kiro-cli-chat", "acp", "--trust-all-tools"])
    assert subcommand(5, "kiro-cli-chat", proc_root=root) == "acp"


def test_subcommand_script_wrapper(tmp_path):
    """A #! wrapper's argv is <interpreter> <script> <args>; still found."""
    from neptune_memory.procinfo import subcommand
    root = _fake_cmdline(tmp_path, 5, ["/bin/bash", "/tmp/x/kiro-cli-chat", "chat", "py"])
    assert subcommand(5, "kiro-cli-chat", proc_root=root) == "chat"


def test_subcommand_unreadable(tmp_path):
    from neptune_memory.procinfo import subcommand
    assert subcommand(99, "kiro-cli-chat", proc_root=str(tmp_path)) == ""


def test_subcommand_ps_fallback(tmp_path):
    """No procfs (macOS/BSD): argv comes from `ps -o args=`."""
    from types import SimpleNamespace
    from neptune_memory.procinfo import subcommand
    none = str(tmp_path / "none")
    seen = []

    def ps(argv):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout="/opt/kiro/kiro-cli-chat chat --agent X\n")
    assert subcommand(5, "kiro-cli-chat", proc_root=none, ps_run=ps) == "chat"
    assert seen == [["ps", "-ww", "-o", "args=", "-p", "5"]]
    acp = lambda argv: SimpleNamespace(returncode=0, stdout="/bin/bash /x/kiro-cli-chat acp\n")
    assert subcommand(5, "kiro-cli-chat", proc_root=none, ps_run=acp) == "acp"
    gone = lambda argv: SimpleNamespace(returncode=1, stdout="")
    assert subcommand(5, "kiro-cli-chat", proc_root=none, ps_run=gone) == ""
