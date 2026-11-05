#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rooms T8, T9, T10: RoomPost error codes and redaction (graph-only).

Spec: features/rooms/rooms-test-spec.md §Harness, §Fixture, T8, T9, T10.
Design: features/rooms/rooms-design.md §3.5 (fixed error codes, redaction),
§4.1, §6 (current_agent_iri); posts are always in the
graph. Post-spec: W18-W21, W24.

No test doubles. Every failure is a real condition: file modes, symlinks
and an unroutable graph endpoint (http://192.0.2.1:8182). Since posts became
graph-only, RoomPost writes no local room file in any NEPTUNE_MEMORY_EPISODE_STORAGE
mode; the tests check that no room file appears.

Each RoomPost runs in its own OS process whose cwd is the poster's run
directory (spec §Harness identity), calling the MCP tool function from
neptune_memory.server (the same function the MCP server invokes).
Telemetry is read from the temp HOME telemetry JSONL; a missing record fails.

Graph hygiene: unique names (uuid suffix), preamble=False, deletes only ids
this file created, by id. Temp HOME permissions are restored
before cleanup.
"""
import glob
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid

# ── Local-endpoint guard ──────────────────
_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not _EP or not any(h in _EP for h in ("://localhost", "://127.0.0.1", "://[::1]")):
    print(f"FATAL: test_rooms_post_errors.py requires a local endpoint; "
          f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_EP!r}")
    sys.exit(1)
if os.environ.get("NEPTUNE_GRAPH_ID", "").startswith("g-"):
    print("FATAL: NEPTUNE_GRAPH_ID looks like a real graph; refusing to run")
    sys.exit(1)

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")
PY = sys.executable
UNREACHABLE = "http://192.0.2.1:8182"   # RFC 5737 TEST-NET (spec §Harness)

# ── Temp HOME before neptune_memory is imported ──────────────────────
REAL_HOME = os.path.expanduser("~")
for _k, _f in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"), ("AWS_CONFIG_FILE", "config")):
    _p = os.path.join(REAL_HOME, ".aws", _f)
    if _k not in os.environ and os.path.isfile(_p):
        os.environ[_k] = _p
TMP_HOME = tempfile.mkdtemp(prefix="rooms-post-errors-home-")
os.environ["HOME"] = TMP_HOME
os.environ.pop("XDG_RUNTIME_DIR", None)
os.environ.pop("NEPTUNE_MEMORY_EPISODE_DIR", None)
for _k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_TASK_ID"):
    os.environ.pop(_k, None)
os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "local"
os.environ.setdefault("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER") or "testuser")
SOCK = os.path.join(TMP_HOME, "episode-index.sock")
INDEX_DIR = os.path.join(TMP_HOME, "episode-index")
os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = SOCK
os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_PATH"] = INDEX_DIR
EPISODE_BASE = os.path.join(TMP_HOME, ".local", "share", "neptune-memory", "episodes")
TELEMETRY_BASE = os.path.join(TMP_HOME, ".local", "share", "neptune-memory", "telemetry")
# test/_path_guard.py only fills unset paths: point telemetry at this HOME.
os.environ["NEPTUNE_MEMORY_TELEMETRY_DIR"] = TELEMETRY_BASE


def _restore_modes(root):
    """Make every directory under root owner-writable again (chmod cases)."""
    for dp, dns, _ in os.walk(root, topdown=True):
        for d in dns:
            p = os.path.join(dp, d)
            if not os.path.islink(p):
                try:
                    os.chmod(p, 0o700)
                except OSError:
                    pass


import atexit  # noqa: E402
atexit.register(shutil.rmtree, TMP_HOME, True)
atexit.register(_restore_modes, TMP_HOME)   # runs first (LIFO)

sys.path.insert(0, os.path.join(PROJECT_DIR, "test"))
from harness import test, _server, IRI_BASE  # noqa: E402  (harness re-guards the endpoint)
import neptune_memory.rooms as rooms  # noqa: E402
from neptune_memory import session_identity  # noqa: E402
from neptune_memory.vocab import MEMORY_EPISODE  # noqa: E402

assert rooms.ROOM_RUN_ROOT.startswith(TMP_HOME), rooms.ROOM_RUN_ROOT

TAG = uuid.uuid4().hex[:8]
CREATED_IDS: list[str] = []
S: dict = {}
from neptune_memory.vocab import (  # noqa: E402
    AS_AUDIENCE as AUDIENCE, DCTERMS_DESC as DESC, DCTERMS_IS_PART_OF as IS_PART_OF,
    MEMORY_CHAIN_HEAD as CHAIN_HEAD, PROV_ATTRIBUTED_TO as ATTRIB,
)
# detect-secrets "AWS Access Key" plugin matches the quoted secret-key form.
RAW_SECRET = "Zq8vT1mN" + "4pR7sW2yB5cE" + "9hK3jL6oU0aXdFgHiJkL"
ALL_TEXTS: list[str] = []   # every post text sent (none may reach telemetry)


# ── Helpers ──────────────────────────────────────────────────────────

def _short(iri: str) -> str:
    return iri[len(IRI_BASE):].lstrip("/") if iri.startswith(IRI_BASE) else iri


def _org(iri: str) -> str:
    return iri.rsplit("/", 1)[-1]


def _secret_text(label):
    t = f'{label} {TAG} config aws_secret_access_key = "{RAW_SECRET}" end'
    ALL_TEXTS.append(t)
    return t


def _text(label):
    t = f"{label} post text {TAG} {uuid.uuid4().hex[:6]}"
    ALL_TEXTS.append(t)
    return t


def _base_env() -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = PROJECT_DIR + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _make_run_dir(label: str, agent_short) -> str:
    d = os.path.join(TMP_HOME, "runs", f"{label}-{TAG}")
    sd = os.path.join(d, rooms.ROOMS_STATE_DIR)
    os.makedirs(sd, mode=0o700, exist_ok=True)
    os.chmod(sd, 0o700)
    if agent_short is not None:
        fn = os.path.join(sd, "agent-iri")
        with open(fn, "w") as f:
            f.write(agent_short + "\n")
        os.chmod(fn, 0o600)
        # USI v10.1: the launcher writes one distinct session per agent run dir
        # (nothing mints a session on demand).
        session_identity.write_session_file(d, "session/s-" + secrets.token_hex(6))
    return d


_POSTER = textwrap.dedent(r"""
    import json, sys
    from neptune_memory.server import RoomPost
    print("RESULT " + json.dumps(json.loads(RoomPost(room=sys.argv[1], text=sys.argv[2]))))
""")


def _telemetry_records():
    out = []
    for f in sorted(glob.glob(os.path.join(TELEMETRY_BASE, "**", "*.jsonl"), recursive=True)):
        with open(f) as fh:
            for line in fh:
                if line.strip():
                    out.append(line.rstrip("\n"))
    return out


def _post(run_dir, room, text, mode, endpoint=None):
    """One RoomPost in its own process (cwd = run dir). Returns (response, telemetry record).

    mode is NEPTUNE_MEMORY_EPISODE_STORAGE; rooms ignore it."""
    env = _base_env()
    env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = mode
    env["NEPTUNE_MEMORY_SCOPE_ID"] = S["P"]
    if endpoint:
        env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = endpoint
    before = set(_telemetry_records())
    r = subprocess.run([PY, "-c", _POSTER, room, text], cwd=run_dir, env=env,
                       capture_output=True, text=True, timeout=180)
    # §3.5: "RoomPost catches every exception ... nothing reaches @_telemetry as an exception"
    assert r.returncode == 0, f"poster rc={r.returncode}\nstdout={r.stdout}\nstderr={r.stderr[-3000:]}"
    lines = [l for l in r.stdout.splitlines() if l.startswith("RESULT ")]
    assert lines, f"no RESULT line\nstdout={r.stdout}\nstderr={r.stderr[-3000:]}"
    resp = json.loads(lines[-1][len("RESULT "):])
    new = [json.loads(l) for l in _telemetry_records() if l not in before]
    tel = [t for t in new if t.get("Tool") == "RoomPost"]
    assert len(tel) == 1, f"expected one RoomPost telemetry record, got {len(tel)}: {new}"
    if isinstance(resp.get("id"), str) and resp["id"].startswith(IRI_BASE):
        CREATED_IDS.append(resp["id"])
    return resp, tel[0]


def _assert_error_telemetry(tel, code):
    # T8/T9: "telemetry record ... Status=error, ErrorCategory=validation_error,
    # error_message = <fixed code>"
    assert tel.get("Status") == "error", tel
    assert tel.get("ErrorCategory") == "validation_error", tel
    assert tel.get("error_message") == code, tel


def _room_file(room_iri):
    o = _org(room_iri)
    fs = glob.glob(os.path.join(EPISODE_BASE, "**", f"{o}_{o}.jsonl*"), recursive=True)
    assert len(fs) <= 1, fs
    return fs[0] if fs else None


def _graph_node(nid):
    rows = _server._raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{DESC}` AS d, labels(n) AS l",
                              {"id": nid})
    return rows[0] if rows else None


def _graph_has_suffix(eid):
    """No node anywhere in the container whose id ends with this episode's local id."""
    return bool(_server._raw_query("MATCH (n) WHERE n.id ENDS WITH $s RETURN n.id AS id LIMIT 1",
                                   {"s": "/episode/" + eid.rsplit("/", 1)[-1]}))


def _audience_posts(room_iri):
    return sorted(r["id"] for r in _server._raw_query(
        f"MATCH (e)-[:`{AUDIENCE}`]->(r {{id: $id}}) RETURN e.id AS id", {"id": room_iri}))


def _chain_head(room_iri):
    return [r["id"] for r in _server._raw_query(
        f"MATCH (r {{id: $id}})-[:`{CHAIN_HEAD}`]->(e) RETURN e.id AS id", {"id": room_iri})]


def _tree(root):
    out = set()
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            out.add(os.path.join(dp, n))
    return out


def _files(root):
    """Regular files and symlinks under root (directories excluded: importing the
    server may create empty episode directories; "writes nothing" is about records)."""
    out = set()
    for dp, _, fns in os.walk(root):
        for n in fns:
            out.add(os.path.join(dp, n))
    return out


def _graph_state(room_iri):
    return (_audience_posts(room_iri), _chain_head(room_iri))


def _retry_conflict(fn):
    for attempt in range(5):
        out = fn()
        if "ConflictException" not in out:
            return out
        time.sleep(1 + attempt)
    return out


def _create_agent(label):
    r = json.loads(_retry_conflict(lambda: _server.ActorCreate(
        kind="agent", name=f"rooms-err-{label}-{TAG}")))
    aid = _server._resolve_id(r.get("id") or r.get("@id"))
    CREATED_IDS.append(aid)
    return aid


def _create_room(label, members):
    r = json.loads(_retry_conflict(lambda: _server.CreateEntity(json.dumps({
        "@type": ["org:Organization", "memory:Room"], "name": f"{label}-{TAG}",
        "description": f"{label} room (post errors fixture)",
        "org:hasMember": [_short(m) for m in members]}))))
    assert "error" not in r, r
    rid = _server._resolve_id(r.get("id") or r.get("@id"))
    CREATED_IDS.append(rid)
    CREATED_IDS.extend(_chain_head(rid))
    return rid


def _scan():
    # T9: "no telemetry record contains the post text" (checked last, over every record)
    recs = _telemetry_records()
    assert recs, "no telemetry records at all"
    for line in recs:
        assert RAW_SECRET not in line, line
        for t in ALL_TEXTS:
            if t.strip():
                assert t not in line, f"post text in telemetry: {t!r}"


class Reader:
    """A room member taking turns through the real hooks/userPromptSubmit."""

    def __init__(self, label, agent):
        self.label = label
        # _make_run_dir writes the reader's own session file
        # ({cwd}/neptune-memory-state/session-id, USI v10.1).
        self.cwd = _make_run_dir(f"reader-{label}", _short(agent))

    def turn(self, mode):
        env = _base_env()
        env.update({"NEPTUNE_MEMORY_AGENT": self.label, "NEPTUNE_MEMORY_EPISODE_STORAGE": mode,
                    "AWS_DEFAULT_REGION": os.environ.get("AWS_DEFAULT_REGION", "us-east-1")})
        env.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
        env.pop("NEPTUNE_MEMORY_SESSION_ID", None)
        env.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)
        payload = json.dumps({"hook_event_name": "userPromptSubmit", "cwd": self.cwd,
                              "prompt": "continue"})
        res = subprocess.run([PY, HOOK], input=payload, capture_output=True, text=True,
                             env=env, cwd=self.cwd, timeout=90)
        assert res.returncode == 0, f"hook rc={res.returncode}: {res.stderr}"
        return res.stdout


# ── Fixture ──────────────────────────────────────────────────────────

@test("setup: scope P, agents A/B/C, rooms, run dirs", preamble=False)
def setup():
    sc = json.loads(_server.ScopeCreate(name=f"rooms-err-P-{TAG}", kind="project"))
    S["P"] = _server._resolve_id(sc.get("id") or sc.get("@id"))
    CREATED_IDS.append(S["P"])
    S["A"], S["B"], S["C"] = _create_agent("A"), _create_agent("B"), _create_agent("C")
    members = [S["A"], S["B"], S["C"]]
    for k in ("Scaling", "Gr", "Redact"):
        S[k] = _create_room(k, members)
    S["runA"] = _make_run_dir("A", _short(S["A"]))


# ── T8 ───────────────────────────────────────────────────────────────

def _t8_case(label, build):
    """build(state_dir) shapes the run directory's neptune-memory-state."""
    run = os.path.join(TMP_HOME, "runs", f"t8-{label}-{TAG}")
    os.makedirs(run, mode=0o700)
    build(os.path.join(run, rooms.ROOMS_STATE_DIR))
    return run


def _w(sd, content, fmode=0o600, dmode=0o700):
    os.makedirs(sd, mode=0o700)
    if content is not None:
        with open(os.path.join(sd, "agent-iri"), "w") as f:
            f.write(content)
        os.chmod(os.path.join(sd, "agent-iri"), fmode)
    os.chmod(sd, dmode)


def _symfile(sd):
    os.makedirs(sd, mode=0o700)
    real = os.path.join(TMP_HOME, f"real-agent-iri-{TAG}")
    with open(real, "w") as f:
        f.write(_short(S["A"]) + "\n")
    os.chmod(real, 0o600)
    os.symlink(real, os.path.join(sd, "agent-iri"))


def _fifo(sd):
    os.makedirs(sd, mode=0o700)
    os.mkfifo(os.path.join(sd, "agent-iri"), 0o600)


def _symdir(sd):
    real = os.path.join(TMP_HOME, f"real-state-{TAG}")
    os.makedirs(real, mode=0o700)
    with open(os.path.join(real, "agent-iri"), "w") as f:
        f.write(_short(S["A"]) + "\n")
    os.chmod(os.path.join(real, "agent-iri"), 0o600)
    os.symlink(real, sd)


@test("T8: unknown identity (9 run-dir shapes) -> unknown_identity, nothing written, telemetry", preamble=False)
def t8_unknown_identity():
    room = S["Scaling"]
    cases = {
        # T8: "E posts to Scaling" (run directory with no agent-iri file)
        "E-no-file": lambda sd: _w(sd, None),
        # T8: "an empty agent-iri"
        "empty": lambda sd: _w(sd, ""),
        # T8: "a value that does not match actor/AG-…"
        "not-agent": lambda sd: _w(sd, "actor/ORG-12345678\n"),
        # T8: "an IRI with no SoftwareAgent node"
        "no-node": lambda sd: _w(sd, f"actor/AG-{uuid.uuid4().hex[:8]}\n"),
        # T8: "a symlinked agent-iri"
        "symlink-file": _symfile,
        # T8: "a group-writable agent-iri"
        "group-writable": lambda sd: _w(sd, _short(S["A"]) + "\n", fmode=0o620),
        # T8: "a symlinked neptune-memory-state directory"
        "symlink-dir": _symdir,
        # T8: "a world-writable neptune-memory-state directory"
        "world-writable-dir": lambda sd: _w(sd, _short(S["A"]) + "\n", dmode=0o707),
        # AutoSDE ses-5cb7756c989f: a FIFO agent-iri must not block (O_NONBLOCK).
        "fifo-file": _fifo,
    }
    for label, build in cases.items():
        run = _t8_case(label, build)
        g0, files0, runroot0 = _graph_state(room), _files(EPISODE_BASE), _tree(rooms.ROOM_RUN_ROOT)
        text = _text(f"T8-{label}")
        resp, tel = _post(run, room, text, "both")
        # T8: "Each returns {"error": "unknown_identity"} and writes nothing."
        assert resp == {"error": "unknown_identity"}, (label, resp)
        assert _graph_state(room) == g0, f"{label}: graph audience/chain changed"
        assert not _server._raw_query(
            f"MATCH (n:`{MEMORY_EPISODE}`) WHERE n.`{DESC}` = $t RETURN n.id AS id", {"t": text}), label
        assert _files(EPISODE_BASE) == files0, f"{label}: episode tree changed"
        assert _tree(rooms.ROOM_RUN_ROOT) == runroot0, f"{label}: room run root changed"
        assert _room_file(room) is None, label
        # T8: "telemetry record ... Status=error, ErrorCategory=validation_error,
        # error_message = "unknown_identity""
        _assert_error_telemetry(tel, "unknown_identity")
    # Control: the valid identity posts fine to the same room (the cases fail on identity alone).
    r, tel = _post(S["runA"], room, _text("T8-control"), "local")
    assert "error" not in r and r["storage"] == "graph", r
    assert _chain_head(room) == [r["id"]] and _room_file(room) is None, r
    assert tel["Status"] == "success", tel


# ── T9 ───────────────────────────────────────────────────────────────

@test("T9: graph unreachable, every episode-storage mode -> graph_write_failed, no posted, nothing written", preamble=False)
def t9_graph_unreachable():
    room = S["Gr"]
    for mode in ("local", "both", "graph"):
        g0, files0 = _graph_state(room), _files(EPISODE_BASE)
        text = _text(f"T9-unreach-{mode}")
        resp, tel = _post(S["runA"], room, text, mode, endpoint=UNREACHABLE)
        # T9: "Graph endpoint unreachable, any mode: {"error": "graph_write_failed",
        # "id": …} with no posted field and no record in the room file"
        # Post-spec (W21): "graph mode unreachable -> {"error":"graph_write_failed",
        # "id":…} with no exception text"
        assert resp.get("error") == "graph_write_failed", (mode, resp)
        assert set(resp) == {"error", "id"}, (mode, resp)
        assert "posted" not in resp
        assert _room_file(room) is None, f"{mode}: room file written"
        assert _files(EPISODE_BASE) == files0, f"{mode}: episode tree changed"
        assert _graph_state(room) == g0, f"{mode}: graph changed"
        assert not _graph_has_suffix(resp["id"]), mode
        _assert_error_telemetry(tel, "graph_write_failed")


@test("T9: empty text -> empty_text, writes nothing", preamble=False)
def t9_empty_text():
    room = S["Gr"]
    for text in ("", "   \n\t "):
        g0, files0, rr0 = _graph_state(room), _files(EPISODE_BASE), _tree(rooms.ROOM_RUN_ROOT)
        resp, tel = _post(S["runA"], room, text, "both")
        # T9: "Empty text: {"error": "empty_text"}, writes nothing."
        assert resp == {"error": "empty_text"}, resp
        assert (_graph_state(room), _files(EPISODE_BASE), _tree(rooms.ROOM_RUN_ROOT)) == (g0, files0, rr0)
        _assert_error_telemetry(tel, "empty_text")


@test("T9: no telemetry record contains any post text or the raw secret", preamble=False)
def t9_telemetry_scan():
    _scan()



# ── T10 ──────────────────────────────────────────────────────────────

@test("T10: secret -> graph node and feed hold only redacted text; no room file", preamble=False)
def t10_redaction_every_sink():
    room = S["Redact"]
    reader = Reader("rC", S["C"])
    reader.turn("local")                      # first turn: sets C's cursor
    text = _secret_text("T10")
    resp, tel = _post(S["runA"], room, text, "local")
    # T10: "the response reports the redaction"
    assert "error" not in resp and resp["storage"] == "graph", resp
    assert resp.get("redacted") and all("redacted" in w for w in resp["redacted"]), resp
    assert tel["Status"] == "success", tel
    # no local room file, so no local sink can hold the secret.
    assert _room_file(room) is None, _room_file(room)
    # T10: "the graph node"
    node = _graph_node(resp["id"])
    assert node and "[REDACTED:" in (node["d"] or "") and RAW_SECRET not in json.dumps(node), node
    props = _server._raw_query("MATCH (n {id: $id}) RETURN properties(n) AS p", {"id": resp["id"]})
    assert RAW_SECRET not in json.dumps(props), props
    # T10: "the feed rendering"
    out = reader.turn("local")
    assert resp["id"].rsplit("/", 1)[-1] in out, f"post not in feed:\n{out}"
    assert RAW_SECRET not in out and "[REDACTED:" in out, out


@test("final telemetry scan after the redaction case", preamble=False)
def final_scan():
    _scan()


# ── Teardown ─────────────────────────────────────────────────────────

@test("teardown: delete created ids (posts, sessions, rooms, agents), restore modes", preamble=False)
def teardown():
    posts = set()
    for k in ("Scaling", "Gr", "Redact"):
        posts.update(_audience_posts(S[k]))
    sessions = set()
    for p in posts:
        for row in _server._raw_query(
                f"MATCH (e {{id: $id}})-[:`{IS_PART_OF}`]->(s) WHERE s.id CONTAINS '/session/' "
                "RETURN s.id AS id", {"id": p}):
            sessions.add(row["id"])
    for nid in list(posts) + list(sessions) + CREATED_IDS:
        _server._raw_query("MATCH (n {id: $id}) DETACH DELETE n", {"id": nid})
    _restore_modes(TMP_HOME)
    shutil.rmtree(TMP_HOME, ignore_errors=True)
    assert not os.path.exists(TMP_HOME)
