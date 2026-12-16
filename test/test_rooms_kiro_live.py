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

A pytest file: collecting it needs no graph, tmux, kiro-cli or jq. Each
check() of the former script is one pytest case, in the script's order: the
local-storage pair (K1-K7, K6), the graph-storage pair (K1-K3, K8), then the
RoomPost error check. The cases share the agents and posts in module globals.
The module fixture fails every case (never skips) when the target is not the
local graph or tmux, kiro-cli or jq is missing, then builds the private HOME,
tmux server and episode-index daemon the script built.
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

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")

TMUXBIN = os.path.join(PROJECT_DIR, "bin", "tmux")
SESSION = "rooms-live"
TURN_TIMEOUT = 300
READY_TIMEOUT = 180
RUN = uuid.uuid4().hex[:6]
# Pinned so each post does not depend on which model "auto" picks; the
# cheapest GA model keeps the ~20 turns per gate run small in credits.
KIRO_MODEL = "claude-haiku-4.5"

# Bound by rooms_env (the script set them at import): the endpoint, the
# server/session_identity modules and vocabulary names, the private HOME
# tree, the child env and the episode-index daemon socket.
ENDPOINT = S = session_identity = None
MEMORY_CHAIN_HEAD = PROV = MEMORY_EPISODE = MEMORY_ROOM = AS_AUDIENCE = None
ROOT = HOME = WS = NMHOME = ENV = DAEMON_SOCK = KIRO_CMD = None
#: The module's HOME, which pin_module_home (test/conftest.py) puts back for
#: every test: _isolated_home gives each test its own, and Submit() writes the
#: dispatch queue under HOME, where the supervisor (started with this HOME)
#: must find it.
TMP_HOME = None
pytestmark = pytest.mark.usefixtures("pin_module_home")

#: Failed checks; any failure makes teardown print the setup, supervisor
#: and daemon logs, as the script did.
FAIL = 0


@pytest.fixture(scope="module", autouse=True)
def rooms_env():
    """The script's import-time checks and setup, then main()'s: the
    episode-index daemon and the private tmux server. Teardown is main()'s
    finally (kill the tmux server, the daemon and any supervisor, print the
    logs when a check failed, remove the tree), then os.environ, sys.path
    and graph.py's module caches are restored: another file may share the
    pytest process."""
    global ENDPOINT, S, session_identity, MEMORY_CHAIN_HEAD, PROV, MEMORY_EPISODE
    global MEMORY_ROOM, AS_AUDIENCE, ROOT, HOME, WS, NMHOME, ENV, DAEMON_SOCK, KIRO_CMD
    global TMP_HOME
    if os.environ.get("NEPTUNE_GRAPH_ID") != "local":
        pytest.fail("FATAL: NEPTUNE_GRAPH_ID must be 'local'", pytrace=False)
    ENDPOINT = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ENDPOINT.startswith(("http://localhost", "http://127.0.0.1")):
        pytest.fail(f"FATAL: local endpoint required, got {ENDPOINT!r}", pytrace=False)
    for exe in ("tmux", "kiro-cli", "jq"):
        if not shutil.which(exe):
            pytest.fail(f"FAIL: {exe} not installed", pytrace=False)

    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    saved_caches = None
    daemon = None
    try:
        sys.path.insert(0, PROJECT_DIR)
        # Submit() writes the dispatch queue under HOME: the supervisor below
        # runs with the private HOME, so this process must too (set before the
        # import).
        ROOT = tempfile.mkdtemp(prefix="rooms-live-")
        os.environ["HOME"] = os.path.join(ROOT, "home")
        os.makedirs(os.environ["HOME"])
        TMP_HOME = os.environ["HOME"]
        import neptune_memory.graph as _g
        # Saved before the server import, so what that import sets is undone too.
        saved_caches = {k: getattr(_g, k) for k in _GRAPH_CACHES if hasattr(_g, k)}
        import neptune_memory.server as _S
        from neptune_memory import session_identity as _si
        from neptune_memory import vocab as _v
        S, session_identity = _S, _si
        MEMORY_CHAIN_HEAD, PROV, MEMORY_EPISODE, MEMORY_ROOM, AS_AUDIENCE = (
            _v.MEMORY_CHAIN_HEAD, _v.PROV, _v.MEMORY_EPISODE, _v.MEMORY_ROOM, _v.AS_AUDIENCE)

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

        # Parked dispatch (K6) relaunches a named agent with config.yaml
        # supervisor.named_agent_engine (design G8, default v2). The agents here
        # run kiro-cli's V3 engine (fresh HOME + --trust-all-tools; #57), and a
        # resume cannot cross engines (neptune_memory/config.py:56), so pin v3
        # before K1's bin/setup writes the published default (setup never
        # overwrites a present key). Without it LB is relaunched as
        # `--agent-engine v2 --resume-id <v3 id>` and never shows a prompt:
        # tmux-dispatch-task exits 5 after 60 s, "MCP not ready".
        # Written directly, not via neptune_memory.config: its CONFIG_DIR was
        # fixed at import, before NEPTUNE_MEMORY_HOME points here. Merged into
        # any existing file so other keys survive; mode 0600 as save_config.
        import yaml
        _cfg_path = os.path.join(NMHOME, "config.yaml")
        _cfg = {}
        if os.path.exists(_cfg_path):
            with open(_cfg_path) as f:
                _cfg = yaml.safe_load(f) or {}
        _cfg.setdefault("supervisor", {})["named_agent_engine"] = "v3"
        _fd = os.open(_cfg_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(_fd, 0o600)
        with os.fdopen(_fd, "w") as f:
            yaml.dump(_cfg, f, default_flow_style=False, sort_keys=False)

        ENV = {**os.environ, "HOME": HOME, "TMUX_TMPDIR": os.path.join(ROOT, "tmux"),
               "TMUX_BELL_SESSION": SESSION, "NEPTUNE_TMUX_SESSION": SESSION,
               "NEPTUNE_MEMORY_WORKSPACE": WS, "NEPTUNE_MEMORY_HOME": NMHOME,
               "PYTHONPATH": PROJECT_DIR}
        ENV.pop("TMUX", None)
        ENV.pop("NEPTUNE_MEMORY_SESSION_ID", None)
        ENV.pop("NEPTUNE_MEMORY_EPISODE_STORAGE", None)
        # One episode-index daemon for every process here (agents, the
        # supervisor's named worker, this harness), as on a fleet host:
        # conversation episodes in episode storage local are indexed by it.
        # bin/setup cannot start one in the image (no <checkout>/.venv). Pin
        # the socket so no child resolves another path. Room posts are
        # graph-only and never use it.
        ENV.pop("XDG_RUNTIME_DIR", None)
        DAEMON_SOCK = os.path.join(HOME, ".local", "share", "neptune-memory", "episode-index.sock")
        ENV["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = DAEMON_SOCK
        os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = DAEMON_SOCK

        # Fleet template shape (workspace.json commands.kiro) without a
        # credential step. The episode storage mode comes from the run dir's
        # .mode (harness input, per agent); room posts ignore it.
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

        # main(): a daemon failure was the script's "harness" check, so no
        # case ran.
        try:
            daemon = start_daemon()
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"harness: {type(e).__name__}: {e}", pytrace=False)
        # Plain shells with a "$ " prompt: tmux-agent-start only launches into
        # a pane at a shell prompt it recognizes (the image's root "#" is not).
        tmux("new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50")
        tmux("set-option", "-g", "default-command", "env PS1='$ ' bash --norc --noprofile")
        yield
    finally:
        if ENV is not None:
            tmux("kill-server")
        _stop_supervisor()
        if daemon is not None:
            try:
                os.killpg(os.getpgid(daemon.pid), signal.SIGTERM)
            except OSError:
                pass
        if FAIL and HOME and ROOT:
            for p in (glob.glob(os.path.join(HOME, "*", "setup.log"))
                      + [os.path.join(ROOT, "supervisor.log"), os.path.join(ROOT, "daemon.log")]):
                if os.path.exists(p):
                    print(f"--- {p}\n" + open(p, errors="replace").read()[-1500:])
        if ROOT:
            shutil.rmtree(ROOT, ignore_errors=True)
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        if saved_caches is not None:
            import neptune_memory.graph as _g
            for k, v in saved_caches.items():
                setattr(_g, k, v)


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


_PARENT_SCOPE = []


def _parent_scope():
    """One Project scope per run: tmux-window-create refuses a new agent
    without a scope."""
    if not _PARENT_SCOPE:
        r = _j(S.ScopeCreate(name=f"rooms-live-parent-{RUN}", kind="project"))
        _PARENT_SCOPE.append(r["id"].rsplit("/", 1)[-1])
    return _PARENT_SCOPE[0]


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
                # "Don't ask again" persists in HOME.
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
               "--dir", self.dir, "--start", "--parent-scope", _parent_scope(), timeout=300)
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




# ── Cases ─────────────────────────────────────────────────────────────
#
# One case per check() of the script, in its order. A case whose check
# failed fails in its body. Where the script returned from run_pair after a
# failed check (K1 launch, K1 agent-iri file, K6 park), the rest of that
# pair's cases fail as not run; where an exception ended the script's
# main() (its "harness" check), every later case fails as not run.

#: Per-pair state shared across cases, as run_pair's locals were.
PAIRS = {
    "local": {"labels": ("LA", "LB"), "room_name": f"KRoom-{RUN}", "full": True},
    "graph": {"labels": ("LC", "LD"), "room_name": f"KRoomG-{RUN}", "full": False},
}
#: The exception that ended the script's run ("harness"), if any.
_ABORTED = None
#: The K6 worker supervisor, while it runs.
_SUP = None
_CHECKS = []


def check(name, cond, detail=""):
    """The script's check(): record the result; the case asserts it at its end."""
    global FAIL
    if cond:
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}: {detail}")
        _CHECKS.append(f"{name}: {detail}")
    return cond


def _stop_supervisor():
    global _SUP
    sup, _SUP = _SUP, None
    if sup is None:
        return
    try:
        os.killpg(os.getpgid(sup.pid), signal.SIGTERM)
    except OSError:
        pass
    sup.wait(timeout=20)


def _case(mode, fn):
    """Run one case's steps, then fail it if its check failed."""
    global _ABORTED, FAIL
    if _ABORTED is not None:
        FAIL += 1
        pytest.fail(f"not run: the run stopped at harness: {_ABORTED}", pytrace=False)
    p = PAIRS.get(mode)
    if p is not None and p.get("stopped"):
        FAIL += 1
        pytest.fail(f"not run: mode={mode} pair stopped after {p['stopped']!r} failed",
                    pytrace=False)
    _CHECKS.clear()
    try:
        fn(p)
    except Exception as e:  # noqa: BLE001  (the script's "harness" check)
        _ABORTED = f"{type(e).__name__}: {e}"
        check("harness", False, _ABORTED)
    failed = list(_CHECKS)
    _CHECKS.clear()
    if failed:
        pytest.fail("; ".join(failed), pytrace=False)


def _agents(p):
    """The pair's two agents, made on first use (main() made them as it
    called run_pair)."""
    if "la" not in p:
        la_label, lb_label = p["labels"]
        p["la"] = Agent(la_label, _mode(p))
        p["lb"] = Agent(lb_label, _mode(p))
        print(f"\n── mode={_mode(p)} ({p['la'].label}, {p['lb'].label}) ──")
    return p["la"], p["lb"]


def _mode(p):
    return "local" if p is PAIRS["local"] else "graph"


def _one(p, token):
    return find_post(_mode(p), p["room"], token)


# K1
def _k1_launched(p, which):
    a = _agents(p)[which]
    if not check(f"K1 {a.label} launched by tmux-window-create --start", a.create()):
        p["stopped"] = f"K1 {a.label} launched"


def _k1_iri(p, which):
    a = _agents(p)[which]
    path = os.path.join(a.dir, "neptune-memory-state", "agent-iri")
    try:
        fst, dst = os.stat(path), os.stat(os.path.dirname(path))
        with open(path) as f:
            content = f.read()
    except OSError as e:
        check(f"K1 {a.label} agent-iri written by the launcher", False, str(e))
        p["stopped"] = f"K1 {a.label} agent-iri written by the launcher"
        return
    check(f"K1 {a.label} agent-iri = entry agent_iri, 0600 in 0700",
          content == f"{a.iri}\n" and stat.S_IMODE(fst.st_mode) == 0o600
          and stat.S_IMODE(dst.st_mode) == 0o700,
          f"{content!r} vs {a.iri!r} {oct(fst.st_mode)} {oct(dst.st_mode)}")


# K2
def _k2_first_turn(p):
    la, lb = _agents(p)
    p["room"] = make_room(p["room_name"], [la.iri, lb.iri])
    p["room_c"] = "actor/" + short(p["room"])
    rec = la.turn("Reply with the single word READY.")
    p["st"] = la.state() or {}
    check("K2 first turn: ok, first_turn, 0 posts", rec_ok(rec, True, 0), desc(rec))


def _k2_state(p):
    la, lb = _agents(p)
    room, st = p["room"], p["st"]
    want = head_in(_mode(p), room)  # the opening post (genesis head), every mode
    # USI v10.1: tmux-window-create --start writes the run dir's session-id
    # before kiro-cli starts (nm-run-state), so turn 1 already saves it.
    la_sid = session_identity.read_session_id(la.dir)
    check("K2 state: session = launcher's session-id, cursor = room head",
          la_sid is not None and st.get("session_id") == la_sid
          and (same(cursor(la, room), want) if want else not cursor(la, room)), st)
    lb.turn("Reply with the single word READY.")  # LB's own first turn


# K3 / K8
def _k3_p1(p):
    la, lb = _agents(p)
    t1 = f"K3-{RUN}-{_mode(p)}-P1"
    lb.post(p["room_c"], t1)
    p1 = p["p1"] = _one(p, t1)
    check("K3 P1 attributed to LB, room head = P1",
          len(p1) == 1 and same(p1[0]["author"], lb.iri)
          and same(head_in(_mode(p), p["room"]), p1[0]["id"]), p1)


def _k8_p1_graph(p):
    room, p1 = p["room"], p["p1"]
    check(f"K8 episode storage {_mode(p)}: P1 is on the graph and no room file exists",
          len(p1) == 1 and not room_records(room), room_records(room))


def _k3_la_turn2(p):
    la, _ = _agents(p)
    rec = la.turn("Reply with the single word READY.")
    check("K3 LA turn 2: not first turn, 1 post", rec_ok(rec, False, 1), desc(rec))


def _k3_la_cursor(p):
    la, _ = _agents(p)
    p1 = p["p1"]
    check("K3 LA cursor = P1", p1 and same(cursor(la, p["room"]), p1[0]["id"]), la.state())


# K4
def _k4_turn3(p):
    la, _ = _agents(p)
    rec = la.turn("Reply with the single word READY.")
    p["st"] = la.state() or {}
    check("K4 LA turn 3: 0 posts", rec_ok(rec, False, 0), desc(rec))


def _k4_session(p):
    la, _ = _agents(p)
    st = p["st"]
    check("K4 saved session id is the launcher's (non-null, unchanged)",
          bool(st.get("session_id")) and st.get("session_id") == session_identity.read_session_id(la.dir),
          st)


# K5
def _k5_stop(p):
    la, _ = _agents(p)
    check("K5 stop LA", la.stop())


def _k5_start(p):
    la, lb = _agents(p)
    t2 = f"K5-{RUN}-P2"
    lb.post(p["room_c"], t2)
    p["p2"] = _one(p, t2)
    check("K5 start LA", la.start())


def _k5_turn4(p):
    la, _ = _agents(p)
    rec = la.turn("Reply with the single word READY.")
    check("K5 LA turn 4 after restart: 1 post", rec_ok(rec, False, 1), desc(rec))


def _k5_cursor(p):
    la, _ = _agents(p)
    p2 = p["p2"]
    check("K5 LA cursor = P2", p2 and same(cursor(la, p["room"]), p2[0]["id"]), la.state())


def _k5_turn5(p):
    la, _ = _agents(p)
    rec = la.turn("Reply with the single word READY.")
    check("K5 LA turn 5: 0 posts (no repeat)", rec_ok(rec, False, 0), desc(rec))


# K7 (own post) before K6, so LB is still live for nothing else
def _k7_p4(p):
    la, _ = _agents(p)
    t4 = f"K7-{RUN}-P4"
    la.post(p["room_c"], t4)
    p4 = p["p4"] = _one(p, t4)
    check("K7 P4 attributed to LA", p4 and same(p4[0]["author"], la.iri), p4)


def _k7_own(p):
    la, _ = _agents(p)
    rec = la.turn("Reply with the single word READY.")
    check("K7 own post not shown", rec_ok(rec, False, 0), desc(rec))


def _k7_cursor(p):
    la, _ = _agents(p)
    p4 = p["p4"]
    check("K7 cursor = P4", p4 and same(cursor(la, p["room"]), p4[0]["id"]), la.state())


# K6: named dispatch to parked LB
def _k6_park(p):
    _, lb = _agents(p)
    if not check("K6 park LB", lb.park()):
        p["stopped"] = "K6 park LB"


def _k6_submit(p):
    global _SUP
    _, lb = _agents(p)
    room_c = p["room_c"]
    t3 = p["t3"] = f"K6-{RUN}-P3"
    scope = _j(S.ScopeCreate(name=f"rooms-live-{RUN}", kind="feature"))["id"]
    task = _j(S.TaskCreate(
        title=f"Post {t3} to the room",
        description=(f"Call the RoomPost tool exactly once with room=\"{room_c}\" and "
                     f"text=\"{t3}\". Then mark this task done."),
        assigned_to=lb.iri, scope_id=short(scope), priority="low"))
    tid = p["tid"] = short(task["id"])
    _SUP = subprocess.Popen(
        [sys.executable, "-u", os.path.join(PROJECT_DIR, "bin", "worker-supervisor"),
         "--max-workers", "2", "--worker-agent", "NeptuneMemory",
         f"--worker-options=--trust-all-tools --model {KIRO_MODEL}", "--allow-local"],
        # No NEPTUNE_MEMORY_EPISODE_STORAGE: fleet workers set none (local).
        env={**ENV, "PATH": TMUXBIN + ":" + ENV["PATH"],
             "NEPTUNE_MEMORY_TELEMETRY_DIR": os.path.join(lb.dir, "tel")},
        stdout=open(os.path.join(ROOT, "supervisor.log"), "w"), stderr=subprocess.STDOUT,
        preexec_fn=os.setsid)
    try:
        sub = _j(S.Submit(task_id=tid))
    except BaseException:
        _stop_supervisor()   # the script's finally around the K6 wait
        raise
    check("K6 Submit accepted", "error" not in sub, sub)


def _is_telemetry_line(line):
    """An EMF telemetry record (neptune_memory/telemetry.py), one JSON object
    per line starting with its "_aws" block."""
    return line.lstrip().startswith('{"_aws"')


def _tail_file(path, limit=6000, drop_telemetry=False):
    """Print the end of ``path`` for a failure report.

    ``drop_telemetry`` leaves out EMF telemetry lines first: in the
    supervisor's log they fill the whole tail and hide its own messages
    (12b run 2026-11-30.2, K6 blocked)."""
    try:
        with open(path, errors="replace") as f:
            text = f.read()
    except OSError as e:
        text = f"({type(e).__name__}: {e})"
    else:
        if drop_telemetry:
            lines = text.splitlines(keepends=True)
            kept = [ln for ln in lines if not _is_telemetry_line(ln)]
            text = "".join(kept)
            path = f"{path}, {len(lines) - len(kept)} telemetry lines left out"
    print(f"--- {path} (last {limit} chars) ---\n{text[-limit:]}")


def _staging_capture(label):
    """The screen of ``label``'s staging pane, or None when there is none.

    A parked dispatch (tmux-dispatch-task) starts kiro-cli in window
    ``parked-<label>`` of a ``<session>-staging-N`` session and waits for its
    prompt. On a timeout (rc 5, task blocked) its rollback kills that window,
    and the worker's stderr goes nowhere (worker-supervisor starts it with
    DEVNULL), so the only record of why kiro-cli was not ready is a capture
    taken during the wait. Diagnostics only: a tmux error returns None (an
    exception here would stop the run as a harness failure)."""
    try:
        r = tmux("list-windows", "-a", "-F", "#{session_name}\t#{window_name}\t#{pane_id}")
        for line in r.stdout.splitlines():
            sess, _, rest = line.partition("\t")
            name, _, pane = rest.partition("\t")
            if name == f"parked-{label}" and pane:
                cap = tmux("capture-pane", "-J", "-p", "-t", pane, "-S", "-60").stdout
                return f"{sess}:{name} ({pane}) at {time.strftime('%H:%M:%SZ', time.gmtime())}", cap
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _k6_failure_report(p, lb, last_staging):
    """Why K6's named task did not finish: the task, the supervisor's own log
    lines, the staging pane's last screen and the named worker's logs."""
    print(_j(S.TaskGet(task_id=p["tid"], mode="brief")))
    # A blocked parked dispatch (rc 5) carries the dispatch script's
    # timeout diagnostics in its outcome: the pane's screen at the timeout,
    # its processes and kiro-cli's log tails. Printed as text, not JSON.
    try:
        outcome = (_j(S.TaskGet(task_id=p["tid"], mode="status")).get("task") or {}).get("outcome")
    except Exception as e:  # noqa: BLE001 — diagnostics only
        outcome = f"({type(e).__name__}: {e})"
    print(f"--- task outcome ---\n{outcome or '(none)'}")
    # Printed here, in the case's own output: the module teardown's
    # dump is swallowed, and it is the only record of why the
    # supervisor did not dispatch.
    _tail_file(os.path.join(ROOT, "supervisor.log"), drop_telemetry=True)
    if last_staging:
        where, cap = last_staging
        print(f"--- last staging pane capture, {where} ---\n{cap[-4000:]}")
    else:
        print("--- no staging pane parked-%s was seen during the wait ---" % lb.label)
    try:
        print("--- tmux windows now ---\n"
              + tmux("list-windows", "-a", "-F", "#{session_name}:#{window_index}:#{window_name}").stdout)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"--- tmux windows now: {type(e).__name__}: {e} ---")
    # worker-loop's per-task log for a named worker (.worker-logs/).
    for log in sorted(glob.glob(os.path.join(lb.dir, ".worker-logs", "*.log")))[-2:]:
        _tail_file(log, limit=3000, drop_telemetry=True)


def _k6_done(p):
    _, lb = _agents(p)
    tid = p["tid"]
    last_staging = None
    try:
        status = ""
        for _ in range(60):
            time.sleep(5)
            status = (_j(S.TaskGet(task_id=tid, mode="status")).get("task") or {}).get("status", "")
            if status in ("done", "failed", "blocked"):
                break
            # Keep the newest screen: a blocked dispatch removes the pane.
            last_staging = _staging_capture(lb.label) or last_staging
        if not check("K6 named task done", status == "done", status):
            _k6_failure_report(p, lb, last_staging)
    finally:
        _stop_supervisor()


def _k6_p3(p):
    _, lb = _agents(p)
    p3 = p["p3"] = _one(p, p["t3"])
    # The headless named worker's post is on the graph and is
    # the room's chain head.
    check("K6 P3 on the graph, attributed to LB, room head = P3",
          len(p3) == 1 and same(p3[0]["author"], lb.iri)
          and same(head_of(p["room"]), p3[0]["id"]), p3)


def _k6_la_sees(p):
    la, _ = _agents(p)
    rec = la.turn("Reply with the single word READY.")
    check("K6 LA sees the named worker's post", rec_ok(rec, False, 1), desc(rec))


def _k6_cursor(p):
    la, _ = _agents(p)
    p3 = p["p3"]
    check("K6 cursor = P3", p3 and same(cursor(la, p["room"]), p3[0]["id"]), la.state())


# ── mode=local (LA, LB): the full sequence with episode storage local, the
# fleet default (no NEPTUNE_MEMORY_EPISODE_STORAGE: the parked dispatch
# inherits none either).

def test_01_local_K1_LA_launched_by_tmux_window_create_start():
    _case("local", lambda p: _k1_launched(p, 0))


def test_02_local_K1_LA_agent_iri_entry_agent_iri_0600_in_0700():
    _case("local", lambda p: _k1_iri(p, 0))


def test_03_local_K1_LB_launched_by_tmux_window_create_start():
    _case("local", lambda p: _k1_launched(p, 1))


def test_04_local_K1_LB_agent_iri_entry_agent_iri_0600_in_0700():
    _case("local", lambda p: _k1_iri(p, 1))


def test_05_local_K2_first_turn_ok_first_turn_0_posts():
    _case("local", _k2_first_turn)


def test_06_local_K2_state_session_launchers_session_id_cursor_room_head():
    _case("local", _k2_state)


def test_07_local_K3_P1_attributed_to_LB_room_head_P1():
    _case("local", _k3_p1)


def test_08_local_K8_episode_storage_local_P1_on_graph_no_room_file():
    _case("local", _k8_p1_graph)


def test_09_local_K3_LA_turn_2_not_first_turn_1_post():
    _case("local", _k3_la_turn2)


def test_10_local_K3_LA_cursor_P1():
    _case("local", _k3_la_cursor)


def test_11_local_K4_LA_turn_3_0_posts():
    _case("local", _k4_turn3)


def test_12_local_K4_saved_session_id_is_the_launchers():
    _case("local", _k4_session)


def test_13_local_K5_stop_LA():
    _case("local", _k5_stop)


def test_14_local_K5_start_LA():
    _case("local", _k5_start)


def test_15_local_K5_LA_turn_4_after_restart_1_post():
    _case("local", _k5_turn4)


def test_16_local_K5_LA_cursor_P2():
    _case("local", _k5_cursor)


def test_17_local_K5_LA_turn_5_0_posts_no_repeat():
    _case("local", _k5_turn5)


def test_18_local_K7_P4_attributed_to_LA():
    _case("local", _k7_p4)


def test_19_local_K7_own_post_not_shown():
    _case("local", _k7_own)


def test_20_local_K7_cursor_P4():
    _case("local", _k7_cursor)


def test_21_local_K6_park_LB():
    _case("local", _k6_park)


def test_22_local_K6_Submit_accepted():
    _case("local", _k6_submit)


def test_23_local_K6_named_task_done():
    _case("local", _k6_done)


def test_24_local_K6_P3_on_the_graph_attributed_to_LB_room_head_P3():
    _case("local", _k6_p3)


def test_25_local_K6_LA_sees_the_named_workers_post():
    _case("local", _k6_la_sees)


def test_26_local_K6_cursor_P3():
    _case("local", _k6_cursor)


# ── mode=graph (LC, LD): K8 repeats K1-K3 with episode storage graph. Posts
# go to the graph in both.

def test_27_graph_K1_LC_launched_by_tmux_window_create_start():
    _case("graph", lambda p: _k1_launched(p, 0))


def test_28_graph_K1_LC_agent_iri_entry_agent_iri_0600_in_0700():
    _case("graph", lambda p: _k1_iri(p, 0))


def test_29_graph_K1_LD_launched_by_tmux_window_create_start():
    _case("graph", lambda p: _k1_launched(p, 1))


def test_30_graph_K1_LD_agent_iri_entry_agent_iri_0600_in_0700():
    _case("graph", lambda p: _k1_iri(p, 1))


def test_31_graph_K2_first_turn_ok_first_turn_0_posts():
    _case("graph", _k2_first_turn)


def test_32_graph_K2_state_session_launchers_session_id_cursor_room_head():
    _case("graph", _k2_state)


def test_33_graph_K3_P1_attributed_to_LB_room_head_P1():
    _case("graph", _k3_p1)


def test_34_graph_K8_episode_storage_graph_P1_on_graph_no_room_file():
    _case("graph", _k8_p1_graph)


def test_35_graph_K3_LA_turn_2_not_first_turn_1_post():
    _case("graph", _k3_la_turn2)


def test_36_graph_K3_LA_cursor_P1():
    _case("graph", _k3_la_cursor)


# Every post must succeed outright.
def test_37_all_RoomPost_calls_succeeded():
    def body(_p):
        errs = room_post_errors()
        check("all RoomPost calls succeeded", not errs, errs)
    _case(None, body)


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
