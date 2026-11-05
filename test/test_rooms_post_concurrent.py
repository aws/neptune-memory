#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rooms T5b: concurrent posters keep one chain.

Spec (features/rooms/rooms-test-spec.md, T5b):
  Mode ``graph``, starting from a freshly created Scaling (exactly one
  ``chainHead`` -> its opening episode). Eight MCP server
  processes, each with its own run directory whose ``agent-iri`` names A or
  B, are started, then each posts once to Scaling at the same moment
  (released by one barrier).

Design §3.5: the compare-and-set guard serializes the room chain append;
RoomPost passes attempts=ROOM_CHAIN_APPEND_ATTEMPTS with exponential
backoff. M17 (append without CAS) must make this test fail.

Real OS processes: each poster is ``bin/mcp-server`` spoken to over stdio by
the MCP client, with cwd = its own run directory (harness: "one MCP server
process per agent run directory"). Real graph, real daemon.

Usage:
  NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:33100 NEPTUNE_GRAPH_ID=local \
  AWS_DEFAULT_REGION=us-east-1 python3 test/test_rooms_post_concurrent.py
"""
import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import AsyncExitStack

# ── Local-endpoint guard ───────────────────
_ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not _ep or not any(h in _ep for h in ("localhost", "127.0.0.1", "[::1]")):
    print(f"FATAL: refusing to run against non-local endpoint {_ep!r}")
    sys.exit(1)
if os.environ.get("NEPTUNE_GRAPH_ID", "").startswith("g-"):
    print("FATAL: NEPTUNE_GRAPH_ID looks like a real graph; refusing.")
    sys.exit(1)

_project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_project_dir, "test"))
sys.path.insert(0, _project_dir)

# Temp HOME for this test (episode dir, room run root, telemetry, daemon).
_TMP_HOME = tempfile.mkdtemp(prefix="t5b-home-")
# Keep the caller's AWS config/credential files reachable after HOME moves
# (botocore resolves ~/.aws from HOME; the endpoint itself stays local).
_real_home = os.path.expanduser("~")
os.environ.setdefault("AWS_CONFIG_FILE", os.path.join(_real_home, ".aws", "config"))
os.environ.setdefault("AWS_SHARED_CREDENTIALS_FILE", os.path.join(_real_home, ".aws", "credentials"))
os.environ["HOME"] = _TMP_HOME
os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "graph"
os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_PATH"] = os.path.join(_TMP_HOME, "episode-index")
os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = os.path.join(_TMP_HOME, "episode-index.sock")
os.environ["NEPTUNE_MEMORY_AGENT_NAME"] = f"t5b-setup-{uuid.uuid4().hex[:8]}"
_process_agent_names = [os.environ["NEPTUNE_MEMORY_AGENT_NAME"]]  # agents minted by our processes
# Each poster run dir gets its own session file (USI v10.1: the launcher
# writes it; nothing mints on demand); the poster's project scope is not the
# subject of T5b and must not point at a scope outside this container.
for _k in ("NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_SCOPE_ID"):
    os.environ.pop(_k, None)

import harness  # noqa: E402  (second guard: harness refuses non-local endpoints)
from harness import test, _counts  # noqa: E402
import neptune_memory.server as _server  # noqa: E402
from neptune_memory.vocab import (  # noqa: E402
    MEMORY_CHAIN_HEAD, MEMORY_PRECEDED_BY, MEMORY_EPISODE, AS_AUDIENCE,
    PROV_ATTRIBUTED_TO,
)
from neptune_memory.rooms import ROOMS_STATE_DIR, ROOM_CHAIN_APPEND_ATTEMPTS  # noqa: E402
from neptune_memory import session_identity as _si  # noqa: E402

from mcp import ClientSession  # noqa: E402
from mcp.client.stdio import stdio_client, StdioServerParameters  # noqa: E402

N_POSTERS = 8
_SERVER = os.path.join(_project_dir, "bin", "mcp-server")
_q = _server._raw_query
_created_ids: list = []   # every id this test created; deleted by id


def _short(iri: str) -> str:
    return "actor/" + iri.split("/actor/")[-1]


def _start_daemon():
    """Real episode-index daemon whose socket and index live in the temp HOME."""
    sock = os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"]
    p = subprocess.Popen([sys.executable, "-m", "neptune_memory.episode_index"],
                         cwd=_project_dir, env=dict(os.environ, PYTHONPATH=_project_dir),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 30
    while time.time() < deadline:
        if os.path.exists(sock):
            s = socket.socket(socket.AF_UNIX)
            try:
                s.connect(sock)
                return p
            except OSError:
                pass
            finally:
                s.close()
        time.sleep(0.1)
    p.kill()
    raise RuntimeError("episode-index daemon did not start")


def _mcp_server_children() -> set:
    """PIDs of live child processes running bin/mcp-server (real OS processes)."""
    me = os.getpid()
    pids = set()
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
            if ppid != me:
                continue
            with open(f"/proc/{d}/cmdline", "rb") as f:
                cmd = f.read().decode(errors="replace")
            if "mcp-server" in cmd:
                pids.add(int(d))
        except (OSError, ValueError, IndexError):
            continue
    return pids


def _make_run_dir(i: int, agent_short: str) -> str:
    rd = os.path.join(_TMP_HOME, "runs", f"poster-{i}")
    sd = os.path.join(rd, ROOMS_STATE_DIR)
    os.makedirs(sd, mode=0o700)
    os.chmod(rd, 0o700)
    os.chmod(sd, 0o700)
    path = os.path.join(sd, "agent-iri")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(agent_short + "\n")
    # USI v10.1: the launcher writes one distinct session per agent run dir.
    _si.write_session_file(rd, "session/s-" + secrets.token_hex(6))
    return rd


async def _run_posters(room_short: str, run_dirs: list) -> dict:
    """Start 8 MCP servers, wait until all are initialized, release one barrier."""
    barrier = asyncio.Event()
    ready = []
    stats = {}

    async with AsyncExitStack() as stack:
        sessions = []
        for i, rd in enumerate(run_dirs):
            env = dict(os.environ)
            env["NEPTUNE_MEMORY_AGENT_NAME"] = f"t5b-poster-{i}-{uuid.uuid4().hex[:6]}"
            _process_agent_names.append(env["NEPTUNE_MEMORY_AGENT_NAME"])
            params = StdioServerParameters(command=sys.executable, args=[_SERVER],
                                           env=env, cwd=rd)
            read, write = await stack.enter_async_context(stdio_client(params))
            sess = await stack.enter_async_context(ClientSession(read, write))
            sessions.append(sess)

        async def init_and_post(i, sess):
            await sess.initialize()
            tools = await sess.list_tools()
            assert any(t.name == "RoomPost" for t in tools.tools), "RoomPost not exposed"
            ready.append(i)
            await barrier.wait()
            t0 = time.monotonic()
            res = await sess.call_tool("RoomPost", {
                "room": room_short, "text": f"T5b concurrent post {i} {uuid.uuid4().hex[:6]}"})
            dt = time.monotonic() - t0
            text = res.content[0].text if res.content else ""
            return i, text, dt

        tasks = [asyncio.create_task(init_and_post(i, s)) for i, s in enumerate(sessions)]
        deadline = time.monotonic() + 120
        while len(ready) < N_POSTERS:
            for t in tasks:
                if t.done() and t.exception():
                    raise t.exception()
            if time.monotonic() > deadline:
                raise AssertionError(f"only {len(ready)}/{N_POSTERS} servers initialized")
            await asyncio.sleep(0.05)
        # T5b: "are started, then each posts once ... at the same moment (released by one barrier)"
        assert len(ready) == N_POSTERS, f"barrier released with {len(ready)} ready"
        stats["ready_before_release"] = len(ready)
        stats["server_pids"] = _mcp_server_children()
        t_release = time.monotonic()
        barrier.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=180)
        stats["wall"] = time.monotonic() - t_release
    stats["results"] = results
    return stats


def _cleanup():
    # SoftwareAgent nodes minted by this test's own processes (unique names) -> ids
    for nm in _process_agent_names:
        try:
            for r in _q("MATCH (n {`https://schema.org/name`: $nm}) RETURN n.id AS id", {"nm": nm}):
                _created_ids.append(r["id"])
        except Exception as e:
            print(f"  cleanup lookup {nm}: {e}")
    for eid in reversed(_created_ids):
        try:
            _q("MATCH (n {id: $id}) DETACH DELETE n", {"id": eid})
        except Exception as e:  # report, keep going
            print(f"  cleanup {eid}: {e}")


def main():
    t_start = time.monotonic()
    daemon = _start_daemon()
    try:
        suffix = uuid.uuid4().hex[:8]
        a = json.loads(_server.ActorCreate(kind="agent", name=f"t5b-A-{suffix}"))
        b = json.loads(_server.ActorCreate(kind="agent", name=f"t5b-B-{suffix}"))
        a_id, b_id = a["id"], b["id"]
        _created_ids.extend([a_id, b_id])
        room = json.loads(_server.CreateEntity(json.dumps({
            "@type": ["org:Organization", "memory:Room"],
            "name": f"Scaling-{suffix}",
            "description": "T5b concurrent posters room.",
            "org:hasMember": [_short(a_id), _short(b_id)],
        })))
        assert "error" not in room, room
        room_id = room["id"]
        opening = room.get("opening_episode")
        _created_ids.extend([room_id] + ([opening] if opening else []))

        @test("T5b precondition: fresh Scaling has one chainHead -> opening episode", preamble=False)
        def _():
            # T5b: "starting from a freshly created Scaling (which has exactly one
            # chainHead -> its opening episode)"
            assert opening, f"CreateEntity returned no opening_episode: {room}"
            rows = _q(f"MATCH (r {{id: $rid}})-[:`{MEMORY_CHAIN_HEAD}`]->(h) RETURN h.id AS hid",
                      {"rid": room_id})
            assert [r["hid"] for r in rows] == [opening], rows
            out = _q(f"MATCH (e {{id: $id}})-[:`{MEMORY_PRECEDED_BY}`]->(p) RETURN p.id AS pid",
                     {"id": opening})
            assert out == [], out

        assert _counts["fail"] == 0, "precondition failed"

        agents = [a_id if i % 2 == 0 else b_id for i in range(N_POSTERS)]
        run_dirs = [_make_run_dir(i, _short(agents[i])) for i in range(N_POSTERS)]

        stats = asyncio.run(_run_posters(_short(room_id), run_dirs))
        results = sorted(stats["results"])
        responses = {}
        for i, text, dt in results:
            print(f"    poster {i} ({'A' if i % 2 == 0 else 'B'}) {dt:6.2f}s  {text}")
            try:
                responses[i] = json.loads(text)
            except json.JSONDecodeError:
                responses[i] = {"error": f"non-JSON response: {text!r}"}
            if responses[i].get("id"):
                _created_ids.append(responses[i]["id"])
        print(f"    barrier->all-done wall {stats['wall']:.2f}s; "
              f"ROOM_CHAIN_APPEND_ATTEMPTS={ROOM_CHAIN_APPEND_ATTEMPTS}")
        post_ids = [responses[i].get("id") for i in range(N_POSTERS)]

        @test("T5b barrier: 8 distinct MCP server processes all initialized before release", preamble=False)
        def _():
            # T5b: "Eight MCP server processes ... are started, then each posts once"
            assert stats["ready_before_release"] == N_POSTERS
            assert len(stats["server_pids"]) == N_POSTERS, stats["server_pids"]

        @test("T5b every RoomPost returned success (no chain_append_failed)", preamble=False)
        def _():
            # T5b: "Every call returned success (ROOM_CHAIN_APPEND_ATTEMPTS is sized
            # for this); a chain_append_failed fails the test."
            for i, r in responses.items():
                assert r.get("error") != "chain_append_failed", f"poster {i}: {r}"
                assert "error" not in r, f"poster {i}: {r}"
                assert r.get("id"), f"poster {i}: no id in {r}"
            assert len(set(post_ids)) == N_POSTERS, post_ids

        @test("T5b exactly one chainHead edge to one Episode", preamble=False)
        def _():
            # T5b: "Exactly one chainHead edge from Scaling to a single Episode."
            rows = _q(f"MATCH (r {{id: $rid}})-[c:`{MEMORY_CHAIN_HEAD}`]->(h) "
                      f"RETURN h.id AS hid, labels(h) AS l", {"rid": room_id})
            assert len(rows) == 1, f"chainHead edges: {rows}"
            assert MEMORY_EPISODE in rows[0]["l"], rows[0]
            assert rows[0]["hid"] in post_ids, f"head {rows[0]['hid']} is not one of the posts"

        @test("T5b chain walk: 8 posts + opening = 9 nodes, terminus is opening", preamble=False)
        def _():
            # T5b: "Walking from that head over precededBy visits all 8 posts plus the
            # opening episode (9 nodes total), ending at the opening episode (which has
            # no outgoing precededBy)."
            head = _q(f"MATCH (r {{id: $rid}})-[:`{MEMORY_CHAIN_HEAD}`]->(h) RETURN h.id AS hid",
                      {"rid": room_id})[0]["hid"]
            visited, cur = [], head
            while cur and len(visited) < 50:
                assert cur not in visited, f"cycle at {cur}"
                visited.append(cur)
                nxt = _q(f"MATCH (e {{id: $id}})-[:`{MEMORY_PRECEDED_BY}`]->(p) RETURN p.id AS pid",
                         {"id": cur})
                assert len(nxt) <= 1, f"{cur} has {len(nxt)} outgoing precededBy"
                cur = nxt[0]["pid"] if nxt else None
            assert len(visited) == N_POSTERS + 1, f"chain length {len(visited)}: {visited}"
            assert visited[-1] == opening, f"terminus {visited[-1]} != opening {opening}"
            assert set(visited[:-1]) == set(post_ids), "chain does not hold exactly the 8 posts"

        @test("T5b every post has <=1 outgoing and <=1 incoming precededBy", preamble=False)
        def _():
            # T5b: "Every post has at most one precededBy edge and at most one incoming
            # precededBy edge."
            for pid in post_ids + [opening]:
                o = _q(f"MATCH (e {{id: $id}})-[r:`{MEMORY_PRECEDED_BY}`]->() RETURN count(r) AS c",
                       {"id": pid})[0]["c"]
                n = _q(f"MATCH ()-[r:`{MEMORY_PRECEDED_BY}`]->(e {{id: $id}}) RETURN count(r) AS c",
                       {"id": pid})[0]["c"]
                assert o <= 1 and n <= 1, f"{pid}: out={o} in={n}"
            # opening episode: terminus, exactly one successor
            o = _q(f"MATCH (e {{id: $id}})-[r:`{MEMORY_PRECEDED_BY}`]->() RETURN count(r) AS c",
                   {"id": opening})[0]["c"]
            assert o == 0, f"opening episode has {o} outgoing precededBy"

        @test("T5b posts addressed to Scaling and attributed to their run directory's agent", preamble=False)
        def _():
            # BEYOND-SPEC: confirms each process posted as the agent named by its own
            # run directory's agent-iri (harness identity rule), so the 8 posters are
            # genuinely A/B-attributed independent processes.
            for i in range(N_POSTERS):
                rows = _q(f"MATCH (e {{id: $id}}) "
                          f"OPTIONAL MATCH (e)-[:`{AS_AUDIENCE}`]->(r) "
                          f"OPTIONAL MATCH (e)-[:`{PROV_ATTRIBUTED_TO}`]->(ag) "
                          f"RETURN collect(DISTINCT r.id) AS rooms, collect(DISTINCT ag.id) AS ags",
                          {"id": post_ids[i]})
                assert rows[0]["rooms"] == [room_id], rows
                assert rows[0]["ags"] == [agents[i]], rows
    finally:
        _cleanup()
        daemon.terminate()
        try:
            daemon.wait(timeout=10)
        except subprocess.TimeoutExpired:
            daemon.kill()
        shutil.rmtree(_TMP_HOME, ignore_errors=True)

    print(f"\n  Results: {_counts['pass']} passed, {_counts['fail']} failed "
          f"({time.monotonic() - t_start:.1f}s)")
    sys.stdout.flush()
    os._exit(1 if _counts["fail"] else 0)


if __name__ == "__main__":
    main()
