#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rooms feed — rooms ignore episode storage (T20) and a graph outage (T21).

Room posts are always in the graph and the feed always reads the room's
graph chain: NEPTUNE_MEMORY_EPISODE_STORAGE (local, graph,
both or unset) changes nothing for rooms.

Spec: features/rooms/rooms-test-spec.md §Harness, T20, T21.
Design: features/rooms/rooms-design.md §4.3 steps 2-3.

Every test runs against the local container (NEPTUNE_ANALYTICS_ENDPOINT_URL),
with its own temp HOME holding the episode dir, ROOM_RUN_ROOT, telemetry and
a REAL episode-index daemon (python -m neptune_memory.episode_index).
RoomPost runs as a real subprocess whose cwd is the posting agent's run
directory (the identity seam reads {cwd}/neptune-memory-state/agent-iri).
The hook runs as kiro-cli runs it: hooks/userPromptSubmit with JSON on stdin.
No mocks. Entities are uniquely named; cleanup deletes only ids created here.
"""
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SELF_DIR)
sys.path.insert(0, SELF_DIR)
sys.path.insert(0, PROJECT_DIR)

# ── Local-endpoint guard ───────────────────
_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
from urllib.parse import urlparse  # noqa: E402
if urlparse(_EP).hostname not in ("localhost", "127.0.0.1", "::1"):
    print(f"FATAL: refusing to run against non-local endpoint {_EP!r}")
    sys.exit(1)
if os.environ.get("NEPTUNE_GRAPH_ID", "").startswith("g-"):
    print("FATAL: NEPTUNE_GRAPH_ID looks like a real graph; use 'local'")
    sys.exit(1)

# The worker environment may carry live-graph session/task/scope ids; they
# must not leak into test processes (sessions would link to live entities).
for _k in ("NEPTUNE_TASK_ID", "NEPTUNE_MEMORY_SESSION_ID",
           "NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_AWS_PROFILE"):
    os.environ.pop(_k, None)

from harness import test, _counts  # noqa: E402  (harness re-checks the guard)
import neptune_memory.server as S  # noqa: E402
from neptune_memory import session_identity  # noqa: E402
from neptune_memory.vocab import (  # noqa: E402
    MEMORY_CHAIN_HEAD, MEMORY_PRECEDED_BY, MEMORY_ROOM,
)

ENDPOINT = _EP
UNREACHABLE = "http://192.0.2.1:8182"   # RFC 5737 TEST-NET (spec §Harness)
HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")
AGENT_NAME = "rooms-feed-modes"          # NEPTUNE_MEMORY_AGENT for hook/session-id
REAL_HOME = os.path.expanduser("~")
_CREATED: list[str] = []                 # ids to delete (id-scoped cleanup)


# ── Helpers ───────────────────────────────────────────────────────────

def _q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _uid():
    return uuid.uuid4().hex[:8]


def _short(iri):
    return iri.rsplit("/", 1)[-1]


class Home:
    """Temp HOME with a real episode-index daemon (spec §Harness)."""

    def __init__(self):
        self.path = tempfile.mkdtemp(prefix="rooms-feed-modes-")
        self.sock = os.path.join(self.path, "ei", "episode-index.sock")
        self.index = os.path.join(self.path, "ei", "index")
        os.makedirs(self.index, mode=0o700)
        self.daemon = None
        self.start_daemon()

    def env(self, mode, endpoint=ENDPOINT, session=None):
        """mode = NEPTUNE_MEMORY_EPISODE_STORAGE (None: unset)."""
        env = {k: v for k, v in os.environ.items()
               if k not in ("XDG_RUNTIME_DIR", "NEPTUNE_TASK_ID",
                            "NEPTUNE_MEMORY_EPISODE_STORAGE",
                            "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_SCOPE_ID",
                            "NEPTUNE_MEMORY_AWS_PROFILE", "NEPTUNE_MEMORY_EPISODE_DIR")}
        env.update({
            "HOME": self.path,
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": endpoint,
            "AWS_DEFAULT_REGION": "us-east-1",
            "NEPTUNE_MEMORY_S3_BUCKET": "neptune-memory-local",
            "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": self.sock,
            "NEPTUNE_MEMORY_EPISODE_INDEX_PATH": self.index,
            "NEPTUNE_MEMORY_AGENT": AGENT_NAME,
            "PYTHONPATH": PROJECT_DIR,
        })
        for f, name in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"),
                        ("AWS_CONFIG_FILE", "config")):
            p = os.path.join(REAL_HOME, ".aws", name)
            if f not in env and os.path.isfile(p):
                env[f] = p
        # USI v10.1: *session* is not passed by env (no such channel); the
        # process reads it from its cwd's neptune-memory-state/session-id.
        if mode is not None:
            env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = mode
        return env

    def start_daemon(self):
        self.daemon = subprocess.Popen(
            [sys.executable, "-m", "neptune_memory.episode_index"],
            cwd=self.path, env=self.env("local"),
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(200):
            if os.path.exists(self.sock):
                return
            if self.daemon.poll() is not None:
                raise AssertionError(
                    f"daemon exited: {self.daemon.stderr.read().decode()[-500:]}")
            time.sleep(0.05)
        raise AssertionError("episode-index daemon did not create its socket in 10 s")

    def stop_daemon(self):
        if self.daemon and self.daemon.poll() is None:
            self.daemon.send_signal(signal.SIGTERM)
            try:
                self.daemon.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
                self.daemon.wait()
        self.daemon = None
        for _ in range(100):
            if not os.path.exists(self.sock):
                break
            time.sleep(0.05)

    def room_files(self, room_iri):
        """Any room file or room run directory entry for this room (none
        may exist since room posts went graph-only)."""
        sid = _short(room_iri)
        base = os.path.join(self.path, ".local", "share", "neptune-memory")
        return sorted(glob.glob(os.path.join(base, "episodes", "**", f"{sid}_*"),
                                recursive=True)
                      + glob.glob(os.path.join(base, "rooms", sid)))

    def close(self):
        self.stop_daemon()
        shutil.rmtree(self.path, ignore_errors=True)


class Agent:
    """A SoftwareAgent with its own run directory (spec §Harness Identity)."""

    def __init__(self, home, label):
        self.home = home
        self.name = f"rfm-{label}-{_uid()}"
        r = json.loads(S.ActorCreate(kind="agent", name=self.name))
        self.iri = r["id"]
        _CREATED.append(self.iri)
        self.short = _short(self.iri)                  # AG-xxxxxxxx
        self.run = os.path.join(home.path, "run", self.name)
        st = os.path.join(self.run, "neptune-memory-state")
        os.makedirs(st, mode=0o700)
        fd = os.open(os.path.join(st, "agent-iri"),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, f"actor/{self.short}\n".encode())
        os.close(fd)
        self.session = f"s-{uuid.uuid4().hex[:12]}"
        # USI v10.1: the launcher's session file, {run}/neptune-memory-state/session-id.
        session_identity.write_session_file(self.run, f"session/{self.session}")

    def post(self, room_iri, text, mode, endpoint=ENDPOINT):
        """Real RoomPost in a subprocess whose cwd is this agent's run dir."""
        code = ("import json,sys;import neptune_memory.server as S;"
                "a=json.load(sys.stdin);"
                "print('RESULT '+S.RoomPost(room=a['room'], text=a['text']))")
        p = subprocess.run([sys.executable, "-c", code], cwd=self.run,
                           env=self.home.env(mode, endpoint, self.session),
                           input=json.dumps({"room": room_iri, "text": text}),
                           capture_output=True, text=True, timeout=120)
        lines = [l for l in p.stdout.splitlines() if l.startswith("RESULT ")]
        assert lines, (f"RoomPost produced no result (rc={p.returncode}): "
                       f"{p.stderr[-800:]}")
        res = json.loads(lines[-1][len("RESULT "):])
        print(f"    [RoomPost {self.name} mode={mode}] {res}")
        if "id" in res:
            _CREATED.append(S._resolve_id(res["id"]))
        return res

    def turn(self, mode, endpoint=ENDPOINT, prompt="status?"):
        """Run hooks/userPromptSubmit as kiro-cli does; returns (out, err, rc, secs)."""
        t0 = time.monotonic()
        p = subprocess.run([sys.executable, HOOK], cwd=self.run,
                           env=self.home.env(mode, endpoint, self.session),
                           input=json.dumps({"hook_event_name": "userPromptSubmit",
                                             "cwd": self.run, "prompt": prompt}),
                           capture_output=True, text=True, timeout=60)
        secs = time.monotonic() - t0
        # Full hook output is part of the test log.
        print(f"    [hook {self.name} mode={mode} rc={p.returncode} {secs:.2f}s]\n"
              f"    stdout: {p.stdout!r}\n    stderr: {p.stderr[-1500:]!r}")
        return p.stdout, p.stderr, p.returncode, secs


def _make_room(label, members):
    r = json.loads(S.CreateEntity(json.dumps({
        "@type": ["org:Organization", "memory:Room"],
        "name": f"rfm-{label}-{_uid()}",
        "description": f"feed modes test room {label}",
        "org:hasMember": [m.iri for m in members],
    })))
    assert "error" not in r, r
    _CREATED.append(r["id"])
    if r.get("opening_episode"):
        _CREATED.append(r["opening_episode"])
    name = _q("MATCH (r {id:$id}) RETURN r.`https://schema.org/name` AS n",
              {"id": r["id"]})[0]["n"]
    return r["id"], name


def _graph_chain_ids(room_iri, n=30):
    """Ids on the room's graph chain, head first (explicit hops, no VLP)."""
    rows = _q(f"MATCH (r {{id:$id}})-[:`{MEMORY_CHAIN_HEAD}`]->(p) RETURN p.id AS id",
              {"id": room_iri})
    ids = [rows[0]["id"]] if rows else []
    while ids and len(ids) < n:
        nxt = _q(f"MATCH (p {{id:$id}})-[:`{MEMORY_PRECEDED_BY}`]->(q) RETURN q.id AS id",
                 {"id": ids[-1]})
        if not nxt:
            break
        ids.append(nxt[0]["id"])
    return ids


def _shown(out, eid):
    """True if the hook output renders a post line for this episode id."""
    sid = _short(eid)
    return any(l.startswith("- ") and f" {sid}:" in l for l in out.splitlines())


def _cleanup():
    for eid in reversed(_CREATED):
        try:
            _q("MATCH (n {id:$id}) DETACH DELETE n", {"id": eid})
        except Exception:
            pass
    _CREATED.clear()


def _first_turn(agent, mode):
    out, err, rc, _ = agent.turn(mode)
    assert rc == 0, f"first turn rc={rc}: {err[-500:]}"
    return out


def _times_shown(out, eid):
    sid = _short(eid)
    return sum(1 for l in out.splitlines() if l.startswith("- ") and f" {sid}:" in l)


def _saved_cursor(agent, room):
    path = os.path.join(agent.run, "neptune-memory-state", "room-feed-state.json")
    with open(path) as fh:
        return json.load(fh).get("cursors", {}).get(room)


# ── T20: rooms ignore episode storage ────────────────────

for _mode in ("local", "graph", "both", None):
    @test(f"T20 rooms ignore episode storage ({_mode or 'unset'}): storage=graph, chainHead, "
          "no room file, shown once", preamble=False)
    def _(mode=_mode):
        home = Home()
        try:
            a, b = Agent(home, "A"), Agent(home, "B")
            room, name = _make_room(f"t20{mode or 'unset'}", [a, b])
            _first_turn(a, mode)
            text = f"episode storage {mode or 'unset'} post {_uid()}"
            p = b.post(room, text, mode)
            # T20: "RoomPost returns storage = graph"
            assert "error" not in p and p.get("storage") == "graph", p
            pid = S._resolve_id(p["id"])
            # T20: "the post is the room's graph chainHead"
            assert _graph_chain_ids(room)[:1] == [pid], (_graph_chain_ids(room), pid)
            # T20: "no room JSONL file (and no room run directory) is written"
            assert home.room_files(room) == [], home.room_files(room)
            out, err, rc, _ = a.turn(mode)
            assert rc == 0, err
            # T20: "the next hook turn shows it exactly once", under its room header
            lines = out.splitlines()
            header = f"Room {name} (actor/{_short(room)}):"
            post_line = f"- {b.name} ({b.short}) {_short(pid)}: {text}"
            assert header in lines and post_line in lines, f"missing post:\n{out}"
            assert lines.index(post_line) > lines.index(header)
            assert _times_shown(out, pid) == 1, f"shown {_times_shown(out, pid)} times:\n{out}"
            assert _short(_saved_cursor(a, room)) == _short(pid), _saved_cursor(a, room)
            # ... and not again on the following turn.
            out2, err2, rc2, _ = a.turn(mode)
            assert rc2 == 0 and _times_shown(out2, pid) == 0, f"shown again:\n{out2}"
            assert home.room_files(room) == [], home.room_files(room)
        finally:
            home.close()
            _cleanup()


# ── T21: graph unreachable ────────────────────────────────────────────

@test("T21 graph unreachable: feed skipped, exit 0 < 5 s, class-only stderr, cursors kept",
      preamble=False)
def _():
    home = Home()
    try:
        a, b = Agent(home, "A"), Agent(home, "B")
        room, name = _make_room("t21", [a, b])
        _first_turn(a, "local")
        p = b.post(room, f"post before outage {_uid()}", "local")
        assert "error" not in p, p
        cur0 = _saved_cursor(a, room)
        assert cur0, "first turn saved no cursor"
        out, err, rc, secs = a.turn("local", endpoint=UNREACHABLE)
        # T21: "Graph unreachable: feed skipped and saved cursors kept; exit 0
        # within 5 s; error on stderr (room discovery needs the graph)."
        assert rc == 0, f"rc={rc}: {err[-500:]}"
        assert secs < 5.0, f"hook took {secs:.2f} s with graph unreachable"
        assert "Room " not in out and not _shown(out, p["id"]), f"feed not skipped:\n{out}"
        assert _saved_cursor(a, room) == cur0, (_saved_cursor(a, room), cur0)
        room_err = [l for l in err.splitlines() if "room" in l.lower()]
        assert room_err, f"no room-feed error on stderr:\n{err}"
        # class name only, no query text
        assert any("EndpointConnectionError" in l or "Error" in l for l in room_err), room_err
        for l in room_err:
            assert "MATCH" not in l and "hasMember" not in l and "192.0.2.1" not in l, l
        # Cursor state untouched: the post is delivered once the graph is back.
        out2, err2, rc2, _ = a.turn("local")
        assert rc2 == 0 and _times_shown(out2, p["id"]) == 1, f"post lost after outage:\n{out2}"
    finally:
        home.close()
        _cleanup()


print(f"\n  Results: {_counts['pass']} passed, {_counts['fail']} failed")
sys.exit(1 if _counts["fail"] else 0)
