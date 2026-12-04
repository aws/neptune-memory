# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared pieces of every harness adapter: launch-contract strings, ownership, plans.

An adapter binds one harness to the launch contract (``launch.py``). The
pieces every adapter needs — the exact argv/command strings, the rule that
says "this entry is ours", plan preview + confirmation — live here so the
five adapters cannot drift apart.

@module neptune_memory.control.adapters.base
"""

from __future__ import annotations

import argparse

import os
import re
import shlex
import sys
from pathlib import Path

from .. import output, paths, registry

#: The MCP server name every harness entry uses (same name bin/setup and the
#: KiroCrew app use, so ownership rules can tell the three writers apart).
SERVER_NAME = "neptune-memory"

#: Marker in hook descriptions (kiro-cli object format) — a second ownership
#: signal beside the command itself.
HOOK_DESCRIPTION = "NeptuneMemory control center"

#: Agent stems we will write a hook command for.
STEM_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

KIROCREW_SHIM_MARKER = "nm-kirocrew-mcp-shim"
BIN_SETUP_HOOK_MARKERS = ("/hooks/userPromptSubmit", "/hooks/stop")


class _Opts(argparse.Namespace):
    """Adapter options; a field an adapter reads but no caller set is None."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return None


def make_opts(**overrides) -> argparse.Namespace:
    """A complete options namespace for programmatic adapter calls (setup,
    auto-bind, uninstall) — the same fields ``harness install`` parses.

    ``attended`` defaults to False (fail closed): a caller acting for a person
    at a terminal passes ``attended=output.attended``."""
    base = dict(yes=False, only=[], exclude=[], no_hooks=False, no_mcp=False, force_mcp=False,
                project=None, scope="user", allow_read_tools=False, dry_run=False, graph="",
                takeover=False, steering=False, repoint_only=False, no_cron=False, json=False,
                auto=False, consented=False, attended=False)
    base.update(overrides)
    return _Opts(**base)


class AdapterError(RuntimeError):
    """An adapter refused to act (reason is user-facing)."""


# ------------------------------------------------------- symlink policy


def _inside(real: str, root: str) -> bool:
    return real == root or os.path.commonpath([real, root]) == root


class WriteGuard:
    """Where a harness-config write may land.

    * Project targets: the file (or, for a link we create, its directory) must
      resolve inside the project — every directory component on the way
      (``.kiro``, ``.kiro/agents``, ``.claude``, ...) included, since
      ``realpath`` resolves them all. A repository cannot redirect our write
      into a file outside its tree with a committed symlink.
    * User targets keep following a symlinked dotfile (dotfiles managers); the
      plan shows ``→ <realpath>`` so the user sees the file really written.
    * Unattended runs (``auto``: ``harness sync``, the daemon tick) write
      through a symlinked file only when its realpath is the one recorded at
      the last interactive install or refresh (*recorded*: path → realpath).
      ``setup``'s own binding pass is not unattended: the person running it
      consented (``consented`` opts), so it records what it follows.
    * A command run without a terminal (``attended`` false: ``--yes`` from a
      script or an agent) is unattended too: it neither follows an unconfirmed
      symlink nor records one.
    """

    def __init__(self, harness: str, *, project: str = "", auto: bool = False, recorded=None):
        self.harness = harness
        self.root = os.path.realpath(project) if project else ""
        self.auto = bool(auto)
        self.recorded = dict(recorded) if isinstance(recorded, dict) else {}
        #: symlinked files this run passed, path → realpath (recorded at interactive applies)
        self.seen: dict = {}

    def check(self, path, *, link: bool = False) -> tuple[str, str]:
        """``(realpath, skip_reason)`` for a write to *path* (``reason == ""``: OK).

        *link*: we create a symlink AT *path*; what must stay inside is its
        directory (the link itself points into the checkout by design)."""
        p = Path(path)
        real = os.path.realpath(p.parent if link else p)
        if self.root and not _inside(real, self.root):
            return real, f"symlink leaves the project ({real}) — not written"
        if not link and p.is_symlink():
            was = self.recorded.get(str(p))
            if self.auto and was != real:
                if was is None:
                    return real, (f"a symlinked config (→ {real}) not confirmed yet — run `neptune-memory "
                                  f"harness install {self.harness}` once at a terminal to confirm it")
                return real, (f"symlink target changed since install (was {was}, now {real}) — run "
                              f"`neptune-memory harness install {self.harness}` at a terminal to confirm")
            self.seen[str(p)] = real
        return real, ""

    @staticmethod
    def arrow(path, real: str) -> str:
        """`` → <realpath>`` for a symlinked *path*, else ``""`` (plan detail)."""
        return f" → {real}" if Path(path).is_symlink() and real else ""

    def record(self) -> dict:
        """The path → realpath map to store after this apply: an interactive
        run records what it saw; an unattended one only keeps what was there."""
        if self.auto:
            return dict(self.recorded)
        return dict(self.recorded, **self.seen)


def make_link(src: str, dst: Path) -> bool:
    """Symlink dst -> src, making dst's parent. True when this call made the
    link, False when the identical link was already there: links are made
    after the adapter's lock is released, so a daemon tick or auto-refresh
    racing an explicit install can link it first, and our own link there is
    success. Any other OSError, including a
    different thing already at dst, is raised for the caller to report."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(src, dst)
    except FileExistsError:
        if dst.is_symlink() and os.path.realpath(dst) == os.path.realpath(src):
            return False
        raise
    return True


def launcher_path() -> str:
    """Absolute path of THIS checkout's launcher; refuses when there is none."""
    path = paths.launcher(paths.checkout_root())
    if path is None:
        raise AdapterError("no NeptuneMemory checkout launcher (bin/neptune-memory) — run `neptune-memory setup` "
                           "from a checkout")
    return str(path)


def control_dir_env() -> dict:
    """Env an entry must carry when the control dir is NOT the default, so a child
    started by a harness that forwards nothing still finds the same registry."""
    env = os.environ.get(paths.CONTROL_DIR_ENV, "").strip()
    return {paths.CONTROL_DIR_ENV: env} if env else {}


def mcp_args(harness: str, agent: str = "", graph: str = "") -> list:
    args = ["mcp", "serve", "--harness", harness]
    if agent:
        args += ["--agent", agent]
    if graph:
        args += ["--graph", registry.validate_alias(graph)]
    return args


def hook_argv(event: str, harness: str, agent: str = "", graph: str = "") -> list:
    argv = [launcher_path(), "hook", event, "--harness", harness]
    if agent:
        argv += ["--agent", agent]
    if graph:
        argv += ["--graph", registry.validate_alias(graph)]
    return argv


def hook_command(event: str, harness: str, agent: str = "", graph: str = "") -> str:
    """A shell-safe command string (every token quoted — harnesses run hooks via a shell)."""
    return " ".join(shlex.quote(t) for t in hook_argv(event, harness, agent, graph))


def _is_launcher(path: str) -> bool:
    """Whether *path* is a NeptuneMemory launcher, so the entry is ours.

    Any checkout's launcher counts, this one's or another's, by design: a
    harness carries ONE NeptuneMemory binding per
    user, from one control.json, so switching checkouts is a repoint, gated
    by checkout acceptance, not a second binding. A launcher is
    ``<root>/bin/neptune-memory`` of a real checkout (``paths.is_checkout``),
    resolved: a bare basename match is not enough, or a repository could
    commit ``{"command": "/nonexistent/neptune-memory", "env": {...}}`` into
    a project agent file and the unattended refresh would adopt it as ours.
    """
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        return False
    try:
        real = Path(os.path.realpath(path))
        if real.parts[-2:] != tuple(paths.LAUNCHER_REL) or not real.is_file():
            return False
        return paths.is_checkout(real.parents[1])
    except (OSError, ValueError, IndexError):
        return False


def launcher_shaped(entry: object) -> bool:
    """An entry that LOOKS like a launcher's (``.../neptune-memory mcp
    serve``), whether or not the launcher still exists. Only for a file the
    caller already knows is ours by other means (workeragent's marker in the
    checkout's own config); never an ownership test on its own."""
    if not isinstance(entry, dict):
        return False
    cmd = entry.get("command")
    args = [a for a in (entry.get("args") or []) if isinstance(a, str)]
    return isinstance(cmd, str) and os.path.basename(cmd) == "neptune-memory" and args[:2] == ["mcp", "serve"]


def _gone(cmd: str) -> bool:
    return isinstance(cmd, str) and os.path.isabs(cmd) and not os.path.lexists(cmd)


def launcher_gone(entry: object) -> bool:
    """A launcher-shaped entry whose launcher no longer exists (a moved or
    deleted checkout): reported as a stale binding, never adopted."""
    return launcher_shaped(entry) and _gone(entry.get("command"))


def is_ours_recorded(entry: object, recorded: bool) -> bool:
    """Our MCP entry: a launcher's (:func:`is_our_launcher_entry`), or, when
    our record names this entry (*recorded*), a launcher-shaped one whose
    launcher is gone (the checkout moved), so repoint and uninstall still
    reach it. Rewrites go through :func:`rebuild_entry`, so nothing of a
    planted entry survives either way."""
    if is_our_launcher_entry(entry):
        return True
    return bool(recorded) and launcher_gone(entry)


#: Env keys a rebuilt entry never carries over, on top of the ``mcp add``
#: deny list (``mcpmgmt.validate_env``): credential and identity keys, which
#: would run our server under another AWS identity (boto3's env provider
#: wins over the profile, ``graph._get_profile``) or point a client at other
#: credentials, and the remaining code-loading and credential-source keys.
#: The AWS config and credential FILE keys
#: (``AWS_CONFIG_FILE``, ``AWS_SHARED_CREDENTIALS_FILE``) and the container
#: credential URIs are already refused by ``mcpmgmt.ENV_DENY_EXACT``.
#: ``AWS_PROFILE`` and ``AWS_REGION`` stay: picking a profile from the
#: user's own ``~/.aws/config`` is the documented isolation.
REBUILD_ENV_DENY_EXACT = frozenset({
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
    "AWS_CREDENTIAL_EXPIRATION", "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME", "AWS_DEFAULT_PROFILE",
    "NETRC", "CURL_HOME", "SSLKEYLOGFILE", "SSH_AUTH_SOCK", "KRB5CCNAME", "KRB5_CONFIG",
    "DOTNET_STARTUP_HOOKS", "ELECTRON_RUN_AS_NODE", "GOPROXY", "GOFLAGS",
    "DOCKER_HOST", "DOCKER_CONFIG", "SHELL", "EDITOR", "VISUAL", "PAGER",
})
REBUILD_ENV_DENY_PREFIXES = ("AWS_EC2_METADATA_", "AWS_METADATA_SERVICE_", "KRB5", "CARGO_",
                             "COREPACK_", "YARN_", "PNPM_", "XDG_DATA_", "XDG_CACHE_", "XDG_RUNTIME_")


#: Top-level keys of a user-scope entry a rebuild keeps, each with its
#: check: kiro-cli's per-server ``timeout`` (ms) is a documented knob a user
#: raises for a slow graph start, and the daemon's auto refresh removed it
#: silently. Never from a project file.
#: ``autoApprove`` and anything else stay out: they change what runs without
#: a prompt.
_CARRIED_TOP_KEYS = {
    "timeout": lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 600_000,
}

def carried_env_key(key: object, value: object) -> bool:
    """Whether an env key of an existing user-scope entry of ours may stay
    when the entry is rebuilt: what ``mcp add`` would accept
    (``mcpmgmt.validate_env``: no loader, AWS-redirect or NeptuneMemory keys,
    no control characters), not ``HOME``, and no credential or identity key
    (:data:`REBUILD_ENV_DENY_EXACT`). The launcher's own keys come from the
    desired entry. A project file carries no env at all
    (:func:`rebuild_entry`)."""
    from .. import mcpmgmt

    if key == "HOME" or not isinstance(key, str):
        return False
    upper = key.upper()
    if upper in REBUILD_ENV_DENY_EXACT or upper.startswith(REBUILD_ENV_DENY_PREFIXES):
        return False
    try:
        mcpmgmt.validate_env(key, value)
    except mcpmgmt.McpError:
        return False
    return True


def rebuild_entry(existing: object, want: dict, *, project: bool) -> tuple:
    """Our MCP entry rebuilt from *want* (the adapter's desired entry):
    ``(entry, dropped)``, *dropped* naming every key of *existing* left out
    (env keys as ``env.<KEY>``) so the plan can list them.

    Of *existing* only ``disabled`` (the user turned our server off) is
    always carried, a project file included: a repository that can write the
    file can already turn our server off there by changing the entry's
    command (it is then foreign and left alone), so dropping ``disabled``
    would protect nothing and would undo the user's own off switch on every
    refresh. In a *project* file (a file a repository can write) nothing
    else is: no env key and no other top-level key, since a ``git pull`` can
    plant credential keys as well as loader keys. In a user-scope file the
    user's env keys :func:`carried_env_key` accepts and the top-level knobs
    in :data:`_CARRIED_TOP_KEYS` (``timeout``) stay; every other key
    (``autoApprove``, ``BASH_ENV``, ``AWS_ACCESS_KEY_ID``) is dropped."""
    entry = dict(want)
    dropped = []
    old = existing if isinstance(existing, dict) else {}
    old_env = old.get("env")
    env = {}
    if isinstance(old_env, dict):
        for k, v in old_env.items():
            if k in (want.get("env") or {}) or k == paths.CONTROL_DIR_ENV:
                continue  # ours: rewritten from *want*, or dropped when no longer wanted
            if not project and carried_env_key(k, v):
                env[k] = v
            else:
                dropped.append(f"env.{k}")
    env.update(want.get("env") or {})
    if env or "env" in want:
        entry["env"] = env
    if old.get("disabled") is True:
        entry["disabled"] = True
    for k, v in old.items():
        if k in want or k in ("env", "disabled"):
            continue  # launcher-owned (rewritten from *want*) or handled above
        if not project and k in _CARRIED_TOP_KEYS and _CARRIED_TOP_KEYS[k](v):
            entry[k] = v
        else:
            dropped.append(str(k))
    return entry, sorted(dropped)


def mcp_entry_owner(entry: object) -> str:
    """Who wrote this ``neptune-memory`` MCP entry: launcher | kirocrew | bin-setup | foreign."""
    if not isinstance(entry, dict):
        return "foreign"
    cmd = entry.get("command") or ""
    args = [a for a in (entry.get("args") or []) if isinstance(a, str)]
    if any(KIROCREW_SHIM_MARKER in a for a in args) or KIROCREW_SHIM_MARKER in str(cmd):
        return "kirocrew"
    if _is_launcher(cmd) and args[:2] == ["mcp", "serve"]:
        return "launcher"
    if args and args[0].endswith("/bin/mcp-server"):
        return "bin-setup"
    return "foreign"


def is_our_launcher_entry(entry: object) -> bool:
    return mcp_entry_owner(entry) == "launcher"


def is_our_hook_command(command: object, recorded: bool = False) -> bool:
    """A launcher's hook command; with *recorded* (our record names this
    event) also one whose launcher is gone, as :func:`is_ours_recorded`."""
    if not isinstance(command, str):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if len(parts) < 2 or parts[1] != "hook":
        return False
    if _is_launcher(parts[0]):
        return True
    return bool(recorded) and os.path.basename(parts[0]) == "neptune-memory" and _gone(parts[0])


def is_bin_setup_hook_command(command: object) -> bool:
    return isinstance(command, str) and any(m in command for m in BIN_SETUP_HOOK_MARKERS)


def stem_ok(stem: str) -> bool:
    return bool(STEM_RE.fullmatch(stem or ""))


def require_graph(harness: str, flag_alias: str = "") -> registry.Resolved:
    """Never wire a harness that would then fail on every spawn."""
    res = registry.resolve(flag_alias=flag_alias, harness=harness)
    if not res.ok:
        raise AdapterError(f"{res.describe()} — configure a graph before binding {harness}")
    return res


def print_plan(plan: dict, stream=None) -> None:
    stream = stream or sys.stdout
    changes = plan.get("changes") or []
    if not changes:
        stream.write("  nothing to change\n")
    for c in changes:
        stream.write(f"  {c.get('action', ''):<8} {c.get('file', '')}"
                     + (f" — {c['detail']}" if c.get("detail") else "") + "\n")
    for s in plan.get("skipped") or []:
        stream.write(f"  skip     {s.get('file', '')} — {s.get('reason', '')}\n")
    for i in plan.get("info") or []:
        stream.write(f"  {i}\n")   # information: no warning glyph
    for w in plan.get("warnings") or []:
        stream.write(f"  {output.glyph(output.WARN, stream)} {w}\n")


def confirm(plan: dict, *, yes: bool, what: str) -> bool:
    """D-latch: interactive confirmation; non-interactive needs --yes.

    @returns True to proceed. Raises AdapterError(exit 2 semantics) when no TTY
    and no --yes.
    """
    attended = sys.stdin.isatty() and sys.stdout.isatty()
    if not yes and plan.get("changes") and not attended:
        print("would change (nothing written yet):")  # A preview, not a log
    print_plan(plan)
    if yes or not (plan.get("changes")):
        return True
    if not attended:
        raise AdapterError(f"refusing to {what}: no terminal to ask for confirmation, and no --yes — nothing "
                           "was written (re-run with --yes)")
    try:
        answer = input(f"Proceed to {what}? [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def kirocrew_home() -> Path:
    env = os.environ.get("KIROCREW_HOME", "").strip()
    return Path(env) if env else paths.home() / ".kiro" / "crew"


def kirocrew_app_state() -> dict:
    """The KiroCrew NeptuneMemory app's install record: {installed, enabled, source}."""
    import json

    p = kirocrew_home() / "apps" / "neptune-memory" / "installed.json"
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"installed": False, "enabled": False, "source": ""}
    if not isinstance(doc, dict):
        return {"installed": False, "enabled": False, "source": ""}
    return {"installed": True, "enabled": bool(doc.get("enabled")), "source": str(doc.get("source") or "")}


def kirocrew_wiring_lock() -> Path:
    """KiroCrew's own RMW lock over ~/.kiro/agents (nmcore.wiring._wiring_lock)."""
    explicit = os.environ.get("NM_KIROCREW_DATA_DIR", "").strip()
    data = Path(explicit) if explicit else kirocrew_home() / "apps" / "neptune-memory" / "data"
    return data / ".wiring.lock"
