# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The end-to-end run, executed against an isolated ``KIROCREW_HOME``.

Everything else in this suite tests the app's code. This file runs the
PLATFORM's code — ``install_app``, ``register_app``, ``enable_app``,
``register_app_crons_with_service``, ``CronService``, and the gateway's own
``_cron_callback`` — from the mirror's venv against a throwaway home, so the
answers come from execution rather than from reading.

What it closes: the plan's last unknown, "the agent leg of cron is unproven".
``_cron_callback`` is a closure inside ``GatewayOrchestrator._init_cron``, so
there is no import that reaches it; the earlier probe supplied its own ``on_job``
and therefore never ran the real one. Here the orchestrator is constructed and
``_init_cron`` builds the real callback, which is then read back off the
CronService it binds it to and driven with a real armed job.

The boundary this run cannot cross is one line:
``session_allocation.py:1402  await provider.start()`` — the ACP backend spawn.
Stage 2 replaces the provider with a conforming ``LLMProvider`` that yields a
permission request, a chunk and a completion, and with only that faked the whole
callback runs: real session claim, real ``ContextBuilder.build_message``, real
``stream_and_collect`` under ``AUTO_APPROVE``, real usage row, real dedup, real
delivery.

Isolation, twice over, because ``KIROCREW_HOME`` is not enough:
``bridges._mcp_json_path()`` resolves ``Path.home()/".kiro"/"agents"``, which
reads ``HOME``. Every subprocess here is spawned with ``env -i``-style explicit
environment — never ``{**os.environ}`` — and the last test proves the real home
did not move.

Run: ``python3 -m pytest integrations/kirocrew/test/test_e2e_isolated.py -q``

@module test_e2e_isolated
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_ROOT.parent.parent

#: The gateway's own checkout and interpreter — env-only, NO default: a
#: hardcoded personal path made the suite silently skip on every other host
#: (including CI), so its green claimed coverage that was never exercised.
#:Set NM_KIROCREW_MIRROR to a KiroCrewMirror checkout with a
#: built .venv to run these; the module-level skip below names the variable
#: so a skip is a visible, deliberate absence rather than a wrong default.
MIRROR = Path(os.environ.get("NM_KIROCREW_MIRROR", "") or "/nonexistent")
MIRROR_SRC = MIRROR / "src"
GATEWAY_PY = MIRROR / ".venv" / "bin" / "python"
ENGINE_CLI = REPO_ROOT / "bin" / "neptune-memory-bootstrap"

#: The real home, resolved once. ``~`` is a symlink on this host, and a guard
#: that compares unresolved paths misses every write arriving by the other name.
REAL_HOME = Path(os.path.realpath(os.environ.get("HOME") or Path.home()))
REAL_CREW = REAL_HOME / ".kiro" / "crew"
REAL_AGENTS = REAL_HOME / ".kiro" / "agents"

#: Names this chain creates in a KiroCrew home. If one of these appears in the
#: REAL home during the run, isolation failed.
CHAIN_ARTIFACTS = ("crons.json", ".crons.lock", "cron-history", "cron-running")

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not GATEWAY_PY.is_file(), reason="set NM_KIROCREW_MIRROR to a KiroCrewMirror checkout with a built .venv (no default)"),
]


# ============================================================================
# Harness
# ============================================================================


def _env(root: Path) -> dict:
    """The complete environment for a driver subprocess.

    Built from nothing, not from ``os.environ``: the one variable this suite
    cannot afford to inherit is ``HOME``, and a copied environment is how 17
    real agent configs were overwritten. ``KIRO_HOME`` is pinned too —
    ``KIROCREW_HOME`` does not redirect the kiro agents directory, ``HOME``
    does, and pinning both means neither alone is load-bearing.
    """
    home = root / "home"
    (home / ".aws").mkdir(parents=True, exist_ok=True)
    return {
        # The running interpreter's dir first: images that install Python under
        # /usr/local/bin (python:3.12-slim) otherwise fail `env python3`.
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        "HOME": str(home),
        "KIROCREW_HOME": str(root / "crew"),
        "KIRO_HOME": str(home / ".kiro"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "AWS_CONFIG_FILE": str(home / ".aws" / "config"),
        "AWS_SHARED_CREDENTIALS_FILE": str(home / ".aws" / "credentials"),
        "AWS_EC2_METADATA_DISABLED": "true",
        "NM_MIRROR_SRC": str(MIRROR_SRC),
        "NM_APP_SRC": str(APP_ROOT),
        "NM_ENGINE_CLI": str(ENGINE_CLI),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _drive(script: str, root: Path, *argv: str, timeout: int = 600) -> dict:
    """Run one driver under the gateway's interpreter and parse its JSON.

    The driver prints exactly one JSON object on stdout even when it fails, so a
    crash is reported as evidence (``fatal``) rather than as an unparseable
    subprocess. stderr is folded in for the same reason.
    """
    root.mkdir(parents=True, exist_ok=True)
    path = root / "driver.py"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 — argv list, no shell
        [str(GATEWAY_PY), str(path), *argv],
        capture_output=True,
        timeout=timeout,
        env=_env(root),
        check=False,
    )
    raw = proc.stdout.decode("utf-8", "replace")
    try:
        payload = json.loads(raw)
    except ValueError:  # pragma: no cover — a driver that printed nothing
        pytest.fail(
            f"driver produced no JSON (exit {proc.returncode}):\n"
            f"stdout: {raw[-2000:]}\nstderr: {proc.stderr.decode(errors='replace')[-2000:]}"
        )
    payload["_exit"] = proc.returncode
    payload["_stderr"] = proc.stderr.decode("utf-8", "replace")[-4000:]
    assert not payload.get("fatal"), payload.get("fatal")
    return payload


def _snapshot() -> dict:
    """What the real home looks like, cheaply enough to take twice."""
    def entries(base: Path) -> list:
        try:
            return sorted(p.name for p in base.iterdir())
        except OSError:
            return []

    try:
        crontab = subprocess.run(  # noqa: S603 — fixed argv, read-only
            ["crontab", "-l"], capture_output=True, timeout=30, check=False
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):  # pragma: no cover
        crontab = "<unavailable>"
    return {
        "crew": entries(REAL_CREW),
        "agents": entries(REAL_AGENTS),
        "app": entries(REAL_CREW / "apps" / "neptune-memory"),
        "crontab": crontab,
    }


def _listing(base: Path) -> list:
    try:
        return sorted(p.name for p in base.iterdir())
    except OSError:
        return []


def produced_names(home: Path, crew: Path) -> dict:
    """What a run wrote into its isolated home, in ``_snapshot``'s shape: the
    names a leaking run would write into the real home."""
    return {
        "crew": set(_listing(crew)),
        "agents": set(_listing(home / ".kiro" / "agents")),
        "app": set(_listing(crew / "apps" / "neptune-memory")),
    }


def real_home_leaks(before: dict, after: dict, produced: dict) -> list:
    """Changes to the real home that the run could have made (T170).

    The real ``~/.kiro/crew`` and ``~/.kiro/agents`` belong to a live KiroCrew
    gateway, which writes there while the tests run, so a plain before/after
    comparison fails on its writes. Only a name that appeared or vanished AND
    that the run itself writes in its isolated home (``produced``) counts. The
    crontab has no other writer under test and must be byte-identical.
    """
    leaks = []
    for key in ("crew", "agents", "app"):
        changed = set(after.get(key, ())) ^ set(before.get(key, ()))
        leaks += [f"{key}/{name}" for name in sorted(changed & set(produced.get(key, ())))]
    if after.get("crontab") != before.get("crontab"):
        leaks.append("crontab")
    return leaks


# ============================================================================
# Driver: the install → trust → enable → arm → run chain, plus the gateway probe
# ============================================================================

CHAIN_DRIVER = r'''
"""Executed inside the gateway venv against an isolated home. Prints one JSON
object. argv[1] selects which trust shape to install under."""
import asyncio, json, os, sys, traceback
from pathlib import Path

sys.path.insert(0, os.environ["NM_MIRROR_SRC"])
APP_SRC = os.environ["NM_APP_SRC"]
KCH = Path(os.environ["KIROCREW_HOME"])
MODE = sys.argv[1]
out = {"steps": []}


def note(**kw):
    out["steps"].append(kw)


def write_config(trusted, local):
    KCH.mkdir(parents=True, exist_ok=True)
    (KCH / "config.json").write_text(json.dumps({"agent": {
        "provider": "acp",
        "apps_trusted": trusted,
        "apps_trusted_local": local,
        "apps_allow_third_party": False,
    }}), encoding="utf-8")


async def main():
    from kiro_crew.apps import bridges
    from kiro_crew.apps.manager import app_dir, enable_app, install_app
    from kiro_crew.config.paths import data_home, kiro_agents_dir

    note(step="paths", data_home=str(data_home()), kiro_agents_dir=str(kiro_agents_dir()),
         home=os.environ["HOME"])

    if MODE == "name-grant-only":
        # The trust shape the plan and the live host both carry.
        write_config(["neptune-memory"], [])
        r = install_app(APP_SRC)
        note(step="install", ok=r.ok, error=r.error, error_code=r.error_code)
        print(json.dumps(out, indent=1, default=str))
        return

    # MODE == "trust-after-install": install untrusted, grant, then observe what
    # the enable path can and cannot recover.
    write_config([], [])
    r = install_app(APP_SRC)
    note(step="install", ok=r.ok, error=r.error)
    crons_path = app_dir("neptune-memory") / "app-crons.json"
    reg = bridges.register_app("neptune-memory")
    note(step="register_untrusted", crons=reg.crons, errors=reg.errors,
         app_crons_exists=crons_path.is_file())

    write_config(["neptune-memory"], ["neptune-memory"])
    from kiro_crew.apps.execution import trusted_app_names
    note(step="trust_granted", trusted=sorted(trusted_app_names()))

    e = enable_app("neptune-memory")
    note(step="enable", ok=e.ok, error=e.error)

    from kiro_crew.cron import CronService, build_cron_session_context

    seen = []

    async def stub_on_job(job):
        skey, msg = build_cron_session_context(job)
        seen.append({"id": job.id, "name": job.name, "session_key": skey,
                     "approval_mode": job.approval_mode, "timeout_secs": job.timeout_secs,
                     "agent_id": job.agent_id, "enabled": job.enabled,
                     "message_chars": len(msg)})
        job.set_run_result("stub on_job ran")
        return "stub on_job ran"

    svc = await CronService.create(base_dir=data_home(), on_job=stub_on_job)
    note(step="register_crons_stale_snapshot",
         registered=await bridges.register_app_crons_with_service("neptune-memory", svc),
         app_crons_exists=crons_path.is_file(),
         jobs=[j.name for j in svc.list_jobs(include_disabled=True)])

    reg2 = bridges.register_app("neptune-memory")
    note(step="register_trusted", crons=reg2.crons, errors=reg2.errors,
         mcp=reg2.mcp_servers, skills=reg2.skills, agents=reg2.agents,
         app_crons_exists=crons_path.is_file())
    note(step="register_crons_after",
         registered=await bridges.register_app_crons_with_service("neptune-memory", svc))

    # ── Create the project's job the way the interview now does: cron_add
    # semantics — created_by stays "", the caller's session key is the owner,
    # the message carries the identity, the agent is named explicitly. ──
    MESSAGE = (
        "Follow the SOP at ~/.kiro/crew/skills/neptune-memory-bootstrap/sops/daily-sync.sop.md. "
        "scope_id: scope/S-0000e2e1. project_key: demo-project. FIRST run the preflight "
        "(shell: neptune-memory-bootstrap preflight, contract_version 2) with that scope_id; "
        "if project.bootstrapped is false, produce NO output and stop. Run the pinned "
        "procedure: ProcedureRun(run_key=<date>) plus TaskAwait when the worker supervisor "
        "is up, else follow the procedure body in-session. Registry reads scoped to THIS "
        "project's SourceRegistration nodes only; batches of at most 10; never "
        "ProcedureUpdate. Close by naming each SourceRegistration watermark from -> to, "
        "and report red if a deliverable is missing."
    )
    created = svc.add_job(
        name="nm-demo-project-daily-sync",
        message=MESSAGE,
        cron_expr="0 11 * * *",
        agent_id="NeptuneMemory",
        session_key="dashboard:e2e-interview-chat",
        persistent_session=False,
    )
    note(step="cron_add", job_id=created.id, name=created.name,
         created_by=created.created_by, session_key=created.session_key,
         enabled=created.enabled, agent_id=created.agent_id)

    def read_store():
        doc = json.loads((data_home() / "crons.json").read_text(encoding="utf-8"))
        return doc["jobs"] if isinstance(doc, dict) else doc

    out["crons_json"] = [{
        "id": row.get("id"), "name": row.get("name"), "created_by": row.get("created_by"),
        "enabled": row.get("enabled"), "user_paused": row.get("user_paused"),
        "agent_id": row.get("agent_id"), "approval_mode": row.get("approval_mode"),
        "timeout_secs": row.get("timeout_secs"), "timezone": row.get("timezone"),
        "script": row.get("script"), "command": row.get("command"),
        "session_key": row.get("session_key"),
        "cron_expr": (row.get("schedule") or {}).get("cron_expr"),
        "message_chars": len(row.get("message") or ""),
    } for row in read_store()]

    # ── Shape it the way the interview would ──
    target = created
    upd = await svc.update_job_async(target.id, approval_mode="auto", timeout_secs=7200)
    en = await svc.enable_job_async(target.id, True)
    note(step="arm", job_id=target.id, update_ok=upd is not None,
         approval_mode=getattr(upd, "approval_mode", None),
         timeout_secs=getattr(upd, "timeout_secs", None), enable_ok=en)

    # A second, sync-constructed service reads the store from scratch.
    fresh = CronService(base_dir=data_home())
    fj = next(j for j in fresh.list_jobs(include_disabled=True) if j.id == target.id)
    note(step="arm_reload", approval_mode=fj.approval_mode, timeout_secs=fj.timeout_secs,
         enabled=fj.enabled, user_paused=fj.user_paused)

    # ── Manual run: ignores `enabled`, writes a history row ──
    note(step="run_job", returned=await svc.run_job(target.id), on_job_calls=seen)
    hist = data_home() / "cron-history" / f"{target.id}.jsonl"
    out["cron_history"] = [json.loads(line) for line
                           in hist.read_text(encoding="utf-8").splitlines() if line.strip()]
    after = {r["id"]: r for r in read_store()}[target.id]
    note(step="post_run_store", last_status=after.get("last_status"),
         last_result=after.get("last_result"), last_run_ts_set=bool(after.get("last_run_ts")))
    await svc.stop()

    out["gateway"] = {}
    for name, fn in (("stage1_no_sessions", stage1), ("stage2_fake_acp", stage2),
                     ("stage3_real_factory", stage3)):
        try:
            out["gateway"][name] = await fn(target.id)
        except BaseException:
            out["gateway"][name] = {"driver_error": traceback.format_exc(limit=8)}
    print(json.dumps(out, indent=1, default=str))


async def orchestrator():
    from kiro_crew.config.loader import KiroCrewConfig
    from kiro_crew.slack.gateway import GatewayOrchestrator
    return GatewayOrchestrator(KiroCrewConfig.load(), no_dashboard=True, no_crons=True,
                               no_open=True)


async def real_callback(orch):
    """The only way to hold the real ``_cron_callback``: let ``_init_cron``
    build it, then read it off the CronService it binds it to. ``no_crons``
    keeps that call from arming a timer."""
    await orch._init_cron()
    return orch.cron_svc, getattr(orch.cron_svc, "_on_job", None)


async def stage1(job_id):
    orch = await orchestrator()
    res = {"sessions_is_none": orch.sessions is None,
           "ctx_builder_is_none": orch.ctx_builder is None}
    svc, cb = await real_callback(orch)
    res["callback"] = getattr(cb, "__qualname__", str(cb))
    job = next((j for j in svc.list_jobs(include_disabled=True) if j.id == job_id), None)
    res["job"] = job.name if job else None
    try:
        res["result"] = await cb(job)
    except BaseException:
        res["traceback"] = traceback.format_exc()
    await svc.stop()
    return res


def fake_provider():
    from kiro_crew.providers.base import (EVENT_COMPLETE, EVENT_PERMISSION_REQUEST,
                                          EVENT_TEXT_CHUNK, LLMEvent, LLMProvider)

    class FakeAcp(LLMProvider):
        """Conforming provider that spawns no backend and calls no model."""

        def __init__(self, key="", **kw):
            self.key = key
            self.kwargs = kw
            self._sid = "fake-%08x" % (abs(hash(key)) % 0xFFFFFFFF)
            self.prompts = []
            self.approved = []
            self.rejected = []

        @property
        def session_id(self):
            return self._sid

        @property
        def cwd(self):
            return os.getcwd()

        async def start(self):
            return None

        async def shutdown(self):
            return None

        async def stream(self, message):
            self.prompts.append(message)
            # One harmless permission request, so the approval policy the
            # callback chose is observable rather than inferred.
            yield LLMEvent(kind=EVENT_PERMISSION_REQUEST, request_id="req-1",
                           title="ProcedureRun", tool_kind="mcp")
            yield LLMEvent(kind=EVENT_TEXT_CHUNK, text="isolated fake turn: no model ran.")
            yield LLMEvent(kind=EVENT_COMPLETE)

        async def approve_tool(self, request_id, *, always=False):
            self.approved.append(request_id)

        async def reject_tool(self, request_id):
            self.rejected.append(request_id)

        def context_usage_pct(self):
            return 0.0

    return FakeAcp


async def stage2(job_id):
    """Real SessionManager and ContextBuilder; only the ACP provider is faked."""
    from kiro_crew.config.loader import KiroCrewConfig
    from kiro_crew.context import ContextBuilder
    from kiro_crew.hooks import HookManager, hooks_config_from_config_dict
    from kiro_crew.learn import LessonStore
    from kiro_crew.memory import MemoryStore
    from kiro_crew.session import SessionManager
    from kiro_crew.skills import SkillsLoader

    cfg = KiroCrewConfig.load()
    orch = await orchestrator()
    FakeAcp = fake_provider()
    made = []

    def factory(key="", **kw):
        made.append(FakeAcp(key, **kw))
        return made[-1]

    memory = MemoryStore()
    memory.init()
    orch.ctx_builder = ContextBuilder(memory=memory, skills=SkillsLoader(install_builtins=False),
                                      hooks=HookManager(hooks_config_from_config_dict(cfg.hooks)),
                                      lessons=LessonStore(), bot_name=cfg.agent.bot_name)
    orch.sessions = SessionManager(cfg, provider_factory=factory)
    svc, cb = await real_callback(orch)
    job = next((j for j in svc.list_jobs(include_disabled=True) if j.id == job_id), None)
    res = {"job": job.name if job else None}
    try:
        res["result"] = await cb(job)
    except BaseException:
        res["traceback"] = traceback.format_exc()
    res["providers_created"] = len(made)
    res["session_keys"] = [p.key for p in made]
    res["prompt_chars"] = [len(p) for prov in made for p in prov.prompts]
    res["prompt_head"] = (made[0].prompts[0][:200] if made and made[0].prompts else "")
    res["prompt_carries_cron_message"] = any(
        "ProcedureRun" in p for prov in made for p in prov.prompts)
    res["extra_env_seen"] = [prov.kwargs.get("extra_env") for prov in made]
    res["approved"] = [rid for prov in made for rid in prov.approved]
    res["rejected"] = [rid for prov in made for rid in prov.rejected]
    res["job_last_status"] = getattr(job, "last_status", None)
    res["job_last_result"] = getattr(job, "last_result", None)
    await svc.stop()
    return res


async def stage3(job_id):
    """What the REAL factory builds — constructed only. ``start()`` is the spawn,
    and calling it would run an unattended auto-approved model turn."""
    import inspect

    from kiro_crew.config.loader import KiroCrewConfig, build_provider_factory

    factory = build_provider_factory(KiroCrewConfig.load())
    provider = factory("cron:probe", agent=None, channel_id=None, model_override=None, cwd=None)
    client = getattr(provider, "_client", None) or getattr(provider, "client", None)
    # What makes ``start`` the provider's own spawn: the class binds it in its
    # own namespace and it is a coroutine function. KiroCrew pins both in
    # test/test_acp_bindings.py. Its __module__/__qualname__ follow whichever
    # owner module holds the body (KiroCrew #20838 moved it to acp_lifecycle,
    # turning "AcpProvider.start" into "start"), so they are recorded for the
    # failure message only, never compared.
    start = vars(type(provider)).get("start")
    return {"provider_class": type(provider).__name__,
            "client_class": type(client).__name__ if client is not None else None,
            "is_acp_runtime_backend": getattr(provider, "is_acp_runtime_backend", None),
            "start_bound_on_class": start is not None,
            "start_is_coroutine": inspect.iscoroutinefunction(start),
            "start_defined_at": (f"{start.__module__}:{start.__qualname__}"
                                 if start is not None else None)}


try:
    asyncio.run(main())
except Exception:
    out["fatal"] = traceback.format_exc()
    print(json.dumps(out, indent=1, default=str))
'''


# ============================================================================
# Driver: the app's own surfaces — routes, the engine CLI, the install ledger
# ============================================================================

SURFACES_DRIVER = r'''
"""Real aiohttp over the app's route table, the engine CLI as a subprocess, and
the install ledger in process — it has no route, and never had a server."""
import asyncio, json, os, secrets, subprocess, sys, traceback, types
from pathlib import Path

sys.path.insert(0, os.environ["NM_MIRROR_SRC"])
APP_SRC = Path(os.environ["NM_APP_SRC"])
ENGINE_CLI = os.environ["NM_ENGINE_CLI"]
KCH = Path(os.environ["KIROCREW_HOME"])
out = {}
PROJECT = "e2e-probe"


def install():
    KCH.mkdir(parents=True, exist_ok=True)
    # Both markers. A bare apps_trusted name is treated as predating repository
    # binding, and install_app refuses a local directory source without the
    # apps_trusted_local marker beside it.
    (KCH / "config.json").write_text(json.dumps({"agent": {
        "apps_trusted": ["neptune-memory"],
        "apps_trusted_local": ["neptune-memory"],
    }}), encoding="utf-8")
    from kiro_crew.apps import bridges
    from kiro_crew.apps.manager import app_dir, enable_app, install_app

    r = install_app(str(APP_SRC))
    out["install"] = {"ok": r.ok, "error": r.error}
    reg = bridges.register_app("neptune-memory")
    out["register"] = {"crons": reg.crons, "mcp": reg.mcp_servers, "errors": reg.errors}
    e = enable_app("neptune-memory")
    out["enable"] = {"ok": e.ok, "error": e.error}
    return app_dir("neptune-memory")


async def promote_crons():
    """The enable step ``manager.enable_app`` does not do, and the gateway does.

    ``register_app`` only stages ``app-crons.json``. The CronService store —
    ``<data home>/crons.json``, the file the ledger's cron prober reads — is
    written by ``register_app_crons_with_service``, which the gateway calls from
    ``apps.hooks_integration.on_app_enable`` and again at startup. Skip it and
    the host has no scheduled cron at all, so the ledger rightly reports the
    recorded cron effect gone.

    Every manifest cron ships ``enabled: false``, and the service is stopped
    immediately: this arms the store, not a job.
    """
    from kiro_crew.apps import bridges
    from kiro_crew.config.paths import data_home
    from kiro_crew.cron import CronService

    async def unreached(job):
        return "the surfaces driver runs no job"

    svc = await CronService.create(base_dir=data_home(), on_job=unreached)
    try:
        # The manifest declares no crons any more; the interview creates one per
        # project. Model that here so the ledger's cron prober has a real row.
        svc.add_job(
            name="nm-demo-project-daily-sync",
            message="Follow the SOP. scope_id: scope/S-0000e2e1. project_key: demo-project.",
            cron_expr="0 11 * * *",
            agent_id="NeptuneMemory",
            session_key="dashboard:e2e-interview-chat",
            persistent_session=False,
            enabled=False,
        )
        out["cron_store"] = {
            "path": str(data_home() / "crons.json"),
            "registered": await bridges.register_app_crons_with_service(
                "neptune-memory", svc),
            "jobs": [j.name for j in svc.list_jobs(include_disabled=True)],
        }
    finally:
        await svc.stop()


def app_ctx(installed):
    return types.SimpleNamespace(name="neptune-memory", data_dir=str(installed / "data"),
                                 config={}, logger=None, health=None)


def run_on_startup(installed):
    """The enable-time hook the gateway imports and calls.

    Setup rather than subject: it is what registers the app's MCP entry in the
    crew registry, which is the file the ledger's ``mcp-entry`` prober reads. A
    raise here is left to reach ``main``, because every ledger observation below
    would otherwise report ``absent`` for a reason nothing states.

    @param installed the app dir the gateway copied to, i.e. what the ledger and
        the routes must be driven against rather than the authoring tree
    """
    sys.path.insert(0, str(installed))
    from backend import hooks as app_hooks

    app_hooks.on_startup(app_ctx(installed))


def engine_preflight():
    # The bootstrap CLI is internal (E6): a public tree has none, and its
    # cases live in edition/test/test_kirocrew_e2e_bootstrap.py.
    if not os.path.isfile(ENGINE_CLI):
        out["preflight"] = None
        return
    proc = subprocess.run([ENGINE_CLI, "preflight"],
                          input=json.dumps({"contract_version": 2}).encode(),
                          capture_output=True, timeout=240, check=False)
    raw = proc.stdout.decode("utf-8", "replace")
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    out["preflight"] = {"exit": proc.returncode, "json": payload, "raw_head": raw[:600],
                        "stderr_head": proc.stderr.decode("utf-8", "replace")[:600]}
    # The ensure subcommands left the CLI (ScopeCreate(ensure=true) and
    # ProcedureCreate + DecisionRecord replaced them) — argparse must refuse
    # them as unknown choices, not accept-and-noop.
    for gone in ("scope-ensure", "procedure-ensure", "sources-discover"):
        proc = subprocess.run([ENGINE_CLI, gone],
                              input=b"{}", capture_output=True, timeout=240,
                              check=False)
        out["engine_" + gone.replace("-", "_")] = {
            "exit": proc.returncode,
            "stdout_head": proc.stdout.decode("utf-8", "replace")[:300],
            "stderr_head": proc.stderr.decode("utf-8", "replace")[:600],
        }


async def serve(installed):
    """A stub gateway: token checking plus this app's own route table.

    Only two things are stubbed, and they are exactly the two the gateway owns:
    admitting a caller that presents the session token, and setting
    ``request["app"]`` so the handlers see an app-token caller. Every handler
    below it is the app's real one.
    """
    from aiohttp import web

    sys.path.insert(0, str(installed))
    from backend import routes as app_routes

    token = secrets.token_urlsafe(24)
    ctx = app_ctx(installed)

    @web.middleware
    async def auth(request, handler):
        if request.query.get("token") != token:
            return web.json_response({"error": "no token"}, status=403,
                                     headers={"X-Auth-Required": "1"})
        request["app"] = "neptune-memory"
        return await handler(request)

    app = web.Application(middlewares=[auth])
    declared = []
    for route in app_routes.register_routes(ctx):
        def bind(handler):
            async def wrapped(request):
                return await handler(request, ctx)
            return wrapped
        app.router.add_route(route.method, "/api/apps/neptune-memory" + route.path,
                             bind(route.handler))
        declared.append(route.method + " " + route.path)
    out["declared_routes"] = declared
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, runner.addresses[0][1], token


async def drive_routes(port, token):
    """The one surviving GET, with the token and without it.

    Selection and custom registration write agent configs, and
    ``test_mcp_servers.py`` drives those handlers directly. What only a
    real server answers is whether an untokened call reaches a handler at all.
    """
    import aiohttp

    url = "http://127.0.0.1:%d/api/apps/neptune-memory/mcp/servers" % port
    results = []
    async with aiohttp.ClientSession() as session:
        for notoken in (False, True):
            params = {}
            if not notoken:
                params["token"] = token
            async with session.get(url, params=params) as resp:
                text, status = await resp.text(), resp.status
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {"_raw": text[:300]}
            results.append({
                "call": "GET /mcp/servers" + (" (no token)" if notoken else ""),
                "status": status, "body": payload})
    out["route_calls"] = results


def drive_ledger():
    """The install inventory, in process: it is the app's own API, not a route.

    Against the INSTALLED copy, which is what makes this worth doing here rather
    than in ``test_ledger.py``: the epoch reads the gateway's ``installed.json``,
    and the cron prober reads the CronService store registration actually wrote.

    The scope is recorded first because the install epoch is
    ``installedAt|scope``, so a ledger with no graph scope reports every effect
    stale and staleness would mask a real disagreement below.
    """
    from nmcore import ledger

    steps = {"graph": ledger.record(PROJECT, "graph", [
        {"kind": "scope", "id": "S-0000e2e1", "detail": "throwaway project scope"}])}
    steps["kirocrew"] = ledger.record(PROJECT, "kirocrew", [
        {"kind": "cron", "id": "nm-demo-project-daily-sync",
         "detail": "interview-created project job"},
        {"kind": "mcp-entry", "id": "neptune-memory", "detail": "the app's own shim"},
        {"kind": "skill", "id": "neptune-memory-bootstrap", "detail": "SOPs"}])
    steps["inventory"] = ledger.inventory(PROJECT)
    steps["verify"] = ledger.verify(PROJECT)
    # The namespaced spelling app registration used to produce; kept as a probe
    # that the ledger still accepts both forms (_cron_spellings).
    steps["namespaced_cron"] = ledger.record(PROJECT, "kirocrew", [
        {"kind": "cron", "id": "neptune-memory/daily-sync",
         "detail": "the legacy namespaced spelling"}])
    out["ledger"] = steps


async def main():
    installed = install()
    await promote_crons()
    run_on_startup(installed)
    engine_preflight()
    drive_ledger()
    runner, port, token = await serve(installed)
    out["stub_gateway_port"] = port
    try:
        await drive_routes(port, token)
    finally:
        await runner.cleanup()
    print(json.dumps(out, indent=1, default=str))


try:
    asyncio.run(main())
except Exception:
    out["fatal"] = traceback.format_exc()
    print(json.dumps(out, indent=1, default=str))
'''


# ============================================================================
# Fixtures — each driver runs once per session; the tests only read its evidence
# ============================================================================


@pytest.fixture(scope="session")
def before() -> dict:
    """The real home as it stood before any driver ran."""
    return _snapshot()


@pytest.fixture(scope="session")
def chain(tmp_path_factory, before) -> dict:
    """Install untrusted, grant trust, enable, arm, run — plus the gateway probe.

    Under ``tmp_path_factory`` rather than ``tmp_path`` so the whole chain runs
    once; ``conftest``'s per-test guard still covers it, because the scan
    watches the run's basetemp and every path here is under it.
    """
    return _drive(CHAIN_DRIVER, tmp_path_factory.mktemp("e2e-chain"), "trust-after-install")


@pytest.fixture(scope="session")
def name_grant_only(tmp_path_factory, before) -> dict:
    """A home whose only grant is the bare ``apps_trusted`` name."""
    return _drive(CHAIN_DRIVER, tmp_path_factory.mktemp("e2e-name"), "name-grant-only",
                  timeout=300)


@pytest.fixture(scope="session")
def surfaces(tmp_path_factory, before) -> dict:
    """Routes over real aiohttp, the engine CLI, and the MCP server over stdio."""
    return _drive(SURFACES_DRIVER, tmp_path_factory.mktemp("e2e-surf"))


def _step(payload: dict, name: str) -> dict:
    for step in payload["steps"]:
        if step.get("step") == name:
            return step
    raise AssertionError(f"driver recorded no {name!r} step: {payload['steps']}")


# ============================================================================
# Step 1 — install and trust, in both orders
# ============================================================================


class TestTrustIsTwoKeysNotOne:
    """``apps_trusted`` alone does not admit a local directory install.

    The plan records the grant as ``agent.apps_trusted: ["neptune-memory"]``, and
    that is what this host carries. On this mirror a bare name grant is classified
    as predating repository binding, so ``install_app`` refuses the very install
    Phase 0 depends on until ``agent.apps_trusted_local`` names the app too.
    """

    def test_the_bare_name_grant_refuses_a_directory_install(self, name_grant_only):
        step = _step(name_grant_only, "install")
        assert step["ok"] is False, "a bare name grant admitted a local install"
        assert "repository" in step["error"], step["error"]

    def test_both_markers_together_admit_it(self, surfaces):
        assert surfaces["install"]["ok"] is True, surfaces["install"]["error"]


class TestTheInstallTimeSnapshotIsReadOnce:
    """Trust granted after install registers nothing until ``register_app`` reruns.

    ``_register_crons`` writes ``app-crons.json`` and is gated on trust;
    ``register_app_crons_with_service`` reads that file and nothing else. So an
    install performed while untrusted leaves the enable path with no crons to
    promote, however trusted the app is by then.
    """

    def test_an_untrusted_install_writes_no_app_crons(self, chain):
        step = _step(chain, "register_untrusted")
        assert step["app_crons_exists"] is False
        assert step["crons"] == []
        assert any("execution policy" in e for e in step["errors"]), step["errors"]

    def test_enabling_after_the_grant_still_registers_nothing(self, chain):
        step = _step(chain, "register_crons_stale_snapshot")
        assert _step(chain, "enable")["ok"] is True
        assert step["registered"] == [], "a stale snapshot produced jobs"
        assert step["jobs"] == []

    def test_registration_registers_no_crons_at_all_any_more(self, chain):
        """The manifest declares none: a job's message must carry ONE project's
        scope, so the unit is a job per project, created by the interview."""
        assert _step(chain, "register_trusted")["crons"] == []
        assert _step(chain, "register_crons_after")["registered"] == []


# ============================================================================
# Step 2 — what registration actually wrote
# ============================================================================


class TestTheInterviewCreatedJob:
    """Read from the isolated ``crons.json``. ``GET /api/crons`` never serializes
    ``created_by``, so the store is the only place ownership is observable.

    The job was created the way the interview now creates every project's jobs:
    ``cron_add`` semantics — no ``created_by``, the interview session as owner,
    the project identity baked into the message, the agent named explicitly."""

    def test_the_store_holds_exactly_the_project_job(self, chain):
        assert [row["name"] for row in chain["crons_json"]] == ["nm-demo-project-daily-sync"]

    def test_the_job_belongs_to_the_project_not_the_app(self, chain):
        """``cron_add`` sets no ``created_by`` — accepted deliberately: the job
        survives app uninstall, and the interview says so at close-out. The
        owner is the interview session, which is what lets the SAME interview
        cron_update / cron_trigger / cron_list it."""
        (row,) = chain["crons_json"]
        assert row["created_by"] == ""
        assert row["session_key"] == "dashboard:e2e-interview-chat"

    def test_it_is_an_agent_job_naming_the_primary_agent(self, chain):
        (row,) = chain["crons_json"]
        assert not (row["script"] or row["command"])
        assert row["agent_id"] == "NeptuneMemory"

    def test_the_message_carries_the_identity_a_cron_run_has_no_binding_for(self, chain):
        (row,) = chain["crons_json"]
        assert 0 < row["message_chars"] < 50_000


# ============================================================================
# Step 3 — arming the job the way the interview would
# ============================================================================


class TestArmingSurvivesAFreshLoad:
    """``update_job_async`` then ``enable_job_async``, then read it back from a
    service constructed from scratch. A cached answer would prove nothing."""

    def test_the_update_returned_what_it_persisted(self, chain):
        step = _step(chain, "arm")
        assert step["update_ok"] and step["enable_ok"]
        assert step["approval_mode"] == "auto"
        assert step["timeout_secs"] == 7200

    def test_a_second_service_reads_the_same_thing_off_disk(self, chain):
        step = _step(chain, "arm_reload")
        assert step["approval_mode"] == "auto"
        assert step["timeout_secs"] == 7200
        assert step["enabled"] is True
        assert step["user_paused"] is False, "enable_job_async must clear the manifest pause"


# ============================================================================
# Step 4 — the manual run and its history row
# ============================================================================


class TestTheManualRunAndWhatTheHistoryRowProves:
    """Named for what is left. There is no receipt store to check against any
    more, so the only question this can answer is what the host's own history row
    does and does not establish — and the answer is "the process exited"."""


    def test_run_job_dispatched_the_armed_job(self, chain):
        step = _step(chain, "run_job")
        assert step["returned"] is True
        assert len(step["on_job_calls"]) == 1
        call = step["on_job_calls"][0]
        assert call["approval_mode"] == "auto"
        assert call["timeout_secs"] == 7200

    def test_the_session_key_is_the_ephemeral_cron_form(self, chain):
        """``persistent_session: false`` means an ephemeral key per run, so the
        ``PUT /bindings {target: session, id: cron:<job_id>}`` the plan relies on
        must bind the STABLE prefix, not the key the run reports."""
        key = _step(chain, "run_job")["on_job_calls"][0]["session_key"]
        job_id = _step(chain, "arm")["job_id"]
        assert key.startswith(f"cron:{job_id}:"), key

    def test_the_history_row_records_a_manual_trigger(self, chain):
        rows = chain["cron_history"]
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["trigger"] == "manual"
        assert row["job_id"] == _step(chain, "arm")["job_id"]
        assert row["status"] == "success"
        assert row["run_id"] and row["started_at"] and row["finished_at"]

    def test_status_success_is_derived_from_the_process_not_the_work(self, chain):
        """This row says success because the callback returned, and the callback
        was a stub. Nothing grades a run any more — the receipt store went with
        the write-back routes — so a green history row is not evidence of work,
        and only what the job posts in its thread says what it delivered."""
        assert chain["cron_history"][0]["status"] == "success"
        assert "duration_ms" in chain["cron_history"][0]
        assert not {"tokens", "cost", "model", "verdict"} & set(chain["cron_history"][0])

    def test_the_store_carries_the_result_forward(self, chain):
        step = _step(chain, "post_run_store")
        assert step["last_status"] == "ok"
        assert step["last_run_ts_set"] is True


# ============================================================================
# Step 5 — the real gateway callback, and where it stops
# ============================================================================


class TestTheRealCronCallback:
    """The plan's last unknown. This is the real closure, not a stand-in."""

    def test_it_is_the_gateways_own_closure(self, chain):
        # The closure _init_cron creates, wherever _init_cron's body lives:
        # slack/gateway.py is on KiroCrew's shrink-only line-cap baseline, and
        # the owner-module split that moved AcpProvider.start (#20838) would
        # turn "GatewayOrchestrator._init_cron..." into "_init_cron...".
        callback = chain["gateway"]["stage1_no_sessions"]["callback"]
        assert (callback == "_init_cron.<locals>._cron_callback"
                or callback.endswith("._init_cron.<locals>._cron_callback")), callback

    def test_with_no_session_manager_it_stops_at_one_assert(self, chain):
        """Boundary 1, executed: everything before the session claim runs — the
        session-context build, the overlap guard, and the fire-time governance
        gate, which ADMITTED this job — and then line 4657 asserts."""
        stage = chain["gateway"]["stage1_no_sessions"]
        assert stage["sessions_is_none"] is True
        assert "AssertionError" in stage["traceback"]
        assert "gateway.py" in stage["traceback"]
        assert "assert self.sessions is not None" in stage["traceback"]

    def test_with_only_the_provider_faked_the_whole_callback_runs(self, chain):
        """Boundary 2, the real one. A conforming ``LLMProvider`` that yields two
        events is enough: the real SessionManager cold-starts a session, the real
        ContextBuilder builds the prompt, ``stream_and_collect`` runs the event
        loop, the usage row persists, and the callback returns the turn's text."""
        stage = chain["gateway"]["stage2_fake_acp"]
        assert "traceback" not in stage, stage.get("traceback")
        assert stage["result"] == "isolated fake turn: no model ran."
        assert stage["job_last_status"] == "ok"
        assert stage["providers_created"] == 1

    def test_the_context_builder_really_built_the_prompt(self, chain):
        """Not the cron ``message`` handed through: ``build_message`` prepends the
        agent system prompt, so the dispatched prompt is an order of magnitude
        larger than what the manifest declared."""
        stage = chain["gateway"]["stage2_fake_acp"]
        assert stage["prompt_carries_cron_message"] is True
        declared = max(row["message_chars"] for row in chain["crons_json"])
        assert stage["prompt_chars"] and stage["prompt_chars"][0] > declared

    def test_auto_mode_approves_a_tool_with_nobody_watching(self, chain):
        """What ``approval_mode="auto"`` buys, observed rather than read: the
        stream's permission request came back approved with ``on_tool_approval``
        None. The always-deny regexes and the sensitive-path floor still ran
        ahead of it — this request passed them."""
        stage = chain["gateway"]["stage2_fake_acp"]
        assert stage["approved"] == ["req-1"], stage
        assert stage["rejected"] == []

    def test_auto_mode_is_exported_to_nested_spawn_run_children(self, chain):
        """``_cron_extra_env`` re-injects the reserved var only for a job whose
        VALIDATED mode is auto, which is what lets a subagent inherit the grant
        without depending on parent-session resolution."""
        stage = chain["gateway"]["stage2_fake_acp"]
        assert stage["extra_env_seen"] == [{"KIROCREW_APPROVAL_MODE": "auto"}], (
            stage["extra_env_seen"]
        )

    def test_the_step_this_host_must_not_run_is_the_backend_spawn(self, chain):
        """The real factory builds an ``AcpProvider``; ``start()`` is what spawns
        the ACP runtime and asks a model. Constructed here, never started: these
        crons carry ``approval_mode="auto"``, so starting one would run an
        unattended, blanket-approved turn holding graph write and bash."""
        stage = chain["gateway"]["stage3_real_factory"]
        assert stage["provider_class"] == "AcpProvider"
        assert stage["is_acp_runtime_backend"] is True
        # Not inherited from a base provider, and still the async spawn.
        assert stage["start_bound_on_class"] is True, stage["start_defined_at"]
        assert stage["start_is_coroutine"] is True, stage["start_defined_at"]


# ============================================================================
# Step 6 — the app's own surfaces, for real
# ============================================================================


class TestTheBootstrapRoutesOverRealHttp:
    """The app's handlers behind a real aiohttp server, driven by a real client.

    The stub gateway contributes exactly what the gateway owns: admitting a
    caller that presents the session token, and setting ``request["app"]``.
    Everything below that is the app's code.
    """

    def _call(self, surfaces, name):
        hits = [c for c in surfaces["route_calls"] if c["call"] == name]
        assert hits, [c["call"] for c in surfaces["route_calls"]]
        return hits[0]

    def test_every_bootstrap_route_the_contract_names_is_registered(self, surfaces):
        """The route table as the gateway receives it. Four bootstrap routes, and
        not one of them on a path core registers first — a shadowed app route is
        dispatched to core's handler and its validation never runs.

        The five paths that went with the write-back server are named too:
        decisions, phases, sources and run receipts are gone, and the ledger is
        in process. A route reappearing here is a second store of what the graph
        already answers.
        """
        declared = set(surfaces["declared_routes"])
        for entry in ("GET /mcp/servers", "POST /mcp/servers",
                      "POST /mcp/servers/custom"):
            assert entry in declared, sorted(declared)
        for gone in ("/bootstrap/state", "/bootstrap/phase", "/bootstrap/sources",
                     "/bootstrap/ledger", "/runs", "/bootstrap/servers",
                     "/bootstrap/wiring"):
            assert not any(r.endswith(" " + gone) for r in declared), gone
        for owned in ("/config", "/manifest", "/token", "/_jobs"):
            assert not any(r.endswith(" " + owned) for r in declared), owned

    def test_a_call_without_a_token_is_refused(self, surfaces):
        """With the token the same path answers 200, so the 403 is attributable to
        the token rather than to a path nothing serves."""
        assert self._call(surfaces, "GET /mcp/servers")["status"] == 200
        assert self._call(surfaces, "GET /mcp/servers (no token)")["status"] == 403


class TestTheInstallLedgerInProcess:
    """The inventory that keeps an uninstall from touching graph state.

    Its route went with the write-back server; ``hooks.unwire`` is the caller and
    it reads the ledger in process. Driven here rather than only in
    ``test_ledger.py`` because the two things that decide its answers exist only
    under a real install — the epoch reads the gateway's ``installed.json``, and
    the cron prober reads the CronService store registration wrote.
    """

    def test_the_ledger_records_effects_plane_by_plane(self, surfaces):
        led = surfaces["ledger"]
        assert led["graph"]["recorded"] == 1
        assert led["kirocrew"]["recorded"] == 3
        planes = led["inventory"]["planes"]
        assert [e["kind"] for e in planes["kirocrew"]] == ["cron", "mcp-entry", "skill"]
        assert [e["kind"] for e in planes["graph"]] == ["scope"]
        assert not any(planes[p] for p in ("disk", "s3", "host"))

    def test_the_install_epoch_stamps_the_inventory_once_a_scope_exists(self, surfaces):
        """``data/`` survives an uninstall, so a ledger with no epoch is reported
        stale rather than trusted."""
        inv = surfaces["ledger"]["inventory"]
        assert inv["stale"] is False, inv
        assert inv["epoch"].endswith("|S-0000e2e1"), inv["epoch"]

    def test_the_graph_plane_reads_unknown_not_absent(self, surfaces):
        """The prober is network-free by design, and unknown must not read as
        gone — that is what would make a scope look deleted."""
        verify = surfaces["ledger"]["verify"]
        scope = [e for e in verify["effects"] if e["kind"] == "scope"][0]
        assert scope["observed"] == "unknown"
        assert scope["agrees"] is None

    def test_it_accepts_the_only_cron_id_the_store_can_match(self, surfaces):
        """``_named`` matches an effect id against the store's ``id`` or
        ``name``, and registration writes ``name =
        "neptune-memory/daily-sync"``. An ``_ID_RE["cron"]`` without a ``/``
        rejected that id before it could be recorded, so nothing could ever
        verify. Stated separately from the verify assertion below because the
        line is here: the pattern, not ``_named``.
        """
        step = surfaces["ledger"]["namespaced_cron"]
        assert step["recorded"] == 1, (
            f"the ledger refused the cron id registration produces: {step.get('rejected')}"
        )

    def test_a_recorded_cron_is_observable_by_the_ledgers_own_verifier(self, surfaces):
        """The interview records the job under the exact name it created —
        ``nm-<project_key>-daily-sync`` — and the store holds the same string,
        so the ledger's cron prober must read them as one cron.

        The evidence is the CronService store: a recorded cron the store does
        not hold is a cron the ledger should report gone.
        """
        assert "nm-demo-project-daily-sync" in surfaces["cron_store"]["jobs"]
        verify = surfaces["ledger"]["verify"]
        crons = [e for e in verify["effects"] if e["kind"] == "cron"]
        assert crons and all(e["agrees"] for e in crons), (
            "the ledger cannot see its own cron: recorded "
            f"{[e['recorded'] for e in crons]}, store holds "
            f"{surfaces['cron_store']['jobs']}"
        )


# ============================================================================
# Step 7 — the real home never moved
# ============================================================================


class TestTheRealHomeIsUntouched:
    """Last on purpose: it depends on every driver above having already run."""

    @pytest.fixture(autouse=True)
    def _after_everything(self, chain, name_grant_only, surfaces):
        return None

    def test_the_crontab_is_byte_identical(self, before):
        assert _snapshot()["crontab"] == before["crontab"]

    def test_no_chain_artifact_appeared_in_the_real_crew_home(self, before):
        """``crons.json`` is the sharp one: this chain creates it in every home it
        touches, and the real home has none."""
        new = set(_snapshot()["crew"]) - set(before["crew"])
        assert not (new & set(CHAIN_ARTIFACTS)), sorted(new & set(CHAIN_ARTIFACTS))

    def test_the_real_app_directory_gained_no_cron_manifest(self, before):
        new = set(_snapshot()["app"]) - set(before["app"])
        assert "app-crons.json" not in new, sorted(new)

    def test_the_real_agents_directory_gained_and_lost_nothing(self, before):
        after = _snapshot()["agents"]
        assert set(after) == set(before["agents"])

    def test_no_real_file_names_a_test_path(self, tmp_path_factory):
        """The leak that actually happened, and the only one a subprocess can
        cause: a tmp path written into a real config."""
        basetemp = str(tmp_path_factory.getbasetemp())
        needles = (basetemp, os.path.realpath(basetemp))
        hits = []
        for pattern in ("*.json", "apps/neptune-memory/*.json", "hooks.json", "mcp.json"):
            for path in list(REAL_CREW.glob(pattern)) + list(REAL_AGENTS.glob(pattern)):
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if any(needle in text for needle in needles):
                    hits.append(str(path))
        assert not hits, hits


def test_the_isolated_home_was_where_we_said_it_was(chain, tmp_path_factory):
    """The driver's own view of the two variables that decide, echoed back.

    Cheap, and it is the assertion that makes every other one in this file mean
    something: a driver that resolved the real home would have passed them all.
    """
    step = _step(chain, "paths")
    basetemp = os.path.realpath(tmp_path_factory.getbasetemp())
    for key in ("data_home", "kiro_agents_dir", "home"):
        assert os.path.realpath(step[key]).startswith(basetemp), f"{key}={step[key]}"
    assert not os.path.realpath(step["kiro_agents_dir"]).startswith(str(REAL_HOME) + "/.kiro")
