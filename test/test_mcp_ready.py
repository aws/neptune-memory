# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""neptune_memory.mcp_ready: the MCP readiness marker.

The server writes <run dir>/neptune-memory-state/mcp-ready.<server pid> with
this boot's id and its own and its parent's pid and /proc start time, once, when it answers
its first tools/list (not at notifications/initialized: kiro fills its tool
catalog from that answer). No graph.
"""
import asyncio
import os
import stat
import subprocess
import sys

import pytest

from neptune_memory import mcp_ready

pytestmark = pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")


def _read(path):
    return dict(line.split("=", 1) for line in open(path).read().split())


def test_start_time_matches_proc():
    st = mcp_ready.start_time(os.getpid())
    raw = open(f"/proc/{os.getpid()}/stat").read()
    assert st == int(raw[raw.rfind(")") + 2:].split()[19])
    assert mcp_ready.start_time(2 ** 31 - 2) is None


def test_marker_names_parent_pid_and_start(tmp_path):
    path = mcp_ready.write_marker(str(tmp_path))
    assert path == str(tmp_path / "neptune-memory-state" / f"mcp-ready.{os.getpid()}")
    m = _read(path)
    assert int(m["server_pid"]) == os.getpid()
    assert int(m["server_start"]) == mcp_ready.start_time(os.getpid())
    assert int(m["parent_pid"]) == os.getppid()
    assert int(m["parent_start"]) == mcp_ready.start_time(os.getppid())
    assert m["boot_id"] == open("/proc/sys/kernel/random/boot_id").read().strip()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not [f for f in os.listdir(tmp_path / "neptune-memory-state") if f.endswith(".tmp")]


def test_no_boot_id_writes_nothing(tmp_path):
    # Start times reset at boot: without a boot id a marker could match a
    # recurring pid + start time after a reboot, so none is written.
    fake = tmp_path / "proc"
    for pid in (os.getpid(), os.getppid()):
        (fake / str(pid)).mkdir(parents=True)
        (fake / str(pid) / "stat").write_text(open(f"/proc/{pid}/stat").read())
    assert mcp_ready.boot_id(str(fake)) is None
    assert mcp_ready.write_marker(str(tmp_path / "run"), proc_root=str(fake)) is None
    (fake / "sys" / "kernel" / "random").mkdir(parents=True)
    (fake / "sys" / "kernel" / "random" / "boot_id").write_text("not a uuid!\n")
    assert mcp_ready.boot_id(str(fake)) is None


def test_two_servers_write_two_files(tmp_path):
    # Two live server processes of one parent (this test process).
    p1 = subprocess.Popen(["sleep", "30"])
    p2 = subprocess.Popen(["sleep", "30"])
    try:
        a = mcp_ready.write_marker(str(tmp_path), server_pid=p1.pid,
                                   parent_pid=os.getpid())
        b = mcp_ready.write_marker(str(tmp_path), server_pid=p2.pid,
                                   parent_pid=os.getpid())
    finally:
        p1.kill(); p2.kill(); p1.wait(); p2.wait()
    assert a != b and os.path.exists(a) and os.path.exists(b)
    assert int(_read(a)["parent_pid"]) == os.getpid()
    assert int(_read(b)["parent_pid"]) == os.getpid()


def test_rewrite_replaces_whole_file(tmp_path):
    p = mcp_ready.write_marker(str(tmp_path))
    open(p, "w").write("garbage that is longer than a marker" * 4)
    mcp_ready.write_marker(str(tmp_path))
    assert set(_read(p)) == {"boot_id", "server_pid", "server_start", "parent_pid", "parent_start"}


def test_symlinked_state_dir_is_not_followed(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.symlink(target, tmp_path / "neptune-memory-state")
    assert mcp_ready.write_marker(str(tmp_path)) is None
    assert os.listdir(target) == []


def test_unknown_parent_writes_nothing(tmp_path):
    assert mcp_ready.write_marker(str(tmp_path), parent_pid=2 ** 31 - 2) is None
    assert mcp_ready.write_marker(str(tmp_path), parent_pid=1) is None


def _srv(tmp_path):
    from mcp.server.fastmcp import FastMCP
    srv = FastMCP("t")
    mcp_ready.install(srv, run_dir=str(tmp_path))
    return srv._mcp_server, tmp_path / "neptune-memory-state" / f"mcp-ready.{os.getpid()}"


def test_initialized_alone_does_not_mark(tmp_path):
    from mcp import types
    low, marker = _srv(tmp_path)
    assert types.InitializedNotification not in low.notification_handlers
    assert not marker.exists()


def test_first_tools_list_answer_marks_once(tmp_path):
    from mcp import types
    low, marker = _srv(tmp_path)
    req = types.ListToolsRequest(method="tools/list")
    res = asyncio.run(low.request_handlers[types.ListToolsRequest](req))
    assert res is not None and marker.exists()
    marker.unlink()
    asyncio.run(low.request_handlers[types.ListToolsRequest](req))
    assert not marker.exists()   # once per process


def test_failed_marker_write_is_retried_on_next_tools_list(tmp_path, monkeypatch):
    # A transient write failure must not stop a healthy server from ever
    # writing its marker.
    from mcp import types
    low, marker = _srv(tmp_path)
    real = mcp_ready.write_marker
    monkeypatch.setattr(mcp_ready, "write_marker", lambda *a, **k: None)
    req = types.ListToolsRequest(method="tools/list")
    asyncio.run(low.request_handlers[types.ListToolsRequest](req))
    assert not marker.exists()
    monkeypatch.setattr(mcp_ready, "write_marker", real)
    asyncio.run(low.request_handlers[types.ListToolsRequest](req))
    assert marker.exists()


def test_failed_tools_list_writes_no_marker(tmp_path):
    from mcp import types
    from mcp.server.fastmcp import FastMCP
    srv = FastMCP("t")
    low = srv._mcp_server

    async def boom(req):
        raise RuntimeError("no tools")

    low.request_handlers[types.ListToolsRequest] = boom
    mcp_ready.install(srv, run_dir=str(tmp_path))
    with pytest.raises(RuntimeError):
        asyncio.run(low.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list")))
    assert not (tmp_path / "neptune-memory-state" / f"mcp-ready.{os.getpid()}").exists()


def test_real_server_handshake_writes_marker(tmp_path):
    """bin/mcp-server, driven over stdio: initialize + initialized -> marker."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sd = tmp_path / "neptune-memory-state"
    sd.mkdir(mode=0o700)
    os.chmod(sd, 0o700)  # the server ignores a session file in a group/other-writable dir
    (sd / "session-id").write_text("session/s-0123456789ab\n")
    os.chmod(sd / "session-id", 0o600)
    env = dict(os.environ, NEPTUNE_GRAPH_ID="local",
               NEPTUNE_ANALYTICS_ENDPOINT_URL="http://localhost:9")
    p = subprocess.Popen([sys.executable, os.path.join(repo, "bin", "mcp-server")],
                         cwd=tmp_path, env=env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        init = ('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":'
                '"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}\n')
        p.stdin.write(init)
        p.stdin.flush()
        assert '"id":1' in p.stdout.readline()
        assert not list(sd.glob("mcp-ready.*"))   # not before initialized
        p.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        p.stdin.flush()
        import time
        time.sleep(1.0)
        marker = sd / f"mcp-ready.{p.pid}"
        assert not marker.exists()                  # initialized alone: no marker
        p.stdin.write('{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n')
        p.stdin.flush()
        line = p.stdout.readline()
        assert '"id":2' in line and '"tools"' in line
        for _ in range(100):
            if marker.exists():
                break
            import time
            time.sleep(0.1)
        assert marker.exists(), p.stderr.read() if p.poll() is not None else "no marker"
        m = _read(marker)
        assert int(m["parent_pid"]) == os.getpid()
        assert int(m["parent_start"]) == mcp_ready.start_time(os.getpid())
        assert int(m["server_pid"]) == p.pid
        assert int(m["server_start"]) == mcp_ready.start_time(p.pid)
    finally:
        p.kill()
        p.wait()
