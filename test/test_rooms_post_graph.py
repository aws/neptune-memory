#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rooms — RoomPost graph storage and GraphSearch audience filter.

Spec: features/rooms/rooms-test-spec.md T5, T7, T11, T12.
Posts are always in the graph: the agent processes still set
NEPTUNE_MEMORY_EPISODE_STORAGE (conversation episodes), which rooms ignore.
Design: features/rooms/rooms-design.md §3.2, §3.5, §4.1, §4.2.

Harness (spec "Harness"): each test has its own temp HOME (episode dir,
ROOM_RUN_ROOT, telemetry, daemon socket + index) and unique rooms/agents.
Every RoomPost / GraphSearch call that depends on agent identity or episode
storage runs in a separate agent process (one MCP server process per agent run
directory, whose ``neptune-memory-state/agent-iri`` names the agent). Graph
state is asserted from this process by id.

No mocks. preamble=False everywhere: the container is shared, so the graph
is never cleared; cleanup deletes only ids this file created.

Usage:
  NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:33100 NEPTUNE_GRAPH_ID=local \\
  AWS_DEFAULT_REGION=us-east-1 python3 test/test_rooms_post_graph.py
"""
import glob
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

# ── Local-endpoint guard ───────────────────
_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
_GID = os.environ.get("NEPTUNE_GRAPH_ID", "")
if not _EP or not any(h in _EP for h in ("localhost", "127.0.0.1", "[::1]")):
    print(f"FATAL: NEPTUNE_ANALYTICS_ENDPOINT_URL must be a local container, got {_EP!r}")
    sys.exit(1)
if not _GID or _GID.startswith("g-"):
    print(f"FATAL: NEPTUNE_GRAPH_ID must name a local test graph, got {_GID!r}")
    sys.exit(1)

# The test process must not inherit a live agent's session/scope/task
# identity (those name entities on another graph).
for _k in ("NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_SCOPE_ID",
           "NEPTUNE_TASK_ID", "NEPTUNE_TASK_TITLE", "NEPTUNE_WORKER_MODE",
           "NEPTUNE_MEMORY_EPISODE_STORAGE"):
    os.environ.pop(_k, None)

_PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT)

from harness import *  # noqa: E402,F401,F403 — harness re-checks the endpoint
import neptune_memory.graph as G  # noqa: E402
from neptune_memory import session_identity  # noqa: E402
import neptune_memory.server as S  # noqa: E402
from neptune_memory.vocab import (  # noqa: E402
    AS_AUDIENCE, PROV_ATTRIBUTED_TO, DCTERMS_IS_PART_OF, MEMORY_EPISODE,
    MEMORY_ROOM, MEMORY_CHAIN_HEAD, MEMORY_PRECEDED_BY, ORG_HAS_MEMBER,
    MEMORY_INTERACTION, PROV_GENERATED_BY, DCTERMS_MODIFIED,
)

PY = sys.executable
_REAL_HOME = os.path.expanduser("~")
_CREATED: list[str] = []          # ids created in-process; deleted by id at exit


def q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _short(iri: str) -> str:
    """'http://host/actor/ORG-xxxx' -> 'actor/ORG-xxxx'."""
    return "/".join(iri.split("/")[-2:])


def _hex() -> str:
    return uuid.uuid4().hex[:8]


# ── Fixture builders (in-process, public tools) ───────────────────────

def mk_agent(label: str) -> str:
    r = json.loads(S.ActorCreate(kind="agent", name=f"rooms-wc-{label}-{_hex()}"))
    _CREATED.append(r["id"])
    return r["id"]


def mk_room(label: str, members=(), parent=None) -> tuple[str, str]:
    doc = {"@type": ["org:Organization", "memory:Room"],
           "name": f"rooms-wc-{label}-{_hex()}",
           "description": f"Test room {label} for test_rooms_post_graph."}
    if members:
        doc["org:hasMember"] = list(members)
    if parent:
        doc["org:subOrganizationOf"] = parent
    r = json.loads(S.CreateEntity(json.dumps(doc)))
    assert "id" in r, f"room create failed: {r}"
    _CREATED.append(r["id"])
    _CREATED.append(r["opening_episode"])
    return r["id"], r["opening_episode"]


def mk_scope() -> str:
    r = json.loads(S.ScopeCreate(name=f"rooms-wc-P-{_hex()}", kind="project"))
    _CREATED.append(r["id"])
    return r["id"]


# ── Per-test environment: temp HOME, run dirs, real daemon ────────────

class Env:
    """A temp HOME with episode dir, telemetry, ROOM_RUN_ROOT (derived from
    HOME by neptune_memory.rooms) and, optionally, a real episode-index
    daemon whose socket and index live in it."""

    def __init__(self, daemon: bool):
        self.home = tempfile.mkdtemp(prefix="rooms-wc-")
        os.chmod(self.home, 0o700)
        self.ep_dir = os.path.join(self.home, "episodes")
        self.sock = os.path.join(self.home, "idx.sock")
        self.idx = os.path.join(self.home, "index")
        self.room_root = os.path.join(self.home, ".local", "share",
                                      "neptune-memory", "rooms")
        self.daemon = None
        if daemon:
            self._start_daemon()

    def env(self, mode=None, scope=None) -> dict:
        e = {k: v for k, v in os.environ.items()
             if not k.startswith("NEPTUNE_") and k not in ("XDG_RUNTIME_DIR",)}
        # Credentials for Bedrock (abstract/embedding) when the real HOME
        # has them; on Fargate the task role is used instead.
        for var, f in (("AWS_CONFIG_FILE", ".aws/config"),
                       ("AWS_SHARED_CREDENTIALS_FILE", ".aws/credentials")):
            p = os.path.join(_REAL_HOME, f)
            if var not in e and os.path.exists(p):
                e[var] = p
        for k in ("NEPTUNE_MEMORY_AWS_PROFILE", "NEPTUNE_MEMORY_USER_LOGIN"):
            if os.environ.get(k):
                e[k] = os.environ[k]
        e.update({
            "HOME": self.home,
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": _EP,
            "NEPTUNE_GRAPH_ID": _GID,
            "AWS_DEFAULT_REGION": os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            "NEPTUNE_MEMORY_EPISODE_DIR": self.ep_dir,
            "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": self.sock,
            "NEPTUNE_MEMORY_EPISODE_INDEX_PATH": self.idx,
            "NEPTUNE_MEMORY_AGENT_NAME": "rooms-wc-test",
            "PYTHONPATH": _PROJECT,
        })
        if mode:
            e["NEPTUNE_MEMORY_EPISODE_STORAGE"] = mode
        if scope:
            e["NEPTUNE_MEMORY_SCOPE_ID"] = scope
        return e

    def _start_daemon(self):
        log = open(os.path.join(self.home, "daemon.log"), "w")
        self.daemon = subprocess.Popen(
            [PY, "-m", "neptune_memory.episode_index"], env=self.env(),
            cwd=self.home, stdout=log, stderr=subprocess.STDOUT)
        deadline = time.time() + 30
        while time.time() < deadline:
            if os.path.exists(self.sock):
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(self.sock)
                    s.close()
                    return
                except OSError:
                    pass
            if self.daemon.poll() is not None:
                break
            time.sleep(0.1)
        raise AssertionError("episode-index daemon did not start: " +
                             open(os.path.join(self.home, "daemon.log")).read())

    def run_dir(self, agent_iri: str) -> str:
        """An agent run directory whose agent-iri names *agent_iri*."""
        d = os.path.join(self.home, "run-" + _hex())
        sd = os.path.join(d, "neptune-memory-state")
        os.makedirs(sd, mode=0o700)
        os.chmod(d, 0o700)
        os.chmod(sd, 0o700)
        p = os.path.join(sd, "agent-iri")
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, (_short(agent_iri) + "\n").encode())
        os.close(fd)
        # USI v10.1: the launcher writes one distinct session per agent run
        # dir; the agent process never mints one on demand.
        session_identity.write_session_file(d, "session/s-" + secrets.token_hex(6))
        return d

    def jsonl_records(self) -> list[dict]:
        out = []
        for f in glob.glob(os.path.join(self.ep_dir, "**", "*.jsonl"), recursive=True):
            for line in open(f):
                if line.strip():
                    rec = json.loads(line)
                    rec["__file"] = f
                    out.append(rec)
        return out

    def close(self):
        if self.daemon and self.daemon.poll() is None:
            self.daemon.terminate()
            try:
                self.daemon.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
        shutil.rmtree(self.home, ignore_errors=True)


# The agent process: one MCP server process per run directory. Reads a list
# of ops on stdin, runs them through the real public tools, prints results.
_AGENT = r'''
import json, sys
import neptune_memory.server as S
import neptune_memory.graph as G
from neptune_memory.vocab import MEMORY_CHAIN_HEAD
from neptune_memory.episode_index.client import daemon_search
out = []
def head(owner):
    r = S._raw_query(f"MATCH (o {{id:$o}})-[:`{MEMORY_CHAIN_HEAD}`]->(h) RETURN h.id AS h", {"o": owner})
    return [x["h"] for x in r]
for op in json.load(sys.stdin):
    k = op["op"]
    try:
        if k == "post":
            out.append(json.loads(S.RoomPost(**op["args"])))
        elif k == "post_noroom":
            try:
                out.append(json.loads(S.RoomPost(text=op["text"])))
            except TypeError as e:
                out.append({"missing_argument": str(e)})
        elif k == "search":
            out.append(json.loads(S.GraphSearch(**op["args"])))
        elif k == "daemon_search":
            out.append(daemon_search(**op["args"]))
        elif k == "session":
            out.append(G._get_session_id())
        elif k == "session_head":
            out.append(head(G._get_session_id()))
        elif k == "conversation":
            # A conversation Episode on this session's chain, as the stop
            # hook records it (EpisodeCreate + chain_append_episode).
            r = json.loads(S.EpisodeCreate(human_input=op["text"], agent_response="ok"))
            G.chain_append_episode(G._get_session_id(), r["id"])
            out.append(r["id"])
        elif k == "sleep":
            import time; time.sleep(op["s"]); out.append(None)
        elif k == "now":
            out.append(G._now())
    except Exception as e:
        out.append({"exception": type(e).__name__, "msg": str(e)[:300]})
print("@@RESULT@@" + json.dumps(out))
'''


def agent(env: Env, run_dir: str, mode: str, scope: str, ops: list) -> list:
    p = subprocess.run([PY, "-c", _AGENT], input=json.dumps(ops), text=True,
                       capture_output=True, cwd=run_dir,
                       env=env.env(mode=mode, scope=scope), timeout=300)
    for line in p.stdout.splitlines():
        if line.startswith("@@RESULT@@"):
            return json.loads(line[len("@@RESULT@@"):])
    raise AssertionError(f"agent process failed rc={p.returncode}\n"
                         f"stdout:{p.stdout[-3000:]}\nstderr:{p.stderr[-3000:]}")


# ── Graph read helpers (by id) ────────────────────────────────────────

def out_edges(nid: str, etype: str) -> list[str]:
    return [r["t"] for r in q(f"MATCH (n {{id:$n}})-[:`{etype}`]->(t) RETURN t.id AS t", {"n": nid})]


def in_edges(nid: str, etype: str) -> list[str]:
    return [r["s"] for r in q(f"MATCH (s)-[:`{etype}`]->(n {{id:$n}}) RETURN s.id AS s", {"n": nid})]


def node(nid: str):
    r = q("MATCH (n {id:$n}) RETURN labels(n) AS l, keys(n) AS k", {"n": nid})
    return r[0] if r else None


def heads(owner: str) -> list[str]:
    return out_edges(owner, MEMORY_CHAIN_HEAD)


def episodes_by(agent_iri: str) -> list[str]:
    return [r["e"] for r in q(
        f"MATCH (e:`{MEMORY_EPISODE}`)-[:`{PROV_ATTRIBUTED_TO}`]->(a {{id:$a}}) RETURN e.id AS e",
        {"a": agent_iri})]


def episodes_in_session(sess: str) -> list[str]:
    return [r["e"] for r in q(
        f"MATCH (e:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id:$s}}) RETURN e.id AS e",
        {"s": sess})]


def delete_ids(ids):
    for i in ids:
        if i:
            q("MATCH (n {id:$id}) DETACH DELETE n", {"id": i})


def cleanup_graph(extra=()):
    """Delete by id: entities created by the test plus the posts and
    sessions its agent processes produced."""
    delete_ids(list(extra))


def ok(r):
    assert isinstance(r, dict) and "error" not in r and "exception" not in r, f"call failed: {r}"
    return r


# ═════════════════════════════════════════════════════════════════════
print("test_rooms_post_graph — T5, T7, T11, T12")


@test("T5: graph-mode posts — edges, room chain, session chain untouched, no JSONL", preamble=False)
def t5_graph_post():
    env = Env(daemon=False)
    made = []
    try:
        P = mk_scope()
        A = mk_agent("A")
        scaling, opening = mk_room("Scaling", members=[A])
        rd = env.run_dir(A)
        res = agent(env, rd, "graph", P, [
            {"op": "session"},
            {"op": "conversation", "text": "conversation turn before posting"},
            {"op": "session_head"},
            {"op": "post", "args": {"room": scaling, "text": "p1: changed X, see T-1"}},
            {"op": "post", "args": {"room": scaling, "text": "p2: changed Y, see T-2"}},
            {"op": "session_head"},
        ])
        sess, conv, head_before, r1, r2, head_after = res
        made += [sess, conv]
        ok(r1); ok(r2)
        p1, p2 = r1["id"], r2["id"]
        made += [p1, p2]

        # T5: 'Response storage = "graph".'
        assert r1["storage"] == "graph" and r2["storage"] == "graph", (r1, r2)
        assert r1["room"] == _short(scaling), r1

        for p in (p1, p2):
            n = node(p)
            assert n is not None, f"post {p} not in graph"
            assert MEMORY_EPISODE in n["l"], n
            # T5: "Each post is an Episode with edges as:audience -> Scaling
            # (full IRI), prov:wasAttributedTo -> A, dcterms:isPartOf -> P and -> A's Session."
            assert out_edges(p, AS_AUDIENCE) == [scaling], out_edges(p, AS_AUDIENCE)
            assert scaling.startswith("http"), scaling
            assert out_edges(p, PROV_ATTRIBUTED_TO) == [A], out_edges(p, PROV_ATTRIBUTED_TO)
            parts = set(out_edges(p, DCTERMS_IS_PART_OF))
            assert P in parts, f"{p} not isPartOf P: {parts}"
            assert sess in parts, f"{p} not isPartOf A's session {sess}: {parts}"
            # T5: "The JSON-LD properties as:audience and prov:wasAttributedTo
            # are stored as edges, not as literal properties."
            for key in (AS_AUDIENCE, PROV_ATTRIBUTED_TO, "as:audience", "prov:wasAttributedTo"):
                assert key not in n["k"], f"{p} has literal property {key}: {n['k']}"

        # T5: "Scaling memory:chainHead -> p2; p2 memory:precededBy -> p1; p1 has
        # no precededBy." Post-spec genesis head: p1 precededBy ->
        # the room's opening episode, which is the terminus (spec erratum).
        assert heads(scaling) == [p2], heads(scaling)
        assert out_edges(p2, MEMORY_PRECEDED_BY) == [p1], out_edges(p2, MEMORY_PRECEDED_BY)
        assert out_edges(p1, MEMORY_PRECEDED_BY) == [opening], out_edges(p1, MEMORY_PRECEDED_BY)
        assert out_edges(opening, MEMORY_PRECEDED_BY) == [], out_edges(opening, MEMORY_PRECEDED_BY)

        # T5: "Neither post is A's Session chainHead or has a precededBy edge to a
        # conversation Episode; A's session chain is unchanged."
        assert head_before == [conv], f"session head before: {head_before} (conv {conv})"
        assert head_after == head_before, f"session head changed: {head_before} -> {head_after}"
        assert heads(sess) == [conv], heads(sess)
        for p in (p1, p2):
            assert p not in heads(sess)
            for prev in out_edges(p, MEMORY_PRECEDED_BY):
                assert prev in (p1, opening) and prev != conv, \
                    f"{p} precededBy conversation episode {prev}"
        assert in_edges(conv, MEMORY_PRECEDED_BY) == [], in_edges(conv, MEMORY_PRECEDED_BY)

        # T5: "No JSONL record."
        recs = env.jsonl_records()
        assert not any(r.get("@id") in (p1, p2) for r in recs), recs
        assert not os.path.exists(env.room_root), os.listdir(env.room_root)
    finally:
        cleanup_graph(made)
        env.close()


@test("T5: room deleted between validation and write — no Episode created", preamble=False)
def t5_room_deleted_race():
    env = Env(daemon=False)
    eid = None
    made = []
    try:
        A = mk_agent("A")
        made.append(A)
        scaling, opening = mk_room("Scaling", members=[A])
        made.append(opening)
        eid = G._episode_id()
        # The post document as RoomPost builds it (§3.5: audience + author are
        # reference properties of the node's own JSON-LD document).
        doc = {"@type": "memory:Episode", "@id": eid,
               "description": "post to a room about to vanish",
               "abstract": "post to a room about to vanish",
               "as:audience": scaling, "prov:wasAttributedTo": A}
        ctx = {**G._JSONLD_CONTEXT, "@base": f"{G._graph_endpoint()}/"}
        # T5: "the test calls the real _validate_jsonld_doc on the post document (passes)"
        errs = G._validate_jsonld_doc(doc, ctx)
        assert errs == [], errs
        # "...deletes the room through a second graph connection..."
        p = subprocess.run(
            [PY, "-c",
             "import sys,neptune_memory.graph as G;"
             "G._raw_query('MATCH (r {id:$id}) DETACH DELETE r',{'id':sys.argv[1]});"
             "print(len(G._raw_query('MATCH (r {id:$id}) RETURN r.id AS i',{'id':sys.argv[1]})))",
             scaling], env=env.env(), capture_output=True, text=True, timeout=120)
        assert p.returncode == 0 and p.stdout.strip().endswith("0"), (p.stdout, p.stderr)
        assert node(scaling) is None
        # "...then calls the real _store_jsonld on the same document: no Episode is created."
        orphan_q = (f"MATCH (i:`{MEMORY_INTERACTION}`) "
                    f"WHERE NOT ()-[:`{PROV_GENERATED_BY}`]->(i) RETURN count(i) AS c")
        orphans0 = G._raw_query(orphan_q)[0]["c"]
        raised = None
        try:
            G._store_jsonld(dict(doc), validate=False)
        except G.GraphError as e:
            raised = str(e)
        # The guarded store reports the vanished target with the fixed code.
        assert raised and raised.startswith("reference_target_missing"), raised
        assert node(eid) is None, f"Episode {eid} created although its room vanished"
        assert eid not in in_edges(A, PROV_ATTRIBUTED_TO), in_edges(A, PROV_ATTRIBUTED_TO)
        assert episodes_by(A) == [], episodes_by(A)
        # r15p4: the failed guarded write leaves no orphaned Interaction.
        assert G._raw_query(orphan_q)[0]["c"] == orphans0
        # Positive control: the same document addressed to a room that exists
        # is stored, with its audience and author edges, by the same call.
        other, other_open = mk_room("Other", members=[A])
        made.append(other)
        made.append(other_open)
        eid2 = G._episode_id()
        made.append(eid2)
        G._store_jsonld({**doc, "@id": eid2, "as:audience": other}, validate=False)
        assert node(eid2) is not None, "positive control: episode not stored"
        assert out_edges(eid2, AS_AUDIENCE) == [other], out_edges(eid2, AS_AUDIENCE)
        assert eid2 in in_edges(A, PROV_ATTRIBUTED_TO), in_edges(A, PROV_ATTRIBUTED_TO)
    finally:
        cleanup_graph([eid] + made)
        env.close()


@test("T7: invalid room → not_a_room / missing argument; nothing written", preamble=False)
def t7_invalid_room():
    env = Env(daemon=False)
    made = []
    try:
        P = mk_scope()
        A = mk_agent("A")
        scaling, opening = mk_room("Scaling", members=[A])
        team = json.loads(S.CreateEntity(json.dumps({
            "@type": "org:Organization", "name": f"rooms-wc-Team-{_hex()}",
            "description": "an organization that is not a room"})))["id"]
        _CREATED.append(team)
        task = json.loads(S.TaskCreate(title=f"rooms-wc task {_hex()}", scope_id=P))["id"]
        _CREATED.append(task)
        missing = f"{G._graph_endpoint()}/actor/ORG-{_hex()}"
        assert node(missing) is None
        rd = env.run_dir(A)
        head0 = heads(scaling)
        # Rooms ignore episode storage: one run, in graph mode.
        for mode in ("graph",):
            res = agent(env, rd, mode, P, [
                {"op": "session"},
                {"op": "post_noroom", "text": "no room given"},
                {"op": "post", "args": {"room": team, "text": "to Team"}},
                {"op": "post", "args": {"room": missing, "text": "to nowhere"}},
                {"op": "post", "args": {"room": task, "text": "to a Task"}},
            ])
            sess, r_none, r_team, r_missing, r_task = res
            made.append(sess)
            # T7: 'No room; room = Team; a non-existent id; a Task id. Each returns
            # {"error": "not_a_room"} (or a missing-argument error)'
            assert r_none.get("error") == "not_a_room" or "missing_argument" in r_none, (mode, r_none)
            if "missing_argument" in r_none:
                assert "room" in r_none["missing_argument"], r_none
            for name, rr in (("Team", r_team), ("missing", r_missing), ("Task", r_task)):
                assert rr == {"error": "not_a_room"}, (mode, name, rr)
            # "... and writes nothing (no local file, no graph node, no chain change)."
            assert env.jsonl_records() == [], (mode, env.jsonl_records())
            assert not os.path.exists(env.room_root) or os.listdir(env.room_root) == [], \
                (mode, os.listdir(env.room_root))
            assert episodes_by(A) == [], (mode, episodes_by(A))
            assert episodes_in_session(sess) == [], (mode, episodes_in_session(sess))
            for t in (team, task, missing):
                assert heads(t) == [], (mode, t, heads(t))
                assert in_edges(t, AS_AUDIENCE) == [], (mode, t)
            assert heads(scaling) == head0, (mode, heads(scaling), head0)
    finally:
        cleanup_graph(made)
        env.close()


@test("T11: a non-member posts to a room — succeeds, post is in the chain", preamble=False)
def t11_no_membership():
    env = Env(daemon=False)
    made = []
    try:
        P = mk_scope()
        A = mk_agent("A")
        C = mk_agent("C")
        scaling, opening = mk_room("Scaling", members=[A])
        # C is in no room
        assert in_edges(C, ORG_HAS_MEMBER) == [], in_edges(C, ORG_HAS_MEMBER)
        rd = env.run_dir(C)
        sess, r = agent(env, rd, "graph", P, [
            {"op": "session"},
            {"op": "post", "args": {"room": scaling, "text": "from C, not a member"}},
        ])
        made += [sess]
        # T11: "C posts to Scaling. Succeeds, and the post is in the chain."
        ok(r)
        made.append(r["id"])
        assert heads(scaling) == [r["id"]], heads(scaling)
        assert out_edges(r["id"], MEMORY_PRECEDED_BY) == [opening]
        assert out_edges(r["id"], PROV_ATTRIBUTED_TO) == [C]
        assert in_edges(C, ORG_HAS_MEMBER) == []
    finally:
        cleanup_graph(made)
        env.close()


@test("T35: stale NEPTUNE_MEMORY_SCOPE_ID — post succeeds without the scope edge", preamble=False)
def t35_stale_scope():
    env = Env(daemon=False)
    made = []
    try:
        A = mk_agent("A")
        scaling, opening = mk_room("Scaling", members=[A])
        stale = f"{IRI_BASE}/scope/S-{_hex()}"            # names no node
        assert node(stale) is None
        rd = env.run_dir(A)
        sess, r = agent(env, rd, "graph", stale, [
            {"op": "session"},
            {"op": "post", "args": {"room": scaling, "text": "post with a stale scope"}},
        ])
        made += [sess]
        ok(r)
        made.append(r["id"])
        assert heads(scaling) == [r["id"]], heads(scaling)
        parts = set(out_edges(r["id"], DCTERMS_IS_PART_OF))
        assert stale not in parts and sess in parts, parts
        assert node(stale) is None, "RoomPost created the stale scope node"
    finally:
        cleanup_graph(made)
        env.close()


@test("T12: audience filter — graph, three forms, since/until, list arm, invalid audience", preamble=False)
def t12_audience_filter():
    env = Env(daemon=False)
    made = []
    try:
        P = mk_scope()
        A = mk_agent("A")
        scaling, s_open = mk_room("Scaling", members=[A])
        other, _ = mk_room("Other", members=[A])
        lone, _ = mk_room("Lone", members=[A])
        rd = env.run_dir(A)
        forms = [scaling, _short(scaling), _short(scaling).split("/")[-1]]
        res = agent(env, rd, "graph", P, [
            {"op": "session"},
            {"op": "post", "args": {"room": scaling, "text": "scaling post s1"}},
            {"op": "post", "args": {"room": other, "text": "other post"}},
            {"op": "post", "args": {"room": lone, "text": "lone post"}},
            {"op": "sleep", "s": 2},
            {"op": "now"},
            {"op": "sleep", "s": 2},
            {"op": "post", "args": {"room": scaling, "text": "scaling post s2"}},
            *[{"op": "search", "args": {"query": "", "types": ["Episode"], "audience": f}} for f in forms],
            {"op": "now"},
        ])
        sess, s1, o1, l1, _, t_mid, _, s2 = res[:8]
        searches = res[8:11]
        t_end = res[11]
        made.append(sess)
        for r in (s1, o1, l1, s2):
            ok(r)
            made.append(r["id"])
            assert r["storage"] == "graph", r
        scaling_posts = {s1["id"], s2["id"]}

        # T12: "audience=Scaling returns only the Scaling posts, once; all
        # three audience forms give the same result." (graph only)
        # r20: the room's opening episode is addressed to the room
        # (as:audience) and is graph-only, so GraphSearch returns it too.
        assert out_edges(s_open, AS_AUDIENCE) == [scaling], out_edges(s_open, AS_AUDIENCE)
        id_lists = []
        for f, sr in zip(forms, searches):
            assert "error" not in sr, (f, sr)
            ids = [x["id"] for x in sr["results"]]
            assert sorted(ids) == sorted(scaling_posts | {s_open}), (f, ids, scaling_posts)
            assert len(ids) == len(set(ids)), f"duplicate results for {f}: {ids}"
            id_lists.append(sorted(ids))
        assert id_lists[0] == id_lists[1] == id_lists[2], id_lists
        for pid in scaling_posts:
            assert out_edges(pid, AS_AUDIENCE) == [scaling], pid
        assert env.jsonl_records() == [], env.jsonl_records()

        # T12: "audience combined with since/until applies both filters."
        res2 = agent(env, rd, "graph", P, [
            {"op": "search", "args": {"query": "", "types": ["Episode"], "audience": scaling, "since": t_mid}},
            {"op": "search", "args": {"query": "", "types": ["Episode"], "audience": scaling, "until": t_mid}},
            {"op": "search", "args": {"query": "", "types": ["Episode"], "audience": scaling,
                                      "since": t_mid, "until": t_end}},
            {"op": "search", "args": {"query": "", "types": ["Episode"], "audience": other, "since": t_mid}},
            {"op": "search", "args": {"query": "", "types": ["Episode"], "audience": "foo"}},
        ])
        made.append(None)
        since_ids = [x["id"] for x in res2[0]["results"]]
        until_ids = [x["id"] for x in res2[1]["results"]]
        window_ids = [x["id"] for x in res2[2]["results"]]
        assert since_ids == [s2["id"]], (since_ids, s2["id"])
        assert until_ids == [s1["id"], s_open], (until_ids, s1["id"], s_open)
        assert window_ids == [s2["id"]], window_ids
        assert res2[3]["results"] == [], res2[3]  # other's post is before t_mid

        # Post-spec (W21/W22): GraphSearch(audience="foo") returns a JSON error.
        assert set(res2[4].keys()) == {"error"}, res2[4]
        assert "audience" in res2[4]["error"], res2[4]
    finally:
        cleanup_graph(made)
        env.close()


@test("T12 post-spec (W23): empty-query list arm pushes the audience filter down (graph mode)", preamble=False)
def t12_list_arm_pushdown():
    env = Env(daemon=False)
    made = []
    try:
        P = mk_scope()
        A = mk_agent("A")
        scaling, s_open = mk_room("Scaling", members=[A])
        other, o_open = mk_room("Other", members=[A])
        rd = env.run_dir(A)
        # One Scaling post, then more newer Episodes elsewhere than the limit,
        # so filtering after a LIMIT would lose the Scaling post.
        ops = [{"op": "session"},
               {"op": "post", "args": {"room": scaling, "text": "the only scaling post"}}]
        ops += [{"op": "post", "args": {"room": other, "text": f"other {i}"}} for i in range(4)]
        ops += [{"op": "conversation", "text": f"conversation {i}"} for i in range(2)]
        ops += [{"op": "search", "args": {"query": "", "types": ["Episode"], "audience": scaling, "limit": 2}},
                {"op": "search", "args": {"query": "", "types": ["Episode"], "audience": other}}]
        res = agent(env, rd, "graph", P, ops)
        sess, sp = res[0], res[1]
        others = res[2:6]
        convs = res[6:8]
        sr_scaling, sr_other = res[8], res[9]
        made += [sess, *convs]
        ok(sp)
        made.append(sp["id"])
        for o in others:
            ok(o)
            made.append(o["id"])
        # Post-spec W23: "empty-query audience search (list arm) returns only that room's posts"
        assert sr_scaling.get("method") == "list", sr_scaling
        # r20: each room's opening episode is addressed to it (as:audience)
        # and listed with its posts, oldest last.
        assert [x["id"] for x in sr_scaling["results"]] == [sp["id"], s_open], sr_scaling
        oids = sorted(x["id"] for x in sr_other["results"])
        assert oids == sorted([o["id"] for o in others] + [o_open]), (oids, others)
        for x in sr_scaling["results"]:
            assert x["id"] not in convs + [o_open] + [o["id"] for o in others], x
        for x in sr_other["results"]:
            assert x["id"] not in convs + [s_open, sp["id"]], x
    finally:
        cleanup_graph(made)
        env.close()


def _audience_ops(sr):
    """Echoed Cypher ops of a GraphSearch that touch as:audience."""
    return [op for op in (sr.get("echo") or []) if AS_AUDIENCE in op]


@test("T12b: audience filter never reads a room's posts unbounded — list, keyword and vector arms", preamble=False)
def t12b_audience_bounded():
    env = Env(daemon=False)
    made = []
    try:
        P = mk_scope()
        A = mk_agent("A")
        big, b_open = mk_room("Big", members=[A])
        small, _ = mk_room("Small", members=[A])
        rd = env.run_dir(A)
        n_big, lim = 12, 3
        tok = f"zq{_hex()}"
        ops = [{"op": "session"}]
        ops += [{"op": "post", "args": {"room": big, "text": f"big {tok} post {i}"}}
                for i in range(n_big)]
        ops += [{"op": "post", "args": {"room": small, "text": f"small {tok} post"}}]
        ops += [
            # list arm (empty query)
            {"op": "search", "args": {"query": "", "types": ["Episode"], "audience": big,
                                      "limit": lim, "echo": True}},
            # keyword / vector arms (non-empty query)
            {"op": "search", "args": {"query": tok, "types": ["Episode"], "audience": small,
                                      "limit": lim, "echo": True}},
            {"op": "search", "args": {"query": f"big {tok} post", "types": ["Episode"],
                                      "audience": big, "limit": lim, "echo": True}},
        ]
        res = agent(env, rd, "graph", P, ops)
        made.append(res[0])
        posts = res[1:1 + n_big + 1]
        for r in posts:
            ok(r)
            made.append(r["id"])
        big_ids = {r["id"] for r in posts[:n_big]} | {b_open}
        small_id = posts[n_big]["id"]
        sr_list, sr_small, sr_big = res[1 + n_big + 1:]

        # Correct and limited: only the room's posts, at most `lim`.
        list_ids = [x["id"] for x in sr_list["results"]]
        assert sr_list["method"] == "list", sr_list.get("method")
        assert len(list_ids) == lim and set(list_ids) <= big_ids, list_ids
        assert sr_list["has_more"] is True, sr_list
        small_ids = [x["id"] for x in sr_small["results"]]
        assert small_ids == [small_id], (sr_small.get("method"), small_ids)
        big_hits = [x["id"] for x in sr_big["results"]]
        assert big_hits and len(big_hits) <= lim and set(big_hits) <= big_ids, \
            (sr_big.get("method"), big_hits)

        # Bounded: every query the real code ran against as:audience is either
        # LIMITed or a membership check over a given id list (UNWIND $ids).
        # The old code ran `MATCH (n)-[:as:audience]->(room {id:$rid}) RETURN
        # n.id` — every post the room ever had.
        for name, sr in (("list", sr_list), ("small", sr_small), ("big", sr_big)):
            aops = _audience_ops(sr)
            assert aops, f"{name}: no audience query echoed: {sr.get('echo')}"
            for op in aops:
                assert ("LIMIT" in op) or ("UNWIND $ids" in op), f"{name}: unbounded audience read: {op}"
    finally:
        cleanup_graph(made)
        env.close()


@test("r20 blocker 3: episode storage local, GraphSearch(audience=X) filters the graph arms too",
      preamble=False)
def t12_local_episode_storage_graph_arm_audience():
    # Moved from test_rooms_post_local.py (deleted with local room posts).
    # With episode storage local the search also runs the
    # local index arm; the graph arms must still apply the audience filter.
    env = Env(daemon=True)
    made = []
    try:
        A = mk_agent("A")
        rx, _ = mk_room("R3X", members=[A])
        ry, _ = mk_room("R3Y", members=[A])
        eps = {}
        for label, room in (("x", rx), ("y", ry)):
            r = json.loads(S.CreateEntity(json.dumps({
                "@type": "memory:Episode",
                "description": f"r20b3 graph episode {label} {_hex()}",
                "as:audience": room})))
            assert "error" not in r, r
            eps[label] = S._resolve_id(r["id"])
            made.append(eps[label])
        rd = env.run_dir(A)
        res = agent(env, rd, "local", None, [
            {"op": "session"},
            {"op": "search", "args": {"query": "", "types": ["Episode"],
                                      "audience": rx, "limit": 200}},
        ])
        made.append(res[0])
        sr = ok(res[1])
        got = {S._resolve_id(h.get("id") or h.get("@id")) for h in sr["results"]}
        assert eps["x"] in got, got                     # positive control
        assert eps["y"] not in got, f"room Y episode leaked into audience=X: {got}"
    finally:
        cleanup_graph(made)
        env.close()


# ── id-scoped cleanup of in-process fixtures ─────────────────────────
@test("r20 SHOULD 7: concurrent first appends to a head-less chain do not fork", preamble=False)
def t_no_head_concurrent_append():
    import threading
    from neptune_memory.vocab import MEMORY_SESSION
    made = []
    try:
        for rnd in range(4):
            owner = G._iri("session", f"s-r20c7{_hex()}")
            q(f"MERGE (s:`{MEMORY_SESSION}` {{id: $id}})", {"id": owner})
            made.append(owner)
            eps = []
            for k in range(2):
                e = G._episode_id()
                q(f"CREATE (e:`{MEMORY_EPISODE}` {{id: $id}})", {"id": e})
                eps.append(e)
                made.append(e)
            gate = threading.Barrier(2)
            errs = []
            def go(e):
                try:
                    gate.wait(10)
                    G.chain_append_episode(owner, e, attempts=6)
                except Exception as ex:   # recorded, asserted below
                    errs.append(repr(ex))
            ts = [threading.Thread(target=go, args=(e,)) for e in eps]
            [t.start() for t in ts]
            [t.join(60) for t in ts]
            assert errs == [], (rnd, errs)
            h = heads(owner)
            assert len(h) == 1 and h[0] in eps, (rnd, h)   # one head, no fork
            other = [e for e in eps if e != h[0]][0]
            assert out_edges(h[0], MEMORY_PRECEDED_BY) == [other], (rnd, h, other)
            assert out_edges(other, MEMORY_PRECEDED_BY) == []
            assert in_edges(other, MEMORY_CHAIN_HEAD) == []
            # Both branches stamp the owner (the write-write conflict item).
            mod = q(f"MATCH (s {{id:$id}}) RETURN s.`{DCTERMS_MODIFIED}` AS m",
                    {"id": owner})
            assert mod and mod[0]["m"], mod
    finally:
        cleanup_graph(made)


_CREATED.append(G._get_session_id())
delete_ids(_CREATED)
print(f"\n  Results: {_counts['pass']} passed, {_counts['fail']} failed")
sys.stdout.flush()
os._exit(1 if _counts["fail"] else 0)
