# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The launch contract every harness registers: ``mcp serve`` and ``hook``.

KiroCrew needed ``nm-kirocrew-mcp-shim`` because one agent config serves every
session, so identity and scope must be resolved when the server SPAWNS, not
when the config is written. That is true of every harness, so the control
center generalizes the shim: nothing graph-specific is baked into a harness
config, and ``graph use`` / ``scope bind`` take effect on the next spawn.

* ``mcp serve`` — resolve graph → build env → resolve scope → ensure the
  directory's USI session file (``session.py``) → ``execve`` the
  checkout's ``bin/mcp-server`` under its venv. No supervision layer, no extra
  resident process. With no graph, or a session file it cannot ensure, it
  exits 78 with a one-line remedy, so the harness shows the server as failed
  and says why. The session file (``neptune-memory-state/session-id``) is the
  only thing it writes in an unbound directory: it holds an id, no prompt text.
* ``hook <event>`` — resolve graph and scope, run the existing hook scripts
  of the event (``EVENT_SCRIPTS``: ``hooks/userPromptSubmit`` / ``hooks/stop``,
  token tracking, and tool-call capture on ``tool-pre`` / ``tool-post``, the
  set bin/setup registers) with the harness payload unchanged on stdin, relay
  the prompt/stop script's stdout (context injection), and **always exit
  0** with nothing on stderr. It does nothing at
  all — no child, no file — when:

  - no graph resolves;
  - the directory has no TRUSTED binding for that graph (registry docstring):
    an unbound directory is never injected into or captured, and no prompt text is written under it;
  - the KiroCrew gateway owns capture for this kiro-cli. The
    check runs HERE, in the launcher's own process, because the hook scripts'
    process-table walk deliberately stops at a Python parent
    (``host_capture._WRAPPERS``) — under the launcher their parent IS Python.

Both commands resolve with ``harness`` set, so ambient environment never
selects the graph for a harness session (``registry.resolve``).

@module neptune_memory.control.launch
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time

from . import envbuild, fsutil, paths, registry, session

#: Canonical hook events → the script that implements them (the one whose
#: stdout reaches the harness: the prompt hook's context injection).
HOOK_SCRIPTS = {"prompt": "userPromptSubmit", "stop": "stop"}

#: Canonical hook events → every script that runs for them, in order: the
#: same scripts bin/setup registers on the same events. Token tracking
#: (track-tokens.py) runs on prompt, every tool result and stop; tool-call
#: capture (tooltrap.py, the stop hook stages its JSONL as ToolAction
#: records) on both tool events. Only a HOOK_SCRIPTS script's stdout is relayed.
#: The scripts of one event share one budget and a later one is skipped when
#: it runs out, so the tool record goes first on tool-post: the stop hook
#: stages it, while track-tokens.py only counts.
EVENT_SCRIPTS = {
    "prompt": ("userPromptSubmit", "track-tokens.py"),
    "stop": ("stop", "track-tokens.py"),
    "tool-pre": ("tooltrap.py",),
    "tool-post": ("tooltrap.py", "track-tokens.py"),
}

#: Harness event names accepted as aliases of the canonical ones. Claude Code
#: sends a failed tool call as PostToolUseFailure; it runs the tool-post
#: scripts, as bin/setup's Claude hooks do.
EVENT_ALIASES = {
    "prompt": "prompt", "userpromptsubmit": "prompt", "user-prompt-submit": "prompt",
    "stop": "stop",
    "tool-pre": "tool-pre", "pretooluse": "tool-pre", "pre-tool-use": "tool-pre",
    "tool-post": "tool-post", "posttooluse": "tool-post", "post-tool-use": "tool-post",
    "posttoolusefailure": "tool-post",
}

#: Child budget, below every harness's own hook timeout (the entries adapters
#: write: kiro-cli 15 s, Claude Code 30 s). It covers every script of the event.
DEFAULT_HOOK_TIMEOUT_S = 13.0
#: The budget of a tool event: it runs on every tool call, so a slow hook
#: delays the agent each time (bin/setup gives tooltrap 5 s).
TOOL_HOOK_TIMEOUT_S = 5.0
#: A later script of an event is skipped when less than this is left.
_MIN_SCRIPT_BUDGET_S = 0.5

#: Largest stdin payload relayed to a hook (Claude sends a transcript PATH,
#: kiro-cli the response text; both are far below this).
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024

#: sysexits EX_CONFIG — the server cannot start without configuration.
EX_CONFIG = 78

_AGENT_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_LOG_BYTES = 512_000


def _log(msg: str) -> None:
    """Best-effort bounded local log; never stderr from a hook.

    Appended through fsutil.open_private_append: a FIFO or link planted at
    launch.log can never hang a hook or a server start, nor redirect the line
   ."""
    try:
        d = fsutil.ensure_private_dir(paths.log_dir())
        p = d / "launch.log"
        if p.is_file() and not p.is_symlink() and p.stat().st_size > _MAX_LOG_BYTES:
            os.replace(p, d / "launch.log.1")
        with fsutil.open_private_append(p) as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}\n".encode("utf-8", "replace"))
    except OSError:
        pass


def sanitize_agent(label: str) -> str:
    """Map any label to the hooks' ``[A-Za-z0-9_-]+`` agent grammar (they
    ``sys.exit`` on anything else)."""
    clean = _AGENT_SAFE_RE.sub("-", label or "").strip("-")[:64]
    return clean or "default"


#: The SoftwareAgent name of a harness that has no agent stem of its own,
#: as bin/setup writes it (CLAUDE_AGENT_IDENTITY).
HARNESS_AGENT_NAMES = {"claude-code": "claude-code"}


def harness_agent_name(harness: str) -> str:
    return HARNESS_AGENT_NAMES.get(harness or "", "")


def claude_project_dir(environ=None) -> str:
    """Claude Code's project root for this hook, or "".

    Claude Code starts the MCP server in the project root but puts the
    CURRENT directory in each hook payload, and that follows any `cd` the
    agent runs; it passes the root as CLAUDE_PROJECT_DIR. bin/setup's Claude
    hooks run in it via NEPTUNE_MEMORY_PROJECT_DIR: without it a `cd src`
    minted a second session in src/."""
    env = os.environ if environ is None else environ
    d = env.get("CLAUDE_PROJECT_DIR") or ""
    if d and os.path.isabs(d) and os.path.isdir(d):
        return os.path.normpath(d)
    return ""


def hook_agent(agent: str, harness: str, payload_doc: dict) -> str:
    """The per-turn state key the prompt and stop hooks share.

    kiro-cli: the agent stem the adapter baked in (one state dir per agent, as
    bin/setup's own hooks do). Claude Code has no agent stem and commonly runs
    several sessions in one directory, which would share one
    ``last-prompt.json`` and pair one session's prompt with another's
    response — so its key is per session.
    """
    if agent:
        return sanitize_agent(agent)
    sid = payload_doc.get("session_id") if isinstance(payload_doc, dict) else None
    if harness == "claude-code" and isinstance(sid, str) and sid:
        return "claude-" + hashlib.sha256(sid.encode("utf-8")).hexdigest()[:10]
    return sanitize_agent(harness or "default")


def _host_owns_capture() -> bool:
    """KiroCrew stand-down, evaluated in THIS process: our parent
    is the shell the harness ran the hook command in. host_capture prints a
    notice to stderr; hooks must not, so it is captured."""
    try:
        from neptune_memory.host_capture import host_managed_capture
    except Exception:
        return False
    buf = io.StringIO()
    try:
        with contextlib.redirect_stderr(buf):
            return bool(host_managed_capture(start_pid=os.getppid()))
    except Exception:
        return False


def _worker_decision(harness: str) -> bool:
    """The worker-context decision for this launch, made once.

    A harness launch is a worker turn only when ``NEPTUNE_TASK_ID`` is a valid
    task id AND ``worker-loop`` is an ancestor; when the variable is set but
    that does not hold, one launch.log line says why the normal TOFU gate
    applies instead."""
    worker = registry.worker_context(os.environ, harness=harness)
    if not worker and harness and (os.environ.get("NEPTUNE_TASK_ID") or "").strip():
        _log(f"harness={harness}: NEPTUNE_TASK_ID is set but no worker-loop ancestor (or a malformed "
             "task id) — treated as an interactive turn, the directory binding decides")
    return worker


# ------------------------------------------------------------------ mcp serve


def mcp_serve(*, graph_alias: str = "", agent: str = "", harness: str = "cli", argv_tail=()) -> int:
    """Resolve and exec the MCP server. Returns only on failure."""
    root = paths.checkout_root()
    py = paths.venv_python(root)
    if root is None or py is None:
        sys.stderr.write("neptune-memory: no usable checkout venv — run `neptune-memory setup`\n")
        return EX_CONFIG
    cwd = os.getcwd()
    try:
        data = registry.load()
    except registry.RegistryError as exc:
        sys.stderr.write(f"neptune-memory: {exc}\n")
        return EX_CONFIG
    worker = _worker_decision(harness)
    res = registry.resolve(flag_alias=graph_alias, cwd=cwd, data=data, harness=harness, worker=worker)
    if not res.ok:
        sys.stderr.write(f"neptune-memory: {res.describe()}\n")
        _log(f"mcp-serve harness={harness} refused: {res.describe()}")
        return EX_CONFIG
    scope = registry.resolve_scope(cwd, os.environ, res, data, harness=harness, worker=worker)
    if not worker:
        # USI: the server refuses to start without this directory's session
        # file, and the launcher is what guarantees it (session.py). A worker's
        # run dir already has one, written by worker-loop.
        try:
            sid, how = session.ensure(cwd, replace_committed=True)
        except session.SessionError as exc:
            sys.stderr.write(f"neptune-memory: session identity: {exc}\n")
            _log(f"mcp-serve harness={harness} refused: session identity: {exc}")
            return EX_CONFIG
        if how != "kept":
            _log(f"mcp-serve harness={harness}: session {sid} {how} for {cwd}")
    # Claude Code has no agent stem: without a name every graph write from it
    # was attributed to the SoftwareAgent "kiro-cli" (graph.py's default).
    # bin/setup bakes NEPTUNE_MEMORY_AGENT_NAME=claude-code for the same reason
    # (CLAUDE_AGENT_IDENTITY). Defaulted here, not in the harness entry, so
    # entries written before this fix get it without a rewrite.
    label = sanitize_agent(agent) if agent else harness_agent_name(harness)
    env = envbuild.build(res.entry, purpose="mcp", agent=label, scope_id=scope)
    if not scope and not worker:
        env.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    # The scope above went through the registry's trust rule: the server must
    # not fall back to reading the directory's scope-id file.
    from neptune_memory.state_trust import LAUNCHER_DECIDED_ENV
    env[LAUNCHER_DECIDED_ENV] = "1"
    if not worker:
        # Not a worker turn (_worker_decision): a leftover task id would link
        # this interactive session to that task (graph._get_session_id's task
        # edge).
        env.pop("NEPTUNE_TASK_ID", None)
    server = root / "bin" / "mcp-server"
    _log(f"mcp-serve harness={harness} graph={res.alias or res.entry.get('graph_id')} "
         f"source={res.source} scope={scope or 'unbound'}")
    try:
        # -I: no PYTHON* env, no user site, no script-dir/cwd on sys.path for
        # the server either; bin/mcp-server inserts the checkout
        # root itself. -u keeps stdio unbuffered as PYTHONUNBUFFERED would.
        os.execve(str(py), [str(py), "-I", "-u", str(server), *argv_tail], env)  # noqa: S606 — absolute paths
    except OSError as exc:
        sys.stderr.write(f"neptune-memory: cannot exec {py}: {exc}\n")
        return 126
    return 0  # pragma: no cover


# ----------------------------------------------------------------------- hook


def _read_payload(stream) -> bytes:
    try:
        raw = stream.buffer if hasattr(stream, "buffer") else stream
        data = raw.read(MAX_PAYLOAD_BYTES + 1)
    except (OSError, ValueError):
        return b""
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return data if len(data) <= MAX_PAYLOAD_BYTES else b""


def _payload_doc(payload: bytes) -> dict:
    try:
        doc = json.loads(payload.decode("utf-8")) if payload else {}
    except (UnicodeDecodeError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _run_hook_script(py, script, payload: bytes, env: dict, cwd: str, budget: float,
                     canon: str, harness: str, scope: str) -> bytes:
    """Run one hook script; its stdout (``b""`` on any failure, logged)."""
    try:
        proc = subprocess.run(  # noqa: S603 — argv list, no shell
            [str(py), "-I", str(script)], input=payload, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, cwd=cwd if os.path.isdir(cwd) else None,
            timeout=budget, check=False)
    except subprocess.TimeoutExpired:
        _log(f"hook {canon} harness={harness}: {script.name} timed out after {budget:.1f}s")
        return b""
    except OSError as exc:
        _log(f"hook {canon} harness={harness}: cannot run {script.name}: {exc}")
        return b""
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0 or err:
        tail = err.splitlines()[-1][:300] if err else ""
        _log(f"hook {canon} harness={harness} scope={scope}: {script.name} exited "
             f"{proc.returncode}" + (f": {tail}" if tail else ""))
    return proc.stdout or b""


def run_hook(event: str, *, graph_alias: str = "", agent: str = "", harness: str = "cli",
             stdin=None, stdout=None, timeout_s: float | None = None) -> int:
    """Run one hook. Always returns 0."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        canon = EVENT_ALIASES.get((event or "").lower())
        if canon is None:
            _log(f"hook harness={harness}: unsupported event {event!r} (no-op)")
            return 0
        payload = _read_payload(stdin)
        doc = _payload_doc(payload)
        root = paths.checkout_root()
        py = paths.venv_python(root)
        if root is None or py is None:
            _log(f"hook {canon}: no checkout venv (no-op)")
            return 0
        cwd = doc.get("cwd") if isinstance(doc.get("cwd"), str) and os.path.isabs(doc.get("cwd")) else os.getcwd()
        project_dir = claude_project_dir() if harness == "claude-code" else ""
        if project_dir:
            # The run directory is the project root, where the server runs and
            # its session file is, not wherever the agent cd'd to.
            cwd = project_dir
        try:
            data = registry.load()
        except registry.RegistryError as exc:
            _log(f"hook {canon}: {exc} (no-op)")
            return 0
        worker = _worker_decision(harness)
        res = registry.resolve(flag_alias=graph_alias, cwd=cwd, data=data, harness=harness, worker=worker)
        if not res.ok:
            return 0
        scope = registry.resolve_scope(cwd, os.environ, res, data, harness=harness, worker=worker)
        if not scope:
            return 0  # unbound / untrusted directory: nothing at all
        if _host_owns_capture():
            return 0
        if not worker:
            # The stop hook and capture need the session file too; a hook can
            # run in a bound directory before (or without) a server spawn there.
            # Its readers log warnings (an unsafe dir, a malformed file), and a
            # hook never writes stderr: they go to launch.log.
            buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(buf):
                    session.ensure(cwd)
            except session.SessionError as exc:
                _log(f"hook {canon} harness={harness}: session identity: {exc}")
            if buf.getvalue().strip():
                _log(f"hook {canon} harness={harness}: session identity: "
                     f"{buf.getvalue().strip().splitlines()[-1][:300]}")
        env = envbuild.build(res.entry, purpose="hook", scope_id=scope)
        if not worker:
            env.pop("NEPTUNE_TASK_ID", None)  # as mcp serve: never a stray task link
        # The hooks' one worker signal: set exactly
        # when this launch decided it is a worker turn, and an inherited one
        # dropped otherwise. NEPTUNE_MEMORY_SCOPE_ID above is the directory's
        # scope for every bound turn, interactive ones too, so it cannot say
        # which turns are a worker's.
        if worker:
            env["NEPTUNE_WORKER_MODE"] = "1"
        else:
            env.pop("NEPTUNE_WORKER_MODE", None)
        env["NEPTUNE_MEMORY_AGENT"] = hook_agent(agent, harness, doc)
        # The graph identity of the hook-side writers, for every harness: the
        # name mcp serve gives the server (the agent stem, or Claude Code's
        # "claude-code"), so the stop hook's Interactions attribute the
        # Session to the same SoftwareAgent as the server's (it was set for
        # Claude Code only, so a kiro-cli session got two: the stem and
        # graph.py's default "kiro-cli").
        # setdefault keeps a worker's inherited name, as envbuild does.
        label = sanitize_agent(agent) if agent else harness_agent_name(harness)
        if label:
            env.setdefault("NEPTUNE_MEMORY_AGENT_NAME", label)
        # The hook scripts tell Claude Code from kiro-cli (whose V3 sends the
        # same event names) by NEPTUNE_MEMORY_CLIENT, which bin/setup's own
        # Claude hook commands carry. Without it a Claude
        # <task-notification> turn was saved as the user's prompt. Other
        # harnesses: the environment is left exactly as it was.
        if harness == "claude-code":
            env["NEPTUNE_MEMORY_CLIENT"] = "claude-code"
            # As bin/setup's Claude hooks: the project root the hooks key
            # their state on (the agent name is set above).
            if project_dir:
                env["NEPTUNE_MEMORY_PROJECT_DIR"] = project_dir
        if timeout_s is not None:
            budget = timeout_s
        else:
            budget = TOOL_HOOK_TIMEOUT_S if canon.startswith("tool-") else DEFAULT_HOOK_TIMEOUT_S
        deadline = time.monotonic() + budget
        for name in EVENT_SCRIPTS[canon]:
            script = root / "hooks" / name
            left = deadline - time.monotonic()
            if left < _MIN_SCRIPT_BUDGET_S:
                _log(f"hook {canon} harness={harness}: no budget left for {name} (skipped)")
                break
            if not script.is_file():
                # An older or trimmed checkout without this script: the event's
                # other scripts still run.
                _log(f"hook {canon} harness={harness}: {name} missing (skipped)")
                continue
            out = _run_hook_script(py, script, payload, env, cwd, left, canon, harness, scope)
            if out and name == HOOK_SCRIPTS.get(canon):
                try:
                    if hasattr(stdout, "buffer"):
                        stdout.buffer.write(out)
                    else:
                        stdout.write(out.decode("utf-8", "replace"))
                    stdout.flush()
                except (OSError, ValueError):
                    pass
    except Exception as exc:  # the contract: a hook never fails a turn
        _log(f"hook {event}: internal error {type(exc).__name__}: {exc}")
    return 0
