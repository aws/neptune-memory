# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""App lifecycle hooks — run inside the gateway process, and once outside it.

``on_startup`` is the app's whole install story: it wires the two script hooks
and the MCP shim into KiroCrew's own config, seeds app config from the
gateway's config where the values overlap, and marks health. ``unwire`` undoes
exactly that, and is reachable two ways because one of them may never fire:
``on_shutdown`` (disable and trust revocation) and ``python3
backend/hooks.py unwire`` (``setup.onUninstall``, and any operator holding a
shell). ``POST .../uninstall`` and both CLI install paths never call
``on_shutdown`` at all.

Both hooks are best-effort by contract: ``on_startup`` returning False rolls the
enable back, so anything non-essential (a graph probe, a rebuild) degrades to
a health warning instead of blocking the app. Raising is worse still — a hook
module that raises marks the app DEGRADED and registers no routes.

Stdlib plus ``nmcore`` only, deliberately: the uninstall entry point runs under
``/bin/bash`` with a minimal env, where neither ``aiohttp`` nor ``kiro_crew``
is importable.

@module backend.hooks
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

# Fresh nmcore per app load (see backend/_nm.py): a plain ``import nmcore``
# would rebind the previous generation after a reload without restart.
if __package__:
    from ._nm import extensions, nmcore, wiring  # noqa: E402
    from . import backfill_notify  # noqa: E402
else:  # run as a script: ``python3 backend/hooks.py unwire``
    from _nm import extensions, nmcore, wiring  # type: ignore[no-redef]  # noqa: E402
    import backfill_notify  # type: ignore[no-redef]  # noqa: E402

APP_ROOT = Path(__file__).resolve().parent.parent

#: Written by the disable hook, read by the wiring routes. Lives in the data dir
#: because ``data/`` survives a disable, which is the point: the window this
#: closes outlives the request that opened it.
_STOP_FILE = "bootstrap-stop.json"

#: Config stems a server this app wires may be written into. A NAMED set, never
#: left open: every spec this app writes joins ``wiring``'s recorded inventory,
#: and the per-turn ``repair_agent_mcp`` re-asserts that inventory across every
#: config in ``~/.kiro/agents`` — so an unpinned spec would quietly fan a
#: user-supplied server out to all ~105 of them.
#:
#: The set is every agent ``bin/setup`` renders, and deliberately NOT
#: ``kirocrew``: KiroCrew renders that config itself — from its own crew
#: registry and managed-server table — on every rebuild, and an entry this app
#: wrote there directly would fight that render pass for pass. A custom server
#: still reaches the kirocrew agent the supported way, through the crew
#: registry (``wiring.install_mcp_servers``), which KiroCrew merges into its
#: render.
#:
#: It lives here rather than in ``backend/routes.py`` because ``unwire`` has to
#: know the same set to take a spec back out, and two spellings of "pinned" is
#: how one of them ends up unpinned.
CUSTOM_SERVER_AGENTS = tuple(wiring.NM_AGENTS)


def _degrade(health, msg: str) -> None:
    """Report a problem instead of raising one. Health reporting is advisory."""
    if health is None:
        return
    try:
        health.mark_degraded(msg)
    except Exception:  # noqa: BLE001
        pass


def _seed_config_from_gateway(ctx) -> dict:
    """Fill unset app config from the gateway's own config and environment.

    A first-run user should not have to retype a graph id or profile that is
    already known to the machine. Only *unset* fields are filled, so an
    explicit choice in the app's own config always wins.
    """
    cfg = nmcore.load_config()
    changed = False

    # ctx.config carries the app's persisted config as KiroCrew sees it.
    for key in nmcore.DEFAULT_CONFIG:
        val = (getattr(ctx, "config", None) or {}).get(key)
        cur = cfg.get(key)
        # bool is excluded from the integer-zero "unset" test: False == 0 in
        # Python, so without it a user's deliberate capture_enabled=False gets
        # flipped back on by the gateway's True at every startup.
        is_unset = cur in (None, "") or (cur == 0 and not isinstance(cur, bool))
        # An undecided legacy us-west-2 (schema 1) is not a choice either, so
        # a region from the gateway may replace it. It stays undecided on a
        # schema-1 file (legacy_region_pending), so migrate_legacy_region()
        # still checks it before it takes effect.
        if (key == "aws_region" and nmcore.legacy_region_pending(cfg)
                and cur == nmcore._LEGACY_REGION_DEFAULT):
            is_unset = True
        # The gateway may still hold the us-west-2 the manifest shipped as
        # aws_region's default before config_schema 2. That value was never a
        # choice; seeding it would move a us-east-1 graph's client to
        # us-west-2. migrate_legacy_region() settles it instead.
        if key == "aws_region" and val == nmcore._LEGACY_REGION_DEFAULT:
            continue
        if val not in (None, "") and is_unset:
            cfg[key] = val
            changed = True

    # Ambient env is the next-best source — a developer who already exports
    # these for the CLI gets a working app with no configuration at all.
    # The region is NOT seeded from AWS_REGION: graph.py never read
    # it, so an AWS_REGION exported for other work used to change nothing.
    # Seeded, it would now move the graph client (via NEPTUNE_GRAPH_REGION)
    # away from a graph that worked. The region comes from Settings, the
    # gateway config above, or migrate_legacy_region().
    for key, env_name in (
        ("graph_id", "NEPTUNE_GRAPH_ID"),
        ("aws_profile", "AWS_PROFILE"),
    ):
        if not cfg.get(key):
            env_val = os.environ.get(env_name, "").strip()
            if env_val:
                cfg[key] = env_val
                changed = True

    # Last resort for the profile, and the most reliable one on a machine that
    # has run the edition's installer: the profile its credential setup serves
    # is by construction the one with graph access (host_tooling
    # discover_profile; the public tree has none).
    if not cfg.get("aws_profile"):
        found = nmcore.discover_profile()
        if found:
            cfg["aws_profile"] = found
            changed = True
            nmcore.log(f"seed: adopted discovered profile {found!r}")

    if changed:
        nmcore.save_config(cfg)
    return cfg


def _arm_supervisor(cfg: dict) -> None:
    """Ensure the configured graph's supervisor runs (idempotent); log the result."""
    try:
        nmcore.log(f"on_startup: supervisor "
                   f"{nmcore.start_supervisor(str(cfg['graph_id']), '', cfg)}")
    except Exception as exc:  # noqa: BLE001 — never block an enable on this
        nmcore.log(f"on_startup: supervisor launch failed "
                   f"({type(exc).__name__}: {exc})")


#: Held while a region settler runs: a disable and re-enable inside the probe
#: window must not start a second one.
_SETTLER_LOCK = threading.Lock()


def _settle_region_then_arm() -> None:
    """Settle an undecided legacy region, then arm the supervisor with it.

    Runs on the region-settler thread (``_start_region_settler``). Never
    raises: a failure is logged, and the supervisor is armed with whatever
    the config holds, which is how startup behaved before the migration.

    The routes are live while the probe runs, so a Settings save in that
    window can start the supervisor with the region still undecided, and a
    supervisor left from before the gateway restart carries it too. An
    ``ensure-running`` launch would no-op against either, so when THIS
    migration wrote the region and the supervisor's environment changed, the
    running one is restarted, as ``put_config`` does for a changed
    environment.

    Only that case: a graph switched during the probe, or a region typed in
    Settings, is handled by ``put_config``'s own restart, and restarting
    again would stop a correct supervisor and wait up to
    ``SUPERVISOR_LEASE_S`` for its workers.
    """
    try:
        before = nmcore.load_config()
        before_gid = str(before.get("graph_id") or "")
        prev_env = nmcore._supervisor_env(before_gid, "", before) if before_gid else None
        note = ""
        try:
            note = nmcore.migrate_legacy_region()
            if note:
                nmcore.log(f"on_startup: {note}")
        except Exception as exc:  # noqa: BLE001 — a thread must not die silently
            nmcore.log(f"on_startup: region migration failed ({type(exc).__name__}: {exc})")
        if _switching_off():
            return  # a disable landed meanwhile: launch nothing it would not reap
        cfg = nmcore.load_config()
        gid = str(cfg.get("graph_id") or "")
        if not gid:
            return
        if (prev_env is not None and gid == before_gid
                and note.startswith(nmcore.REGION_SET_NOTE)
                and nmcore._supervisor_env(gid, "", cfg) != prev_env):
            # Inline on this thread (spawn runs the relaunch here): the stop
            # waits for the old workers, up to nmcore.SUPERVISOR_LEASE_S, and
            # a switch-off during that wait calls the new start off.
            res = nmcore.restart_supervisor_if_older(cfg, force=True, spawn=lambda fn: fn(),
                                                     abort=_switching_off)
            nmcore.log(f"on_startup: supervisor restarted for the settled region: {res}")
        else:
            _arm_supervisor(cfg)
    except Exception as exc:  # noqa: BLE001 — a thread must not die silently
        nmcore.log(f"on_startup: region settler failed ({type(exc).__name__}: {exc})")


def _run_region_settler() -> None:
    """The settler thread's body: ``_settle_region_then_arm``, then the lock."""
    try:
        _settle_region_then_arm()
    finally:
        _SETTLER_LOCK.release()


def _start_region_settler() -> threading.Thread | None:
    """Run ``_settle_region_then_arm`` off the gateway's event loop:
    its AWS probes can take up to ``nmcore._REGION_PROBE_BUDGET_S``.

    @returns the thread, or None when a settler is already running: it
        re-reads the config and arms the supervisor itself when it finishes.
    """
    if not _SETTLER_LOCK.acquire(blocking=False):
        nmcore.log("on_startup: region settler already running")
        return None
    try:
        t = threading.Thread(target=_run_region_settler, name="nm-region-settler",
                             daemon=True)
        t.start()
    except BaseException:
        _SETTLER_LOCK.release()
        raise
    return t


def stop_requested() -> dict:
    """The pending stop signal, or ``{}``.

    @returns ``{"reason", "at"}`` once a disable has been signalled
    """
    return nmcore.read_json(nmcore.data_dir() / _STOP_FILE, {})


def signal_stop(reason: str) -> bool:
    """Record that in-flight bootstrap work must stop now."""
    return nmcore.write_json(
        nmcore.data_dir() / _STOP_FILE,
        {"reason": reason[:200], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
    )


def clear_stop() -> bool:
    """Drop a pending stop signal. A fresh enable is not a stop."""
    try:
        (nmcore.data_dir() / _STOP_FILE).unlink()
        return True
    except OSError:
        return False


async def _on_app_disabled(app: str) -> None:
    """In-request stop signal: the operator clicked disable.

    Fired by ``notify_app_disabled`` BEFORE ``disable_app`` writes the enabled
    flag and before this backend is stopped, so it must not wait on either to
    decide it has been switched off. That gap is a whole turn's worth of
    authority after the operator said stop: the signal is what makes every
    wiring route refuse from the moment it lands.

    Nothing is checkpointed here, and there is nothing to checkpoint: a
    project's progress lives in the graph, where a half-finished sync is
    already resumable — each stream's ``memory:SourceRegistration`` node
    carries its watermark — rather than a local flag.

    Never raises: the teardown completes whether or not the app could stand its
    own work down.
    """
    signal_stop(f"app {app} disabled")
    nmcore.log(f"disable-hook: stop signalled for {app}")


def _register_disable_hook() -> bool:
    """Ask to be told, inside the disable request, that the app is going off.

    The registry is process memory, so this re-registers on every startup rather
    than once at import.
    """
    try:
        from kiro_crew.apps.teardown import register_app_disable_hook  # noqa: PLC0415

        register_app_disable_hook(nmcore.APP_NAME, _on_app_disabled)
        return True
    except Exception:  # noqa: BLE001 — absent on the internal edition
        return False


def _kick_checkout_job(cfg: dict) -> str:
    """Finish the install on enable when it is absent OR incomplete.

    ``nmcore.install_gap`` says which: no checkout → the credential-free
    ``checkout`` job; a checkout missing its venv or launchers (a job that
    failed after cloning) → ``update``. Returns "" when nothing is missing,
    else a note for the log: "<mode> started: <reason>", or the
    refusal/exception text. Never raises, never runs over a running job.
    """
    mode, reason = nmcore.install_gap(cfg)
    if not mode:
        return ""
    try:
        from nmcore import admin

        if admin.running():
            return f"{mode} not started: a job is already running"
        res = admin.start(mode, cfg)
        return f"{mode} started: {reason}" if res.get("ok") else str(res.get("error", "refused"))
    except Exception as exc:  # noqa: BLE001 — never block an enable on this
        return f"{type(exc).__name__}: {exc}"


def on_startup(ctx) -> bool:
    """Wire hooks + MCP, seed config, report health.

    @param ctx KiroCrew ``AppContext`` (name, data_dir, config, logger, health)
    @returns True — enablement is never blocked by a degraded dependency,
        because the failure modes here (missing CLI, unconfigured graph) are
        exactly what the app's own status page exists to report.
    """
    log = getattr(ctx, "logger", None)
    data_dir = Path(getattr(ctx, "data_dir", None) or nmcore.data_dir())
    os.environ.setdefault("NM_KIROCREW_DATA_DIR", str(data_dir))
    # The kiro-cli hooks stand down only in a kiro-cli whose parent is THIS
    # process (neptune_memory.host_capture); every child inherits the pid, so
    # a kiro-cli started from an agent's shell can tell it is not that one.
    os.environ["NM_KIROCREW_GATEWAY_PID"] = str(os.getpid())
    # Same degrade-never-abort contract as the wiring steps below
    # An unwritable data dir or a config-seed fault must reach
    # the health report, not take down the app and the status page with it.
    setup_note = ""
    cfg = {}
    region_pending = False
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        cfg = _seed_config_from_gateway(ctx)
        # An undecided schema-1 region is settled by migrate_legacy_region(),
        # which can spend up to 20 s on AWS probes. on_startup is a sync hook
        # on the gateway's event loop, so that runs on a background thread
        # (_settle_region_then_arm), which also arms the supervisor once the
        # region is known. Until then the region behaves as before: unset.
        region_pending = nmcore.legacy_region_pending(cfg)
    except Exception as exc:  # noqa: BLE001 — deliberate: degrade, never abort
        setup_note = f"startup setup failed: {type(exc).__name__}: {exc}"
        if log:
            log.warning("neptune-memory: %s", setup_note)
        cfg = cfg or {}

    hook_script = APP_ROOT / "bin" / "nm-kirocrew-hook"
    shim = APP_ROOT / "bin" / "nm-kirocrew-mcp-shim"

    # The wiring steps degrade, never abort: a raise from any of them takes
    # down the whole app AND the status page that exists to report exactly
    # these failures — the opposite of the "degrade to a health warning"
    # contract this module's docstring states. wiring_note
    # carries the failure into the health report below.
    wiring_note = ""
    installed, mcp_ok, rebuild = [], False, "skipped"
    steering_ok, agents = False, {"added": [], "total": 0}
    core = {"added": []}
    try:
        installed = wiring.install_hooks(hook_script, data_dir)
        # nm_agents_only keeps the shim out of crew mcp.json: that file reaches
        # only kirocrew.json, which is not a NeptuneMemory* agent.
        mcp_ok = wiring.sync_crew_mcp(shim, data_dir)

        rebuild = wiring.rebuild_agent_config() if mcp_ok else "skipped"

    # Steering has no per-app merge point in KiroCrew, so the app appends its
    # entry to the rendered agent config. Skills need nothing here:
    # NeptuneMemory's own ``bin/setup --global-agents`` installs them to
    # ``~/.kiro/skills``, which KiroCrew already reads. Best-effort — steering is
    # not required for capture or injection, so a failure costs discovery, not
    # the turn.
        checkout = nmcore._checkout_root(cfg)
        steering_ok = wiring.install_steering(Path(checkout)) if checkout else False

    # The MCP server has to go into EVERY agent config, not just the one KiroCrew
    # renders. mcp.json reaches only ``kirocrew.json``, and the App Kit's own
    # registration into ~/.kiro/settings/mcp.json reaches nobody, because every
    # agent config sets ``includeMcpJson: false``. Without this a third-party
    # agent under KiroCrew has no memory tools at all.
    # Pin the interpreter BEFORE writing any entry: the per-turn repair runs in a
    # subprocess whose sys.executable is a different (possibly too old) python,
    # and an unpinned value makes the two rewrite every config in turn.
        wiring.record_interpreter()
        agents = wiring.install_agent_mcp(shim, data_dir)

    # Give the NeptuneMemory agents KiroCrew's control plane and cron server.
    # `ask_question` and `wait` live on `kirocrew-core`; `cron_add` and its
    # siblings live on `kirocrew-cron`, and an ATTENDED session CREATES a
    # project's jobs with them — one project's sources cannot ride another
    # project's schedule, so a job per project is the unit. Absent kirocrew,
    # both no-op.
        core_specs = [s for s in (wiring.core_server_spec(), wiring.cron_server_spec()) if s]
        core = wiring.install_agent_mcp_servers(core_specs) if core_specs else {"added": []}
    except Exception as exc:  # noqa: BLE001 — degrade, never take down the app
        wiring_note = f"{type(exc).__name__}: {exc}"
        nmcore.log(f"on_startup: wiring failed ({wiring_note})")

    # Re-apply the user's server selection. A disable — and the update endpoint,
    # which is a disable plus an enable — unwires every agent config by design,
    # and the selection file is what survives to say what was chosen. Imported
    # lazily: ``routes`` imports this module at its top, so a module-level
    # import back would be circular — and the unwire CLI path runs where
    # ``aiohttp`` (which routes imports) does not exist at all.
    selection = {"wired": [], "configs": 0}
    try:
        from backend import routes as _routes  # noqa: PLC0415

        selection = _routes.apply_selection()
    except Exception as exc:  # noqa: BLE001 — never block an enable on this
        nmcore.log(f"on_startup: selection not re-applied ({type(exc).__name__}: {exc})")

    # Edition extensions (edition hooks v4, E6): the Command Bar commands and
    # skills an edition adds through app_extensions(). KiroCrew reads commands
    # only from the installed manifest, so they are merged into that copy, and
    # the skills are linked the way its registration links a declared one.
    # The public edition adds none and loads no plugin code; an internal tree
    # whose companion does not load adds none either (fail closed) and says so
    # in the health report.
    ext_note, ext_cmds, ext_skills = "", {}, {"linked": [], "skipped": []}
    try:
        ext = extensions.load(cfg)
        ext_note = ext["error"]
        ext_cmds = extensions.sync_commands(
            ext["commands"], APP_ROOT, data_dir,
            base_ids=extensions.base_command_ids(APP_ROOT, cfg))
        if ext_cmds.get("error"):
            ext_note = ext_note or f"commands not merged: {ext_cmds['error']}"
        if ext["skills"]:
            dirs = tuple(dict.fromkeys(tuple(wiring.SKILL_DIRS) + tuple(ext["skills"])))
            ext_skills = wiring.install_skills(nmcore.skill_source_root(cfg, APP_ROOT),
                                               skill_dirs=dirs)
    except Exception as exc:  # noqa: BLE001 — never block an enable on this
        ext_note = f"{type(exc).__name__}: {exc}"

    # Bootstrap lifecycle. Seeds nothing and probes nothing — a hook module that
    # raises marks the app DEGRADED and registers no routes, so the two cheapest
    # possible additions are wrapped anyway and reported through health.
    stop_note = ""
    try:
        disable_hook = _register_disable_hook()
        # A previous disable's stop signal must not survive into a fresh enable,
        # or every server-selection route stays refused for good.
        clear_stop()
    except Exception as exc:  # noqa: BLE001 — never block an enable on this
        disable_hook = False
        stop_note = f"{type(exc).__name__}: {exc}"

    report = nmcore.doctor(cfg)
    missing = nmcore.doctor_failures(report)

    # Re-arm the worker supervisor for the configured graph. The app owns the
    # lifecycle (a gateway restart must not leave the async plane down), and
    # ensure-running is idempotent, so a live supervisor makes this a no-op.
    # A fresh install without a graph stays allowed — it arms later, when
    # ``put_config`` writes one.
    if cfg.get("graph_id") and region_pending:
        # The supervisor's environment carries the region, so it is armed
        # after the region is settled, not before. Without a graph there is
        # nothing to probe and nothing to arm.
        _start_region_settler()
    elif cfg.get("graph_id"):
        _arm_supervisor(cfg)

    # A store install lands only the app; the NeptuneMemory checkout the hooks
    # and launchers run is a separate tree. Land it on first enable so a new
    # user is not left with a two-click gap (install → open app → Fresh
    # install). ``checkout`` needs no credentials and defers bin/setup until a
    # graph is configured; a host that already has a checkout is a no-op.
    install_note = _kick_checkout_job(cfg)

    # Backfill v2 owner notices: a tick on this loop pushes the
    # outbox to the bell on ``neptune-memory.backfill``. No job, no HTTP; a
    # gateway that hands over no ``http_app`` starts it from the status route.
    notify_tick = backfill_notify.ensure(
        backfill_notify.state_of(getattr(ctx, "http_app", None)), data_dir,
        stopped=lambda: bool(stop_requested()), log=nmcore.log)
    if install_note:
        nmcore.log(f"on_startup: install incomplete — {install_note}")

    nmcore.log(
        f"on_startup: hooks={len(installed)} mcp={mcp_ok} rebuild={rebuild} "
        f"steering={steering_ok} agent_mcp={len(agents['added'])}/{agents['total']} "
        f"core_mcp={len(core['added'])} "
        f"selection={len(selection.get('wired') or [])} wired/"
        f"{selection.get('configs', 0)} configs "
        f"disable_hook={disable_hook} notify_tick={notify_tick} "
        f"unmet={','.join(missing) or 'none'} "
        f"edition_commands={len(ext_cmds.get('added') or [])} "
        f"edition_skills={len(ext_skills.get('linked') or [])}"
    )
    if log:
        log.info(
            "neptune-memory: %d hooks, mcp=%s, agent config %s",
            len(installed),
            mcp_ok,
            rebuild,
        )

    health = getattr(ctx, "health", None)
    if setup_note:
        _degrade(health, f"data-dir/config setup degraded — {setup_note}")
    if wiring_note:
        _degrade(health, f"wiring failed — capture/injection may be absent: "
                         f"{wiring_note}")
    elif not installed:
        _degrade(health, getattr(wiring, "LAST_HOOK_ISSUE", "") or
                 "script hooks not registered in the live store — "
                 "any previous generation of our hooks is kept; a first "
                 "install has none. See nm-kirocrew.log, then Re-wire")
    elif getattr(wiring, "LAST_HOOK_ISSUE", ""):
        # Installed, but an old-generation hook survived: its events fire
        # twice until the next Re-wire.
        _degrade(health, f"script hooks: {wiring.LAST_HOOK_ISSUE}")
    if ext_note:
        nmcore.log(f"on_startup: edition extensions not added ({ext_note})")
        _degrade(health, f"edition extensions not added — {ext_note}")
    if stop_note:
        nmcore.log(f"on_startup: bootstrap lifecycle degraded ({stop_note})")
        _degrade(health, f"bootstrap lifecycle not armed — {stop_note}")
    if missing:
        _degrade(
            health, "NeptuneMemory is wired but not usable yet — unmet: " + ", ".join(missing)
        )
    return True


#: Planes ``unwire`` acts on, through ``wiring``. GRAPH and S3 are absent on
#: purpose: there are zero AWS calls in the entire teardown chain today, and an
#: uninstall is not the place to introduce the first one.
_ACTED_PLANES = ("disk", "kirocrew")
#: Planes whose recorded effects are reported and then left alone — the graph and
#: S3 by design, the host because a systemd unit and a crontab line belong to the
#: operator and to ``nmcore.admin`` respectively.
_REPORTED_PLANES = ("graph", "s3", "host")


def _inventory() -> dict:
    """Every project's recorded effects, merged by plane. ``{}`` when unavailable.

    Teardown reads what was written rather than re-deriving it: nothing in
    KiroCrew records ownership of a ``ScriptHook``, a per-agent ``mcpServers``
    entry or a ``resources[]`` glob, so the app's own inventory is the only list
    that is not a guess.
    """
    try:
        from nmcore import ledger  # noqa: PLC0415 — deferred: only this hook needs it
    except ImportError:
        return {}
    merged: dict = {}
    try:
        for key in ledger.project_keys():
            for plane, rows in (ledger.inventory(key).get("planes") or {}).items():
                merged.setdefault(plane, []).extend(rows)
    except Exception as exc:  # noqa: BLE001 — a broken ledger must not block teardown
        nmcore.log(f"unwire: inventory unreadable ({type(exc).__name__}: {exc})")
        return {}
    return merged


def unwire(*, purge_graph: bool = False) -> dict:
    """Remove everything this app wrote outside its own directory.

    The one shared teardown path, called from ``on_shutdown`` and from the
    ``unwire`` CLI subcommand that ``setup.onUninstall`` runs, because four
    platform teardown paths disagree about which of them fires and neither entry
    point may be the only one that works. Idempotent: a second call removes
    nothing and returns the same shape with zeros.

    The removal ORDER, hooks first, belongs to ``wiring.unwire_all`` — a second
    hand-maintained sequence here would drift, and the half that drifts is the
    one nobody watches run. This function adds what wiring cannot know: the
    install inventory, which planes were deliberately left alone, and the fact
    that no AWS call was made.

    ``purge_graph`` does not change that last point. It only adds the recorded
    graph and S3 effects to the result as a plan for a human or an agent to
    execute deliberately, mirroring how the platform demands ``purge_data:
    true`` for anything destructive. There is no ``keep_graph`` flag, because
    not opting in already means keep.

    @param purge_graph include the graph/S3 cleanup plan in the result
    @returns a receipt of what was removed, left, and offered
    """
    try:
        res = dict(wiring.unwire_all())
        res["ok"] = True
    except Exception as exc:  # noqa: BLE001 — the CLI must report, not traceback
        nmcore.log(f"unwire: failed ({type(exc).__name__}: {exc})")
        res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    # The skill links on_startup made for an edition's skills (E6): KiroCrew
    # removed a manifest-declared skill's links itself, and these are no
    # longer declared there. on_startup links them again.
    try:
        res["skills_removed"] = extensions.unlink_skills()
    except Exception as exc:  # noqa: BLE001 — teardown continues
        nmcore.log(f"unwire: skill links not removed ({type(exc).__name__}: {exc})")
        res["skills_removed"] = []

    inv = _inventory()
    res["inventory"] = {plane: len(inv.get(plane) or []) for plane in _ACTED_PLANES}
    res["left"] = {plane: len(inv.get(plane) or []) for plane in _REPORTED_PLANES}
    res["aws_calls"] = 0
    if purge_graph:
        res["graph_cleanup"] = _graph_cleanup_plan(inv)
    nmcore.log(f"unwire: left={res['left']} purge_graph={purge_graph} ok={res['ok']}")
    return res


def _graph_cleanup_plan(inv: dict) -> dict:
    """What a deliberate graph/S3 cleanup would have to delete.

    A plan, never an execution. Uninstall does nothing to graph state — by
    design and by fact — and the scope, the registry nodes and the S3 prefixes
    are the project's knowledge, not this app's wiring.
    """
    effects = []
    for plane in ("graph", "s3"):
        for eff in inv.get(plane) or []:
            if isinstance(eff, dict):
                row = {k: eff.get(k) for k in ("kind", "id", "detail")}
                effects.append({"plane": plane, **row})
    return {
        "offered": True,
        "executed": False,
        "effects": effects,
        "why": (
            "Graph and S3 state outlives this app on purpose. Deleting it is a "
            "separate, explicitly confirmed action against the graph, not part "
            "of uninstall."
        ),
    }


#: How long a switch-off waits to see the supervisor exit. Synchronous hooks
#: run on the gateway's event loop, so this stays short: the SIGTERM is what
#: stops it, and the supervisor exits once its current tick is done.
_DISABLE_STOP_WAIT_S = 1.0


def _app_still_enabled() -> bool | None:
    """KiroCrew's own record of whether this app is enabled; None when unknown.

    Read in-process from ``kiro_crew``, which exists only inside the gateway.
    """
    try:
        from kiro_crew.apps.manager import is_app_enabled  # noqa: PLC0415

        return bool(is_app_enabled(nmcore.APP_NAME))
    except Exception:  # noqa: BLE001 — absent outside the gateway, or unreadable
        return None


def _switching_off() -> str:
    """Why this shutdown is a switch-off, or "" when the app keeps running.

    The gateway runs ``on_shutdown`` for five reasons, and three of them switch
    the app off. A disable or a trust revocation fires the in-request disable
    hook first, which leaves the stop signal. A disable from another process (the
    ``kirocrew app disable`` CLI) reaches this hook through the reconciler, and
    KiroCrew's metadata already says the app is off. A gateway restart and an
    update's reload do neither, and the app is back on the next ``on_startup``.
    """
    if stop_requested():
        return "disable signalled"
    if _app_still_enabled() is False:
        return "the app is no longer enabled"
    return ""


def _stop_app_supervisor(reason: str) -> dict:
    """Stop the configured graph's worker supervisor. Never raises.

    Workers already running keep their own sessions and finish their task;
    queued tasks wait in the dispatch queue for the next enable, whose
    ``on_startup`` starts the supervisor again.
    """
    try:
        gid = str(nmcore.load_config().get("graph_id") or "")
    except Exception as exc:  # noqa: BLE001 — a teardown must not raise
        return {"ok": False, "stopped": False,
                "detail": f"config unreadable ({type(exc).__name__}: {exc})"}
    if not gid:
        return {"ok": True, "stopped": False, "detail": "no graph_id — nothing to stop"}
    try:
        res = nmcore.stop_supervisor(gid, timeout_s=_DISABLE_STOP_WAIT_S)
    except Exception as exc:  # noqa: BLE001 — stop_supervisor never raises; belt and braces
        res = {"ok": False, "stopped": False, "detail": f"{type(exc).__name__}: {exc}"}
    nmcore.log(f"on_shutdown: {reason}; supervisor for {gid}: {res.get('detail', '')}")
    return res


def on_shutdown(ctx) -> bool:
    """Unwire, on the one teardown path that runs in-process, and stop the
    worker supervisor when the app is being switched off.

    Reached by ``POST .../disable``, by trust revocation, by a disable from
    another process (through the reconciler), and also by a gateway restart and
    an update's reload, which run it for every enabled app. Only the first three
    stop the supervisor (see ``_switching_off``): a restart must not leave the
    async plane down. Uninstall and both CLI paths never get here, which is why
    ``unwire`` is also a subcommand; it stops every host sidecar.
    """
    backfill_notify.stop()
    res = unwire()
    reason = _switching_off()
    supervisor = _stop_app_supervisor(reason) if reason else {}
    log = getattr(ctx, "logger", None)
    if log:
        log.info(
            "neptune-memory: unwired %s hooks, mcp=%s, supervisor=%s",
            res.get("hooks_removed", 0),
            res.get("mcp_removed", False),
            supervisor.get("detail", "kept (not a switch-off)"),
        )
    return True


def _resolve_data_dir() -> Path:
    """Point ``nmcore`` at the instance that installed us, for the CLI path.

    ``run_lifecycle_script`` builds the child env from an allowlist with no
    ``KIROCREW_HOME`` and no ``NM_KIROCREW_DATA_DIR`` in it, so an uninstall on a
    gateway with a non-default home would otherwise unwire the DEFAULT
    instance's config. An installed app root is ``<crew home>/apps/<name>``,
    which names the right one exactly. A dev install mounted outside that root
    falls back to ``nmcore.data_dir()``, which is correct whenever
    ``KIROCREW_HOME`` is either default or exported.
    """
    env = os.environ.get("NM_KIROCREW_DATA_DIR", "").strip()
    if env:
        return Path(env)
    if APP_ROOT.parent.name == "apps":
        return APP_ROOT / "data"
    return nmcore.data_dir()


def _main(argv: list[str]) -> int:
    """``python3 backend/hooks.py unwire [--purge-graph]`` — the second exit.

    Prints one JSON object. Runs with no gateway, no ``aiohttp`` and no
    ``kiro_crew``, because that is the environment ``setup.onUninstall`` gets.
    """
    args = [a for a in argv if a]
    if not args or args[0] != "unwire":
        print(json.dumps({"ok": False, "error": "usage: hooks.py unwire [--purge-graph]"}))
        return 2
    unknown = [a for a in args[1:] if a != "--purge-graph"]
    if unknown:
        print(json.dumps({"ok": False, "error": f"unknown option: {unknown[0]}"}))
        return 2
    os.environ["NM_KIROCREW_DATA_DIR"] = str(_resolve_data_dir())
    res = unwire(purge_graph="--purge-graph" in args[1:])
    # UNINSTALL only (this CLI is setup.onUninstall): the host sidecars
    # bin/setup started — supervisor, episode-index unit, launchers — go too.
    # on_shutdown stops only the supervisor, and only on a switch-off.
    res["host_sidecars"] = nmcore.teardown_host_sidecars()
    print(json.dumps(res, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover — exercised as a subprocess
    sys.exit(_main(sys.argv[1:]))
