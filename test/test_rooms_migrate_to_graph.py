#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rooms — bin/rooms-migrate-to-graph.

Before 2.42.2 RoomPost wrote room posts to local room files under
ROOM_RUN_ROOT when episode storage was local. bin/rooms-migrate-to-graph
copies them into the graph, keeping each post's id, author, session and
created time, and stitches them into the room's graph chain in posting-time
order (ties by id), between the graph posts already there, with guarded
splice transactions of at most rooms_migrate.SPLICE_MAX posts.

Spec: features/rooms/rooms-test-spec.md "Migration to the graph" (T25-T34).
Design: features/rooms/rooms-design.md §3.7; neptune_memory/rooms_migrate.py.

Harness (spec §Harness): every scenario has its own temp HOME (episode dir,
ROOM_RUN_ROOT, telemetry, a real episode-index daemon). Local room posts
are planted by a real subprocess that calls neptune_memory.episodes.
episode_write on the room run directory with the record fields the
pre-2.42.2 RoomPost wrote (origin/mainline server.py RoomPost local_doc).
episode_write always writes to today's UTC date directory
(episodes._resolve_dir uses datetime.now) and takes no clock, so posts
"written yesterday" are planted with the same real call and their date
directory is then renamed to yesterday's date: the files, names, modes and
layout are exactly what episode_write produced; only the directory name
differs. bin/rooms-migrate-to-graph runs as a real subprocess with the
scenario's HOME. Feed checks run hooks/userPromptSubmit as kiro-cli runs
it. RoomPost runs in a subprocess whose cwd is the poster's run directory.

No mocks. preamble=False: the container is shared, the graph is never
cleared; cleanup deletes only ids this file created, by id.
"""
import datetime as _dt
import glob
import json
import os
import random
import re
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
# must not leak into test processes.
for _k in ("NEPTUNE_TASK_ID", "NEPTUNE_MEMORY_SESSION_ID",
           "NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_AWS_PROFILE"):
    os.environ.pop(_k, None)

from harness import test, _counts  # noqa: E402  (harness re-checks the guard)
import neptune_memory.graph as G  # noqa: E402
import neptune_memory.server as S  # noqa: E402
from neptune_memory import session_identity  # noqa: E402
from neptune_memory.vocab import (  # noqa: E402
    AS_AUDIENCE, DCTERMS_CREATED, DCTERMS_IS_PART_OF, MEMORY_CHAIN_HEAD,
    MEMORY_EPISODE, MEMORY_PRECEDED_BY, PROV_ATTRIBUTED_TO, PROV_GENERATED_BY,
)
from neptune_memory.rooms_migrate import SPLICE_MAX  # noqa: E402

ENDPOINT = _EP
HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")
MIGRATE = os.path.join(PROJECT_DIR, "bin", "rooms-migrate-to-graph")
AGENT_NAME = "rooms-migrate"            # NEPTUNE_MEMORY_AGENT for hook/session-id
USER_LOGIN = "rooms-migrate-user"       # pins the episode dir's user component
REAL_HOME = os.path.expanduser("~")
_CREATED: list[str] = []                # ids to delete (id-scoped cleanup)


# ── Helpers ───────────────────────────────────────────────────────────

def _q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _uid():
    return uuid.uuid4().hex[:8]


def _short(iri):
    return iri.rsplit("/", 1)[-1]


def _iso(t):
    """The pre-2.42.2 RoomPost created format (graph._now)."""
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _ts(v):
    """Parse a created value from either store to an aware datetime (ms)."""
    s = str(v).strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # fromisoformat takes at most 6 fractional digits.
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    t = _dt.datetime.fromisoformat(s)
    if t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    return t.replace(microsecond=t.microsecond // 1000 * 1000)


def _now():
    return _dt.datetime.now(_dt.timezone.utc)


class Home:
    """Temp HOME with a real episode-index daemon (spec §Harness)."""

    def __init__(self):
        self.path = tempfile.mkdtemp(prefix="rooms-migrate-")
        self.sock = os.path.join(self.path, "ei", "episode-index.sock")
        self.index = os.path.join(self.path, "ei", "index")
        os.makedirs(self.index, mode=0o700)
        self.room_root = os.path.join(self.path, ".local", "share", "neptune-memory", "rooms")
        # The operator path (USI v10.1): the migrator runs from a directory
        # with no session-id file, so it is a non-agent process with no session.
        assert session_identity.read_session_id(self.path) is None
        self.daemon = None
        self.start_daemon()

    def env(self, session=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("XDG_RUNTIME_DIR", "NEPTUNE_TASK_ID",
                            "NEPTUNE_MEMORY_EPISODE_STORAGE",
                            "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_SCOPE_ID",
                            "NEPTUNE_MEMORY_AWS_PROFILE", "NEPTUNE_MEMORY_EPISODE_DIR")}
        env.update({
            "HOME": self.path,
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": ENDPOINT,
            "AWS_DEFAULT_REGION": "us-east-1",
            "NEPTUNE_MEMORY_S3_BUCKET": "neptune-memory-local",
            "NEPTUNE_MEMORY_USER_LOGIN": USER_LOGIN,
            "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": self.sock,
            "NEPTUNE_MEMORY_EPISODE_INDEX_PATH": self.index,
            "NEPTUNE_MEMORY_TELEMETRY_DIR": os.path.join(
                self.path, ".local", "share", "neptune-memory", "telemetry"),
            "NEPTUNE_MEMORY_AGENT": AGENT_NAME,
            "PYTHONPATH": PROJECT_DIR,
        })
        for f, name in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"),
                        ("AWS_CONFIG_FILE", "config")):
            p = os.path.join(REAL_HOME, ".aws", name)
            if f not in env and os.path.isfile(p):
                env[f] = p
        # USI v10.1: no session env var; each process reads its cwd's
        # neptune-memory-state/session-id (written in __init__ / Agent).
        return env

    def start_daemon(self):
        # stderr to a file: an undrained PIPE can fill and hang the daemon.
        self.log = os.path.join(self.path, "ei", "daemon.log")
        self._logf = open(self.log, "wb")
        self.daemon = subprocess.Popen(
            [sys.executable, "-m", "neptune_memory.episode_index"],
            cwd=self.path, env=self.env(),
            stdout=subprocess.DEVNULL, stderr=self._logf)
        for _ in range(200):
            if os.path.exists(self.sock):
                return
            if self.daemon.poll() is not None:
                with open(self.log, "rb") as fh:
                    raise AssertionError(f"daemon exited: {fh.read().decode()[-500:]}")
            time.sleep(0.05)
        raise AssertionError("episode-index daemon did not create its socket in 10 s")

    def plant(self, room_sid, records, yesterday=False):
        """Write local room records as the pre-2.42.2 RoomPost did: the room
        run directory {ROOM_RUN_ROOT}/ORG-x (0700) and episode_write(doc,
        cwd=run_dir, session_id=ORG-x), in a real subprocess with this HOME,
        in list order (file order). yesterday=True then renames the date
        directory episode_write used to the previous UTC date (module
        docstring); plant yesterday's records before any of today's."""
        code = (
            "import json,os,sys\n"
            "from neptune_memory.rooms import ROOM_RUN_ROOT\n"
            "from neptune_memory.episodes import episode_write\n"
            "a=json.load(sys.stdin)\n"
            "d=os.path.join(ROOM_RUN_ROOT,a['sid'])\n"
            "os.makedirs(d,mode=0o700,exist_ok=True)\n"
            "for r in a['records']:\n"
            "    episode_write(r,cwd=d,session_id=a['sid'])\n"
            "print('PLANTED',len(a['records']))\n")
        p = subprocess.run([sys.executable, "-c", code], cwd=self.path, env=self.env(),
                           input=json.dumps({"sid": room_sid, "records": records}),
                           capture_output=True, text=True, timeout=120)
        assert p.returncode == 0 and f"PLANTED {len(records)}" in p.stdout, (
            f"plant rc={p.returncode}: {p.stdout} {p.stderr[-800:]}")
        files = glob.glob(os.path.join(self.path, ".local", "share", "neptune-memory",
                                       "episodes", "**", f"{room_sid}_{room_sid}.jsonl"),
                          recursive=True)
        assert files, f"no room file for {room_sid}"
        if not yesterday:
            return
        assert len(files) == 1, files
        date_dir = os.path.dirname(files[0])
        assert os.listdir(date_dir) == [os.path.basename(files[0])], (
            f"yesterday's records must be planted first: {os.listdir(date_dir)}")
        day = _dt.date.fromisoformat(os.path.basename(date_dir))
        prev = os.path.join(os.path.dirname(date_dir),
                            (day - _dt.timedelta(days=1)).isoformat())
        assert not os.path.exists(prev), prev
        os.rename(date_dir, prev)

    def migrate(self, *args):
        """Run bin/rooms-migrate-to-graph; returns (rc, stdout)."""
        p = subprocess.run([sys.executable, MIGRATE, *args], cwd=self.path, env=self.env(),
                           capture_output=True, text=True, timeout=600)
        print(f"    [rooms-migrate-to-graph {' '.join(args)} rc={p.returncode}]\n"
              f"    stdout: {p.stdout!r}\n    stderr: {p.stderr[-1500:]!r}")
        return p.returncode, p.stdout

    def close(self):
        if self.daemon and self.daemon.poll() is None:
            self.daemon.send_signal(signal.SIGTERM)
            try:
                self.daemon.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
                self.daemon.wait()
        if getattr(self, "_logf", None):
            self._logf.close()
        shutil.rmtree(self.path, ignore_errors=True)


class Agent:
    """A SoftwareAgent with its own run directory (spec §Harness Identity)."""

    def __init__(self, home, label):
        self.home = home
        self.name = f"rmg-{label}-{_uid()}"
        r = json.loads(S.ActorCreate(kind="agent", name=self.name))
        self.iri = S._resolve_id(r["id"])
        _CREATED.append(self.iri)
        self.short = _short(self.iri)
        self.run = os.path.join(home.path, "run", self.name)
        st = os.path.join(self.run, "neptune-memory-state")
        os.makedirs(st, mode=0o700)
        fd = os.open(os.path.join(st, "agent-iri"),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, f"actor/{self.short}\n".encode())
        os.close(fd)
        self.session = f"s-{uuid.uuid4().hex[:12]}"
        self.session_iri = S._resolve_id(f"session/{self.session}")
        _CREATED.append(self.session_iri)
        # USI v10.1: the run dir's session-id file is the only session source.
        session_identity.write_session_file(self.run, f"session/{self.session}")

    def post(self, room_iri, text):
        """Real RoomPost in a subprocess whose cwd is this agent's run dir."""
        code = ("import json,sys;import neptune_memory.server as S;"
                "a=json.load(sys.stdin);"
                "print('RESULT '+S.RoomPost(room=a['room'], text=a['text']))")
        p = subprocess.run([sys.executable, "-c", code], cwd=self.run,
                           env=self.home.env(self.session),
                           input=json.dumps({"room": room_iri, "text": text}),
                           capture_output=True, text=True, timeout=120)
        lines = [ln for ln in p.stdout.splitlines() if ln.startswith("RESULT ")]
        assert lines, f"RoomPost produced no result (rc={p.returncode}): {p.stderr[-800:]}"
        res = json.loads(lines[-1][len("RESULT "):])
        assert "error" not in res, res
        _CREATED.append(S._resolve_id(res["id"]))
        return S._resolve_id(res["id"])

    def turn(self):
        """Run hooks/userPromptSubmit as kiro-cli does; returns stdout."""
        p = subprocess.run([sys.executable, HOOK], cwd=self.run,
                           env=self.home.env(self.session),
                           input=json.dumps({"hook_event_name": "userPromptSubmit",
                                             "cwd": self.run, "prompt": "status?"}),
                           capture_output=True, text=True, timeout=60)
        print(f"    [hook {self.name} rc={p.returncode}]\n"
              f"    stdout: {p.stdout!r}\n    stderr: {p.stderr[-1500:]!r}")
        assert p.returncode == 0, p.stderr[-800:]
        return p.stdout

    def state_path(self):
        return os.path.join(self.run, "neptune-memory-state", "room-feed-state.json")


def _make_room(label, members):
    r = json.loads(S.CreateEntity(json.dumps({
        "@type": ["org:Organization", "memory:Room"],
        "name": f"rmg-{label}-{_uid()}",
        "description": f"migrate-to-graph test room {label}",
        "org:hasMember": [m.iri for m in members],
    })))
    assert "error" not in r, r
    room = S._resolve_id(r["id"])
    opening = S._resolve_id(r["opening_episode"])
    _CREATED.extend([room, opening])
    return room, opening


def _local_record(room, author_iri, session_iri, text, created):
    """One room record exactly as the pre-2.42.2 RoomPost local_doc."""
    eid = S._episode_id()
    _CREATED.append(eid)
    return {
        "@type": MEMORY_EPISODE, "@id": eid,
        "dcterms:created": _iso(created),
        "dcterms:description": text,
        "dcterms:abstract": text[:300],
        "as:audience": f"actor/{_short(room)}",
        "prov:wasAttributedTo": author_iri,
        "memory:session_id": session_iri,
        "memory:cwd_slug": _short(room),
    }


def _out(nid, etype):
    return [r["t"] for r in _q(f"MATCH (n {{id:$n}})-[:`{etype}`]->(t) RETURN t.id AS t",
                               {"n": nid})]


def _count(nid):
    return _q("MATCH (n {id:$n}) RETURN count(n) AS c", {"n": nid})[0]["c"]


def _created_of(nid):
    rows = _q(f"MATCH (n {{id:$n}}) RETURN n.`{DCTERMS_CREATED}` AS c", {"n": nid})
    return rows[0]["c"] if rows else None


def _chain(room, n=1000):
    """Ids on the room's graph chain, head first (explicit hops, no VLP)."""
    rows = _q(f"MATCH (r {{id:$id}})-[:`{MEMORY_CHAIN_HEAD}`]->(p) RETURN p.id AS id",
              {"id": room})
    ids = [rows[0]["id"]] if rows else []
    while ids and len(ids) < n:
        nxt = _q(f"MATCH (p {{id:$id}})-[:`{MEMORY_PRECEDED_BY}`]->(q) RETURN q.id AS id",
                 {"id": ids[-1]})
        if not nxt:
            break
        assert len(nxt) == 1, f"chain forks below {ids[-1]}: {nxt}"
        ids.append(nxt[0]["id"])
    return ids


def _shown(out, eid):
    sid = _short(eid)
    return sum(1 for ln in out.splitlines() if ln.startswith("- ") and f" {sid}:" in ln)


def _cleanup():
    ids = list(_CREATED)
    # Interactions written for the migrated/posted episodes (provenance).
    for eid in ids:
        try:
            ids += [r["i"] for r in _q(
                f"MATCH (n {{id:$id}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS i",
                {"id": eid})]
        except Exception:
            pass
    for eid in reversed(ids):
        try:
            _q("MATCH (n {id:$id}) DETACH DELETE n", {"id": eid})
        except Exception:
            pass
    _CREATED.clear()


def _assert_time_ordered(room, expected):
    """The room chain is exactly *expected* (a set of ids), one path, every
    post once, newest first by created (the migration's order)."""
    chain = _chain(room)
    assert len(chain) == len(set(chain)), f"post on the chain twice: {chain}"
    assert set(chain) == set(expected), (
        f"missing {set(expected) - set(chain)}, extra {set(chain) - set(expected)}")
    heads = _q(f"MATCH (r {{id:$id}})-[:`{MEMORY_CHAIN_HEAD}`]->(p) RETURN p.id AS id",
               {"id": room})
    assert len(heads) == 1, heads
    for eid in chain:
        inc = _q(f"MATCH (p)-[:`{MEMORY_PRECEDED_BY}`]->(e {{id:$e}}) RETURN p.id AS p",
                 {"e": eid})
        assert len(inc) <= 1, f"{eid} has {len(inc)} incoming precededBy: {inc}"
    # Non-increasing created along the chain. Ties are not checked: two live
    # RoomPosts in one millisecond keep their append (CAS) order, not id order.
    keyed = [(_ts(_created_of(e)), e) for e in chain]
    assert all(keyed[k][0] >= keyed[k + 1][0] for k in range(len(keyed) - 1)), (
        "chain not newest first by created:\n" + "\n".join(f"{t} {e}" for t, e in keyed))
    return chain


def _write_state_cursor(agent, cursor_key, cursor):
    """Set the saved cursor in the hook's state file, written as the hook
    writes it (O_EXCL temp file + os.replace)."""
    st = json.load(open(agent.state_path()))
    st["cursors"][cursor_key] = cursor
    tmp = agent.state_path() + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, json.dumps(st, separators=(",", ":")).encode())
    os.close(fd)
    os.replace(tmp, agent.state_path())


# ── T25-T29: dry run, apply, order across files/dates, re-apply, cursor ──

@test("T25-T29 rooms-migrate-to-graph: dry run, apply (fields, order by created over two "
      "date dirs), idempotent re-apply, saved cursor", preamble=False)
def _():
    home = Home()
    try:
        a, b, c = Agent(home, "A"), Agent(home, "B"), Agent(home, "C")
        room, opening = _make_room("main", [a, b, c])
        sid = _short(room)
        person = json.loads(S.ActorCreate(kind="person", name=f"rmg-P-{_uid()}",
                                          login=f"rmg{_uid()}"))
        person_iri = S._resolve_id(person["id"])
        _CREATED.append(person_iri)
        opening_t = _ts(_created_of(opening))
        base = max(_now(), opening_t) + _dt.timedelta(seconds=2)
        day_ago = _now() - _dt.timedelta(days=1)

        def rec(author, sess, t, text=None):
            return _local_record(room, author, sess, text or f"local post {t} {_uid()}", t)

        # Yesterday's file (planted first), NOT in time order: three posts
        # from yesterday plus one from a clock-skewed host newer than every
        # post in today's file. File order is not time order anywhere.
        yday = [rec(a.iri, a.session_iri, day_ago + _dt.timedelta(minutes=5)),
                rec(b.iri, b.session_iri, base + _dt.timedelta(seconds=11)),
                rec(a.iri, a.session_iri, day_ago + _dt.timedelta(minutes=1)),
                rec(b.iri, b.session_iri, day_ago + _dt.timedelta(minutes=3))]
        # Today's file, out of order; one post carries a secret in its
        # abstract and text; one is by a Person (not a SoftwareAgent).
        secret = "ksk_" + uuid.uuid4().hex[:16]
        today = [rec(b.iri, b.session_iri, base + _dt.timedelta(seconds=6)),
                 rec(a.iri, a.session_iri, base),
                 rec(person_iri, c.session_iri, base + _dt.timedelta(seconds=4)),
                 rec(b.iri, b.session_iri, base + _dt.timedelta(seconds=9)),
                 rec(a.iri, a.session_iri, base + _dt.timedelta(seconds=3),
                     text=f"post with key {secret}")]
        today[4]["dcterms:abstract"] = f"abstract with key {secret}"
        recs = yday + today
        bad = today[2]
        valid = [r for r in recs if r is not bad]
        home.plant(sid, yday, yesterday=True)
        home.plant(sid, today)
        dirs = sorted({os.path.basename(os.path.dirname(f)) for f in glob.glob(
            os.path.join(home.path, ".local", "share", "neptune-memory", "episodes",
                         "**", f"{sid}_{sid}.jsonl"), recursive=True)})
        assert len(dirs) == 2, dirs
        # A room run dir whose room is not in the graph.
        ghost_sid = f"ORG-{_uid()}"
        ghost = _local_record(S._resolve_id(f"actor/{ghost_sid}"), a.iri, a.session_iri,
                              f"ghost room post {_uid()}", base)
        home.plant(ghost_sid, [ghost])
        assert _chain(room) == [opening], _chain(room)

        # C's first hook turn: the hook writes its state (cursor = opening).
        c.turn()
        st = json.load(open(c.state_path()))
        keys = [k for k in st.get("cursors", {}) if _short(k) == sid]
        assert len(keys) == 1 and _short(st["cursors"][keys[0]]) == _short(opening), st
        cursor_key = keys[0]                 # the room key in the hook's own form

        # T25 dry run: the plan, the post it cannot write, the no-room
        # directory; nothing written; exit 1 because a post would be skipped.
        rc, out = home.migrate()
        assert rc == 1, out
        assert (f"{sid}: {len(recs)} local, 0 in graph, {len(valid)} to write, "
                f"{len(valid)} to insert") in out, out
        assert f"  {bad['@id']}: unknown_author" in out, out
        assert f"{ghost_sid}: 1 local posts; no memory:Room in the graph: skipped" in out, out
        assert "(dry run)" in out and "wrote" not in out, out
        for r in recs + [ghost]:
            assert _count(r["@id"]) == 0, f"dry run wrote {r['@id']}"
        assert _chain(room) == [opening], _chain(room)

        # T26 apply: valid posts written with their fields; the Person post
        # and the no-room directory are skipped, exit 1. Two gaps (above and
        # below the opening post): two splices.
        rc, out = home.migrate("--apply")
        assert rc == 1, out
        assert (f"{sid}: wrote {len(valid)}, inserted {len(valid)} in 2 splices, "
                f"skipped 1") in out, out
        assert f"  {bad['@id']}: unknown_author" in out, out
        assert f"{ghost_sid}: 1 local posts; no memory:Room in the graph: skipped" in out, out
        assert f"written: {len(valid)}  inserted: {len(valid)}" in out, out
        assert _count(bad["@id"]) == 0 and _count(ghost["@id"]) == 0
        for r in valid:
            eid = r["@id"]
            assert _count(eid) == 1, (eid, _count(eid))
            assert MEMORY_EPISODE in _q("MATCH (n {id:$n}) RETURN labels(n) AS l",
                                        {"n": eid})[0]["l"]
            assert _ts(_created_of(eid)) == _ts(r["dcterms:created"]), (
                eid, _created_of(eid), r["dcterms:created"])
            author = r["prov:wasAttributedTo"]
            assert _out(eid, PROV_ATTRIBUTED_TO) == [author], eid
            assert _out(eid, AS_AUDIENCE) == [room], (eid, _out(eid, AS_AUDIENCE))
            sess = r["memory:session_id"]
            assert sess in _out(eid, DCTERMS_IS_PART_OF), (eid, _out(eid, DCTERMS_IS_PART_OF))
            assert author in _out(sess, PROV_ATTRIBUTED_TO), (sess, _out(sess, PROV_ATTRIBUTED_TO))
            row = _q("MATCH (n {id:$n}) RETURN n.`http://purl.org/dc/terms/description` AS d, "
                     "n.`http://purl.org/dc/terms/abstract` AS ab", {"n": eid})[0]
            if r is today[4]:
                assert secret not in row["d"] and "[REDACTED:Kiro API Key]" in row["d"], row
                assert secret not in row["ab"] and "[REDACTED:Kiro API Key]" in row["ab"], row
            else:
                assert row["d"] == r["dcterms:description"], (eid, row)
                assert row["ab"] == r["dcterms:abstract"], (eid, row)
        # T27 chain order is by created (not file order, not date directory):
        # the skewed post from yesterday's file is the head; yesterday's
        # posts are below the opening post.
        chain = _assert_time_ordered(room, [r["@id"] for r in valid] + [opening])
        assert chain[0] == yday[1]["@id"], chain
        assert chain.index(opening) == len(chain) - 4, chain

        # T28 second apply: nothing to write or insert, chain unchanged.
        rc, out = home.migrate("--apply")
        assert rc == 1, out             # the unknown-author post is still skipped
        assert (f"{sid}: {len(recs)} local, {len(valid)} in graph, 0 to write, "
                f"0 to insert") in out, out
        assert f"  {bad['@id']}: unknown_author" in out and "wrote" not in out, out
        for r in valid:
            assert _count(r["@id"]) == 1, r["@id"]
        assert _chain(room) == chain, (_chain(room), chain)

        # T29 saved cursor = the second-oldest migrated post above the
        # opening post: the next turn shows exactly the newer ones, oldest
        # first (posts below a cursor are not shown; accepted).
        above = list(reversed(chain[:chain.index(opening)]))      # oldest first
        _write_state_cursor(c, cursor_key, above[1])
        out = c.turn()
        for eid in above[2:]:
            assert _shown(out, eid) == 1, f"{eid} not shown once:\n{out}"
        for eid in above[:2] + chain[chain.index(opening):]:
            assert _shown(out, eid) == 0, f"{eid} shown:\n{out}"
        lines = [ln for ln in out.splitlines() if ln.startswith("- ")]
        order = [next(i for i, ln in enumerate(lines) if f" {_short(e)}:" in ln)
                 for e in above[2:]]
        assert order == sorted(order), f"posts not oldest first:\n{out}"
    finally:
        home.close()
        _cleanup()


# ── T30: interleaving with graph posts; older than the opening post ───

@test("T30 local posts older than, between and newer than the opening post and a real "
      "RoomPost: chain fully time-ordered", preamble=False)
def _():
    home = Home()
    try:
        a, b = Agent(home, "A"), Agent(home, "B")
        older = _now() - _dt.timedelta(minutes=10)           # before the room existed
        room, opening = _make_room("mix", [a, b])
        sid = _short(room)
        time.sleep(1.2)
        between = _now()
        time.sleep(1.2)
        graph_post = b.post(room, f"real graph post {_uid()}")
        time.sleep(1.2)
        newer = _now()
        l_new = _local_record(room, a.iri, a.session_iri, f"newest {_uid()}", newer)
        l_old = _local_record(room, a.iri, a.session_iri, f"pre-opening {_uid()}", older)
        l_mid = _local_record(room, a.iri, a.session_iri, f"between {_uid()}", between)
        assert _ts(_created_of(opening)) < _ts(l_mid["dcterms:created"]) \
            < _ts(_created_of(graph_post)) < _ts(l_new["dcterms:created"])
        home.plant(sid, [l_new, l_old, l_mid])                 # file order != time order
        assert _chain(room) == [graph_post, opening]

        rc, out = home.migrate()
        assert rc == 0, out
        assert f"{sid}: 3 local, 0 in graph, 3 to write, 3 to insert" in out, out
        assert _chain(room) == [graph_post, opening] and _count(l_new["@id"]) == 0

        rc, out = home.migrate("--apply")
        assert rc == 0, out
        assert f"{sid}: wrote 3, inserted 3 in 3 splices, skipped 0" in out, out
        expect = [l_new["@id"], graph_post, l_mid["@id"], opening, l_old["@id"]]
        assert _assert_time_ordered(room, expect) == expect
        # The opening post keeps its own time (no move).
        assert _ts(_created_of(opening)) > _ts(l_old["dcterms:created"])
        rc, out = home.migrate("--apply")
        assert rc == 0 and f"{sid}: 3 local, 3 in graph, 0 to write, 0 to insert" in out, out
        assert _chain(room) == expect
    finally:
        home.close()
        _cleanup()


# ── T31: many posts in one gap: several splices; more than 100 posts ──

@test(f"T31 {SPLICE_MAX * 5 + 5} posts in one gap (> SPLICE_MAX, > 100): "
      "all migrated, several splices, ordered", preamble=False)
def _():
    home = Home()
    try:
        a = Agent(home, "A")
        room, opening = _make_room("many", [a])
        sid = _short(room)
        n = SPLICE_MAX * 5 + 5
        assert n > 100
        t0 = _ts(_created_of(opening))
        recs = [_local_record(room, a.iri, a.session_iri, f"bulk {i} {_uid()}",
                              t0 + _dt.timedelta(milliseconds=10 * (i + 1)))
                for i in range(n)]
        random.Random(31).shuffle(recs)
        time.sleep(max(0.0, (t0 + _dt.timedelta(milliseconds=10 * n + 1500)
                             - _now()).total_seconds()))
        graph_post = a.post(room, f"newer graph post {_uid()}")
        home.plant(sid, recs)

        rc, out = home.migrate("--apply")
        assert rc == 0, out
        splices = -(-n // SPLICE_MAX)
        assert f"{sid}: {n} local, 0 in graph, {n} to write, {n} to insert" in out, out
        assert f"{sid}: wrote {n}, inserted {n} in {splices} splices, skipped 0" in out, out
        chain = _assert_time_ordered(room, [r["@id"] for r in recs] + [graph_post, opening])
        assert chain[0] == graph_post and chain[-1] == opening, (chain[0], chain[-1])
        rc, out = home.migrate("--apply")
        assert rc == 0 and f"{sid}: {n} local, {n} in graph, 0 to write, 0 to insert" in out, out
        assert _chain(room) == chain
    finally:
        home.close()
        _cleanup()


# ── T32: a node in the graph but not on the chain ─────────────────────

@test("T32 on-room node already in the graph but off the chain: inserted, not duplicated, "
      "local created time", preamble=False)
def _():
    home = Home()
    try:
        a = Agent(home, "A")
        rec_time = _now() - _dt.timedelta(minutes=5)
        room, opening = _make_room("link", [a])
        sid = _short(room)
        rec = _local_record(room, a.iri, a.session_iri, f"half-migrated post {_uid()}",
                            rec_time)
        home.plant(sid, [rec])
        # The node exists (as an interrupted run or a both-mode write left
        # it), with created = now, but is on no chain.
        G._store_jsonld({"@type": "memory:Episode", "@id": rec["@id"],
                         "description": rec["dcterms:description"],
                         "as:audience": room, "prov:wasAttributedTo": a.iri},
                        validate=False)
        assert _count(rec["@id"]) == 1 and _chain(room) == [opening], _chain(room)
        assert _ts(_created_of(rec["@id"])) > _ts(rec["dcterms:created"])

        rc, out = home.migrate("--apply")
        assert rc == 0, out
        assert f"{sid}: 1 local, 1 in graph, 0 to write, 1 to insert" in out, out
        assert f"{sid}: wrote 0, inserted 1 in 1 splices, skipped 0" in out, out
        assert _count(rec["@id"]) == 1, _count(rec["@id"])
        assert _ts(_created_of(rec["@id"])) == _ts(rec["dcterms:created"]), (
            _created_of(rec["@id"]), rec["dcterms:created"])
        assert _assert_time_ordered(room, [opening, rec["@id"]]) == [opening, rec["@id"]]
        rc, out = home.migrate("--apply")
        assert rc == 0 and f"{sid}: 1 local, 1 in graph, 0 to write, 0 to insert" in out, out
        assert _chain(room) == [opening, rec["@id"]], _chain(room)
    finally:
        home.close()
        _cleanup()


# ── T33: the id belongs to another room's or another author's node ────

@test("T33 node with the id but another audience or author: id_conflict, untouched",
      preamble=False)
def _():
    home = Home()
    try:
        a, b = Agent(home, "A"), Agent(home, "B")
        room, opening = _make_room("conf", [a, b])
        other_room, other_opening = _make_room("other", [a])
        sid = _short(room)
        t = _now() + _dt.timedelta(seconds=2)
        r_aud = _local_record(room, a.iri, a.session_iri, f"aud conflict {_uid()}", t)
        r_auth = _local_record(room, a.iri, a.session_iri, f"author conflict {_uid()}",
                               t + _dt.timedelta(seconds=1))
        home.plant(sid, [r_aud, r_auth])
        G._store_jsonld({"@type": "memory:Episode", "@id": r_aud["@id"],
                         "description": "someone else's post",
                         "as:audience": other_room, "prov:wasAttributedTo": a.iri},
                        validate=False)
        G._store_jsonld({"@type": "memory:Episode", "@id": r_auth["@id"],
                         "description": "someone else's post",
                         "as:audience": room, "prov:wasAttributedTo": b.iri},
                        validate=False)
        before = {r["@id"]: (_created_of(r["@id"]), _out(r["@id"], AS_AUDIENCE),
                             _out(r["@id"], PROV_ATTRIBUTED_TO)) for r in (r_aud, r_auth)}
        for args in ((), ("--apply",)):
            rc, out = home.migrate(*args)
            assert rc == 1, out
            assert f"{sid}: 2 local, 0 in graph, 0 to write, 0 to insert" in out, out
            for r in (r_aud, r_auth):
                assert f"  {r['@id']}: id_conflict" in out, out
                eid = r["@id"]
                assert _count(eid) == 1
                assert (_created_of(eid), _out(eid, AS_AUDIENCE),
                        _out(eid, PROV_ATTRIBUTED_TO)) == before[eid], eid
                assert not _q(f"MATCH (e {{id:$e}}) OPTIONAL MATCH (e)-[x:`{MEMORY_PRECEDED_BY}`]-() "
                              f"OPTIONAL MATCH ()-[y:`{MEMORY_CHAIN_HEAD}`]->(e) "
                              "WITH count(x) + count(y) AS n WHERE n > 0 RETURN n",
                              {"e": eid}), f"{eid} was linked"
            assert _chain(room) == [opening] and _chain(other_room) == [other_opening]
    finally:
        home.close()
        _cleanup()


# ── T34: concurrent RoomPost during --apply ───────────────────────────

_POST_LOOP = (
    "import json,os,sys,time\n"
    "import neptune_memory.server as S\n"
    "room,stop=sys.argv[1],sys.argv[2]\n"
    "i=0\n"
    "while not os.path.exists(stop) and i < 200:\n"
    "    print('RESULT '+S.RoomPost(room=room,text=f'concurrent {i}'),flush=True)\n"
    "    i+=1\n"
)


@test("T34 RoomPost in a loop while --apply runs: one chain, every post once, ordered",
      preamble=False)
def _():
    home = Home()
    loop = None
    try:
        a, b = Agent(home, "A"), Agent(home, "B")
        room, opening = _make_room("race", [a, b])
        sid = _short(room)
        t0 = _ts(_created_of(opening))
        n = SPLICE_MAX * 2 + 3
        recs = [_local_record(room, a.iri, a.session_iri, f"race {i} {_uid()}",
                              t0 + _dt.timedelta(milliseconds=10 * (i + 1)))
                for i in range(n)]
        random.Random(34).shuffle(recs)
        home.plant(sid, recs)
        time.sleep(max(0.0, (t0 + _dt.timedelta(milliseconds=10 * n + 1500)
                             - _now()).total_seconds()))
        stop = os.path.join(home.path, "stop-posting")
        loop = subprocess.Popen([sys.executable, "-c", _POST_LOOP, room, stop],
                                cwd=b.run, env=home.env(b.session),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        # Let the loop post at least once before the migration starts.
        for _ in range(600):
            if len(_chain(room)) > 1 or loop.poll() is not None:
                break
            time.sleep(0.1)
        rc, out = home.migrate("--apply")
        open(stop, "w").close()
        lout, lerr = loop.communicate(timeout=300)
        loop = None
        posted = []
        for ln in lout.splitlines():
            if ln.startswith("RESULT "):
                res = json.loads(ln[len("RESULT "):])
                assert "error" not in res, (res, lerr[-800:])
                posted.append(S._resolve_id(res["id"]))
                _CREATED.append(posted[-1])
        print(f"    [{len(posted)} concurrent posts]")
        assert len(posted) >= 2, (lout, lerr[-800:])
        assert rc == 0, out
        assert f"{sid}: wrote {n}, inserted {n} in " in out and "skipped 0" in out, out
        _assert_time_ordered(room, [r["@id"] for r in recs] + posted + [opening])
    finally:
        if loop is not None:
            loop.kill()
            loop.communicate()
        home.close()
        _cleanup()


_CREATED.append(G._get_session_id())
_cleanup()
print(f"\n  Results: {_counts['pass']} passed, {_counts['fail']} failed")
sys.exit(1 if _counts["fail"] else 0)
