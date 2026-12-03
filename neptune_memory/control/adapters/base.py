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

#: Agent stems we will write a hook command for (D-quote).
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


# ------------------------------------------------------- symlink policy (S-1)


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
    success (r17 #1). Any other OSError, including a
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

    Any launcher counts, this checkout's or another's (the basename
    fallback), by design (c6 #6). A harness carries ONE
    NeptuneMemory binding per user, from one control.json: switching
    checkouts is a repoint, gated by checkout acceptance, not a second
    binding. Treating another checkout's entries as foreign would leave its
    hooks next to ours, and every turn would be captured twice.
    """
    if not isinstance(path, str) or not path:
        return False
    try:
        mine = paths.launcher(paths.checkout_root())
        if mine is not None and os.path.realpath(path) == os.path.realpath(mine):
            return True
    except OSError:
        pass
    return os.path.basename(path) == "neptune-memory"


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


def is_our_hook_command(command: object) -> bool:
    if not isinstance(command, str):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    return len(parts) >= 2 and _is_launcher(parts[0]) and parts[1] == "hook"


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
