# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which checkout bound agents run, and whether a person accepted it.

Bound harness configs launch ``<checkout>/bin/neptune-memory``, so the
checkout that binds them is the code every agent runs. A usual checkout (the
update channel's branch, not a linked worktree) may always be bound. An
unusual one only after a person accepted it: ``setup`` or an explicit
``harness install``, run at a terminal, records the acceptance in
control.json, and ``harness sync``, the daemon's auto-bind and
``doctor --fix`` check it, so automation cannot bind what setup refused. A core module so the harness commands
and auto-bind share it without importing setup.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

from neptune_memory.state_trust import git_exe

from . import paths, registry

#: Where the gpg programs point: a path that cannot exist, so a signature
#: check that still runs fails instead of running a program the repository's
#: config names (an empty value is a config error, not "off").
NO_PROGRAM = "/nonexistent/neptune-memory-no-program"

#: Config keys that name a program git runs, switched off for every
#: control-center git call: credential helpers (``fetch``, ``ls-remote``),
#: askpass and git:// proxy programs, the ``ext::`` transport and an external
#: diff. Signature checks are off and the gpg programs point nowhere:
#: ``merge.verifySignatures`` ran ``gpg.program`` in ``merge --ff-only`` on a
#: commit with a ``gpgsig`` header, and ``log.showSignature`` ran it in
#: ``log --oneline``. Nothing recurses into submodules: a submodule's own
#: config can define filter drivers :func:`filter_overrides` never reads, and
#: ``status`` ran them (``status`` also gets ``--ignore-submodules=all``,
#: which ``submodule.<name>.ignore`` in ``.gitmodules`` cannot override; see
#: :func:`hardened_args`). Filter drivers have arbitrary names, so
#: :func:`filter_overrides` switches those off per repository. Every key is
#: one git ignores when it does not know it, so older gits accept them.
PROGRAM_OVERRIDES = ("-c", "credential.helper=", "-c", "core.askPass=", "-c", "core.gitProxy=",
                     "-c", "protocol.ext.allow=never", "-c", "diff.external=",
                     "-c", "merge.verifySignatures=false", "-c", "log.showSignature=false",
                     "-c", f"gpg.program={NO_PROGRAM}", "-c", f"gpg.openpgp.program={NO_PROGRAM}",
                     "-c", f"gpg.x509.program={NO_PROGRAM}", "-c", f"gpg.ssh.program={NO_PROGRAM}",
                     "-c", "submodule.recurse=false", "-c", "fetch.recurseSubmodules=false",
                     "-c", "diff.ignoreSubmodules=all")

#: The hardening every control-center git call into a checkout carries, placed
#: after ``-C <root>``: the programs a checkout's own config can name for the
#: commands we run are switched off (fsmonitor, hooks, credential helper and
#: askpass, the ``ext::`` transport, external diff, signature programs,
#: submodule recursion; filter drivers via :func:`git_argv`), and git never
#: fetches from a local path. Not covered: config keys for commands we do not
#: run (``merge.<driver>.driver`` for a real merge, textconv for ``diff -p``),
#: and anyone who can write ``.git`` can still change what is checked out.
#: The one definition: ``cli._git_exclude`` uses it too.
GIT_HARDENING = ("-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
                 "-c", "protocol.file.allow=never", *PROGRAM_OVERRIDES)

#: Commands that may run a clean/smudge filter driver (``status`` cleans a
#: racily-clean file, ``merge``/``reset``/``checkout`` smudge what they write).
FILTER_COMMANDS = frozenset({"status", "merge", "reset", "checkout", "restore", "switch", "stash",
                             "add", "diff", "rebase", "cherry-pick", "pull"})

_FILTER_KEY_RE = re.compile(r"filter\.(.+)\.(clean|smudge|process|required)")

#: A driver name ``-c filter.<name>.clean=`` can switch off: git splits a
#: ``-c`` argument at its first ``=``, so for ``[filter "x=y"]`` the override
#: set key ``filter.x`` and the real driver ran. Any other name fails closed.
_SAFE_DRIVER_RE = re.compile(r"[^=\x00-\x1f\x7f]+")


def hardened_args(args) -> list:
    """*args* with the per-command switches the ``-c`` hardening cannot set:
    ``status`` never looks inside submodules (``--ignore-submodules=all``
    overrides ``submodule.<name>.ignore``; a submodule's own config defines
    filter drivers :func:`filter_overrides` does not read)."""
    args = list(args)
    if args and args[0] == "status":
        return ["status", "--ignore-submodules=all", *args[1:]]
    return args


#: The variables that select which repository git reads. A launcher started
#: from inside a git hook inherits them, so every control-center git call drops
#: them: otherwise ``code_source`` reads another repository and an unusual
#: checkout looks usual. The one definition: ``git_env``,
#: ``session`` and ``update`` all use it.
GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                    "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM")

#: Pathspec switches ``git_env`` also drops: ``GIT_LITERAL_PATHSPECS=1`` would
#: make the ``:(icase)`` pathspec ``session._committed_id`` asks with a literal
#: name that matches nothing.
GIT_PATHSPEC_ENV = ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
                    "GIT_ICASE_PATHSPECS")


def git_env() -> dict:
    """The environment for those git calls: git never prompts on a terminal,
    and an inherited repository selection (:data:`GIT_LOCATION_ENV`) and the
    pathspec switches (:data:`GIT_PATHSPEC_ENV`) are dropped."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_ENV and k not in GIT_PATHSPEC_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def filter_overrides(root, env: dict | None = None) -> list | None:
    """``-c`` overrides that switch off every filter driver git's config
    defines for *root* (``filter.<name>.clean|smudge|process`` set to empty,
    ``filter.<name>.required`` to false), so a ``.gitattributes`` naming one
    runs nothing. Reading config runs no program. ``[]`` when there are none
    or git cannot read the config (the command itself then fails the same
    way); None when git timed out or a driver's name cannot be switched off
    with ``-c`` (it contains ``=``), so the caller fails closed."""
    argv = [git_exe(), "-C", str(root), *GIT_HARDENING, "config", "-z", "--get-regexp", r"^filter\."]
    try:
        r = subprocess.run(argv, capture_output=True, timeout=5, check=False,
                           env=git_env() if env is None else env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    out, drivers = [], []
    for item in r.stdout.split(b"\0"):
        key = item.split(b"\n", 1)[0].decode("utf-8", "surrogateescape")
        m = _FILTER_KEY_RE.fullmatch(key)
        if not m:
            continue
        if not _SAFE_DRIVER_RE.fullmatch(m.group(1)):
            return None
        if m.group(2) != "required":
            out += ["-c", f"{key}="]
        if m.group(1) not in drivers:
            drivers.append(m.group(1))
    for name in drivers:
        out += ["-c", f"filter.{name}.required=false"]
    return out


def git_argv(root, *args) -> list:
    """``<git> -C <root> <hardening> <args…>`` (git found on PATH's absolute
    entries only: :func:`neptune_memory.state_trust.git_exe`); a command that may run a filter
    driver (:data:`FILTER_COMMANDS`) also gets :func:`filter_overrides`. When
    those cannot be read (git timed out, or a driver name ``-c`` cannot
    reach) the command is replaced by a ``config --get`` of a key that does
    not exist, so it fails (rc 1) instead of running a filter. *args* go
    through :func:`hardened_args`."""
    argv = [git_exe(), "-C", str(root), *GIT_HARDENING]
    if args and args[0] in FILTER_COMMANDS:
        ov = filter_overrides(root)
        if ov is None:
            return [*argv, "config", "--get", "neptune-memory.filters-unreadable"]
        argv += ov
    return [*argv, *hardened_args(args)]


def code_source(root) -> dict:
    """Which code bound agents will run: ``{root, branch, sha, channel, worktree}``.

    This scans checkouts that may be untrusted (auto-bind, daemon ticks), so
    every git call is hardened: see :data:`GIT_HARDENING`.
    """
    def _git(*a):
        try:
            r = subprocess.run(git_argv(root, *a), capture_output=True, text=True, timeout=5,
                               check=False, env=git_env())
            return r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    git_dir, common = _git("rev-parse", "--git-dir"), _git("rev-parse", "--git-common-dir")
    worktree = bool(git_dir and common and os.path.realpath(os.path.join(str(root), git_dir))
                    != os.path.realpath(os.path.join(str(root), common)))
    try:
        from .update import channel_for  # absent or broken -> main

        channel = channel_for()
    except Exception:  # noqa: BLE001 — the update module is optional here
        channel = "main"
    src = {"root": str(root), "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
           "sha": _git("rev-parse", "--short", "HEAD"), "channel": channel, "worktree": worktree}
    # A git checkout whose branch git cannot read is unknown, not usual, so
    # the confirmation still applies: git missing, or git failing on it (another user's checkout
    # refused as "dubious ownership", a worktree whose main repo moved). A
    # tree with no .git at all (an export) has neither.
    if os.path.lexists(os.path.join(str(root), ".git")) and not src["branch"]:
        src["unknown"] = ("git is not installed" if shutil.which("git") is None
                          else "git could not read this checkout")
    return src


ACCEPTED_KEY = "accepted_checkouts"


def unusual_notes(src: dict) -> list:
    """Why a checkout is an unusual one for agents to run: a non-channel
    branch, or a linked worktree (deleting it breaks every bound agent)."""
    notes = []
    if src.get("unknown"):
        why = src["unknown"] if isinstance(src["unknown"], str) else "git could not read this checkout"
        notes.append(f"{why}, so this checkout's branch and worktree cannot be checked")
    if src.get("branch") and src["branch"] != src.get("channel"):
        notes.append(f"branch {src['branch']} is not the update channel {src.get('channel')}")
    if src.get("worktree"):
        notes.append("this is a linked git worktree (deleting it breaks every bound agent)")
    return notes


def checkout_accepted(root=None, data: dict | None = None) -> tuple:
    """May automation bind harnesses to *root*'s code? ``(ok, reason)``.

    A usual checkout always may. An unusual one (:func:`unusual_notes`) only
    after a person accepted it: ``setup`` (confirmed, or ``--yes``) or an
    explicit ``harness install`` from it, run at a terminal, records the
    acceptance in control.json. ``harness sync``, the daemon's auto-bind and ``doctor --fix``
    check this, so they cannot bind what setup refused.

    A tree with no ``.git`` at all (an exported copy) has no notes, so it is
    usual and binds automatically: nothing about its branch can be checked.
    This is by design, not a gap.
    """
    root = root if root is not None else paths.checkout_root()
    if root is None:
        return True, ""
    src = code_source(root)
    notes = unusual_notes(src)
    if not notes:
        return True, ""
    try:
        reg = data if data is not None else registry.load()
    except registry.RegistryError:
        reg = {}
    accepted = (reg.get("settings") or {}).get(ACCEPTED_KEY) or []
    if isinstance(accepted, list) and os.path.realpath(str(root)) in accepted:
        return True, ""
    return False, (f"{src['root']} was never accepted as the code your agents run ({'; '.join(notes)}) — "
                   "run `neptune-memory setup` from it and confirm, or bind from your main checkout")


def accept_checkout(root=None) -> None:
    """Record that a person accepted *root* as the code bound agents run."""
    root = root if root is not None else paths.checkout_root()
    if root is None:
        return
    real = os.path.realpath(str(root))

    def _apply(data):
        acc = data["settings"].get(ACCEPTED_KEY)
        acc = [a for a in acc if isinstance(a, str)] if isinstance(acc, list) else []
        if real not in acc:
            acc.append(real)
        data["settings"][ACCEPTED_KEY] = acc

    registry.mutate(_apply)
