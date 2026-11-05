#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rooms K1-K8: real kiro-cli agents launched by the fleet scripts.

Plan: features/rooms/rooms-test-spec.md "Real kiro-cli integration tests".
Agents are created with tmux-window-create --start (real launch command:
bin/setup deploy, kiro-cli, hooks, MCP server) in a private tmux server, on
the shard's local graph. One step at a time; a turn ends when the agent's
stop hook records its HookExecution. Assertions read the graph, the run
directory's neptune-memory-state/ and the agent's own hook telemetry, never
the model's reply text. A missing precondition FAILS (no skip).

Shard: nm-shard-12b (needs_neptune, kiro_auth).
"""
import glob
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_DIR)

if os.environ.get("NEPTUNE_GRAPH_ID") != "local":
    print("FATAL: NEPTUNE_GRAPH_ID must be 'local'"); sys.exit(1)
ENDPOINT = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not ENDPOINT.startswith(("http://localhost", "http://127.0.0.1")):
    print(f"FATAL: local endpoint required, got {ENDPOINT!r}"); sys.exit(1)
for exe in ("tmux", "kiro-cli", "jq"):
    if not shutil.which(exe):
        print(f"FAIL: {exe} not installed"); sys.exit(1)

# Submit() writes the dispatch queue under HOME: the supervisor below runs with
# the private HOME, so this process must too (set before the import).
_HOME0 = tempfile.mkdtemp(prefix="rooms-live-")
os.environ["HOME"] = os.path.join(_HOME0, "home")
os.makedirs(os.environ["HOME"])
import neptune_memory.server as S  # noqa: E402
from neptune_memory import session_identity  # noqa: E402
from neptune_memory.vocab import (  # noqa: E402
    MEMORY_CHAIN_HEAD, PROV, MEMORY_EPISODE, MEMORY_ROOM, AS_AUDIENCE)

TMUXBIN = os.path.join(PROJECT_DIR, "bin", "tmux")
SESSION = "rooms-live"
TURN_TIMEOUT = 300
READY_TIMEOUT = 180
RUN = uuid.uuid4().hex[:6]
ROOT = _HOME0
HOME = os.environ["HOME"]
WS = os.path.join(HOME, ".neptune-memory", "workspace.json")
os.makedirs(os.path.dirname(WS))
os.makedirs(os.path.join(ROOT, "tmux"), mode=0o700)

# tmux-window-create runs graph calls under $NEPTUNE_MEMORY_HOME/.venv
# (CI has no .venv): same shim as bin/tmux/run-tests-safe.sh.
NMHOME = os.path.join(ROOT, "nm-home")
os.makedirs(os.path.join(NMHOME, ".venv", "bin"))
for d in ("neptune_memory", "bin", "hooks", "resources"):
    os.symlink(os.path.join(PROJECT_DIR, d), os.path.join(NMHOME, d))
_py = os.path.join(NMHOME, ".venv", "bin", "python3")
with open(_py, "w") as f:
    f.write(f"#!/bin/sh\nexec {shutil.which('python3')} \"$@\"\n")
os.chmod(_py, 0o755)

ENV = {**os.environ, "HOME": HOME, "TMUX_TMPDIR": os.path.join(ROOT, "tmux"),
       "TMUX_BELL_SESSION": SESSION, "NEPTUNE_TMUX_SESSION": SESSION,
       "NEPTUNE_MEMORY_WORKSPACE": WS, "NEPTUNE_MEMORY_HOME": NMHOME,
       "PYTHONPATH": PROJECT_DIR}
ENV.pop("TMUX", None)
ENV.pop("NEPTUNE_MEMORY_SESSION_ID", None)
ENV.pop("NEPTUNE_MEMORY_EPISODE_STORAGE", None)
# One episode-index daemon for every process here (agents, the supervisor's
# named worker, this harness), as on a fleet host: conversation episodes in
# episode storage local are indexed by it. bin/setup cannot start one in the
# image (no <checkout>/.venv). Pin the socket so no child resolves another
# path. Room posts are graph-only and never use it.
ENV.pop("XDG_RUNTIME_DIR", None)
DAEMON_SOCK = os.path.join(HOME, ".local", "share", "neptune-memory", "episode-index.sock")
ENV["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = DAEMON_SOCK
os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = DAEMON_SOCK

# Pinned so each post does not depend on which model "auto" picks; the
# cheapest GA model keeps the ~20 turns per gate run small in credits.
KIRO_MODEL = "claude-haiku-4.5"

# Fleet template shape (workspace.json commands.kiro) without a credential step. The
# episode storage mode comes from the run dir's .mode (harness input, per
# agent); room posts ignore it.
KIRO_CMD = (
    "(export NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=" + ENDPOINT +
    " NEPTUNE_MEMORY_EPISODE_STORAGE=$(cat .mode) NEPTUNE_MEMORY_TELEMETRY_DIR=$PWD/tel"
    " && python3 " + os.path.join(PROJECT_DIR, "bin", "setup") +
    " --graph-id local --no-slack-bridge --no-supervisor >setup.log 2>&1"
    " && kiro-cli chat --agent ${AGENT} --require-mcp-startup --trust-all-tools"
    " --model " + KIRO_MODEL + ")")
with open(WS, "w") as f:
    json.dump({"$schema": "neptune-memory-workspace-v2", "session": SESSION,
               "commands": {"kiro": KIRO_CMD}, "windows": []}, f)

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1; print(f"  ✓ {name}")
    else:
        FAIL += 1; print(f"  ✗ {name}: {detail}")
    return cond


def sh(*args, timeout=180):
    return subprocess.run(list(args), env=ENV, capture_output=True, text=True,
                          timeout=timeout, cwd=TMUXBIN)


def tmux(*args):
    return sh("tmux", *args, timeout=20)


def pane_idle(target):
    r = sh("bash", "-c", 'source "$1" && _pane_is_idle "$2"', "_",
           os.path.join(TMUXBIN, "lib-pane-idle.sh"), target, timeout=20)
    return r.returncode == 0


def _j(r):
    return json.loads(r)


def gq(q, params=None):
    r = _j(S.GraphQuery(cypher=q, params=params or {}))
    assert isinstance(r, list) or "error" not in r, r
    return r if isinstance(r, list) else r.get("results", r.get("rows", []))


def short(iri):
    return iri.rsplit("/", 1)[-1] if iri else iri


class Agent:
    def __init__(self, label, mode):
        self.label, self.mode = label, mode
        # Under HOME: worker-loop refuses a named agent's dir outside HOME.
        self.dir = os.path.join(HOME, label)
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, ".mode"), "w") as f:
            f.write(mode)
        self.stops_seen = 0
        self.iri = None

    # ── telemetry ──
    def hook_records(self, name):
        out = []
        for p in glob.glob(os.path.join(self.dir, "tel", "**", "*.jsonl"), recursive=True):
            with open(p, errors="replace") as f:
                for ln in f:
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    if r.get("Tool") == "HookExecution" and r.get("hook_name") == name:
                        out.append(r)
        out.sort(key=lambda r: r["_aws"]["Timestamp"])
        return out

    def state(self):
        p = os.path.join(self.dir, "neptune-memory-state", "room-feed-state.json")
        try:
            with open(p) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    # ── lifecycle ──
    def wait_ready(self):
        t0 = time.time()
        while time.time() - t0 < READY_TIMEOUT:
            cap = tmux("capture-pane", "-t", f"{SESSION}:={self.label}", "-p", "-S", "-8").stdout
            cmd = tmux("display-message", "-t", f"{SESSION}:={self.label}", "-p",
                       "#{pane_current_command}").stdout.strip()
            full = tmux("capture-pane", "-t", f"{SESSION}:={self.label}", "-p").stdout
            if "Switch to V3 today" in full:
                # kiro-cli V2's V3 ease-in prompt (options: Switch, Remind me
                # later, Don't ask again). It blocks the launch until answered;
                # "Don't ask again" persists in HOME (hydra-20261015-233515 K1).
                for k in ("Down", "Down", "Enter"):
                    tmux("send-keys", "-t", f"{SESSION}:={self.label}", k)
                    time.sleep(0.5)
                time.sleep(3)
                continue
            if "Yes, and don't ask again" in full:
                # First launch in a fresh HOME: kiro-cli asks to confirm
                # --trust-all-tools; "don't ask again" persists in HOME.
                for k in ("Down", "Down", "Enter"):
                    tmux("send-keys", "-t", f"{SESSION}:={self.label}", k)
                    time.sleep(0.5)
                time.sleep(3)
                continue
            # The fleet's idle test (lib-pane-idle.sh): the lowest input line
            # shows exactly the placeholder, not a "›" from resumed history.
            if cmd.startswith("kiro") and pane_idle(f"{SESSION}:={self.label}"):
                time.sleep(2)
                return True
            time.sleep(2)
        print(tmux("capture-pane", "-t", f"{SESSION}:={self.label}", "-p").stdout[-2000:])
        return False

    def create(self):
        r = sh(os.path.join(TMUXBIN, "tmux-window-create"), "--label", self.label,
               "--dir", self.dir, "--start", timeout=300)
        ok = r.returncode == 0
        if not ok:
            print(r.stdout[-1500:], r.stderr[-1500:])
        with open(WS) as f:
            ent = [w for w in json.load(f)["windows"] if w["label"] == self.label]
        self.iri = ent[0].get("agent_iri") if ent else None
        return ok and self.wait_ready()

    def wait_idle(self, timeout=120):
        """Wait for the fleet idle test (lib-pane-idle.sh): park and stop
        refuse an agent whose pane is not back at its prompt, which lags the
        stop hook by a few seconds."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if pane_idle(f"{SESSION}:={self.label}"):
                return True
            time.sleep(2)
        return False

    def stop(self):
        idle = self.wait_idle()
        r = sh(os.path.join(TMUXBIN, "tmux-agent-stop"), self.label, timeout=120)
        if r.returncode:
            # Keep the screen stop judged, so a refusal's cause is on record.
            print(f"wait_idle={idle}", r.stdout[-800:], r.stderr[-800:])
            print(tmux("capture-pane", "-J", "-t", f"{SESSION}:={self.label}", "-p").stdout[-3000:])
        return r.returncode == 0

    def start(self):
        r = sh(os.path.join(TMUXBIN, "tmux-agent-start"), self.label, timeout=300)
        return r.returncode == 0 and self.wait_ready()

    def park(self):
        idle = self.wait_idle()
        r = sh(os.path.join(TMUXBIN, "tmux-window-park"), self.label, timeout=180)
        if r.returncode:
            # Keep the screen park judged, so a refusal's cause is on record.
            print(f"wait_idle={idle}", r.stdout[-800:], r.stderr[-800:])
            print(tmux("capture-pane", "-J", "-t", f"{SESSION}:={self.label}", "-p").stdout[-3000:])
        return r.returncode == 0

    def turn(self, prompt):
        """Paste one prompt; return this turn's userPromptSubmit record.

        The turn is complete when a stop record newer than that record
        exists (a late stop record from a /quit cannot end the next turn).
        """
        ups_before = len(self.hook_records("userPromptSubmit"))
        if not self.wait_ready():
            return None
        # The paste must land in the input line. A resumed kiro-cli shows its
        # input line before it accepts input and drops early pastes.
        landed = False
        for _ in range(30):
            buf = f"rooms-live-{uuid.uuid4().hex[:6]}"
            sh("tmux", "set-buffer", "-b", buf, prompt)
            tmux("paste-buffer", "-d", "-b", buf, "-t", f"{SESSION}:={self.label}")
            time.sleep(1.5)
            # The input area only: the last non-blank lines of the screen
            # (history above holds earlier prompts with the same text).
            lines = [ln for ln in tmux("capture-pane", "-t", f"{SESSION}:={self.label}",
                                       "-p").stdout.splitlines() if ln.strip()]
            tail = " ".join(ln.strip() for ln in lines[-3:])
            if prompt[:30] in tail and "ask a question or describe" not in tail:
                landed = True
                break
            time.sleep(3)
        if not landed:
            print(f"  (paste never landed for {self.label})")
            return None
        tmux("send-keys", "-t", f"{SESSION}:={self.label}", "Enter")
        t0 = time.time()
        while time.time() - t0 < TURN_TIMEOUT:
            ups = self.hook_records("userPromptSubmit")
            if len(ups) > ups_before:
                rec = ups[ups_before]
                ts = rec["_aws"]["Timestamp"]
                if any(r["_aws"]["Timestamp"] > ts for r in self.hook_records("stop")):
                    time.sleep(3)  # let the pane return to the prompt
                    return rec
            time.sleep(3)
        print(f"  (turn timed out for {self.label})")
        print(tmux("capture-pane", "-t", f"{SESSION}:={self.label}", "-p").stdout[-2000:])
        return None

    def post(self, room, token):
        return self.turn(
            f"Call the RoomPost tool exactly once with room=\"{room}\" and "
            f"text=\"{token}\". Do not call any other tool. Then reply OK.")


def post_by_token(token):
    rows = gq(
        # Posts only (as:audience -> a room): the stop hook's conversation
        # episode of the posting turn also contains the token.
        "MATCH (e:`" + MEMORY_EPISODE + "`)-[:`" + AS_AUDIENCE + "`]->(:`" + MEMORY_ROOM + "`) "
        "WHERE e.`http://purl.org/dc/terms/description` CONTAINS $t "
        "OPTIONAL MATCH (e)-[:`" + PROV + "wasAttributedTo`]->(a) RETURN e.id AS id, a.id AS author",
        {"t": token})
    return rows


def room_records(room):
    """The room's local JSONL records (none since room posts went graph-only; K8 checks it)."""
    files = sorted(glob.glob(os.path.join(
        HOME, ".local", "share", "neptune-memory", "episodes", "**",
        f"{short(room)}_{short(room)}.jsonl"), recursive=True))
    out = []
    for f in files:
        for ln in open(f, errors="replace"):
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    return out


def find_post(mode, room, token):
    """Posts are in the graph whatever the episode storage *mode* ."""
    return post_by_token(token)


def head_in(mode, room):
    """The room's graph chain head, in every episode storage *mode*."""
    return head_of(room)


def head_of(room):
    rows = gq("MATCH (r:`" + MEMORY_ROOM + "` {id:$r})-[:`" + MEMORY_CHAIN_HEAD + "`]->(h) RETURN h.id AS h",
              {"r": room})
    return rows[0]["h"] if rows else None


def make_room(name, members):
    r = _j(S.CreateEntity(jsonld=json.dumps({
        "@type": ["org:Organization", "memory:Room"], "name": name,
        "description": f"K test room {name}",
        "org:hasMember": members})))
    assert "error" not in r, r
    return r["id"]


def rec_ok(rec, first, posts):
    return (rec is not None and rec.get("room_feed") == "ok"
            and rec.get("room_feed_first_turn") is first
            and rec.get("room_feed_posts") == posts)


def desc(rec):
    if rec is None:
        return "no userPromptSubmit record"
    return {k: rec.get(k) for k in ("room_feed", "room_feed_first_turn", "room_feed_posts")}


def cursor(agent, room):
    st = agent.state() or {}
    return (st.get("cursors") or {}).get(room)


def same(a, b):
    return bool(a) and bool(b) and short(a) == short(b)


def run_pair(la, lb, mode, room_name, full):
    print(f"\n── mode={mode} ({la.label}, {lb.label}) ──")
    # K1
    for a in (la, lb):
        if not check(f"K1 {a.label} launched by tmux-window-create --start", a.create()):
            return
        p = os.path.join(a.dir, "neptune-memory-state", "agent-iri")
        try:
            fst, dst = os.stat(p), os.stat(os.path.dirname(p))
            with open(p) as f:
                content = f.read()
        except OSError as e:
            check(f"K1 {a.label} agent-iri written by the launcher", False, str(e)); return
        check(f"K1 {a.label} agent-iri = entry agent_iri, 0600 in 0700",
              content == f"{a.iri}\n" and stat.S_IMODE(fst.st_mode) == 0o600
              and stat.S_IMODE(dst.st_mode) == 0o700,
              f"{content!r} vs {a.iri!r} {oct(fst.st_mode)} {oct(dst.st_mode)}")
    room = make_room(room_name, [la.iri, lb.iri])
    room_c = "actor/" + short(room)

    def one(token):
        return find_post(mode, room, token)

    # K2
    rec = la.turn("Reply with the single word READY.")
    st = la.state() or {}
    check("K2 first turn: ok, first_turn, 0 posts", rec_ok(rec, True, 0), desc(rec))
    want = head_in(mode, room)  # the opening post (genesis head), every mode
    # USI v10.1: tmux-window-create --start writes the run dir's session-id
    # before kiro-cli starts (nm-run-state), so turn 1 already saves it.
    la_sid = session_identity.read_session_id(la.dir)
    check("K2 state: session = launcher's session-id, cursor = room head",
          la_sid is not None and st.get("session_id") == la_sid
          and (same(cursor(la, room), want) if want else not cursor(la, room)), st)
    lb.turn("Reply with the single word READY.")  # LB's own first turn

    # K3
    t1 = f"K3-{RUN}-{mode}-P1"
    lb.post(room_c, t1)
    p1 = one(t1)
    check("K3 P1 attributed to LB, room head = P1",
          len(p1) == 1 and same(p1[0]["author"], lb.iri) and same(head_in(mode, room), p1[0]["id"]), p1)
    check(f"K8 episode storage {mode}: P1 is on the graph and no room file exists",
          len(p1) == 1 and not room_records(room), room_records(room))
    rec = la.turn("Reply with the single word READY.")
    check("K3 LA turn 2: not first turn, 1 post", rec_ok(rec, False, 1), desc(rec))
    check("K3 LA cursor = P1", p1 and same(cursor(la, room), p1[0]["id"]), la.state())
    if not full:
        return

    # K4
    rec = la.turn("Reply with the single word READY.")
    st = la.state() or {}
    check("K4 LA turn 3: 0 posts", rec_ok(rec, False, 0), desc(rec))
    check("K4 saved session id is the launcher's (non-null, unchanged)",
          bool(st.get("session_id")) and st.get("session_id") == session_identity.read_session_id(la.dir),
          st)

    # K5
    check("K5 stop LA", la.stop())
    t2 = f"K5-{RUN}-P2"
    lb.post(room_c, t2)
    p2 = one(t2)
    check("K5 start LA", la.start())
    rec = la.turn("Reply with the single word READY.")
    check("K5 LA turn 4 after restart: 1 post", rec_ok(rec, False, 1), desc(rec))
    check("K5 LA cursor = P2", p2 and same(cursor(la, room), p2[0]["id"]), la.state())
    rec = la.turn("Reply with the single word READY.")
    check("K5 LA turn 5: 0 posts (no repeat)", rec_ok(rec, False, 0), desc(rec))

    # K7 (own post) before K6, so LB is still live for nothing else
    t4 = f"K7-{RUN}-P4"
    la.post(room_c, t4)
    p4 = one(t4)
    check("K7 P4 attributed to LA", p4 and same(p4[0]["author"], la.iri), p4)
    rec = la.turn("Reply with the single word READY.")
    check("K7 own post not shown", rec_ok(rec, False, 0), desc(rec))
    check("K7 cursor = P4", p4 and same(cursor(la, room), p4[0]["id"]), la.state())

    # K6: named dispatch to parked LB
    if not check("K6 park LB", lb.park()):
        return
    t3 = f"K6-{RUN}-P3"
    scope = _j(S.ScopeCreate(name=f"rooms-live-{RUN}", kind="feature"))["id"]
    task = _j(S.TaskCreate(
        title=f"Post {t3} to the room",
        description=(f"Call the RoomPost tool exactly once with room=\"{room_c}\" and "
                     f"text=\"{t3}\". Then mark this task done."),
        assigned_to=lb.iri, scope_id=short(scope), priority="low"))
    tid = short(task["id"])
    sup = subprocess.Popen(
        [sys.executable, os.path.join(PROJECT_DIR, "bin", "worker-supervisor"),
         "--max-workers", "2", "--worker-agent", "NeptuneMemory",
         f"--worker-options=--trust-all-tools --model {KIRO_MODEL}", "--allow-local"],
        # No NEPTUNE_MEMORY_EPISODE_STORAGE: fleet workers set none (local).
        env={**ENV, "PATH": TMUXBIN + ":" + ENV["PATH"],
             "NEPTUNE_MEMORY_TELEMETRY_DIR": os.path.join(lb.dir, "tel")},
        stdout=open(os.path.join(ROOT, "supervisor.log"), "w"), stderr=subprocess.STDOUT,
        preexec_fn=os.setsid)
    try:
        sub = _j(S.Submit(task_id=tid))
        check("K6 Submit accepted", "error" not in sub, sub)
        status = ""
        for _ in range(60):
            time.sleep(5)
            status = (_j(S.TaskGet(task_id=tid, mode="status")).get("task") or {}).get("status", "")
            if status in ("done", "failed", "blocked"):
                break
        if not check("K6 named task done", status == "done", status):
            print(_j(S.TaskGet(task_id=tid, mode="brief")))
    finally:
        try:
            os.killpg(os.getpgid(sup.pid), signal.SIGTERM)
        except OSError:
            pass
        sup.wait(timeout=20)
    p3 = one(t3)
    # The headless named worker's post is on the graph and is
    # the room's chain head.
    check("K6 P3 on the graph, attributed to LB, room head = P3",
          len(p3) == 1 and same(p3[0]["author"], lb.iri)
          and same(head_of(room), p3[0]["id"]), p3)
    rec = la.turn("Reply with the single word READY.")
    check("K6 LA sees the named worker's post", rec_ok(rec, False, 1), desc(rec))
    check("K6 cursor = P3", p3 and same(cursor(la, room), p3[0]["id"]), la.state())


def start_daemon():
    """Start the shared episode-index daemon; return the Popen once healthy."""
    from neptune_memory.episode_index.daemon import _health_check
    d = subprocess.Popen([sys.executable, "-m", "neptune_memory.episode_index"],
                         env=ENV, cwd=PROJECT_DIR,
                         stdout=open(os.path.join(ROOT, "daemon.log"), "w"),
                         stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    for _ in range(60):
        if _health_check(DAEMON_SOCK):
            return d
        if d.poll() is not None:
            break
        time.sleep(0.5)
    raise RuntimeError("episode-index daemon not healthy; see daemon.log")


def room_post_errors():
    """RoomPost error records from every agent's (and the worker's) telemetry."""
    out = []
    for p in glob.glob(os.path.join(HOME, "*", "tel", "**", "*.jsonl"), recursive=True):
        for ln in open(p, errors="replace"):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("Tool") == "RoomPost" and r.get("Status") != "success":
                out.append((r.get("error_type"), r.get("session_id")))
    return out


def main():
    daemon = None
    try:
        daemon = start_daemon()
        # Plain shells with a "$ " prompt: tmux-agent-start only launches into
        # a pane at a shell prompt it recognizes (the image's root "#" is not).
        tmux("new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50")
        tmux("set-option", "-g", "default-command", "env PS1='$ ' bash --norc --noprofile")
        # Full sequence with episode storage local, the fleet default (no
        # NEPTUNE_MEMORY_EPISODE_STORAGE: the parked dispatch below inherits
        # none either); K8 repeats K1-K3 with episode storage graph. Posts go
        # to the graph in both.
        run_pair(Agent("LA", "local"), Agent("LB", "local"), "local", f"KRoom-{RUN}", True)
        run_pair(Agent("LC", "graph"), Agent("LD", "graph"), "graph", f"KRoomG-{RUN}", False)
        # Every post must succeed outright.
        errs = room_post_errors()
        check("all RoomPost calls succeeded", not errs, errs)
    except Exception as e:  # noqa: BLE001
        check("harness", False, f"{type(e).__name__}: {e}")
    finally:
        tmux("kill-server")
        if daemon is not None:
            try:
                os.killpg(os.getpgid(daemon.pid), signal.SIGTERM)
            except OSError:
                pass
        if FAIL:
            for p in (glob.glob(os.path.join(HOME, "*", "setup.log"))
                      + [os.path.join(ROOT, "supervisor.log"), os.path.join(ROOT, "daemon.log")]):
                if os.path.exists(p):
                    print(f"--- {p}\n" + open(p, errors="replace").read()[-1500:])
        shutil.rmtree(ROOT, ignore_errors=True)
    print(f"\n  Results: {PASS} passed, {FAIL} failed")
    os._exit(1 if FAIL or not PASS else 0)


if __name__ == "__main__":
    main()
