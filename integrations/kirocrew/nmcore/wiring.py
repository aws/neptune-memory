# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Gateway-side wiring: KiroCrew hook store + MCP registry.

This module owns every write the app makes into KiroCrew's own config files.
Two invariants:

* **Idempotent** — enabling the app twice leaves exactly one hook per event
  and one MCP entry.
* **Surgical** — removal only ever touches entries this app created, matched
  by the ``_HOOK_NAME_PREFIX`` / ``_MCP_SERVER_NAME`` markers. A user's own
  hooks and MCP servers in the same files are preserved byte-for-byte.

Runs inside the gateway process, so importing ``kiro_crew`` here is fine —
unlike ``nmcore`` and ``bin/*``, which execute in scrubbed subprocesses.

@module nmcore.wiring
"""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from pathlib import Path

_HOOK_NAME_PREFIX = "NeptuneMemory · "
_MCP_SERVER_NAME = "neptune-memory"
_MCP_TOOL_REF = f"@{_MCP_SERVER_NAME}"

#: Basename that identifies the scope shim inside an entry's ``args``. The
#: shim's own path moves between checkouts, so ownership is matched on the
#: filename, never on the full path.
_SHIM_MARKER = "nm-kirocrew-mcp-shim"

#: The outer bound KiroCrew enforces on the whole hook process. It MUST
#: exceed the largest schema-legal inner CLI timeout, or a config the
#: settings page itself accepts gets the Stop hook killed mid-capture — the
#: spool is already consumed at that point, so the episode is silently lost.
#: The ceilings: ``capture_timeout_ms`` maxes at 30s and ``context_timeout_ms``
#: at 10s (app.json configSchema, mirrored in routes._INT_BOUNDS); 45s covers
#: the worst single hook with margin. A test pins the inequality.
_HOOK_TIMEOUT_SECS = 45
#: Budget for the per-tool-call spool hooks (see install_hooks).
_TOOL_HOOK_TIMEOUT_SECS = 5


#: Single source of truth for "which KiroCrew instance loaded us". Re-exported
#: rather than redefined: two resolvers drifted apart once already, and the
#: consequence was a dev instance writing into the production config.
from . import (  # noqa: E402,F401  (re-export)
    data_dir,
    log,
    kirocrew_config_dir,
    read_json,
    write_json,
)
from . import SANDBOX_PASSTHROUGH_ENV as _SANDBOX_PASSTHROUGH_ENV  # noqa: E402
from . import passthrough_env as _passthrough_env  # noqa: E402


@contextlib.contextmanager
def quiet_logs():
    """Silence this module's log lines for the duration of the block.

    For the per-turn repair on an unbound turn: the repair still runs (it is
    instance-wide self-heal), but a failure it cannot fix — e.g. a sandbox that
    denies writes to ``~/.kiro/agents`` — is reported only on bound turns
    instead of on every turn of every chat. Swaps the module global that every
    ``log(...)`` call here resolves, so it is process-local and not thread-safe;
    callers are short-lived hook subprocesses.
    """
    global log
    saved = log
    log = lambda _msg: None  # noqa: E731
    try:
        yield
    finally:
        log = saved

def _read(path: Path, default: dict) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else dict(default)
    except (OSError, json.JSONDecodeError, ValueError):
        return dict(default)


def _write(path: Path, payload: dict) -> bool:
    """Atomic 0600 write.

    Owner-only is not caution: every file this writes is secret-bearing by
    construction — an MCP spec's ``env`` values and a remote server's ``headers``
    carry credentials, and KiroCrew writes the same files with
    ``restrict_to_owner=True``. Omitting the mode left ~/.kiro/crew/mcp.json at
    0644 whenever we wrote it last, silently relaxing the host's own invariant.

    The temp name is per-CALL unique (mkstemp), not per-process: the gateway is
    one long-lived process serving concurrent worker threads, and both
    ``POST /mcp/servers`` routes reach this writer outside _SELECTION_LOCK — a
    PID-derived temp path let two threads truncate each other's in-progress
    write and race os.replace, tearing the very config this module tries
    hardest to keep whole. Same pattern as ``nmcore.write_json``.
    """
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".",
                                   suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except OSError as e:
        # Diagnostic: this writer runs in the long-lived gateway serving
        # concurrent worker threads, where a swallowed OSError surfaces only
        # as an opaque "N config write(s) failed" count with no cause. Log the
        # errno, the target, and the temp path so the real failure (permission,
        # ENOENT on a torn temp, a racing os.replace) is visible in the log.
        log(f"agent-mcp: _write failed for {path}: "
            f"errno={e.errno} {type(e).__name__}: {e} (tmp={tmp})")
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


#: Thread half of the RMW guard. Reentrant so a public entry point may call
#: another without deadlocking; the flock below is taken once per thread.
_RMW_THREAD_LOCK = threading.RLock()
_RMW_STATE = threading.local()


@contextlib.contextmanager
def _wiring_lock():
    """Serialize every read-modify-write this module performs.

    mkstemp + os.replace makes each single write atomic, but the operations
    here are read → merge → write over shared files (the crew ``mcp.json``,
    the ``mcp-servers.json`` inventory, the agent configs, the repair stamp),
    and two concurrent writers each reading the same snapshot silently drop
    each other's entries — a lost inventory row is permanent, because
    ``_removal_specs`` for an unrecorded name yields a spec ownership can
    never match and teardown leaves the entry behind forever.

    Both halves matter, same as ``ledger._file_lock``: the gateway serves
    concurrent worker threads (both ``POST /mcp/servers`` routes reach these
    writers outside ``_SELECTION_LOCK``), and the per-turn hook's
    ``repair_agent_mcp`` reaches them from a SUBPROCESS no in-gateway lock can
    cover. The lock lives on its own file — never on a file ``os.replace``
    swaps the inode of, because a lock on a replaced inode guards nothing.
    """
    with _RMW_THREAD_LOCK:
        depth = getattr(_RMW_STATE, "depth", 0)
        if depth == 0:
            lock_path = data_dir() / ".wiring.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                os.close(fd)
                raise
            _RMW_STATE.fd = fd
        _RMW_STATE.depth = depth + 1
        try:
            yield
        finally:
            _RMW_STATE.depth -= 1
            if _RMW_STATE.depth == 0:
                fd = _RMW_STATE.fd
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)


# ============================================================================
# Script hooks (~/.kiro/crew/hooks.json)
# ============================================================================


#: The public ScriptHookStore API the live swap uses (present on KiroCrew
#: 0.8.0.6 and 0.8.0.9). The app declares no minKiroCrewVersion on purpose
#: (it runs on 0.6/0.7 hosts, see test_manifest), so an older store without
#: it is feature-detected and driven the pre-API way instead.
_STORE_API = ("list_all", "create", "delete")

#: Why the last install/remove left our hooks in a state health should report
#: ("" when it did not). Read by backend.hooks after on_startup's install.
LAST_HOOK_ISSUE = ""


class _NoStoreAPI:
    """In-gateway, but the store lacks the public API (an older KiroCrew).

    ``store`` is the live store when there is one (driven the legacy way:
    write hooks.json, then reload the store's ``_hooks`` from it), else None
    (no store getter at all: hooks.json is read at the next gateway start).
    """

    def __init__(self, why: str, store=None):
        self.why = why
        self.store = store


def _live_hook_store():
    """The gateway's in-memory ScriptHookStore, None outside the gateway, or a
    :class:`_NoStoreAPI` sentinel in a gateway too old to drive.

    The import fails by design in a hook subprocess, the MCP shim and the
    uninstall script, where ``kiro_crew`` is not importable: only then is
    hooks.json written directly. In-gateway a file write is never a fallback,
    because the live store saves its in-memory set back over the file.
    """
    try:
        import kiro_crew.hooks as _kc_hooks  # noqa: PLC0415
    except Exception:  # pragma: no cover — not in-gateway
        return None
    getter = getattr(_kc_hooks, "get_global_hook_store", None)
    if getter is None:
        return _NoStoreAPI("kiro_crew.hooks has no get_global_hook_store")
    try:
        store = getter()
    except Exception as exc:  # noqa: BLE001
        return _NoStoreAPI(f"get_global_hook_store failed: {exc}")
    if store is None:
        return None  # kiro_crew importable but no gateway store (CLI/tests)
    missing = [m for m in _STORE_API if not callable(getattr(store, m, None))]
    if missing:
        return _NoStoreAPI(f"ScriptHookStore lacks {', '.join(missing)}", store)
    return store


def _legacy_reload(store) -> bool:
    """Pre-API KiroCrew: reload the store's in-memory hooks from hooks.json.

    The path this app used before the public API existed. It can race the
    store's own save-after-fire, which is why the public API is preferred
    whenever it is present.
    """
    try:
        from kiro_crew.hooks import ScriptHook  # noqa: PLC0415
        doc = _read(kirocrew_config_dir() / "hooks.json", {"hooks": []})
        raw = doc.get("hooks")
        if not isinstance(raw, list):
            return False
        live = {}
        for h in raw:
            if isinstance(h, dict):
                hook = ScriptHook.from_dict(h)
                if hook.id:
                    live[hook.id] = hook
        store._hooks = live
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"wiring: legacy live-store reload failed: {exc}")
        return False


def _legacy_install(legacy: "_NoStoreAPI", write) -> bool:
    """Apply a hooks.json edit on a KiroCrew without the public store API."""
    global LAST_HOOK_ISSUE
    if not write():
        return False
    if legacy.store is None:
        LAST_HOOK_ISSUE = (f"older KiroCrew ({legacy.why}): hooks take effect "
                           "at the next gateway start")
    elif not _legacy_reload(legacy.store):
        LAST_HOOK_ISSUE = (f"older KiroCrew ({legacy.why}): hooks.json written "
                           "but the live store was not reloaded; restart the "
                           "gateway")
    else:
        log(f"wiring: older KiroCrew ({legacy.why}); used the legacy reload")
    return True


def _is_ours(name: object) -> bool:
    return str(name or "").startswith(_HOOK_NAME_PREFIX)


def _replace_ours_in_store(store, entries: list[dict]) -> bool:
    """Swap this app's hooks in the live store through its PUBLIC API.

    ``list_all`` / ``delete`` / ``create`` are what the dashboard's own hook
    handlers use: each takes the store's mutex, validates, persists hooks.json
    and rolls back on a failed write. Writing the file and then replacing the
    store's private ``_hooks`` instead races the store's own save-after-fire
    (which writes its in-memory set back over the file) and skips validation.

    The swap is all-or-nothing: every new hook is created BEFORE any old one
    is deleted, and a failed create deletes the ones this call made. The old
    generation therefore survives any failure, in memory and in the file the
    store persists (a hooks.json written here would be overwritten by the
    store's next save, so it cannot be the recovery path). Both generations
    coexist for the few milliseconds between the creates and the deletes, and
    a crash in that window persists both until the next install (which
    removes every hook with our prefix). An event fired then reaches both
    generations with the same payload; ``bin/nm-kirocrew-hook`` claims each
    event once (``nmcore.claim_hook_event``) and the Stop half claims the
    spools atomically, so the duplicate exits without effect.

    Lock order: this runs under ``_wiring_lock`` (a flock) and calls the
    store, which takes its own mutex. KiroCrew's ``fire`` snapshots the hook
    list and runs hook subprocesses WITHOUT holding that mutex (it is taken
    afterwards, off-loop, only to persist run stats), so a hook subprocess
    that waits on ``_wiring_lock`` never holds up a store call made here.

    @returns True when every new hook was created and every old one removed;
        False leaves the store's previous set of our hooks in place. A failed
        delete of an old hook still returns True (the new generation is in)
        but records ``LAST_HOOK_ISSUE`` so health reports the duplicates.
    """
    global LAST_HOOK_ISSUE
    try:
        old_ids = [h.id for h in list(store.list_all())
                   if _is_ours(getattr(h, "name", ""))]
    except Exception as exc:  # noqa: BLE001
        log(f"wiring: live hook store list failed: {exc}")
        return False
    created: list[str] = []
    try:
        for entry in entries:
            created.append(store.create(dict(entry)).id)
    except Exception as exc:  # noqa: BLE001
        log(f"wiring: live hook store create failed, rolling back: {exc}")
        for hook_id in created:
            try:
                store.delete(hook_id)
            except Exception as rb_exc:  # noqa: BLE001
                log(f"wiring: rollback of hook {hook_id} failed: {rb_exc}")
        return False
    stale = []
    for hook_id in old_ids:
        try:
            if store.delete(hook_id) is False:
                stale.append(hook_id)
        except Exception as exc:  # noqa: BLE001
            log(f"wiring: removing previous hook {hook_id} failed: {exc}")
            stale.append(hook_id)
    if stale:
        # The new generation is fully in; each stale old hook fires too
        # until the next install removes it. Say so instead of returning a
        # silent success.
        LAST_HOOK_ISSUE = (f"{len(stale)} previous-generation hook(s) could not "
                           "be removed, so their events fire twice until the "
                           "next Re-wire")
    return True


def hook_counts() -> dict[str, int] | None:
    """How many of our hooks each event has (expected exactly 1 per event).

    Reads the live store in-gateway, else hooks.json. ``None`` when neither
    can be read.
    """
    store = _live_hook_store()
    try:
        if store is not None and not isinstance(store, _NoStoreAPI):
            hooks = [{"name": getattr(h, "name", ""), "event": getattr(h, "event", "")}
                     for h in list(store.list_all())]
        else:
            doc = _read(kirocrew_config_dir() / "hooks.json", {"hooks": []})
            hooks = [h for h in (doc.get("hooks") or []) if isinstance(h, dict)]
    except Exception:  # noqa: BLE001
        return None
    counts: dict[str, int] = {}
    for h in hooks:
        if _is_ours(h.get("name")):
            ev = str(h.get("event") or "")
            counts[ev] = counts.get(ev, 0) + 1
    return counts


#: The events install_hooks registers, one hook each.
HOOK_EVENTS = ("UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse")


def _write_hooks_file(entries: list[dict]) -> bool:
    """Replace this app's hooks in hooks.json directly (no live store)."""
    path = kirocrew_config_dir() / "hooks.json"
    doc = _read(path, {"hooks": []})
    hooks = doc.get("hooks")
    if not isinstance(hooks, list):
        hooks = []
    kept = [h for h in hooks if not (isinstance(h, dict) and _is_ours(h.get("name")))]
    doc["hooks"] = kept + entries
    return _write(path, doc)


def _hook_entries(hook_script: Path, data_dir: Path) -> list[dict]:
    # One generation id per install: during a swap (or after a crash in it)
    # two generations fire for one event, and the hook script handles each
    # event once per payload across generations (nmcore.claim_hook_event).
    gen = uuid.uuid4().hex[:12]
    prefix = (
        f"NM_KIROCREW_DATA_DIR={_shq(str(data_dir))} "
        f"NM_KIROCREW_HOOK_GEN={gen} "
        f"AWS_EC2_METADATA_DISABLED=true "
        f"{_shq(_python())} {_shq(str(hook_script))}"
    )
    # (label, event, timeout). The tool hooks run on every tool call and
    # only append to a local spool, so they get a short budget: a stuck one
    # must not stall the tool (KiroCrew awaits PreToolUse hooks).
    specs = [
        ("context injection", "UserPromptSubmit", _HOOK_TIMEOUT_SECS),
        ("episode capture", "Stop", _HOOK_TIMEOUT_SECS),
        ("tool capture (pre)", "PreToolUse", _TOOL_HOOK_TIMEOUT_SECS),
        ("tool capture (post)", "PostToolUse", _TOOL_HOOK_TIMEOUT_SECS),
    ]
    return [
        {
            "id": uuid.uuid4().hex[:8],
            "name": f"{_HOOK_NAME_PREFIX}{label}",
            "event": event,
            "matcher": "",
            "command": prefix,
            "timeout": timeout,
            "enabled": True,
        }
        for label, event, timeout in specs
    ]


def install_hooks(hook_script: Path, data_dir: Path) -> list[str]:
    """Register the UserPromptSubmit, Stop and Pre/PostToolUse script hooks.

    The command is built as a shell string because KiroCrew runs script hooks
    through ``/bin/sh -c`` — which is also why the data-dir handoff can ride
    an env prefix here. (The ``agent.kiro_hooks`` path, by contrast, validates
    commands against a no-metacharacter allowlist and would reject this form.)

    In-gateway the hooks go through the live ScriptHookStore's public API,
    which also persists hooks.json — so they take effect immediately, with no
    gateway restart. Outside the gateway (CLI, tests) hooks.json is written
    directly and is read at the next gateway start. Any previous generation of
    our hooks is replaced, which keeps re-enable/upgrade idempotent; in-gateway
    the swap is all-or-nothing (see ``_replace_ours_in_store``), and a failed
    swap writes no hooks.json and leaves the previous generation in place.

    @param hook_script Absolute path to ``bin/nm-kirocrew-hook``
    @param data_dir The app's data dir, passed so the subprocess can find its
        bindings without depending on KiroCrew's own path resolution
    @returns Names of the hooks installed; empty on failure
    """
    entries = _hook_entries(hook_script, data_dir)
    names = [e["name"] for e in entries]
    # The swap is a read-modify-write on the shared store (list our ids,
    # create, delete those ids). Two concurrent installs (an enable racing a
    # reconcile tick) would each snapshot the same old generation, each add
    # four hooks, and each delete only the old ones — leaving eight. Serialize
    # it like every other RMW in this module.
    global LAST_HOOK_ISSUE
    with _wiring_lock():
        LAST_HOOK_ISSUE = ""
        store = _live_hook_store()
        if isinstance(store, _NoStoreAPI):
            # Feature-detected older KiroCrew: keep working the pre-API way
            # rather than silently installing nothing.
            ok = _legacy_install(store, lambda: _write_hooks_file(entries))
            return names if ok else []
        if store is not None:
            if _replace_ours_in_store(store, entries):
                return names
            # The previous generation is still in place (the swap rolled
            # back). Writing hooks.json here would be pointless: the live
            # store persists its own in-memory set over it on its next save.
            LAST_HOOK_ISSUE = LAST_HOOK_ISSUE or (
                "script hooks not registered in the live store; any previous "
                "generation of our hooks is kept (a first install has none). "
                "See nm-kirocrew.log, then Re-wire")
            return []
        return names if _write_hooks_file(entries) else []


def remove_hooks() -> int:
    """Remove this app's script hooks, leaving every other hook untouched.

    Serialized with :func:`install_hooks` under ``_wiring_lock`` so a removal
    cannot interleave with a swap.

    @returns Number of hooks removed
    """
    with _wiring_lock():
        return _remove_hooks_locked()


def _remove_hooks_locked() -> int:
    global LAST_HOOK_ISSUE
    LAST_HOOK_ISSUE = ""
    store = _live_hook_store()
    if isinstance(store, _NoStoreAPI):
        removed = [0]

        def _strip() -> bool:
            path = kirocrew_config_dir() / "hooks.json"
            doc = _read(path, {"hooks": []})
            hooks = doc.get("hooks") if isinstance(doc.get("hooks"), list) else []
            kept = [h for h in hooks if not (isinstance(h, dict) and _is_ours(h.get("name")))]
            removed[0] = len(hooks) - len(kept)
            doc["hooks"] = kept
            return _write(path, doc) if removed[0] else True
        _legacy_install(store, _strip)
        return removed[0]
    if store is not None:
        # In-gateway the store is the only truth: a hooks.json written here
        # would be overwritten by its next save, so a failure is reported,
        # never papered over with a file write that only looks successful.
        try:
            ours = [h for h in list(store.list_all()) if _is_ours(getattr(h, "name", ""))]
        except Exception as exc:  # noqa: BLE001
            LAST_HOOK_ISSUE = f"live hook store removal failed: {exc}"
            log(f"wiring: {LAST_HOOK_ISSUE}")
            return 0
        removed = 0
        for h in ours:
            try:
                # Same contract as the swap: only an explicit False is a
                # failed delete (a None return is success).
                removed += store.delete(h.id) is not False
            except Exception as exc:  # noqa: BLE001
                log(f"wiring: removing hook {h.id} failed: {exc}")
        if removed < len(ours):
            LAST_HOOK_ISSUE = (f"{len(ours) - removed} of our hooks could not be "
                               "removed from the live store")
        return removed
    path = kirocrew_config_dir() / "hooks.json"
    doc = _read(path, {"hooks": []})
    hooks = doc.get("hooks")
    if not isinstance(hooks, list):
        return 0
    kept = [h for h in hooks if not (isinstance(h, dict) and _is_ours(h.get("name")))]
    removed = len(hooks) - len(kept)
    if removed:
        doc["hooks"] = kept
        _write(path, doc)
    return removed


# ============================================================================
# Server specs — one description of a server, consumed by every installer
# ============================================================================

#: Server names become ``mcpServers`` keys and ``@<name>`` tool refs. KiroCrew
#: prefixes an app-declared server with ``<app>:``, so the colon is legal.
_SERVER_NAME_RE = re.compile(r"^[a-z][a-z0-9:_-]{1,62}$")
#: Public alias — ``mcp_catalog`` validates override names against the same
#: grammar, and reaching for the underscored global from another module is
#: exactly the convention violation the underscore exists to flag.
SERVER_NAME_RE = _SERVER_NAME_RE

#: Tool names, as they appear after the slash in ``@server/Tool``.
_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

#: An env value that lands in a config file. Rejects the newline, backtick and
#: ``${`` forms a generated prompt must never carry, plus anything unprintable.
_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9 ._@:+=,/-]{1,512}$")

#: Env keys whose value IS a filesystem path, validated with ``_ABS_PATH_RE``
#: instead of the general value grammar above — that grammar forbids ``(``,
#: ``~``, ``%`` and other characters perfectly legal in an install path.
_PATH_VALUED_ENV = frozenset({"NM_KIROCREW_DATA_DIR"})

#: The agent credential sandbox's own variables, forwarded to the scope shim by
#: kiro-cli's ``${VAR}`` expansion of the ``env`` block.
#:
#: Measured 2026-09-29: a headless ``kiro-cli chat --no-interactive`` (how the
#: worker supervisor launches workers) does NOT pass these to its MCP children,
#: though the dashboard's ``kiro-cli-chat acp`` does. Without them the shim
#: cannot see it is sandboxed, names the ``~/.aws`` profile the sandbox masks,
#: and the server dies with ProfileNotFound ("Connection closed"); with the
#: edition's broker variables gone it cannot self-vend either.
#:
#: This tuple is the AWS file variables only; the broker's variables are the
#: edition's ``credential_session.child_env``, added by
#: :func:`nmcore.passthrough_env` at install time (T181).
#:
#: The exception to ``_ENV_VALUE_RE``'s ban on ``${`` is exact: only these
#: keys, and each only with the literal self-reference ``${<KEY>}`` — a value
#: that can name nothing but the variable kiro-cli already holds. Any other
#: value for these keys, or ``${`` anywhere else, is still rejected.
SANDBOX_PASSTHROUGH_ENV = _SANDBOX_PASSTHROUGH_ENV


def _is_sandbox_passthrough(key: str, val: str) -> bool:
    """True only for ``KEY="${KEY}"`` with KEY in :func:`nmcore.passthrough_env`."""
    if val != "${" + key + "}":
        return False
    return key in SANDBOX_PASSTHROUGH_ENV or key in _passthrough_env()

#: Deliberately looser than ``_PATH_RE`` in ``backend/routes.py``: a checkout
#: under a HOME containing ``+`` or a space is legal here, and the value never
#: reaches a shell — kiro-cli execs ``command`` + ``args`` directly.
_ABS_PATH_RE = re.compile(r"^/[^\0\n]{1,4095}$")


def mcp_spec(
    name: str,
    command: str,
    args=(),
    env=None,
    read_tools=(),
    marker: str = "",
    agents=(),
) -> dict | None:
    """One MCP server in the shape every installer here consumes.

    Validated at construction so a bad value never reaches a config file. A
    rejected spec returns ``None`` rather than raising, matching the module's
    never-fail-a-turn contract; the reason is logged.

    @param marker Basename that must appear in an entry's ``args`` for
        :func:`_is_our_entry` to claim it. Empty means "match on the command's
        basename", which is the right rule for a catalog server launched with
        no script argument: the same program under the same name is ours to
        repair, a different program wearing that name is not.
    @param read_tools Tool names safe to auto-approve. Writes are never listed
        — they stay invocable but prompt.
    @param agents Config stems allowed to receive this server; empty means
        every config in the agents dir.
    @returns The spec, or ``None`` when any field fails validation
    """
    if not isinstance(name, str) or not _SERVER_NAME_RE.match(name):
        log(f"mcp-spec: rejected server name {name!r}")
        return None
    if not isinstance(command, str) or not _ABS_PATH_RE.match(command):
        log(f"mcp-spec: {name}: command must be an absolute path, got {command!r}")
        return None
    clean_args = []
    for a in args:
        if not isinstance(a, str) or "\n" in a or "\0" in a or not a:
            log(f"mcp-spec: {name}: rejected arg {a!r}")
            return None
        clean_args.append(a)
    clean_env = {}
    for key, val in (env or {}).items():
        if not _ENV_NAME_RE.match(str(key)):
            log(f"mcp-spec: {name}: rejected env {key!r}")
            return None
        # Path-valued keys are validated as PATHS: the generic value grammar
        # forbids characters legal in a filesystem path ('(', '~', '%', …), and
        # a rejected data-dir here makes install_mcp silently install nothing —
        # while the hook wiring path handles the same value fine. The value
        # never reaches a shell either way.
        rule = _ABS_PATH_RE if str(key) in _PATH_VALUED_ENV else _ENV_VALUE_RE
        if not (_is_sandbox_passthrough(str(key), str(val)) or rule.match(str(val))):
            log(f"mcp-spec: {name}: rejected env {key!r}")
            return None
        clean_env[str(key)] = str(val)
    clean_reads = []
    for t in read_tools:
        if not isinstance(t, str) or not _TOOL_NAME_RE.match(t):
            log(f"mcp-spec: {name}: rejected tool name {t!r}")
            return None
        clean_reads.append(t)

    entry: dict = {"command": command, "args": clean_args}
    # Omitted when empty so a catalog server's entry stays byte-identical to
    # what the prior art wrote, and an install does not churn it.
    if clean_env:
        entry["env"] = clean_env
    # No ``"disabled": False``: absent already means enabled, and the explicit
    # key costs kirocrew-core its session identity on KiroCrew's KAS backend.
    # KAS hands the signed session token only to Crew servers it can hoist out
    # of the agent descriptor, and it hoists an entry only when every key is
    # one of command/args/env/type. A ``disabled`` key left the entry in the
    # descriptor, KAS launched it without the token, and every kirocrew-core
    # tool (monitor_start, memory_recall, ...) refused as identity_unattested.
    # Older versions also RECORDED the key; _recorded_specs drops it on read,
    # so the gateway's next install (app start, Re-wire, Maintenance) rewrites
    # old entries without it. The per-turn repair runs in the kiro-cli sandbox,
    # which cannot write ~/.kiro/agents.
    return {
        "name": name,
        "command": command,
        "marker": marker,
        "read_tools": clean_reads,
        "agents": [str(a) for a in agents],
        "entry": entry,
    }


def scope_shim_spec(shim: Path, data_dir: Path) -> dict | None:
    """The built-in server: the scope-resolving MCP shim.

    ``poolable`` is left unset on purpose. The shared MCP gateway pools one
    backend per PoolKey across concurrent sessions; a server whose scope is
    resolved per session must never be pooled, or one workspace's memory
    reaches another's session.

    Nothing is auto-approved: this server carries graph WRITE tools, and
    KiroCrew's own rule for a newly added MCP is that the user opts in.

    The sandbox variables are forwarded as ``${VAR}`` self-references (see
    :data:`SANDBOX_PASSTHROUGH_ENV`, plus the edition's
    ``credential_session.child_env`` through :func:`nmcore.passthrough_env`,
    T181) so a headless, supervisor-launched worker's server sees the same
    credential sandbox the dashboard's does. Where a host leaves one
    unexpanded or empty (no sandbox), the shim drops it.
    """
    env = {"NM_KIROCREW_DATA_DIR": str(data_dir), "AWS_EC2_METADATA_DISABLED": "true"}
    env.update({k: "${" + k + "}" for k in _passthrough_env()})
    spec = mcp_spec(
        _MCP_SERVER_NAME,
        _shim_python(),
        [str(shim)],
        env,
        marker=_SHIM_MARKER,
        agents=shim_agent_pins(),
    )
    if spec and session_label_supported():
        spec["entry"][SESSION_LABEL_MARKER] = True
    return spec


#: KiroCrew's per-server opt-in to a session label (kirodotdev/KiroCrew#24002).
#: A server whose ``mcpServers`` entry sets it to ``true`` is started with
#: ``KIROCREW_SESSION_LABEL`` naming the session it was started for, which the
#: shim reads before any other source.
SESSION_LABEL_MARKER = "x-kirocrew-session-label"

#: The module that implements the opt-in in the KiroCrew core.
_SESSION_LABEL_MODULE = "kiro_crew.acp.session_label"


def _kirocrew_has_session_label() -> bool:
    """Does the KiroCrew running this process implement the label opt-in?

    Asked only in the gateway (:func:`record_interpreter`), whose interpreter is
    KiroCrew's. ``find_spec`` imports the parent packages, so it raises when
    they are missing and runs their code when they are not; anything it raises
    means no support, never a failed interpreter pin.
    """
    try:
        return importlib.util.find_spec(_SESSION_LABEL_MODULE) is not None
    except Exception:  # noqa: BLE001 — a broken core must not cost the pin
        return False


def session_label_supported() -> bool:
    """Should the scope shim's entry carry :data:`SESSION_LABEL_MARKER`?

    Read from the gateway's record rather than probed here: the per-turn repair
    runs under another interpreter, and the two must write the same entry or
    they rewrite every config in turn (see :data:`_INTERPRETER_FILE`). Only a
    KiroCrew that implements the opt-in gets the key. An older one does not
    know it: kiro-cli drops an unknown key, but the KAS projection forwards it
    to the backend's wire schema, and nothing checks it is accepted there.
    """
    return read_json(data_dir() / _INTERPRETER_FILE, {}).get("session_label") is True


def nm_agents_only() -> bool:
    """Is the app's "NeptuneMemory agents only" opt-out on?"""
    from . import load_config  # noqa: PLC0415 — nmcore imports this module lazily

    return bool(load_config().get("nm_agents_only"))


def shim_agent_pins() -> tuple:
    """The agent configs the scope shim may be written into.

    Empty — every config — unless ``nm_agents_only`` is on; then every
    ``NeptuneMemory*`` config present plus the static :data:`NM_AGENTS`. The
    static half guarantees the pin is never empty, because an empty pin means
    "every agent", the opposite of what the opt-out asked for.
    """
    if not nm_agents_only():
        return ()
    from . import NM_AGENT_PREFIX  # noqa: PLC0415

    d = _kiro_agents_dir()
    present = {p.stem for p in d.glob(f"{NM_AGENT_PREFIX}*.json")} if d.is_dir() else set()
    return tuple(sorted(present | set(NM_AGENTS)))


#: Every agent ``bin/setup`` renders: the base agent and its eight role configs.
#: The role configs are deep copies of the base, so a server the base needs is a
#: server all ten need — and the ONE list every per-agent pin is built from,
#: because two hand-maintained spellings of "the NeptuneMemory agents" is how one
#: of them silently stops receiving a server.
NM_AGENTS = (
    "NeptuneMemory", "NeptuneMemoryBuilder", "NeptuneMemoryExplorer",
    "NeptuneMemoryImplementer", "NeptuneMemoryLibrarian", "NeptuneMemoryOrchestrator",
    "NeptuneMemoryResearcher", "NeptuneMemoryReviewer", "NeptuneMemoryWriter",
)

#: KiroCrew's control-plane server. Its name, not ours — we only reference it.
_CORE_SERVER_NAME = "kirocrew-core"

#: KiroCrew's cron server, referenced the same way. An ATTENDED session
#: CREATES a project's jobs (cron_add) and shapes them (cron_update,
#: approval_mode and timeout_secs), so the agents need the tools — and the
#: ownership model makes this safe by construction: every mutating cron tool is
#: scoped to jobs the calling session created, so nothing here can touch
#: another session's schedule.
_CRON_SERVER_NAME = "kirocrew-cron"

#: The agents that get them. ``bin/setup`` renders these for kiro-cli, where
#: KiroCrew's control plane does not exist, so nothing wires it for dashboard use.
_CORE_SERVER_AGENTS = NM_AGENTS


def _core_command() -> tuple:
    """KiroCrew's own ``kirocrew mcp-core`` invocation, or ``("", [])``.

    DISCOVERED, never constructed: read from the ``kirocrew`` agent config that
    KiroCrew itself renders, then from ``PATH``. Hardcoding the mirror's venv
    path would name one checkout and break on every other install.
    """
    return _kirocrew_subcommand(_CORE_SERVER_NAME, "mcp-core")


def _kirocrew_subcommand(server_name: str, subcommand: str) -> tuple:
    # Guard the VALUE under mcpServers like the rest of this module does:
    # ``or {}`` only catches a falsy non-dict — a truthy one (a JSON list
    # from a hand-edited file) flows past it and .get raises at startup,
    # degrading the app.
    servers = _read(_kiro_agents_dir() / "kirocrew.json", {}).get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    entry = servers.get(server_name)
    if not isinstance(entry, dict):
        entry = {}
    cmd = str(entry.get("command") or "")
    args = [str(a) for a in (entry.get("args") or []) if isinstance(a, str)]
    if cmd and os.path.isfile(cmd) and args:
        return cmd, args
    found = shutil.which("kirocrew") or ""
    return (found, [subcommand]) if found else ("", [])


def core_server_spec() -> dict | None:
    """Reference KiroCrew's control-plane server from the NeptuneMemory agents.

    The bootstrap needs it. ``ask_question`` (the typed card) and ``wait`` (the
    only genuinely blocking ask) both live here, so without it two of the SOP's
    three ask mechanisms are gone and an interview silently degrades to plain
    text — which is what an operator sees as "the agent didn't give me a form".

    A reference, not an installation: KiroCrew owns this server and renders it
    into its own agent. ``_is_our_entry`` therefore refuses to touch an existing
    ``kirocrew-core`` written by anyone else, and removal leaves it alone.

    Nothing is auto-approved. This server carries session control, not reads.
    """
    cmd, args = _core_command()
    if not cmd:
        log("core-spec: kirocrew not found — control-plane tools not wired")
        return None
    return mcp_spec(_CORE_SERVER_NAME, cmd, args, agents=_CORE_SERVER_AGENTS)


def cron_server_spec() -> dict | None:
    """Reference KiroCrew's cron server from the NeptuneMemory agents.

    An ATTENDED session CREATES a project's jobs, after the project's initial
    sync — one project's sources cannot ride another project's schedule, so
    a job per project is the unit, and job creation is always done with the
    user present (no unattended run creates one). The tools that act
    live here: ``cron_add``, then ``cron_update`` for ``approval_mode`` and
    ``timeout_secs``, ``cron_trigger``, ``cron_pause`` when consent is absent.

    Same reference-not-installation rule as :func:`core_server_spec`, and
    nothing is auto-approved: every one of those tools writes, and job
    creation runs interactively where a prompt is the point.
    """
    cmd, args = _kirocrew_subcommand(_CRON_SERVER_NAME, "mcp-cron")
    if not cmd:
        log("cron-spec: kirocrew not found — cron tools not wired")
        return None
    return mcp_spec(_CRON_SERVER_NAME, cmd, args, agents=_CORE_SERVER_AGENTS)


def _deployed_server() -> str:
    """This installation's ``bin/setup``-deployed MCP server, or "".

    Absolute, and verified through the checkout's own ``bin/setup`` marker, so a
    stray ``install_path`` cannot make another install's server look like ours.
    """
    from . import _checkout_root, load_config
    root = _checkout_root(load_config())
    if not root:
        return ""
    path = os.path.join(root, "neptune-memory", "bin", "mcp-server")
    return path if os.path.isfile(path) else ""


def _is_our_entry(entry: object, spec: dict) -> bool:
    """Is this same-named entry one we wrote, or one we may repair?

    Four ways to claim it, in order of certainty: it is byte-identical to the
    entry we recorded; its ``args`` carry the spec's marker, which survives an
    older version of this app having written a different interpreter or data
    dir; it launches the package's own DEPLOYED server directly, which is the
    same program under the same name reached the other way; or — for a catalog
    server launched with no script argument — its command has the same
    basename.

    The third claim exists because two installers write this entry and they
    disagree. ``bin/setup`` points it at ``<checkout>/neptune-memory/bin/mcp-server``
    and deliberately strips graph identity from the env (identity is
    inherited, never baked into a config). This app points it at the shim, which
    resolves the same identity at spawn from the app's own config — satisfying
    that constraint while also working in a dashboard session, which has no shell
    to inherit from. Without this claim the app saw setup's form as a stranger's,
    skipped it, and every NeptuneMemory* agent silently had no graph.
    """
    if not isinstance(entry, dict):
        return False
    if entry == spec.get("entry"):
        return True
    args = [a for a in (entry.get("args") or []) if isinstance(a, str)]
    marker = spec.get("marker") or ""
    if marker:
        if any(a.endswith(marker) for a in args):
            return True
        # setup's form: THIS installation's deployed server, launched without the
        # shim. Matched on the absolute path, never on the suffix: another
        # installation's `/opt/.../neptune-memory/bin/mcp-server` ends the same
        # way, and claiming it once took NEPTUNE_MEMORY_EPISODE_STORAGE off nine
        # agents that a different install owned. Unknown checkout claims nothing.
        #
        # Compared after realpath on BOTH sides: bin/setup bakes its target from
        # os.getcwd(), which on Linux is the PHYSICAL path, while the checkout
        # root here comes from expanduser("~/..."). On a dev desktop
        # /home/<user> is a symlink to /local/home/<user>, so a plain string
        # compare saw setup's own entry as a stranger's and never wrote the
        # shim — the agent stayed on AWS_PROFILE with IMDS on and silently
        # authenticated as the instance role.
        deployed = _deployed_server()
        if deployed:
            real = os.path.realpath(deployed)
            if any(os.path.isabs(a) and os.path.realpath(a) == real for a in args):
                return True
        return False
    cmd = entry.get("command")
    ours = spec.get("command") or ""
    return bool(ours) and isinstance(cmd, str) and os.path.basename(cmd) == os.path.basename(ours)


def _ours_in_crew_registry(name: str, entry: object, spec: dict) -> bool:
    """Ownership rule for ``~/.kiro/crew/mcp.json`` only.

    That file is KiroCrew's app-merge point, and a key equal to this app's name
    — or prefixed with it, the form KiroCrew gives an app-declared server — is
    ours by construction: ``deregister_app`` removes ``{app}:``-prefixed entries
    there for exactly that reason. Any other name (a catalog server the user may
    also have declared for themselves) still has to prove itself.

    The 104 agent configs are the opposite case and use :func:`_is_our_entry`
    alone: NeptuneMemory's own installer writes a ``neptune-memory`` server into
    nine of them, and that entry is not ours to touch.
    """
    if name == _MCP_SERVER_NAME or name.startswith(_MCP_SERVER_NAME + ":"):
        return True
    return _is_our_entry(entry, spec)


def _unresolved_command(entry: dict) -> str:
    """Why this entry's executable cannot be started, or ``""``.

    A declared server that cannot start is worse than an absent one: kiro-cli
    reports a failed MCP at every launch and KiroCrew quarantines it after three
    tries, deliberately leaving it mounted and noisy.
    """
    cmd = entry.get("command")
    if not isinstance(cmd, str) or not (os.path.isfile(cmd) and os.access(cmd, os.X_OK)):
        return f"command does not resolve: {cmd!r}"
    return ""


def _unresolved(entry: dict) -> str:
    """Why this entry must not be written to an agent config, or ``""``.

    The live bug this closes: 17 of 104 agent configs named a
    ``/tmp/pytest-of-…`` data dir and an interpreter too old to run the shim, so
    every KiroCrew-managed agent — including the designated background one —
    could not start the server at all, and nothing noticed for three days.
    """
    why = _unresolved_command(entry)
    if why:
        return why
    d = (entry.get("env") or {}).get("NM_KIROCREW_DATA_DIR")
    if d and not os.path.isdir(d):
        return f"data dir does not exist: {d!r}"
    return ""


def _valid_specs(specs) -> list:
    return [s for s in specs if isinstance(s, dict) and s.get("name") and s.get("entry")]


#: The servers this app has installed into the agent configs. The per-turn hook
#: knows only about the scope shim, so anything the interview wired has to be
#: recoverable from disk — and a teardown must not guess.
_MCP_SERVERS_FILE = "mcp-servers.json"


def _recorded_specs() -> dict:
    """Every server this app has installed into the agent configs, by name.

    The per-turn repair runs from a hook that knows only about the scope shim,
    so the set of servers to keep alive has to be on disk. This is also the
    teardown inventory: nothing is ever removed that was not recorded here.
    """
    raw = read_json(data_dir() / _MCP_SERVERS_FILE, {}).get("servers")
    if not isinstance(raw, dict):
        return {}
    return {
        k: _without_disabled_false(v)
        for k, v in raw.items()
        if isinstance(v, dict) and v.get("entry")
    }


def _without_disabled_false(spec: dict) -> dict:
    """*spec* with an explicit ``"disabled": False`` dropped from its entry.

    Versions before 2.46.7 recorded that key (see :func:`mcp_spec`). Every
    install and repair starts from this record, so replaying the old row
    unchanged would write the key back into the agent configs and keep
    kirocrew-core off KAS's hoist path. Only exactly ``False`` is dropped: it
    means the same as absent. Any other value is left as recorded.
    """
    entry = spec.get("entry")
    if not isinstance(entry, dict) or entry.get("disabled", None) is not False:
        return spec
    return {**spec, "entry": {k: v for k, v in entry.items() if k != "disabled"}}


def _record_specs(specs) -> None:
    merged = _recorded_specs()
    for spec in specs:
        merged[spec["name"]] = spec
    write_json(data_dir() / _MCP_SERVERS_FILE, {"servers": merged})


def _forget_specs(names) -> None:
    merged = _recorded_specs()
    for name in names:
        merged.pop(name, None)
    write_json(data_dir() / _MCP_SERVERS_FILE, {"servers": merged})


def _removal_specs(names) -> list:
    """Ownership specs for a removal, from the install record.

    A name we never recorded gets no spec and is therefore never removed — the
    conservative half of the same rule that makes install skip a foreign entry.
    The scope shim is the one exception: it predates this record, so its marker
    is known statically and an old install is still removable.
    """
    recorded = _recorded_specs()
    out = []
    for name in names:
        spec = recorded.get(name)
        if spec is None and name == _MCP_SERVER_NAME:
            spec = {"name": name, "marker": _SHIM_MARKER, "command": "", "read_tools": []}
        if spec is None:
            spec = {"name": name, "marker": "", "command": "", "read_tools": []}
        if name == _MCP_SERVER_NAME:
            # The shim's pin (nm_agents_only) narrows where it is WRITTEN, but
            # an earlier unpinned install reached every config. Its marker is
            # unique to this app, so a teardown may sweep all of them.
            spec = {**spec, "agents": []}
        out.append(spec)
    return out


# ============================================================================
# MCP registry (~/.kiro/crew/mcp.json)
# ============================================================================


def install_mcp_servers(specs) -> bool:
    """See :func:`_install_mcp_servers_unlocked`; the RMW lock is taken here."""
    with _wiring_lock():
        return _install_mcp_servers_unlocked(specs)


def _install_mcp_servers_unlocked(specs) -> bool:
    """Register N servers in ``~/.kiro/crew/mcp.json``.

    KiroCrew's own authority layer, which it merges into the rendered agent
    config with ``update()`` (highest priority). Deliberately **not** written
    to ``~/.kiro/settings/mcp.json``: provider globals are user-owned, and
    polluting them would put these tools into every interactive kiro-cli
    session outside KiroCrew.

    The command must resolve; the data dir is checked only by
    :func:`install_agent_mcp_servers`. Nothing reaches this file except the
    gateway's own ``on_startup``, which creates the data dir on the line before,
    and this file is re-merged from scratch on every rebuild. The 104 agent
    configs are the surface that stayed broken for three days unnoticed, and the
    per-turn repair that writes them takes its data dir from an env var set by
    whatever spawned it — so that is where the stricter guard belongs.

    @returns True when the file was written
    """
    usable = []
    for spec in _valid_specs(specs):
        why = _unresolved_command(spec["entry"])
        if why:
            log(f"mcp: refusing to register {spec['name']} — {why}")
            continue
        usable.append(spec)
    if not usable:
        return False
    path = kirocrew_config_dir() / "mcp.json"
    doc = _read(path, {})
    servers = doc.get("mcpServers")
    if not isinstance(servers, dict):
        # Some installs keep a bare map at the top level; normalize to the
        # documented nested form. Dict values move under ``mcpServers``; scalar
        # keys (a ``version`` field, a comment string) stay where they were —
        # discarding them rewrote a file shape this app does not own.
        servers = {k: v for k, v in doc.items() if isinstance(v, dict) and k != "mcpServers"}
        doc = {k: v for k, v in doc.items() if not isinstance(v, dict) and k != "mcpServers"}
        doc["mcpServers"] = servers

    wrote = []
    for spec in usable:
        existing = servers.get(spec["name"])
        if existing is not None and not _ours_in_crew_registry(spec["name"], existing, spec):
            log(f"mcp: {spec['name']} in crew mcp.json belongs to another installer — left alone")
            continue
        servers[spec["name"]] = spec["entry"]
        wrote.append(spec)
    if not wrote:
        return False
    doc["mcpServers"] = servers
    # Record before writing: an entry with no inventory row is one a teardown
    # cannot prove it owns, and would therefore leave behind.
    _record_specs(wrote)
    return _write(path, doc)


def remove_mcp_servers(names) -> int:
    """See :func:`_remove_mcp_servers_unlocked`; the RMW lock is taken here."""
    with _wiring_lock():
        return _remove_mcp_servers_unlocked(names)


def _remove_mcp_servers_unlocked(names) -> int:
    """Deregister named servers from ``~/.kiro/crew/mcp.json``.

    Only entries this app owns are touched; a foreign server of the same name
    is left exactly as it was.

    @returns Number of entries removed
    """
    path = kirocrew_config_dir() / "mcp.json"
    doc = _read(path, {})
    servers = doc.get("mcpServers")
    if not isinstance(servers, dict):
        return 0
    specs = _removal_specs(names)
    removed = 0
    for spec in specs:
        entry = servers.get(spec["name"])
        if entry is None or not _ours_in_crew_registry(spec["name"], entry, spec):
            continue
        del servers[spec["name"]]
        removed += 1
    if removed:
        doc["mcpServers"] = servers
        _write(path, doc)
    return removed


def install_mcp(shim: Path, data_dir: Path) -> bool:
    """Register the scope-resolving MCP shim as ``neptune-memory``."""
    return install_mcp_servers([scope_shim_spec(shim, data_dir)])


def remove_mcp() -> bool:
    """Deregister the scope shim. No-op when absent."""
    return remove_mcp_servers([_MCP_SERVER_NAME]) > 0


def sync_crew_mcp(shim: Path, data_dir: Path) -> bool:
    """Register or deregister the shim in crew ``mcp.json`` per the opt-out.

    That file reaches exactly one agent, ``kirocrew.json`` — not a
    NeptuneMemory* agent — so ``nm_agents_only`` takes the shim out of it.

    @returns True when ``mcp.json`` changed and the agent config should be
        re-rendered
    """
    if nm_agents_only():
        return remove_mcp()
    return install_mcp(shim, data_dir)


def apply_nm_agents_only(shim: Path, data_dir: Path) -> dict:
    """Converge every MCP surface on the current ``nm_agents_only`` value.

    Called when the setting changes. The hooks need nothing here: they are
    instance-wide and read the setting on every turn (``agent_opted_out``).

    @returns ``{crew_mcp, agent_config, agents}`` — outcomes for the report
    """
    crew = sync_crew_mcp(shim, data_dir)
    rebuild = rebuild_agent_config() if crew else "unchanged"
    agents = install_agent_mcp(shim, data_dir)
    log(
        f"nm-agents-only: {'on' if nm_agents_only() else 'off'} "
        f"crew_mcp={'changed' if crew else 'unchanged'} agent_config={rebuild} "
        f"configs_changed={len(agents.get('added') or [])}"
    )
    return {"crew_mcp": crew, "agent_config": rebuild, "agents": agents}


def rebuild_agent_config() -> str:
    """Ask KiroCrew to re-render its agent config so the MCP change lands.

    Writing ``mcp.json`` alone is not enough — kiro-cli reads the rendered
    ``~/.kiro/agents/kirocrew.json`` with ``includeMcpJson: false``, so the
    merge has to be re-run. Returns a human-readable outcome rather than
    raising: a failed rebuild degrades to "tools appear after the next
    gateway restart", which must not fail app enablement.
    """
    try:
        from kiro_crew.agent import rebuild_agent_config as _rebuild

        _rebuild()
        return "rebuilt"
    except Exception as exc:  # noqa: BLE001 — never fail enable on this
        return f"deferred ({type(exc).__name__}: {exc})"


# ============================================================================
# Helpers
# ============================================================================


def _python() -> str:
    """Absolute interpreter path for the hook and shim.

    Uses the gateway's own interpreter: it is guaranteed to exist, and the
    hook/shim import only stdlib + the app's own ``nmcore``.
    """
    import sys

    return sys.executable or "python3"


def _shq(value: str) -> str:
    """Shell-quote a value for the ``/bin/sh -c`` hook command."""
    import shlex

    return shlex.quote(value)


# ============================================================================
# Shared skills and steering (every KiroCrew agent, not just NeptuneMemory's)
# ============================================================================

#: Marker on the steering resource entry, so removal is exact rather than
#: pattern-matched against whatever else a user has put in the list.
_STEERING_DIR = ".kiro/steering/neptune-memory"

#: Where KiroCrew looks for user-created skills. Already on every rendered
#: agent's tool-server ``--skill-paths``, which is what makes a skill dropped
#: here reachable by *every* agent rather than only NeptuneMemory's own.
_SHARED_SKILLS_SUBDIR = "skills"
_SHARED_SKILLS_NAME = "neptune-memory"


# Skills are NOT installed here. NeptuneMemory's own ``bin/setup
# --global-agents`` copies them to ``~/.kiro/skills``, which KiroCrew already
# puts on every rendered agent's tool-server ``--skill-paths`` and which kiro-cli
# discovers globally. Doing it here as well would be a second copy of the same
# content, free to drift from the first.


def _steering_resource(checkout: Path) -> str:
    """The ``resources`` entry that loads NeptuneMemory's steering docs.

    Absolute, because KiroCrew's own default entry is workspace-relative
    (``file://.kiro/steering/**/*.md``) and resolves against the *project*, not
    against a checkout the project knows nothing about.

    Prefers the global copy that ``bin/setup --global-agents`` installs, because
    it survives the checkout being moved or rebuilt. Falls back to the checkout
    so the app still works on a machine where setup was run without that flag.
    """
    global_dir = Path(os.environ.get("HOME") or Path.home()) / ".kiro" / "steering" / "neptune-memory"
    if global_dir.is_dir() and any(global_dir.glob("*.md")):
        return f"file://{global_dir}/*.md"
    return f"file://{Path(checkout).resolve()}/{_STEERING_DIR}/*.md"


def install_steering(checkout: Path) -> bool:
    """Add NeptuneMemory's steering docs to KiroCrew's rendered agent config.

    Steering is always-on context, unlike a skill, so it has to reach the agent
    through the ``resources`` array rather than through skill discovery.

    Appended, never assigned: KiroCrew seeds ``resources`` only when the list is
    empty, so overwriting it would drop the project's own
    ``file://.kiro/steering/**/*.md`` and any entry the user added by hand.

    This is the one place the app writes into a config KiroCrew owns. It is
    tolerable because KiroCrew's refresh is additive-only here — it never prunes
    entries it does not recognise — and because a rebuild from defaults is
    repaired by the next ``on_startup``. A per-app resources merge point in the
    core (the equivalent of ``mcp.json`` for MCP servers) would remove the need.
    """
    entry = _steering_resource(checkout)
    path = _agent_config_path()
    if path is None:
        return False
    doc = _read(path, {})
    if not isinstance(doc, dict) or not doc:
        # No rendered config yet — KiroCrew writes one on first use, and the
        # next on_startup adds this entry. Do not create it here: guessing at
        # the rest of the schema would produce a config KiroCrew did not build.
        return False
    res = doc.get("resources")
    if not isinstance(res, list):
        res = []
    if entry in res:
        return True
    res.append(entry)
    doc["resources"] = res
    return _write(path, doc)


def remove_steering() -> int:
    """Drop this app's steering entries from the rendered agent config.

    Matches on the steering directory rather than on an exact string, so an
    entry written against an older checkout path is still removed.

    @returns Number of entries removed
    """
    path = _agent_config_path()
    if path is None:
        return 0
    doc = _read(path, {})
    res = doc.get("resources") if isinstance(doc, dict) else None
    if not isinstance(res, list):
        return 0
    kept = [r for r in res if not (isinstance(r, str) and _STEERING_DIR in r)]
    removed = len(res) - len(kept)
    if removed:
        doc["resources"] = kept
        _write(path, doc)
    return removed


def _agent_config_path() -> Path | None:
    """KiroCrew's rendered kiro-cli agent config.

    One file serves every chat slot and every sub-agent, which is exactly why it
    is the right merge point for "all the other agents".
    """
    home = os.environ.get("HOME") or str(Path.home())
    path = Path(home) / ".kiro" / "agents" / "kirocrew.json"
    return path if path.parent.is_dir() else None


# ============================================================================
# Per-agent MCP registration (every agent, including an agent manager's)
# ============================================================================

#: Recorded state of the agents directory plus the entries we wrote, so a repair
#: costs one ``stat`` per config in the common case instead of re-reading ~100
#: JSON files on every turn.
_AGENT_STAMP_FILE = "agent-mcp-stamp.json"

#: The interpreter to launch the shim with, recorded by the gateway.
#:
#: ``_python()`` returns ``sys.executable``, which differs by context: the
#: gateway's is a managed runtime 3.12, while a hook subprocess gets whatever ran
#: it — ``/usr/bin/python3``, which is 3.7 on some hosts. Left unpinned, the
#: gateway and the per-turn repair write different ``command`` values and rewrite
#: all ~95 configs in turn, forever, alternating between a supported interpreter
#: and one that may be too old to run the shim.
_INTERPRETER_FILE = "interpreter.json"


def record_interpreter() -> str:
    """Pin the gateway's interpreter for the hook to reuse.

    Called from ``on_startup``, which is the one context guaranteed to be running
    under the interpreter that is actually correct for the shim.
    """
    exe = _python()
    write_json(
        data_dir() / _INTERPRETER_FILE,
        {"python": exe, "session_label": _kirocrew_has_session_label()},
    )
    return exe


def _shim_python() -> str:
    """The recorded interpreter, or this context's as a last resort."""
    rec = read_json(data_dir() / _INTERPRETER_FILE, {}).get("python")
    if isinstance(rec, str) and rec and Path(rec).exists():
        return rec
    return _python()


def _kiro_agents_dir() -> Path:
    """kiro-cli's global agent directory."""
    return Path(os.environ.get("HOME") or Path.home()) / ".kiro" / "agents"


def kiro_agents_dir() -> Path:
    """Public accessor for :func:`_kiro_agents_dir` — ``mcp_catalog`` scans the
    same directory, and a cross-module reach for the underscored name is the
    convention violation the underscore exists to flag."""
    return _kiro_agents_dir()


def _reconcile_agent_doc(doc: dict, specs) -> tuple[bool, bool]:
    """Bring one agent config into line with *specs*.

    @returns ``(changed, refused)`` — whether the doc was modified, and whether
        any spec was left out because another installer owns that name
    """
    servers = doc.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    changed = refused = False

    for spec in specs:
        name, entry = spec["name"], spec["entry"]
        existing = servers.get(name)
        if existing is not None and not _is_our_entry(existing, spec):
            # Another installer owns this key. NeptuneMemory's own setup writes
            # a `neptune-memory` server into its nine agent configs, pointing at
            # its own mcp-server with its own env; overwriting it silently took
            # NEPTUNE_MEMORY_EPISODE_STORAGE away from those agents and pointed
            # them at KiroCrew's bindings instead.
            #
            # Same rule the core's own gateway rewriter states for injection:
            # "the agent's own declaration always wins".
            refused = True
            continue
        if existing != entry:
            servers[name] = entry
            doc["mcpServers"] = servers
            changed = True

        # Declaring the server is not enough to expose it. kiro-cli's ``tools``
        # is a closed availability allowlist, and KiroCrew only appends
        # ``@<name>`` for servers in its own _MANAGED_MCP_SERVERS, and only on a
        # fresh install — so a third-party server is spawned but its tools are
        # invisible to the agent, which is indistinguishable from "the MCP is
        # not connected".
        #
        # Reconciled INDEPENDENTLY of whether the server entry needed writing.
        # Every config written by an earlier version already carries a correct
        # server entry, so folding this in after an ``existing == entry`` skip
        # would never run on exactly the configs that need it.
        #
        # Only when ``tools`` already exists: an absent key means "no allowlist"
        # and every tool is available, so creating it to hold one entry would
        # restrict the agent to nothing but this server.
        tools = doc.get("tools")
        allowed = doc.get("allowedTools")
        if allowed is not None and allowed is tools:
            # A hand-built doc can point both fields at one list, and appending
            # the server ref through either would then auto-approve everything
            # mounted. Split before touching either.
            allowed = list(allowed)
            doc["allowedTools"] = allowed

        ref = f"@{name}"
        if isinstance(tools, list) and ref not in tools:
            tools.append(ref)
            doc["tools"] = tools
            changed = True

        # Reads may be auto-approved; writes must not be. A server-level
        # ``@name`` in ``allowedTools`` would approve the writes too, which is
        # why only enumerated read tools are listed and never the bare ref.
        # Same "only when it already exists" rule as ``tools``, for the opposite
        # reason: a config with no ``allowedTools`` is one whose owner chose to
        # approve nothing, and widening that without being asked is not ours.
        if spec["read_tools"] and isinstance(allowed, list):
            for tool in spec["read_tools"]:
                tool_ref = f"{ref}/{tool}"
                if tool_ref not in allowed:
                    allowed.append(tool_ref)
                    changed = True
            doc["allowedTools"] = allowed

    return changed, refused


def install_agent_mcp_servers(specs) -> dict:
    """See :func:`_install_agent_mcp_servers_unlocked`; the RMW lock is taken here."""
    with _wiring_lock():
        return _install_agent_mcp_servers_unlocked(specs)


def _install_agent_mcp_servers_unlocked(specs) -> dict:
    """Add N MCP servers to **every** kiro-cli agent config.

    Writing ``~/.kiro/crew/mcp.json`` reaches exactly one agent — the one KiroCrew
    renders (``kirocrew.json``). It does not reach the ~100 agents an agent manager installs,
    which is why a third-party agent running under KiroCrew reports no
    ``neptune-memory`` tools at all.

    The App Kit's own path (declaring ``mcpServers`` in ``app.json``, registered
    into ``~/.kiro/settings/mcp.json``) does not reach them either: every agent
    config carries ``includeMcpJson: false``, which suppresses that merge.
    Measured — an agent asked to list its servers reported its own four and none
    of the five in the global file.

    So the entries go into each config directly. Idempotent: an unchanged config
    is not rewritten, which keeps the directory mtime stable and makes the
    stamp-based repair check meaningful.

    Always reconciles the union of *specs* and everything previously recorded,
    so installing one server never drops another this app is keeping alive.

    **This is not durable on its own.** An agent manager owns these files and re-renders them
    on update, dropping the entries. See :func:`repair_agent_mcp`, which is
    called from the per-turn hook and restores them.

    @returns ``{added: [names], skipped: int, total: int}``
    """
    d = _kiro_agents_dir()
    if not d.is_dir():
        return {"added": [], "skipped": 0, "total": 0}

    wanted = dict(_recorded_specs())
    for spec in _valid_specs(specs):
        wanted[spec["name"]] = spec

    # Refuse before writing anything: a declared server that cannot start makes
    # kiro-cli report a failed MCP at every launch and gets it quarantined.
    usable, refused_specs = [], []
    for spec in wanted.values():
        why = _unresolved(spec["entry"])
        if why:
            refused_specs.append(spec["name"])
            log(f"agent-mcp: refusing to write {spec['name']} — {why}")
        else:
            usable.append(spec)

    configs = sorted(d.glob("*.json"))
    if not usable:
        # Stamp even the all-refused outcome: without it the recorded state
        # never converges on the desired (empty) set, _stamp_is_stale keeps
        # answering True, and repair_agent_mcp re-globs the whole agents dir
        # on EVERY turn for as long as the data dir stays unresolvable — the
        # exact poisoned-config spin this tool exists to heal.
        _write_stamp([], refused_specs)
        return {"added": [], "skipped": len(configs), "total": len(configs)}

    # Recorded before the first write, so a run that dies half way through still
    # leaves a teardown able to prove which entries were its own.
    _record_specs(usable)
    added, skipped, write_failures = [], 0, 0
    for path in configs:
        doc = _read(path, {})
        if not doc:
            skipped += 1
            continue
        mine = [s for s in usable if not s["agents"] or path.stem in s["agents"]]
        changed, refused = _reconcile_agent_doc(doc, mine)
        # The scope shim is the one server whose pin can NARROW after it was
        # installed (nm_agents_only). A config outside the pin that still
        # carries our shim entry gets it taken out — install and opt-out
        # converge on the same pass, including the per-turn repair's.
        for s in usable:
            if s["name"] != _MCP_SERVER_NAME or not s["agents"] or path.stem in s["agents"]:
                continue
            servers = doc.get("mcpServers")
            if isinstance(servers, dict) and _is_our_entry(servers.get(s["name"]), s):
                _strip_server(doc, s)
                changed = True
        if not changed:
            if refused:
                skipped += 1
            continue  # already correct and visible — leave the file alone
        if _write(path, doc):
            added.append(path.stem)
        else:
            skipped += 1
            write_failures += 1
    if write_failures:
        # A failed write leaves the old bytes on disk, so the directory
        # fingerprint does not change — stamping the DESIRED entries here
        # would make _stamp_is_stale answer False and the per-turn repair
        # skip the very config that never received its entry, forever.
        # Leave the stamp stale so the next turn retries.
        log(f"agent-mcp: {write_failures} config write(s) failed — "
            f"stamp left stale so repair retries")
    else:
        _write_stamp(usable, refused_specs)
    return {"added": added, "skipped": skipped, "total": len(configs)}


def install_agent_mcp(shim: Path, data_dir: Path) -> dict:
    """Add the scope-resolving MCP server to every kiro-cli agent config."""
    return install_agent_mcp_servers([scope_shim_spec(shim, data_dir)])


def rewire_agent_configs(shim: Path, data_dir: Path) -> dict:
    """Re-assert every agent-config entry the app owns, as on_startup does.

    Interpreter pin first (see on_startup), then the scope shim, then
    kirocrew-core/cron. For callers OUTSIDE app load that must undo a
    ``bin/setup --global-agents`` rewrite: the Maintenance job and the Re-wire
    button. Both run in the gateway; the per-turn repair runs in the kiro-cli
    sandbox, which cannot write ~/.kiro/agents.

    @returns the scope-shim install result (``added``/``skipped``/``total``)
    """
    record_interpreter()
    result = install_agent_mcp(shim, data_dir)
    specs = [s for s in (core_server_spec(), cron_server_spec()) if s]
    if specs:
        install_agent_mcp_servers(specs)
    return result


def remove_agent_mcp_servers(names) -> int:
    """See :func:`_remove_agent_mcp_servers_unlocked`; the RMW lock is taken here."""
    with _wiring_lock():
        return _remove_agent_mcp_servers_unlocked(names)


def _strip_server(doc: dict, spec: dict) -> None:
    """Take one of our servers out of an agent doc, with exactly its refs.

    The caller has already proven ownership (:func:`_is_our_entry`).

    Symmetric with the install: drop the refs the INSTALL adds, and only
    those. The install appends ``@<name>`` to ``tools`` and the spec's
    enumerated read_tools to ``allowedTools`` — so removal takes exactly that
    back. A blanket prefix-strip on ``allowedTools`` removed grants OTHER
    writers own: NeptuneMemory's bin/setup writes ~50 ``@neptune-memory/<tool>``
    grants into its agent configs, and the old sweep deleted them on every app
    rewire, leaving --no-interactive workers with every tool auto-rejected
    (observed 2026-09-23). Not ours, not taken.
    """
    name = spec["name"]
    servers = doc.get("mcpServers")
    if isinstance(servers, dict):
        servers.pop(name, None)
        doc["mcpServers"] = servers
    ref = f"@{name}"
    vals = doc.get("tools")
    if isinstance(vals, list):
        # tools is availability, and the server is gone — every ref to it is
        # dead weight regardless of who wrote it.
        kept = [t for t in vals if t != ref and not t.startswith(ref + "/")]
        if kept != vals:
            doc["tools"] = kept
    vals = doc.get("allowedTools")
    if isinstance(vals, list):
        ours = {f"{ref}/{t}" for t in (spec.get("read_tools") or [])}
        kept = [t for t in vals if t not in ours]
        if kept != vals:
            doc["allowedTools"] = kept


def _remove_agent_mcp_servers_unlocked(names) -> int:
    """Remove named servers from the agent configs this app wired them into.

    Only entries this app recorded as its own are touched; every other server an
    agent declares is left exactly as it was. Symmetric with
    :func:`install_agent_mcp_servers`: a spec pinned to named agent configs is
    removed from exactly those configs, never from the rest of the directory.
    The pin matters most for an ADOPTED detected server — its recorded entry was
    copied verbatim from some other agent's own config, so without the pin the
    ownership test matches the origin entry by construction and an uncheck in
    the settings page deletes the very declaration the server was harvested
    from (the live bug: unchecking ``elasticache-athena-mcp`` removed it from
    ``elasticache-bi-v3test``'s config, not just the NeptuneMemory agents).
    An empty pin still means every config, which is what the scope shim needs.

    @returns Number of configs changed
    """
    specs = _removal_specs(names)
    d = _kiro_agents_dir()
    if not d.is_dir():
        _forget_specs([s["name"] for s in specs])
        return 0
    changed = 0
    failed: set = set()
    for path in sorted(d.glob("*.json")):
        doc = _read(path, {})
        if not doc:
            continue
        servers = doc.get("mcpServers")
        if not isinstance(servers, dict):
            continue
        hit_names: list = []
        for spec in specs:
            name = spec["name"]
            # Same visibility rule as the install fan-out: a pinned spec never
            # reached this config, so nothing here is ours to take out of it.
            pins = spec.get("agents") or []
            if pins and path.stem not in pins:
                continue
            if name not in servers or not _is_our_entry(servers.get(name), spec):
                continue  # absent, or someone else's server of the same name
            _strip_server(doc, spec)
            hit_names.append(name)
        if hit_names:
            if _write(path, doc):
                changed += 1
            else:
                failed.update(hit_names)
    # Forget only what actually came off disk everywhere. A name whose removal
    # write failed keeps its inventory row, so a later teardown can still prove
    # the surviving entry is its own — forgetting it here would orphan it.
    _forget_specs([s["name"] for s in specs if s["name"] not in failed])
    if failed:
        log(
            "agent-mcp: removal write failed for "
            f"{', '.join(sorted(failed))} — keeping their inventory rows"
        )
    try:
        (data_dir() / _AGENT_STAMP_FILE).unlink()
    except OSError:
        pass
    return changed


def remove_agent_mcp(names=None) -> int:
    """Remove this app's MCP entries from every agent config.

    Defaults to everything recorded plus the scope shim, so a teardown reaches
    servers the interview wired as well as the built-in one.

    @returns Number of configs changed
    """
    if names is None:
        names = sorted(set(_recorded_specs()) | {_MCP_SERVER_NAME})
    return remove_agent_mcp_servers(names)


def _agents_fingerprint() -> str:
    """Cheap fingerprint of the agents directory.

    The directory mtime alone is not enough: an agent manager rewriting a config in place
    changes the file's mtime, not the directory's. Sums the count, the newest
    file mtime and the total size, which catches both an added/removed config
    and a rewritten one, without opening anything.

    Size is part of the fingerprint because mtime is not sufficient on its own:
    ``st_mtime`` is compared at millisecond precision, and a filesystem can
    hand several consecutive writes the *same* timestamp (measured on this
    host's tmpdir: four writes, one distinct value at ``.3f``). A rewrite that
    lands in the same millisecond as our own install would then be invisible
    and the repair would be skipped. ``st_size`` comes back in the same
    ``stat()`` call, so this costs nothing extra.

    Changing this format invalidates stamps written by an older version, which
    triggers exactly one extra repair pass after an upgrade. That is harmless:
    ``install_agent_mcp_servers`` is idempotent.
    """
    d = _kiro_agents_dir()
    if not d.is_dir():
        return ""
    newest, count, total = 0.0, 0, 0
    try:
        for path in d.glob("*.json"):
            count += 1
            st = path.stat()
            total += st.st_size
            if st.st_mtime > newest:
                newest = st.st_mtime
    except OSError:
        return ""
    return f"{count}:{newest:.3f}:{total}"


def _stamp_entries(specs) -> dict:
    """What the stamp records per server: the entry, plus its pin when set.

    The pin is part of the desired state — toggling ``nm_agents_only`` changes
    it without changing the entry, and a stamp blind to it would let the
    repair skip the very pass that applies the toggle. Unpinned servers keep
    the bare-entry shape, so existing stamps stay valid.
    """
    out = {}
    for s in specs:
        pins = sorted(s.get("agents") or [])
        out[s["name"]] = {"entry": s["entry"], "agents": pins} if pins else s["entry"]
    return out


def _write_stamp(specs, refused) -> None:
    write_json(
        data_dir() / _AGENT_STAMP_FILE,
        {
            "fingerprint": _agents_fingerprint(),
            "entries": _stamp_entries(specs),
            "refused": sorted(refused),
        },
    )


def _stamp_is_stale(stamp: dict, specs, refused) -> bool:
    """Does the recorded state disagree with what we would write now?

    Three independent triggers, all O(1) against the stamp:

    * the agents directory changed — an agent manager re-rendered something;
    * the entry we would write differs from the one we recorded — the data dir
      moved, the interpreter was re-pinned, a server was added;
    * a spec we previously refused now resolves — the healing case, which the
      other two miss because neither the directory nor the desired entry
      changed when the missing data dir came back.
    """
    if stamp.get("fingerprint") != _agents_fingerprint():
        return True
    if stamp.get("entries") != _stamp_entries(specs):
        return True
    was_refused = stamp.get("refused")
    return bool(isinstance(was_refused, list) and was_refused and not refused)


def repair_agent_mcp_servers(specs, data_dir_path: Path) -> dict:
    """Re-add the MCP entries if the recorded state no longer matches reality.

    Called from the ``UserPromptSubmit`` hook, which already runs once per turn
    as a subprocess. In the common case this is one ``stat`` per agent config
    plus two per server, and no writes at all.

    A hook is the right home for this rather than a gateway task: it survives a
    gateway that never restarts, and it needs no new machinery. The limitation is
    honest and unavoidable — a session that has **already started** keeps the
    tool set it was given, so a repair reaches the *next* session rather than the
    current one. An agent-manager update mid-session therefore costs that session its
    memory tools until it is restarted.

    Heals as well as restores: an entry naming a data dir or an interpreter that
    no longer resolves is rewritten with the current one, which is what fixes a
    config poisoned by a test that leaked its tmpdir.

    @returns ``{repaired: bool, added: int}``
    """
    wanted = dict(_recorded_specs())
    for spec in _valid_specs(specs):
        wanted[spec["name"]] = spec
    usable = [s for s in wanted.values() if not _unresolved(s["entry"])]
    refused = [s["name"] for s in wanted.values() if _unresolved(s["entry"])]

    stamp = read_json(data_dir_path / _AGENT_STAMP_FILE, {})
    if not _stamp_is_stale(stamp, usable, refused):
        return {"repaired": False, "added": 0}
    res = install_agent_mcp_servers(specs)
    n = len(res["added"])
    if n:
        log(f"agent-mcp: repaired {n} agent config(s) after an external change")
    return {"repaired": True, "added": n}


def repair_agent_mcp(shim: Path, data_dir_path: Path) -> dict:
    """Repair the scope shim plus every server this app recorded."""
    return repair_agent_mcp_servers([scope_shim_spec(shim, data_dir_path)], data_dir_path)


# ============================================================================
# Teardown
# ============================================================================


def unwire_all() -> dict:
    """Undo every write this module makes, in the one order that is safe.

    The single implementation both teardown entry points call — ``on_shutdown``
    and ``setup.onUninstall`` — because two hand-maintained sequences drift and
    the half that drifts is the one nobody watches run. Four teardown paths
    disagree about which of them fires, so neither may be the only one that
    works.

    **Hooks come first.** ``repair_agent_mcp`` runs from the ``UserPromptSubmit``
    hook; a hook that outlives the per-agent removal re-adds every entry on the
    next turn, and the uninstall looks like it worked.

    Leaves ``bindings.json``, the episode spool and all graph state alone: a
    disable is not a delete, and there are zero AWS calls in this chain.

    @returns Counts per surface, safe to print
    """
    hooks = remove_hooks()
    mcp = remove_mcp()
    rebuild = rebuild_agent_config() if mcp else "skipped"
    steering = remove_steering()
    agents = remove_agent_mcp()
    out = {
        "hooks_removed": hooks,
        "mcp_removed": mcp,
        "rebuild": rebuild,
        "steering_removed": steering,
        "agent_mcp_removed": agents,
    }
    log(f"unwire_all: {out}")
    return out

# ============================================================================
# Skills — restore the symlinks KiroCrew's registration creates
# ============================================================================

#: Skill directories this app ships, relative to the app root (app.json's
#: ``skills`` list names the same paths): the backfill v2 bootstrap skill. An
#: edition adds its own through ``app_extensions()`` (``nmcore.extensions``).
SKILL_DIRS: tuple = ("skills/neptune-memory-bootstrap",)


def install_skills(app_root: Path, crew_dir: Path | None = None,
                   skill_dirs: tuple | None = None) -> dict:
    """Recreate the skill symlinks under ``<crew>/skills/``.

    ``skill_dirs`` (relative to ``app_root``) defaults to the app's own plus
    the edition's (``nmcore.extensions.skill_dirs``).

    KiroCrew's registration (enable) links each declared skill twice — a
    namespaced ``skills/<app>/<skill>`` and a flat ``skills/<skill>`` — and
    nothing else re-creates them: neither Rewire nor a Maintenance run did, so
    a missing link (a hand deletion, a moved crew home, a registration that
    ran before the skill dir existed) stayed missing until a disable/enable.
    This mirrors that convention exactly so the two writers never disagree.

    Refuses to replace a REAL directory at either path — a user's own skill
    dir of the same name is not this app's to clobber; only symlinks (ours or
    stale) are replaced.

    @returns ``{linked: [names], skipped: [(name, reason)]}``
    """
    from . import kirocrew_config_dir

    crew = crew_dir or kirocrew_config_dir()
    skills_root = crew / "skills"
    ns_dir = skills_root / "neptune-memory"
    linked: list[str] = []
    skipped: list[tuple[str, str]] = []
    try:
        ns_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"linked": linked, "skipped": [("*", f"cannot create {ns_dir}: {exc}")]}
    if skill_dirs is None:
        from .extensions import skill_dirs as _edition_skill_dirs  # noqa: PLC0415

        skill_dirs = _edition_skill_dirs()
    for rel in skill_dirs:
        target = (app_root / rel).resolve()
        name = target.name
        if not target.is_dir():
            skipped.append((name, f"skill dir missing: {target}"))
            continue
        ok = True
        for link in (ns_dir / name, skills_root / name):
            if link.is_symlink():
                if Path(os.readlink(link)) == target or link.resolve() == target:
                    continue
                try:
                    link.unlink()
                except OSError as exc:
                    skipped.append((name, f"cannot replace stale link {link}: {exc}"))
                    ok = False
                    continue
            elif link.exists():
                skipped.append((name, f"{link} is a real directory, not replaced"))
                ok = False
                continue
            try:
                link.symlink_to(target)
            except OSError as exc:
                skipped.append((name, f"cannot link {link}: {exc}"))
                ok = False
        if ok:
            linked.append(name)
    return {"linked": linked, "skipped": skipped}
