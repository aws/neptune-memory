#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""USI session-identity integration gates T-SESS-11..14 (design Layers 1, 2a, 3b).

  T-SESS-11  Interactive convergence with the MCP server env stripped (F8)
  T-SESS-12  Session survives a redeploy (F1, Layout)
  T-SESS-13  Every launch path satisfies the contract (2a)
  T-SESS-14  Named dispatch reuses the agent's session (3b)

Engine: pinned to kiro-cli V2. Every real kiro launch passes
``--agent-engine v2`` explicitly and the run asserts the engine actually used
(V2: no ``~/.kiro/sessions/<sha256(cwd)[:16]>/`` under the temp HOME).

Isolation (WORKER-GUIDE hard rules 1 and 8):
  - every case runs with a temp HOME (kiro auth DB copied in, nothing else),
  - tmux goes through a PATH shim that forces a private socket,
  - ``crontab`` is shimmed to refuse, ``bin/setup`` runs with --no-supervisor,
  - the graph is the CI sidecar only: NEPTUNE_GRAPH_ID must be ``local``.
T-SESS-13 stubs kiro-cli; its creates register the agent and its scope, so it needs the local graph too.
T-SESS-11/12/14 need the Neptune sidecar and kiro auth: run on Fargate CI
(shards nm-shard-13a..13c), never on another agent's local container.

Pass criteria check side effects (files, graph nodes, hook logs), never the
agent's reply (Engine Dimension rule 3).

Not a test module itself (leading underscore): the entry files
test/test_sess_11.py, test_sess_12.py, test_sess_13.py and test_sess_14.py
each run one gate, so each fits one Fargate shard.

Usage (Fargate shard sets these):
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:8192 \\
        python3 test/test_sess_11.py
    python3 test/_sess_integration.py --only 13    # T-SESS-13 (stub kiro)
"""
import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
BIN_TMUX = REPO / "bin" / "tmux"
PY = sys.executable
REAL_HOME = os.environ.get("HOME", "")
KIRO_AUTH = Path(REAL_HOME) / ".local" / "share" / "kiro-cli" / "data.sqlite3"
ENGINE = "v2"  # USI merge gates run on V2

# Process isolation (G11b M2, worker guide rule 1). This process calls server
# tools in-process (TaskCreate, ScopeCreate, queries); neptune_memory writes
# audit/episodes/telemetry/config under Path.home(). Point HOME at a temp dir
# BEFORE any neptune_memory import, so nothing lands under the real HOME. The
# real HOME is used only to copy the kiro auth file (read-only). The process
# is not an agent: no session env, and a cwd with no state file (G11b m1:
# disk checks must never see an inherited session env; T-UNIT-18).
#
# All of it happens in _begin(), not at import: the test_sess_*.py pytest
# files import this module at collection, which must touch nothing.
TEST_HOME = None
_CWD = None
_REAL_NM = Path(REAL_HOME) / ".local" / "share" / "neptune-memory"
_GUARDED = ("audit", "episodes", "telemetry")



_NM_HOME = None
_PARENT_SCOPE = None


def _parent_scope():
    """S-... of one Project scope per run: tmux-window-create refuses a new
    agent without a scope, so the cases create agents under it."""
    global _PARENT_SCOPE
    if _PARENT_SCOPE is None:
        from neptune_memory.server import ScopeCreate
        r = json.loads(ScopeCreate(name=f"sess-integ-{secrets.token_hex(6)}", kind="project"))
        _PARENT_SCOPE = r["id"].rsplit("/", 1)[-1]
    return _PARENT_SCOPE


def _nm_home():
    """A root whose .venv/bin/python3 runs PY, linking this checkout's code."""
    global _NM_HOME
    if _NM_HOME is None:
        root = Path(tempfile.mkdtemp(prefix="nm-sess-integ-nmhome-"))
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / "neptune_memory").symlink_to(REPO / "neptune_memory")
        (root / "resources").symlink_to(REPO / "resources")
        py = root / ".venv" / "bin" / "python3"
        py.write_text(f"#!/bin/sh\nexec {PY} \"$@\"\n")
        py.chmod(0o755)
        _NM_HOME = root
    return _NM_HOME

def _real_home_snapshot():
    """{path: (mtime_ns, size)} of every file under the real HOME's
    neptune-memory audit/episodes/telemetry dirs."""
    snap = {}
    for k in _GUARDED:
        base = _REAL_NM / k
        if base.is_dir():
            for f in base.rglob("*"):
                try:
                    if f.is_file():
                        st = f.stat()
                        snap[str(f)] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    pass
    return snap


_REAL_SNAP0 = None
si = None  # neptune_memory.session_identity, imported by _begin() after HOME is set


def _disk_sid(d):
    """The state file's content, read directly (never env > disk; G11b m1)."""
    f = si.session_file(d)
    try:
        v = f.read_text().strip() if f is not None else ""
    except OSError:
        return None
    return si.short_id(v) if v and si.valid_session_id(v) else None

MEMORY = "http://aws.amazon.com/neptune/memory/vocab#"
DCTERMS = "http://purl.org/dc/terms/"

# Which gates to run: NM_SESS_ONLY (set by the test_sess_*.py entry files,
# one Fargate shard each: the kiro cases do not fit one 900 s shard) or --only.
ONLY = None
if os.environ.get("NM_SESS_ONLY"):
    ONLY = {s.strip() for s in os.environ["NM_SESS_ONLY"].split(",")}
elif "--only" in sys.argv:
    ONLY = {s.strip() for s in sys.argv[sys.argv.index("--only") + 1].split(",")}

PASS = FAIL = SKIP = 0
RESULTS = []


#: Every gate case in definition order: (name, key, fn). run_case registers;
#: _run_selected() (the script) or the test_sess_*.py pytest files run them.
CASES = []


def run_case(name, key):
    def deco(fn):
        CASES.append((name, key, fn))
        return fn
    return deco


def _run_one(name, fn):
    """Run one case the way the script always has: count, report, go on."""
    global PASS, FAIL, SKIP
    print(f"\n── {name}")
    try:
        r = fn()
        if r == "SKIP":
            SKIP += 1
            RESULTS.append((name, "SKIP"))
            print(f"  - {name}: SKIP")
        else:
            PASS += 1
            RESULTS.append((name, "PASS"))
            print(f"  ✓ {name}")
    except Exception as e:  # report and continue
        import traceback
        traceback.print_exc()
        FAIL += 1
        RESULTS.append((name, f"FAIL: {e}"))
        print(f"  ✗ {name}: {e}")


def _run_selected():
    """The script path: every registered case of the selected gates, in order."""
    for name, key, fn in CASES:
        if ONLY and key not in ONLY:
            continue
        _run_one(name, fn)


_SAVED = None


def _begin(only=None):
    """The process isolation the script used to do at import (see the
    comment above TEST_HOME), then the graph preconditions. ``only``: the
    gates to run (the pytest files pass their own); default ONLY."""
    global TEST_HOME, _CWD, _REAL_SNAP0, si, ONLY, _GRAPH_SKIP, _SAVED
    if only is not None:
        ONLY = set(only)
    _SAVED = (os.environ.copy(), os.getcwd())
    TEST_HOME = Path(tempfile.mkdtemp(prefix="nm-sess-integ-proc-home-"))
    os.environ["HOME"] = str(TEST_HOME)
    for _k in ("NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_MEMORY_AUDIT_DIR",
               "NEPTUNE_MEMORY_EPISODE_DIR", "NEPTUNE_MEMORY_HOME"):
        os.environ.pop(_k, None)
    _CWD = Path(tempfile.mkdtemp(prefix="nm-sess-integ-cwd-"))
    os.chdir(_CWD)
    _REAL_SNAP0 = _real_home_snapshot()
    from neptune_memory import session_identity as _si
    si = _si
    _GRAPH_SKIP = (None if (ONLY and not ({"09", "11", "12", "14"} & ONLY))
                   else _graph_preconditions())


def _end():
    """Undo _begin() for a pytest process other files share: close the
    sandboxes, remove the temp HOME, put the environment and cwd back."""
    for sb in _SANDBOXES:
        sb.close()
    del _SANDBOXES[:]
    if TEST_HOME is not None:
        shutil.rmtree(TEST_HOME, ignore_errors=True)
    if _SAVED is not None:
        env, cwd = _SAVED
        os.environ.clear()
        os.environ.update(env)
        try:
            os.chdir(cwd)
        except OSError:
            pass


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


# ── Isolation sandbox ─────────────────────────────────────────────────

_REAL_TMUX = shutil.which("tmux")
_SANDBOXES = []


class Sandbox:
    """Temp HOME + PATH shims (tmux -> private socket, crontab refused,
    optional kiro-cli stub). Never touches the real HOME."""

    def __init__(self, stub_kiro=False):
        self.root = Path(tempfile.mkdtemp(prefix="nm-sess-integ-"))
        self.home = self.root / "home"
        self.shim = self.root / "shim"
        self.dump = self.root / "dump"
        for d in (self.home, self.shim, self.dump, self.home / ".neptune-memory"):
            d.mkdir(parents=True, exist_ok=True)
        # Private tmux server: TMUX_TMPDIR points into the sandbox, so EVERY
        # tmux binary (the shim, or a real one a script finds first on a PATH
        # it rewrites, e.g. tmux-setup-v3.sh prepends /usr/local/bin) talks to
        # the sandbox's default socket, never the user's server. The shim
        # also strips -L/-S so no caller can name another socket.
        self.tmux_tmp = self.root / "tmux"
        self.tmux_tmp.mkdir(mode=0o700)
        (self.shim / "tmux").write_text(
            "#!/bin/bash\nf=(); s=0\nfor a in \"$@\"; do\n"
            "  if [ $s = 1 ]; then s=0; continue; fi\n"
            "  case \"$a\" in -L|-S) s=1;; -L*|-S*) ;; *) f+=(\"$a\");; esac\n"
            f"done\nexport TMUX_TMPDIR={self.tmux_tmp}\nunset TMUX TMUX_PANE\n"
            f"exec {_REAL_TMUX} \"${{f[@]}}\"\n")
        (self.shim / "crontab").write_text(
            "#!/bin/sh\necho 'crontab refused by test shim' >&2\nexit 1\n")
        if stub_kiro:
            # Dumps its env and the per-agent config it would load, then idles.
            (self.shim / "kiro-cli").write_text(
                "#!/bin/bash\nagent=NeptuneMemory; prev=\n"
                "for a in \"$@\"; do [ \"$prev\" = --agent ] && agent=$a; prev=$a; done\n"
                f"out={self.dump}/$(basename \"$PWD\")\n"
                "env > \"$out.env.tmp\" && mv \"$out.env.tmp\" \"$out.env\"\n"
                "cp \"$PWD/.kiro/agents/$agent.json\" \"$out.cfg\" 2>/dev/null || true\n"
                "exec sleep 600\n")
        for f in self.shim.iterdir():
            f.chmod(0o755)
        if KIRO_AUTH.is_file():
            d = self.home / ".local" / "share" / "kiro-cli"
            d.mkdir(parents=True, exist_ok=True)
            shutil.copy2(KIRO_AUTH, d / "data.sqlite3")
        # The fielded fleet runs base-index 1 (tmux-setup-v3.sh selects
        # "$SESSION:1"); mirror it in the temp HOME's tmux.conf.
        (self.home / ".tmux.conf").write_text(
            "set -g base-index 1\nset -g renumber-windows on\n"
            # Non-login pane shells with a sandbox rcfile: a login shell
            # re-reads /etc/profile and resets PATH (dropping the shims; seen
            # on the Fargate image), and root's 'bash-5.2#' prompt is not one
            # the launch scripts recognise (tmux-agent-start wants '$').
            f"set -g default-command 'bash --noprofile --rcfile {self.root}/bashrc'\n")
        (self.root / "bashrc").write_text("PS1='$ '\n")
        self.ws = self.home / ".neptune-memory" / "workspace.json"
        self.tooltrap_seen = set()
        _SANDBOXES.append(self)

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items()
             if k not in ("TMUX", "TMUX_PANE", "NEPTUNE_MEMORY_SESSION_ID",
                          "NEPTUNE_MEMORY_WORKSPACE", "NEPTUNE_TASK_ID",
                          "AWS_PROFILE", "NEPTUNE_MEMORY_AWS_PROFILE")}
        e["HOME"] = str(self.home)
        # tmux-window-create runs graph calls under $NEPTUNE_MEMORY_HOME/.venv
        # (v2.39.10); the image has no .venv, so give it this python3 (as
        # bin/tmux/run-tests-safe.sh does).
        e["NEPTUNE_MEMORY_HOME"] = str(_nm_home())
        e["PATH"] = f"{self.shim}:{os.path.dirname(PY)}:{e.get('PATH', '/usr/bin:/bin')}"
        e["TMUX_TMPDIR"] = str(self.tmux_tmp)
        e["TMUX_BELL_SESSION"] = "work"
        # Panes run a plain bash: the user's login shell (e.g. zsh) would run
        # its new-user wizard in the empty temp HOME and eat pasted input.
        e["SHELL"] = "/bin/bash"
        e["PS1"] = "$ "
        e.update(extra)
        return e

    def run(self, args, timeout=60, check_rc=True, **extra):
        r = subprocess.run(args, capture_output=True, text=True,
                           env=self.env(**extra), timeout=timeout)
        if check_rc and r.returncode != 0:
            raise AssertionError(f"{args[0]} rc={r.returncode}: {r.stderr[-800:]}")
        return r

    def tmux(self, *args, check_rc=True):
        return self.run([str(self.shim / "tmux"), *args], check_rc=check_rc)

    def write_ws(self, entries, kiro_cmd):
        self.ws.write_text(json.dumps({
            "$schema": "neptune-memory-workspace-v2", "session": "work",
            "commands": {"kiro": kiro_cmd}, "windows": entries}, indent=2) + "\n")

    def entry(self, label):
        for w in json.loads(self.ws.read_text())["windows"]:
            if w.get("label") == label:
                return w
        raise AssertionError(f"no workspace entry {label}")

    def close(self):
        subprocess.run([_REAL_TMUX, "kill-server"], capture_output=True,
                       env={**{k: v for k, v in os.environ.items()
                                 if k not in ("TMUX", "TMUX_PANE")},
                            "TMUX_TMPDIR": str(self.tmux_tmp)})
        shutil.rmtree(self.root, ignore_errors=True)


SETUP_LOG = "bin-setup.log"


def _setup_log(sb, tail=3000):
    """The tail of this sandbox's bin/setup output, for a failure message."""
    p = sb.home / SETUP_LOG
    try:
        return p.read_text(errors="replace")[-tail:] if p.is_file() else f"({p} not written)"
    except OSError as e:
        return f"({p}: {type(e).__name__})"


def _setup_cmd(extra=""):
    """bin/setup invocation for a launch template (cwd = project dir). Its
    output is appended to the sandbox HOME's bin-setup.log (one sandbox per
    case), which a kiro-ready failure prints: a setup that fails leaves
    kiro without its agent config, and the pane does not show why."""
    return (f"{PY} {REPO}/bin/setup --graph-id local --no-supervisor{extra} "
            f">>\"$HOME/{SETUP_LOG}\" 2>&1")


def _wait(pred, timeout, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


def _environ_names(pid):
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    return {kv.split(b"=", 1)[0].decode() for kv in raw.split(b"\0") if kv}


def _environ_value(pid, name):
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    for kv in raw.split(b"\0"):
        if kv.startswith(name.encode() + b"="):
            return kv.split(b"=", 1)[1].decode()
    return None


def _cfg_session(cfg_path):
    cfg = json.loads(Path(cfg_path).read_text())
    return (cfg.get("mcpServers", {}).get("neptune-memory", {})
            .get("env", {}).get("NEPTUNE_MEMORY_SESSION_ID"))


def _assert_contract(sb, label, d):
    """T-SESS-13 pass criteria for one launch path."""
    sid = sb.entry(label).get("session_id")
    check(si.valid_session_id(sid), f"{label}: entry has no valid session_id ({sid!r})")
    dump = sb.dump / d.name
    if not _wait(lambda: (dump.with_suffix(".env")).is_file(), 60):
        panes = sb.tmux("list-panes", "-a", "-F", "#{session_name}:#{window_name}",
                        check_rc=False).stdout.split()
        tails = {p: sb.tmux("capture-pane", "-p", "-t", p, check_rc=False).stdout.strip()[-400:]
                 for p in panes}
        raise AssertionError(f"{label}: kiro stub never launched (no env dump); panes {tails}")
    env = dict(l.split("=", 1) for l in dump.with_suffix(".env").read_text().splitlines()
               if "=" in l)
    # the file is the ONE copy. The launched process env and the
    # per-agent config carry no session; the state file holds the entry's id.
    got = env.get("NEPTUNE_MEMORY_SESSION_ID")
    check(got is None,
          f"{label}: launched process carries NEPTUNE_MEMORY_SESSION_ID={got!r} (file only)")
    cfg = d / ".kiro" / "agents" / "NeptuneMemory.json"
    # A parked dispatch runs no bin/setup, so the per-agent config may not
    # exist; where it does, it carries no session.
    c = _cfg_session(cfg) if cfg.is_file() else None
    check(c is None,
          f"{label}: per-agent config env carries NEPTUNE_MEMORY_SESSION_ID={c!r} (file only)")
    disk = _disk_sid(d)
    check(disk and si.short_id(disk) == si.short_id(sid),
          f"{label}: state file {si.session_file(d)} has {disk!r} != {sid!r}")
    g = sb.home / ".kiro" / "agents" / "NeptuneMemory.json"
    if g.exists():
        txt = g.read_text()
        check(si.short_id(sid) not in txt and "NEPTUNE_MEMORY_SESSION_ID" not in txt,
              f"{label}: global {g} carries the session id")
    print(f"    {label}: state == {sid}; process env/config/global carry no session")
    return sid


# ═════════════════════════════════════════════════════════════════════
# T-SESS-13: Every launch path satisfies the contract (kiro stubbed)
# ═════════════════════════════════════════════════════════════════════

def _t13_template(kiro="kiro-cli"):
    # Same shape as the fielded template: run bin/setup, then kiro-cli.
    # Graph pointed at a dead local port: no graph is needed for T-SESS-13.
    return (f"(export NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://127.0.0.1:9"
            f" && {_setup_cmd()}; {kiro} chat --agent ${{AGENT}} --trust-all-tools)")


def _t13_sandbox():
    if not _REAL_TMUX:
        raise AssertionError("tmux not installed")
    sb = Sandbox(stub_kiro=True)
    return sb


def _proj(sb, name):
    # Under the temp HOME: worker-loop refuses a named agent's project dir
    # outside HOME (_validate_project_dir).
    d = sb.home / name
    d.mkdir()
    return d


@run_case("T-SESS-13a: tmux-window-create --start", "13")
def _():
    sb = _t13_sandbox()
    d = _proj(sb, "p-create")
    sb.write_ws([], _t13_template())
    sb.tmux("new-session", "-d", "-s", "work", "-n", "shell")
    sb.run([str(BIN_TMUX / "tmux-window-create"), "--label", "A13", "--dir", str(d),
            "--start", "--agent", "NeptuneMemory", "--parent-scope", _parent_scope()])
    _assert_contract(sb, "A13", d)


@run_case("T-SESS-13b: tmux-window-resume (parked entry)", "13")
def _():
    sb = _t13_sandbox()
    d = _proj(sb, "p-resume")
    sid = si.mint_session_id()
    sb.write_ws([{"id": "B13", "label": "B13", "directory": str(d), "command": "kiro",
                  "agent": "NeptuneMemory", "parked": True, "session_id": sid}],
                _t13_template())
    sb.tmux("new-session", "-d", "-s", "work", "-n", "shell")
    sb.run([str(BIN_TMUX / "tmux-window-resume"), "B13"])
    got = _assert_contract(sb, "B13", d)
    check(si.short_id(got) == si.short_id(sid), "resume re-minted the entry's session_id")


@run_case("T-SESS-13c: tmux-setup-v3.sh (cold start)", "13")
def _():
    sb = _t13_sandbox()
    d = _proj(sb, "p-cold")
    sid = si.mint_session_id()
    sb.write_ws([{"id": "C13", "index": 0, "label": "C13", "directory": str(d),
                  "command": "kiro", "agent": "NeptuneMemory", "session_id": sid}],
                # Stub by absolute path: tmux-setup-v3.sh prepends
                # /usr/local/bin to PATH, where the Fargate image keeps the
                # real kiro-cli (seen in run nm-20261011-183214-8d44e4e0).
                _t13_template(kiro=str(sb.shim / "kiro-cli")))
    sb.run(["bash", str(BIN_TMUX / "tmux-setup-v3.sh")], timeout=120)
    got = _assert_contract(sb, "C13", d)
    check(si.short_id(got) == si.short_id(sid), "cold start re-minted the session_id")


@run_case("T-SESS-13d: tmux-agent-start (existing window)", "13")
def _():
    sb = _t13_sandbox()
    d = _proj(sb, "p-start")
    sb.write_ws([{"id": "D13", "label": "D13", "directory": str(d), "command": "kiro",
                  "agent": "NeptuneMemory"}], _t13_template())  # no session_id: minted
    sb.tmux("new-session", "-d", "-s", "work", "-n", "D13", "-c", str(d))
    # tmux-agent-start refuses a pane that is not at a shell prompt yet.
    check(_wait(lambda: "$" in sb.tmux("capture-pane", "-p", "-t", "work:=D13").stdout, 30),
          "D13: pane never showed a shell prompt: "
          + repr(sb.tmux("capture-pane", "-p", "-t", "work:=D13").stdout[-300:]))
    sb.run([str(BIN_TMUX / "tmux-agent-start"), "D13", "--timeout", "5"],
           timeout=90, check_rc=False)  # stub never shows a kiro prompt
    _assert_contract(sb, "D13", d)


@run_case("T-SESS-13e: tmux-dispatch-task --parked", "13")
def _():
    sb = _t13_sandbox()
    d = _proj(sb, "p-parked")
    # The parked agent was set up earlier under a different session id.
    stale = si.mint_session_id()
    si.write_session_file(d, stale)   # what the earlier launch left behind
    check(si.short_id(_disk_sid(d) or "") == si.short_id(stale),
          "precondition: stale id not on disk")
    sid = si.mint_session_id()
    sb.write_ws([{"id": "E13", "label": "E13", "directory": str(d), "command": "kiro",
                  "agent": "NeptuneMemory", "parked": True, "session_id": sid}],
                _t13_template())
    sb.tmux("new-session", "-d", "-s", "work", "-n", "shell")
    task = "T-" + secrets.token_hex(4)
    sb.run([str(BIN_TMUX / "tmux-dispatch-task"), "--label", "E13", "--task", task,
            "--parked", "--agent-dir", str(d)], timeout=120, check_rc=False,
           NEPTUNE_GRAPH_ID="local", NEPTUNE_ANALYTICS_ENDPOINT_URL="http://127.0.0.1:9",
           NEPTUNE_DISPATCH_SESSION_ID=sid, NEPTUNE_DISPATCH_AGENT="NeptuneMemory",
           NEPTUNE_DISPATCH_ENGINE=ENGINE,
           NEPTUNE_STAGING_BASE=str(sb.root / "staging"))
    _assert_contract(sb, "E13", d)


@run_case("T-SESS-13 negative control: a launch whose state file is gone is caught", "13")
def _():
    """Proves _assert_contract can fail: the template deletes the session
    file the launcher wrote, before kiro starts (the file is the only
    channel)."""
    sb = _t13_sandbox()
    d = _proj(sb, "p-neg")
    bad = (f"(cd {d} && rm -f neptune-memory-state/session-id && kiro-cli chat --agent ${{AGENT}})")
    sb.write_ws([], bad)
    sb.tmux("new-session", "-d", "-s", "work", "-n", "shell")
    sb.run([str(BIN_TMUX / "tmux-window-create"), "--label", "N13", "--dir", str(d),
            "--start", "--agent", "NeptuneMemory", "--parent-scope", _parent_scope()])
    try:
        _assert_contract(sb, "N13", d)
    except AssertionError as e:
        print(f"    detected as expected: {e}")
        return
    raise AssertionError("negative control passed: the contract check cannot fail")


# ═════════════════════════════════════════════════════════════════════
# Graph cases: T-SESS-11, 12, 14 (real kiro-cli V2 + Neptune sidecar)
# ═════════════════════════════════════════════════════════════════════

_REAL_KIRO = shutil.which("kiro-cli")
EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
KIRO_READY_TIMEOUT = 240   # kiro cold start on Fargate 4-vCPU is 50-60s
TURN_TIMEOUT = 360         # one agent turn + stop hook


def _graph_preconditions():
    """None when the graph cases can run, else the reason to skip them."""
    if os.environ.get("NEPTUNE_GRAPH_ID") != "local" or not EP:
        return "needs NEPTUNE_GRAPH_ID=local and the CI sidecar endpoint (Fargate)"
    from neptune_memory.graph import _is_local_endpoint
    if not _is_local_endpoint():
        return f"endpoint {EP} is not local; refusing (F9)"
    if not _REAL_KIRO or not _REAL_TMUX:
        return "needs kiro-cli and tmux"
    return None


_GRAPH_SKIP = None  # set by _begin()
# (Session env stripped and cwd moved by _begin(), above.)


def _q(cypher, params=None):
    from neptune_memory.graph import _query_read
    return _query_read(cypher, params or {})


def _hex(sid):
    return si.short_id(sid)  # 's-<hex12>'


def _now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _kiro_sandbox():
    """Sandbox for real kiro-cli V2 runs. kiro-cli goes through a PATH
    wrapper that only logs argv; every launch must pass the engine itself
    (design G8; parked dispatch passes config.yaml
    supervisor.named_agent_engine)."""
    sb = Sandbox()
    (sb.shim / "kiro-cli").write_text(
        "#!/bin/bash\n"
        f"printf '%s\\n' \"$PWD :: $*\" >> {sb.dump}/kiro-argv.log\n"
        f"exec {_REAL_KIRO} \"$@\"\n")
    (sb.shim / "kiro-cli").chmod(0o755)
    st = sb.home / ".kiro" / "settings"
    st.mkdir(parents=True, exist_ok=True)
    # Fresh HOME would stop at the trust-all-tools confirmation gate.
    (st / "cli.json").write_text('{"chat.disableTrustAllConfirmation": true}\n')
    return sb


def _kiro_template(pre=""):
    """The fielded template shape: bin/setup, then kiro-cli chat, with the
    engine passed explicitly."""
    return (f"(export NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL={EP}"
            f" NEPTUNE_MEMORY_EPISODE_STORAGE=both && {_setup_cmd(' --no-slack-bridge')};"
            f"{pre} kiro-cli chat --agent-engine {ENGINE} --agent ${{AGENT}} --trust-all-tools)")


def _check_engine(sb, launches, cwd):
    """Engine actually used, per launch: every kiro chat launch carried
    --agent-engine v2, at least `launches` of them ran in the project cwd
    (so each launch of this case, including a dispatch relaunch, is tied
    to its argv; G11b m3), and the temp HOME holds V2 session state only
    (V2: ~/.kiro/sessions/cli/<uuid>.json; V3: ~/.kiro/sessions/<16 hex>/)."""
    log = sb.dump / "kiro-argv.log"
    raw = log.read_text().splitlines() if log.is_file() else []
    lines = []
    for l in raw:
        if " :: chat" in l:
            check("--agent-engine v2" in l,
                  f"kiro launched without --agent-engine v2: {l}")
            if l.split(" :: ", 1)[0] == str(cwd):
                lines.append(l)
    check(len(lines) >= launches,
          f"expected >= {launches} kiro chat launches in {cwd}, argv log: {raw}")
    sess = sb.home / ".kiro" / "sessions"
    v2 = list((sess / "cli").glob("*.json")) if (sess / "cli").is_dir() else []
    v3 = [p for p in sess.iterdir() if p.is_dir() and p.name != "cli"] if sess.is_dir() else []
    check(v2 and not v3, f"engine check: V2 session files {len(v2)}, V3 dirs {[p.name for p in v3]}")
    print(f"    engine: v2 ({len(lines)} launch(es) in {cwd.name}, all with "
          f"--agent-engine v2; no V3 dir); {_kiro_version(sb)}")


def _kiro_version(sb):
    """The kiro-cli the sandbox runs (CI's kiro is not pinned; it
    auto-updates to 3.0): printed on pass and fail so an engine or version
    change is not read as a race."""
    try:
        r = subprocess.run(["kiro-cli", "--version"], env=sb.env(), capture_output=True,
                           text=True, timeout=30)
        return (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr) else "kiro-cli: no output"
    except Exception as e:  # noqa: BLE001 — diagnostics only
        return f"kiro-cli --version failed: {type(e).__name__}"


def _pane(sb, label):
    return sb.tmux("capture-pane", "-p", "-t", f"work:={label}", check_rc=False).stdout


def _kiro_logs(sb, limit=3, tail=1500):
    """The tail of kiro-cli's newest log files (its chat and MCP logs), for a
    failure message: kiro writes them under its temp or home directory, and
    the pane alone does not say what it is waiting for."""
    roots = [sb.home, Path(os.environ.get("TMPDIR", "/tmp")), Path("/tmp")]
    found = []
    for root in roots:
        try:
            found += [p for p in root.rglob("*.log") if "kiro" in str(p).lower() and p.is_file()]
        except OSError:
            continue
    found = sorted(set(found), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    out = []
    for p in found:
        try:
            out.append(f"--- {p} ---\n{p.read_text(errors='replace')[-tail:]}")
        except OSError:
            continue
    return "\n".join(out) or "(no kiro-cli log file found)"


def _wait_kiro_ready(sb, label, timeout=KIRO_READY_TIMEOUT):
    ok = _wait(lambda: "ask a question or describe a task" in _pane(sb, label), timeout, 2)
    check(ok, f"{label}: kiro-cli never reached its prompt; pane:\n{_pane(sb, label)[-1200:]}"
              f"\nkiro-cli logs:\n{_kiro_logs(sb) if not ok else ''}"
              f"\nbin/setup output:\n{_setup_log(sb) if not ok else ''}")


def _send(sb, label, text):
    p = sb.root / "prompt.txt"
    p.write_text(text)
    sb.tmux("load-buffer", "-b", "nmp", str(p))
    sb.tmux("paste-buffer", "-d", "-b", "nmp", "-t", f"work:={label}")
    time.sleep(1)
    sb.tmux("send-keys", "-t", f"work:={label}", "Enter")


def _turn_prompt(marker):
    # Two graph WRITE tools (reads record no Interaction) and one built-in.
    # The sandbox agents have no active scope, so the prompt names one
    # (IBIS nodes need a scope; test/_live_scope.py).
    from _live_scope import ensure_live_scope
    scope = ensure_live_scope(_q)
    return (f"Do exactly these three steps in order, then reply DONE. "
            f"1) Call the IBISCreateIssue tool with text '{marker} first' and scope_id '{scope}'. "
            f"2) Call the IBISCreateIssue tool with text '{marker} second' and scope_id '{scope}'. "
            f"3) Run the shell command: echo {marker}")


def _hook_episodes(sid):
    """Hook-written Episodes (stop hook: wasGeneratedBy an 'episode-capture'
    Interaction), not store:memory:Episode, on Session sid."""
    return _q(
        f"MATCH (s:`{MEMORY}Session`) WHERE s.id ENDS WITH $h "
        f"MATCH (ep:`{MEMORY}Episode`)-[:`{DCTERMS}isPartOf`]->(s) "
        f"MATCH (ep)-[:`http://www.w3.org/ns/prov#wasGeneratedBy`]->(i:`{MEMORY}Interaction`) "
        f"WHERE i.`{DCTERMS}description` = 'episode-capture' "
        f"RETURN ep.id AS id, ep.`{DCTERMS}description` AS text", {"h": "/" + _hex(sid)})


def _wait_turn(sid, marker, timeout=TURN_TIMEOUT, _diag=None):
    """Wait for the turn's hook Episode. While waiting, record the tooltrap
    JSONL names: the stop hook consumes (renames, then unlinks) them."""
    seen = _diag[0].tooltrap_seen if _diag else set()

    def _poll():
        if _diag:
            seen.update(f.name for f in _tooltrap_files(_diag[0]))
        return [r for r in _hook_episodes(sid) if marker in (r.get("text") or "")]
    rows = _wait(_poll, timeout, 1)
    if not rows and _diag:
        sb, label = _diag
        print(f"    pane {label} at timeout:\n{_pane(sb, label)[-2500:]}")
        _print_stop_early_returns(sb)
    check(rows, f"no hook Episode for marker {marker} on {sid} after {timeout}s")
    return rows


def _print_stop_early_returns(sb):
    """the stop hook's StopEarlyReturn records (which early
    return it took, and for V3 why the session log was not read), and the
    sandbox's kiro session folder names, so a failure classifies itself."""
    print(f"    {_kiro_version(sb)}")
    base = sb.home / ".local" / "share" / "neptune-memory" / "telemetry"
    keep = ("branch", "v3_miss", "v3_session_dirs", "prompt_record", "prompt_files",
            "has_session_id", "session_id")
    for p in sorted(base.rglob("*.jsonl")) if base.is_dir() else []:
        for line in p.read_text(errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("Tool") == "StopEarlyReturn":
                print(f"    StopEarlyReturn: {({k: r[k] for k in keep if k in r})}")
    sess = sb.home / ".kiro" / "sessions"
    for d in sorted(sess.iterdir()) if sess.is_dir() else []:
        if d.is_dir():
            print(f"    kiro sessions/{d.name}: {sorted(c.name for c in d.iterdir())}")


def _sessions_since(t0):
    """Every Session that something written since t0 hangs off."""
    rows = _q(
        f"MATCH (n)-[:`{DCTERMS}isPartOf`]->(s:`{MEMORY}Session`) "
        f"WHERE n.`{DCTERMS}created` >= datetime($t0) RETURN DISTINCT s.id AS id",
        {"t0": t0})
    return sorted(r["id"] for r in rows)


def _interactions(sid, t0):
    return _q(
        f"MATCH (i:`{MEMORY}Interaction`)-[:`{DCTERMS}isPartOf`]->(s:`{MEMORY}Session`) "
        f"WHERE s.id ENDS WITH $h AND i.`{DCTERMS}created` >= datetime($t0) "
        f"RETURN i.`{DCTERMS}description` AS d", {"h": "/" + _hex(sid), "t0": t0})


def _tool_actions(sid, t0):
    return _q(
        f"MATCH (s:`{MEMORY}Session`) WHERE s.id ENDS WITH $h "
        f"MATCH (ep:`{MEMORY}Episode`)-[:`{DCTERMS}isPartOf`]->(s) "
        f"MATCH (ta:`{MEMORY}ToolAction`)-[:`{DCTERMS}isPartOf`]->(ep) "
        f"WHERE ep.`{DCTERMS}created` >= datetime($t0) "
        f"RETURN ta.`{DCTERMS}title` AS t", {"h": "/" + _hex(sid), "t0": t0})


def _mcp_pid(d):
    needle = f"{d}/neptune-memory/bin/mcp-server".encode()
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                if needle in (p / "cmdline").read_bytes():
                    return int(p.name)
            except OSError:
                pass
    return None


def _kiro_pid(d):
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                cmd = (p / "cmdline").read_bytes().split(b"\0")
                if (cmd and cmd[0].endswith(b"kiro-cli") and b"chat" in cmd
                        and os.readlink(p / "cwd") == str(d)):
                    return int(p.name)
            except OSError:
                pass
    return None


def _tooltrap_files(sb):
    base = sb.home / ".local" / "share" / "neptune-memory" / "tool-events"
    return sorted(p for p in base.rglob("*.jsonl*") if p.is_file()) if base.is_dir() else []


def _assert_converged(sb, d, label, sid, t0, marker):
    """T-SESS-11 pass criteria. Raises AssertionError on any divergence."""
    _wait_turn(sid, marker, _diag=(sb, label))
    time.sleep(5)  # let any late writes (ToolActions, stray sessions) land
    sessions = _sessions_since(t0)
    check(len(sessions) == 1 and sessions[0].endswith("/" + _hex(sid)),
          f"expected exactly one Session ({sid}) since the launch, got {sessions}")
    ints = [r["d"] for r in _interactions(sid, t0) if r["d"] != "episode-capture"]
    check(len(ints) >= 2, f"expected >= 2 tool Interactions on {sid}, got {ints}")
    tas = [r["t"] for r in _tool_actions(sid, t0)]
    check(len(tas) >= 2, f"expected >= 2 ToolActions under {sid}'s Episodes, got {tas}")
    tt = sorted(sb.tooltrap_seen | {f.name for f in _tooltrap_files(sb)})
    # Race-free form: the stop hook consumes a file within ~1 s, so polling
    # can miss every name. The ToolActions above prove files keyed by sid
    # existed (staging globs *_{sid}.jsonl, 4d). A file keyed by any OTHER id
    # is never consumed by this session's stop hook, so it would still be on
    # disk now: none may remain, and none seen may carry another id.
    check(tt or len(tas) >= 2, "no tooltrap JSONL seen and no ToolActions staged")
    check(all(_hex(sid) in n for n in tt),
          f"tooltrap JSONL names do not all carry {_hex(sid)}: {tt}")
    check(sb.entry(label).get("session_id") == sid, "workspace entry id changed")
    disk = _disk_sid(d)
    check(disk and _hex(disk) == _hex(sid), f"state file {disk!r} != {sid}")
    print(f"    one Session {sid}: {len(ints)} Interactions, ToolActions {tas}, "
          f"tooltrap {tt}")


def _launch(sb, label, d, template):
    sb.write_ws([], template)
    sb.tmux("new-session", "-d", "-s", "work", "-n", "shell", "-x", "200", "-y", "50")
    sb.run([str(BIN_TMUX / "tmux-window-create"), "--label", label, "--dir", str(d),
            "--start", "--agent", "NeptuneMemory", "--parent-scope", _parent_scope()])
    sid = sb.entry(label).get("session_id")
    check(si.valid_session_id(sid), f"{label}: launcher wrote no session_id")
    return sid


def _graph_case(fn):
    def wrapped():
        if _GRAPH_SKIP:
            if os.environ.get("NM_SHARD_KIRO_AUTH") == "1":
                # On a Fargate kiro shard a missing precondition is a failure,
                # never a silent skip.
                raise AssertionError(f"precondition failed on CI: {_GRAPH_SKIP}")
            print(f"    SKIP: {_GRAPH_SKIP}")
            return "SKIP"
        return fn()
    return wrapped


@run_case("T-SESS-11: interactive convergence, MCP env stripped (F8)", "11")
@_graph_case
def _():
    sb = _kiro_sandbox()
    d = _proj(sb, "p-11")
    t0 = _now_iso()
    sid = _launch(sb, "S11", d, _kiro_template())
    _wait_kiro_ready(sb, "S11")
    marker = f"sess11-{secrets.token_hex(4)}"
    _send(sb, "S11", _turn_prompt(marker))
    mcp = _wait(lambda: _mcp_pid(d), 60, 1)
    check(mcp, "no MCP server process for this run")
    names = _environ_names(mcp) or set()
    kp = _kiro_pid(d)
    # Q2 record (v10.1): the state file is the ONLY channel. The
    # config env block, kiro's env and the MCP server's env carry no session.
    cfg_val = _cfg_session(d / ".kiro" / "agents" / "NeptuneMemory.json")
    mcp_val = _environ_value(mcp, "NEPTUNE_MEMORY_SESSION_ID")
    kiro_val = _environ_value(kp, "NEPTUNE_MEMORY_SESSION_ID") if kp else None
    disk_val = _disk_sid(d)
    print(f"    Q2 record: config {cfg_val}, mcp env {mcp_val}, kiro env {kiro_val}, "
          f"state file {disk_val}")
    check(disk_val and _hex(disk_val) == _hex(sid), f"Q2: state file {disk_val!r} != {sid}")
    check(cfg_val is None, f"Q2: config env block carries {cfg_val!r}")
    check(kiro_val is None, f"Q2: kiro env carries {kiro_val!r}")
    check("NEPTUNE_MEMORY_SESSION_ID" not in names,
          "MCP server env carries NEPTUNE_MEMORY_SESSION_ID (file only)")
    _assert_converged(sb, d, "S11", sid, t0, marker)
    _check_engine(sb, 1, d)


@run_case("T-SESS-11 negative control: state file removed", "11")
@_graph_case
def _():
    """Delete the state file after the launcher wrote it, before kiro starts
    (and strip any legacy config env copy). The file is the only channel,
    So with it gone the convergence check must fail."""
    sb = _kiro_sandbox()
    d = _proj(sb, "p-11n")
    strip = sb.root / "strip.py"
    strip.write_text(
        "import json, os, pathlib\n"
        "c = pathlib.Path('.kiro/agents/NeptuneMemory.json')\n"
        "j = json.loads(c.read_text())\n"
        "j['mcpServers']['neptune-memory'].get('env', {}).pop('NEPTUNE_MEMORY_SESSION_ID', None)\n"
        "c.write_text(json.dumps(j))\n"
        "pathlib.Path('neptune-memory-state/session-id').unlink(missing_ok=True)\n")
    t0 = _now_iso()
    sid = _launch(sb, "N11", d, _kiro_template(
        pre=f" {PY} {strip};"))
    _wait_kiro_ready(sb, "N11")
    check(not si.session_file(d).exists(), "precondition: state file still present")
    check(not _cfg_session(d / ".kiro" / "agents" / "NeptuneMemory.json"),
          "precondition: config env block still carries the session")
    marker = f"sess11n-{secrets.token_hex(4)}"
    _send(sb, "N11", _turn_prompt(marker))
    mcp = _wait(lambda: _mcp_pid(d), 60, 1)
    print(f"    MCP server env has NEPTUNE_MEMORY_SESSION_ID="
          f"{'NEPTUNE_MEMORY_SESSION_ID' in (_environ_names(mcp) or set()) if mcp else None}")
    try:
        _assert_converged(sb, d, "N11", sid, t0, marker)
    except AssertionError as e:
        print(f"    detected as expected: {str(e)[:300]}")
        _check_engine(sb, 1, d)
        return
    raise AssertionError("negative control converged: the T-SESS-11 check cannot fail")


def _published(d):
    root = d / "neptune-memory"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if "__pycache__" not in p.parts)


@run_case("T-SESS-12: session survives a redeploy (F1)", "12")
@_graph_case
def _():
    sb = _kiro_sandbox()
    d = _proj(sb, "p-12")
    t0 = _now_iso()
    sid = _launch(sb, "S12", d, _kiro_template())
    _wait_kiro_ready(sb, "S12")
    m1 = f"sess12a-{secrets.token_hex(4)}"
    _send(sb, "S12", _turn_prompt(m1))
    _wait_turn(sid, m1, _diag=(sb, "S12"))
    before = _disk_sid(d)
    pub1 = _published(d)
    # Stop the agent, back to the shell prompt.
    sb.tmux("send-keys", "-t", "work:=S12", "/quit", "Enter")
    check(_wait(lambda: _kiro_pid(d) is None, 60, 1), "kiro did not exit on /quit")
    time.sleep(2)
    sb.tmux("send-keys", "-t", "work:=S12", "clear", "Enter")
    time.sleep(1)
    sb.tmux("clear-history", "-t", "work:=S12")
    # Restart path: tmux-agent-start relaunches the same workspace entry;
    # its template runs bin/setup again (the redeploy) before kiro.
    r = sb.run([str(BIN_TMUX / "tmux-agent-start"), "S12", "--timeout", "120"],
               timeout=200, check_rc=False)
    check(_wait(lambda: _kiro_pid(d), 60, 1),
          f"tmux-agent-start did not relaunch kiro (rc={r.returncode}): "
          f"{r.stdout[-300:]} {r.stderr[-500:]}")
    _wait_kiro_ready(sb, "S12")
    m2 = f"sess12b-{secrets.token_hex(4)}"
    _send(sb, "S12", _turn_prompt(m2))
    _wait_turn(sid, m2, _diag=(sb, "S12"))
    after = _disk_sid(d)
    check(before and after and _hex(before) == _hex(after) == _hex(sid),
          f"state file before={before!r} after={after!r} launcher={sid}")
    check(sb.entry("S12").get("session_id") == sid, "workspace entry session_id changed")
    time.sleep(5)
    sessions = _sessions_since(t0)
    check(len(sessions) == 1 and sessions[0].endswith("/" + _hex(sid)),
          f"both turns must be on Session {sid}; sessions since launch: {sessions}")
    ints = [r["d"] for r in _interactions(sid, t0) if r["d"] != "episode-capture"]
    check(len(ints) >= 4, f"expected >= 4 tool Interactions over two turns, got {ints}")
    pub2 = _published(d)
    bad = [p for p in pub2 if p.split("/")[-1] in ("session-id", "steering-state.json")
           or p.startswith("neptune-memory-state")]
    check(not bad, f"{d}/neptune-memory/ holds per-agent state: {bad}")
    check(pub1 == pub2, f"redeploy changed the published file set: "
          f"+{sorted(set(pub2) - set(pub1))[:10]} -{sorted(set(pub1) - set(pub2))[:10]}")
    print(f"    {sid} before/after redeploy; {len(ints)} Interactions; "
          f"{len(pub2)} published files, no state")
    _check_engine(sb, 2, d)


def _pending_file(sb, task_iri):
    import base64
    from urllib.parse import urlparse
    u = urlparse(EP)
    name = base64.urlsafe_b64encode(task_iri.encode()).decode().rstrip("=")
    pd = (sb.home / ".local" / "share" / "neptune-memory" / "dispatch"
          / f"{u.hostname or 'localhost'}_{u.port or 8182}" / "pending")
    pd.mkdir(parents=True, exist_ok=True)
    (pd / name).touch()


def _set_entry(sb, label, **fields):
    ws = json.loads(sb.ws.read_text())
    for w in ws["windows"]:
        if w.get("label") == label:
            w.update(fields)
    tmp = sb.ws.with_suffix(".tmp")
    tmp.write_text(json.dumps(ws, indent=2) + "\n")
    tmp.replace(sb.ws)


def _pane_sessions(sb):
    """{pane_id: session_name} for every pane on the sandbox tmux server."""
    out = sb.tmux("list-panes", "-a", "-F", "#{pane_id} #{session_name}",
                  check_rc=False).stdout.split("\n")
    return dict(l.split(" ", 1) for l in out if " " in l)


SUP_LOG_CAP = 65536


def _supervisor_log(sb, label):
    """The sandbox supervisor log for a failure message (the last SUP_LOG_CAP
    bytes). The sandbox is deleted at cleanup and only the shard log is
    uploaded, so this is the only copy CI keeps. 1500 chars held only a
    fragment of one line (T-SESS-14a, run nm-20261025-174805-a7772764)."""
    p = sb.root / f"supervisor-{label}.log"
    try:
        text = p.read_text(errors="replace")
    except OSError as e:
        return f"(no supervisor log at {p}: {e})"
    if len(text) > SUP_LOG_CAP:
        return f"(first {len(text) - SUP_LOG_CAP} chars cut)\n" + text[-SUP_LOG_CAP:]
    return text


def _named_dispatch(sb, d, label, sid, agent_iri, t0, live):
    """Submit a task assigned to the named agent through the pending queue,
    run the real supervisor (Claim + worker-loop + tmux-dispatch-task) until
    the task is terminal, then check T-SESS-14's pass criteria.

    G11b M1: besides the Session->Task edge, the writes the dispatch caused
    must hang off the agent's own Session: the dispatched turn's hook Episode
    (its text carries the task id) and that turn's TaskUpdate ToolAction
    (TaskUpdate itself writes no Interaction; its tool-call record is the
    ToolAction under the turn's Episode), and every node written since t0
    hangs off sid only (the T-SESS-11 form). For the live case, the path
    must be shown to have run: the agent's pane left the work session
    (moved to staging) while the same kiro process stayed alive."""
    import threading
    from neptune_memory.server import TaskCreate, TaskGet, ScopeCreate
    scope = json.loads(ScopeCreate(name=f"sess14-{secrets.token_hex(3)}", kind="feature"))["id"]
    st_before = _disk_sid(d)
    task = json.loads(TaskCreate(
        title=f"T-SESS-14 {label}", priority="low", scope_id=scope.rsplit("/", 1)[-1],
        assigned_to=agent_iri,
        description="Mark this task done: call TaskUpdate with status 'done' and "
                    "outcome 'ok'. Do nothing else."))["id"]
    _pending_file(sb, task)
    env = sb.env(NEPTUNE_GRAPH_ID="local", NEPTUNE_ANALYTICS_ENDPOINT_URL=EP,
                 NEPTUNE_TMUX_SESSION="work", NEPTUNE_WORKER_MAX="2")
    env["PATH"] = f"{BIN_TMUX}:{env['PATH']}"
    pane_id = kiro_before = None
    moved, stop = set(), threading.Event()
    if live:
        pane_id = sb.tmux("display-message", "-p", "-t", f"work:={label}",
                          "#{pane_id}").stdout.strip()
        kiro_before = _kiro_pid(d)
        check(pane_id and kiro_before, f"{label}: no live pane/kiro before dispatch")

        def _watch():
            while not stop.is_set():
                s_ = _pane_sessions(sb).get(pane_id)
                if s_:
                    moved.add(s_)
                stop.wait(0.5)
        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
    log = open(sb.root / f"supervisor-{label}.log", "w")
    sup = subprocess.Popen(
        [PY, str(REPO / "bin" / "worker-supervisor"), "--max-workers", "2",
         "--worker-agent", "NeptuneMemory", "--worker-options=--trust-all-tools",
         "--allow-local"],
        env=env, stdout=log, stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    try:
        def _status():
            t = json.loads(TaskGet(task_id=task, mode="status")).get("task") or {}
            return t if t.get("status") in ("done", "failed", "blocked", "superseded") else None
        t = _wait(_status, TURN_TIMEOUT, 3)
    finally:
        stop.set()
        try:
            os.killpg(os.getpgid(sup.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        sup.wait(timeout=30)
        log.close()
    check(t and t.get("status") == "done",
          f"named task not done: {t}; supervisor log tail:\n"
          f"{_supervisor_log(sb, label)}")
    edges = _q(f"MATCH (s:`{MEMORY}Session`)-[r:`{DCTERMS}isPartOf`]->(t {{id: $t}}) "
               f"RETURN s.id AS id", {"t": task})
    ids = [r["id"] for r in edges]
    check(len(ids) == 1 and ids[0].endswith("/" + _hex(sid)),
          f"expected exactly one Session->Task edge from {sid}, got {ids}")
    new = [s for s in _q(f"MATCH (s:`{MEMORY}Session`) WHERE s.`{DCTERMS}created` >= "
                         f"datetime($t0) RETURN s.id AS id", {"t0": t0})
           if not s["id"].endswith("/" + _hex(sid))]
    check(not new, f"dispatch created new Session(s): {new}")
    # Live: the dispatched turn's Episode and its TaskUpdate tool call are on
    # sid. Parked: the headless kiro is stopped once the task is terminal and
    # no turn Episode was observed (run nm-20261013-210114-2fb6f472, 14b), so
    # the parked case relies on the edge + all-writes-on-sid checks below.
    short_task = task.rsplit("/", 1)[-1]
    tu = None
    if live:
        _wait_turn(sid, short_task, timeout=120, _diag=(sb, label))
        tu = _wait(lambda: [r["t"] for r in _tool_actions(sid, t0)
                            if "TaskUpdate" in (r["t"] or "")], 60, 2)
        check(tu, f"no TaskUpdate ToolAction under {sid}'s Episodes since the launch; "
              f"ToolActions there: {[r['t'] for r in _tool_actions(sid, t0)]}")
    time.sleep(5)  # late writes (ToolActions, stray sessions)
    # Live: the turn's writes exist, so exactly sid. Parked: the headless run
    # may leave no session-attached node (TaskUpdate writes no Interaction;
    # no turn Episode; run nm-20261013-212223-882dba15), so none but sid.
    sessions = _sessions_since(t0)
    other = [x for x in sessions if not x.endswith("/" + _hex(sid))]
    check(not other and (sessions or not live),
          f"every node written since the launch must hang off {sid}; got {sessions}")
    if live:
        check(any(s_ != "work" for s_ in moved),
              f"live path did not run: pane {pane_id} never left 'work' (seen {moved}); "
              f"supervisor log tail:\n{_supervisor_log(sb, label)}")
        check(_kiro_pid(d) == kiro_before,
              f"live agent's kiro process changed ({kiro_before} -> {_kiro_pid(d)})")
    check(sb.entry(label).get("session_id") == sid, "workspace session_id changed")
    st_after = _disk_sid(d)
    check(st_before == st_after and _hex(st_after or "") == _hex(sid),
          f"state file changed: {st_before!r} -> {st_after!r}")
    print(f"    {label}: one edge {sid} -isPartOf-> {short_task}; "
          + (f"turn Episode + {tu} on {sid}; " if live else "")
          + f"all writes since launch on {sid}"
          + (f"; pane {pane_id} moved via {sorted(moved)}, kiro pid {kiro_before} kept"
             if live else "") + "; entry/state unchanged")


def _agent_iri(name):
    from neptune_memory.server import ActorCreate
    iri = json.loads(ActorCreate(kind="agent", name=name))["id"]
    return "/".join(iri.rsplit("/", 2)[-2:])


@run_case("T-SESS-14a: named dispatch to a live agent (pane moves)", "14")
@_graph_case
def _():
    sb = _kiro_sandbox()
    d = _proj(sb, "p-14a")
    label = "L14"
    agent = _agent_iri(f"sess14-live-{secrets.token_hex(3)}")
    t0 = _now_iso()
    sid = _launch(sb, label, d, _kiro_template())
    _set_entry(sb, label, agent_iri=agent, agent="NeptuneMemory")
    _wait_kiro_ready(sb, label)
    _named_dispatch(sb, d, label, sid, agent, t0, live=True)
    _check_engine(sb, 1, d)


@run_case("T-SESS-14b: named dispatch to a parked agent (fast path)", "14")
@_graph_case
def _():
    sb = _kiro_sandbox()
    d = _proj(sb, "p-14b")
    label = "P14"
    agent = _agent_iri(f"sess14-parked-{secrets.token_hex(3)}")
    t0 = _now_iso()
    sid = _launch(sb, label, d, _kiro_template())
    _set_entry(sb, label, agent_iri=agent, agent="NeptuneMemory")
    _wait_kiro_ready(sb, label)
    sb.run([str(BIN_TMUX / "tmux-window-park"), label], timeout=120)
    check(sb.entry(label).get("parked") is True, "tmux-window-park did not park the entry")
    check(sb.entry(label).get("session_id") == sid, "park changed the session_id")
    _named_dispatch(sb, d, label, sid, agent, t0, live=False)
    _check_engine(sb, 2, d)


@run_case("T-SESS-15: engine switch keeps the session (kiro stubbed)", "15")
def _():
    """G8: the same entry launched on V2, then on V3 (template
    engine flag switched, cold start both times) keeps one session_id in
    workspace.json and the state file. kiro is stubbed: the session contract
    is the launcher's, independent of the engine. The resume-id half of the
    spec (no cross-engine --resume-id) is out of USI scope;
    its argv is recorded here, not asserted."""
    sb = _t13_sandbox()
    d = _proj(sb, "p-engine")
    sid = si.mint_session_id()
    stub = str(sb.shim / "kiro-cli")
    entry = {"id": "F15", "index": 0, "label": "F15", "directory": str(d),
             "command": "kiro", "agent": "NeptuneMemory", "session_id": sid}
    (sb.shim / "kiro-cli").write_text(
        (sb.shim / "kiro-cli").read_text().replace(
            "exec sleep 600", f"echo \"$*\" >> {sb.dump}/argv.log\nexec sleep 600"))
    seen = []
    for i, engine in enumerate(("v2", "v3", "v2")):
        tpl = _t13_template(kiro=f"{stub}").replace(
            "chat --agent", f"chat --agent-engine {engine} --agent")
        (sb.dump / f"{d.name}.env").unlink(missing_ok=True)
        if i == 0:
            sb.write_ws([dict(entry)], tpl)
        else:   # same workspace.json; only the template's engine changes
            ws = json.loads(sb.ws.read_text())
            ws["commands"]["kiro"] = tpl
            sb.ws.write_text(json.dumps(ws, indent=2) + "\n")
        sb.run(["bash", str(BIN_TMUX / "tmux-setup-v3.sh")], timeout=120)
        got = _assert_contract(sb, "F15", d)
        seen.append((engine, si.short_id(got), _disk_sid(d)))
        sb.tmux("kill-server", check_rc=False)
        time.sleep(1)
    check(all(s == si.short_id(sid) and disk == si.short_id(sid) for _, s, disk in seen),
          f"session changed across engine switches: {seen}")
    argv = (sb.dump / "argv.log").read_text().splitlines()
    check(sum("--agent-engine v3" in a for a in argv) == 1,
          f"the V3 launch did not reach kiro with --agent-engine v3: {argv}")
    print(f"    one session {si.short_id(sid)} across {[e for e, _, _ in seen]}; "
          f"argv (resume-id out of scope, not asserted): {argv}")


def _proc_start_time(pid):
    """Wall-clock start of a process: /proc/<pid>/stat starttime (clock
    ticks since boot) plus /proc/stat btime."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
        ticks = int(stat_line.rsplit(")", 1)[1].split()[19])
        btime = next(int(l.split()[1]) for l in Path("/proc/stat").read_text().splitlines()
                     if l.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _bare_launch(sb, d, label, remove_state=False):
    """Bare CLI (2d): bin/setup in the project dir, then kiro-cli chat started
    by hand in a plain terminal (a tmux pane is only the TTY; no NeptuneMemory
    launcher script runs). Returns the session id bin/setup wrote, or None."""
    env = sb.env(NEPTUNE_GRAPH_ID="local", NEPTUNE_ANALYTICS_ENDPOINT_URL=EP,
                 NEPTUNE_MEMORY_EPISODE_STORAGE="both")
    r = subprocess.run([PY, str(REPO / "bin" / "setup"), "--graph-id", "local",
                        "--no-supervisor", "--no-slack-bridge"],
                       cwd=str(d), env=env, capture_output=True, text=True, timeout=300)
    check(r.returncode == 0, f"bin/setup rc={r.returncode}: {r.stderr[-800:]}")
    sid = _disk_sid(d)
    check(sid, "bin/setup wrote no session file (2d)")
    if remove_state:
        si.session_file(d).unlink()
    sb.tmux("new-session", "-d", "-s", "work", "-n", label, "-c", str(d),
            "-x", "200", "-y", "50")
    check(_wait(lambda: "$" in _pane(sb, label), 30), f"{label}: no shell prompt")
    sb.tmux("send-keys", "-t", f"work:={label}",
            f"export NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL={EP} "
            f"NEPTUNE_MEMORY_EPISODE_STORAGE=both && kiro-cli chat --agent-engine {ENGINE} "
            f"--agent NeptuneMemory --trust-all-tools", "Enter")
    return None if remove_state else sid


@run_case("T-SESS-09: bare CLI converges on the bin/setup session", "09")
@_graph_case
def _():
    sb = _kiro_sandbox()
    d = _proj(sb, "p-09")
    t0 = _now_iso()
    sid = _bare_launch(sb, d, "B09")
    mtime = si.session_file(d).stat().st_mtime
    _wait_kiro_ready(sb, "B09")
    kp = _kiro_pid(d)
    check(kp, "no kiro-cli process in the project dir")
    started = _proc_start_time(kp)
    check(started and mtime < started,
          f"state file mtime {mtime} not before kiro start {started}")
    marker = f"sess09-{secrets.token_hex(4)}"
    _send(sb, "B09", _turn_prompt(marker))
    _wait_turn(sid, marker, _diag=(sb, "B09"))
    time.sleep(5)
    sessions = _sessions_since(t0)
    check(len(sessions) == 1 and sessions[0].endswith("/" + _hex(sid)),
          f"expected one Session ({sid}) for this cwd, got {sessions}")
    ints = [r["d"] for r in _interactions(sid, t0) if r["d"] != "episode-capture"]
    check(len(ints) >= 2, f"MCP server Interactions on {sid}: {ints}")
    check(_hex(_disk_sid(d) or "") == _hex(sid), "state file changed during the turn")
    check(si.session_file(d).stat().st_mtime == mtime, "state file rewritten during the turn")
    print(f"    bare CLI: MCP server and stop hook both on {sid} ({len(ints)} Interactions)")
    _check_engine(sb, 1, d)


@run_case("T-SESS-09 negative: kiro without the session file creates no Session", "09")
@_graph_case
def _():
    sb = _kiro_sandbox()
    d = _proj(sb, "p-09n")
    t0 = _now_iso()
    _bare_launch(sb, d, "N09", remove_state=True)
    _wait_kiro_ready(sb, "N09")
    marker = f"sess09n-{secrets.token_hex(4)}"
    _send(sb, "N09", _turn_prompt(marker))
    # The dir kiro's processes write to: the inherited override (set on
    # Fargate by run-shard and the path guard), else the sandbox HOME's.
    tele = Path(sb.env().get("NEPTUNE_MEMORY_TELEMETRY_DIR")
                or sb.home / ".local" / "share" / "neptune-memory" / "telemetry")

    def _violations():
        out = []
        for p in tele.rglob("*.jsonl") if tele.is_dir() else []:
            for line in p.read_text(errors="replace").splitlines():
                if '"SessionContractViolation"' in line:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if os.path.realpath(r.get("run_dir") or "/") == os.path.realpath(d):  # this case only
                        out.append(r)
        return out
    v = _wait(_violations, TURN_TIMEOUT, 2)
    check(v, "no SessionContractViolation telemetry from the MCP server or hooks")
    time.sleep(10)
    sessions = _sessions_since(t0)
    check(not sessions, f"a Session was created without the state file: {sessions}")
    check(not si.session_file(d).exists(), "a consumer created the session file")
    print(f"    contract violation reported ({sorted({r.get('component') or r.get('Component') for r in v})}); "
          f"no Session, no file")
    _check_engine(sb, 1, d)


def _real_home_guard():
    """G11b M2: nothing this process (or its children) ran wrote under the
    real HOME's neptune-memory audit/episodes/telemetry. On CI (kiro shard)
    no other writer exists, so any change fails. On a desk other agents
    share those dirs; there any changed file named for this process's cwd
    or carrying its pid fails."""
    after = _real_home_snapshot()
    changed = sorted(f for f, v in after.items() if _REAL_SNAP0.get(f) != v)
    ours = [f for f in changed if _CWD.name in f or f"_{os.getpid()}" in f
            or "nm-sess-integ" in f]
    strict = os.environ.get("NM_SHARD_KIRO_AUTH") == "1"
    bad = changed if strict else ours
    check(not bad, f"wrote under the real HOME {_REAL_NM}: {bad[:10]}")
    print(f"    real HOME {_REAL_NM}/{{{','.join(_GUARDED)}}}: {len(after)} files, "
          f"none written by this run ({'strict' if strict else 'own-files'} check; "
          f"{len(changed)} changed by others)")


def _finish():
    global PASS, FAIL
    print("\n── real-HOME isolation (G11b M2)")
    try:
        _real_home_guard()
        PASS += 1
        RESULTS.append(("real-HOME isolation", "PASS"))
    except AssertionError as e:
        FAIL += 1
        RESULTS.append(("real-HOME isolation", f"FAIL: {e}"))
        print(f"  ✗ {e}")
    for sb in _SANDBOXES:
        sb.close()
    shutil.rmtree(TEST_HOME, ignore_errors=True)
    print(f"\n{PASS} passed, {FAIL} failed, {SKIP} skipped")
    for n, r in RESULTS:
        print(f"  {r:6.6}  {n}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    _begin()
    _run_selected()
    _finish()
