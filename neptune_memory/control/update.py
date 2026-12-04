# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory update`` — a gated, locked, reversible self-update of the checkout.

The updater moves THIS checkout (the one the CLI runs from, or the ``root``
a caller passes — tests use throwaway repos) forward to ``origin/<channel>``
with a fast-forward only, and only when every gate passes:

* **checkout state** — clean tree (``--untracked-files=no``), on the channel
  branch (default ``main``), HEAD attached, an upstream configured;
* **origin + ownership** — the origin URL recorded at the first interactive
  apply has not changed (M6: a rewritten ``.git/config`` must not redirect
  an unattended update); never the KiroCrew store clone (write-protected,
  replaced by ``kirocrew app update``) or a non-writable tree; never a
  checkout the KiroCrew app installed from (its "Update code" also re-wires
  the agents — finding 5) unless ``--force-kirocrew``;
* **fetch + divergence** — hardened, non-interactive, time-boxed fetch; an
  auth/network failure is ``offline`` (a warning: launchd runs without the
  user's ssh-agent on many hosts, finding 14); ahead > 0 is diverged;
* **schema** — ``MEMORY_GRAPH_VERSION_ID`` is EVALUATED from both sides'
  ``vocab.py`` (finding 4: ``graph.py``'s alias line never changes, so a text
  diff of it would never trip); any difference or a parse failure refuses;
* **quiesce** — no live worker in any dispatch partition (local graphs are
  partitioned by host_port, so every partition is scanned), no held
  ``.worker-lock`` in a fleet project dir (a named worker mid-task), no live
  MCP server of this checkout (M6: pip moves files under lazy importers), no
  live ``bin/worker-loop`` or ``bin/neptune-memory-backfill`` run of this
  checkout and, when pip will run, no deployed MCP server on this checkout's
  venv, unless ``--force-busy``. An idle ``bin/worker-supervisor`` is not
  busy: it is restarted on the new code after a verified apply or a rollback.

``apply`` holds :func:`checkout_lock` — the SAME lock file the KiroCrew app's
``nmcore/admin.py`` takes around its pipeline, so the two
updaters never run on one checkout at once — and rolls back
(``git reset --keep`` + ``pip install -r <freeze>`` + launchers) when the new
launcher fails its own install check.

Every git call carries the hardening flags: repository config must not run
code during an unattended update (hooks, fsmonitor, credential helpers,
askpass, ``ext::``, external diff, signature-check programs, submodule
recursion, and every filter driver the config defines; a driver name ``-c``
cannot switch off fails the call closed) and ``file://`` remotes are refused
(M6). The boundary: a person or process that can write this checkout's
``.git`` can still change which commit is checked out, and the switches
cover the git commands the updater runs (``status``, ``fetch``, ``merge
--ff-only``, ``reset --keep``, ``log --oneline``, ``diff --name-only``,
``show``, plumbing), not every key git has for other commands.

**Trust model.** What is pinned is the origin URL: recorded, with the
consent to unattended applies, by the first apply a person runs at a
terminal, and changed only by ``update trust-origin``. What is NOT verified
is the code itself: no commit or tag signature is checked, so the updater
trusts whatever ``origin/<channel>`` serves. Under policy ``apply`` anyone
who can push to the channel branch of that origin gets code run unattended
on this host, as the user. The default policy is ``check`` (report only);
keep ``check`` on any host that does not trust every pusher.

@module neptune_memory.control.update
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import fcntl
import functools
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import fsutil, output, paths, registry

EX_OK, EX_FAIL, EX_USAGE = 0, 1, 2

DEFAULT_CHANNEL = "main"
POLICIES = ("off", "check", "apply")
DEFAULT_POLICY = "check"
NO_AUTO_UPDATE_ENV = "NEPTUNE_MEMORY_NO_AUTO_UPDATE"

#: The lock file name under ``git rev-parse --git-common-dir`` (shared with nmcore.admin).
LOCK_NAME = "neptune-memory-update.lock"

#: A changed dependency manifest triggers a reinstall.
DEP_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "uv.lock")

#: Same extras the KiroCrew app installs (``nmcore/admin.py`` VENV_EXTRAS), so
#: a reinstall never changes what the app put in the venv.
VENV_EXTRAS = "[web]"

FETCH_TIMEOUT_S = 60
GIT_TIMEOUT_S = 30
PIP_TIMEOUT_S = 900
MAX_LOG_LINES = 20

#: ``protocol.file.allow`` value. ``never`` refuses local-path / file:// remotes
#: (M6). Module-level only so the test suite — whose origin is a local bare
#: repo — can opt in; production code never changes it.
_FILE_PROTOCOL = "never"

_CHANNEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_SHA_RE = re.compile(r"[0-9a-f]{7,64}")

#: stderr fragments that mean "could not reach / authenticate to origin".
_OFFLINE_PATTERNS = (
    "could not resolve host", "could not read from remote repository", "permission denied",
    "authentication failed", "could not read username", "could not read password",
    "connection timed out", "connection refused", "network is unreachable", "unable to access",
    "operation timed out", "host key verification failed", "no route to host",
    "terminal prompts disabled", "proxy",
)

RESTART_HINT = "Restart agent sessions to pick up the new MCP code."


class UpdateBusy(RuntimeError):
    """Another update (CLI, daemon or the KiroCrew app) holds the checkout lock."""


class UpdateError(RuntimeError):
    """A gate refused or a step failed (message is user-facing)."""


# ------------------------------------------------------------------- settings


def _settings(data: dict | None = None) -> dict:
    try:
        reg = data if data is not None else registry.load()
    except registry.RegistryError:
        return {}
    s = reg.get("settings", {}).get("update")
    return dict(s) if isinstance(s, dict) else {}


def _update_settings(fn) -> None:
    def _apply(data):
        cur = data["settings"].get("update")
        cur = dict(cur) if isinstance(cur, dict) else {}
        fn(cur)
        data["settings"]["update"] = cur

    registry.mutate(_apply)


def _record_service(fields: dict) -> None:
    """Merge *fields* into ``services.update`` (never raises: a broken registry
    must not turn a successful update into a failed one)."""
    def _apply(data):
        cur = data["services"].get("update")
        cur = dict(cur) if isinstance(cur, dict) else {}
        cur.update(fields)
        data["services"]["update"] = cur

    try:
        registry.mutate(_apply)
    except (registry.RegistryError, OSError):
        pass


# A target that failed verify and was rolled back is recorded in
# ``services.update.last_rolled_back`` (the registry is written atomically and
# privately). Without it a policy-``apply`` daemon re-applied the same commit
# right after the rollback's reexec, and then every 6 hours: fetch, merge,
# reinstall, roll back again. An unattended apply skips a
# recorded target; a person running ``update apply`` may still retry it, and a
# newer upstream commit is applied normally (a success clears the record).
ROLLED_BACK_KEY = "last_rolled_back"


def _note_rolled_back(commit: str, prev: str, reason: str) -> None:
    if _SHA_RE.fullmatch(commit or "") and commit != prev:
        _record_service({ROLLED_BACK_KEY: {"commit": commit, "prev": prev, "at": _now(),
                                           "reason": reason[:300]}})


def _clear_rolled_back() -> None:
    def _apply(data):
        cur = data["services"].get("update")
        if isinstance(cur, dict) and ROLLED_BACK_KEY in cur:
            cur = dict(cur)
            cur.pop(ROLLED_BACK_KEY)
            data["services"]["update"] = cur

    try:
        registry.mutate(_apply)
    except (registry.RegistryError, OSError):
        pass


def rolled_back_record(data: dict | None = None) -> dict | None:
    """The recorded rolled-back target ``{commit, prev, at, reason}``, or None."""
    try:
        reg = data if data is not None else registry.load()
    except registry.RegistryError:
        return None
    svc = reg.get("services", {}).get("update")
    rec = svc.get(ROLLED_BACK_KEY) if isinstance(svc, dict) else None
    if isinstance(rec, dict) and _SHA_RE.fullmatch(str(rec.get("commit") or "")):
        return rec
    return None


def _rolled_back_note(rec: dict) -> str:
    return (f"{rec['commit'][:12]} failed verify and was rolled back {rec.get('at', '?')} "
            f"({rec.get('reason', '?')})")


def forced_off() -> bool:
    """Whether ``NEPTUNE_MEMORY_NO_AUTO_UPDATE`` opts out (rule: ``paths.opted_out``)."""
    return paths.opted_out(NO_AUTO_UPDATE_ENV)


def effective_policy(data: dict | None = None) -> str:
    """``settings.update.policy`` (default ``check``); the env opt-out forces ``off``."""
    if forced_off():
        return "off"
    pol = _settings(data).get("policy") or DEFAULT_POLICY
    return pol if pol in POLICIES else DEFAULT_POLICY


def validate_channel(channel: object) -> str:
    if (not isinstance(channel, str) or not _CHANNEL_RE.fullmatch(channel) or ".." in channel
            or "@{" in channel or channel.endswith((".lock", "/", "."))):
        raise UpdateError(f"invalid channel branch {channel!r}")
    return channel


def channel_for(explicit: str = "", data: dict | None = None) -> str:
    return validate_channel(explicit or _settings(data).get("channel") or DEFAULT_CHANNEL)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ------------------------------------------------------------------------ git


#: The :data:`_OFFLINE_PATTERNS` that mean origin was reached but refused the
#: credentials: still ``offline`` (launchd often runs without the user's
#: ssh-agent), but the message names authentication, not the network.
_AUTH_PATTERNS = (
    "permission denied", "authentication failed", "could not read username", "could not read password",
    "host key verification failed", "terminal prompts disabled",
)


@functools.lru_cache(maxsize=8)
def _global_ssh_command(home: str, xdg: str) -> str:
    """The user's global ``core.sshCommand`` ('' when unset or unreadable),
    read once per process for a given HOME (every git call builds its env).
    git is the absolute one :func:`git` runs, never a ./git in the cwd."""
    from .checkout import git_exe

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"HOME": home, "GIT_TERMINAL_PROMPT": "0"})
    if xdg:
        env["XDG_CONFIG_HOME"] = xdg
    try:
        r = subprocess.run([git_exe(), "config", "--global", "--get", "core.sshCommand"],
                           capture_output=True, text=True, timeout=5, env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _batch_ssh_command(env: dict) -> str:
    """The SSH command git would use for this user, made non-interactive.

    The user's own choice is kept, so a setup that needs a specific key,
    ``ProxyCommand`` or jump host keeps working: ``GIT_SSH_COMMAND`` from the
    environment, else ``GIT_SSH`` (a program), else the user's GLOBAL
    ``core.sshCommand`` (never the checkout's own config, which would let a
    checkout choose a program), else ``ssh``. ``-oBatchMode=yes`` is added
    unless the command already sets BatchMode."""
    base = (env.get("GIT_SSH_COMMAND") or "").strip()
    if not base and (env.get("GIT_SSH") or "").strip():
        base = shlex.quote(env["GIT_SSH"].strip())
    if not base:
        base = _global_ssh_command(env.get("HOME", ""), env.get("XDG_CONFIG_HOME", ""))
    base = base or "ssh"
    return base if "batchmode" in base.lower() else f"{base} -oBatchMode=yes"


def _hardening() -> list:
    # Credential helpers, askpass, git:// proxy, ext::, external diff and
    # signature programs and submodule recursion are off too
    # (checkout.PROGRAM_OVERRIDES); filter drivers per repository in git().
    from .checkout import PROGRAM_OVERRIDES

    return ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=",
            "-c", f"protocol.file.allow={_FILE_PROTOCOL}", *PROGRAM_OVERRIDES]


def _git_env() -> dict:
    # A stray GIT_DIR / GIT_WORK_TREE would point every call at another repo:
    # checkout.git_env drops the whole GIT_LOCATION_ENV set.
    from .checkout import git_env

    env = git_env()
    env["GIT_SSH_COMMAND"] = _batch_ssh_command(env)
    return env


def _run(argv: list, *, cwd: str | None = None, timeout: float = GIT_TIMEOUT_S,
         env: dict | None = None) -> subprocess.CompletedProcess:
    """The one subprocess seam (tests monkeypatch it to capture argv)."""
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          env=env, check=False)


def git(root: Path, *args: str, timeout: float = GIT_TIMEOUT_S) -> subprocess.CompletedProcess:
    """``git -C <root> <hardening> <args>``; a spawn failure becomes rc 127/124."""
    from .checkout import FILTER_COMMANDS, filter_overrides, git_exe, hardened_args

    # An absolute git from PATH's absolute entries: never a ./git the
    # checkout ships.
    argv = [git_exe(), "-C", str(root), *_hardening()]
    if args and args[0] in FILTER_COMMANDS:
        # A clean/smudge driver from the repository's config would run inside
        # the clean gate's `status`, the `merge --ff-only` and a rollback's
        # `reset --keep`: switch every defined one off. Unreadable (git timed
        # out) or a driver name -c cannot reach (it contains "="): fail closed.
        ov = filter_overrides(root, env=_git_env())
        if ov is None:
            return subprocess.CompletedProcess(argv + list(args), 124, "",
                                               f"git {args[0]}: the repository's filter config could not be "
                                               "read or names a driver that cannot be switched off")
        argv += ov
    argv += hardened_args(args)
    try:
        return _run(argv, timeout=timeout, env=_git_env())
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"git {args[0]} timed out after {timeout:.0f}s")
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 127, "", f"cannot run git: {exc}")


def _out(root: Path, *args: str) -> str:
    r = git(root, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def classify_fetch_failure(stderr: str, returncode: int) -> str:
    """``offline`` for auth/network/timeouts, else ``error``."""
    if returncode == 124:
        return "offline"
    low = (stderr or "").lower()
    return "offline" if any(p in low for p in _OFFLINE_PATTERNS) else "error"


def git_common_dir(root: Path) -> Path:
    out = _out(root, "rev-parse", "--git-common-dir")
    if not out:
        raise UpdateError(f"{root} is not a git checkout")
    p = Path(out)
    return (p if p.is_absolute() else Path(root) / p).resolve()


@contextlib.contextmanager
def checkout_lock(root: Path):
    """Exclusive, non-blocking fcntl lock on ``<git common dir>/neptune-memory-update.lock``.

    Raises :class:`UpdateBusy` when another process (or another open of the
    file in this one) holds it. The file is opened O_NOFOLLOW so a planted
    symlink cannot redirect it, and kept 0600.
    """
    lock = git_common_dir(Path(root)) / LOCK_NAME
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise UpdateError(f"cannot open the update lock {lock}: {exc.strerror or exc}") from exc
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as exc:
            raise UpdateBusy("another NeptuneMemory update is running on this checkout") from exc
        except OSError as exc:
            # ENOLCK (NFS), EINTR, ...: a clean refusal, not a raw traceback
            #. After the branch above - both are OSErrors.
            raise UpdateError(f"cannot lock the checkout {lock}: {exc.strerror or exc}") from exc
        try:
            yield lock
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ---------------------------------------------------------------- schema gate


def _eval_str(node: ast.AST, names: dict) -> str:
    """Evaluate a str expression made of literals, names, f-strings and ``+``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in names:
            return names[node.id]
        raise ValueError(f"unresolved name {node.id}")
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                if v.format_spec is not None or v.conversion not in (-1, None):
                    raise ValueError("formatted value with spec/conversion")
                parts.append(_eval_str(v.value, names))
            else:
                parts.append(_eval_str(v, names))
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _eval_str(node.left, names) + _eval_str(node.right, names)
    raise ValueError(f"unsupported expression {type(node).__name__}")


def schema_version_id(source: str) -> str:
    """``MEMORY_GRAPH_VERSION_ID`` evaluated from a ``vocab.py`` text.

    Module-level string assignments are folded in order so ``{MEMORY}`` (or a
    ``MEMORY + "..."``) resolves from the same file. Raises ValueError when the
    constant is missing or not statically evaluable — the caller fails closed.
    """
    tree = ast.parse(source)
    names: dict = {}
    result = None
    for stmt in tree.body:
        targets, value = [], None
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        for t in targets:
            if not isinstance(t, ast.Name):
                continue
            try:
                val = _eval_str(value, names)
            except ValueError:
                if t.id == "MEMORY_GRAPH_VERSION_ID":
                    raise
                names.pop(t.id, None)
                continue
            names[t.id] = val
            if t.id == "MEMORY_GRAPH_VERSION_ID":
                result = val
    if not result:
        raise ValueError("MEMORY_GRAPH_VERSION_ID not found")
    return result


def schema_gate(root: Path, branch: str) -> dict:
    """``{ok, local, remote, detail}`` — ok only when both evaluate and match."""
    rel = "neptune_memory/vocab.py"
    try:
        local = schema_version_id((Path(root) / rel).read_text(encoding="utf-8"))
    except (OSError, ValueError, SyntaxError) as exc:
        return {"ok": False, "local": "", "remote": "",
                "detail": f"cannot evaluate the local schema version ({exc}) — refusing (fail closed)"}
    shown = git(root, "show", f"origin/{branch}:{rel}")
    if shown.returncode != 0:
        return {"ok": False, "local": local, "remote": "",
                "detail": f"cannot read origin/{branch}:{rel} — refusing (fail closed)"}
    try:
        remote = schema_version_id(shown.stdout)
    except (ValueError, SyntaxError) as exc:
        return {"ok": False, "local": local, "remote": "",
                "detail": f"cannot evaluate the incoming schema version ({exc}) — refusing (fail closed)"}
    if remote != local:
        return {"ok": False, "local": local, "remote": remote,
                "detail": f"graph schema changes ({local.rsplit('#', 1)[-1]} → {remote.rsplit('#', 1)[-1]}): "
                          "migration required — see bin/migrations/README.md"}
    return {"ok": True, "local": local, "remote": remote, "detail": "schema unchanged"}


# --------------------------------------------------------------- quiesce gate


def live_workers() -> list:
    """Live worker pids across EVERY dispatch partition (``dispatch/*/pids/<task>.<pid>``).

    A pid counts only if its process still has the start time the pid file
    recorded — dispatch's own liveness check — so a dead worker's pid reused
    by another process does not block an update.
    """
    from neptune_memory import dispatch

    found = []
    base = paths.dispatch_base()
    try:
        partitions = [p for p in base.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return found
    for part in partitions:
        try:
            entries = list(os.scandir(part / "pids"))
        except OSError:
            continue
        for e in entries:
            # dispatch.write_pid: filename "<b64 task>.<pid>", content = starttime.
            tail = e.name.rsplit(".", 1)[-1]
            if not re.fullmatch(r"\d{1,10}", tail):
                continue
            pid = int(tail)
            # Only a regular file, read without following a symlink or blocking
            # on a FIFO: a planted entry must not hang `update`.
            raw = fsutil.read_regular_bytes(Path(e.path), 64)
            if pid <= 1 or raw is None:
                continue
            try:
                expected = int(raw.decode("ascii").strip() or "0")
            except (UnicodeDecodeError, ValueError):
                expected = 0  # what dispatch reads for an unparsable file: existence decides
            if dispatch.process_alive(pid, expected):
                found.append({"pid": pid, "partition": part.name})
    return found


#: The Linux procfs root (tests point it at a fake layout).
_PROC = "/proc"


def _ps_processes() -> list | None:
    """``[(pid, args)]`` for every process, or None when the list cannot be
    read (monkeypatched in tests).

    Linux reads ``/proc/<pid>/cmdline``: slim images have no ``ps``, and an
    empty list here told :func:`live_mcp_servers` nothing was serving, so an
    update could swap the checkout under running MCP servers. Kernel threads
    (empty cmdline) are left out. "Cannot list" is None, never ``[]``: the
    caller counts it as busy. Only this user's
    processes are listed: another user's process naming this checkout's
    paths must not hold its updates back forever."""
    uid = os.getuid()
    if Path(_PROC).is_dir():
        procs = []
        try:
            entries = list(os.scandir(_PROC))
        except OSError:
            return None
        for e in entries:
            if not e.name.isdigit():
                continue
            try:
                if e.stat(follow_symlinks=False).st_uid != uid:
                    continue
                raw = Path(e.path, "cmdline").read_bytes()
            except OSError:
                continue  # exited meanwhile, or not ours to read
            args = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
            if args:
                procs.append((int(e.name), args))
        return procs
    try:
        # -ww: BSD/macOS ps truncates args to the terminal width otherwise, and a
        # cut-off <root>/bin/mcp-server path reads as "not running".
        r = subprocess.run(["ps", "-ww", "-U", str(uid), "-o", "pid=,args="], capture_output=True, text=True,
                           timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    procs = []
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            procs.append((int(parts[0]), parts[1]))
    return procs


_PS = threading.local()


@contextlib.contextmanager
def _one_ps_scan():
    """Within the block, every process-list reader shares ONE ``/proc`` scan
    (:func:`busy_state` ran three or four)."""
    _PS.snap = (_ps_processes(),)
    try:
        yield
    finally:
        _PS.snap = None


def _procs():
    snap = getattr(_PS, "snap", None)
    return snap[0] if snap is not None else _ps_processes()


#: What :func:`live_mcp_servers` reports when the process list cannot be read:
#: one placeholder entry, so every gate treats the checkout as busy.
UNKNOWN_SERVERS = {"pid": 0, "args": "unknown: the process list could not be read"}


def live_mcp_servers(root: Path) -> list:
    """MCP servers of this checkout that are running now.

    ``bin/neptune-memory mcp serve`` (the launch contract) ``execve``s
    ``<venv python> -I -u <root>/bin/mcp-server``, so a serving process shows
    in ``ps`` as ``<root>/bin/mcp-server``, as legacy ``neptune-memory-mcp``
    servers do. A server still starting has not reached that exec yet: its
    launcher forms (``bin/neptune-memory mcp serve`` and ``bin/nm-control mcp
    serve``) count too. Hooks are short-lived and do not block an update.
    When the process list cannot be read the answer is ``[UNKNOWN_SERVERS]``:
    unknown is busy, so an update never swaps the checkout blind.
    """
    procs = _procs()
    if procs is None:
        return [dict(UNKNOWN_SERVERS)]
    roots = {str(root), os.path.realpath(str(root))}
    needles = [f"{r}/bin/{form}" for r in roots
               for form in ("mcp-server", "neptune-memory mcp serve", "nm-control mcp serve")]
    me = os.getpid()
    return [{"pid": pid, "args": args[:200]} for pid, args in procs
            if pid != me and any(n in args for n in needles)]


#: What :func:`held_worker_locks` reports when workspace.json cannot be read.
UNKNOWN_LOCKS = {"dir": "", "label": "unknown: workspace.json could not be read"}


def _workspace_path() -> Path:
    """The tmux fleet's ``workspace.json`` (``session.workspace_path``)."""
    from .session import workspace_path

    return workspace_path()


def _lock_held(path: Path) -> bool | None:
    """Whether another process holds a ``flock`` on *path*: True, False, or
    None when the file is missing or not a regular file.

    A non-blocking SHARED probe that is released at once — the check
    ``tmux-window-park`` makes with ``flock -n``. worker-loop takes the lock
    ``LOCK_EX`` for the whole task, so a held lock refuses the probe. The
    kernel drops a flock when its holder dies, so a held lock always has a
    live holder: no pid or start time to validate. The open never follows a
    symlink or blocks on a FIFO."""
    try:
        f = fsutil.open_regular_readonly(path)
    except OSError:
        return None
    with f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return False


def held_worker_locks() -> list:
    """Named workers busy with a task right now: the fleet project dirs
    (``workspace.json`` ``windows[].directory``) whose ``.worker-lock`` is held.

    bin/worker-loop holds ``<project_dir>/.worker-lock`` for a named or
    parked agent's whole dispatch (``_dispatch_named_worker``); bin/tmux's
    park/stop/resume refuse while it is held. An unreadable workspace.json is
    ``[UNKNOWN_LOCKS]``: unknown is busy, as for the process list."""
    data, err = fsutil.read_json(_workspace_path(), own=False)
    if data is None and not err:
        return []
    if err or not isinstance(data, dict):
        return [dict(UNKNOWN_LOCKS)]
    found, seen = [], set()
    for w in data.get("windows") or []:
        if not isinstance(w, dict):
            continue
        d = w.get("directory") or w.get("dir")
        if not isinstance(d, str) or not d.strip():
            continue
        d = os.path.realpath(os.path.expanduser(d))
        if d in seen:
            continue
        seen.add(d)
        if _lock_held(Path(d) / ".worker-lock"):
            found.append({"dir": d, "label": str(w.get("label") or "")})
    return found


#: Programs of this checkout that run a unit of work and import its code:
#: worker-loop runs one task, neptune-memory-backfill one backfill run or
#: settle sweep. A fast-forward under them swaps code mid-task.
WORK_PROGRAMS = ("worker-loop", "neptune-memory-backfill")


def _runs_program_of(args: str, roots: set, prog: str) -> bool:
    """*args* runs ``<root>/bin/<prog>`` for one of *roots*, directly or through
    a symlink to it (``~/.local/bin/neptune-memory-backfill``)."""
    if any(f"{r}/bin/{prog}" in args for r in roots):
        return True
    want = {os.path.join(r, "bin", prog) for r in roots}
    for tok in args.split():
        if tok.endswith("/" + prog):
            try:
                if os.path.realpath(tok) in want:
                    return True
            except (OSError, ValueError):
                continue
    return False


def live_worker_processes(root: Path) -> list:
    """This checkout's ``bin/worker-loop`` and ``bin/neptune-memory-backfill``
    processes running now: each is doing a task or a backfill run on this
    checkout's code. Unknown process list is busy (``[UNKNOWN_SERVERS]``).

    ``bin/worker-supervisor`` is NOT counted: the daemon keeps one alive per
    graph, so counting it deferred every update forever wherever the daemon
    runs. It is idle between ticks, the work it starts is a worker-loop
    (counted here and by :func:`live_workers`), and
    :func:`_restart_supervisors` restarts it on the new code after a verified
    apply or a rollback. The ``start-web.sh`` server is not counted either (a
    long-lived UI, not work in flight); it is named among the processes still
    on the previous code after an apply."""
    procs = _procs()
    if procs is None:
        return [dict(UNKNOWN_SERVERS)]
    roots = {str(root), os.path.realpath(str(root))}
    me = os.getpid()
    return [{"pid": pid, "args": args[:200]} for pid, args in procs
            if pid != me and any(_runs_program_of(args, roots, prog) for prog in WORK_PROGRAMS)]


def live_venv_servers(root: Path) -> list:
    """Deployed MCP servers that run on THIS checkout's venv interpreter.

    An interactive kiro-cli agent wired by bin/setup runs the copy setup
    deployed into its project (``<project>/neptune-memory/bin/mcp-server``,
    whose launcher puts its own dir first on ``sys.path``), so a fast-forward
    here does not touch its code — but its interpreter is setup's
    ``sys.executable``, often ``<root>/.venv/bin/python``, so a reinstall
    rewrites the packages it imports lazily. Only checked when pip will run.

    Matched on argv[0]: Linux keeps the venv path in ``/proc/<pid>/cmdline``
    and ``ps``. macOS framework Python re-execs into ``Python.app``, so argv[0]
    names the base interpreter and these servers are not seen there.
    Servers already reported by :func:`live_mcp_servers` are left out."""
    venv_bin = Path(root) / ".venv" / "bin"
    prefixes = {f"{venv_bin}/python", f"{os.path.realpath(str(venv_bin))}/python"}
    procs = _procs()
    if procs is None:
        return [dict(UNKNOWN_SERVERS)]
    me = os.getpid()
    return [{"pid": pid, "args": args[:200]} for pid, args in procs
            if pid != me and any(args.startswith(p) for p in prefixes) and "/bin/mcp-server" in args
            and not any(f"{r}/bin/mcp-server" in args for r in (str(root), os.path.realpath(str(root))))]


def busy_state(root: Path, *, venv: bool = True) -> dict:
    """Everything that makes an update unsafe now. *venv*: also the deployed
    MCP servers on this checkout's venv (pass it when pip will run)."""
    with _one_ps_scan():
        busy = {"workers": live_workers(), "mcp_servers": live_mcp_servers(root),
                "worker_processes": live_worker_processes(root), "worker_locks": held_worker_locks()}
        if venv:
            busy["venv_servers"] = live_venv_servers(root)
    return busy


def _is_busy(busy: dict) -> bool:
    return any(busy.values())


def _busy_unknown(busy: dict) -> bool:
    return (UNKNOWN_SERVERS in busy.get("mcp_servers", []) + busy.get("venv_servers", []) + busy.get("worker_processes", [])
            or UNKNOWN_LOCKS in busy.get("worker_locks", []))


def busy_summary(busy: dict) -> str:
    """One line naming what is busy, e.g. ``1 live worker(s) and 1 held
    .worker-lock (agent-a)``."""
    if _busy_unknown(busy):
        what = []
        if UNKNOWN_SERVERS in busy.get("mcp_servers", []) + busy.get("venv_servers", []) + busy.get("worker_processes", []):
            what.append("running processes")
        if UNKNOWN_LOCKS in busy.get("worker_locks", []):
            what.append("workspace.json")
        return f"could not read {' or '.join(what)} to check for live work"
    parts = []
    if busy.get("workers"):
        parts.append(f"{len(busy['workers'])} live worker(s)")
    if busy.get("mcp_servers"):
        parts.append(f"{len(busy['mcp_servers'])} live MCP server(s) of this checkout")
    if busy.get("worker_processes"):
        parts.append(f"{len(busy['worker_processes'])} live worker-loop/backfill process(es) of this checkout")
    if busy.get("worker_locks"):
        labels = ", ".join(lk["label"] or lk["dir"] for lk in busy["worker_locks"])
        parts.append(f"{len(busy['worker_locks'])} held .worker-lock ({labels})")
    if busy.get("venv_servers"):
        parts.append(f"{len(busy['venv_servers'])} deployed MCP server(s) on this checkout's venv")
    return " and ".join(parts)


#: What to do about live work, said the same at every deferral. The result
#: already says "deferred".
BUSY_HINT = ("let the live work finish or quit those agent sessions, then `neptune-memory update apply`; "
             "`neptune-memory supervisor stop` stops new tasks starting meanwhile; --force-busy applies anyway")
UNKNOWN_BUSY_HINT = "pass --force-busy if nothing of this checkout is running"


def busy_hint(busy: dict) -> str:
    return UNKNOWN_BUSY_HINT if _busy_unknown(busy) else BUSY_HINT


# ---------------------------------------------------------- ownership gates


def _kirocrew_home() -> Path:
    env = os.environ.get("KIROCREW_HOME", "").strip()
    return Path(env) if env else paths.home() / ".kiro" / "crew"


def _inside(path: str, root: Path) -> bool:
    try:
        p = Path(os.path.realpath(path))
        r = Path(os.path.realpath(str(root)))
    except OSError:
        return False
    return p == r or r in p.parents


def is_store_clone(root: Path) -> bool:
    return _inside(str(root), _kirocrew_home() / "app-sources")


def kirocrew_source_is(root: Path) -> bool:
    """The KiroCrew app's ``installed.json`` source points into *root*."""
    try:
        from .adapters import base

        state = base.kirocrew_app_state()
    except Exception:  # noqa: BLE001 — an unreadable app record is "not installed"
        return False
    src = state.get("source") or ""
    if not state.get("installed") or not src:
        return False
    return _inside(os.path.expanduser(src), root)


def _writable(root: Path) -> bool:
    try:
        common = git_common_dir(root)
    except UpdateError:
        return False
    return os.access(str(root), os.W_OK) and os.access(str(common), os.W_OK)


# ----------------------------------------------------------------- evaluation


def _refuse(res: dict, gate: str, detail: str, result: str = "refused") -> dict:
    res["gates"].append({"gate": gate, "ok": False, "detail": detail})
    res["result"] = result
    res["detail"] = detail
    return res


def _pass(res: dict, gate: str, detail: str = "") -> None:
    res["gates"].append({"gate": gate, "ok": True, "detail": detail})


def evaluate(root: Path, *, offline: bool = False, channel: str = "", force_kirocrew: bool = False,
             force_busy: bool = False, data: dict | None = None) -> dict:
    """Run every gate in order; stops at the first refusal.

    @returns ``{result, detail, gates, branch, channel, head, remote, ahead, behind,
    schema, busy, applicable}``. ``result`` is one of ``up-to-date``,
    ``available``, ``refused``, ``deferred``, ``diverged``, ``offline``, ``error``.
    ``applicable`` is True only for ``available`` with every gate passed.
    """
    root = Path(root)
    res = {"result": "error", "detail": "", "gates": [], "root": str(root), "branch": "",
           "channel": "", "head": "", "remote": "", "ahead": 0, "behind": 0, "schema": {},
           "busy": {}, "applicable": False, "checked_at": _now(), "offline_mode": bool(offline)}
    try:
        res["channel"] = ch = channel_for(channel, data)
    except UpdateError as exc:
        return _refuse(res, "channel", str(exc), "error")

    if not paths.is_checkout(root):
        return _refuse(res, "checkout", f"{root} is not a NeptuneMemory checkout (no bin/setup)", "error")
    j = read_journal(root) if git(root, "rev-parse", "--git-dir").returncode == 0 else None
    if j is not None and j.get("malformed"):
        # Recovery cannot act on it, so `update apply` would loop.
        return _refuse(res, "interrupted", f"unreadable update journal {j['path']} ({j['detail']}) — "
                                           "check the checkout with `git status` and `git log`, then delete "
                                           "the journal", "interrupted")
    if j is not None:
        what = f"{j['prev'][:12]} → {(j.get('new') or j.get('expected') or '?')[:12]}, phase {j.get('phase', '?')}"
        busy = _busy(root) if _resume_point(root, j)[2] else None
        if busy:
            return _refuse(res, "interrupted", f"an update was interrupted ({what}) — "
                                               f"{deferred_recovery(busy)}", "interrupted")
        if _restore_failures(j):
            freeze = str(j.get("freeze") or "")
            return _refuse(res, "interrupted", f"an update was rolled back but restoring the packages from "
                                               f"{freeze} failed ({_restore_failures(j)} of {RESTORE_ATTEMPTS} "
                                               f"attempts; {what}) — fix pip or the network and run pip "
                                               f"install -r {freeze}, then `neptune-memory update apply` "
                                               "clears it", "interrupted")
        return _refuse(res, "interrupted", f"an update was interrupted ({what}) — "
                                           "`neptune-memory update apply` (or the daemon, with policy "
                                           "apply) verifies it and rolls back if needed", "interrupted")
    if is_store_clone(root):
        return _refuse(res, "store-clone", f"{root} is the KiroCrew store clone (write-protected, "
                                           "replaced by `kirocrew app update`) — never updated here")
    # The git-dir check first: _writable resolves the .git dir and reads a
    # non-git tree as "not writable", which named the wrong problem
    #.
    if git(root, "rev-parse", "--git-dir").returncode != 0:
        return _refuse(res, "checkout", f"{root} is not a git checkout", "error")
    if not _writable(root):
        return _refuse(res, "writable", f"{root} (or its .git) is not writable by you")
    _pass(res, "checkout")

    st = git(root, "status", "--porcelain", "--untracked-files=no")
    if st.returncode != 0:
        return _refuse(res, "clean", f"git status failed: {st.stderr.strip()[:200]}", "error")
    if st.stdout.strip():
        n = len(st.stdout.strip().splitlines())
        return _refuse(res, "clean", f"working tree has {n} modified tracked file(s) — commit or stash first")
    _pass(res, "clean")

    sym = git(root, "symbolic-ref", "-q", "--short", "HEAD")
    if sym.returncode != 0 or not sym.stdout.strip():
        return _refuse(res, "attached", "HEAD is detached — check out the channel branch first")
    res["branch"] = branch = sym.stdout.strip()
    _pass(res, "attached", branch)
    if branch != ch:
        return _refuse(res, "branch", f"on branch {branch!r}, the update channel is {ch!r} "
                                      f"(`git switch {ch}` or `neptune-memory update check --channel {branch}`)")
    _pass(res, "branch", branch)

    up = git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if up.returncode != 0 or not up.stdout.strip():
        return _refuse(res, "upstream", f"branch {branch!r} has no upstream (`git branch -u origin/{branch}`)")
    _pass(res, "upstream", up.stdout.strip())

    origin = _out(root, "remote", "get-url", "origin")
    if not origin:
        return _refuse(res, "origin", "no `origin` remote")
    res["origin"] = origin
    recorded = _settings(data).get("origin") or ""
    if recorded and recorded != origin:
        return _refuse(res, "origin", f"origin URL changed since the first update (was {recorded!r}, "
                                      f"now {origin!r}) — if the move is legitimate, run "
                                      "`neptune-memory update trust-origin`")
    _pass(res, "origin", "recorded" if recorded else "not yet recorded")

    if kirocrew_source_is(root) and not force_kirocrew:
        return _refuse(res, "kirocrew", "the KiroCrew app is installed from this checkout — use "
                                        "\"Update code\" in the KiroCrew app (it also re-wires the agents), "
                                        "or pass --force-kirocrew")
    _pass(res, "kirocrew")

    if not offline:
        # An explicit refspec: `fetch origin <ch>` writes refs/remotes/origin/<ch>
        # only through remote.origin.fetch, so with that config removed the
        # fetch succeeded and the ref read below was whatever was planted
        # there. The channel is regex-checked.
        f = git(root, "fetch", "--quiet", "origin", f"+refs/heads/{ch}:refs/remotes/origin/{ch}",
                timeout=FETCH_TIMEOUT_S)
        if f.returncode != 0:
            kind = classify_fetch_failure(f.stderr, f.returncode)
            msg = (f.stderr.strip().splitlines() or [""])[-1][:200]
            low = (f.stderr or "").lower()
            if kind == "error":
                why = f"fetch from origin failed ({msg})"
            elif any(p in low for p in _AUTH_PATTERNS):
                why = f"could not authenticate to origin — skipped ({msg})"
            else:
                why = f"origin unreachable — skipped ({msg})"
            return _refuse(res, "fetch", why, kind)
        _pass(res, "fetch")

    res["head"] = _out(root, "rev-parse", "HEAD")
    res["remote"] = _out(root, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{ch}")
    if not res["remote"]:
        return _refuse(res, "fetch", f"no origin/{ch} ref (fetch it first)", "offline" if offline else "error")
    counts = _out(root, "rev-list", "--left-right", "--count", f"HEAD...origin/{ch}")
    try:
        ahead, behind = (int(x) for x in counts.split())
    except ValueError:
        return _refuse(res, "divergence", "cannot count commits against origin", "error")
    res["ahead"], res["behind"] = ahead, behind
    if ahead > 0:
        return _refuse(res, "divergence", f"{ahead} local commit(s) not on origin/{ch} — diverged, "
                                          "never auto-merged", "diverged")
    _pass(res, "divergence", f"behind {behind}")
    if behind == 0:
        res["result"], res["detail"] = "up-to-date", f"up to date with origin/{ch}"
        return res

    schema = schema_gate(root, ch)
    res["schema"] = schema
    if not schema["ok"]:
        return _refuse(res, "schema", schema["detail"])
    _pass(res, "schema")

    # Deployed servers on this checkout's venv matter only when pip will run.
    changed = _changed_files(root, "HEAD", f"origin/{ch}")
    pip_runs = _deps_changed(changed)
    if not pip_runs and changed:
        # A regular install reinstalls on any change.
        py = _venv_py(root)
        pip_runs = bool(py) and _needs_reinstall(changed, install_mode(py))
    busy = busy_state(root, venv=pip_runs)
    res["busy"] = busy
    if _is_busy(busy) and not force_busy:
        if _busy_unknown(busy):
            return _refuse(res, "quiesce", f"{busy_summary(busy)} ({UNKNOWN_BUSY_HINT})",
                           "deferred")
        return _refuse(res, "quiesce", f"{busy_summary(busy)} ({BUSY_HINT})",
                       "deferred")
    _pass(res, "quiesce", "forced" if force_busy and _is_busy(busy) else "")

    res["result"], res["applicable"] = "available", True
    res["detail"] = f"{behind} new commit(s) on origin/{ch}"
    rb = rolled_back_record(data)
    if rb is not None and rb["commit"] == res["remote"]:
        # Shown by `update check` and the doctor's checkout-state row.
        res[ROLLED_BACK_KEY] = rb
        res["detail"] += (f" — {_rolled_back_note(rb)}; unattended applies skip it until a newer "
                          "upstream commit, or a manual `neptune-memory update apply`")
    return res


def check(root, *, offline: bool = False, channel: str = "") -> dict:
    """Report whether an update is available and would apply; records ``services.update.last_check``."""
    res = evaluate(Path(root), offline=offline, channel=channel)
    _record_service({"last_check": res["checked_at"], "last_check_result": res["result"],
                     "last_check_detail": res["detail"][:300]})
    return res


# -------------------------------------------------------------------- apply


def _opt(opts, name: str, default=None):
    if isinstance(opts, dict):
        return opts.get(name, default)
    return getattr(opts, name, default)


def _venv_py(root: Path) -> str:
    py = paths.venv_python(root) if Path(root) == paths.checkout_root() else None
    if py is None:
        cand = Path(root) / ".venv" / "bin" / "python3"
        py = cand if cand.exists() and os.access(cand, os.X_OK) else None
    return str(py) if py else ""


def install_mode(py: str) -> str:
    """``editable`` | ``regular`` from the venv's ``direct_url.json`` (PEP 610)."""
    code = ("import importlib.metadata as m, json, sys\n"
            "try:\n"
            "    t = m.distribution('neptune-memory').read_text('direct_url.json') or '{}'\n"
            "except Exception:\n"
            "    t = '{}'\n"
            "d = json.loads(t)\n"
            "print('editable' if (d.get('dir_info') or {}).get('editable') else 'regular')\n")
    try:
        r = _run([py, "-I", "-c", code], timeout=60)
    except (OSError, subprocess.SubprocessError):
        return "regular"
    return "editable" if r.stdout.strip() == "editable" else "regular"


def _pip(py: str, args: list, root: Path) -> subprocess.CompletedProcess:
    """pip runner seam (monkeypatched in tests); never raises.

    A timeout (rc 124, as ``git``) or a spawn failure becomes a non-zero
    result, so the reinstall fails closed into a rollback and a rollback whose
    restore fails still finishes its other steps.
    """
    argv = [py, "-m", "pip", *args]
    try:
        return _run(argv, cwd=str(root), timeout=PIP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"pip {args[0]} timed out after {PIP_TIMEOUT_S}s")
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 1, "", f"cannot run pip: {exc}")


def _snapshot_freeze(py: str, root: Path) -> str:
    r = _pip(py, ["freeze", "--exclude-editable"], root)
    if r.returncode != 0:
        raise UpdateError(f"pip freeze failed: {(r.stderr or '').strip()[:200]}")
    d = fsutil.ensure_private_dir(paths.state_dir() / "update")
    dest = d / f"pip-freeze-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}.txt"
    fsutil.atomic_write_text(dest, r.stdout, own=True)
    return str(dest)


def _reinstall(py: str, root: Path, mode: str) -> subprocess.CompletedProcess:
    target = f".{VENV_EXTRAS}"
    args = ["install", "--quiet", "-e", target] if mode == "editable" else ["install", "--quiet", target]
    return _pip(py, args, root)


def _install_launchers(py: str, root: Path) -> subprocess.CompletedProcess:
    script = Path(root) / "bin" / "install-launchers"
    if not script.is_file():
        return subprocess.CompletedProcess([str(script)], 0, "", "no bin/install-launchers")
    try:
        # --keep-foreign: an update never takes over another checkout's launchers.
        return _run([py or sys.executable, str(script), "--keep-foreign"], cwd=str(root), timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess([str(script)], 1, "", str(exc))


def _refresh_harnesses() -> list:
    """``refresh --repoint-only`` for every harness recorded in control.json; never raises."""
    notes = []
    try:
        names = sorted(registry.load().get("harnesses", {}))
    except registry.RegistryError as exc:
        return [f"harness refresh skipped: {exc}"]
    if not names:
        return notes
    try:
        from . import adapters
    except Exception as exc:  # noqa: BLE001
        return [f"harness refresh skipped: {exc}"]
    ns = argparse.Namespace(repoint_only=True, yes=True, only=[], exclude=[], no_hooks=False,
                            no_mcp=False, force_mcp=False, project="", scope="",
                            allow_read_tools=False, dry_run=False, graph="",
                            attended=output.attended())  # the daemon's apply is not
    for n in names:
        try:
            r = adapters.get(n).refresh(ns)
            if isinstance(r, dict) and r.get("ok") is False:
                notes.append(f"harness {n}: refresh reported a problem")
        except Exception as exc:  # noqa: BLE001 — one harness never fails the update
            notes.append(f"harness {n}: refresh failed ({type(exc).__name__}: {exc})")
    return notes


def _package_changed(changed: list | None) -> bool:
    """Whether the update may have changed code a long-lived package process
    runs: any ``neptune_memory/`` file or a dependency (unknown: yes)."""
    if changed is None:
        return True
    return _deps_changed(changed) or any(p.startswith("neptune_memory/") for p in changed)


def _refresh_checkout_services(root: Path, changed: list | None = None) -> list:
    """What an applied update must refresh beside the harness entries; never
    raises. Imported after the merge, so the NEW code decides (as
    ``_refresh_harnesses`` imports the adapters).

    * the worker agent config ``bin/worker-loop`` runs (``workeragent``):
      written in launcher form, so workers run the updated checkout;
    * the episode-index daemon, restarted when it runs this checkout and the
      update touched the package (*changed*: the merged files): the quiesce
      gate does not wait for it, and it would keep the old indexing code.
    """
    notes = []
    try:
        from . import workeragent

        res = workeragent.ensure(root)
        if not res.get("ok"):
            notes.append(f"worker agent config: {res.get('detail') or 'not written'}")
    except Exception as exc:  # noqa: BLE001 — never fails the update
        notes.append(f"worker agent config: {type(exc).__name__}: {exc}")
    if _package_changed(changed):
        try:
            from . import services

            ix = services.index_restart_for_update(root)
            if not ix.get("ok"):
                notes.append(f"episode index: {ix.get('detail') or 'restart failed'} — "
                             "restart it with `neptune-memory index stop && neptune-memory index start`")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"episode index: {type(exc).__name__}: {exc}")
    return notes


def _signal_daemon() -> str:
    try:
        from . import daemon

        return "signalled" if daemon.signal_reload() else "not running"
    except Exception as exc:  # noqa: BLE001
        return f"not signalled ({type(exc).__name__})"


#: bin/worker-supervisor's INSTALLED_HEAD_STAMP: the commit an update last
#: installed into the venv. A supervisor restarts itself onto a fast-forward
#: of its start commit only when this names it, so a developer's commits,
#: rebases and bisects in the checkout never restart it.
INSTALLED_HEAD_STAMP = "neptune-memory-installed-head"


def _stamp_installed(py, root: Path) -> str:
    """Record *root*'s HEAD as installed in *py*'s venv. A note, or "" when
    written. Never raises."""
    tmp = None
    try:
        venv = Path(py).parent.parent
        if not (venv / "pyvenv.cfg").is_file():
            return "installed-head stamp skipped (not a venv)"
        head = _out(root, "rev-parse", "HEAD")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head or ""):
            return "installed-head stamp skipped (HEAD unknown)"
        tmp = venv / f".{INSTALLED_HEAD_STAMP}.{os.getpid()}"
        tmp.write_text(head + "\n", encoding="ascii")
        os.replace(tmp, venv / INSTALLED_HEAD_STAMP)
        return ""
    except Exception as exc:  # noqa: BLE001 — a stamp never fails the update
        # A failed replace leaves the temp file: remove it, as
        # admin._stamp_installed_head does.
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return f"installed-head stamp not written ({type(exc).__name__}: {exc})"


#: How long the fallback (an older supervisor without in-place restart) waits
#: for it to exit after SIGTERM before saying it is still stopping. A tick
#: in the middle of a graph call takes longer than stop_supervisor's 3 s.
SUPERVISOR_EXIT_WAIT_S = 15.0


def _relauncher(graph_id: str) -> str:
    """What relaunches a stopped supervisor of *graph_id* by itself: a legacy
    keep-alive (cron, launchd) covering it, the running daemon, or "" (nothing:
    a host with neither must not be told otherwise). Never raises."""
    try:
        from . import daemon, services

        keep = services.legacy_keepalives()
        if keep.get("supervisor") and (not keep.get("supervisor_graph_ids")
                                       or graph_id in keep["supervisor_graph_ids"]):
            return "its keep-alive (" + ", ".join(keep["supervisor"]) + ")"
        return "the daemon" if daemon.lock_held() is True else ""
    except Exception:  # noqa: BLE001 — unknown: claim nothing
        return ""


def _relaunch_note(services, alias: str, who: str, how: str) -> str:
    """Start graph *alias*'s supervisor from this checkout; the note to report.
    *how* says why it is not running ("stopped", "exited before the restart")."""
    e = services.ensure_supervisor(alias)
    if e.get("ok"):
        return f"supervisor {alias}: restarted on the new code"
    return (f"supervisor {alias}: {how}; relaunch failed ({e.get('detail')}) — "
            + (f"{who} retries within a minute, or " if who else "")
            + f"`neptune-memory supervisor start --graph {alias}`")


def _restart_supervisors(root: Path, unrestarted: list | None = None) -> list:
    """Restart this checkout's running worker supervisors so they run the code
    now on disk.

    Only a supervisor whose command line is this checkout's
    ``bin/worker-supervisor`` is touched, and never one the user stopped. One
    that restarts in place (its metadata says ``reexec``) gets SIGUSR1 and
    re-execs itself between ticks: same pid and env, no keepalive needed. An
    older one is stopped (``mark=False``; the worker-loops it started keep
    running in their own sessions), given up to
    :data:`SUPERVISOR_EXIT_WAIT_S` to exit, and relaunched from this
    checkout. A note says who relaunches it only when something does.

    Each supervisor left on the previous code (refused, still stopping, an
    error) is appended to *unrestarted* as ``{pid, args, what}``, for the
    stale-process notice. Never raises."""
    try:
        from . import services

        graphs = registry.load().get("graphs") or {}
    except Exception as exc:  # noqa: BLE001 — never fails the update
        return [f"supervisors not restarted ({type(exc).__name__}: {exc})"]
    roots = {str(root), os.path.realpath(str(root))}
    notes = []

    def left(pid, note):
        notes.append(note)
        if unrestarted is not None and isinstance(pid, int):
            args = dict(_ps_processes() or []).get(pid) or services.process_cmdline(pid)
            unrestarted.append({"pid": pid, "args": str(args)[:200], "what": "worker supervisor"})

    for alias, entry in sorted(graphs.items()):
        if not isinstance(entry, dict) or not entry.get("supervisor", True) or entry.get("graph_id") == "local":
            continue
        pid = None
        try:
            st = services.supervisor_status(alias, scan_foreign=False)
            pid = st.get("pid")
            if not st.get("running") or st.get("stopped_by_user") or not isinstance(pid, int):
                continue
            if not _runs_program_of(services.process_cmdline(pid), roots, "worker-supervisor"):
                continue
            manual = f"`neptune-memory supervisor stop --graph {alias}` then `supervisor start --graph {alias}`"
            x = services.reexec_supervisor(alias)
            if x.get("signalled"):
                notes.append(f"supervisor {alias}: restarting in place on the new code")
                continue
            who = _relauncher(str(entry.get("graph_id") or ""))
            if not x.get("unsupported"):
                if not services._pid_alive(pid):
                    # It exited between the status read and the signal: it runs
                    # no code at all now, so start it on the new code rather
                    # than call it "still on the previous code".
                    notes.append(_relaunch_note(services, alias, who, "exited before the restart"))
                    continue
                left(pid, f"supervisor {alias}: still on the previous code ({x.get('detail')}) — {manual}")
                continue
            r = services.stop_supervisor(alias, mark=False)
            exited = bool(r.get("exited"))
            if r.get("stopped") and not exited:
                deadline = time.monotonic() + SUPERVISOR_EXIT_WAIT_S
                while time.monotonic() < deadline and services._pid_alive(pid):
                    time.sleep(0.5)
                exited = not services._pid_alive(pid)
            if exited:
                notes.append(_relaunch_note(services, alias, who, "stopped"))
            elif r.get("stopped"):
                left(pid, f"supervisor {alias}: still stopping after {SUPERVISOR_EXIT_WAIT_S:.0f}s; "
                          + (f"{who} relaunches it on the new code" if who else
                             f"once it exits, start it with `neptune-memory supervisor start --graph {alias}`"))
            else:
                left(pid, f"supervisor {alias}: still on the previous code ({r.get('detail')}) — {manual}")
        except Exception as exc:  # noqa: BLE001 — one graph never fails the update
            try:
                left(pid, f"supervisor {alias}: not restarted ({type(exc).__name__}: {exc})")
            except Exception:  # noqa: BLE001
                notes.append(f"supervisor {alias}: not restarted ({type(exc).__name__}: {exc})")
    return notes


def _web_servers(root: Path, procs: list) -> list:
    """``bin/start-web.sh``'s server of this checkout: ``python3 -c "... from
    neptune_memory.web import app ..."`` started in the checkout root (no root
    path in argv, so its cwd decides). Linux only (``/proc/<pid>/cwd``)."""
    real = os.path.realpath(str(root))
    found = []
    for pid, args in procs:
        if "neptune_memory.web" not in args:
            continue
        try:
            if os.path.realpath(os.readlink(f"/proc/{pid}/cwd")) == real:
                found.append({"pid": pid, "args": args[:200]})
        except OSError:
            continue
    return found


def stale_processes(root: Path) -> list:
    """NeptuneMemory processes of this checkout that keep the code they
    started with: MCP servers of running agent sessions (on this checkout or
    its venv), worker-loop / backfill runs a forced apply went past, and the
    web server. Each is ``{pid, args, what}``. An unreadable process list is
    ``[]`` here: this is a notice, not a gate."""
    with _one_ps_scan():
        procs = _procs()
        if procs is None:
            return []
        out = []
        for what, items in (("MCP server", live_mcp_servers(root) + live_venv_servers(root)),
                            ("worker-loop/backfill run", live_worker_processes(root)),
                            ("web server", _web_servers(root, procs))):
            out += [{**i, "what": what} for i in items if i.get("pid")]
    return out


def stale_note(stale: list) -> str:
    """One line naming what still runs the previous code, or ""."""
    if not stale:
        return ""
    named = ", ".join(f"pid {p['pid']} ({p['what']})" for p in stale[:8])
    more = f" and {len(stale) - 8} more" if len(stale) > 8 else ""
    return (f"{len(stale)} process(es) still run the previous code: {named}{more} — restart those agent "
            "sessions and servers (they pick up the new code when they start again)")


def _verify(root: Path) -> tuple:
    """Run the NEW launcher's install check in a fresh process. ``(ok, detail)``."""
    launcher = Path(root) / "bin" / "neptune-memory"
    if not launcher.is_file():
        return False, "bin/neptune-memory missing after the update"
    try:
        r = _run([str(launcher), "doctor", "--offline", "--section", "install", "--json"],
                 cwd=str(root), timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"cannot run the new launcher: {exc}"
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
        return False, f"doctor --section install exited {r.returncode}: {' | '.join(tail)[:300]}"
    return True, "install checks pass"


def _announce_verified(root: Path, py, changed: list | None) -> dict:
    """Everything a verified install announces, for a fresh apply and for a
    recovered one alike: harnesses repoint, checkout services refresh, the
    daemon reloads, the installed-head stamp is written and supervisors
    restart onto the new code. Only verified code is announced: callers run
    this after _verify passes, never before. A recovery that skipped it left
    the supervisor on the old code with no stamp for its watcher and nothing
    in doctor.

    @returns ``{steps, warnings, stale}``
    """
    warnings = list(_refresh_harnesses())
    warnings.extend(_refresh_checkout_services(root, changed))
    steps = [f"daemon {_signal_daemon()}"]
    stamp = _stamp_installed(py, root)
    if stamp:
        warnings.append(stamp)
    unrestarted: list = []
    steps.extend(_restart_supervisors(root, unrestarted))
    stale = stale_processes(root) + unrestarted
    if stale:
        warnings.append(stale_note(stale))
    return {"steps": steps, "warnings": warnings, "stale": stale}


def _stale_record(stale: list | None) -> list:
    """The ``stale`` list as ``services.update`` keeps it (doctor re-checks
    which of these pids are still alive)."""
    return [{"pid": p["pid"], "args": p["args"][:120], "what": p["what"]} for p in stale or []][:20]


def _changed_files(root: Path, prev: str, new: str) -> list | None:
    """Files changed in ``prev..new``, or None when ``git diff`` failed
    (unknown - callers must not read it as "nothing changed")."""
    r = git(root, "diff", "--name-only", f"{prev}..{new}")
    return [f for f in r.stdout.splitlines() if f] if r.returncode == 0 else None


def _deps_changed(changed: list | None) -> bool:
    """Whether dependency files may have changed: an unknown diff (None) fails
    closed to "yes", so a reinstall runs rather than new code on an old venv."""
    return changed is None or any(f in DEP_FILES for f in changed)


def _needs_reinstall(changed: list | None, mode: str) -> bool:
    """Whether an applied update must reinstall the package.

    An editable install imports the working tree, so only dependency-file
    changes need pip. A regular (non-editable) install imports a copy in
    site-packages, so ANY changed file leaves the old code running until it is
    reinstalled. An unknown diff fails closed to "yes".
    """
    if _deps_changed(changed):
        return True
    return mode == "regular" and bool(changed)


def _commit_log(root: Path, prev: str, new: str) -> list:
    r = git(root, "log", "--oneline", f"-n{MAX_LOG_LINES}", f"{prev}..{new}")
    return r.stdout.strip().splitlines() if r.returncode == 0 else []


#: The note _rollback starts with when the tree could not be reset to prev.
RESET_FAILED = "git reset --keep FAILED"


def _reset_failed(notes: list) -> bool:
    return any(str(n).startswith(RESET_FAILED) for n in notes)


#: The journal ``reason`` of a step-back for workers or servers that started
#: during an apply: the commit did not fail, so it is never recorded as rolled back.
QUIESCE_REASON = "quiesce"

def _deferred(what: str, busy: dict) -> str:
    """Why *what* waits, by what :func:`busy_state` actually saw: live work,
    or a process list it could not read (then the remedy is --force-busy,
    not "let the work finish")."""
    if _busy_unknown(busy):
        return f"{what} waits: {busy_summary(busy)} ({busy_hint(busy)})"
    return f"{what} waits while workers or MCP servers of this checkout are live ({BUSY_HINT})"


def deferred_rollback(busy: dict) -> str:
    """Why a decided rollback's package restore waits (the tree is already reset)."""
    return _deferred("the rollback's package restore", busy)


def deferred_recovery(busy: dict) -> str:
    """Why a recovery that needs a reinstall waits (shared by apply and check)."""
    return _deferred("an interrupted update needs a reinstall, which", busy)


def _busy(root: Path) -> dict | None:
    """Busy for a step that runs pip (so the venv servers count too): the busy
    state when busy (for :func:`_deferred`), else None."""
    busy = busy_state(root)
    return busy if _is_busy(busy) else None


def _rollback(root: Path, prev: str, py: str, freeze: str) -> list:
    """Reset the tree to *prev*, restore the venv from *freeze*, relink the
    launchers and tell the daemon.

    When the reset fails the tree is still the update's, so nothing else runs
: restoring the old packages and reinstalling
    from a tree still at the new commit would leave code and venv mixed. The
    first note then starts with :data:`RESET_FAILED`, and the caller keeps the
    journal in ``rolling-back`` so the next apply or recovery finishes it.
    """
    notes = []
    r = git(root, "reset", "--keep", prev)
    if r.returncode != 0:
        notes.append(f"{RESET_FAILED}: {r.stderr.strip()[:200]}")
        return notes
    notes.append("git reset --keep: ok")
    if freeze and py:
        p = _pip(py, ["install", "--quiet", "-r", freeze], root)
        notes.append("pip restore: ok" if p.returncode == 0 else f"pip restore failed (rc {p.returncode})")
        # The package itself is excluded from the freeze; reinstall it from prev's tree.
        m = _reinstall(py, root, install_mode(py))
        notes.append("package reinstall: ok" if m.returncode == 0 else f"package reinstall failed (rc {m.returncode})")
    lr = _install_launchers(py, root)
    notes.append("launchers: ok" if lr.returncode == 0 else f"launchers failed (rc {lr.returncode})")
    if freeze and py:   # the venv holds prev's package again
        notes.append(_stamp_installed(py, root) or "installed-head stamp: ok")
    # The daemon may hold code from the failed update (an earlier signal, or a
    # reload of its own): tell it to reload the restored tree.
    notes.append(f"daemon {_signal_daemon()}")
    # A supervisor may have imported modules of the failed tree meanwhile.
    notes.extend(_restart_supervisors(root))
    return notes


# ------------------------------------------------------------ crash journal
#
# Rollback lives in this process's memory, so an apply killed mid-way (launchd
# ExitTimeOut / systemd TimeoutStopSec after SIGTERM, a SIGKILL, Ctrl-C during
# pip) left HEAD fast-forwarded over a half-installed venv, and the next check
# saw "up-to-date": verify and rollback never ran. The journal is
# written before the merge and removed only after success or a completed
# rollback; whoever next holds the checkout lock finishes the job.

JOURNAL_SCHEMA = 1


def journal_path(root) -> Path:
    """Own state (``state_dir/update``), one file per checkout: never inside
    ``.git``, whose mode a private-dir write would change."""
    import hashlib

    key = hashlib.sha256(str(git_common_dir(Path(root))).encode()).hexdigest()[:16]
    return paths.state_dir() / "update" / f"pending-{key}.json"


def read_journal(root) -> dict | None:
    """The interrupted-apply record for *root*, or None. A record that cannot
    be read is ``{"malformed": True, "detail": ...}``."""
    try:
        path = journal_path(root)
    except UpdateError:
        return None
    data, err = fsutil.read_json(path, own=True)
    if data is None and not err:
        return None
    if err or not isinstance(data, dict) or not _SHA_RE.fullmatch(str(data.get("prev", ""))):
        return {"malformed": True, "detail": err or "not an update journal", "path": str(path)}
    return data


def _journal(root, doc: dict, **fields) -> dict:
    doc.update(fields, updated_at=_now())
    fsutil.atomic_write_json(journal_path(root), doc, own=True)
    return doc


def _ours_freeze(freeze: str) -> bool:
    """A pip freeze this module wrote (``state_dir/update/pip-freeze-*``)."""
    real = os.path.realpath(freeze)
    return (os.path.dirname(real) == os.path.realpath(paths.state_dir() / "update")
            and os.path.basename(real).startswith("pip-freeze-"))


def _journal_drop(root, freeze: str = "") -> None:
    """Drop the journal; with *freeze*, also the pre-update freeze it named,
    spent once the update is applied or rolled back. Only a freeze we wrote is ever removed."""
    with contextlib.suppress(OSError, UpdateError):
        journal_path(root).unlink()
    if freeze and _ours_freeze(freeze):
        with contextlib.suppress(OSError):
            os.unlink(freeze)


def _drop_after_rollback(root, freeze: str, notes: list) -> str:
    """Drop the journal after a rollback. The freeze goes too, unless
    restoring from it failed: then it is the only record of the old package
    set, so it is kept and named. Returns a
    detail suffix ("" when nothing was kept)."""
    failed = any(str(n).startswith(("pip restore failed", "package reinstall failed")) for n in notes)
    if freeze and failed:
        # The reset was good but the venv is not the old one: keep the journal
        # in rolling-back, so the next apply/recover retries the restore from
        # the freeze instead of reporting a clean checkout.
        j = read_journal(root)
        if j is not None and not j.get("malformed"):
            tries = _restore_failures(j) + 1
            if tries < RESTORE_ATTEMPTS:
                with contextlib.suppress(OSError, UpdateError, fsutil.UnsafePath):
                    _journal(root, j, phase="rolling-back", freeze=freeze, restore_failures=tries)
                    return (f"; the package restore failed (attempt {tries} of {RESTORE_ATTEMPTS}): the "
                            f"pre-update package list is kept at {freeze} and so is the update journal, so "
                            f"the next `neptune-memory update apply` retries the restore (or: pip install -r "
                            f"{freeze})")
            else:
                # Bounded: every retry
                # re-ran pip, the launchers and a daemon reload, and while the
                # journal stayed no update check ever saw a newer upstream
                # commit that might fix the dependency. Give up loudly.
                _journal_drop(root)
                return (f"; the package restore failed {tries} times, so the venv may not match the "
                        f"checkout: run pip install -r {freeze} yourself (the pre-update package list is "
                        "kept there). The update journal was dropped, so update checks resume")
        _journal_drop(root)
        return f"; the pre-update package list is kept at {freeze} (retry: pip install -r {freeze})"
    _journal_drop(root, freeze)
    return ""


#: Failed package restores after a rollback before the journal is dropped.
RESTORE_ATTEMPTS = 3


def _restore_failures(j) -> int:
    n = j.get("restore_failures") if isinstance(j, dict) else 0
    return n if isinstance(n, int) and n > 0 else 0


def _restore_pending(root) -> dict | None:
    """The journal when a rollback's package restore failed and will be retried."""
    j = read_journal(root)
    return j if j is not None and not j.get("malformed") and _restore_failures(j) else None


def _restore_failed(j: dict, steps: list) -> dict:
    """A recovery whose package restore failed again: terminal for this run
    (``failed``), with a remedy that is not "run update apply" (that is what
    just ran)."""
    freeze = str(j.get("freeze") or "")
    left = RESTORE_ATTEMPTS - _restore_failures(j)
    return {"result": "failed", "steps": steps,
            "detail": (f"the checkout is back at {str(j.get('prev') or '?')[:12]}, but restoring its packages "
                       f"from {freeze} failed again (attempt {_restore_failures(j)} of {RESTORE_ATTEMPTS}) — "
                       f"fix pip or the network and run pip install -r {freeze}; the next update apply "
                       f"then clears this. After {left} more failed attempt(s) the journal is dropped and "
                       "update checks resume")}


def _stuck_rollback(prev: str, new: str, notes: list, why: str) -> str:
    """The detail for a rollback whose ``git reset`` failed (journal kept)."""
    reason = next((str(n)[len(RESET_FAILED):].lstrip(": ") for n in notes
                   if str(n).startswith(RESET_FAILED)), "")
    return (f"{why} — the rollback could not reset the tree to {prev[:12]} ({reason or 'git failed'}); "
            f"the checkout is still at {new[:12]} and the update journal is kept in phase rolling-back: "
            "fix the tree (`git status`), then `neptune-memory update apply` finishes the rollback")


def _resume_point(root: Path, j: dict) -> tuple:
    """``(new, head, reinstall)`` for a valid journal: the update's target (its
    ``expected`` when the kill came before ``merged`` was written), HEAD now,
    and whether finishing the update needs a reinstall (dependency files
    changed and the venv may still be the old one)."""
    prev, new, phase = j["prev"], str(j.get("new") or ""), str(j.get("phase") or "")
    head = _out(root, "rev-parse", "HEAD")
    expected = str(j.get("expected") or "")
    if not new and expected and head == expected:
        new = expected
    py = _venv_py(root) if new and head == new and phase in ("merging", "merged", "reinstalling") else ""
    reinstall = bool(py) and _needs_reinstall(_changed_files(root, prev, new), install_mode(py))
    return new, head, reinstall


def _recover_locked(root: Path, *, force_busy: bool = False) -> dict | None:
    """Finish an interrupted apply. Caller holds the checkout lock, so the
    journal's writer is dead (flock dies with its process).

    A kill before the reinstall finished (phases ``merging``, ``merged``,
    ``reinstalling``) leaves the old venv under new code, and ``_verify`` only
    imports the core modules, so recovery reinstalls whenever the update
    changed a dependency file. That reinstall
    waits, like an apply does, while workers or MCP servers of this checkout
    are live, unless *force_busy* (N-3).

    @returns None when there was nothing to recover, else ``{result, detail,
    steps}``: ``completed`` (the new tree verifies), ``rolled-back``,
    ``restored`` (HEAD was already back at prev), ``deferred`` (busy; the
    journal is kept), ``failed`` (the reinstall it needs could not snapshot
    the venv first, or a rollback could not reset the tree; nothing more is
    done and the journal is kept), or ``abandoned``
    (HEAD moved elsewhere since — nothing is touched). A journal in phase
    ``rolling-back`` with HEAD still at the new commit finishes the rollback
    rather than verifying again.
    """
    j = read_journal(root)
    if j is None:
        return None
    if j.get("malformed"):
        return {"result": "abandoned", "steps": [],
                "detail": f"unreadable update journal {j['path']} ({j['detail']}) — inspect `git log`, "
                          "then delete it"}
    prev, new, phase = j["prev"], str(j.get("new") or ""), str(j.get("phase") or "")
    # Never run an interpreter or a requirements file just because the journal
    # names it: the venv is recomputed, and the freeze must be one we wrote
    #.
    py = _venv_py(root)
    freeze = str(j.get("freeze") or "")
    if freeze and not _ours_freeze(freeze):
        freeze = ""
    new, head, reinstall = _resume_point(root, j)  # new: the journal's expected if killed before ``merged``
    steps: list = [f"recovering an apply interrupted in phase {phase or '?'} ({j.get('updated_at', '?')})"]
    if new and head == new and phase == "rolling-back":
        # The rollback was decided (verify or the reinstall failed) and then
        # interrupted before its reset: finish it. Re-verifying instead could
        # call a half-installed venv "completed", since _verify only imports
        # modules.
        reason = str(j.get("reason") or "")
        busy = _busy(root) if freeze and not force_busy else None
        if busy:
            # Reset the tree now; restore the packages once nothing of this
            # checkout runs (the journal stays in rolling-back for that).
            r = git(root, "reset", "--keep", prev)
            if r.returncode != 0:
                steps.append(f"{RESET_FAILED}: {r.stderr.strip()[:200]}")
                return {"result": "failed", "steps": steps,
                        "detail": _stuck_rollback(prev, new, steps, "an interrupted rollback")}
            steps.append("git reset --keep: ok")
            return {"result": "deferred", "steps": steps,
                    "detail": f"reset to {prev[:12]}; {deferred_rollback(busy)}"}
        steps += _rollback(root, prev, py, freeze)
        if _reset_failed(steps):
            return {"result": "failed", "steps": steps,
                    "detail": _stuck_rollback(prev, new, steps, "an interrupted rollback")}
        kept = _drop_after_rollback(root, freeze, steps)
        pending = _restore_pending(root)
        if pending is not None:
            return _restore_failed(pending, steps)
        if reason == QUIESCE_REASON:
            return {"result": "restored", "steps": steps,
                    "detail": f"finished stepping back to {prev[:12]} (workers or servers had started "
                              f"during the update; {new[:12]} did not fail){kept}"}
        _note_rolled_back(new, prev, reason or "an interrupted rollback, finished")
        return {"result": "rolled-back", "steps": steps, "target": new,
                "detail": f"finished an interrupted rollback of {new[:12]} — rolled back to {prev[:12]}{kept}"}
    if new and head == new:
        if reinstall:
            busy = None if force_busy else _busy(root)
            if busy:
                return {"result": "deferred", "steps": steps, "detail": deferred_recovery(busy)}
            if not freeze:
                # The kill came before the reinstall started: this venv is still the
                # pre-update one, so snapshot it now for a rollback.
                try:
                    freeze = _snapshot_freeze(py, root)
                    _journal(root, j, freeze=freeze)
                except UpdateError as exc:
                    # Without a freeze a failed verify could not restore the old
                    # venv, so do not reinstall at all; keep the journal so a
                    # later run retries (as _apply_locked does).
                    steps.append(f"freeze failed: {exc}")
                    return {"result": "failed", "steps": steps,
                            "detail": f"an interrupted update needs a reinstall, but the pre-update venv "
                                      f"could not be snapshotted ({exc}) — nothing was reinstalled; fix "
                                      "that, then run `neptune-memory update apply` to retry"}
            r = _reinstall(py, root, install_mode(py))
            steps.append("reinstall: ok" if r.returncode == 0 else f"reinstall failed (rc {r.returncode})")
        lr = _install_launchers(py, root)
        steps.append("launchers: ok" if lr.returncode == 0 else f"launchers failed (rc {lr.returncode})")
        ok, detail = _verify(root)
        if ok:
            steps.append("verified")
            # The interrupted apply never reached its own announcement: run it
            # here, before the journal goes, so a kill now repeats it.
            tail = _announce_verified(root, py, _changed_files(root, prev, new))
            _journal_drop(root, freeze)
            _clear_rolled_back()
            done = f"the interrupted update {prev[:12]} → {new[:12]} verifies"
            # Recorded as the apply it finished, so doctor's "processes on
            # previous code" row sees what it left on the old code.
            _record_service({"last_apply": _now(), "prev": prev, "new": new, "result": "applied",
                             "detail": f"recovered: {done}"[:300], "stale": _stale_record(tail["stale"])})
            return {"result": "completed", "steps": steps + tail["steps"], "warnings": tail["warnings"],
                    "stale": tail["stale"], "detail": done}
        _journal(root, j, phase="rolling-back", reason=f"verify failed: {detail}")
        steps += _rollback(root, prev, py, freeze)
        if _reset_failed(steps):
            # Recorded as rolled back only once the reset succeeds (the next
            # recovery does it, from the journal's reason).
            return {"result": "failed", "steps": steps,
                    "detail": _stuck_rollback(prev, new, steps, f"the interrupted update failed to verify "
                                                                 f"({detail})")}
        kept = _drop_after_rollback(root, freeze, steps)
        pending = _restore_pending(root)
        if pending is not None:
            return _restore_failed(pending, steps)
        _note_rolled_back(new, prev, f"verify failed: {detail}")
        return {"result": "rolled-back", "steps": steps, "target": new,
                "detail": f"the interrupted update failed to verify ({detail}) — rolled back to {prev[:12]}{kept}"}
    if head == prev:
        kept = ""
        if phase == "rolling-back":
            busy = _busy(root) if freeze and not force_busy else None
            if busy:
                return {"result": "deferred", "steps": steps, "detail": deferred_rollback(busy)}
            steps += _rollback(root, prev, py, freeze)  # finish it: every step is idempotent
            kept = _drop_after_rollback(root, freeze, steps)
            pending = _restore_pending(root)
            if pending is not None:
                return _restore_failed(pending, steps)
            reason = str(j.get("reason") or "")
            if new and reason and reason != QUIESCE_REASON:
                _note_rolled_back(new, prev, reason)
        else:
            _journal_drop(root, freeze)
        return {"result": "restored", "steps": steps, "detail": f"the checkout is at {prev[:12]}, as before{kept}"}
    # The freeze goes with the journal: nothing would name it afterwards
    #. _journal_drop removes only ours.
    _journal_drop(root, freeze)
    return {"result": "abandoned", "steps": steps,
            "detail": f"HEAD moved to {head[:12]} since the interrupted update ({prev[:12]} → "
                      f"{(new or '?')[:12]}) — left as it is"}


def recover(root, *, force_busy: bool = False) -> dict | None:
    """:func:`_recover_locked` under the checkout lock (the daemon, ``update
    recover``). Raises :class:`UpdateBusy` when another update holds it."""
    with checkout_lock(Path(root)):
        return _recover_locked(Path(root), force_busy=force_busy)


def apply(root, opts=None) -> dict:
    """Gate, lock, fast-forward, reinstall, refresh, verify — or roll back.

    *opts* (namespace or dict): ``force_busy``, ``force_kirocrew``, ``channel``,
    ``interactive`` (a person ran it: records the origin URL and consent on the
    first apply; a non-interactive apply refuses until that happened — M6).

    @returns ``{result, detail, prev, new, commits, steps, warnings, check}``;
    ``result`` is ``applied``, ``up-to-date``, ``rolled-back``, ``failed``,
    ``skipped`` (unattended, and the target is a recorded rolled-back commit —
    ``last_rolled_back`` names it), or the
    refusing check result (``refused``/``deferred``/``diverged``/``offline``/``error``).
    """
    root = Path(root)
    opts = opts or {}
    interactive = bool(_opt(opts, "interactive", False))
    out = {"result": "error", "detail": "", "prev": "", "new": "", "commits": [], "steps": [],
           "warnings": [], "check": {}}
    settings = _settings()
    if not interactive and not settings.get("consent_at"):
        out.update(result="refused", detail="unattended apply needs consent — run "
                                             "`neptune-memory update apply` once yourself first")
        return out
    try:
        with checkout_lock(root):
            rec = _recover_locked(root, force_busy=bool(_opt(opts, "force_busy", False)))
            if rec is not None:
                out["recovered"] = rec
                out["steps"].extend(rec["steps"])
                if rec["result"] in ("deferred", "failed", "rolled-back"):
                    # Not "interrupted … run update apply": that is what just ran
                    #. A failed recovery keeps its
                    # journal; applying over it would bury it. A
                    # rolled-back recovery just watched this target fail verify:
                    # applying it again in the same run would only repeat the
                    # fetch/merge/reinstall/rollback cycle.
                    out.update(result=rec["result"], detail=rec["detail"])
                    return out
                out["warnings"].append(rec["detail"])
                out["warnings"].extend(rec.get("warnings") or [])
                if "stale" in rec:
                    out["stale"] = rec["stale"]
            rb = rolled_back_record()
            if rb is not None and not interactive:
                # Unattended (the daemon's policy-apply path): compare against the
                # last-fetched ref, before evaluate fetches. The daemon's
                # check fetched just before calling apply, so a newer upstream
                # commit is seen; a stale ref costs one skip, not a reinstall.
                try:
                    target = _out(root, "rev-parse", "--verify", "-q",
                                  f"refs/remotes/origin/{channel_for(_opt(opts, 'channel', '') or '')}")
                except UpdateError:
                    target = ""
                if target and target == rb["commit"]:
                    out[ROLLED_BACK_KEY] = rb
                    out.update(result="skipped", detail=f"{_rolled_back_note(rb)} — not applied again "
                                                        "unattended; a newer upstream commit, or a manual "
                                                        "`neptune-memory update apply`, will try again")
                    _record_service({"result": "skipped", "detail": out["detail"][:300]})
                    return out
            res = evaluate(root, channel=_opt(opts, "channel", "") or "",
                           force_kirocrew=bool(_opt(opts, "force_kirocrew", False)),
                           force_busy=bool(_opt(opts, "force_busy", False)))
            out["check"] = res
            _record_service({"last_check": res["checked_at"], "last_check_result": res["result"]})
            if res["result"] != "available":
                out.update(result=res["result"], detail=res["detail"])
                return out
            if ROLLED_BACK_KEY in res:
                out[ROLLED_BACK_KEY] = res[ROLLED_BACK_KEY]
                if not interactive:
                    # The fresh fetch shows the rolled-back commit; the
                    # pre-fetch check above saw a stale ref. Unattended, never apply it again.
                    out.update(result="skipped",
                               detail=f"{_rolled_back_note(res[ROLLED_BACK_KEY])} — not applied again "
                                      "unattended; a newer upstream commit, or a manual "
                                      "`neptune-memory update apply`, will try again")
                    _record_service({"result": "skipped", "detail": out["detail"][:300]})
                    return out
                # A person asked for it (interactive): try again, but say so.
                out["warnings"].append(f"{_rolled_back_note(res[ROLLED_BACK_KEY])} — trying it again")
            if interactive and _opt(opts, "record_consent", True):
                origin = res.get("origin", "")

                def _consent(cur):
                    cur.setdefault("origin", origin)
                    cur.setdefault("consent_at", _now())

                with contextlib.suppress(registry.RegistryError, OSError):
                    _update_settings(_consent)
            applied = _apply_locked(root, res, force_busy=bool(_opt(opts, "force_busy", False)))
            # Merge, never replace: the recovery's steps and detail collected
            # above must survive the fresh apply.
            out["steps"].extend(applied.pop("steps", []))
            out["warnings"].extend(applied.pop("warnings", []))
            out.update(applied)
    except UpdateBusy as exc:
        out.update(result="busy", detail=str(exc))
        return out
    except UpdateError as exc:
        out.update(result="error", detail=str(exc))
    _record_service({"last_apply": _now(), "prev": out["prev"], "new": out["new"], "result": out["result"],
                     "detail": out["detail"][:300],
                     # What still ran the previous code when it applied; doctor
                     # re-checks which of these pids are still alive.
                     "stale": _stale_record(out.get("stale"))})
    return out


def _apply_locked(root: Path, res: dict, *, force_busy: bool = False) -> dict:
    out = {"steps": [], "warnings": []}
    prev = _out(root, "rev-parse", "HEAD")
    if not _SHA_RE.fullmatch(prev):
        raise UpdateError("cannot read HEAD")
    out["prev"] = prev
    # Merge the commit evaluate gated, never the ref by name: a fetch by
    # anyone between the gates and the merge would otherwise fast-forward to
    # commits that never passed the schema, divergence or rolled-back checks
    #.
    target = str(res.get("remote") or "")
    if not _SHA_RE.fullmatch(target):
        raise UpdateError(f"no gated commit to apply (got {target!r})")
    if not force_busy:
        # evaluate's quiesce gate ran before the lock work above; re-check
        # right before the merge so work that started since is not swapped
        # under. Same venv scope as the gate.
        busy = busy_state(root, venv="venv_servers" in (res.get("busy") or {}))
        if _is_busy(busy):
            # Same wording as evaluate()'s gate: an unreadable process list is
            # not live work to finish.
            hint = busy_hint(busy)
            out.update(result="deferred", new=prev, busy=busy,
                       detail=f"{busy_summary(busy)} ({hint})")
            return out
    py = _venv_py(root)
    # ``expected`` is the fast-forward target, so a kill between the merge and
    # the ``merged`` write is still recoverable.
    journal = _journal(root, {"schema": JOURNAL_SCHEMA, "root": str(root), "pid": os.getpid(),
                              "started_at": _now()}, prev=prev, new="", expected=target,
                       py=py, freeze="", phase="merging")
    m = git(root, "merge", "--ff-only", "--quiet", target)
    if m.returncode != 0:
        _journal_drop(root)
        out.update(result="failed", new=prev, detail=f"git merge --ff-only failed: {m.stderr.strip()[:200]}")
        return out
    new = _out(root, "rev-parse", "HEAD")
    out["new"] = new
    _journal(root, journal, new=new, phase="merged")
    out["steps"].append(f"fast-forward {prev[:12]}..{new[:12]}")
    out["commits"] = _commit_log(root, prev, new)

    freeze = ""
    failure = ""
    changed = _changed_files(root, prev, new)
    if changed is None:
        out["warnings"].append("cannot list the changed files (git diff failed) — reinstalling in case "
                               "dependencies changed")
    if not py:
        if _deps_changed(changed):
            out["warnings"].append("dependencies changed but the checkout has no .venv — run `neptune-memory setup`")
    else:
        mode = install_mode(py)
        if _needs_reinstall(changed, mode):
            # The quiesce gate ran before the fetch and merge, which can take a
            # while: an agent started since then would load a venv pip is
            # rewriting. Check again right before pip, and step back if so
            #.
            if not force_busy:
                # pip runs in this branch, whatever changed.
                busy = busy_state(root, venv=True)
                if _is_busy(busy):
                    # Nothing was installed yet: only the tree goes back (no
                    # launcher relink, no daemon signal, no pip).
                    r = git(root, "reset", "--keep", prev)
                    notes = ["git reset --keep: ok" if r.returncode == 0
                             else f"{RESET_FAILED}: {r.stderr.strip()[:200]}"]
                    out["steps"].extend(notes)
                    out["commits"] = []
                    if _reset_failed(notes):
                        _journal(root, journal, phase="rolling-back", reason=QUIESCE_REASON)
                        out.update(result="failed", new=new,
                                   detail=_stuck_rollback(prev, new, notes, "workers or MCP servers of this "
                                                                            "checkout started during the update"))
                        return out
                    _journal_drop(root)
                    what = (busy_summary(busy) if _busy_unknown(busy)
                            else f"{busy_summary(busy)} started during the update")
                    out.update(result="deferred", new=_out(root, "rev-parse", "HEAD"),
                               detail=f"{what} — stepped back to {prev[:12]} before reinstalling; nothing was "
                                      f"reinstalled ({busy_hint(busy)})")
                    return out
            try:
                freeze = _snapshot_freeze(py, root)
                _journal(root, journal, freeze=freeze, phase="reinstalling")
                r = _reinstall(py, root, mode)
                if r.returncode != 0:
                    failure = f"pip install ({mode}) failed: {(r.stderr or '').strip()[-200:]}"
                else:
                    out["steps"].append(f"reinstalled ({mode})")
            except UpdateError as exc:
                failure = str(exc)

    if not failure:
        _journal(root, journal, phase="verifying")
        lr = _install_launchers(py, root)
        if lr.returncode != 0:
            out["warnings"].append(f"install-launchers exited {lr.returncode}")
        else:
            out["steps"].append("launchers installed")
        ok, detail = _verify(root)
        if not ok:
            failure = f"verify failed: {detail}"
        else:
            out["steps"].append("verified")
            tail = _announce_verified(root, py, changed)
            out["steps"].extend(tail["steps"])
            out["warnings"].extend(tail["warnings"])
            out["stale"] = tail["stale"]

    if failure:
        _journal(root, journal, phase="rolling-back", reason=failure)
        notes = _rollback(root, prev, py, freeze)
        out["steps"].extend(notes)
        if _reset_failed(notes):
            # Journal kept in rolling-back, with the reason: the next apply or
            # recovery finishes the rollback and records the commit then.
            out.update(result="failed", detail=_stuck_rollback(prev, new, notes, failure))
            out["new"] = _out(root, "rev-parse", "HEAD")
            return out
        kept = _drop_after_rollback(root, freeze, notes)
        _note_rolled_back(new, prev, failure)
        out.update(result="rolled-back", detail=f"{failure} — rolled back to {prev[:12]}{kept}")
        out["new"] = _out(root, "rev-parse", "HEAD")
        return out
    _journal_drop(root, freeze)
    _clear_rolled_back()
    out.update(result="applied", detail=f"updated {prev[:12]} → {new[:12]}")
    return out


# --------------------------------------------------------------------- doctor


def _age(ts: str) -> str:
    try:
        secs = time.time() - time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")) + time.timezone
    except (TypeError, ValueError):
        return "unknown age"
    if secs < 120:
        return f"{int(secs)}s ago"
    if secs < 7200:
        return f"{int(secs // 60)}m ago"
    if secs < 172800:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def _still_stale(recorded) -> list:
    """The recorded stale processes whose pid still runs the same command."""
    if not isinstance(recorded, list) or not recorded:
        return []
    live = {pid: args for pid, args in (_ps_processes() or [])}
    # An empty recorded ``args`` (the command line was unreadable when it was
    # recorded) would match any process that reuses the pid: "".startswith
    # is always true. Such an entry cannot be confirmed, so it is dropped.
    return [p for p in recorded if isinstance(p, dict) and isinstance(p.get("pid"), int)
            and isinstance(p.get("args"), str) and p["args"]
            and live.get(p["pid"], "").startswith(p["args"])]


def doctor_rows(offline: bool = True, root=None) -> list:
    """Section ``update``: policy, last check, checkout state."""
    sec = "update"
    rows = []
    try:
        data = registry.load()
    except registry.RegistryError as exc:
        return [output.check("update settings", output.ERROR, str(exc), section=sec)]
    pol = effective_policy(data)
    forced = forced_off()
    rows.append(output.check("update policy", output.OK,
                             f"{pol}" + (f" ({NO_AUTO_UPDATE_ENV} is set)" if forced else ""), section=sec))
    svc = data.get("services", {}).get("update") or {}
    if isinstance(svc, dict) and svc.get("last_check"):
        rows.append(output.check("last update check", output.OK,
                                 f"{svc.get('last_check_result', '?')} ({_age(svc['last_check'])})", section=sec))
    else:
        rows.append(output.check("last update check", output.SKIP, "never checked",
                                 "neptune-memory update check", section=sec))
    if isinstance(svc, dict) and svc.get("result") == "rolled-back":
        rows.append(output.check("last update apply", output.WARN, svc.get("detail", "rolled back"),
                                 "neptune-memory update check", section=sec))
    elif rolled_back_record(data) is not None:
        rows.append(output.check("last update apply", output.WARN,
                                 f"{_rolled_back_note(rolled_back_record(data))} — unattended applies skip it",
                                 "neptune-memory update apply", section=sec))
    still = _still_stale(svc.get("stale")) if isinstance(svc, dict) and svc.get("result") == "applied" else []
    if still:
        rows.append(output.check("processes on previous code", output.WARN, stale_note(still),
                                 "restart those agent sessions and servers", section=sec))
    root = Path(root) if root else paths.checkout_root()
    if root is None:
        rows.append(output.check("checkout", output.SKIP, "non-checkout install — nothing to update", section=sec))
        return rows
    res = evaluate(root, offline=offline, data=data)
    status = {"up-to-date": output.OK, "available": output.WARN, "offline": output.WARN, "interrupted": output.WARN,
              "deferred": output.WARN, "refused": output.WARN, "diverged": output.WARN,
              "error": output.ERROR}.get(res["result"], output.WARN)
    busy_remedy = (UNKNOWN_BUSY_HINT if "could not read" in res.get("detail", "") else BUSY_HINT)
    remedy = {"available": "neptune-memory update apply", "deferred": busy_remedy,
              "interrupted": ("delete the journal after checking the checkout"
                              if "unreadable update journal" in res.get("detail", "")
                              else "fix pip or the network, then run the `pip install -r` the detail names"
                              if "restoring the packages" in res.get("detail", "")
                              else busy_remedy if "--force-busy" in res.get("detail", "")
                              else "neptune-memory update apply (verifies the interrupted update or rolls it back)"),
              "offline": "check network / credentials for origin"}.get(res["result"], "")
    rows.append(output.check("checkout state", status, f"{res['result']}: {res['detail']}", remedy, section=sec))
    return rows


# ------------------------------------------------------------------------ CLI


def _root_or_error():
    root = paths.checkout_root()
    if root is None:
        output.error("this neptune-memory is not running from a git checkout — nothing to update")
    return root


def _print_check(res: dict, stream=None) -> None:
    stream = stream or sys.stdout
    stream.write(f"update: {res['result']} — {res['detail']}\n")
    if res.get("branch"):
        stream.write(f"  branch {res['branch']} (channel {res['channel']}), ahead {res['ahead']}, "
                     f"behind {res['behind']}\n")


def cmd_check(args) -> int:
    root = _root_or_error()
    if root is None:
        return EX_FAIL
    try:
        res = check(root, offline=bool(getattr(args, "offline", False)), channel=args.channel or "")
    except UpdateError as exc:
        output.error(str(exc))
        return EX_FAIL
    if res.get("result") == "available":
        log = _commit_log(root, res["head"], res["remote"])
        res["commits"] = log
    if args.json:
        output.emit_json({"update": res})
    else:
        _print_check(res)
        for line in res.get("commits", []):
            print(f"    {line}")
    return EX_FAIL if res["result"] in ("refused", "diverged", "error", "interrupted") else EX_OK


def cmd_apply(args) -> int:
    root = _root_or_error()
    if root is None:
        return EX_FAIL
    if not args.yes:
        pre = evaluate(root, channel=args.channel or "", force_kirocrew=args.force_kirocrew,
                       force_busy=args.force_busy)
        if pre["result"] not in ("available", "interrupted"):
            if args.json:
                output.emit_json({"update": {"result": pre["result"], "detail": pre["detail"], "check": pre}})
            else:
                _print_check(pre)
            return EX_OK if pre["result"] == "up-to-date" else EX_FAIL
        # Under --json the preview and the prompt go to stderr: stdout carries
        # one JSON document (as doctor --fix --json).
        human = sys.stderr if args.json else sys.stdout
        _print_check(pre, human)
        if _tty() and not _settings().get("consent_at"):
            # This apply records standing consent for unattended applies.
            human.write(UNATTENDED_TRUST_NOTICE + "\n")
        question = "Apply this update? [y/N] "
        if pre["result"] == "interrupted":
            question = "Verify the interrupted update (rolling it back if it fails), then apply any update? [y/N] "
        else:
            for line in _commit_log(root, pre["head"], pre["remote"]):
                human.write(f"    {line}\n")
        # Under --json the question goes to stderr, so a terminal there (not on
        # stdout, which may be piped into jq) is what lets a person answer it.
        # Standing consent still needs stdin and stdout (_tty, below).
        if not (sys.stdin.isatty() and human.isatty()):
            output.error("refusing to update without confirmation — re-run with --yes")
            if args.json:
                output.emit_json({"update": {"result": "refused", "detail": "needs confirmation: run at a "
                                             "terminal or pass --yes", "check": pre}})
            return EX_USAGE
        try:
            confirmed = output.ask(question, stream=human).strip().lower() in ("y", "yes")
        except EOFError:
            confirmed = False
        if not confirmed:
            if args.json:
                output.emit_json({"update": {"result": "declined", "detail": "not confirmed", "check": pre}})
            return EX_USAGE  # a declined confirmation is a refusal
    # Consent for unattended applies comes only from a person at a terminal:
    # an agent running `update apply --yes` must not grant it.
    tty = _tty()
    opts = {"interactive": True, "record_consent": tty, "force_busy": args.force_busy,
            "force_kirocrew": args.force_kirocrew, "channel": args.channel or ""}
    res = apply(root, opts)
    if not tty and not _settings().get("consent_at") and not args.json:
        print(CONSENT_HINT)
    if args.json:
        output.emit_json({"update": res})
    else:
        print(f"update: {res['result']} — {res['detail']}")
        for line in res.get("commits", []):
            print(f"    {line}")
        for w in res.get("warnings", []):
            print(f"  {output.glyph(output.WARN)} {w}")
        if res["result"] == "applied":
            print(RESTART_HINT)
    return EX_OK if res["result"] in ("applied", "up-to-date") else EX_FAIL


def trust_origin(root, *, confirm=None, interactive: bool = True) -> dict:
    """Re-pin the update origin to the checkout's current ``origin`` URL.

    The origin recorded at the first interactive apply makes every update
    refuse once the remote changes; this is the one way to accept a
    legitimate move (a renamed repo, ssh → https) without hand-editing
    control.json. Consent for unattended applies is separate
    and left as it is.

    *confirm* is called as ``confirm(recorded, current)`` and must return
    True; ``None`` means the caller already confirmed (``--yes``).

    Not *interactive* (no terminal): the origin is re-pinned but the consent
    for unattended applies is cleared, so an agent that changed the remote
    cannot have the daemon apply from it (the
    same rule as consent itself).

    @returns ``{result, detail, recorded, origin}``; ``result`` is ``trusted``,
    ``unchanged``, ``declined`` or ``error``.
    """
    root = Path(root)
    origin = _out(root, "remote", "get-url", "origin")
    if not origin:
        return {"result": "error", "detail": "no `origin` remote", "recorded": "", "origin": ""}
    recorded = _settings().get("origin") or ""
    out = {"recorded": recorded, "origin": origin}
    if recorded == origin:
        return {**out, "result": "unchanged", "detail": f"{origin} is already the trusted origin"}
    if confirm is not None and not confirm(recorded, origin):
        return {**out, "result": "declined", "detail": "not confirmed — nothing changed"}
    had_consent = bool(_settings().get("consent_at"))

    def _pin(cur):
        cur["origin"] = origin
        if not interactive:
            cur.pop("consent_at", None)

    try:
        _update_settings(_pin)
    except (registry.RegistryError, OSError) as exc:
        return {**out, "result": "error", "detail": str(exc)}
    detail = f"updates now come from {origin}"
    if not interactive and had_consent:
        detail += (" — consent for unattended updates was cleared (no terminal); run "
                   "`neptune-memory update apply` yourself to give it again")
    return {**out, "result": "trusted", "detail": detail}


def cmd_trust_origin(args) -> int:
    root = _root_or_error()
    if root is None:
        return EX_FAIL
    if not args.yes and not (sys.stdin.isatty() and sys.stdout.isatty()):
        output.error("refusing to change the trusted origin without confirmation — re-run with --yes")
        return EX_USAGE

    def _ask(recorded, current):
        print(f"  trusted origin: {recorded or '(none recorded)'}")
        print(f"  current origin: {current}")
        try:
            return input("Trust the current origin for updates? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    res = trust_origin(root, confirm=None if args.yes else _ask,
                       interactive=sys.stdin.isatty() and sys.stdout.isatty())
    if args.json:
        output.emit_json({"trust_origin": res})
    else:
        print(f"update origin: {res['result']} — {res['detail']}")
    if res["result"] == "declined":
        return EX_USAGE  # a declined confirmation is a refusal
    return EX_OK if res["result"] in ("trusted", "unchanged") else EX_FAIL


#: Shown when a person is about to grant standing consent for unattended
#: applies, so the trust model is stated where the choice is made, not only in
#: this module's docstring.
UNATTENDED_TRUST_NOTICE = (
    "  note: with update policy `apply`, the daemon fast-forwards this checkout to origin/<channel> "
    "and runs the new code unattended. No commit or tag signature is checked: anyone who can push "
    "to that branch of the recorded origin gets code run on this machine. Keep policy `check` "
    "(the default) to review each update first.")

CONSENT_HINT = ("  note: unattended updates were not enabled (no terminal) — run "
                "`neptune-memory update apply` or `update policy apply` yourself in a terminal to allow them")


def _tty() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def cmd_policy(args) -> int:
    tty = _tty()
    if args.value:
        root = paths.checkout_root()
        origin = ""
        if root is not None and args.value == "apply":
            origin = _out(root, "remote", "get-url", "origin")

        if args.value == "apply" and tty and not _settings().get("consent_at") and not args.json:
            print(UNATTENDED_TRUST_NOTICE)

        def _set(cur):
            cur["policy"] = args.value
            if args.value == "apply" and tty:
                # Opting in at a terminal is the consent the daemon requires (M6);
                # without one the policy is set but grants nothing.
                cur.setdefault("consent_at", _now())
                if origin:
                    cur.setdefault("origin", origin)

        try:
            _update_settings(_set)
        except (registry.RegistryError, OSError) as exc:
            output.error(str(exc))
            return EX_FAIL
    if args.value == "apply" and not tty and not _settings().get("consent_at") and not args.json:
        print(CONSENT_HINT)
    pol = effective_policy()
    stored = _settings().get("policy") or DEFAULT_POLICY
    if args.json:
        output.emit_json({"policy": pol, "stored": stored,
                          "forced_off": forced_off()})
    else:
        print(f"update policy: {pol}" + (f" (stored {stored}; {NO_AUTO_UPDATE_ENV} is set, forcing off)"
                                         if pol != stored else ""))
    return EX_OK


def register(sub, mcp_sub=None) -> None:
    p = sub.add_parser("update", help="check for and apply checkout updates (gated, reversible)")
    us = p.add_subparsers(dest="update_cmd", metavar="<action>", parser_class=type(p))
    c = us.add_parser("check", help="is an update available, and would it apply?")
    c.add_argument("--json", action="store_true")
    c.add_argument("--channel", default="", help="branch to track (default settings.update.channel or main)")
    c.add_argument("--offline", action="store_true", help="no fetch; compare with the last fetched origin ref")
    c.set_defaults(func=cmd_check)
    a = us.add_parser("apply", help="fast-forward to origin/<channel>, reinstall, verify (rolls back on failure)")
    a.add_argument("--yes", action="store_true", help="no confirmation prompt")
    a.add_argument("--force-busy", action="store_true",
                   help="apply even with live workers, MCP servers, worker-loop or backfill runs of this "
                        "checkout, or when the process list cannot be read")
    a.add_argument("--force-kirocrew", action="store_true",
                   help="apply even though the KiroCrew app installed from this checkout")
    a.add_argument("--channel", default="")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_apply)
    pol = us.add_parser("policy", help="show or set what the daemon does: off | check | apply")
    pol.add_argument("value", nargs="?", choices=POLICIES)
    pol.add_argument("--json", action="store_true")
    pol.set_defaults(func=cmd_policy)
    t = us.add_parser("trust-origin", help="accept the checkout's current origin URL after a legitimate remote move")
    t.add_argument("--yes", action="store_true", help="no confirmation prompt")
    t.add_argument("--json", action="store_true")
    t.set_defaults(func=cmd_trust_origin)
    p.set_defaults(func=lambda a: (p.print_help(), EX_USAGE)[1])

