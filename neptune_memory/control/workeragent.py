# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The checkout-local kiro-cli agent config the supervisor's workers run.

``bin/worker-loop`` runs an anonymous kiro worker with
``<checkout>/.kiro/agents/<worker_agent>.json`` only: it copies that file into
the run dir so kiro-cli never loads the GLOBAL agent of that name,
and it fails the task when the file is missing or unusable.
``bin/setup`` writes that file; a control-center-only install
(``neptune-memory setup``, which runs ``bin/setup --bootstrap-only``) did not,
so every task a supervisor claimed was marked failed.

This module writes it in the launcher form every harness binding uses:

* ``mcpServers["neptune-memory"]`` = ``<checkout>/bin/neptune-memory mcp serve
  --harness kiro-cli --agent worker``. ``worker`` is the SoftwareAgent name
  worker-loop gives kiro workers; kiro-cli V3 passes the
  server only the config's env block, so the name has to be in the argv.
  worker-loop adds the supervisor's graph identity (``NEPTUNE_GRAPH_ID``, the
  region and profile it runs with) to the staged copy's env block, so the
  server resolves the supervisor's graph, not ``current_graph``.
* ``userPromptSubmit`` / ``stop`` / ``preToolUse`` / ``postToolUse`` hooks =
  ``<launcher> hook prompt|stop|tool-pre|tool-post --harness kiro-cli --agent
  <worker_agent>``. The launcher keys the hooks'
  state folder by that agent stem, which is where worker-loop saves the prompt
  (``_stop_hook_agent`` reads the ``--agent`` of the stop hook).

Ownership: the file is rewritten only when it is ours (the description marker
plus a launcher MCP entry). A config ``bin/setup`` wrote (``…/bin/mcp-server``)
is the user's and is left alone; so is anything else, which ``doctor`` reports.

Name: :func:`agent_name`. A ``supervisor.worker_agent`` other than the default
is used as configured. Otherwise a checkout whose ``NeptuneMemory.json`` is
``bin/setup``'s (or another launcher config) keeps that name, and everything
else gets :data:`WORKER_AGENT`, not ``NeptuneMemory``: a config named
``NeptuneMemory`` in the checkout is what an interactive ``kiro-cli --agent
NeptuneMemory`` started there loads instead of the user's global agent (none of
its other MCP servers, no steering). ``bin/worker-supervisor`` applies the same rule
when it is started without ``--worker-agent`` (the control center passes
none), so it launches workers under the name of the file written here.

It is written by ``setup``, after an applied update, and before the daemon or
``supervisor start`` launches a supervisor (an install updated by older code
gets it on the next supervisor tick). Writing is idempotent: an unchanged
file is not rewritten.

@module neptune_memory.control.workeragent
"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path

from . import envbuild, fsutil, output, paths

#: Marks a config this module wrote (``description`` field).
MARKER = "NeptuneMemory control center worker agent"
#: The SoftwareAgent name of a kiro worker's MCP server (bin/worker-loop sets
#: the same name in the kiro child's env).
WORKER_SOFTWARE_AGENT = "worker"
#: ``config.yaml`` supervisor.worker_agent default (neptune_memory/config.py).
DEFAULT_AGENT = "NeptuneMemory"
#: The name the control center gives the worker config when none is configured.
WORKER_AGENT = "NeptuneMemoryWorker"
#: worker-loop's own agent-name rule (``_stage_agent_config``).
AGENT_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

#: kiro-cli hook budgets, as the kiro-cli adapter writes them.
HOOK_TIMEOUT_MS = 15000
PROMPT_MAX_OUTPUT = 20000
#: kiro-cli hook event -> launcher event.
HOOK_EVENTS = {"userPromptSubmit": "prompt", "stop": "stop",
               "preToolUse": "tool-pre", "postToolUse": "tool-post"}

SECTION = "services"


def configured_name() -> str:
    """``config.yaml`` supervisor.worker_agent, or "".

    The control core runs before (or without) a healthy venv, where
    ``neptune_memory.config`` cannot import (it needs PyYAML): "" then, as
    for a value worker-loop would refuse."""
    try:
        from neptune_memory.config import load_config

        name = str((load_config().get("supervisor") or {}).get("worker_agent") or "")
    except Exception:  # noqa: BLE001 — no yaml, an invalid config.yaml
        return ""
    return name if AGENT_RE.fullmatch(name) else ""


def resolve(root, configured: str) -> str:
    """The agent supervisor workers of checkout *root* run as (module doc).

    ``bin/setup`` writes ``worker_agent: NeptuneMemory`` into config.yaml with
    the other defaults, so the default value cannot mean "the user chose it":
    only another name is the user's choice."""
    if configured and configured != DEFAULT_AGENT and AGENT_RE.fullmatch(configured):
        return configured
    if root is not None:
        legacy = config_path(root, DEFAULT_AGENT)
        try:
            if legacy.is_file() and not legacy.is_symlink():
                doc, err = fsutil.read_json(legacy)
                if not err and _owner(doc) in ("bin-setup", "launcher"):
                    return DEFAULT_AGENT   # a config bin/setup wrote: keep the name it runs
        except OSError:
            pass
    return WORKER_AGENT


def agent_name(root: Path | None = None) -> str:
    """:func:`resolve` for *root* (default: this checkout) and config.yaml."""
    root = Path(root) if root is not None else paths.checkout_root()
    return resolve(root, configured_name())


def config_path(root: Path, agent: str) -> Path:
    return Path(root) / ".kiro" / "agents" / f"{agent}.json"


def _hook_command(launcher: str, event: str, agent: str) -> str:
    argv = [launcher, "hook", event, "--harness", "kiro-cli", "--agent", agent]
    return " ".join(shlex.quote(t) for t in argv)


def desired(root: Path, agent: str) -> dict:
    """The config for *agent* in checkout *root*. Raises ``ValueError`` when
    the checkout has no launcher."""
    launcher = paths.launcher(Path(root))
    if launcher is None:
        raise ValueError(f"no launcher at {Path(root) / 'bin' / 'neptune-memory'}")
    # Nothing from the caller's environment: the file must not look stale to
    # a caller with another environment. The worker's server reads
    # the supervisor's registry because worker-loop copies the supervisor's
    # NEPTUNE_MEMORY_CONTROL_DIR into the staged copy (services._PASS_PATH_ENV).
    env = {k: "${" + k + "}" for k in envbuild.passthrough_env()}
    hooks = {}
    for kiro_event, event in HOOK_EVENTS.items():
        h = {"command": _hook_command(str(launcher), event, agent), "timeout_ms": HOOK_TIMEOUT_MS,
             "description": "NeptuneMemory control center"}
        if kiro_event == "userPromptSubmit":
            h["max_output_size"] = PROMPT_MAX_OUTPUT
        hooks[kiro_event] = [h]
    return {
        "name": agent,
        "description": f"{MARKER} (bin/worker-loop runs it; rewritten by neptune-memory setup and update)",
        "tools": ["@builtin", "@neptune-memory"],
        "mcpServers": {"neptune-memory": {
            "command": str(launcher),
            "args": ["mcp", "serve", "--harness", "kiro-cli", "--agent", WORKER_SOFTWARE_AGENT],
            "env": env}},
        "hooks": hooks,
    }


def _owner(doc: object) -> str:
    """ours | bin-setup | launcher (a launcher entry we did not write) | foreign."""
    if not isinstance(doc, dict):
        return "foreign"
    from .adapters import base

    servers = doc.get("mcpServers")
    entry = servers.get(base.SERVER_NAME) if isinstance(servers, dict) else None
    owner = base.mcp_entry_owner(entry) if entry is not None else "foreign"
    marked = MARKER in str(doc.get("description") or "")
    if owner == "launcher":
        return "ours" if marked else "launcher"
    if marked and base.launcher_shaped(entry):
        # Our marker in the checkout's own config, with a launcher that is
        # gone (the checkout moved): still ours, and rewritten whole from
        # desired(), so nothing of the old entry survives.
        return "ours"
    return owner


def _hook_commands(doc: dict) -> list:
    """``(event, command)`` of every hook, object or array form, sorted."""
    out = []
    hooks = doc.get("hooks")
    if isinstance(hooks, dict):
        for event, lst in hooks.items():
            for item in lst if isinstance(lst, list) else []:
                if isinstance(item, dict):
                    out.append((str(event), str(item.get("command") or "")))
    elif isinstance(hooks, list):
        for item in hooks:
            if isinstance(item, dict):
                action = item.get("action") if isinstance(item.get("action"), dict) else {}
                out.append((str(item.get("trigger") or ""), str(action.get("command") or item.get("command") or "")))
    return sorted(out)


def _signature(doc: dict) -> tuple:
    """What must match for an existing file of ours to count as current.

    kiro-cli re-renders agent configs (array hook form, key order), so a whole-
    document comparison would rewrite the file on every tick."""
    server = (doc.get("mcpServers") or {}).get("neptune-memory") or {}
    return (server.get("command"), list(server.get("args") or []), dict(server.get("env") or {}),
            _hook_commands(doc), list(doc.get("tools") or []))


def ensure(root: Path | None = None, *, agent: str = "") -> dict:
    """Write or refresh the worker agent config. Never raises.

    @returns ``{ok, action, path, detail}``; action is ``written``,
        ``current``, ``kept`` (a config someone else owns) or ``skipped``.
    """
    root = Path(root) if root is not None else paths.checkout_root()
    out = {"ok": False, "action": "skipped", "path": "", "detail": ""}
    if root is None:
        out["detail"] = "no checkout"
        return out
    agent = agent or agent_name(root)
    out = _ensure(root, agent, out)
    if out["ok"] and agent == DEFAULT_AGENT and _retire_ours(root, WORKER_AGENT):
        # The name resolved back to bin/setup's NeptuneMemory: the worker
        # config this module wrote earlier is unused, and bin/setup
        # --global-agents must find nothing of ours to publish.
        out["detail"] += f"; removed this module's unused {WORKER_AGENT}.json"
    elif out["ok"] and agent != DEFAULT_AGENT and _retire_ours(root, DEFAULT_AGENT):
        # The old name this module wrote shadows the user's global agent. It
        # is retired whenever the worker config is in place, not only when it
        # is (re)written: a worker config already current left it forever.
        out["detail"] += f"; removed this module's old {DEFAULT_AGENT}.json"
    return out


def _ensure(root: Path, agent: str, out: dict) -> dict:
    path = config_path(root, agent)
    out["path"] = str(path)
    try:
        want = desired(root, agent)
        real_parent = os.path.realpath(path.parent)
        real_root = os.path.realpath(root)
        if os.path.commonpath([real_parent, real_root]) != real_root:
            # A link at .kiro or .kiro/agents must not carry the write outside the checkout.
            out["detail"] = f"{path.parent} resolves outside the checkout ({real_parent}) — not written"
            return out
        if path.is_symlink():
            out["detail"] = f"{path} is a symlink — not written"
            return out
        doc, err = fsutil.read_json(path) if path.exists() else (None, "")
        if err:
            # Never overwrite a config we cannot parse (fsutil.read_json_text).
            out["detail"] = f"{path} unreadable ({err}) — left alone"
            return out
        if doc is not None:  # None: missing (or removed since exists())
            owner = _owner(doc)
            if owner != "ours":
                ok = owner in ("bin-setup", "launcher")
                out.update(ok=ok, action="kept",
                           detail=f"{owner} config kept" if ok
                           else f"{path} has no NeptuneMemory MCP entry worker-loop can run — left alone")
                return out
            if _signature(doc) == _signature(want):
                out.update(ok=True, action="current", detail="current")
                return out
        fsutil.atomic_write_text(path, json.dumps(want, indent=2) + "\n", own=False, mode=0o600)
    except (OSError, ValueError, fsutil.UnsafePath) as exc:
        out["detail"] = f"{type(exc).__name__}: {exc}"
        return out
    out.update(ok=True, action="written", detail="written")
    return out


def _retire_ours(root: Path, name: str) -> bool:
    """Remove ``<name>.json`` when THIS module wrote it and it is not the name
    in use: a ``NeptuneMemory.json`` under the old name shadows the user's
    global agent for a ``kiro-cli --agent NeptuneMemory`` started in the
    checkout, and a ``NeptuneMemoryWorker.json`` left once bin/setup's
    ``NeptuneMemory.json`` took over is unused. Anything else there is kept."""
    legacy = config_path(root, name)
    try:
        if not legacy.is_file() or legacy.is_symlink():
            return False
        doc, err = fsutil.read_json(legacy)
        if err or _owner(doc) != "ours":
            return False
        legacy.unlink()
        return True
    except OSError:
        return False


def doctor_row(root: Path | None = None) -> dict:
    """The ``worker agent config`` row of the services section. Never raises."""
    name = "worker agent config"
    try:
        root = Path(root) if root is not None else paths.checkout_root()
        if root is None:
            return output.check(name, output.SKIP, "no checkout", "", SECTION)
        agent = agent_name(root)
        path = config_path(root, agent)
        if not path.exists():
            return output.check(name, output.WARN, f"{path} missing: supervisor workers fail every task",
                                "neptune-memory setup", SECTION)
        doc, err = fsutil.read_json(path)
        if err:
            return output.check(name, output.WARN, f"{path} unreadable ({err})", "", SECTION)
        owner = _owner(doc)
        if owner == "ours":
            current = _signature(doc) == _signature(desired(root, agent))
            return output.check(name, output.OK if current else output.WARN,
                                str(path) + ("" if current else " (stale: another launcher or agent)"),
                                "" if current else "neptune-memory setup", SECTION)
        if owner in ("bin-setup", "launcher"):
            return output.check(name, output.OK, f"{path} ({owner})", "", SECTION)
        return output.check(name, output.WARN, f"{path} has no NeptuneMemory MCP entry worker-loop can run",
                            "remove it, then run neptune-memory setup", SECTION)
    except Exception as exc:  # noqa: BLE001
        return output.check(name, output.WARN, f"{type(exc).__name__}: {exc}", "", SECTION)
