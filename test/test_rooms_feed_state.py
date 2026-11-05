#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rooms feed cursor / state tests — rooms-test-spec.md T18, T19, T22, T23.

Integration tests against real components only.  Every test builds its own rooms and agents
(uuid-suffixed names) in the local Neptune Analytics container, its own
temp HOME (telemetry JSONL, episode dir, a REAL episode-index daemon whose
socket and index live in that HOME) and its own agent run directory.

Feed turns run ``hooks/userPromptSubmit`` as a subprocess with JSON on
stdin, the way kiro-cli does.  T18 splits a turn into the two functions the
hook calls — ``rooms.feed_read`` then ``rooms.feed_save`` — and appends a
real post in between (rooms-test-spec.md §Harness, "Split read/save").

Design: features/rooms/rooms-design.md §4.3 steps 1, 4, 5, 8; §5; §6.
Model: RoomFeed.tla
(NoLoss / NoDuplicate).

Run: NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:<port> \
     NEPTUNE_GRAPH_ID=local AWS_DEFAULT_REGION=us-east-1 \
     python3 test/test_rooms_feed_state.py
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

# ── Module-level local-endpoint guard ──────
from urllib.parse import urlparse

_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
_GID = os.environ.get("NEPTUNE_GRAPH_ID", "")
if not _EP or urlparse(_EP).hostname not in ("localhost", "127.0.0.1", "::1"):
    print(f"FATAL: NEPTUNE_ANALYTICS_ENDPOINT_URL must be a local container, got {_EP!r}")
    sys.exit(1)
if not _GID or _GID.startswith("g-"):
    print(f"FATAL: NEPTUNE_GRAPH_ID must be a local test graph id, got {_GID!r}")
    sys.exit(1)

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SELF_DIR)
HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")
REAL_HOME = os.path.expanduser("~")

# The in-process server (used to create rooms/agents and to RoomPost) gets
# its own temp HOME so its telemetry never lands in the real HOME.
_MODULE_HOME = tempfile.mkdtemp(prefix="rooms-feed-state-mod-")
os.environ["HOME"] = _MODULE_HOME
for _k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID"):
    os.environ.pop(_k, None)
for _k, _f in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"),
               ("AWS_CONFIG_FILE", "config")):
    _p = os.path.join(REAL_HOME, ".aws", _f)
    if _k not in os.environ and os.path.isfile(_p):
        os.environ[_k] = _p
os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "graph"
# NEPTUNE_MEMORY_AGENT: the hook's per-agent state dir
# ({cwd}/neptune-memory-state/<agent>/). The session id itself is the
# launcher's {cwd}/neptune-memory-state/session-id (USI v10.1).
AGENT_DIR_NAME = "wg-agent"
os.environ["NEPTUNE_MEMORY_AGENT"] = AGENT_DIR_NAME

sys.path.insert(0, SELF_DIR)
sys.path.insert(0, PROJECT_DIR)
import harness  # noqa: E402  (second guard lives in harness)
from harness import test  # noqa: E402
import neptune_memory.server as server  # noqa: E402
import neptune_memory.rooms as rooms  # noqa: E402
from neptune_memory.vocab import MEMORY  # noqa: E402
import neptune_memory.graph as graph  # noqa: E402
from neptune_memory import session_identity  # noqa: E402

CHAIN_HEAD = f"{MEMORY}chainHead"
STATE_REL = os.path.join(rooms.ROOMS_STATE_DIR, "room-feed-state.json")


def _uid():
    return uuid.uuid4().hex[:8]


def _new_session():
    """A fresh short session id 's-<hex12>' (USI v10.1 launcher format)."""
    return f"s-{uuid.uuid4().hex[:12]}"


def _short(iri):
    """'http://host/actor/ORG-x' -> 'ORG-x'."""
    return iri.rsplit("/", 1)[-1]


def _q(cypher, params=None):
    return server._raw_query(cypher, params or {})


# ── Real episode-index daemon in the test HOME ───────────────────────

class _Daemon:
    def __init__(self, home):
        import uvicorn
        self.sock = os.path.join(home, "episode-index.sock")
        self.idx = os.path.join(home, "episode-index")
        os.makedirs(self.idx, exist_ok=True)
        saved = {k: os.environ.get(k) for k in
                 ("NEPTUNE_MEMORY_EPISODE_INDEX_PATH", "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK")}
        os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_PATH"] = self.idx
        os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = self.sock
        try:
            from neptune_memory.episode_index.daemon import create_app
            app = create_app()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.server = uvicorn.Server(uvicorn.Config(app, uds=self.sock, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if os.path.exists(self.sock):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("episode-index daemon did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)


# ── Per-test world ───────────────────────────────────────────────────

class World:
    """Temp HOME + daemon + id-scoped cleanup for one test."""

    def __init__(self):
        self.u = _uid()
        self.home = tempfile.mkdtemp(prefix="rooms-feed-state-home-")
        self.daemon = _Daemon(self.home)
        self.ids = []          # every graph node this test created
        self.dirs = [self.home]

    # graph entities
    def agent(self, label):
        r = json.loads(server.ActorCreate(kind="agent", name=f"wg{label}-{self.u}"))
        assert "error" not in r, r
        self.ids.append(r["id"])
        return r["id"]

    def room(self, label, parent=None, members=(), kind="room"):
        types = ["org:Organization", "memory:Room"] if kind == "room" else ["org:Organization"]
        doc = {"@type": types, "name": f"wg{label}-{self.u}",
               "description": f"rooms feed state test room {label}"}
        if parent:
            doc["org:subOrganizationOf"] = parent
        if members:
            doc["org:hasMember"] = list(members)
        r = json.loads(server.CreateEntity(json.dumps(doc)))
        assert "error" not in r, r
        self.ids.append(r["id"])
        if r.get("opening_episode"):
            self.ids.append(r["opening_episode"])
        return r["id"]

    def run_dir(self, agent_iri, session="new"):
        """Agent run directory: agent-iri file (design §6) + session-id file
        (USI v10.1). session="new" writes a fresh distinct id; None writes none."""
        cwd = tempfile.mkdtemp(prefix="rooms-feed-state-cwd-")
        self.dirs.append(cwd)
        if agent_iri:
            sd = os.path.join(cwd, rooms.ROOMS_STATE_DIR)
            os.mkdir(sd, 0o700)
            p = os.path.join(sd, "agent-iri")
            with open(p, "w") as f:
                f.write("actor/" + _short(agent_iri) + "\n")
            os.chmod(p, 0o600)
        if session == "new":
            session = _new_session()
        if session is not None:
            self.set_session(cwd, session)
        return cwd

    @staticmethod
    def set_session(cwd, session):
        """Write the launcher's session file (short id 's-<hex>')."""
        session_identity.write_session_file(cwd, f"session/{session}")

    def post(self, poster_cwd, room, text):
        """A real RoomPost by the agent whose run directory is poster_cwd."""
        old = os.getcwd()
        os.chdir(poster_cwd)
        # In-process call: the graph caches one session per process, so pin
        # the poster's own session for this post (USI v10.1).
        graph.pin_session_id(session_identity.read_session_id(poster_cwd))
        try:
            r = json.loads(server.RoomPost(room=room, text=text))
        finally:
            graph.pin_session_id(None)
            os.chdir(old)
        assert "error" not in r, r
        self.ids.append(r["id"])
        return r["id"]

    # hook
    def env(self, extra=None):
        env = os.environ.copy()
        env.update({
            "HOME": self.home,
            # _path_guard only fills unset paths; telemetry_records() reads HOME.
            "NEPTUNE_MEMORY_TELEMETRY_DIR": os.path.join(
                self.home, ".local", "share", "neptune-memory", "telemetry"),
            "NEPTUNE_GRAPH_ID": _GID,
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": _EP,
            "NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
            "NEPTUNE_MEMORY_AGENT": AGENT_DIR_NAME,
            "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": self.daemon.sock,
            "NEPTUNE_MEMORY_EPISODE_INDEX_PATH": self.daemon.idx,
            "PYTHONPATH": PROJECT_DIR,
            # test/_path_guard.py only fills unset paths; telemetry_records()
            # reads this HOME.
            "NEPTUNE_MEMORY_TELEMETRY_DIR": os.path.join(
                self.home, ".local", "share", "neptune-memory", "telemetry"),
        })
        env.update(extra or {})
        return env

    def _hook_cmd(self, cwd):
        payload = json.dumps({"hook_event_name": "userPromptSubmit", "cwd": cwd,
                              "prompt": f"rooms feed state turn {_uid()}"})
        return [sys.executable, HOOK], payload

    def turn(self, cwd):
        cmd, payload = self._hook_cmd(cwd)
        r = subprocess.run(cmd, input=payload, capture_output=True, text=True,
                           cwd=cwd, env=self.env(), timeout=120)
        return r

    def spawn_turn(self, cwd):
        cmd, payload = self._hook_cmd(cwd)
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, cwd=cwd, env=self.env())
        return p, payload

    def telemetry_records(self):
        recs = []
        for root, _d, files in os.walk(self.home):
            for fn in files:
                if fn.endswith(".jsonl"):
                    with open(os.path.join(root, fn)) as f:
                        for line in f:
                            try:
                                recs.append(json.loads(line))
                            except json.JSONDecodeError:
                                pass
        return recs

    def close(self):
        for nid in reversed(self.ids):
            try:
                _q("MATCH (n {id: $id}) DETACH DELETE n", {"id": nid})
            except Exception as exc:  # cleanup must not mask the test result
                print(f"    cleanup {nid}: {exc}")
        self.daemon.stop()
        for d in self.dirs:
            shutil.rmtree(d, ignore_errors=True)


def head_of(room):
    rows = _q(f"MATCH (r {{id: $id}})-[:`{CHAIN_HEAD}`]->(h) RETURN h.id AS h", {"id": room})
    return rows[0]["h"] if rows else None


def read_state(cwd):
    with open(os.path.join(cwd, STATE_REL)) as f:
        return json.load(f)


def cursor_for(state, room):
    """The state's cursor for room, whatever id form the key uses."""
    for k, v in (state.get("cursors") or {}).items():
        if _short(k) == _short(room):
            return v
    return None


def feed_lines(out):
    """The feed's lines inside the steering block: room headers and the
    post / 'more posts' lines that follow them."""
    lines, inside = [], False
    for ln in out.splitlines():
        if ln.startswith("Room "):
            inside = True
            lines.append(ln)
        elif inside and ln.startswith("- "):
            lines.append(ln)
        else:
            inside = False
    return lines


def shown_ids(out, ids):
    """Which of ids appear as rendered posts in out."""
    fl = "\n".join(feed_lines(out))
    return {i for i in ids if f" {_short(i)}:" in fl or f"/{_short(i)}:" in fl}


def assert_ok(r, what):
    assert r.returncode == 0, f"{what}: exit {r.returncode}\nstdout:{r.stdout}\nstderr:{r.stderr}"


def basic_world(w):
    """Fixture subset: Top > Engine > Scaling; Lone; A in Scaling; B in
    Scaling and Lone (rooms-test-spec.md §Fixture)."""
    A = w.agent("A")
    B = w.agent("B")
    top = w.room("Top")
    engine = w.room("Engine", parent=top)
    scaling = w.room("Scaling", parent=engine, members=[A, B])
    lone = w.room("Lone", members=[B])
    a_cwd = w.run_dir(A)
    b_cwd = w.run_dir(B)
    return dict(A=A, B=B, top=top, engine=engine, scaling=scaling, lone=lone,
                a_cwd=a_cwd, b_cwd=b_cwd)


print("test_rooms_feed_state.py — T18, T19, T22, T23")


# ══ T18: posts around a turn ═════════════════════════════════════════

@test("T18 hook calls the same rooms.feed_read / feed_save the test splits", preamble=False)
def t18_same_functions():
    # T18 / §Harness: "call the feed's read and save functions in
    # neptune_memory/rooms.py directly (the same functions the hook calls)"
    src = open(HOOK).read()
    assert re.search(r"from neptune_memory\.rooms import [^\n]*\bfeed_read\b", src), \
        "hook does not import rooms.feed_read"
    assert re.search(r"from neptune_memory\.rooms import [^\n]*\bfeed_save\b", src), \
        "hook does not import rooms.feed_save"
    # The hook passes its state folder: NEPTUNE_MEMORY_PROJECT_DIR (Claude
    # Code's project root) when set, else the input cwd (kiro-cli).
    assert re.search(r"\bfeed_read\(state_root, self_iri\)", src), "hook does not call feed_read"
    assert re.search(r"\bfeed_save\(state_root, ", src), "hook does not call feed_save"
    # The hook runs with PYTHONPATH=PROJECT_DIR, so it imports this same module file.
    assert os.path.realpath(rooms.__file__) == os.path.realpath(
        os.path.join(PROJECT_DIR, "neptune_memory", "rooms.py")), rooms.__file__


@test("T18 post between feed_read and feed_save: not this turn, next turn, not after", preamble=False)
def t18_split_read_save():
    w = World()
    try:
        f = basic_world(w)
        r = w.turn(f["a_cwd"])                      # first turn: cursors = heads
        assert_ok(r, "turn 1")
        sess = read_state(f["a_cwd"])["session_id"]

        # T18: "A post appended after rooms read the heads but before it saved
        # the cursors (split read/save, harness): not shown in that turn,
        # shown on the next, and not again after that."
        rendering, heads = rooms.feed_read(f["a_cwd"], "actor/" + _short(f["A"]))
        head_read = heads.get(f["scaling"]) or next(
            v for k, v in heads.items() if _short(k) == _short(f["scaling"]))
        mid = w.post(f["b_cwd"], f["scaling"], f"mid-turn post {w.u}")
        assert head_of(f["scaling"]) == mid      # the post is now the head
        rooms.feed_save(f["a_cwd"], sess, heads)

        assert _short(mid) not in rendering, rendering
        # §4.3 step 8: cursor = the head that was READ, not re-read at save.
        st = read_state(f["a_cwd"])
        assert cursor_for(st, f["scaling"]) == head_read, (st, head_read)
        assert cursor_for(st, f["scaling"]) != mid, st

        r2 = w.turn(f["a_cwd"])
        assert_ok(r2, "turn 2")
        assert shown_ids(r2.stdout, [mid]) == {mid}, r2.stdout
        assert cursor_for(read_state(f["a_cwd"]), f["scaling"]) == mid

        r3 = w.turn(f["a_cwd"])
        assert_ok(r3, "turn 3")
        assert shown_ids(r3.stdout, [mid]) == set(), r3.stdout
    finally:
        w.close()


@test("T18 post immediately after a turn is shown on the next turn", preamble=False)
def t18_post_after_turn():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        # T18: "A post made immediately after a turn: shown on the next turn."
        p = w.post(f["b_cwd"], f["scaling"], f"right after turn {w.u}")
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        assert shown_ids(r.stdout, [p]) == {p}, r.stdout
        assert f"right after turn {w.u}" in r.stdout, r.stdout
    finally:
        w.close()


@test("T18b unreadable session-id mid-session: posts since the last turn are still shown", preamble=False)
def t18b_unreadable_session():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        p = w.post(f["b_cwd"], f["scaling"], f"session file unreadable {w.u}")
        # The session-id file becomes unreadable (a symlink: opened O_NOFOLLOW).
        sid = str(session_identity.session_file(f["a_cwd"]))
        os.replace(sid, sid + ".real")
        os.symlink(sid + ".real", sid)
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        # AutoSDE ses-ad80dcd435ed: an unreadable id is not a new session.
        assert shown_ids(r.stdout, [p]) == {p}, r.stdout
    finally:
        w.close()


# ══ T19: nothing to show ═════════════════════════════════════════════

@test("T19 C (no rooms) and A with no new posts: no feed lines, exit 0", preamble=False)
def t19_nothing():
    w = World()
    try:
        f = basic_world(w)
        C = w.agent("C")
        c_cwd = w.run_dir(C)
        # T19: "C (no rooms) and A with no new posts: no feed lines, exit 0."
        rc = w.turn(c_cwd)
        assert_ok(rc, "C turn")
        assert feed_lines(rc.stdout) == [], rc.stdout
        assert not os.path.exists(os.path.join(c_cwd, STATE_REL))  # nothing to save

        assert_ok(w.turn(f["a_cwd"]), "A turn 1")
        ra = w.turn(f["a_cwd"])
        assert_ok(ra, "A turn 2")
        assert feed_lines(ra.stdout) == [], ra.stdout
        for room in (f["scaling"], f["engine"], f["top"]):
            assert _short(room) not in ra.stdout, ra.stdout
    finally:
        w.close()


@test("T19 E (no agent-iri): no feed lines, exit 0, room_feed=skipped_unknown_identity", preamble=False)
def t19_unknown_identity():
    w = World()
    try:
        f = basic_world(w)
        w.post(f["b_cwd"], f["scaling"], f"visible to members only {w.u}")
        e_cwd = w.run_dir(None)
        # T19: "E: no feed lines, exit 0, HookExecution telemetry has
        # room_feed=skipped_unknown_identity."  (§4.3 step 1)
        r = w.turn(e_cwd)
        assert_ok(r, "E turn")
        assert feed_lines(r.stdout) == [], r.stdout
        assert not os.path.exists(os.path.join(e_cwd, STATE_REL))
        hook_recs = [x for x in w.telemetry_records()
                     if "HookExecution" in json.dumps(x)]
        assert hook_recs, "no HookExecution telemetry record in the test HOME"
        assert any(x.get("room_feed") == "skipped_unknown_identity" for x in hook_recs), hook_recs
    finally:
        w.close()


# ══ T22: membership changes ══════════════════════════════════════════

@test("T22 A removed from Scaling: no Scaling posts, Scaling cursor dropped", preamble=False)
def t22_removed():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        assert cursor_for(read_state(f["a_cwd"]), f["scaling"]) is not None
        p = w.post(f["b_cwd"], f["scaling"], f"after removal {w.u}")
        json.loads(server.ActorRemoveMember(organization=f["scaling"], member=f["A"]))
        # T22: "A removed from Scaling: the next turn shows no Scaling posts,
        # and Scaling's cursor is gone from the feed state."
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        assert shown_ids(r.stdout, [p]) == set(), r.stdout
        assert _short(f["scaling"]) not in "\n".join(feed_lines(r.stdout))
        st = read_state(f["a_cwd"])
        assert cursor_for(st, f["scaling"]) is None, f"Scaling cursor still in state: {st}"
    finally:
        w.close()


@test("T22 A added to Lone after first turn: Lone's 3 posts shown (walked from head)", preamble=False)
def t22_added():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        assert cursor_for(read_state(f["a_cwd"]), f["lone"]) is None
        posts = [w.post(f["b_cwd"], f["lone"], f"lone post {i} {w.u}") for i in range(3)]
        json.loads(server.ActorAddMember(organization=f["lone"], member=f["A"]))
        # T22: "A added to Lone after its first turn, Lone has 3 posts: the
        # next turn shows them (walked from the head with the limit)."
        # Lone's chain is opening episode + 3 posts: 4 <= ROOM_FEED_MAX_POSTS,
        # so the walk reaches the chain start and no "more posts" line appears.
        assert rooms.ROOM_FEED_MAX_POSTS >= 4
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        assert shown_ids(r.stdout, posts) == set(posts), r.stdout
        fl = feed_lines(r.stdout)
        order = [next(i for i, ln in enumerate(fl) if _short(p) in ln) for p in posts]
        assert order == sorted(order), fl          # oldest first
        assert not any("More posts" in ln and _short(f["lone"]) in ln for ln in fl), fl
        assert cursor_for(read_state(f["a_cwd"]), f["lone"]) == posts[-1] == head_of(f["lone"])
    finally:
        w.close()


@test("T22 Scaling deleted: no Scaling line, hook does not fail", preamble=False)
def t22_room_deleted():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        w.post(f["b_cwd"], f["scaling"], f"before delete {w.u}")
        e = w.post(f["b_cwd"], f["engine"], f"engine still here {w.u}")
        _q("MATCH (n {id: $id}) DETACH DELETE n", {"id": f["scaling"]})
        # T22: "Scaling deleted: the next turn shows no Scaling line and does
        # not fail."
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        assert _short(f["scaling"]) not in r.stdout, r.stdout
        assert "room feed failed" not in r.stderr, r.stderr
        assert shown_ids(r.stdout, [e]) == set()   # A reached Engine only via Scaling
    finally:
        w.close()


@test("T22 cursor post deleted: newer posts shown (up to the limit), no failure", preamble=False)
def t22_cursor_deleted():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        p1 = w.post(f["b_cwd"], f["scaling"], f"cursor post {w.u}")
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        assert cursor_for(read_state(f["a_cwd"]), f["scaling"]) == p1
        newer = [w.post(f["b_cwd"], f["scaling"], f"newer {i} {w.u}") for i in range(2)]
        _q("MATCH (n {id: $id}) DETACH DELETE n", {"id": p1})
        # T22: "The post a cursor points at is deleted: the next turn shows
        # the newer posts (up to the limit) and does not fail."
        r3 = w.turn(f["a_cwd"])
        assert_ok(r3, "turn 3")
        assert "room feed failed" not in r3.stderr, r3.stderr
        assert shown_ids(r3.stdout, newer) == set(newer), r3.stdout
        assert cursor_for(read_state(f["a_cwd"]), f["scaling"]) == newer[-1]
    finally:
        w.close()


# ══ T23: state ═══════════════════════════════════════════════════════

@test("T23 state: session id + one cursor per room == head; path, 0600, nothing under neptune-memory/", preamble=False)
def t23_state_shape():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        w.post(f["b_cwd"], f["scaling"], f"advance {w.u}")
        assert_ok(w.turn(f["a_cwd"]), "turn 2")
        # T23: "After a turn, the feed state holds the session id and one
        # cursor per room equal to that room's head. The file is
        # {cwd}/neptune-memory-state/room-feed-state.json, 0600, and nothing
        # rooms-related is written under {cwd}/neptune-memory/."
        path = os.path.join(f["a_cwd"], "neptune-memory-state", "room-feed-state.json")
        assert rooms.ROOMS_STATE_DIR == "neptune-memory-state"
        st_mode = os.lstat(path).st_mode
        assert stat.S_ISREG(st_mode) and stat.S_IMODE(st_mode) == 0o600, oct(st_mode)
        st = read_state(f["a_cwd"])
        expected = session_identity.read_session_id(f["a_cwd"])
        assert expected is not None, "fixture wrote no session file"
        assert st["session_id"] == expected, st
        my_rooms = {f["scaling"], f["engine"], f["top"]}
        assert {_short(k) for k in st["cursors"]} == {_short(x) for x in my_rooms}, st
        for room in my_rooms:
            assert cursor_for(st, room) == head_of(room), (room, st)
        # The hook's per-agent dir (USI v10.1: neptune-memory-state/<agent>/)
        # holds no feed state.
        nm = os.path.join(f["a_cwd"], session_identity.STATE_DIR_NAME, AGENT_DIR_NAME)
        for root, dirs, files in os.walk(nm):
            for name in dirs + files:
                assert not re.search(r"room|feed|agent-iri|cursor", name, re.I), \
                    os.path.join(root, name)
                if name in files and os.path.isfile(os.path.join(root, name)):
                    with open(os.path.join(root, name), "rb") as fh:
                        body = fh.read()
                    assert b"cursors" not in body, os.path.join(root, name)
    finally:
        w.close()


@test("T23 two concurrent hooks for one session: NoLoss over three renderings", preamble=False)
def t23_concurrent():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        p1 = w.post(f["b_cwd"], f["scaling"], f"p1 {w.u}")
        p2 = w.post(f["b_cwd"], f["scaling"], f"p2 {w.u}")
        # T23: "Two hook processes for the same session run concurrently after
        # posts p1 and p2: each may render them; afterwards a third turn shows
        # neither, and no post made before or during the two runs is missing
        # from all three renderings."  (RoomFeed.tla NoLoss; §5 no lock)
        procs = [w.spawn_turn(f["a_cwd"]) for _ in range(2)]
        outs = [None, None]

        def _drive(i):
            p, payload = procs[i]
            outs[i] = p.communicate(payload, timeout=120) + (None,)
        ts = [threading.Thread(target=_drive, args=(i,)) for i in range(2)]
        for t in ts:
            t.start()
        p3 = w.post(f["b_cwd"], f["scaling"], f"p3 during {w.u}")   # during the runs
        for t in ts:
            t.join(timeout=150)
        for i, (p, _pl) in enumerate(procs):
            assert p.returncode == 0, (i, outs[i])
        r3 = w.turn(f["a_cwd"])
        assert_ok(r3, "third turn")
        renders = [outs[0][0], outs[1][0], r3.stdout]
        assert shown_ids(r3.stdout, [p1, p2]) == set(), r3.stdout
        union = set()
        for out in renders:
            union |= shown_ids(out, [p1, p2, p3])
        assert union == {p1, p2, p3}, f"lost posts: {({p1, p2, p3} - union)}"
        # Each saved cursor is a head its writer read (never past the real head).
        st = read_state(f["a_cwd"])
        assert cursor_for(st, f["scaling"]) in (p2, p3), st
    finally:
        w.close()


@test("T23 corrupt state file: first turn, exit 0", preamble=False)
def t23_corrupt():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        p = w.post(f["b_cwd"], f["scaling"], f"hidden by first turn {w.u}")
        with open(os.path.join(f["a_cwd"], STATE_REL), "w") as fh:
            fh.write("{not json")
        # T23: "A corrupt feed state file: the hook treats it as a first turn
        # and exits 0."  (§4.3 step 4: name, IRI and search call; no posts)
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        assert shown_ids(r.stdout, [p]) == set(), r.stdout
        fl = feed_lines(r.stdout)
        hdr = [ln for ln in fl if _short(f["scaling"]) in ln]
        assert hdr and "GraphSearch(\"\", types=[\"Episode\"]" in hdr[0], fl
        st = read_state(f["a_cwd"])                       # rewritten, valid
        assert cursor_for(st, f["scaling"]) == p == head_of(f["scaling"]), st
    finally:
        w.close()


@test("T23 valid-JSON non-dict state (array; non-dict cursors): first turn, exit 0", preamble=False)
def t23_non_dict_state():
    # AutoSDE round 11: a JSON array (or a dict whose cursors is not a dict)
    # is corrupt state and MUST be treated as a first turn, not an error.
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        good = read_state(f["a_cwd"])
        for bad in (json.dumps([good]),
                    json.dumps({**good, "cursors": [1, 2]})):
            p = w.post(f["b_cwd"], f["scaling"], f"hidden by first turn {w.u} {len(bad)}")
            with open(os.path.join(f["a_cwd"], STATE_REL), "w") as fh:
                fh.write(bad)
            r = w.turn(f["a_cwd"])
            assert_ok(r, f"turn with state {bad[:40]!r}")
            assert shown_ids(r.stdout, [p]) == set(), r.stdout
            fl = feed_lines(r.stdout)
            hdr = [ln for ln in fl if _short(f["scaling"]) in ln]
            assert hdr and "GraphSearch(\"\", types=[\"Episode\"]" in hdr[0], fl
            st = read_state(f["a_cwd"])
            assert cursor_for(st, f["scaling"]) == p == head_of(f["scaling"]), st
    finally:
        w.close()


@test("T23 symlinked state file is not followed; target bytes+mtime unchanged; exit 0", preamble=False)
def t23_symlink():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        good = read_state(f["a_cwd"])
        p = w.post(f["b_cwd"], f["scaling"], f"symlink bait {w.u}")
        # Target holds a VALID state for this session, so following it would
        # render p as a later turn; not following it means a first turn.
        tdir = tempfile.mkdtemp(prefix="rooms-feed-state-target-")
        w.dirs.append(tdir)
        target = os.path.join(tdir, "victim.json")
        with open(target, "w") as fh:
            json.dump(good, fh)
        os.utime(target, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
        before_bytes = open(target, "rb").read()
        before_mtime = os.stat(target).st_mtime_ns
        state_path = os.path.join(f["a_cwd"], STATE_REL)
        os.unlink(state_path)
        os.symlink(target, state_path)
        # T23: "A symlinked feed state file: the hook does not follow it and
        # exits 0."  (§5 O_NOFOLLOW; os.replace replaces the link itself)
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        assert open(target, "rb").read() == before_bytes
        assert os.stat(target).st_mtime_ns == before_mtime
        assert shown_ids(r.stdout, [p]) == set(), r.stdout   # read did not follow
        st = os.lstat(state_path)
        assert not stat.S_ISLNK(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
    finally:
        w.close()


@test("T23 new session id in the session-id file: next turn is a first turn", preamble=False)
def t23_new_session():
    w = World()
    try:
        f = basic_world(w)
        assert_ok(w.turn(f["a_cwd"]), "turn 1")
        p = w.post(f["b_cwd"], f["scaling"], f"older than new session {w.u}")
        sess2 = _new_session()
        w.set_session(f["a_cwd"], sess2)
        # T23: "A new session id in the session-id file: the next turn is a
        # first turn."  (§4.3 step 4)
        r = w.turn(f["a_cwd"])
        assert_ok(r, "turn 2")
        assert shown_ids(r.stdout, [p]) == set(), r.stdout
        hdr = [ln for ln in feed_lines(r.stdout) if _short(f["scaling"]) in ln]
        assert hdr and "Search: GraphSearch" in hdr[0], r.stdout
        st = read_state(f["a_cwd"])
        assert st["session_id"] == sess2, st
        assert cursor_for(st, f["scaling"]) == p == head_of(f["scaling"]), st
    finally:
        w.close()


@test("W32 fresh cwd, no session-id on turn 1: post before turn 2 is shown on turn 2", preamble=False)
def w32_null_session_first_turn():
    # Live defect: the session-id file is written by the stop
    # hook, so a fresh agent's first userPromptSubmit has no session id and
    # saves session_id=null.  Turn 2 (file now present) must walk from the
    # saved cursors, not treat itself as another first turn (§4.3 step 4).
    w = World()
    try:
        f = basic_world(w)
        a_cwd = w.run_dir(f["A"], session=None)
        assert not os.path.exists(session_identity.session_file(a_cwd))
        r1 = w.turn(a_cwd)
        assert_ok(r1, "turn 1")
        st1 = read_state(a_cwd)
        assert st1["session_id"] is None, st1
        p = w.post(f["b_cwd"], f["scaling"], f"between turn 1 and 2 {w.u}")
        fresh = _new_session()
        w.set_session(a_cwd, fresh)   # the session file appears after turn 1
        r2 = w.turn(a_cwd)
        assert_ok(r2, "turn 2")
        assert shown_ids(r2.stdout, [p]) == {p}, r2.stdout
        assert f"between turn 1 and 2 {w.u}" in r2.stdout, r2.stdout
        st2 = read_state(a_cwd)
        assert st2["session_id"] == fresh, st2
        assert cursor_for(st2, f["scaling"]) == p, st2
    finally:
        w.close()


shutil.rmtree(_MODULE_HOME, ignore_errors=True)
print(f"\n  Results: {harness._counts['pass']} passed, {harness._counts['fail']} failed")
sys.exit(1 if harness._counts["fail"] else 0)
