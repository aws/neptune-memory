# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""In-gateway REST routes for the NeptuneMemory app.

Registered through ``backend.hooks.routes`` and served by KiroCrew's
``RouteRegistry`` under ``/apps/neptune-memory/api/...``. The dashboard page
is the only consumer.

Handler contract: ``async (web.Request, AppContext) -> web.Response``.

Every handler is read-or-write on local JSON state except ``/scopes`` and
``/doctor``, which shell out to a NeptuneMemory CLI. Those two are offloaded
to a thread — a blocking ``subprocess.run`` on the gateway's event loop would
stall every session, and KiroCrew's own tripwire test
(``test_no_blocking_call_on_loop``) exists because that mistake has been made
before. The ``/mcp/*`` handlers are offloaded for the same reason: they
probe MCP servers and delegate to ``nmcore.ledger``, whose cost is not this
module's to assume.

Project state — decisions, the source registry, the pinned procedure — lives in
the GRAPH, written by the memory server's typed tools (ScopeCreate,
ProcedureCreate, DecisionRecord, GraphQuery over ``memory:SourceRegistration``
nodes). This module
owns only what the graph cannot hold: which MCP servers this install wired, and
the ledger of what that wiring touched so teardown can undo it.

Two invariants carry ALL of this module's command-execution safety, so a change
to either is a security change, not a refactor:

1. **Every route here is gateway owner-scoped.** ``AppRoute`` registration puts
   each handler behind the gateway's owner token; nothing in this module
   re-checks identity because the registry already refused everyone else.
2. **Commands execute as argv lists, never shell strings.** ``probe_command``
   and ``admin.start`` pass ``[command, *args]`` to ``subprocess`` directly —
   no ``shell=True`` anywhere — so a value that survives validation still
   cannot grow into a second command.

@module backend.routes
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from aiohttp import web

try:  # In-gateway the app's modules form a synthetic package, so relative wins.
    from ._nm import extensions, nmcore, wiring  # noqa: E402  (fresh per load; see _nm.py)
    from . import hooks as lifecycle  # noqa: E402
    from . import backfill_notify  # noqa: E402
except ImportError:  # pragma: no cover — imported as ``backend.routes``
    from backend._nm import extensions, nmcore, wiring  # noqa: E402
    from backend import hooks as lifecycle  # noqa: E402
    from backend import backfill_notify  # noqa: E402

from nmcore import admin  # noqa: E402  (resolves against the fresh package)

# Local state stores. Guarded, and every use goes through ``_store`` below:
# ``route_registry`` marks the app DEGRADED and registers NOTHING when this
# module fails to import, so a missing state module must cost the routes that
# need it rather than all of them.
try:
    from nmcore import ledger as _ledger  # noqa: E402
except ImportError:  # pragma: no cover — defensive; see note above
    _ledger = None  # type: ignore[assignment]
try:
    from nmcore import mcp_catalog as _catalog  # noqa: E402
except ImportError:  # pragma: no cover — defensive; see note above
    _catalog = None  # type: ignore[assignment]

try:  # AppRoute lives in the gateway, which is always importable from here.
    from kiro_crew.apps.route_registry import AppRoute
except ImportError:  # pragma: no cover — only when loaded outside a gateway
    AppRoute = None  # type: ignore[assignment,misc]

# ============================================================================
# Validation
# ============================================================================

#: Scope ids are graph-generated and opaque; bound tightly so a scope id can
#: never carry a path separator or shell metacharacter into an env var that a
#: CLI subprocess will read.
_SCOPE_RE = re.compile(r"^scope/S-[A-Za-z0-9_-]{4,64}$")
_GRAPH_RE = re.compile(r"^g-[a-z0-9]{4,32}$")
#: How long put_config waits for the old supervisor to exit before relaunching
#: it on the SAME partition (account/role/... change). The default 3s is sized
#: for a graph change, where stop and start touch different partitions; here
#: an ensure-running started while the old process still holds the lock is a
#: no-op, so the wait has to cover a full shutdown (one tick + reap).
_RESTART_STOP_TIMEOUT_S = 15.0
_PROFILE_RE = re.compile(r"^[A-Za-z0-9._+=@:/-]{1,64}$")
_REGION_RE = nmcore.REGION_RE  # one pattern for every region reader
_ACCOUNT_RE = re.compile(r"^\d{12}$")
#: The backfill language model rules, copied from
#: ``neptune_memory.backfill.construer_bedrock`` (``_PROFILE``, ``_US_REGION``)
#: and ``construal.MAX_CONCURRENCY`` because this backend imports no
#: ``neptune_memory`` code; test_settings_construer pins them equal. A value
#: the backfill would refuse is refused here, so it is never stored.
_CONSTRUER_MODEL_RE = re.compile(r"^us\.[a-z0-9-]+\.[A-Za-z0-9._:-]+$")
_CONSTRUER_MODEL_MAX = 200
_CONSTRUER_REGION_RE = re.compile(r"^us-[a-z]+-\d$")
CONSTRUAL_CONCURRENCY_MAX = 4
_ROLE_RE = re.compile(r"^[A-Za-z0-9+=,.@_-]{1,64}$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
#: KiroCrew folder ids are opaque handles (hex today). Bounded rather than
#: free-form so a binding key can never carry a path or a query.
_FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: Tier 3: KiroCrew's own MCP settings page. KiroCrew stays the OWNER of every
#: server, ours included, so this is where a server is edited or removed — this
#: app registers one (``POST /mcp/servers/custom``) and records the effect,
#: and deliberately offers no edit and no delete of its own. Two owners of one
#: ``mcpServers`` map is the shape that produced the 17 poisoned agent configs.
#:
#: The inner "MCP Servers" sub-tab and the Add-custom modal are React state, not
#: URL-addressable, so this link lands on the Services sub-tab and the page
#: has to name those two remaining clicks in its own copy.
_SETTINGS_URL = "/capabilities?tab=mcp"

#: Keys refused anywhere in a body posted to the SELECTION route, at any depth.
#: Refused rather than ignored: a caller that can smuggle one in is a caller a
#: later reader will assume was honoured, and that route records NAMES only —
#: every command it wires is enumerated in ``mcp_catalog``.
_SPEC_KEYS = ("command", "args", "env", "url", "headers")

#: The subset refused on the CUSTOM route, where a command and its args are the
#: whole point. Each of these three carries a VALUE that would be copied verbatim
#: into ``~/.kiro/agents/kirocrew.json`` — measured at mode 0644 inside a 0755
#: directory, so readable by every local user — or, for a ``url``, could carry a
#: token in its query. ``env_keys`` is the accepted spelling and holds names only.
_SECRET_KEYS = ("env", "url", "headers")

#: An MCP server name as KiroCrew and kiro-cli spell it — ``wiring._SERVER_NAME_RE``
#: with the same allowance for the ``<app>:`` prefix KiroCrew gives an
#: app-declared server. A detected name becomes a dict key, a ``@ref`` and a
#: prune candidate, so it is validated before any of the three.
_MCP_NAME_RE = re.compile(r"^[a-z][a-z0-9:_-]{1,62}$")

#: The three shapes that turn an operator's answer into an instruction once it is
#: embedded in a generated cron prompt. Rejected in every single-line field.
_INLINE_DENY = ("`", "${", "$(", "\n", "\r")

#: Matches ``nmcore.ledger``'s own cap, asserted by the suite: a route that
#: accepts more than the store does turns a validation error into a 409 the
#: caller cannot act on.
_MAX_DETAIL = 512
#: The whole catalog is five servers; the cap is a bound, not a budget.
_MAX_SERVERS = 20


class _Reject(Exception):
    """A field failed validation; the message is the 400 body.

    Used only by the ``/bootstrap/*`` handlers, whose payloads nest lists of
    records — an early ``return _bad(...)`` cannot reach out of the loop that
    found the bad field.
    """


class _Unavailable(_Reject):
    """A state store this route needs has not landed: 503, not 400."""


def _json(payload: dict, status: int = 200) -> web.Response:
    return web.json_response(payload, status=status)


def _bad(msg: str) -> web.Response:
    return _json({"ok": False, "error": msg}, status=400)


async def _body(request: web.Request) -> dict:
    try:
        data = await request.json()
    except (json.JSONDecodeError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _store(mod, name: str):
    """Resolve one state-store function, or raise naming what is missing.

    Per-function rather than per-module so a half-landed store degrades one
    route instead of nine.
    """
    fn = getattr(mod, name, None) if mod is not None else None
    if not callable(fn):
        raise _Unavailable(f"state store is unavailable: {name}")
    return fn


def _unavailable(msg: str) -> web.Response:
    return _json({"ok": False, "error": msg}, status=503)


def _text(raw, field: str, cap: int, *, multiline: bool = False) -> str:
    """Validate one free-text field: required, capped, no injection shapes."""
    val = str(raw or "").strip()
    if not val:
        raise _Reject(f"{field} is required")
    if len(val) > cap:
        raise _Reject(f"{field} must be at most {cap} characters")
    deny = _INLINE_DENY[:3] if multiline else _INLINE_DENY
    for bad in deny:
        if bad in val:
            raise _Reject(f"{field} must not contain {bad!r}")
    if any(ch < " " and ch not in "\n\t" for ch in val):
        raise _Reject(f"{field} must not contain control characters")
    return val


def _safe_folder_name(raw) -> str:
    """The one folder_name gate, applied at EVERY route that records it.

    The stored name is rendered back to users (session-status tooltips via
    why["detail"]) and written to nm-kirocrew.log, where an unsanitized
    newline forges log lines. Rejection means "" — the id still binds; only
    the display name is dropped.
    """
    name = str(raw or "").strip()[:120]
    if not name:
        return ""
    try:
        return _text(name, "folder_name", 120)
    except _Reject:
        return ""


def _safe_session_key(raw) -> str:
    """The one session_key gate — stored, logged, and matched everywhere.

    Same reasoning as put_bindings' ident gate: the key reaches
    nm-kirocrew.log and the bindings file, so an embedded newline forges log
    lines and an unbounded key bloats the store. Rejection means "" — the
    caller's own "no session" handling then answers honestly.
    """
    key = str(raw or "").strip()
    if not key:
        return ""
    try:
        return _text(key, "session_key", 200)
    except _Reject:
        return ""


# ============================================================================
# Handlers
# ============================================================================


async def get_status(request: web.Request, ctx) -> web.Response:
    """Config + doctor + version freshness + binding summary — the page's load.

    The freshness probe costs a ``git ls-remote`` round-trip, so it is cached in
    ``nmcore`` for ten minutes; ``?fresh_version=1`` (the Refresh button) busts
    it. Threaded like the doctor — a network call must not sit on the loop.
    """
    cfg = nmcore.load_config()
    fresh = request.query.get("fresh_version") == "1"
    # Backfill v2 owner notices: start the outbox tick here too,
    # for a gateway whose on_startup handed over no http_app or ran off the
    # loop. Idempotent and never raises; adds no route and reads no input.
    backfill_notify.ensure(backfill_notify.state_of(request.app), nmcore.data_dir(),
                           stopped=lambda: bool(lifecycle.stop_requested()), log=nmcore.log)
    report = await asyncio.to_thread(nmcore.doctor, cfg)
    version = await asyncio.to_thread(nmcore.checkout_freshness, cfg, 8, fresh)
    # What the edition adds (E6): the page's guide names its commands. Empty
    # in the public edition; an internal tree whose companion does not load
    # shows the error instead.
    ext = await asyncio.to_thread(extensions.load, cfg)
    # A hint for the region field: the agent configs for this graph name
    # another region than the app uses ({} when they agree).
    mismatch = await asyncio.to_thread(nmcore.region_mismatch, cfg)
    b = nmcore.load_bindings()
    # The graph id is not a secret, but the profile can name an account; the
    # page needs both to render, and this endpoint is already owner-scoped by
    # KiroCrew's dashboard auth.
    return _json(
        {
            "ok": True,
            "config": nmcore.config_for_display(cfg),
            "doctor": report,
            "checkout_version": version,
            "region_mismatch": mismatch,
            "bindings": b,
            "app_root": str(Path(__file__).resolve().parent.parent),
            "extensions": extensions.summary(ext),
            "tooling": _tooling_view(),
        }
    )


#: ``host_tooling()["text"]`` keys the page renders (``ui_`` prefix only:
#: the rest are the pipeline's own strings).
_UI_TEXT_PREFIX = "ui_"


def _tooling_view() -> dict:
    """What the page needs from the edition's host tooling: data, never code.

    ``providers`` and ``default_provider`` fill the Federation provider
    select (absent on the public tree, so the page shows none);
    ``vends_credentials`` and ``creates_checkout`` pick the job descriptions;
    ``text`` carries the edition's ``ui_*`` strings. ``error`` is set, and
    everything else empty, when the app tree's companion did not load: the
    page then shows why every Maintenance job refuses.
    """
    try:
        tooling = nmcore.host_tooling()
    except Exception as exc:  # noqa: BLE001 — shown, never raised
        return {"providers": [], "default_provider": "", "vends_credentials": False,
                "creates_checkout": False, "text": {}, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "providers": [{k: str(p.get(k) or "") for k in ("value", "label", "help")}
                      for p in tooling.get("providers") or []],
        "default_provider": str(tooling.get("default_provider") or ""),
        "vends_credentials": "ensure_credentials" in tooling,
        "creates_checkout": "create_checkout" in tooling,
        "text": {k: str(v) for k, v in (tooling.get("text") or {}).items()
                 if str(k).startswith(_UI_TEXT_PREFIX)},
        "error": "",
    }


def _provider_values() -> list:
    """The provider values the edition offers; [] on the public tree or when
    the companion did not load (so nothing can be set then)."""
    try:
        return [str(p.get("value")) for p in nmcore.host_tooling().get("providers") or []]
    except Exception:  # noqa: BLE001 — fail closed: no provider is valid
        return []


def _kick_first_graph_update(prev_graph: str, new_graph: str, cfg: dict) -> str:
    """Finish a deferred install when the FIRST graph id arrives.

    Only on the empty→set edge, only when a checkout exists to set up, and
    never over a running job. Returns "update" when a job was started, else
    "" (or the refusal text). Never raises — a config save must not fail on it.
    """
    if not new_graph or prev_graph or not nmcore.checkout_root(cfg):
        return ""
    try:
        from nmcore import admin

        if admin.running():
            return ""
        res = admin.start("update", cfg)
        note = "update" if res.get("ok") else str(res.get("error", ""))
        nmcore.log(f"put_config: first graph id — update job {note}")
        return note
    except Exception as exc:  # noqa: BLE001 — never fail the save on this
        nmcore.log(f"put_config: update kick failed ({type(exc).__name__}: {exc})")
        return ""


def _supervisor_running(graph_id: str) -> bool:
    """True when a supervisor holds the graph's partition. Never raises:
    an unreadable state reads as running, so a save never double-launches."""
    try:
        return bool(nmcore.supervisor_status(graph_id).get("running"))
    except Exception:  # noqa: BLE001
        return True


#: How long the relaunch watcher waits for a slow-stopping supervisor to
#: release the partition before giving up (and logging that it did).
_RELAUNCH_WAIT_S = 120.0
_RELAUNCH_POLL_S = 2.0
#: Strong refs: the loop only holds weak references to tasks, so an
#: unreferenced watcher can be garbage-collected mid-wait.
_RELAUNCH_TASKS: set = set()


async def _launch_if_still_owned(graph_id: str, sup_env: dict | None,
                                 label: str) -> str:
    """The relaunch watcher's one launch step, shared by the poll loop and the
    deadline path so the two cannot drift apart again.

    Refuses when the app is stopping (a detached supervisor launched during
    teardown outlives the app) or when a later save changed the graph or the
    launch env (that save owns the supervisor now). Every disk read and the
    launch run off the gateway loop.
    """
    if lifecycle.stop_requested():
        return "app stopping"
    cfg = await asyncio.to_thread(nmcore.load_config)
    if str(cfg.get("graph_id") or "") != graph_id:
        return "superseded by a later save"
    if await asyncio.to_thread(nmcore._supervisor_env, graph_id, "", cfg) != sup_env:
        return "superseded by a later save"
    try:
        res = await asyncio.to_thread(nmcore.start_supervisor, graph_id, "", cfg)
        return f"{label}: {res}"
    except Exception as exc:  # noqa: BLE001 — a doctor finding, not a crash
        return f"{label} failed ({type(exc).__name__}: {exc})"


async def _relaunch_when_released(graph_id: str, sup_env: dict | None) -> str:
    """Relaunch ``graph_id``'s supervisor once the old one has exited.

    put_config's same-partition restart cannot launch while the old process
    still holds the lock (ensure-running would no-op), and nothing else
    re-arms it afterwards — so without this the graph is left with no
    supervisor until someone saves again. Re-reads the saved config before
    launching: a later save that changed the graph or the launch env owns
    the supervisor now, and launching this stale env would undo it.
    Returns a short verdict for the log and tests.
    """
    deadline = time.monotonic() + _RELAUNCH_WAIT_S
    while time.monotonic() < deadline:
        await asyncio.sleep(_RELAUNCH_POLL_S)
        if lifecycle.stop_requested():
            verdict = "app stopping"
            break
        if await asyncio.to_thread(_supervisor_running, graph_id):
            continue
        verdict = await _launch_if_still_owned(graph_id, sup_env, "relaunched")
        break
    else:
        # _supervisor_running fails closed to "running" (right for put_config's
        # double-launch guard, wrong here): a persistently unreadable lock would
        # otherwise end in "gave up" with no supervisor. ensure-running is
        # idempotent, so one final attempt is a no-op if the old one really is
        # still alive, and a relaunch if the probe was merely unreadable.
        verdict = await _launch_if_still_owned(
            graph_id, sup_env,
            f"still reads running after {_RELAUNCH_WAIT_S:.0f}s — final ensure-running")
    nmcore.log(f"put_config: deferred supervisor relaunch for {graph_id}: {verdict}")
    return verdict


def _schedule_relaunch(graph_id: str, sup_env: dict | None) -> None:
    task = asyncio.get_running_loop().create_task(
        _relaunch_when_released(graph_id, sup_env))
    _RELAUNCH_TASKS.add(task)
    task.add_done_callback(_RELAUNCH_TASKS.discard)

async def put_config(request: web.Request, ctx) -> web.Response:
    """Update app config. Validates every field before persisting."""
    # State mutation — and since the supervisor lifecycle landed, one that
    # spawns/reaps detached processes. A PUT landing in the disable window
    # (stop signalled, backend not yet down) must be refused like every
    # other mutating route.
    refusal = _refuse_when_stopped()
    if refusal is not None:
        return refusal
    body = await _body(request)
    # The whole read-modify-write runs under the state lock, as the startup
    # region migration's write does: otherwise either can save a stale copy
    # over the other's change. Nothing in here awaits.
    with nmcore.state_lock():
        cfg = nmcore.load_config()
        prev_graph = str(cfg.get("graph_id") or "")
        # The running supervisor's environment was built from THIS config at its
        # launch. Snapshot what it would be now, so a save that changes any input
        # to it (account, role, provider, profile, region, episode storage — not
        # only the graph) can restart the supervisor below instead of leaving it
        # on stale values. ensure-running alone cannot do that: it is a no-op
        # while a supervisor holds the partition.
        prev_sup_env = nmcore._supervisor_env(prev_graph, "", dict(cfg)) if prev_graph else None

        if "graph_id" in body:
            val = str(body["graph_id"] or "").strip()
            if val and not _GRAPH_RE.match(val):
                return _bad("graph_id must look like g-abc123xyz")
            cfg["graph_id"] = val
        if "aws_profile" in body:
            val = str(body["aws_profile"] or "").strip()
            if val and not _PROFILE_RE.match(val):
                return _bad("aws_profile contains unsupported characters")
            cfg["aws_profile"] = val
        if "aws_region" in body:
            val = str(body["aws_region"] or "").strip()
            if val and not _REGION_RE.match(val):
                return _bad("aws_region must look like us-west-2")
            if nmcore.legacy_region_pending(cfg) and not val:
                # The page shows an undecided legacy region as empty and sends
                # the whole form back on every save. An empty field is not a
                # choice: leave it for migrate_legacy_region(). Any typed value,
                # us-west-2 included, is one, and is the manual way out when
                # the probe cannot decide.
                pass
            else:
                # The backfill model's region is not pinned here, unlike in
                # the migration (nmcore._keep_construer_region): this is the
                # user's own change, and with construer_region empty the
                # model follows the graph's region by the documented rule
                # (construer_select.construer_region).
                cfg["aws_region"] = val
                # A typed value is a decision even when it equals the legacy
                # default; without this, save_config keeps a schema-1 file
                # holding us-west-2 pending.
                cfg["config_schema"] = nmcore.CONFIG_SCHEMA
        if "episode_storage" in body:
            val = str(body["episode_storage"] or "").strip()
            if val not in ("local", "graph", "both"):
                return _bad("episode_storage must be local, graph, or both")
            cfg["episode_storage"] = val
        # bootstrap_autonomy_consent rides here with the other booleans because it is
        # config, not project knowledge: it grants approval_mode=auto to THIS
        # install's crons, so it belongs to the machine rather than to the graph.
        prev_nm_only = bool(cfg.get("nm_agents_only"))
        for flag in ("capture_enabled", "capture_tool_actions", "inject_enabled",
                     "bootstrap_autonomy_consent", "nm_agents_only"):
            if flag in body:
                cfg[flag] = bool(body[flag])
        for num, lo, hi in (
            ("context_timeout_ms", 500, 10000),
            ("capture_timeout_ms", 1000, 30000),
            # Bounds mirror app.json's configSchema. A key the schema declares but
            # this route drops is worse than an undeclared one: the panel offers it
            # and the save silently succeeds without applying it.
            ("context_refresh_s", 5, 3600),
            ("context_stale_max_s", 60, 86400),
        ):
            if num in body:
                try:
                    iv = int(body[num])
                except (TypeError, ValueError):
                    return _bad(f"{num} must be an integer")
                if not lo <= iv <= hi:
                    return _bad(f"{num} must be between {lo} and {hi}")
                cfg[num] = iv

        # Maintenance fields. Validated with the same patterns nmcore.admin applies
        # before they reach a subprocess, so a rejection here reads as advice
        # rather than surfacing later as an opaque pipeline failure.
        if "account_id" in body:
            val = str(body["account_id"] or "").strip()
            if val and not _ACCOUNT_RE.match(val):
                return _bad("account_id must be 12 digits")
            cfg["account_id"] = val
        if "iam_role" in body:
            val = str(body["iam_role"] or "").strip()
            if val and not _ROLE_RE.match(val):
                return _bad("iam_role contains unsupported characters")
            cfg["iam_role"] = val
        if "aws_provider" in body:
            val = str(body["aws_provider"] or "").strip()
            values = _provider_values() if val else []
            if val and val not in values:
                return _bad(f"aws_provider must be one of: {', '.join(values)}" if values
                            else "aws_provider is not a setting of this edition; leave it blank")
            cfg["aws_provider"] = val
        if "install_path" in body:
            val = str(body["install_path"] or "").strip().rstrip("/")
            if val:
                if not _PATH_RE.match(val):
                    return _bad("install_path must be an absolute path")
                if ".." in Path(val).parts:
                    return _bad('install_path must not contain ".." segments')
            cfg["install_path"] = val

        # The backfill's language model (construer_select reads these from the
        # saved file on every run). A field the body does not carry is left as it
        # is; an empty one is cleared (None tells save_config to remove the key).
        if "construer_model_id" in body:
            val = str(body["construer_model_id"] or "").strip()
            if val and (len(val) > _CONSTRUER_MODEL_MAX or not _CONSTRUER_MODEL_RE.match(val)):
                return _bad("construer_model_id must be a US regional inference profile id "
                            f"(us.<vendor>.<model>), at most {_CONSTRUER_MODEL_MAX} characters")
            cfg["construer_model_id"] = val or None
        if "construer_account" in body:
            val = str(body["construer_account"] or "").strip()
            if val and not _ACCOUNT_RE.match(val):
                return _bad("construer_account must be the 12 digits of the account Bedrock "
                            "is approved in")
            cfg["construer_account"] = val or None
        if "construer_region" in body:
            val = str(body["construer_region"] or "").strip()
            if val and not _CONSTRUER_REGION_RE.match(val):
                return _bad("construer_region must be a US region such as us-west-2 "
                            "(the model id is a us. profile); leave it empty to use the graph's "
                            "aws_region when that is a US region, else us-west-2")
            cfg["construer_region"] = val or None
        if "construal_concurrency" in body:
            raw = body["construal_concurrency"]
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                cfg["construal_concurrency"] = None
            else:
                try:
                    # bool and float are refused before int: int(True) is 1 and
                    # int is 2, both silent rewrites of what was typed.
                    if isinstance(raw, (bool, float)):
                        raise ValueError
                    iv = int(str(raw).strip())
                except (TypeError, ValueError):
                    iv = 0
                if not 1 <= iv <= CONSTRUAL_CONCURRENCY_MAX:
                    return _bad("construal_concurrency must be a whole number from 1 to "
                                f"{CONSTRUAL_CONCURRENCY_MAX}; leave it empty for the default (1)")
                cfg["construal_concurrency"] = iv

        if not nmcore.save_config(cfg):
            return _json({"ok": False, "error": "could not persist config: config.json in the "
                          "app's data folder is unreadable or not writable; fix it, then save again"},
                         status=500)
        # The cleared fields are gone from the file; drop their None markers so the
        # response (the page's next draft) shows what was saved.
        for key in [k for k, v in cfg.items() if v is None]:
            cfg.pop(key)

    # The app owns the supervisor lifecycle: setting or changing the graph
    # binding (re)arms the async worker plane for THAT graph, with an explicit
    # environment built from this config — never the gateway's shell env.
    # Best-effort by contract: a fresh install without a graph stays allowed
    # (the supervisor simply arms later), and a launch failure is a doctor
    # finding, not a config-save failure.
    new_graph = str(cfg.get("graph_id") or "")
    new_sup_env = nmcore._supervisor_env(new_graph, "", cfg) if new_graph else None
    # Same graph, different launch environment (a new account or role in the
    # Maintenance card): the live supervisor and every worker it forks still
    # carry the old values, so it is restarted exactly like a graph change.
    env_changed = bool(prev_graph) and new_graph == prev_graph and new_sup_env != prev_sup_env
    # Owning the lifecycle includes ENDING it: a graph change (g-A → g-B) or a
    # clear must stop g-A's supervisor, or it keeps ticking against a graph the
    # app no longer serves — leaked forever, since nothing else would reap it.
    # Best-effort like the launch: a stop failure never fails the config save.
    restart_note = ""
    if prev_graph and (new_graph != prev_graph or env_changed):
        try:
            if env_changed:
                # Same partition: the new supervisor can only start once the
                # old one has released the lock, so wait for it to actually
                # exit rather than the 3s default. If it still has not, say so
                # instead of launching an ensure-running that would silently
                # no-op — the app is the only thing that re-arms it here.
                res = await asyncio.to_thread(nmcore.stop_supervisor, prev_graph, "",
                                              _RESTART_STOP_TIMEOUT_S)
                if not res.get("ok", True):
                    # A live supervisor that could not be signalled still
                    # holds the lock; a launch now would no-op.
                    restart_note = ("supervisor restart pending: the old supervisor "
                                    f"could not be stopped ({res.get('detail', '')}) — "
                                    "stop it, then save the settings again")
                elif res.get("stopped") and not res.get("exited"):
                    # Nothing else relaunches it once the old process exits,
                    # so the graph would sit with no supervisor until the
                    # next save. Hand the relaunch to a watcher instead.
                    _schedule_relaunch(new_graph, new_sup_env)
                    restart_note = ("supervisor restart pending: the old supervisor is "
                                    "still shutting down — it relaunches automatically "
                                    "once it exits")
            else:
                res = await asyncio.to_thread(nmcore.stop_supervisor, prev_graph)
            nmcore.log(f"put_config: supervisor stop for {prev_graph}: {res}")
        except Exception as exc:  # noqa: BLE001 — never fail the save on this
            nmcore.log(f"put_config: supervisor stop failed ({type(exc).__name__}: {exc})")
            if env_changed:
                # Unknown whether the lock was released: do not launch an
                # ensure-running that may silently no-op against it.
                #
                # The instruction is "stop it, then re-save", NOT "re-save to
                # retry": save_config has already persisted cfg above, so on a
                # re-save prev_sup_env is computed from the saved cfg and
                # equals new_sup_env, making env_changed False. The stop block
                # is then skipped entirely, and the old supervisor still holds
                # the partition lock, so the recovery launch no-ops too. Only a
                # manual stop flips _supervisor_running and lets the re-save
                # relaunch — which is why the sibling note above says the same
                # thing.
                restart_note = ("supervisor restart pending: stopping the old "
                                f"supervisor failed ({type(exc).__name__}) — "
                                "stop it, then save the settings again")
    # _supervisor_running reads the lock/pid from disk: run it off the loop
    # like every other supervisor call here, and only when the cheap clauses
    # have not already decided — an ordinary settings save reaches it.
    launch = bool(new_graph) and not restart_note and (
        new_graph != prev_graph or env_changed or "graph_id" in body)
    if new_graph and not restart_note and not launch:
        launch = not await asyncio.to_thread(_supervisor_running, new_graph)
    if restart_note:
        nmcore.log(f"put_config: {restart_note}")
    elif launch:
        # The last clause makes "save the settings again" a real recovery
        # after a "restart pending": the saved env already matches, so
        # env_changed is False, but the old supervisor has since exited and
        # nothing is serving the graph.
        try:
            res = await asyncio.to_thread(nmcore.start_supervisor, new_graph, "", cfg)
            nmcore.log(f"put_config: supervisor {res}")
        except Exception as exc:  # noqa: BLE001 — never fail the save on this
            nmcore.log(f"put_config: supervisor launch failed ({type(exc).__name__}: {exc})")

    # The enable-time checkout job deferred bin/setup because no graph existed.
    # The first graph id is the missing input — finish the install now rather
    # than making the user find "Update code". Only on the empty→set edge, only
    # when a checkout is there to set up, and never over a running job.
    job_note = _kick_first_graph_update(prev_graph, new_graph, cfg)

    # The opt-out moves the neptune-memory MCP entry in or out of every
    # non-NeptuneMemory agent config, so a flip re-runs that wiring now rather
    # than waiting for a gateway restart. The hooks read the flag per turn and
    # need nothing. Best-effort like the supervisor: never fails the save.
    if bool(cfg.get("nm_agents_only")) != prev_nm_only:
        try:
            root = Path(__file__).resolve().parent.parent
            data_dir = Path(getattr(ctx, "data_dir", None) or nmcore.data_dir())
            await asyncio.to_thread(
                wiring.apply_nm_agents_only, root / "bin" / "nm-kirocrew-mcp-shim", data_dir
            )
        except Exception as exc:  # noqa: BLE001 — never fail the save on this
            nmcore.log(f"put_config: nm_agents_only rewire failed ({type(exc).__name__}: {exc})")

    return _json({"ok": True, "config": nmcore.config_for_display(cfg), **({"job": job_note} if job_note else {}),
                  **({"supervisor": restart_note} if restart_note else {})})


async def post_job(request: web.Request, ctx) -> web.Response:
    """Start a maintenance job (``credentials`` | ``update`` | ``fresh``).

    Refuses rather than queues when one is already running: two pipelines
    against the same checkout and the same crontab is the outcome the
    single-slot guard exists to prevent.
    """
    # Starts a detached maintenance pipeline — refuse in the disable window.
    refusal = _refuse_when_stopped()
    if refusal is not None:
        return refusal
    body = await _body(request)
    mode = str(body.get("mode") or "").strip()
    if mode not in admin.MODES:
        return _bad(f"mode must be one of {', '.join(admin.MODES)}")
    res = await asyncio.to_thread(admin.start, mode, nmcore.load_config())
    return _json(res, status=200 if res.get("ok") else 409)


async def get_job(request: web.Request, ctx) -> web.Response:
    """Poll the current/last maintenance job, including its streaming log."""
    return _json({"ok": True, "job": admin.current(), "running": admin.running()})


async def post_job_cancel(request: web.Request, ctx) -> web.Response:
    """Request cancellation, honoured at the next step boundary."""
    return _json({"ok": admin.cancel()})


async def get_scopes(request: web.Request, ctx) -> web.Response:
    """List bindable scopes from the graph.

    ``supported: false`` is returned when the CLI is unavailable so the page
    can fall back to manual scope entry instead of showing an empty tree that
    looks like "the graph has no scopes".
    """
    cfg = nmcore.load_config()
    if not nmcore.which_cli("neptune-memory-context"):
        return _json({"ok": True, "supported": False, "scopes": []})
    scopes = await asyncio.to_thread(nmcore.list_scopes, cfg)
    return _json({"ok": True, "supported": True, "scopes": scopes})


async def get_bindings(request: web.Request, ctx) -> web.Response:
    """Return the binding table plus the effective scope for each workspace."""
    b = nmcore.load_bindings()
    return _json({"ok": True, "bindings": b, "retired": nmcore.legacy_levels_present()})


async def put_bindings(request: web.Request, ctx) -> web.Response:
    """Set, clear, or explicitly disable a binding.

      ``{"target":"session","id":"chat-2-178…","scope_id":"scope/S-x",
         "folder_id":"97fff46e2c09","folder_name":"Backend"}``
      ``{"target":"folder","id":"97fff46e2c09","scope_id":"scope/S-x"}``

    ``scope_id`` may be:
      - a scope id — bind it,
      - ``""`` — remove the binding, so the level below decides again,
      - ``"none"`` — bind *explicitly nothing*, which stops a folder's scope
        reaching this chat.

    The last two are different operations and both are reachable, because
    "follow my folder again" and "switch memory off here" are different wishes
    and deleting a binding only expresses the first.

    A folder id is an opaque KiroCrew folder identifier, **not a directory**.
    Directory-keyed bindings were removed: every chat in this instance shares one
    working directory, so a directory could not tell two folders apart.
    """
    body = await _body(request)
    target = str(body.get("target") or "").strip()
    scope = str(body.get("scope_id") or "").strip()
    ident = str(body.get("id") or "").strip()

    if scope and scope != nmcore.NO_SCOPE and not _SCOPE_RE.match(scope):
        return _bad('scope_id must look like scope/S-0000abc1, or be "" or "none"')
    # ident is stored and logged; give it the same injection/control-char gate
    # every other free-text field gets, or a \n in the body forges lines in
    # nm-kirocrew.log — the app's only failure record.
    if ident:
        try:
            ident = _text(ident, "id", 200)
        except _Reject as exc:
            return _bad(str(exc))

    with nmcore.state_lock():
        b = nmcore.load_bindings()
        if target == "session":
            if not ident:
                return _bad("session id is required")
            # The dashboard knows the chat's folder now; KiroCrew's session map
            # will not until this chat runs a turn, and a hook payload never
            # carries it.
            fid = str(body.get("folder_id") or "").strip()
            folder_name = _safe_folder_name(body.get("folder_name"))
            if fid and _FOLDER_ID_RE.match(fid):
                nmcore.remember_session_context(ident, fid, folder_name)
            _set_or_clear(b["sessions"], ident, scope)
        elif target == "folder":
            if not ident or not _FOLDER_ID_RE.match(ident):
                return _bad("folder id must be a KiroCrew folder identifier")
            _set_or_clear(b["folders"], ident, scope)
        elif target in ("default", "workspace"):
            return _bad(
                f"{target} bindings were removed — scope is set per chat, or per "
                "folder via apply-to-folder. There is no default scope."
            )
        else:
            return _bad("target must be session or folder")

        if not nmcore.save_bindings(b):
            return _json({"ok": False, "error": "could not persist bindings"},
                         status=500)
    nmcore.log(f"bind: target={target} id={ident or '-'} scope={scope or 'cleared'}")
    return _json({"ok": True, "bindings": b})


async def post_unbind(request: web.Request, ctx) -> web.Response:
    """Switch memory off for one chat, or hand it back to its folder.

    Body: ``{"session_key": "...", "mode": "off" | "follow-folder"}``

    ``off`` (default) records an explicit opt-out, so a folder scope no longer
    reaches this chat. ``follow-folder`` removes the chat's own binding instead,
    so whatever the folder says applies again. Both are needed: one is "decide
    nothing here", the other is "stop deciding here".
    """
    body = await _body(request)
    session = _safe_session_key(body.get("session_key"))
    mode = str(body.get("mode") or "off").strip()
    if mode not in ("off", "follow-folder"):
        return _bad('mode must be "off" or "follow-folder"')
    fn = nmcore.unbind_session if mode == "off" else nmcore.clear_session_binding
    res = await asyncio.to_thread(fn, session)
    if not res.get("ok"):
        return _json(res, status=400)
    res["bindings"] = nmcore.load_bindings()
    return _json(res)


async def post_private(request: web.Request, ctx) -> web.Response:
    """Switch private mode for one chat — keep reading memory, record nothing.

    Body: ``{"session_key": "...", "private": true|false}``

    Orthogonal to the binding: the chat keeps its scope, its injected context
    and its graph tools; only its own conversations stop leaving the host.
    Folder-wide privacy is not set here — Apply-to-folder carries the chat's
    privacy along with its scope, the same way it carries an opt-out.
    """
    body = await _body(request)
    session = _safe_session_key(body.get("session_key"))
    private = body.get("private")
    if not isinstance(private, bool):
        return _bad("private must be true or false")
    res = await asyncio.to_thread(nmcore.set_private, session, private)
    if not res.get("ok"):
        return _json(res, status=400)
    return _json(res)


async def post_apply_to_folder(request: web.Request, ctx) -> web.Response:
    """Apply this chat's value — a scope, or an opt-out — to its whole folder.

    Body: ``{"session_key": "...", "folder_id": "...", "folder_name": "..."}``
    The ids are recorded first, so a chat the server has not seen before can
    still promote in one call.
    """
    body = await _body(request)
    session = _safe_session_key(body.get("session_key"))
    fid = str(body.get("folder_id") or "").strip()
    if fid:
        if not _FOLDER_ID_RE.match(fid):
            return _bad("folder id must be a KiroCrew folder identifier")
        await asyncio.to_thread(
            nmcore.remember_session_context,
            session,
            fid,
            _safe_folder_name(body.get("folder_name")),
        )
    res = await asyncio.to_thread(nmcore.apply_scope_to_folder, session)
    if not res.get("ok"):
        return _json(res, status=400)
    res["bindings"] = nmcore.load_bindings()
    return _json(res)


def _set_or_clear(table: dict, key: str, scope: str) -> None:
    """Set a binding, or remove the key when the scope is empty."""
    if scope:
        table[key] = scope
    else:
        table.pop(key, None)


async def get_sessions(request: web.Request, ctx) -> web.Response:
    """List KiroCrew's live sessions with each one's directory and effective scope.

    This is what makes per-session binding usable: a user should never have to
    know that their chat tab is called ``dashboard:chat-2-1787502679``. Read
    straight from KiroCrew's own ``session_map.json`` — the app never writes it.
    """
    smap = await asyncio.to_thread(nmcore.session_map)
    rows = []
    for key, entry in sorted(smap.items()):
        why = nmcore.explain_scope(key)
        rows.append(
            {
                "session_key": key,
                "provider": entry.get("provider") or "",
                "folder_id": why["folder_id"],
                "folder_name": why["folder_name"],
                "scope_id": why["scope_id"],
                "source": why["source"],
                "detail": why["detail"],
            }
        )
    # Folders any chat is filed in, so the page can show what is bound where.
    folders = {}
    for r in rows:
        if r["folder_id"]:
            folders[r["folder_id"]] = r["folder_name"]
    return _json({"ok": True, "sessions": rows, "folders_seen": folders})


async def get_session_status(request: web.Request, ctx) -> web.Response:
    """Chip state for the composer, in the core's generic status shape.

    ``{"state": "ok"|"none", "tooltip": str}``. The dashboard polls this so the
    chip can show a bound scope *before* being opened — the control module is
    lazily imported on first click, so without this a bound scope looks unset.

    Deliberately never reports ``warn``: an unbound chat is the intended default
    state, not a fault, and colouring it as a problem would nag on every new
    chat.
    """
    session = _safe_session_key(request.query.get("session_key", ""))
    # Same directory hint as /resolve: a chat that has never been opened has no
    # recorded directory, so without this the chip would read "none" in a new
    # chat that a folder binding does in fact cover.
    fid = request.query.get("folder_id", "").strip()
    if session and fid and _FOLDER_ID_RE.match(fid):
        await asyncio.to_thread(
            nmcore.remember_session_context,
            session,
            fid,
            _safe_folder_name(request.query.get("folder_name", "")),
        )
    why = nmcore.explain_scope(session)
    scope = why["scope_id"]
    if not scope:
        # An explicit opt-out reads differently from "never set": the first is a
        # decision the user made and the tooltip should confirm it back to them.
        if why["source"] == "session-none":
            return _json({"state": "none", "tooltip": "Memory off for this chat"})
        if why["source"] == "folder-none":
            return _json({"state": "none", "tooltip": f"Memory off for folder {why['detail']}"})
        # An unbound chat is neither injected nor captured.
        return _json({"state": "none",
                      "tooltip": "Memory scope: none — not captured"})
    where = "this chat" if why["source"] == "session" else f"folder {why['detail']}"
    if nmcore.is_private(session):
        # Still "ok": memory context is in effect and reads work — private is a
        # capture decision, not a fault, and the tooltip is where it is said.
        return _json({
            "state": "ok",
            "tooltip": f"Memory scope: {scope} ({where}) — private, not recorded",
        })
    return _json({"state": "ok", "tooltip": f"Memory scope: {scope} ({where})"})


async def get_resolve(request: web.Request, ctx) -> web.Response:
    """Answer "which scope would this session use?" — the debug endpoint.

    Mirrors exactly what the hook and the MCP shim compute, so a
    disagreement between the page and a live turn is impossible to hide.
    """
    session = _safe_session_key(request.query.get("session_key", ""))
    # A client may tell us its directory: a chat that has never been bound has
    # no record here and none in KiroCrew's session_map until it runs a turn,
    # so without this a folder binding would read as "unbound" in a new chat.
    fid = request.query.get("folder_id", "").strip()
    if session and fid and _FOLDER_ID_RE.match(fid):
        await asyncio.to_thread(
            nmcore.remember_session_context,
            session,
            fid,
            _safe_folder_name(request.query.get("folder_name", "")),
        )
    why = nmcore.explain_scope(session)
    return _json(
        {
            "ok": True,
            "session_key": session,
            "folder_id": why["folder_id"],
            "folder_name": why["folder_name"],
            "scope_id": why["scope_id"],
            "source": why["source"],
            "detail": why["detail"],
            "bound": bool(why["scope_id"]),
            # Orthogonal to the binding: a private chat keeps its scope and
            # reads normally; only capture is off. The chip renders its
            # Private toggle from this.
            "private": nmcore.is_private(session),
            # The FOLDER's own privacy, ignoring the chat's override: the chip
            # must disclose that applying a recording chat turns folder-wide
            # privacy OFF, and in exactly that state `private` reads false.
            "folder_private": nmcore.folder_private(why["folder_id"]),
        }
    )


async def post_rewire(request: web.Request, ctx) -> web.Response:
    """Re-install hooks + MCP entry and re-render the agent config.

    The repair button. Needed because KiroCrew's MCP panel can legitimately
    remove a server entry, and because a NeptuneMemory reinstall moves the
    CLI launcher paths this app resolved at enable time.
    """
    # Re-installs hooks/MCP/agent config — refuse in the disable window.
    refusal = _refuse_when_stopped()
    if refusal is not None:
        return refusal
    root = Path(__file__).resolve().parent.parent
    data_dir = Path(getattr(ctx, "data_dir", None) or nmcore.data_dir())
    installed = await asyncio.to_thread(
        wiring.install_hooks, root / "bin" / "nm-kirocrew-hook", data_dir
    )
    mcp_ok = await asyncio.to_thread(wiring.sync_crew_mcp, root / "bin" / "nm-kirocrew-mcp-shim", data_dir)
    # Under nm_agents_only, sync_crew_mcp *removes* the shim and returns
    # "changed" -- False when it was already absent, which is success, not
    # failure. Report the state, not the change bit.
    opted_out = wiring.nm_agents_only()
    mcp_state = "opted-out" if opted_out else ("registered" if mcp_ok else "failed")
    rebuild = await asyncio.to_thread(wiring.rebuild_agent_config)
    # Skills come from the checkout the package was installed from, so the
    # SOPs agents load match it; the app copy is the fallback.
    skills = await asyncio.to_thread(
        wiring.install_skills, nmcore.skill_source_root(nmcore.load_config(), root))
    # The per-agent configs too: bin/setup --global-agents overwrites the shim
    # entry in every NeptuneMemory* config, and only on_startup put it back —
    # so this button left a sandboxed agent with no credentials.
    agents = await asyncio.to_thread(
        wiring.rewire_agent_configs, root / "bin" / "nm-kirocrew-mcp-shim", data_dir
    )
    return _json(
        {"ok": True, "hooks": installed, "mcp": opted_out or mcp_ok, "mcp_state": mcp_state,
         "agent_config": rebuild, "skills": skills,
         "agent_mcp": {"added": len(agents.get("added") or []),
                       "skipped": int(agents.get("skipped") or 0)},
         "hooks_issue": getattr(wiring, "LAST_HOOK_ISSUE", "")}
    )


async def get_log(request: web.Request, ctx) -> web.Response:
    """Tail the app log — the only place hook failures are recorded."""
    try:
        lines = int(request.query.get("lines", "80"))
    except ValueError:
        lines = 80
    lines = max(1, min(lines, 500))
    path = nmcore.data_dir() / "nm-kirocrew.log"
    try:
        text = await asyncio.to_thread(path.read_text, "utf-8")
        tail = text.splitlines()[-lines:]
    except OSError:
        tail = []
    return _json({"ok": True, "lines": tail})


# ============================================================================
# Bootstrap handlers
# ============================================================================


def _refuse_when_stopped() -> web.Response | None:
    """403 every state mutation once a disable has been signalled.

    ``notify_app_disabled`` fires INSIDE the disable request, before the enabled
    flag is written and before this backend is stopped. That gap is a whole
    turn's worth of authority after the operator said stop, so a bootstrap in
    flight is refused here rather than left to notice on its own.
    """
    stop = lifecycle.stop_requested()
    if not stop:
        return None
    return _json(
        {"ok": False, "error": f"bootstrap stopped: {stop.get('reason') or 'app disabled'}"},
        status=403,
    )



# ============================================================================
# MCP servers — the three tiers, wired globally to the NeptuneMemory agents
#
# Tier 1 CATALOG   the five known servers, from ``nmcore.mcp_catalog``.
# Tier 2 DETECTED  a server this host already declares that is not in the
#                  catalog. Selecting one ADOPTS the host's own entry into the
#                  NeptuneMemory agent configs — command, args and env are the
#                  host's, never a request's, and nothing is auto-approved.
# Tier 3 BRING YOUR OWN  a server that exists nowhere yet, described by the
#                  operator. ``POST /mcp/servers/custom`` — below — is the
#                  ONE route here that takes an executable path, and the only
#                  one: a body carrying a command on any other route is refused.
#                  ``_SETTINGS_URL`` stays, because KiroCrew owns editing and
#                  removing a server and this app keeps no editable copy.
# ============================================================================

#: The global server selection. One list for the whole install — per-project
#: and per-workspace scoping were removed deliberately: agent configs are
#: host-global, so a narrower selection model only ever pretended to scope.
_SELECTION_FILE = "mcp-selection.json"
_SELECTION_VERSION = 2

#: Serializes the read-modify-write on the file above across the gateway's worker
#: threads, the way ``nmcore.ledger`` does for the install inventory.
_SELECTION_LOCK = threading.Lock()

#: The agent configs every wired server reaches. Read from ``hooks`` so the
#: custom route and the selection route cannot drift — one pinned set, defined
#: once. The NeptuneMemory agents only, and NEVER ``kirocrew``: KiroCrew renders
#: that config itself from its own crew registry, and a copy written here would
#: fight that render on every pass. (Custom servers still reach the kirocrew
#: agent — through the crew registry, which KiroCrew merges into its render.)
def _target_agents() -> tuple:
    return tuple(lifecycle.CUSTOM_SERVER_AGENTS)

#: Where a detected server can be seen. Both are read: the crew registry is what
#: this app and KiroCrew's own Add-custom modal write, and the rendered primary
#: agent config is the MERGED truth (crew scope + the kiro global + KiroCrew's
#: built-ins), which is the same answer ``mcp_discovery.list_servers()`` gives
#: without importing the gateway into a read a test has to be able to run.
_CREW_REGISTRY = "crew-registry"
_PRIMARY_AGENT = "primary-agent"


def _is_ours(name: str) -> bool:
    """Is this one of this app's own two servers?

    The scope shim is ``neptune-memory`` and the write-back server is
    ``neptune-memory:bootstrap``. Neither is attachable and neither is
    selectable, because a selection can be DESELECTED and a deselect feeds
    ``remove_agent_mcp_servers`` — which for exactly these two names owns the
    entries and would take this app's memory out of every agent config.
    """
    return name == nmcore.APP_NAME or name.startswith(nmcore.APP_NAME + ":")


def _spec_key_in(value, keys: tuple = _SPEC_KEYS, depth: int = 0) -> str:
    """The first key from *keys* found anywhere in *value*.

    Recursive, because a nested one is the interesting case: the top-level
    payload is two lists and a map, and a caller trying to register an executable
    would hide it inside one of them.

    *keys* is a parameter because the two refusals differ. On the SELECTION route
    every part of a spec is refused (:func:`_refuse_a_spec`); on the CUSTOM route
    a command and its args are the point, and only a value-bearing key is refused
    (:func:`_refuse_env_values`).
    """
    if depth > 6:
        return ""
    if isinstance(value, dict):
        for key, val in value.items():
            if str(key).strip().lower() in keys:
                return str(key)[:32]
            found = _spec_key_in(val, keys, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for item in value[:64]:
            found = _spec_key_in(item, keys, depth + 1)
            if found:
                return found
    return ""


def _refuse_a_spec(body: dict) -> web.Response | None:
    """400 a body that carries any part of an MCP spec.

    The refusal is the rule. Ignoring these keys would leave a caller — and the
    next reader of that caller — believing a command they supplied was honoured,
    and the honest answer is that this app has no route that will ever run one.
    ``settings_url`` rides along so the client's next move is the correct one.
    """
    found = _spec_key_in(body)
    if not found:
        return None
    return _json(
        {
            "ok": False,
            "error": (
                f"{found!r} is never accepted: this app does not take a command, "
                "args or an env value for an MCP server. Add the server in "
                "KiroCrew's own MCP settings, then re-read /mcp/servers "
                "and attach it."
            ),
            "settings_url": _SETTINGS_URL,
        },
        status=400,
    )


def _catalog_soft() -> dict:
    """The catalog table, or ``{}`` when the module is unavailable.

    For READS. The POST goes through ``_store`` and 503s instead: a selection
    validated against an empty union would reject everything, and a wiring pass
    that cannot see the catalog cannot wire anything either.
    """
    fn = getattr(_catalog, "catalog", None) if _catalog is not None else None
    res = fn() if callable(fn) else {}
    return res if isinstance(res, dict) else {}


def _agent_mcp_map() -> dict:
    """``mcpServers`` from the rendered primary agent config.

    ``~/.kiro/agents/kirocrew.json`` is the file kiro-cli actually reads for the
    session the user is in, and KiroCrew renders it from the crew scope, the kiro
    global and its own built-ins — so it is the widest first-party answer to
    "what does this host know about" that costs one file read.
    """
    home = os.environ.get("HOME") or str(Path.home())
    doc = nmcore.read_json(Path(home) / ".kiro" / "agents" / "kirocrew.json", {})
    servers = doc.get("mcpServers")
    return servers if isinstance(servers, dict) else {}


def _crew_mcp_map() -> dict:
    """``mcpServers`` from ``~/.kiro/crew/mcp.json`` — KiroCrew's app-merge point."""
    doc = nmcore.read_json(nmcore.kirocrew_config_dir() / "mcp.json", {})
    servers = doc.get("mcpServers")
    return servers if isinstance(servers, dict) else {}


def _detected(known: tuple) -> dict:
    """Every MCP server this host declares that is not in the catalog.

    Three source groups, in the order a host would trust them: the crew
    registry (what this app and KiroCrew's Add-custom modal write), the
    rendered primary agent config (the merged truth kiro-cli starts servers
    from), and then EVERY other agent config in ``~/.kiro/agents`` — the agent
    packages a host has installed each carry their own servers, and a user who
    can see ``example-docs-mcp`` working in another agent expects to be able to give
    it to the NeptuneMemory agents too. The NeptuneMemory configs themselves
    are skipped: a server this app adopted would otherwise re-offer itself
    with its own wiring as the evidence.

    De-duplicated against *known* by key, and this app's own servers are left
    out — see :func:`_is_ours`. A name that is not a legal MCP server name is
    skipped rather than reported: it cannot be attached, mounted or removed, so
    offering it would be offering an action that cannot work.

    @returns ``{name: {"entry": <the host's own entry>, "seen_in": [source]}}``
    """
    ours = set(_target_agents()) | {"kirocrew"}
    sources = [(_CREW_REGISTRY, _crew_mcp_map()), (_PRIMARY_AGENT, _agent_mcp_map())]
    agents_dir = Path(os.environ.get("HOME") or str(Path.home())) / ".kiro" / "agents"
    try:
        stems = sorted(p.stem for p in agents_dir.glob("*.json"))
    except OSError:
        stems = []
    for stem in stems:
        if stem in ours:
            continue
        doc = nmcore.read_json(agents_dir / f"{stem}.json", {})
        servers = doc.get("mcpServers")
        if isinstance(servers, dict) and servers:
            sources.append((stem, servers))

    out: dict = {}
    for source, servers in sources:
        for name, entry in servers.items():
            name = str(name)
            if name in known or _is_ours(name) or not _MCP_NAME_RE.fullmatch(name):
                continue
            if name in (wiring._CORE_SERVER_NAME, wiring._CRON_SERVER_NAME):
                continue  # built-in — reported by _builtin_rows, not selectable
            blank = {"entry": entry if isinstance(entry, dict) else {}, "seen_in": []}
            rec = out.setdefault(name, blank)
            # Bounded: nine agents declaring one server is a fact worth one line,
            # not nine. The first sources win, which is also the trust order.
            if source not in rec["seen_in"] and len(rec["seen_in"]) < _MAX_SEEN_IN:
                rec["seen_in"].append(source)
    return out


#: Attribution entries per detected server. amazon-sharepoint-mcp is declared by
#: nine agents on this host; the row needs to say where the entry came from, not
#: enumerate every reader.
_MAX_SEEN_IN = 4


def _wired_counts(names) -> dict:
    """``{name: configs that declare it}`` across the target agents, one pass.

    Reality, not intent: this is what lets the page prove a server reached the
    agents instead of asserting it did — the exact doubt a stale open session
    (which keeps the tool set it was born with) plants in an operator watching
    one chat.
    """
    wanted = set(names)
    counts = {name: 0 for name in wanted}
    d = Path(os.environ.get("HOME") or str(Path.home())) / ".kiro" / "agents"
    for stem in _target_agents():
        doc = nmcore.read_json(d / f"{stem}.json", {})
        servers = doc.get("mcpServers")
        if not isinstance(servers, dict):
            continue
        for name in wanted:
            if name in servers:
                counts[name] += 1
    return counts


def _resolves(command: object):
    """Can this command be started? ``None`` when there is nothing to check.

    Absolute paths are stat-ed; a bare name goes through ``$PATH``. ``None``
    rather than False for an entry with no command at all (a remote ``url``
    server): "nothing to resolve" is not "broken".
    """
    cmd = str(command or "").strip()
    if not cmd:
        return None
    if cmd.startswith("/"):
        return os.path.isfile(cmd) and os.access(cmd, os.X_OK)
    return bool(shutil.which(cmd))


def _servers_path() -> Path:
    return nmcore.data_dir() / _SELECTION_FILE


def _selection() -> list:
    """The global server selection. Fails soft toward "nothing chosen".

    Normalized on every read: this list feeds ``prune_unresolvable`` and then
    ``remove_agent_mcp_servers``, so a hand-edited file must not be able to name
    a server the POST would have refused.

    **Migration**: a host that wired servers under the retired per-project model
    has entries on disk and no selection here. The truthful seed is the app's
    own install record — ``wiring`` records every server it wrote — minus the
    two built-ins, which are not selectable. Seeded in memory only; the file is
    written the first time the user applies a selection.
    """
    doc = nmcore.read_json(_servers_path(), {})
    raw = doc.get("selected")
    if raw is None:
        raw = [
            name
            for name in wiring._recorded_specs()
            if not _is_ours(name)
            and name not in (wiring._CORE_SERVER_NAME, wiring._CRON_SERVER_NAME)
        ]
    selected: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        name = str(item or "").strip()
        if not _MCP_NAME_RE.fullmatch(name) or _is_ours(name) or name in selected:
            continue
        if name in (wiring._CORE_SERVER_NAME, wiring._CRON_SERVER_NAME):
            continue  # built-in — wired by on_startup, not selectable off
        if len(selected) < _MAX_SERVERS:
            selected.append(name)
    return selected


def _save_selection(selected: list) -> str:
    """Persist the global selection. Called with ``_SELECTION_LOCK`` held.

    @returns "" on success, else a human-readable reason
    """
    payload = {
        "version": _SELECTION_VERSION,
        "selected": list(selected),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if not nmcore.write_json(_servers_path(), payload):
        return f"could not write {_servers_path()}"
    return ""


def _unwire_global(prune, catalog_selected, dropped) -> tuple:
    """Take the servers that are no longer wired out of every agent config.

    Two reasons a server stops being wired, and they are different facts: the
    user deselected it (*dropped*), or it is still selected but its command no
    longer resolves (``prune_unresolvable`` over the selected CATALOG keys).
    Both must come out — a declared server whose command is gone makes kiro-cli
    report a failed MCP at every launch until something removes it.

    Only catalog keys are ever passed to ``prune_unresolvable``: it reports an
    unknown name as removable, and a detected server's health is not the
    catalog's to judge. Removal itself is ownership-gated either way —
    ``remove_agent_mcp_servers`` touches only entries this app recorded.

    @returns ``(pruned keys, configs changed)``
    """
    pruned = [str(k) for k in dropped if k]
    for key in prune(catalog_selected) or []:
        name = str(key)
        if name and name not in pruned:
            pruned.append(name)  # unresolvable: broken wherever it is declared
    unwired = wiring.remove_agent_mcp_servers(pruned) if pruned else 0
    return pruned, int(unwired)


def _probe_rows(probe, keys) -> list:
    """``probe_auth`` for each key, dropping anything that did not answer a dict.

    Shared by both write paths so "what is known about these servers" has one
    implementation. Never called with a non-catalog key: ``probe_auth`` answers
    an unknown name with ``ok: False`` and a ``known`` check, which would render
    a working detected server as blocked.
    """
    return [p for p in (probe(name) for name in keys) if isinstance(p, dict)]


def _steps(rows, *, blocked: bool) -> list:
    """Human-only steps, attributed per server, split by what we can PROVE.

    ``{server, step, command, why}``, one row per server per step so a user sees
    which of their picks one shared sign-in command covers.

    The split is the whole point. ``probe_auth`` runs local checks only —
    ``resolves`` and ``not-quarantined`` — and is forbidden from reading any
    sign-in session file. So ``auth_ok`` False is a PROVEN failure (the command
    is gone, or KiroCrew quarantined the server) and belongs in ``blocking``;
    anything else is a requirement we cannot confirm either way and belongs in
    ``advisory``. Reporting the unprovable as blocking told an operator with a
    live sign-in session to sign in again and marked every adapter unreadable.
    """
    out: list = []
    for row in rows:
        if (row.get("auth_ok") is False) is not blocked:
            continue
        server = str(row.get("key") or "")
        for step in row.get("human_steps") or []:
            item = {
                "server": server,
                "step": str(step.get("tool") or ""),
                "command": str(step.get("command") or ""),
                "why": str(step.get("why") or ""),
            }
            if item not in out:
                out.append(item)
    return out


def _blocking(rows) -> list:
    """Steps whose need is proven: the server does not resolve, or is quarantined."""
    return _steps(rows, blocked=True)


def _advisory(rows) -> list:
    """Steps the auth model requires but nothing here can confirm are outstanding."""
    return _steps(rows, blocked=False)


def _wired_into(name: str) -> int:
    """How many target agent configs currently declare *name*. Local reads only."""
    return _wired_counts([name])[name]


def _catalog_entry(rec: dict, probe, selected: list, wired: dict) -> dict:
    """One Tier-1 row: the catalog record plus what a local probe can add."""
    key = str(rec.get("key") or "")
    auth = rec.get("auth") if isinstance(rec.get("auth"), dict) else {}
    res = probe(key) if callable(probe) else None
    res = res if isinstance(res, dict) else None
    return {
        "key": key,
        "display_name": str(rec.get("display_name") or key),
        "category": str(rec.get("category") or ""),
        "auth_kind": str(auth.get("kind") or ""),
        # A path, not a boolean, is what the probe knows; the row reports the
        # fact ("it is here") and leaves the path to the detail view.
        "resolves": bool(res.get("resolved")) if res else None,
        # ``None`` when nothing was checked, and never True on the strength of a
        # probe: ``probe_auth`` cannot confirm an ambient sign-in and does not try.
        "auth_ok": bool(res.get("ok")) if res else None,
        "verified": bool(res.get("verified")) if res else None,
        # What the auth model REQUIRES — not what is outstanding. `probe_auth`
        # runs only local checks and is forbidden from reading a sign-in session file,
        # so whether these are already done is unknowable here. Presentation has
        # to carry that: see `_blocking` vs `_advisory`.
        "human_steps": list((res or {}).get("human_steps") or auth.get("human_steps") or []),
        "roles": list(rec.get("roles") or []),
        # The curated read set, so the row can say what selecting this grants.
        # Reads only: a write-capable tool must never reach an auto-approved run.
        "read_tools": list(rec.get("read_tools") or []),
        "tier": "catalog",
        "attached": key in selected,
        # Reality, not intent: how many target agent configs carry this server
        # RIGHT NOW. This is what tells a checked-but-0/10 row (wiring failed, or
        # a package update wiped it and no turn has repaired yet) apart from a
        # checked 10/10 one — the exact doubt a stale open session plants.
        "wired_agents": int(wired.get(key, 0)),
        "seen_in": [],
    }


def _detected_entry(name: str, info: dict, selected: list, wired: dict) -> dict:
    """One Tier-2 row. Everything the catalog would have said is ``null`` here.

    The host's entry supplies exactly one fact — whether its command resolves.
    ``auth_ok`` and ``verified`` are ``None`` rather than False on purpose: this
    app has enumerated no auth model for a server it did not describe, and
    "unknown" must not render as "broken". ``human_steps`` is empty for the same
    reason — an invented step is worse than none.
    """
    entry = info.get("entry") if isinstance(info.get("entry"), dict) else {}
    return {
        "key": name,
        "display_name": name,
        "category": "",
        "auth_kind": "",
        "resolves": _resolves(entry.get("command")),
        "auth_ok": None,
        "verified": None,
        "human_steps": [],
        "roles": [],
        # Empty, not unknown: we hold no curated read set for a server the
        # catalog does not describe, and inventing one would be a guess the
        # operator would read as a fact.
        "read_tools": [],
        "tier": "detected",
        "attached": name in selected,
        "wired_agents": int(wired.get(name, 0)),
        "seen_in": list(info.get("seen_in") or []),
    }


def _builtin_rows() -> list:
    """The two servers this app itself keeps wired — reported, never selectable.

    ``neptune-memory`` is the scope shim in front of the package's own memory
    server; ``kirocrew-core`` is KiroCrew's control plane, referenced so the
    interview's ask mechanisms exist in kiro-cli sessions. Both are installed by
    ``on_startup`` and re-asserted by the per-turn repair, so the row reports
    how far that actually reached rather than assuming it did.
    """
    rows = []
    for name, why in (
        (nmcore.APP_NAME, "the memory server itself, scope-resolved per session"),
        (
            wiring._CORE_SERVER_NAME,
            "KiroCrew's control plane (ask_question, wait) for the NeptuneMemory agents",
        ),
        (
            wiring._CRON_SERVER_NAME,
            "KiroCrew's cron tools — each project's jobs are created here "
            "with cron_add, in an attended session after the initial sync",
        ),
    ):
        rows.append(
            {
                "key": name,
                "display_name": name,
                "tier": "builtin",
                "why": why,
                "wired_agents": _wired_into(name),
                "target_agents": len(_target_agents()),
            }
        )
    return rows


def _edition_load_error() -> str:
    """Why the app tree's edition context cannot be built, or ``""``.

    The same loader ``nmcore.mcp_catalog`` reads the catalog through
    (``nmcore.edition.tree_context``), so a load failure here is the reason
    the catalog came back empty. Never raises: this only words a warning.
    """
    try:
        from nmcore import edition as _edition  # noqa: PLC0415

        _edition.tree_context()
    except Exception as exc:  # noqa: BLE001 — EditionUnavailable, or the loader itself
        return f"{type(exc).__name__}: {exc}"
    return ""


def _tiers() -> dict:
    """The whole read: built-ins, both selectable tiers, and what is blocking.

    Soft throughout. An unavailable catalog costs the Tier-1 list and is SAID —
    ``degraded`` names it — rather than 503ing a screen whose Tier-2 half can
    still be rendered from the host's own config.
    """
    table = _catalog_soft()
    known = tuple(table)
    probe = getattr(_catalog, "probe_auth", None) if _catalog is not None else None
    selected = _selection()
    detected = _detected(known)
    # One directory pass for every row's wired count, not one per row.
    wired = _wired_counts(list(known) + list(detected))

    catalog_rows = [_catalog_entry(rec, probe, selected, wired) for rec in table.values()]
    detected_rows = [
        _detected_entry(name, info, selected, wired)
        for name, info in sorted(detected.items())
    ]
    degraded = []
    if not table:
        # An empty table is normal on the public edition (tool_catalog() is
        # {}). It is a degradation only when the module is missing or the
        # app tree's edition failed to load (mcp_catalog then offers nothing).
        if not callable(getattr(_catalog, "catalog", None)):
            degraded.append("nmcore.mcp_catalog is unavailable — the known servers cannot be listed")
        else:
            err = _edition_load_error()
            if err:
                degraded.append(f"the edition did not load — the known servers cannot be listed ({err})")
    elif not callable(probe):
        degraded.append("mcp_catalog.probe_auth is unavailable — readiness was not checked")
    return {
        "tiers": {
            "builtin": _builtin_rows(),
            "catalog": catalog_rows,
            "detected": detected_rows,
        },
        "selected": selected,
        "target_agents": len(_target_agents()),
        "settings_url": _SETTINGS_URL,
        # Only what is committed: a server nobody selected cannot block anything.
        "blocking": _blocking([r for r in catalog_rows if r["attached"]]),
        "advisory": _advisory([r for r in catalog_rows if r["attached"]]),
        "degraded": degraded,
    }


async def get_mcp_servers(request: web.Request, ctx) -> web.Response:
    """The read surface the MCP servers card and the interview SOP both need.

    → ``{ok, tiers: {builtin, catalog, detected}, selected, settings_url,
    blocking, advisory, degraded}``.

    ``settings_url`` is Tier 3's link out, and it is for EDIT and REMOVE:
    registering a server the host does not have is ``POST /mcp/servers/custom``,
    and KiroCrew stays the owner of every entry afterwards. A server registered
    there shows up here as Tier 2 on the next read, because that is what it has
    become — declared on this host, with no curated read set and no auth model
    this app can vouch for.
    """
    payload = await asyncio.to_thread(_tiers)
    return _json({"ok": True, **payload})


def _selection_body(body: dict, union: tuple) -> tuple:
    """Validate a selection against the closed union. ``(selected, rejected)``.

    A bad key is REJECTED per entry rather than failing the batch: the page
    posts a list the user edited, and losing all of it because one name went
    stale is the wrong feedback. The envelope itself — not a list, or too long —
    still fails the request.
    """
    raw = body.get("select")
    if not isinstance(raw, list):
        raise _Reject("select must be a list of server keys")
    if len(raw) > _MAX_SERVERS:
        raise _Reject(f"select must hold at most {_MAX_SERVERS} entries")
    selected: list[str] = []
    rejected: list[dict] = []
    for item in raw:
        name = str(item or "").strip()
        if not name or not _MCP_NAME_RE.fullmatch(name):
            rejected.append({"key": name[:64], "reason": "not a legal MCP server name"})
        elif _is_ours(name) or name in (wiring._CORE_SERVER_NAME, wiring._CRON_SERVER_NAME):
            rejected.append(
                {"key": name[:64], "reason": "built-in — always wired, not selectable"}
            )
        elif name not in union:
            rejected.append(
                {
                    "key": name[:64],
                    "reason": (
                        "unknown server — pick one from the catalog or one this host "
                        "already declares, or register it with Add custom first"
                    ),
                }
            )
        elif name not in selected:
            selected.append(name)
    return selected, rejected


async def post_mcp_servers(request: web.Request, ctx) -> web.Response:
    """Record the global server selection and wire it into the agent configs.

    Body: ``{"select": [key]}``
    → ``{ok, selected, wired, configs, pruned, unwired, rejected, blocking,
    advisory, settings_url}``

    Every key is checked against the closed union of the catalog and what this
    host already declares. No part of an MCP spec is accepted at all — see
    :func:`_refuse_a_spec`.

    A CATALOG key is wired from its own record: command, args, env and
    auto-approvable read tools are enumerated in ``mcp_catalog``, which is the
    whole reason that table is closed. A DETECTED key is ADOPTED: the host's own
    entry — written by the host's owner, in the host's own config — is copied
    into the NeptuneMemory agent configs, with nothing auto-approved, because an
    attachment that touches no config is a selection that changes nothing (the
    literal live bug this route replaces). A detected entry that cannot be
    adopted safely is rejected per key with the reason, never repaired.

    Every spec is pinned to the NeptuneMemory agents, never to every config on
    the host, and never to ``kirocrew`` — KiroCrew renders that one itself.
    """
    refusal = _refuse_when_stopped()
    if refusal is not None:
        return refusal
    body = await _body(request)
    denied = _refuse_a_spec(body)
    if denied is not None:
        return denied
    detected_map = await asyncio.to_thread(lambda: _detected(tuple(_catalog_soft())))
    try:
        known = tuple(sorted(_store(_catalog, "catalog")()))
        probe = _store(_catalog, "probe_auth")
        prune = _store(_catalog, "prune_unresolvable")
        select = _store(_catalog, "select_for_agents")
        adopt = _store(_catalog, "detected_spec")
        selected, rejected = _selection_body(body, known + tuple(sorted(detected_map)))
    except _Unavailable as exc:
        return _unavailable(str(exc))
    except _Reject as exc:
        return _bad(str(exc))

    def _work() -> dict:
        agents = _target_agents()
        with _SELECTION_LOCK:
            previous = _selection()
            # Persisted BEFORE the fan-out: wiring keeps its own inventory and a
            # failed install is re-runnable, but a fan-out nobody recorded is
            # wiring this install can no longer account for.
            err = _save_selection(selected)
        if err:
            return {"error": err}
        mine = [k for k in selected if k in known]
        specs = list(select(mine, agents)) if mine else []
        for name in selected:
            if name in known:
                continue
            spec, why = adopt(name, (detected_map.get(name) or {}).get("entry"), agents)
            if spec is None:
                rejected.append({"key": name, "reason": why})
            else:
                specs.append(spec)
        installed = wiring.install_agent_mcp_servers(specs) if specs else {"added": []}
        dropped = [k for k in previous if k not in selected]
        pruned, unwired = _unwire_global(prune, mine, dropped)
        # One probe pass, shared by both severities: a second pass doubles the
        # work, and two snapshots can disagree if the filesystem moves between.
        rows = _probe_rows(probe, mine)
        return {
            # Names, not config stems: what was declared is the answer to "what
            # is wired", and ``configs`` says how far it reached.
            "wired": [str(s.get("name") or "") for s in specs],
            "configs": len(list(installed.get("added") or [])),
            # Re-observed after the write, per server: the count an operator can
            # check against `kiro-cli mcp list`, and the difference between
            # "applied" and "reported applied".
            "wired_agents": _wired_counts(selected),
            "pruned": pruned,
            "unwired": unwired,
            "blocking": _blocking(rows),
            "advisory": _advisory(rows),
        }

    res = await asyncio.to_thread(_work)
    if res.get("error"):
        return _json({"ok": False, "error": str(res["error"])}, status=500)
    nmcore.log(
        f"servers: selected={','.join(selected) or 'none'} "
        f"wired={','.join(res['wired']) or 'none'} configs={res['configs']} "
        f"pruned={','.join(res['pruned']) or 'none'} unwired={res['unwired']} "
        f"rejected={len(rejected)}"
    )
    return _json(
        {
            "ok": True,
            "selected": selected,
            "wired": res["wired"],
            "configs": res["configs"],
            "wired_agents": res.get("wired_agents", {}),
            "target_agents": len(_target_agents()),
            "pruned": res["pruned"],
            "unwired": res["unwired"],
            "rejected": rejected,
            "blocking": res["blocking"],
            "advisory": res.get("advisory", []),
            "settings_url": _SETTINGS_URL,
        }
    )


# ============================================================================
# POST /mcp/servers/custom — Tier 3, as a form rather than only a signpost
#
# The one route in this app that takes a command, and the reasoning that makes it
# safe to have one:
#
# * NO new authority. This writes ``~/.kiro/crew/mcp.json`` through
#   ``wiring.install_mcp_servers``, which is what the app already does for its own
#   two servers. ``permissions.api`` is untouched — the app never needed
#   KiroCrew's ``/api/mcp``, and asking for it would have granted the whole MCP
#   write surface for want of an exact-match form.
# * NO second owner. The entry is registered and the effect recorded in the
#   ledger's ``kirocrew`` plane as an ``mcp-entry``; editing and removing stay in
#   KiroCrew, which owns the process it spawns. This app grew a ``_is_our_entry``
#   guard the hard way, and a recorded inventory that started competing for
#   ownership of a foreign entry is the same defect wearing a different hat.
# * NO env VALUE, ever. KiroCrew copies a spec's ``env`` verbatim into
#   ``~/.kiro/agents/kirocrew.json`` — mode 0644 in a 0755 directory, measured, so
#   readable by any local user. Names only, and a body carrying values is refused
#   out loud rather than quietly stripped.
# * NO claim of health. The server is probed before this route says anything, and
#   the probe result is reported as what it is: a process that started, which is
#   not a credential that was accepted.
# ============================================================================

#: Bounds on one server description. Neither is a budget — an MCP server with
#: seventeen arguments is one whose launcher belongs in a script.
_MAX_CUSTOM_ARGS = 16
_MAX_CUSTOM_ENV_KEYS = 16
#: Longest command path and argument accepted. ``mcp_spec`` allows 4095 for a
#: path; this is the field-level bound so an oversized value gets a reason.
_MAX_COMMAND = 512
_MAX_ARG = 512

#: The agent configs a server registered here may reach. Read from ``hooks`` so
#: the two pins cannot drift: see ``hooks.CUSTOM_SERVER_AGENTS`` for why an
#: unpinned spec is the dangerous one — the per-turn ``repair_agent_mcp``
#: re-asserts the recorded inventory across every config in ``~/.kiro/agents``,
#: so an open ``agents`` fans a user-supplied server out to all ~105 of them.
_CUSTOM_AGENTS = lifecycle.CUSTOM_SERVER_AGENTS

#: The wording a refused env VALUE comes back with. One string, so the route, the
#: log and the wizard cannot say three different things about the same rule.
ENV_VALUE_REFUSAL = (
    "an env VALUE is never accepted here: KiroCrew copies a server's env verbatim "
    "into ~/.kiro/agents/kirocrew.json, which is world-readable on this host, so a "
    "value handed to this app would be a credential published to every local user. "
    "Send env_keys — NAMES only — and if the server truly needs a secret, add it in "
    "KiroCrew's own MCP settings, which can hold one."
)


def _refuse_env_values(body: dict) -> web.Response | None:
    """400 a body that carries an env value, a url or headers.

    Distinct from :func:`_refuse_a_spec` on purpose, and the distinction is the
    point of this route: ``command`` and ``args`` are legitimate HERE and nowhere
    else, while a VALUE-bearing key is refused everywhere. Never silently
    stripped — a caller who thinks their token was honoured has a secret in a
    file they are not looking at.
    """
    found = _spec_key_in(body, _SECRET_KEYS)
    if not found:
        return None
    return _custom_reply(
        found if found in _SECRET_KEYS else "env",
        ENV_VALUE_REFUSAL,
        error=f"{found!r} is never accepted: {ENV_VALUE_REFUSAL}",
    )


def _custom_reply(field: str, reason: str, error: str = "") -> web.Response:
    """One refusal shape, so a client can read every failure the same way."""
    return _json(
        {
            "ok": False,
            "registered": False,
            "probe": {"started": False, "tools": [], "error": ""},
            "effect": None,
            "rejected": [{"field": field, "reason": reason}],
            "error": error or f"{field}: {reason}",
            "settings_url": _SETTINGS_URL,
        },
        status=400,
    )


class _FieldReject(_Reject):
    """A refusal that knows which field it is about.

    Every failure on the custom route comes back in one envelope — ``rejected:
    [{field, reason}]`` — so a form can put the reason next to the input that
    caused it instead of showing a sentence and leaving the user to guess.
    """

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason


def _field(raw, field: str, cap: int) -> str:
    """:func:`_text`, re-raised as a field-level refusal."""
    try:
        return _text(raw, field, cap)
    except _Reject as exc:
        # ``_text``'s message already opens with the field name.
        raise _FieldReject(field, str(exc).split(" ", 1)[-1]) from None


def _custom_body(body: dict) -> tuple:
    """Validate one server description. ``(name, command, args, env_keys)``.

    Shape checking is delegated to ``mcp_catalog.spec_field_error``, which asks
    ``wiring.mcp_spec`` one field at a time: that function already owns the server
    name, the absolute command path, the arg shapes and the env NAMES, and a copy
    of four regexes here would be a copy that drifts.

    What is NOT delegated is the single-line, control-character and injection
    check on each field. ``mcp_spec`` matches with ``re.match``, and ``$`` also
    matches before a trailing newline, so a two-line value gets through it. These
    become JSON keys, a log line and an argv, so :func:`_text` runs first.

    @raises _FieldReject naming the field that failed
    """
    name = _field(body.get("name"), "name", 64)
    command = _field(body.get("command"), "command", _MAX_COMMAND)

    raw_args = body.get("args") or []
    if not isinstance(raw_args, list):
        raise _FieldReject("args", "must be a list of strings")
    if len(raw_args) > _MAX_CUSTOM_ARGS:
        raise _FieldReject("args", f"must hold at most {_MAX_CUSTOM_ARGS} entries")
    args = [_field(a, f"args[{i}]", _MAX_ARG) for i, a in enumerate(raw_args)]

    raw_keys = body.get("env_keys") or []
    if not isinstance(raw_keys, list):
        raise _FieldReject("env_keys", "must be a list of environment variable NAMES")
    if len(raw_keys) > _MAX_CUSTOM_ENV_KEYS:
        raise _FieldReject("env_keys", f"must hold at most {_MAX_CUSTOM_ENV_KEYS} entries")
    env_keys: list[str] = []
    for i, key in enumerate(raw_keys):
        clean = _field(key, f"env_keys[{i}]", 64)
        if clean not in env_keys:
            env_keys.append(clean)
    return name, command, args, env_keys


def _custom_detail(command: str, env_keys: list, probe: dict) -> str:
    """The ledger's one-line ``detail`` for a registered entry.

    Names the command basename, not the path: the id is the server name and the
    detail is what a human reads at teardown. The probe verdict rides along
    because "registered and answered" and "registered and never started" are the
    two states a teardown reader wants to tell apart.
    """
    started = "answered initialize" if probe.get("started") else "did not answer initialize"
    tools = len(probe.get("tools") or [])
    parts = [
        f"crew mcp.json; command {os.path.basename(command)[:64]}",
        f"probe: {started}, {tools} tool(s)",
    ]
    if env_keys:
        parts.append(f"env names declared (no values): {', '.join(env_keys)}")
    return _text("; ".join(parts)[:_MAX_DETAIL], "detail", _MAX_DETAIL)


async def post_mcp_servers_custom(request: web.Request, ctx) -> web.Response:
    """Register one MCP server this host does not have yet, probe it, wire it.

    Body: ``{"name", "command", "args": [str], "env_keys": [NAME]}``
    → ``{ok, registered, probe: {started, tools, error}, effect, configs,
    rejected: [{field, reason}], selected, settings_url}``

    **Why a command is accepted here and refused one route up.**
    ``POST /mcp/servers`` records a SELECTION: every name it accepts is either a
    catalog key, whose command, args, env and auto-approvable read tools are
    enumerated in ``mcp_catalog``, or a server this host already declares, whose
    command is read from the host's own config. Nothing in that body may
    describe a program, so a ``command`` arriving there is a caller confusing
    itself and it is refused out loud — see :func:`_refuse_a_spec`. This route is
    the other case: the operator is describing a program that exists nowhere yet,
    which cannot be done without naming it. So ``command`` and ``args`` are
    accepted HERE and only here, and :func:`_refuse_env_values` still refuses the
    three keys that carry a value.

    Nothing is auto-approved. ``read_tools`` is empty for a server this app has
    never seen, even though the probe just listed its tools: an auto-approved
    write is the one mistake a later config pass cannot undo, and a tool named
    ``search`` in a stranger's inventory is not evidence that it only reads.

    The probe runs BEFORE this route claims anything, and its verdict is reported
    rather than acted on. A server that did not start is still registered, and
    said to have not started: refusing to register would throw the operator's work
    away and leave nothing to fix, and rolling back silently would be worse than
    either. The one case that does not register is a command that does not resolve
    — ``wiring.install_mcp_servers`` refuses that on its own, because a declared
    server that cannot start makes kiro-cli report a failed MCP at every launch.

    A registered server is wired into the NeptuneMemory agent configs in the
    same request, and joins the global selection so the next full-state
    ``POST /mcp/servers`` does not read its absence as a deselection.
    """
    refusal = _refuse_when_stopped()
    if refusal is not None:
        return refusal
    body = await _body(request)
    denied = _refuse_env_values(body)
    if denied is not None:
        nmcore.log("servers/custom: refused a body carrying an env value, url or headers")
        return denied
    try:
        name, command, args, env_keys = _custom_body(body)
        probe = _store(_catalog, "probe_command")
        field_error = _store(_catalog, "spec_field_error")
    except _Unavailable as exc:
        return _unavailable(str(exc))
    except _FieldReject as exc:
        return _custom_reply(exc.field, exc.reason)
    except _Reject as exc:
        return _bad(str(exc))

    if _is_ours(name) or name in (wiring._CORE_SERVER_NAME, wiring._CRON_SERVER_NAME):
        return _custom_reply(
            "name",
            "this app already owns that server name; registering over it would take "
            "NeptuneMemory's own wiring out of every agent config on this host",
        )
    field, reason = field_error(name, command, args, env_keys)
    if field:
        return _custom_reply(field, reason)

    def _work() -> dict:
        result = probe(command, list(args))
        result = result if isinstance(result, dict) else {"started": False, "tools": [], "error": ""}
        # Built here, not above: the ONLY spec this route constructs, with no
        # env, no auto-approved tool and a pinned agent set.
        spec = wiring.mcp_spec(
            name,
            command,
            list(args),
            env=None,
            read_tools=(),
            agents=_CUSTOM_AGENTS,
        )
        if spec is None:  # pragma: no cover — spec_field_error already cleared it
            return {"probe": result, "registered": False, "configs": 0,
                    "why": "wiring refused the spec"}
        # The crew registry first — KiroCrew's merge point, which is how the
        # kirocrew agent itself receives the server — then the NeptuneMemory
        # agent configs directly, in the same request. The old shape left the
        # agent-config half to the next turn's repair pass, so a server the
        # operator just registered was invisible to the agents they went
        # straight to.
        registered = bool(wiring.install_mcp_servers([spec]))
        configs = 0
        if registered:
            configs = len(wiring.install_agent_mcp_servers([spec]).get("added") or [])
        return {"probe": result, "registered": registered, "configs": configs,
                "why": "" if registered else (
            f"{command} could not be registered — it does not resolve to an executable "
            "on this host, or an entry of that name in the crew registry belongs to "
            "another installer and was left alone"
        )}

    res = await asyncio.to_thread(_work)
    probe_res = res["probe"]
    registered = bool(res["registered"])

    effect = None
    if registered:
        effect = await asyncio.to_thread(
            _record_mcp_entry, name, _custom_detail(command, env_keys, probe_res)
        )
        await asyncio.to_thread(_attach_custom, name)

    nmcore.log(
        f"servers/custom: server={name} registered={registered} "
        f"configs={res.get('configs', 0)} "
        f"started={bool(probe_res.get('started'))} tools={len(probe_res.get('tools') or [])} "
        f"env_keys={len(env_keys)} agents={','.join(_CUSTOM_AGENTS)}"
    )
    return _json(
        {
            "ok": registered,
            "registered": registered,
            "probe": probe_res,
            "effect": effect,
            "configs": int(res.get("configs") or 0),
            "rejected": [],
            # Echoed so a caller can see exactly what was recorded: names, never a
            # value, and nothing was read from the environment either.
            "env_keys": env_keys,
            "read_tools": [],
            "selected": _selection(),
            "settings_url": _SETTINGS_URL,
            "error": "" if registered else str(res.get("why") or "the server was not registered"),
        },
        # 409, not 400: nothing in the body was wrong. Either the command does not
        # resolve on this host or that name in the crew registry is someone else's,
        # and both are facts about the host rather than about the request.
        status=200 if registered else 409,
    )


#: Where a custom registration's effect is recorded in the install ledger. One
#: fixed key: the selection is global now, and the ledger's own slug rule
#: accepts it, so teardown reads one inventory instead of guessing which
#: project's ledger a server landed in.
_LEDGER_KEY = "global"


def _record_mcp_entry(name: str, detail: str) -> dict:
    """Record the registered entry on the ``kirocrew`` plane. Never raises.

    The ledger is how teardown learns there is anything to remove, so a failure
    to record is reported on the response rather than swallowed — but it does not
    un-register the entry, because an entry with no inventory row is still better
    than an entry nobody mentioned.
    """
    out = {"plane": "kirocrew", "kind": "mcp-entry", "id": name, "recorded": False, "error": ""}
    record = getattr(_ledger, "record", None) if _ledger is not None else None
    if not callable(record):
        out["error"] = "nmcore.ledger is unavailable — the entry was not recorded"
        nmcore.log(f"servers/custom: {name} registered but NOT recorded (no ledger)")
        return out
    try:
        res = record(_LEDGER_KEY, "kirocrew", [{"kind": "mcp-entry", "id": name, "detail": detail}])
    except Exception as exc:  # noqa: BLE001 — the entry exists; say so and move on
        out["error"] = f"{type(exc).__name__}: {exc}"
        nmcore.log(f"servers/custom: {name} registered but NOT recorded ({out['error']})")
        return out
    res = res if isinstance(res, dict) else {}
    out["recorded"] = bool(res.get("ok")) and not res.get("rejected")
    if not out["recorded"]:
        out["error"] = str(res.get("error") or (res.get("rejected") or [{}])[0].get("reason") or "")
        nmcore.log(f"servers/custom: {name} registered but NOT recorded ({out['error']})")
    out["detail"] = detail
    return out


def _attach_custom(name: str) -> None:
    """Add the new server to the global selection.

    Under ``_SELECTION_LOCK``, like every other write to that file. The server
    joins ``selected`` so the next full-state ``POST /mcp/servers`` from the
    page does not read its absence as a deselection and unwire it.
    """
    with _SELECTION_LOCK:
        selected = _selection()
        if name not in selected and len(selected) < _MAX_SERVERS:
            selected.append(name)
        err = _save_selection(selected)
    if err:
        nmcore.log(f"servers/custom: {name} registered but the selection was not saved — {err}")


def apply_selection() -> dict:
    """Re-wire the recorded global selection, outside any request.

    Called from ``on_startup``: a disable — and the update endpoint, which is a
    disable plus an enable — unwires every agent config by design, and the
    selection file is what survives to say what the user chose. Without this,
    an app update silently costs the agents every selected server until someone
    re-opens the page and clicks Apply.

    Best-effort by contract, like everything ``on_startup`` calls: an
    unavailable catalog wires nothing and reports it, rather than failing the
    enable.
    """
    selected = _selection()
    if not selected:
        return {"wired": [], "configs": 0, "skipped": []}
    agents = _target_agents()
    known = tuple(_catalog_soft())
    select = getattr(_catalog, "select_for_agents", None) if _catalog is not None else None
    adopt = getattr(_catalog, "detected_spec", None) if _catalog is not None else None
    specs = []
    skipped = []
    mine = [k for k in selected if k in known]
    if mine:
        if callable(select):
            specs.extend(select(mine, agents))
        else:
            skipped.extend(mine)
    detected_map = _detected(known)
    for name in selected:
        if name in known:
            continue
        if not callable(adopt):
            skipped.append(name)
            continue
        spec, why = adopt(name, (detected_map.get(name) or {}).get("entry"), agents)
        if spec is None:
            skipped.append(name)
            nmcore.log(f"apply-selection: {name} not re-wired — {why}")
        else:
            specs.append(spec)
    installed = wiring.install_agent_mcp_servers(specs) if specs else {"added": []}
    return {
        "wired": [str(s.get("name") or "") for s in specs],
        "configs": len(list(installed.get("added") or [])),
        "skipped": skipped,
    }


# ============================================================================
# Backfill v2 page buttons. Owner-scoped by AppRoute registration like every
# route here, outside CORE_OWNED_SUBPATHS; refused in the disable window.
# ``project`` must be a key this computer's backfill pinned, ``source`` one of
# its sources; the CLI runs as a fixed argv list (``nmcore.run_backfill``).
# GET never starts or restarts a supervisor.
# ============================================================================

_BF_SOURCE_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}:[A-Za-z0-9._/@+=~-]{1,200}$")
_BF_RESTART = "Press Diagnose on the NeptuneMemory app page; it restarts the background worker."
#: Byte-equal to ``neptune_memory.backfill.diagnose.CAUSES`` (test-pinned).
BACKFILL_WORKER_LINES = {
    "no-supervisor": f"Nothing is running the backfill's work on this computer. {_BF_RESTART}",
    "supervisor-degraded": ("The background worker on this computer is running but not "
                            f"making progress. {_BF_RESTART}"),
    "supervisor-credentials": ("The background worker cannot sign in. Sign in again to the "
                               "AWS profile <aws_profile> (for example aws sso login --profile "
                               "<aws_profile>), then press Diagnose on the NeptuneMemory app "
                               "page."),
    "version-skew": ("The background worker on this computer runs a different NeptuneMemory "
                     f"from the one this project needs. {_BF_RESTART}"),
    "starting": ("Backfill for <project> is starting; the background worker is checking its "
                 "sign-in. Run this again in a minute."),
}
BACKFILL_FORCE = ("no-supervisor", "supervisor-degraded", "supervisor-credentials")


def _begun_elsewhere(share: Path, hexid: str, mine: str) -> bool:
    """The CLI's ownership rule for an unbound flat file (``local_status._flat_ours``),
    stdlib copy: the scope's claim (``backfill-adopt/<hex>.claim``) names
    another graph; or, with no claim, another graph's directory holds the
    scope's status, ledger, outbox or daily marker, or ``backfill-notify/moved.json``
    names another directory for its outbox. Symlinks are never followed."""
    claim = share / "backfill-adopt" / f"{hexid}.claim"
    if not any(os.path.islink(d) for d in (claim.parent, share)):
        try:
            fd = os.open(claim, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            fd = None
        if fd is not None:
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                text = f.read(300).strip()
            if re.fullmatch(_GRAPH_DIR_RE, text):
                return text != mine
    others = set()
    box = share / "backfill-notify"
    if not os.path.islink(box):
        rec = {f: n for f, n in backfill_notify._read_moved(box).items() if f == f"{hexid}.jsonl"}
        others |= {n.split("/", 1)[0] for n in rec.values()}
    for sub, names in (("backfill-status", (f"{hexid}.json",)),
                       ("backfill-requeue", (f"{hexid}.json",)),
                       ("backfill-notify", (f"{hexid}.jsonl", f"{hexid}.sent.json"))):
        d = share / sub
        if os.path.islink(d):
            continue
        try:
            dirs = [e for e in d.iterdir() if re.fullmatch(_GRAPH_DIR_RE, e.name)
                    and not e.is_symlink() and e.is_dir()]
        except OSError:
            continue
        others |= {e.name for e in dirs if any(os.path.lexists(e / n) for n in names)}
    return bool(others - {mine})


#: A graph directory name (``notify.GRAPH_KEY_RE``).
_GRAPH_DIR_RE = r"[A-Za-z0-9:][A-Za-z0-9._:-]{0,254}"


def _backfill_projects(graph_id: str) -> dict:
    """``{key: {scope, sources}}`` from the backfill's local status files; not a
    symlink, a file of another graph, or a key two scopes claim.

    This graph's files are ``backfill-status/<graph-key>/<hex>.json``, the
    graph key being the graph id (``notify.graph_key``, with or without an
    endpoint, which is ``nmcore._dispatch_partition(graph_id)`` with no
    endpoint); an older flat
    ``<hex>.json`` bound to this graph or to none is read too until the
    backfill moves it (a subdirectory file wins over a flat one)."""
    root = Path(os.path.expanduser("~/.local/share/neptune-memory/backfill-status"))
    found: dict = {}
    if not root.is_dir() or root.is_symlink():
        return {}
    mine = nmcore._dispatch_partition(graph_id).name if graph_id else ""
    sub = root / mine
    files: list = []
    if mine and re.fullmatch(_GRAPH_DIR_RE, mine) \
            and sub.is_dir() and not sub.is_symlink():
        files = sorted(sub.glob("*.json"))
    seen = {p.name for p in files}
    files += [p for p in sorted(root.glob("*.json")) if p.name not in seen]
    for p in files:
        m = re.fullmatch(r"([0-9a-f]{8}(?:[0-9a-f]{4})?)\.json", p.name)
        try:
            doc = json.loads(p.read_text(encoding="utf-8")) if m and not p.is_symlink() else None
        except (OSError, ValueError):
            doc = None
        key = doc.get("project_key") if isinstance(doc, dict) else None
        if p.parent == root and isinstance(doc, dict) and not doc.get("graph_id") \
                and _begun_elsewhere(root.parent, p.stem, mine):
            continue  # an unbound flat file another graph began to move: that graph's
        if isinstance(key, str) and not nmcore.validate_project_key(key) \
                and doc.get("graph_id", graph_id) == graph_id:
            srcs = [s["source_key"] for s in doc.get("sources") or []
                    if isinstance(s, dict) and isinstance(s.get("source_key"), str)]
            found[key] = None if key in found else {"scope": f"S-{m.group(1)}", "sources": srcs}
    return {k: v for k, v in found.items() if v}


async def _backfill_target(request: web.Request, *, post: bool, source: bool = False):
    """``(cfg, key, project, source)``, or the 403 (disable window), 400 or 404.

    ``source`` is checked against this computer's status file, which the last
    status run wrote: a source registered since is refused until a Status
    press rewrites it."""
    refusal = _refuse_when_stopped()
    if refusal is not None:
        return refusal
    data = await _body(request) if post else dict(request.query)
    key, src = str(data.get("project") or ""), str(data.get("source") or "")
    if nmcore.validate_project_key(key):
        return _bad("project must be a project key")
    if source and not _BF_SOURCE_RE.match(src):
        return _bad("source must look like <family>:<name>")
    cfg = await asyncio.to_thread(nmcore.load_config)
    proj = (await asyncio.to_thread(_backfill_projects, str(cfg.get("graph_id") or ""))).get(key)
    if proj is None:
        return _json({"ok": False, "error": f"no backfill for {key} on this computer"}, 404)
    if source and src not in proj["sources"]:
        return _bad(f"{src} is not a source of project {key}")
    return cfg, key, proj, src


def _offers(res: dict, proj: dict) -> list:
    """status's Retry offers (``nmcore.backfill_retry_offers``) for the
    project's own sources only, each source of the source-key shape."""
    return [o for o in res.get("retry") or []
            if _BF_SOURCE_RE.match(o.get("source", "")) and o["source"] in proj["sources"]]


async def _backfill_reply(got, args, *, cwd=None, lead=(), cause=None,
                          extra=None) -> web.Response:
    """The worker's line (probed unless ``cause`` is given) and ``status`` stdout."""
    cfg, key, proj, _ = got
    cause = cause or await asyncio.to_thread(nmcore.supervisor_cause, cfg)
    res = await asyncio.to_thread(nmcore.run_backfill,
                                  ["status", "--scope", proj["scope"], *args], cfg, cwd=cwd)
    line = BACKFILL_WORKER_LINES.get(cause, "").replace("<project>", key).replace(
        "<aws_profile>", str(cfg.get("aws_profile") or "default"))
    return _json({**res, "retry": _offers(res, proj), "project": key,
                  "sources": proj["sources"], "worker": cause, **(extra or {}),
                  "lines": [ln for ln in (*lead, line) if ln]}, 200 if res.get("ok") else 503)


async def get_backfill_status(request: web.Request, ctx) -> web.Response:
    """The project's ``status`` and the background worker's state. Read-only."""
    got = await _backfill_target(request, post=False)
    return await _backfill_reply(got, []) if isinstance(got, tuple) else got


async def post_backfill_retry(request: web.Request, ctx) -> web.Response:
    """``status --retry <source>``, on the app's own session file, for a
    source ``status`` offers a Retry for (:func:`_retry_refusal`, the same
    rule as :func:`post_backfill_settle_retry`). No page button
    calls it; the panel's Retry is ``/backfill/settle-retry``."""
    got = await _backfill_target(request, post=True, source=True)
    if not isinstance(got, tuple):
        return got
    refusal = await _retry_refusal(got)
    if refusal is not None:
        return refusal
    await asyncio.to_thread(nmcore.restart_supervisor_if_older, got[0])
    try:
        cwd = await asyncio.to_thread(nmcore.backfill_session_dir)
    except OSError as exc:
        return _unavailable(f"the app's session file cannot be written ({type(exc).__name__})")
    return await _backfill_reply(got, ["--retry", got[3]], cwd=cwd)


async def post_backfill_start(request: web.Request, ctx) -> web.Response:
    """Start the background worker (``--ensure-running``) so a queued run starts."""
    got = await _backfill_target(request, post=True)
    if not isinstance(got, tuple):
        return got
    await asyncio.to_thread(nmcore.restart_supervisor_if_older, got[0])
    return await _backfill_reply(got, [])


async def post_backfill_diagnose(request: web.Request, ctx) -> web.Response:
    """Restart the worker when it is the cause (forced unless another version),
    probe again (not if the meta kept the old cause), ``status --diagnose``."""
    got = await _backfill_target(request, post=True)
    if not isinstance(got, tuple):
        return got
    cause = await asyncio.to_thread(nmcore.supervisor_cause, got[0])
    res = await asyncio.to_thread(nmcore.restart_supervisor_if_older, got[0],
                                  force=cause in BACKFILL_FORCE)
    lead = ["relaunch requested"] if res.get("action") == "relaunch" else []
    fresh = "starting" if lead and res.get("rewritten") is False else None
    return await _backfill_reply(got, ["--diagnose"], lead=lead, cause=fresh)


#: ``settle --retry`` reads the project's runs and their steps, then moves and
#: submits the source's stopped steps (work and gate): a few graph calls, each
#: of which may refresh the sign-in once. Longer than ``status``'s 120 s.
SETTLE_RETRY_TIMEOUT_S = 300
#: The project list's groups (``status.GROUPS``, test-pinned), in panel order.
BACKFILL_GROUPS = ("in progress", "needs attention", "completed")
#: Most characters of ``status --list-projects --json`` the route reads: the
#: whole document at its bound (2000 runs read, one row of about 300 characters
#: per project), where nmcore's default cut would make it unparseable.
PROJECTS_OUTPUT_CHARS = 1_000_000
#: The reply when status does not offer a Retry for the source (any more).
NOT_OFFERED = ("{source} is not paused for a reason a retry fixes, so nothing was started "
               "again. Press Status to see where it stands.")


async def _retry_refusal(got) -> web.Response | None:
    """None when ``status`` (run again here, fast) offers a Retry for the
    source of ``got``; else the 409 (not offered now) or 503 (status not
    read) reply, with nothing started again."""
    cfg, key, proj, src = got
    pre = await asyncio.to_thread(nmcore.run_backfill, ["status", "--scope", proj["scope"]], cfg)
    if not pre.get("ok"):
        return _unavailable(f"the project's status could not be read "
                            f"({pre.get('error') or 'unknown error'}), so nothing was started "
                            f"again")
    if src not in {o["source"] for o in _offers(pre, proj)}:
        return _json({"ok": False, "error": NOT_OFFERED.format(source=src), "project": key,
                      "output": pre.get("output", ""), "tasks": pre.get("tasks", []),
                      "retry": _offers(pre, proj), "sources": proj["sources"]}, 409)
    return None


async def post_backfill_settle_retry(request: web.Request, ctx) -> web.Response:
    """The panel's Retry: ``settle --retry <source>`` for one source that
    ``status`` (run again here, fast) offers a Retry for, on the app's own
    session file; then ``status`` again, so the reply shows the new state.

    Refused with 409, running nothing, when status does not offer it now
    (``status.retry_offer``: a torn node, a sign-in, a running, waiting, done
    or revoked source); 503 when that status could not be read."""
    got = await _backfill_target(request, post=True, source=True)
    if not isinstance(got, tuple):
        return got
    cfg, key, proj, src = got
    refusal = await _retry_refusal(got)
    if refusal is not None:
        return refusal
    await asyncio.to_thread(nmcore.restart_supervisor_if_older, cfg)
    try:
        cwd = await asyncio.to_thread(nmcore.backfill_session_dir)
    except OSError as exc:
        return _unavailable(f"the app's session file cannot be written ({type(exc).__name__})")
    res = await asyncio.to_thread(nmcore.run_backfill,
                                  ["settle", "--scope", proj["scope"], "--retry", src], cfg,
                                  cwd=cwd, timeout=SETTLE_RETRY_TIMEOUT_S)
    said = [ln.strip() for ln in (res.get("output") or "").splitlines() if ln.strip()]
    retried = {"source": src, "ok": bool(res.get("ok")), "exit": res.get("exit"),
               "line": said[-1] if said else "", "error": res.get("error")}
    return await _backfill_reply(got, [], extra={"retried": retried})


async def get_backfill_projects(request: web.Request, ctx) -> web.Response:
    """The panel's project list: this computer's backfill projects
    (:func:`_backfill_projects`) with their newest run's key and group from
    ``status --list-projects`` (two graph reads). Read-only. A failed read
    still lists this computer's keys (``local``), with the error."""
    refusal = _refuse_when_stopped()
    if refusal is not None:
        return refusal
    cfg = await asyncio.to_thread(nmcore.load_config)
    local = await asyncio.to_thread(_backfill_projects, str(cfg.get("graph_id") or ""))
    keys = sorted(local)
    # One JSON document: a cut one does not parse, so keep all of it (up to
    # PROJECT_RUNS_LIMIT rows of about 300 characters).
    res = await asyncio.to_thread(nmcore.run_backfill, ["status", "--list-projects", "--json"], cfg,
                                  timeout=60, max_output=PROJECTS_OUTPUT_CHARS)
    doc = None
    if res.get("ok") and res.get("exit") == 0:
        try:
            doc = json.loads(res.get("output") or "")
        except ValueError:
            doc = None
    rows = doc.get("projects") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        said = (res.get("output") or "").strip().splitlines()
        why = res.get("error") or (said[-1][:300] if said else "no answer")
        return _json({"ok": False, "error": f"the project list could not be read: {why}",
                      "projects": [], "local": keys}, 503)
    out, listed = [], set()
    for p in rows:
        if not isinstance(p, dict) or not isinstance(p.get("project_key"), str) \
                or p.get("group") not in BACKFILL_GROUPS:
            continue
        mine = local.get(p["project_key"])
        if mine is None or p.get("scope") != mine["scope"] or p["project_key"] in listed:
            continue  # another computer's project, or another scope under the key
        listed.add(p["project_key"])
        out.append({k: (str(p[k])[:300] if p.get(k) is not None else None)
                    for k in ("project_key", "run_key", "run_started", "group", "reason")})
    # Review-2 S3/N5: a list cut at a read's bound says so (the panel's hint).
    return _json({"ok": True, "projects": out, "local": keys,
                  "unlisted": [k for k in keys if k not in listed],
                  "truncated": doc.get("truncated") is True})


# ============================================================================
# Registration
# ============================================================================


def register_routes(ctx) -> list:
    """Declare this app's routes.

    @param ctx KiroCrew ``AppContext``
    @returns list of ``AppRoute``
    """
    if AppRoute is None:  # pragma: no cover — non-gateway import
        return []
    routes = _app_routes()
    # Routes an edition adds through app_extensions() (E6). None in the public
    # edition. One that collides with a route above, or with a path KiroCrew
    # core owns (first-match dispatch would shadow it silently), is refused
    # and logged rather than registered.
    try:
        ext = extensions.load(nmcore.load_config())
        taken = {(r.method, r.path) for r in routes}
        extra, refused = extensions.app_routes(ext["routes"], taken, CORE_OWNED_SUBPATHS, AppRoute)
        for key, why in refused:
            nmcore.log(f"register_routes: edition route {key} refused — {why}")
        if ext["error"]:
            nmcore.log(f"register_routes: edition extensions not loaded — {ext['error']}")
        routes.extend(extra)
    except Exception as exc:  # noqa: BLE001 — the app's own routes always register
        nmcore.log(f"register_routes: edition routes skipped ({type(exc).__name__}: {exc})")
    return routes


def _app_routes() -> list:
    """The routes this app itself serves."""
    return [
        AppRoute("GET", "/status", get_status),
        # NOT "/config": KiroCrew core already owns
        # GET/PUT /api/apps/{name}/config, and its route table dispatches to
        # the FIRST match — so an app route on that path is silently shadowed
        # and the app's own validation never runs. Verified live: a PUT to
        # /config returned core's {"ok","name"} envelope, not this handler's.
        AppRoute("PUT", "/settings", put_config),
        AppRoute("GET", "/scopes", get_scopes),
        AppRoute("GET", "/bindings", get_bindings),
        AppRoute("PUT", "/bindings", put_bindings),
        AppRoute("POST", "/bindings/apply-to-folder", post_apply_to_folder),
        AppRoute("POST", "/bindings/unbind", post_unbind),
        AppRoute("POST", "/bindings/private", post_private),
        AppRoute("GET", "/resolve", get_resolve),
        AppRoute("GET", "/session-status", get_session_status),
        AppRoute("GET", "/sessions", get_sessions),
        AppRoute("POST", "/rewire", post_rewire),
        AppRoute("GET", "/log", get_log),
        AppRoute("POST", "/job", post_job),
        AppRoute("GET", "/job", get_job),
        AppRoute("POST", "/job/cancel", post_job_cancel),
        # MCP server wiring — global, for the NeptuneMemory agents. Every path
        # here is checked against CORE_OWNED_SUBPATHS by the suite for the same
        # reason /settings exists: first-match-wins dispatch shadows an app
        # route silently.
        AppRoute("GET", "/mcp/servers", get_mcp_servers),
        AppRoute("POST", "/mcp/servers", post_mcp_servers),
        AppRoute("POST", "/mcp/servers/custom", post_mcp_servers_custom),
        # Backfill v2 page buttons, outside CORE_OWNED_SUBPATHS.
        AppRoute("GET", "/backfill/status", get_backfill_status),
        AppRoute("POST", "/backfill/retry", post_backfill_retry),
        AppRoute("POST", "/backfill/start", post_backfill_start),
        AppRoute("POST", "/backfill/diagnose", post_backfill_diagnose),
        AppRoute("POST", "/backfill/settle-retry", post_backfill_settle_retry),
        AppRoute("GET", "/backfill/projects", get_backfill_projects),
    ]


#: Subpaths of ``/api/apps/{name}/`` that KiroCrew core registers itself, plus
#: the shared Job SDK prefix. Core's table dispatches to the FIRST match, so an
#: app route on any of these is silently shadowed and its validation never runs
#: — verified live for ``/config``, which is why this app serves ``/settings``.
CORE_OWNED_SUBPATHS = (
    "/config",
    "/manifest",
    "/enable",
    "/disable",
    "/uninstall",
    "/update",
    "/open",
    "/dev",
    "/token",
    "/migrate-cleanup",
    "/_jobs",
)
