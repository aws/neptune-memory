# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 over the KiroCrew app.

The ``bootstrap-project-v2`` and ``enable-sync-v2`` Ctrl+K commands, and the
``backfill`` notification channel. The app has no other bootstrap or sync
command and the skill ships no SOP outside ``sops/backfill-v2/``. A command
that names a SOP the skill does not ship would send the agent to a missing
file, so ``test_every_v2_prompt_names_shipped_sops`` refuses it.

@module test.test_bf2_app
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))
SKILL_DIR = APP_ROOT / "skills" / "neptune-memory-bootstrap"
SOP_PREFIX = "~/.kiro/crew/skills/neptune-memory-bootstrap/"
V2_SOP_PREFIX = SOP_PREFIX + "sops/backfill-v2/"
DIRECTIVE = "~/.local/bin/neptune-memory-backfill step --project <project_key>"
REMOVED = ("bootstrap-project", "enable-sync", "create-memory-graph")
_SOP_PATH_RE = re.compile(re.escape(SOP_PREFIX) + r"([\w./-]+\.md)")


def _commands(manifest=MANIFEST) -> dict:
    return {c["id"]: c for c in manifest.get("contributes", {}).get("commands", [])}


def _v2_commands() -> dict:
    return {cid: c for cid, c in _commands().items() if cid.endswith("-v2")}


def test_v2_commands_added_beside_shipped():
    """The app contributes exactly ``bootstrap-project-v2`` and
    ``enable-sync-v2``; each title names one row and no subtitle points at
    another entry. The bootstrap prompt reads the v2 INDEX.md first, names
    only ``sops/backfill-v2/`` SOPs and the one directive, and carries no
    ``agent`` key; the app ships no agent. No other bootstrap or sync command
    exists, and the skill ships no SOP outside ``sops/backfill-v2/``."""
    cmds = _commands()
    v2 = cmds["bootstrap-project-v2"]
    assert v2["title"] == "Bootstrap a project into NeptuneMemory"
    assert cmds["enable-sync-v2"]["title"] == "Enable scheduled sync for a project"
    titles = [c["title"] for c in cmds.values()]
    assert len(set(titles)) == len(titles), titles
    for cid in ("bootstrap-project-v2", "enable-sync-v2"):
        assert cmds[cid]["subtitle"] and "Use this one" not in cmds[cid]["subtitle"], cid
    prompt = v2["prompt"]
    assert f"Read `{V2_SOP_PREFIX}INDEX.md` first." in prompt
    refs = _SOP_PATH_RE.findall(prompt)
    assert refs and all(r.startswith("sops/backfill-v2/") for r in refs), refs
    assert DIRECTIVE in prompt
    assert "{argument}" in prompt
    assert "agent" not in v2
    assert "agents" not in MANIFEST
    assert set(cmds) == {"bootstrap-project-v2", "enable-sync-v2"}, sorted(cmds)
    for cid in REMOVED:
        assert cid not in cmds, cid
        assert not (SKILL_DIR / "sops" / f"{cid}.sop.md").exists(), cid
    assert sorted(p.name for p in (SKILL_DIR / "sops").iterdir()) == ["backfill-v2"]


def test_every_v2_prompt_names_shipped_sops():
    """Each SOP path a v2 prompt names exists in the shipped skill. The fixture
    shows the refusal: an ``enable-sync-v2`` prompt naming
    ``sops/backfill-v2/enable-sync.sop.md`` fails while that SOP is unshipped."""
    def missing(prompt: str) -> list:
        return [r for r in _SOP_PATH_RE.findall(prompt) if not (SKILL_DIR / r).is_file()]

    v2 = _v2_commands()
    assert v2, "no v2 command"
    assert {cid: missing(c["prompt"]) for cid, c in v2.items()} == {cid: [] for cid in v2}
    if not (SKILL_DIR / "sops/backfill-v2/enable-sync.sop.md").is_file():
        assert missing(f"SOP: {V2_SOP_PREFIX}enable-sync.sop.md") == [
            "sops/backfill-v2/enable-sync.sop.md"]


def test_seed_command_has_directive_and_never_autosends():
    """The seed carries the one directive inside inline code, byte-equal, and
    "This SOP creates NO jobs." It is never auto-sent: ``test_manifest``'s
    ``test_it_never_sends_itself`` forbids ``autoSend`` for any command that
    writes graph state."""
    prompt = _commands()["bootstrap-project-v2"]["prompt"]
    assert re.findall(r"`([^`]*neptune-memory-backfill step[^`]*)`", prompt) == [DIRECTIVE]
    assert "This SOP creates NO jobs." in prompt
    assert _commands()["bootstrap-project-v2"].get("autoSend") is not True


def test_bootstrap_creates_no_jobs():
    """The v2 bootstrap makes no schedule and arms no loop. The prompt names
    no scheduling or keep-the-turn tool, and the manifest declares no cron."""
    prompt = _commands()["bootstrap-project-v2"]["prompt"]
    for banned in ("cron_add", "cron_update", "cron_trigger", "monitor_start", "monitor_stop",
                   "crontab", "launchctl", "ProcedureRun", "TaskAwait"):
        assert banned not in prompt, banned
    assert MANIFEST.get("crons", []) == []


def test_v2_prompt_passes_the_chat_session():
    """A KiroCrew chat's shell has no session file, so the prompt
    tells the agent to read ``session_id`` from ``ServerVersion`` and pass
    ``--session`` to the three write verbs (INDEX.md "The assistant's session")."""
    prompt = _commands()["bootstrap-project-v2"]["prompt"]
    assert "`ServerVersion`" in prompt
    assert "--session <session_id>" in prompt
    for verb in ("register", "pin", "record-answers"):
        assert f"`{verb}`" in prompt, verb
    index = (SKILL_DIR / "sops/backfill-v2/INDEX.md").read_text()
    assert "Add `--session <session_id>` to every `register`, `pin` and `record-answers` command." \
        in index


def test_app_json_declares_backfill_notification_channel():
    """Exactly one channel, ``backfill`` (so the full name is
    ``neptune-memory.backfill``), kebab-case, at most 8 per app."""
    channels = MANIFEST.get("notifications", {}).get("channels", [])
    assert channels == [{"id": "backfill", "name": "Backfills", "icon": "Database"}]
    assert all(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", c["id"]) for c in channels)
    assert MANIFEST["name"] + "." + channels[0]["id"] == "neptune-memory.backfill"


# ── The outbox reaches the bell in-process ─────────────

import ast  # noqa: E402
import asyncio  # noqa: E402
import types  # noqa: E402

from backend import backfill_notify as BN  # noqa: E402

HEX = "0000abcd"
SCOPE = f"https://g.example/scope/S-{HEX}"


class _ValidationError(Exception):
    pass


class _Payload:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def validate(self):
        _CALLS.append("validate")
        if not self.body:
            raise _ValidationError("empty body")


_CALLS: list = []


class _Bus:
    def __init__(self, fail=False):
        self.pushed, self.registered, self.fail = [], {}, fail

    def is_registered(self, ch):
        return ch in self.registered

    def register_channel(self, ch, prio="default"):
        self.registered[ch] = prio

    def push(self, payload):
        if self.fail:
            raise RuntimeError("bus down")
        self.pushed.append(payload)
        return {}


class _Limiter:
    def __init__(self, allow=True):
        self.ok = allow

    def allow(self, app):
        _CALLS.append(f"allow:{app}")
        return self.ok


def _kc(*, enabled=True, channels=("backfill",)):
    manifest = types.SimpleNamespace(notifications=types.SimpleNamespace(
        channels=[types.SimpleNamespace(id=c, defaultPriority="default") for c in channels]))
    return {"is_app_enabled": lambda app: enabled and app == "neptune-memory",
            "get_app_manifest": lambda app: manifest,
            "NotificationPayload": _Payload, "NotificationValidationError": _ValidationError}


def _state(bus=None, limiter=None):
    return types.SimpleNamespace(notification_bus=bus or _Bus(),
                                 notification_rate_limiter=limiter or _Limiter())


def _write(home, text, *, when="2026-11-11T16:00:00Z", raw=None):
    box = BN.outbox_dir(home)
    box.mkdir(parents=True, exist_ok=True)
    line = raw if raw is not None else json.dumps(
        {"event": "notify", "kind": "started", "scope": SCOPE, "time": when, "text": text})
    with open(box / f"{HEX}.jsonl", "a") as f:
        f.write(line + "\n")


NOW = 1794412800.0  # 2026-11-11T16:00:00Z


def _drain(state, tmp_path, kc, **kw):
    return asyncio.run(BN.drain(state, tmp_path / "data", home=tmp_path / "home", kc=kc,
                                now=kw.pop("now", NOW), **kw))


@pytest.fixture(autouse=False)
def data(tmp_path):
    (tmp_path / "data").mkdir()
    _CALLS.clear()
    return tmp_path


def test_backend_notifies_in_process_on_declared_channel(data):
    """One unread outbox event -> exactly one ``notification_bus.push`` from
    ``app:neptune-memory`` on ``neptune-memory.backfill``, its body the event
    text byte for byte; the channel is registered once, ``validate()`` runs
    before the limiter, and a second tick sends nothing. Undeclared channel,
    disabled app, limiter refusal and a bus that raises all leave the event
    unread for the next tick; nothing raises."""
    text = "Backfill for demo started: reading 3 sources."
    _write(data / "home", text)
    # Undeclared channel, then a disabled app: nothing pushed, still unread.
    bus = _Bus()
    assert _drain(_state(bus), data, _kc(channels=()))["retry"] == 1
    assert _drain(_state(bus), data, _kc(enabled=False))["retry"] == 1
    # The limiter refuses: unread, and validate() ran before the limiter asked.
    _CALLS.clear()
    assert _drain(_state(bus, _Limiter(False)), data, _kc())["retry"] == 1
    assert _CALLS == ["validate", "allow:neptune-memory"]
    # A bus that raises: unread, the tick does not raise.
    assert _drain(_state(_Bus(fail=True)), data, _kc())["retry"] == 1
    assert bus.pushed == []
    # Next tick with everything in place: one push.
    assert _drain(_state(bus), data, _kc())["sent"] == 1
    (p,) = bus.pushed
    assert (p.source, p.channel, p.body) == ("app:neptune-memory", "neptune-memory.backfill", text)
    assert p.group_key == f"backfill:{HEX}" and p.url == "/apps/neptune-memory"
    assert bus.registered == {"neptune-memory.backfill": "default"}
    assert _drain(_state(bus), data, _kc())["sent"] == 0
    assert len(bus.pushed) == 1


def test_backend_push_makes_no_http_call():
    """The in-gateway path is the bus, never ``POST /api/notifications/push``. The module imports no HTTP client."""
    tree = ast.parse(Path(BN.__file__).read_text())
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree)
             if isinstance(n, ast.ImportFrom) and n.module}
    assert mods <= {"__future__", "asyncio", "fcntl", "json", "os", "re", "time", "datetime", "pathlib",
                    "typing", "kiro_crew"}, mods


def test_outbox_order_kept_behind_a_refusal(data):
    """Two notices: when the first is refused, the second waits behind it,
    and the next tick sends both in order."""
    _write(data / "home", "first.")
    _write(data / "home", "second.")
    bus = _Bus()
    lim = _Limiter(False)
    assert _drain(_state(bus, lim), data, _kc()) == {"sent": 0, "stale": 0, "drop": 0, "retry": 1}
    lim.ok = True
    assert _drain(_state(bus, lim), data, _kc())["sent"] == 2
    assert [p.body for p in bus.pushed] == ["first.", "second."]


def test_stale_bad_and_partial_lines_are_not_pushed(data):
    """An event older than a day is marked read without a push; a line that is
    not a notify event is skipped; a line still being written (no newline)
    waits for a later tick; a symlinked outbox is not followed."""
    home = data / "home"
    _write(home, "old.", when="2026-11-09T16:00:00Z")
    _write(home, "", raw='{"event": "other", "text": "x"}')
    _write(home, "", raw="not json")
    _write(home, "fresh.")
    with open(BN.outbox_dir(home) / f"{HEX}.jsonl", "a") as f:
        f.write(json.dumps({"event": "notify", "time": "2026-11-11T16:00:00Z", "text": "partial."}))
    other = data / "elsewhere.jsonl"
    other.write_text(json.dumps({"event": "notify", "time": "2026-11-11T16:00:00Z",
                                 "text": "via link."}) + "\n")
    os.symlink(other, BN.outbox_dir(home) / "000089ab.jsonl")
    bus = _Bus()
    assert _drain(_state(bus), data, _kc()) == {"sent": 1, "stale": 1, "drop": 2, "retry": 0}
    assert [p.body for p in bus.pushed] == ["fresh."]
    with open(BN.outbox_dir(home) / f"{HEX}.jsonl", "a") as f:
        f.write("\n")
    assert _drain(_state(bus), data, _kc())["sent"] == 1
    assert [p.body for p in bus.pushed] == ["fresh.", "partial."]


def test_no_push_after_stop_signal_or_without_a_gateway(data, monkeypatch):
    """The app's own stop signal (a disable in flight) sends nothing; with no
    gateway state, or no ``kiro_crew`` to build the payload, the event stays
    unread."""
    _write(data / "home", "x.")
    bus = _Bus()
    assert _drain(_state(bus), data, _kc(), stopped=lambda: True)["sent"] == 0
    assert _drain(None, data, _kc())["retry"] == 1
    with monkeypatch.context() as m:
        m.setattr(BN, "_kc", lambda: None)
        assert _drain(_state(bus), data, None)["retry"] == 1
    assert bus.pushed == []
    assert _drain(_state(bus), data, _kc())["sent"] == 1


def test_owner_notices_from_notify_local_reach_the_bell_verbatim(data, monkeypatch):
    """The real writer: ``notify_local`` renders the started, paused and
    run-done notices into the outbox, and the tick pushes each one with its
    text unchanged and in order."""
    notify = pytest.importorskip("neptune_memory.backfill.notify")
    home = data / "home"
    when = "2026-11-11T16:00:00Z"
    notify.notify_local(SCOPE, "started", now=when, home=home, project="demo", n=2)
    notify.notify_local(SCOPE, "paused", now=when, home=home, project="demo", source="GitHub",
                        reason="it needs a sign-in. Sign in to GitHub and run the status command")
    notify.notify_local(SCOPE, "run-done", now=when, home=home, project="demo", n=2, m=40)
    # The writer's own graph directory (one per graph).
    want = [json.loads(l)["text"] for l in
            (notify.graph_dir("backfill-notify", home) / f"{HEX}.jsonl").read_text().splitlines()]
    bus = _Bus()
    assert _drain(_state(bus), data, _kc())["sent"] == 3
    assert [p.body for p in bus.pushed] == want
    assert want[1].startswith("GitHub in demo is paused: it needs a sign-in.")


def test_hooks_start_and_stop_the_tick():
    """``on_startup`` starts the tick through ``backfill_notify.ensure`` with the
    gateway app's state; ``on_shutdown`` stops it first; the status route also
    calls ``ensure`` (a gateway that hands over no ``http_app``). ``ensure``
    starts one task on a running loop and ``stop`` cancels it."""
    hooks_src = (APP_ROOT / "backend" / "hooks.py").read_text()
    tree = ast.parse(hooks_src)
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    def calls(fn, attr):
        return [n for n in ast.walk(fns[fn]) if isinstance(n, ast.Call)
                and getattr(n.func, "attr", None) == attr
                and getattr(n.func.value, "id", None) == "backfill_notify"]
    assert len(calls("on_startup", "ensure")) == 1
    assert "http_app" in ast.get_source_segment(hooks_src, calls("on_startup", "ensure")[0])
    assert len(calls("on_shutdown", "stop")) == 1
    routes_src = (APP_ROOT / "backend" / "routes.py").read_text()
    status = next(n for n in ast.walk(ast.parse(routes_src))
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_status")
    assert "backfill_notify.ensure(" in ast.get_source_segment(routes_src, status)

    async def run():
        assert BN.ensure(None, Path("/nonexistent")) is True
        first = BN._TASK
        assert BN.ensure(None, Path("/nonexistent")) is True and BN._TASK is first
        assert BN.stop() is True
        await asyncio.sleep(0)
        assert first.cancelled() or first.done()
        assert BN.stop() is False
    asyncio.run(run())
    assert BN.ensure(None, Path("/nonexistent")) is False  # no running loop


def test_overlapping_ticks_push_a_line_once(data):
    """A second drain that overlaps the first (two module copies in one
    gateway) finds the lock held and sends nothing."""
    import fcntl
    _write(data / "home", "once.")
    bus = _Bus()
    held = os.open(data / "data" / BN._LOCK_FILE, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert _drain(_state(bus), data, _kc()) == {"sent": 0, "stale": 0, "drop": 0,
                                                     "retry": 0, "busy": 1}
    finally:
        os.close(held)
    assert _drain(_state(bus), data, _kc())["sent"] == 1
    assert [p.body for p in bus.pushed] == ["once."]


def test_symlinked_outbox_directory_is_not_followed(data):
    """A symlink at the outbox directory, or at ``neptune-memory`` above it,
    is refused like the writer refuses it."""
    real = data / "planted"
    _write(real, "planted.")
    for link in (BN.outbox_dir(data / "home"), BN.outbox_dir(data / "home2").parent):
        link.parent.mkdir(parents=True, exist_ok=True)
        target = BN.outbox_dir(real) if link.name == "backfill-notify" else BN.outbox_dir(real).parent
        os.symlink(target, link)
    bus = _Bus()
    for home in ("home", "home2"):
        got = asyncio.run(BN.drain(_state(bus), data / "data", home=data / home, kc=_kc(), now=NOW))
        assert got["sent"] == 0, home
    assert bus.pushed == []
    assert asyncio.run(BN.drain(_state(bus), data / "data", home=real, kc=_kc(), now=NOW))["sent"] == 1


# ── The /backfill/* routes and the page buttons ──────

import collections  # noqa: E402
import fcntl  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

try:  # aiohttp ships only in the gateway's venv; the handlers use three names.
    from aiohttp import web as _web  # noqa: F401
except ImportError:
    class _Resp:
        def __init__(self, *, text="", status=200):
            self.text, self.status = text, status

    _stub = types.SimpleNamespace(Response=_Resp, Request=object, json_response=lambda p, status=200:
                                  _Resp(text=json.dumps(p), status=status))
    sys.modules.update({"aiohttp": types.SimpleNamespace(web=_stub), "aiohttp.web": _stub})

from backend import routes as R  # noqa: E402

NM = R.nmcore
GRAPH, KEY, SRC, WANT = "g-example001", "pkg", "code:github.com/example/demo", "2.40.0"
EXE, SC = "/fake/bin/neptune-memory-backfill", f"S-{HEX}"
OUT = "Run r1 started 2026-11-11 16:00 UTC.\ncode:github.com/example/demo is paused.\n"
CAUSES = ("no-supervisor", "supervisor-degraded", "supervisor-credentials")


def _call(handler, body=None, query=None):
    req = types.SimpleNamespace(query=dict(query or {}))

    async def _json():
        return body or {}

    req.json = _json
    resp = asyncio.run(handler(req, None))
    return resp.status, json.loads(resp.text)


def _line(cause):
    return R.BACKFILL_WORKER_LINES[cause].replace("<project>", KEY).replace("<aws_profile>", "dev")


@pytest.fixture()
def bf(tmp_path, monkeypatch):
    """A pinned project, a fake partition, spies on every start and CLI run."""
    sd = Path(os.environ["HOME"]) / ".local/share/neptune-memory/backfill-status"
    sd.mkdir(parents=True)
    (sd / f"{HEX}.json").write_text(json.dumps(
        {"project_key": KEY, "graph_id": GRAPH, "sources": [{"source_key": SRC}]}))
    part = tmp_path / "part"
    (part / "active").mkdir(parents=True)
    (part / "supervisor.lock").touch()
    s = types.SimpleNamespace(part=part, runs=[], starts=[], stops=[], restarts=[], spawned=[],
                              stop_result={"ok": True, "stopped": True, "detail": "x"},
                              status={"running": False, "heartbeat_age_s": None},
                              real_restart=NM.restart_supervisor_if_older)

    def run(argv, **kw):
        s.runs.append((argv, kw))
        return subprocess.CompletedProcess(argv, 3, stdout=OUT, stderr="[bf2] S-0000abcd")

    def start(g, ep="", cfg=None):
        fd = os.open(str(part / "supervisor.lock"), os.O_RDWR)
        try:  # the --ensure-running child needs the lock free
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            s.starts.append(True)
        except BlockingIOError:
            s.starts.append(False)
        finally:
            os.close(fd)
        return {"ok": True, "detail": "ensure-running launched"}

    real = NM.restart_supervisor_if_older
    for name, value in (
            ("load_config", lambda: {"graph_id": GRAPH, "aws_profile": "dev"}),
            ("which_cli", lambda n: EXE), ("checkout_version", lambda cfg: WANT),
            ("graph_env", lambda cfg: {"AWS_REGION": "us-west-2"}),
            ("supervisor_status", lambda g: {**_live_status(s), "partition": str(part)}),
            ("start_supervisor", start),
            ("stop_supervisor", lambda g, ep="", **kw: s.stops.append(
                json.loads((part / "supervisor.meta").read_text())) or dict(s.stop_result)),
            ("restart_supervisor_if_older", lambda cfg, force=False: (
                s.restarts.append(force), real(cfg, force, spawn=s.spawned.append,
                                               lease_s=0.5))[1])):
        monkeypatch.setattr(NM, name, value)
    monkeypatch.setattr(NM.subprocess, "run", run)
    monkeypatch.setattr(R.lifecycle, "stop_requested", lambda: None)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "https://inherited.example")
    return s


def _live_status(s) -> dict:
    """``s.status`` as ``supervisor_status`` reports it: a heartbeat set as
    ``heartbeat_at`` (an epoch, like the file's mtime) is aged on nmcore's
    clock at each read, so it grows as time passes. A fixed age would move the
    heartbeat forward with the clock and, after a restart, look like the new
    worker's first tick once the whole-second ``started`` stamp is passed."""
    st = dict(s.status)
    at = st.pop("heartbeat_at", None)
    if at is not None:
        st["heartbeat_age_s"] = max(0.0, NM.time.time() - at)
    return st


def _holder(s, cause):
    if cause != "no-supervisor":
        age = 9999.0 if cause == "supervisor-degraded" else 1.0
        s.status = {"running": True, "heartbeat_at": NM.time.time() - age}
        (s.part / "supervisor.meta").write_text(json.dumps(
            {"pid": 4242, "graph_id": GRAPH, "endpoint": "", "started": "2026-01-01T00:00:00Z",
             "version": "2.39.0" if cause == "version-skew" else WANT,
             **({"cred_failures": 2} if cause == "supervisor-credentials" else {})}))


def test_backfill_routes_reject_unknown_project_and_shell_chars(bf):
    """Unknown project: 404; a bad key or source (shell characters included),
    or a source the project does not have: 400; none runs a CLI or touches a
    supervisor."""
    assert _call(R.get_backfill_status, query={"project": "other"})[0] == 404
    for bad in ("a;b", "$(id)", "", "x" * 60):
        assert _call(R.post_backfill_diagnose, {"project": bad})[0] == 400, bad
    for src in ("code:x;id", "code:x`id`", "$(id)", "code:github.com/example/other", "code:a b", "Code:x"):
        assert _call(R.post_backfill_retry, {"project": KEY, "source": src})[0] == 400, src
    assert bf.runs == bf.starts == bf.restarts == []


def test_backfill_routes_outside_core_owned_subpaths(monkeypatch):
    """The four routes are AppRoutes (the gateway's owner token gates them)
    and none falls under a core-owned subpath."""
    monkeypatch.setattr(R, "AppRoute", collections.namedtuple("AppRoute", "method path handler"))
    mine = {("GET", "/backfill/status"), ("POST", "/backfill/retry"),
            ("POST", "/backfill/start"), ("POST", "/backfill/diagnose")}
    assert mine <= {(r.method, r.path) for r in R.register_routes(None)}
    assert not [p for _, p in mine for c in R.CORE_OWNED_SUBPATHS
                if p == c or p.startswith(c + "/")]


def test_backfill_routes_refuse_in_disable_window(bf, monkeypatch):
    """In the disable window each route answers the stop refusal, runs nothing."""
    monkeypatch.setattr(R.lifecycle, "stop_requested", lambda: {"reason": "app disabled"})
    for h in (R.get_backfill_status, R.post_backfill_retry, R.post_backfill_start,
              R.post_backfill_diagnose):
        assert _call(h, {"project": KEY, "source": SRC}, {"project": KEY}) == (
            403, {"ok": False, "error": "bootstrap stopped: app disabled"})
    assert bf.runs == bf.starts == bf.restarts == []


@pytest.mark.parametrize("cause", CAUSES)
def test_diagnose_post_force_relaunches(bf, cause):
    """A missing, stuck or signed-out worker: one forced restart; the meta is
    in its start shape at SIGTERM time; the reply (and a GET while the old
    workers finish) says ``relaunch requested`` and the starting line, never
    the old cause; the new start finds the lock free; ``status --diagnose``
    runs as a fixed argv list. The worker lines are ``diagnose.CAUSES``'s."""
    dg = pytest.importorskip("neptune_memory.backfill.diagnose")
    assert all(R.BACKFILL_WORKER_LINES[c] == dg.CAUSES[c] for c in (cause, "version-skew"))
    _holder(bf, cause)
    assert NM.supervisor_cause(NM.load_config()) == cause
    if cause != "no-supervisor":
        (bf.part / "active" / "T-00000001.g1").touch()  # a worker still running
    st, body = _call(R.post_backfill_diagnose, {"project": KEY})
    assert st == 200 and bf.restarts == [True] and body["output"] == OUT
    assert body["lines"] == ["relaunch requested", _line("starting")]
    assert _line(cause) not in json.dumps(body)
    assert bf.runs[-1][0] == [EXE, "status", "--scope", SC, "--diagnose"]
    assert bf.runs[-1][1]["shell"] is False
    if cause == "no-supervisor":
        assert bf.stops == [] and bf.starts == [True]  # straight to start, no signal
        return
    (meta,) = bf.stops
    assert set(meta) == {"pid", "graph_id", "endpoint", "started", "version"}
    assert time.time() - NM._meta_epoch(meta["started"]) < 5
    assert _call(R.get_backfill_status, query={"project": KEY})[1]["worker"] == "starting"
    (relaunch,) = bf.spawned
    assert bf.starts == []
    (bf.part / "active" / "T-00000001.g1").unlink()
    relaunch()
    assert bf.starts == [True]


def test_diagnose_post_force_relaunch_across_a_second(bf, monkeypatch):
    """The forced restart stamps ``started`` in whole seconds; a probe that
    falls in the next second must still say starting while the old heartbeat
    (1 s before the press) is all there is. Reproduces the 8b flake of
    test_diagnose_post_force_relaunches[supervisor-credentials]
    deterministically: nmcore's clock stands 0.95 s past a second while the
    restart stamps the meta, then moves 0.2 s on, into the next second."""
    import time as real

    now = [1_800_000_000.95]
    clock = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("_")})
    clock.time = lambda: now[0]
    clock.gmtime = lambda secs=None: real.gmtime(now[0] if secs is None else secs)
    monkeypatch.setattr(NM, "time", clock)
    stamp = NM._rewrite_meta_at_start

    def stamp_then_tick(*a, **kw):
        ok = stamp(*a, **kw)
        now[0] += 0.2
        return ok
    monkeypatch.setattr(NM, "_rewrite_meta_at_start", stamp_then_tick)
    _holder(bf, "supervisor-credentials")
    (bf.part / "active" / "T-1.g1").touch()
    body = _call(R.post_backfill_diagnose, {"project": KEY})[1]
    assert bf.restarts == [True]
    assert body["lines"] == ["relaunch requested", _line("starting")]


def _frozen_clock(monkeypatch, at: float) -> None:
    """nmcore's wall clock (``time.time`` / ``time.gmtime``) fixed at *at*;
    its monotonic clock and sleeps stay real, so no wait loop hangs."""
    import time as real

    clock = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("_")})
    clock.time = lambda: at
    clock.gmtime = lambda secs=None: real.gmtime(at if secs is None else secs)
    monkeypatch.setattr(NM, "time", clock)


def test_relaunch_is_called_off_by_abort(bf, monkeypatch):
    """ the relaunch waits up to the lease for the old
    workers; a switch-off during that wait must not start a supervisor that
    nothing would reap. ``abort`` is asked after the wait, before the start."""
    _holder(bf, "supervisor-degraded")
    monkeypatch.setattr(NM, "restart_supervisor_if_older", lambda cfg, force=False: (
        bf.restarts.append(force), bf.real_restart(cfg, force, spawn=bf.spawned.append,
                                                   lease_s=0.5,
                                                   abort=lambda: "disable signalled"))[1])
    _call(R.post_backfill_diagnose, {"project": KEY})
    (relaunch,) = bf.spawned
    res = relaunch()
    assert bf.starts == [] and "skipped" in res["detail"]


def test_diagnose_post_version_skew_unforced(bf, monkeypatch):
    """Another version: one unforced restart (the predicate decides), then the
    starting line; a current one, or one of an unknown checkout version, is not
    signalled. A meta that cannot be rewritten still says starting, no probe.

    The clock is fixed: the restart stamps ``started`` in whole seconds and the
    probe compares it with a 1.0 s heartbeat age, so on the real clock a
    sub-second gap between the two could tip "starting" into the version-skew
    line. 0.9 s past the second is the worst truncation the rule must take."""
    _frozen_clock(monkeypatch, 1_800_000_000.9)
    _holder(bf, "version-skew")
    body = _call(R.post_backfill_diagnose, {"project": KEY})[1]
    assert bf.restarts == [False] and len(bf.stops) == 1
    assert body["lines"] == ["relaunch requested", _line("starting")]
    _holder(bf, "healthy")
    body = _call(R.post_backfill_diagnose, {"project": KEY})[1]
    assert bf.restarts == [False, False] and len(bf.stops) == 1
    assert body["lines"] == [] and body["worker"] == "healthy"
    _holder(bf, "version-skew")
    monkeypatch.setattr(NM.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("ro")))
    body = _call(R.post_backfill_diagnose, {"project": KEY})[1]
    assert body["lines"] == ["relaunch requested", _line("starting")]
    assert not list(bf.part.glob("supervisor.meta.*"))  # no temp file left
    monkeypatch.setattr(NM, "checkout_version", lambda cfg: "")  # unknown: never restarts
    _holder(bf, "version-skew")
    assert _call(R.post_backfill_start, {"project": KEY})[0] == 200 and len(bf.stops) == 2


def _holder_on(s, head):
    """A healthy holder of version WANT whose meta records ``head`` (None: no
    field, as a supervisor older than the field writes)."""
    _holder(s, "healthy")
    meta = json.loads((s.part / "supervisor.meta").read_text())
    if head is not None:
        meta["head"] = head
    (s.part / "supervisor.meta").write_text(json.dumps(meta))


def test_a_supervisor_on_another_commit_is_version_skew(bf, monkeypatch):
    """Two commits of one release carry the same version, so a supervisor left
    on old code after a pull read as current and Diagnose/Start left it. The
    meta's ``head`` against the checkout HEAD catches it: the cause is
    ``version-skew`` and the unforced restart replaces it, keeping ``head`` in
    the start shape. No ``head`` (an older supervisor), an unreadable checkout
    HEAD, or an unknown checkout version: never skewed."""
    A, B = "a" * 40, "b" * 40
    monkeypatch.setattr(NM, "checkout_head_of", lambda cfg: B)
    monkeypatch.setattr(NM, "installed_head_of", lambda cfg: B)   # an update installed B
    _holder_on(bf, A)
    assert NM.supervisor_cause(NM.load_config()) == "version-skew"
    assert _call(R.post_backfill_start, {"project": KEY})[0] == 200
    assert bf.restarts == [False] and len(bf.stops) == 1
    assert bf.stops[0]["head"] == A and "head" in NM._META_START_KEYS
    for head in (B, None):
        _holder_on(bf, head)
        assert NM.supervisor_cause(NM.load_config()) == "healthy"
        assert _call(R.post_backfill_start, {"project": KEY})[0] == 200
    assert len(bf.stops) == 1
    _holder_on(bf, A)
    monkeypatch.setattr(NM, "checkout_head_of", lambda cfg: "")
    assert NM.supervisor_cause(NM.load_config()) == "healthy"
    monkeypatch.setattr(NM, "checkout_head_of", lambda cfg: B)
    monkeypatch.setattr(NM, "checkout_version", lambda cfg: "")
    assert NM.supervisor_cause(NM.load_config()) == "healthy"
    assert _call(R.post_backfill_start, {"project": KEY})[0] == 200
    assert len(bf.stops) == 1


def test_a_healthy_supervisor_probe_does_not_fork_git(bf, monkeypatch):
    """``supervisor_cause`` is polled by the app, so the head-skew check must
    not fork ``git rev-parse`` on every healthy probe. The installed-head stamp
    is read first: with no stamp, or one equal to the supervisor's own
    ``head``, the checkout HEAD is never read."""
    A, B = "a" * 40, "b" * 40
    reads = []
    monkeypatch.setattr(NM, "checkout_head_of", lambda cfg: reads.append(1) or B)
    for stamp in ("", A):
        monkeypatch.setattr(NM, "installed_head_of", lambda cfg, s=stamp: s)
        _holder_on(bf, A)
        assert NM.supervisor_cause(NM.load_config()) == "healthy"
    assert reads == []
    monkeypatch.setattr(NM, "installed_head_of", lambda cfg: B)
    assert NM.supervisor_cause(NM.load_config()) == "version-skew" and reads == [1]


def test_a_refused_stop_is_reported_and_starts_nothing(bf):
    """A stop the running supervisor refused (it could not be signalled) must
    not report "relaunch requested" and wait out the lease for a lock it never
    gets. It reports the refusal, spawns nothing and puts back the meta the
    probe reads."""
    _holder(bf, "supervisor-credentials")   # a meta field outside the start shape is kept too
    before = (bf.part / "supervisor.meta").read_text()
    bf.stop_result = {"ok": False, "stopped": False, "detail": "could not signal pid 7: EPERM"}
    res = NM.restart_supervisor_if_older(NM.load_config(), True)   # the fixture records spawns
    assert res["ok"] is False and res["refused"] and "EPERM" in res["detail"], res
    assert bf.spawned == [] and bf.starts == []
    assert (bf.part / "supervisor.meta").read_text() == before   # byte for byte
    # With no supervisor.meta (the lock's legacy mirror only) none is left behind.
    (bf.part / "supervisor.meta").unlink()
    (bf.part / "supervisor.lock").write_text(before)
    assert NM.restart_supervisor_if_older(NM.load_config(), True)["refused"]
    assert not (bf.part / "supervisor.meta").exists()
    assert not list(bf.part.glob("supervisor.meta.*"))


def test_the_start_shape_keeps_what_the_running_supervisor_advertises(bf):
    """The app's meta rewrite must keep ``reexec`` and ``backfill_v2``: without
    them, during its drain `update apply` read an unsupported supervisor (stop
    and relaunch, fighting the app's restart) and `step` handed no backfill-v2
    task to it. Anything else that is not part of the start shape still goes."""
    _holder(bf, "healthy")
    meta = json.loads((bf.part / "supervisor.meta").read_text())
    meta.update(reexec=1, backfill_v2=1, stale_extra="x")
    assert NM._rewrite_meta_at_start(bf.part, meta)
    got = json.loads((bf.part / "supervisor.meta").read_text())
    assert got["reexec"] == 1 and got["backfill_v2"] == 1 and "stale_extra" not in got


def test_a_developer_commit_in_the_checkout_is_not_version_skew(bf, monkeypatch, tmp_path):
    """Every commit, checkout or rebase in a developer's checkout moves HEAD;
    restarting the supervisor on each would leave no dispatcher for a drain of
    up to 10 minutes. Skew needs the HEAD to be the one an update installed:
    the stamp in the checkout's venv, the gate bin/worker-supervisor applies."""
    from nmcore import admin as AD

    A, B = "a" * 40, "b" * 40
    root = tmp_path / "ck"
    (root / ".venv").mkdir(parents=True)
    monkeypatch.setattr(NM, "checkout_root", lambda cfg: str(root))
    monkeypatch.setattr(NM, "checkout_head_of", lambda cfg: B)
    _holder_on(bf, A)
    for stamp in (None, A):   # no update ever installed / a dev commit after the update of A
        if stamp:
            (root / ".venv" / AD.INSTALLED_HEAD_STAMP).write_text(stamp + "\n")
        assert NM.supervisor_cause(NM.load_config()) == "healthy"
        assert _call(R.post_backfill_start, {"project": KEY})[0] == 200
    assert bf.stops == []
    (root / ".venv" / AD.INSTALLED_HEAD_STAMP).write_text(B + "\n")   # an update installed B
    assert NM.installed_head_of(NM.load_config()) == B
    assert NM.supervisor_cause(NM.load_config()) == "version-skew"


@pytest.mark.parametrize("cause", ("no-supervisor", "supervisor-degraded", "version-skew"))
def test_status_get_never_starts_or_restarts(bf, cause):
    """GET never starts, signals or restarts a supervisor; it names the cause."""
    _holder(bf, cause)
    st, body = _call(R.get_backfill_status, query={"project": KEY})
    assert st == 200 and body["worker"] == cause and body["lines"] == [_line(cause)]
    assert bf.starts == bf.stops == bf.restarts == bf.spawned == []
    assert [r[0] for r in bf.runs] == [[EXE, "status", "--scope", SC]]


@pytest.mark.parametrize("button", ("status", "retry", "start"))
def test_page_buttons_run_backend_routes(bf, button, monkeypatch):
    """Each page button's route runs the CLI as a fixed argv list, no shell,
    under the supervisor's env (not the gateway's), returning stdout byte for
    byte (never stderr); Retry runs on the app's session file, Start starts.
    The page's Retry button posts to ``/backfill/settle-retry`` (the panel
    offers it only after status does), so the ``retry`` case runs that route:
    status (offering the source), ``settle --retry``, status again."""
    page = {"status": "/backfill/status", "retry": "/backfill/settle-retry",
            "start": "/backfill/start"}[button]
    assert f"'{page}'" in (APP_ROOT / "ui" / "dist" / "page.mjs").read_text()
    if button == "retry":
        real = NM.subprocess.run

        def offering(argv, **kw):
            r = real(argv, **kw)
            if argv[1] == "status":
                r = subprocess.CompletedProcess(argv, r.returncode, stdout=r.stdout,
                                                stderr=_offer_line(OFFER) + "\n" + r.stderr)
            return r
        monkeypatch.setattr(NM.subprocess, "run", offering)
    h, extra = {"status": (R.get_backfill_status, []), "retry": (R.post_backfill_settle_retry,
                []), "start": (R.post_backfill_start, [])}[button]
    st, body = _call(h, {"project": KEY, "source": SRC}, {"project": KEY})
    assert st == 200 and body["output"] == OUT and body["exit"] == 3
    assert bf.starts == ([True] if button != "status" else [])
    want = [[EXE, "status", "--scope", SC, *extra]]
    if button == "retry":
        want = [want[0], [EXE, "settle", "--scope", SC, "--retry", SRC], want[0]]
    assert [argv for argv, _kw in bf.runs] == want
    for argv, kw in bf.runs:
        assert kw["shell"] is False
        assert kw["stdin"] is subprocess.DEVNULL and kw["env"]["NEPTUNE_GRAPH_ID"] == GRAPH
        assert "NEPTUNE_ANALYTICS_ENDPOINT_URL" not in kw["env"]
        if argv[1] == "settle":
            sid = Path(kw["cwd"], "neptune-memory-state", "session-id")
            assert re.fullmatch(r"s-[0-9a-f]{12}\n", sid.read_text())
            assert sid.stat().st_mode & 0o777 == 0o600
        else:
            assert kw["cwd"] is None


def test_the_old_retry_route_runs_only_for_an_offered_source(bf, monkeypatch):
    """``POST /backfill/retry`` (no page button calls it) runs
    ``status --retry <source>`` only when status offers that source a Retry,
    as ``/backfill/settle-retry`` does; else 409 with status alone run."""
    calls = _cli(monkeypatch)
    st, body = _call(R.post_backfill_retry, {"project": KEY, "source": SRC})
    assert st == 409 and body["error"] == R.NOT_OFFERED.format(source=SRC)
    assert [c[0] for c in calls] == [["status", "--scope", SC]] and bf.restarts == []
    calls = _cli(monkeypatch, offers=[OFFER])
    st, body = _call(R.post_backfill_retry, {"project": KEY, "source": SRC})
    assert st == 200 and body["output"] == OUT
    assert [c[0] for c in calls] == [["status", "--scope", SC],
                                     ["status", "--scope", SC, "--retry", SRC]]
    sid = Path(calls[-1][2], "neptune-memory-state", "session-id")
    assert re.fullmatch(r"s-[0-9a-f]{12}\n", sid.read_text()) and calls[-1][3] is False


def test_status_reply_carries_each_steps_state_without_ids(bf, monkeypatch):
    """The work task's outcome (why it is blocked) is on status's stderr,
    which the app does not pass on. The reply carries each step's
    state and outcome from status's ``[bf2-status] task`` lines, without the
    task id; any other stderr line stays out. A status cut by the timeout
    keeps what it printed first (it streams its fast lines)."""
    err = ("[bf2-status] task https://g.example/task/T-0000936846ce work github:github.com/example/demo: "
           "blocked, attempt 3, changed 2026-11-25T18:53:12Z; outcome \"[config] 1 of 11245 "
           "items need a person before they can be saved\"\n[bf2] S-0000abcd\n")
    monkeypatch.setattr(NM.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 3, stdout=OUT, stderr=err))
    st, body = _call(R.get_backfill_status, query={"project": KEY})
    assert st == 200 and body["output"] == OUT
    assert body["tasks"] == ["work github:github.com/example/demo: blocked, attempt 3, changed "
                             "2026-11-25T18:53:12Z; outcome \"[config] 1 of 11245 items need a "
                             "person before they can be saved\""]
    assert "T-0000936846ce" not in json.dumps(body) and "S-0000abcd" not in json.dumps(body)

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 120, output=b"Run initial started.\n",
                                        stderr=err.encode())
    monkeypatch.setattr(NM.subprocess, "run", slow)
    st, body = _call(R.get_backfill_status, query={"project": KEY})
    assert st == 503 and body["error"] == "TimeoutExpired"
    assert body["output"] == "Run initial started.\n" and len(body["tasks"]) == 1
    assert "'Steps of the run:'" in (APP_ROOT / "ui" / "dist" / "page.mjs").read_text()


def test_the_pinned_key_finds_its_project(bf, monkeypatch):
    """With the real writers (``pin``'s key, ``status``'s sources) the routes
    find the project; another graph's file or a key two scopes claim is none."""
    pin = pytest.importorskip("neptune_memory.backfill.pin")
    ls = pytest.importorskip("neptune_memory.backfill.local_status")
    scope = "https://g.example/scope/S-000089ab"
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", GRAPH)
    # An app-managed graph: its workers run with no endpoint override, so their
    # files and the app share the dispatch partition name.
    monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    pin._remember_key(scope, "other")
    ls.update(scope, sources=[{"source_key": "github:github.com/example/demo"}])
    assert R._backfill_projects(GRAPH)["other"] == {"scope": "S-000089ab", "sources": ["github:github.com/example/demo"]}
    assert R._backfill_projects("g-example002") == {}
    ls.update(scope, project_key=KEY)
    assert KEY not in R._backfill_projects(GRAPH)


# ── Per-graph local files ──────────────────────────────────────────────────

def test_the_bell_reads_every_graphs_outbox_and_carries_its_cursor_over(data, monkeypatch):
    """The bell reads ``<graph-key>/<hex>.jsonl`` of every graph and the flat
    outboxes not yet moved; when a flat outbox moves (the real writer's move),
    its cursor carries over: nothing pushed twice, nothing lost."""
    notify = pytest.importorskip("neptune_memory.backfill.notify")
    ls = pytest.importorskip("neptune_memory.backfill.local_status")
    home = data / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    _write(home, "flat one")
    bus = _Bus()
    assert _drain(_state(bus), data, _kc())["sent"] == 1
    _write(home, "flat two")
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example003")
    assert ls.adopt_legacy(SCOPE)
    assert not (BN.outbox_dir(home) / f"{HEX}.jsonl").exists()
    notify.notify_local(SCOPE, "started", now="2026-11-11T16:00:00Z", home=home,
                        project="demo", n=1)
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example004")
    notify.notify_local(SCOPE, "started", now="2026-11-11T16:00:00Z", home=home,
                        project="demo", n=2)
    assert _drain(_state(bus), data, _kc())["sent"] == 3
    assert [p.body for p in bus.pushed] == [
        "flat one", "flat two", "Backfill for demo started: reading 1 sources.",
        "Backfill for demo started: reading 2 sources."]
    # One group per project, the graph directory and its key left out.
    assert {p.group_key for p in bus.pushed} == {f"backfill:{HEX}"}
    assert _drain(_state(bus), data, _kc())["sent"] == 0


def test_the_app_finds_this_graphs_project_in_its_directory(bf, monkeypatch):
    """``_backfill_projects`` reads this graph's directory (named as the app's
    supervisor partition) and still reads a flat file of this graph; another
    graph's directory is not read; a directory file wins over a flat one."""
    ls = pytest.importorskip("neptune_memory.backfill.local_status")
    monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    other = "https://g.example/scope/S-000089ab"
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example002")
    ls.update(other, project_key="theirs", sources=[{"source_key": "github:github.com/example/other"}])
    assert R._backfill_projects(GRAPH) == {KEY: {"scope": f"S-{HEX}", "sources": [SRC]}}
    assert R._backfill_projects("g-example002")["theirs"]["scope"] == "S-000089ab"
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", GRAPH)
    ls.update(f"https://g.example/scope/S-{HEX}", sources=[{"source_key": "github:github.com/example/demo"}])
    sd = Path(os.environ["HOME"]) / ".local/share/neptune-memory/backfill-status"
    assert (sd / GRAPH / f"{HEX}.json").exists() and not (sd / f"{HEX}.json").exists()
    assert R._backfill_projects(GRAPH)[KEY] == {"scope": f"S-{HEX}", "sources": ["github:github.com/example/demo"]}
    (sd / f"{HEX}.json").write_text(json.dumps(
        {"project_key": KEY, "graph_id": GRAPH, "sources": [{"source_key": "stale:x"}]}))
    assert R._backfill_projects(GRAPH)[KEY]["sources"] == ["github:github.com/example/demo"]


@pytest.mark.parametrize("sign", ["claim", "record", "status", "ledger", "outbox", "marker"])
def test_the_app_leaves_an_unbound_flat_project_another_graph_began_to_move(
        bf, monkeypatch, sign):
    """The CLI's ownership rule in the app: an unbound flat status file that
    another graph claimed, or began to move (each sign alone), is that graph's."""
    share = Path(os.environ["HOME"]) / ".local/share/neptune-memory"
    sd, other, g = share / "backfill-status", "000089ab", "g-example002"
    (sd / f"{other}.json").write_text(json.dumps({"project_key": "theirs", "sources": []}))
    assert "theirs" in R._backfill_projects(GRAPH)
    if sign == "claim":
        (share / "backfill-adopt").mkdir()
        (share / f"backfill-adopt/{other}.claim").write_text(g)
    elif sign == "record":
        (share / "backfill-notify").mkdir()
        (share / "backfill-notify/moved.json").write_text(json.dumps(
            {"v": 1, "moved": {f"{other}.jsonl": f"{g}/{other}.jsonl"}}))
    else:
        sub, name = {"status": ("backfill-status", f"{other}.json"),
                     "ledger": ("backfill-requeue", f"{other}.json"),
                     "outbox": ("backfill-notify", f"{other}.jsonl"),
                     "marker": ("backfill-notify", f"{other}.sent.json")}[sign]
        (share / sub / g).mkdir(parents=True)
        (share / sub / g / name).write_text("{}")
    assert "theirs" not in R._backfill_projects(GRAPH)
    assert KEY in R._backfill_projects(GRAPH)


def test_the_app_reads_only_its_own_graph_directory(bf, monkeypatch):
    """A file under another graph's directory is not read, even one whose
    ``graph_id`` names this graph (a ``*/*.json`` walk would list it)."""
    sd = Path(os.environ["HOME"]) / ".local/share/neptune-memory/backfill-status"
    (sd / "localhost_8182").mkdir()
    (sd / "localhost_8182" / "000089ab.json").write_text(json.dumps(
        {"project_key": "theirs", "graph_id": GRAPH, "sources": []}))
    assert "theirs" not in R._backfill_projects(GRAPH)


def test_the_app_does_not_follow_a_symlinked_graph_directory(bf, tmp_path):
    """A symlink planted as this graph's status directory is not read."""
    sd = Path(os.environ["HOME"]) / ".local/share/neptune-memory/backfill-status"
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "000089ab.json").write_text(json.dumps(
        {"project_key": "theirs", "graph_id": GRAPH, "sources": []}))
    (sd / GRAPH).symlink_to(planted)
    assert "theirs" not in R._backfill_projects(GRAPH)
    assert KEY in R._backfill_projects(GRAPH)


# ── The panel's Retry (settle --retry) and its project list ─────────────────

OFFER = {"source": SRC, "status": "blocked", "cause": "waiting-on-blocked",
         "outcome": "[config] 1 of 9 items need a person before they can be saved; the first "
                    "is code:github.com/example/demo:abc: the answer was cut off.",
         "item": "code:github.com/example/demo:abc", "reason": "the answer was cut off"}
SETTLED = "code:github.com/example/demo will be read again: 2 of its steps were started again.\n"


def _offer_line(offer):
    return "[bf2-status] retry-offer " + json.dumps(offer, sort_keys=True)


def _cli(monkeypatch, *, offers=(), pre=None, settle_out=SETTLED, listing=None):
    """A fake CLI by verb; returns the calls (argv, timeout, cwd)."""
    calls = []

    def run(argv, **kw):
        calls.append((argv[1:], kw.get("timeout"), kw.get("cwd"), kw.get("shell")))
        if argv[1] == "settle":
            return subprocess.CompletedProcess(argv, 0, stdout=settle_out, stderr="[bf2] x")
        if "--list-projects" in argv:
            out, code = listing if isinstance(listing, tuple) else (json.dumps(listing), 0)
            return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")
        if pre is not None and sum(1 for c in calls if c[0][0] == "status") == 1:
            raise pre
        err = "\n".join([_offer_line(o) for o in offers] + ["[bf2] S-0000abcd"])
        return subprocess.CompletedProcess(argv, 3, stdout=OUT, stderr=err)
    monkeypatch.setattr(NM.subprocess, "run", run)
    return calls


def test_retry_offers_are_parsed_and_kept_to_the_projects_sources(bf, monkeypatch):
    """GET status carries status's Retry offers (stderr), only for the
    project's own sources; a malformed or foreign line is dropped."""
    err = "\n".join([_offer_line(OFFER), _offer_line(dict(OFFER, source="code:github.com/example/other")),
                     "[bf2-status] retry-offer {not json", "[bf2-status] retry-offer []",
                     _offer_line({"status": "blocked"}), "[bf2] S-0000abcd"])
    assert [o["source"] for o in NM.backfill_retry_offers(err)] == [SRC, "code:github.com/example/other"]
    _cli(monkeypatch, offers=[OFFER, dict(OFFER, source="code:github.com/example/other"),
                              dict(OFFER, source="code:x;id")])
    st, body = _call(R.get_backfill_status, query={"project": KEY})
    assert st == 200 and body["retry"] == [OFFER]


def test_settle_retry_refuses_bad_input_and_the_disable_window(bf, monkeypatch):
    """Unknown project 404; a bad or foreign source 400; disable window 403;
    none runs a CLI or touches a supervisor."""
    calls = _cli(monkeypatch, offers=[OFFER])
    assert _call(R.post_backfill_settle_retry, {"project": "other", "source": SRC})[0] == 404
    for src in ("code:x;id", "$(id)", "code:github.com/example/other", "", "code:a b"):
        assert _call(R.post_backfill_settle_retry, {"project": KEY, "source": src})[0] == 400
    monkeypatch.setattr(R.lifecycle, "stop_requested", lambda: {"reason": "app disabled"})
    assert _call(R.post_backfill_settle_retry, {"project": KEY, "source": SRC}) == (
        403, {"ok": False, "error": "bootstrap stopped: app disabled"})
    assert calls == [] and bf.starts == bf.restarts == []


@pytest.mark.parametrize("offers", ([], [dict(OFFER, source="code:github.com/example/other")]))
def test_settle_retry_refuses_a_source_status_does_not_offer(bf, monkeypatch, offers):
    """Status (run again first) does not offer this source a Retry (a torn
    node, a sign-in, a running, done or revoked source): 409, nothing else
    runs, the supervisor is not touched."""
    bf_sources = json.loads((Path(os.environ["HOME"]) / ".local/share/neptune-memory/"
                             f"backfill-status/{HEX}.json").read_text())
    assert bf_sources["sources"] == [{"source_key": SRC}]
    calls = _cli(monkeypatch, offers=offers)
    st, body = _call(R.post_backfill_settle_retry, {"project": KEY, "source": SRC})
    assert st == 409 and body["ok"] is False
    assert body["error"] == R.NOT_OFFERED.format(source=SRC) and body["retry"] == []
    assert [c[0] for c in calls] == [["status", "--scope", SC]]
    assert bf.restarts == bf.starts == []


def test_settle_retry_refuses_when_status_cannot_be_read(bf, monkeypatch):
    calls = _cli(monkeypatch, offers=[OFFER],
                 pre=subprocess.TimeoutExpired(["x"], 120, output=b"", stderr=b""))
    st, body = _call(R.post_backfill_settle_retry, {"project": KEY, "source": SRC})
    assert st == 503 and "nothing was started again" in body["error"]
    assert [c[0][0] for c in calls] == ["status"] and bf.restarts == []


def test_settle_retry_runs_settle_then_status(bf, monkeypatch):
    """An offered source: status, then ``settle --scope S --retry <source>``
    as a fixed argv list on the app's session file with the settle timeout,
    then status again; the reply carries settle's decisive line."""
    calls = _cli(monkeypatch, offers=[OFFER],
                 settle_out="[note]\n\ncode:github.com/example/demo will be read again: 2 of its steps "
                            "were started again.\n")
    st, body = _call(R.post_backfill_settle_retry, {"project": KEY, "source": SRC})
    assert st == 200 and body["output"] == OUT and body["retry"] == [OFFER]
    assert [c[0] for c in calls] == [["status", "--scope", SC],
                                     ["settle", "--scope", SC, "--retry", SRC],
                                     ["status", "--scope", SC]]
    (_, timeout, cwd, shell), = [c for c in calls if c[0][0] == "settle"]
    assert timeout == R.SETTLE_RETRY_TIMEOUT_S == 300 and shell is False
    sid = Path(cwd, "neptune-memory-state", "session-id")
    assert re.fullmatch(r"s-[0-9a-f]{12}\n", sid.read_text())
    assert all(c[1] == NM.BACKFILL_TIMEOUT_S and c[2] is None for c in calls
               if c[0][0] == "status")
    assert body["retried"] == {"source": SRC, "ok": True, "exit": 0, "error": None,
                               "line": SETTLED.strip()}
    assert bf.restarts == [False]  # the version check decides, as for the old Retry


def test_settle_retry_timeout_keeps_the_panel_answer(bf, monkeypatch):
    calls = _cli(monkeypatch, offers=[OFFER])
    real = NM.subprocess.run

    def run(argv, **kw):
        if argv[1] == "settle":
            calls.append((argv[1:], kw.get("timeout"), kw.get("cwd"), kw.get("shell")))
            raise subprocess.TimeoutExpired(argv, 300, output=b"", stderr=b"")
        return real(argv, **kw)
    monkeypatch.setattr(NM.subprocess, "run", run)
    st, body = _call(R.post_backfill_settle_retry, {"project": KEY, "source": SRC})
    assert st == 200 and body["retried"]["ok"] is False
    assert body["retried"]["error"] == "TimeoutExpired" and body["retried"]["line"] == ""
    assert [c[0][0] for c in calls] == ["status", "settle", "status"]


def _listed(*rows, truncated=False):
    return {"projects": list(rows), "truncated": truncated}


def _proj(key, scope, group, reason=None, run_key="initial"):
    return {"project_key": key, "scope": scope, "group": group, "reason": reason,
            "run_key": run_key, "run_started": "2026-11-26T08:00:00Z"}


def test_projects_lists_this_computers_projects_with_their_groups(bf, monkeypatch):
    """``status --list-projects --json`` once; only this computer's projects
    (key and scope), each group one of three; a key with no run is unlisted."""
    sd = Path(os.environ["HOME"]) / ".local/share/neptune-memory/backfill-status"
    (sd / "000089ab.json").write_text(json.dumps(
        {"project_key": "norun", "graph_id": GRAPH, "sources": []}))
    calls = _cli(monkeypatch, listing=_listed(
        _proj(KEY, f"S-{HEX}", "needs attention", "code:github.com/example/demo blocked: 1 of 9 ..."),
        _proj("theirs", "S-00007777", "in progress"),
        _proj(KEY, "S-00000000", "completed"),
        _proj("odd", "S-000089ab", "weird")))
    st, body = _call(R.get_backfill_projects)
    assert st == 200 and body["ok"] is True
    assert body["projects"] == [{"project_key": KEY, "run_key": "initial",
                                 "run_started": "2026-11-26T08:00:00Z",
                                 "group": "needs attention",
                                 "reason": "code:github.com/example/demo blocked: 1 of 9 ..."}]
    assert body["local"] == ["norun", KEY] and body["unlisted"] == ["norun"]
    ((argv, timeout, cwd, shell),) = calls
    assert argv == ["status", "--list-projects", "--json"] and shell is False
    assert timeout == 60 and cwd is None
    st_ = pytest.importorskip("neptune_memory.backfill.status")
    assert R.BACKFILL_GROUPS == st_.GROUPS


@pytest.mark.parametrize("listing", [("This computer's sign-in to the memory service has "
                                      "expired.\n", 4), ("not json", 0), ({"rows": []}, None)])
def test_projects_read_failure_keeps_this_computers_keys(bf, monkeypatch, listing):
    if listing[1] is None:
        listing = (json.dumps(listing[0]), 0)
    _cli(monkeypatch, listing=listing)
    st, body = _call(R.get_backfill_projects)
    assert st == 503 and body["ok"] is False and body["projects"] == []
    assert body["error"].startswith("the project list could not be read: ")
    assert body["local"] == [KEY]


def test_projects_empty_list_and_the_disable_window(bf, monkeypatch):
    calls = _cli(monkeypatch, listing=_listed())
    # The reply carries ``truncated`` (False here).
    assert _call(R.get_backfill_projects)[1] == {"ok": True, "projects": [], "local": [KEY],
                                                 "unlisted": [KEY], "truncated": False}
    monkeypatch.setattr(R.lifecycle, "stop_requested", lambda: {"reason": "app disabled"})
    assert _call(R.get_backfill_projects)[0] == 403 and len(calls) == 1


def test_projects_read_a_list_longer_than_the_status_output_cut(bf, monkeypatch):
    """The list is one JSON document, so the route keeps
    all of it; nmcore's default 16000-character cut (status's lines) would
    leave it unparseable and answer 503 for a graph with ~60 projects."""
    rows = [_proj(f"k{i:03d}", f"S-{i:08x}", "in progress", "x" * 120) for i in range(200)]
    rows.append(_proj(KEY, f"S-{HEX}", "completed"))
    assert len(json.dumps(_listed(*rows))) > NM.BACKFILL_OUTPUT_CHARS
    _cli(monkeypatch, listing=_listed(*rows))
    st, body = _call(R.get_backfill_projects)
    assert st == 200 and [p["project_key"] for p in body["projects"]] == [KEY]


def test_projects_say_when_the_list_was_cut(bf, monkeypatch):
    """``status --list-projects`` sets ``truncated`` when a
    read reached its bound; the route passes it to the panel's hint."""
    _cli(monkeypatch, listing=_listed(_proj(KEY, f"S-{HEX}", "in progress", "steps not read"),
                                      truncated=True))
    st, body = _call(R.get_backfill_projects)
    assert st == 200 and body["truncated"] is True
    assert body["projects"][0]["reason"] == "steps not read"


def test_the_new_routes_are_app_routes_outside_core_owned_subpaths(monkeypatch):
    monkeypatch.setattr(R, "AppRoute", collections.namedtuple("AppRoute", "method path handler"))
    mine = {("POST", "/backfill/settle-retry"), ("GET", "/backfill/projects")}
    assert mine <= {(r.method, r.path) for r in R.register_routes(None)}
    assert not [p for _, p in mine for c in R.CORE_OWNED_SUBPATHS
                if p == c or p.startswith(c + "/")]
