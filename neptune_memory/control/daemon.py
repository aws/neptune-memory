# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory daemon`` — the optional per-user background daemon.

One process per user keeps the host converged: supervisors running for the
graphs that want one, telemetry uploaded, update checks done, and a status
snapshot written for ``status``/``doctor``. Nothing depends on it — every
command works without it.

* **No listener.** No socket, no port: the snapshot ``state_dir/status.json``
  (0600) is the read side, signals are the control side. Nothing to
  authenticate or expose.
* **Single instance** via ``flock`` on ``state_dir/daemon.lock``. A managed
  instance (``NM_DAEMON_MANAGED=1``, set by the unit) WAITS for the lock
  rather than exiting: with ``KeepAlive {SuccessfulExit: false}`` /
  ``Restart=on-failure`` an exit-0 "someone else has it" would leave no daemon
  at all once a foreground one stops (finding 13). A foreground ``daemon run``
  refuses instead.
* **Stopping stays stopped.** SIGTERM exits 0, which the unit treats as a
  deliberate stop. SIGHUP reloads ``control.json`` and re-execs if the
  checkout moved (an applied update must not leave the old code running).
* **Respect the user** (M7): a graph whose supervisor the user stopped
  (``services.supervisors.<alias>.stopped_by_user``) or whose supervisor a
  legacy launchd/cron keep-alive owns is skipped, and telemetry is skipped
  when ``bin/telemetry-install``'s keep-alive exists.
* **Signalling** (m6): a pid is signalled only when the lock is really held
  (non-blocking flock fails) AND its command line (``/proc`` on Linux, else
  ``ps``) shows it running ``daemon run``, so a reused pid is never hit.
  launchctl/systemctl are preferred.

``NEPTUNE_MEMORY_NO_LAUNCHD=1`` / ``NEPTUNE_MEMORY_NO_SYSTEMD=1`` make every
unit operation render-and-write only.

@module neptune_memory.control.daemon
"""

from __future__ import annotations

import errno
import fcntl
import importlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import fsutil, output, paths, registry
from .checkout import git_argv, git_env

EX_OK, EX_FAIL, EX_USAGE = 0, 1, 2

LABEL = "com.amazon.neptune-memory.control"
SYSTEMD_UNIT = "neptune-memory-control.service"
MANAGED_ENV = "NM_DAEMON_MANAGED"

TICK_S = 30
LOCK_RETRY_S = 30
THROTTLE_S = 30
SNAPSHOT_STALE_S = 300
SNAPSHOT_SCHEMA = 1
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_TAIL_MAX_BYTES = 1024 * 1024

#: Job name → interval (seconds). The snapshot is written every tick.
JOBS = (("supervisors", 60), ("autobind", 600), ("telemetry", 300), ("update-check", 6 * 3600))

#: Values written into a unit file must be single-line and quote-free.
_UNIT_VALUE_RE = re.compile(r"[^\n\r\"\\]*")


# --------------------------------------------------------------------- paths


def plist_path() -> Path:
    return paths.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def launchd_log_path() -> Path:
    return paths.home() / "Library" / "Logs" / "neptune-memory" / "control.log"


def systemd_unit_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return (Path(base) if base else paths.home() / ".config") / "systemd" / "user" / SYSTEMD_UNIT


def lock_path() -> Path:
    return paths.state_dir() / "daemon.lock"


def pid_path() -> Path:
    return paths.state_dir() / "daemon.pid"


def snapshot_path() -> Path:
    """The status snapshot ``status`` and ``doctor`` read."""
    return paths.state_dir() / "status.json"


def log_path() -> Path:
    return paths.log_dir() / "daemon.log"


def _platform() -> str:
    return "darwin" if sys.platform == "darwin" else "linux"


def unit_path() -> Path:
    return plist_path() if _platform() == "darwin" else systemd_unit_path()


def _no_launchd() -> bool:
    return paths.opted_out("NEPTUNE_MEMORY_NO_LAUNCHD")


def _no_systemd() -> bool:
    return paths.opted_out("NEPTUNE_MEMORY_NO_SYSTEMD")


def _units_live() -> bool:
    """May we call launchctl/systemctl on this platform at all?"""
    return not (_no_launchd() if _platform() == "darwin" else _no_systemd())


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _target() -> str:
    return f"{_domain()}/{LABEL}"


def _run(argv: list, timeout: float = 30) -> subprocess.CompletedProcess:
    """The launchctl/systemctl seam (tests make it fail loudly if called)."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "timed out")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


# --------------------------------------------------------------- rendering


def _launcher() -> str:
    path = paths.launcher(paths.checkout_root())
    if path is None:
        raise RuntimeError("no checkout launcher (bin/neptune-memory) — the daemon needs a checkout")
    return str(path)


_CELLAR_RE = re.compile(r"(?P<prefix>/.+)/Cellar/(?P<formula>[^/]+)/[^/]+(?P<rest>(?:/.*)?)")


def _stable_dir(d: str) -> str:
    """*d*, or the stable path that outlives upgrades, or ``""`` to drop it.

    A unit is written once and runs for months, so a PATH dir that names a
    version goes stale on the next upgrade: Homebrew's
    ``<prefix>/Cellar/<formula>/<version>/...`` is replaced by its versionless
    ``<prefix>/opt/<formula>/...`` link (dropped when there is none).
    """
    m = _CELLAR_RE.fullmatch(d)
    if m:
        opt = f"{m['prefix']}/opt/{m['formula']}{m['rest']}"
        return opt if os.path.isdir(opt) else ""
    return d


def _norm_dir(raw: str) -> str:
    """``raw`` normalised: ``os.path.normpath`` with the leading slashes
    folded to one (POSIX normpath keeps a leading ``//``)."""
    d = os.path.normpath(raw)
    if d.startswith("/"):
        d = "/" + d.lstrip("/")
    return d


def sane_path(environ=None) -> str:
    """The unit's PATH: the install-time PATH's real absolute dirs first, so
    auto-bind finds kiro-cli / claude wherever they live (nvm, npm prefixes,
    ~/.local/bin), then the usual locations. Temp and sandbox dirs are dropped,
    so are dirs another user could write into (:func:`path_dir_is_safe`),
    and versioned dirs are made stable (:func:`_stable_dir`): a launchd job
    otherwise sees only /usr/bin:/bin."""
    env = os.environ if environ is None else environ
    h = str(paths.home())
    defaults = [f"{h}/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                "/usr/sbin", "/sbin"]
    # Normalised like each candidate below, so a TMPDIR spelled with "//",
    # "/./" or ".." still matches the dirs under it.
    skip = [_norm_dir(s).rstrip("/") + "/" for s in (env.get("TMPDIR", ""), "/tmp", "/private/tmp",
                                                     "/var/folders", "/private/var/folders",
                                                     f"{h}/.kiro/crew") if s]
    out: list = []
    for raw in env.get("PATH", "").split(os.pathsep) + defaults:
        if not raw:
            continue  # empty component ("::", leading/trailing ":") is not "/"
        # Normalise first, so every spelling of the root ("/", "//", "/.",
        # "/..", "/usr/bin/../..") is dropped and ".." cannot carry a skipped
        # dir past the prefix test below.
        # POSIX normpath keeps a leading "//", so fold leading slashes to one.
        d = _norm_dir(raw)
        if d == "/":
            continue  # would search the filesystem root
        if d not in defaults:
            d = _stable_dir(d)
        if not d.startswith("/") or d in out or ":" in d or not _UNIT_VALUE_RE.fullmatch(d):
            continue
        if d in defaults and not default_dir_is_safe(d):
            continue
        if d not in defaults and (any((d + "/").startswith(s) for s in skip) or not os.path.isdir(d)
                                  or not path_dir_is_safe(d)):
            continue
        out.append(d)
    return ":".join(out)


def path_dir_is_safe(d: str) -> bool:
    """Whether a unit PATH dir is safe to search on every tick.

    The daemon runs ``kiro-cli`` / ``claude`` by bare name every 600 s, so a
    dir another user can write into (not owned by us or root, or group/world
    writable) would let them plant the binary it runs. ``os.stat`` follows a
    symlinked dir: what matters is the dir the lookup lands in.
    """
    try:
        st = os.stat(d)
    except FileNotFoundError:
        # The caller's isdir just saw it: it vanished in between, so there is
        # nothing in it to run (and nothing to judge) — leave it to isdir.
        return True
    except OSError:
        return False
    return st.st_uid in (os.getuid(), 0) and not st.st_mode & 0o022


def default_dir_is_safe(d: str) -> bool:
    """The well-known PATH dirs (``/opt/homebrew/bin``, ``/usr/local/bin``):
    owned by us or root and not world-writable; group-writable only for the
    administrators' group (Homebrew's prefix is ``user:admin 0775``, and admin
    members can sudo anyway)."""
    try:
        st = os.stat(d)
    except FileNotFoundError:
        return True  # absent: nothing in it to run
    except OSError:
        return False  # exists but cannot be judged (EACCES, ELOOP, ...): not searched
    if st.st_uid not in (os.getuid(), 0) or st.st_mode & 0o002:
        return False
    if not st.st_mode & 0o020 or st.st_gid == 0:
        return True
    try:
        import grp

        return grp.getgrgid(st.st_gid).gr_name == "admin"
    except (ImportError, KeyError):
        return False


#: Opt-outs the CLI reads from its environment at decision time. A launchd or
#: systemd job does not inherit the login shell, so without these in the unit
#: the daemon would update or auto-bind after the user switched both off
#:.
UNIT_OPTOUT_ENV = ("NEPTUNE_MEMORY_NO_AUTO_UPDATE", "NEPTUNE_MEMORY_NO_AUTO_BIND")
#: Location overrides that decide which files the daemon, its jobs and the
#: supervisors it starts read and write: Claude's config dir
#: (auto-bind), the state dir (daemon lock, pid, snapshot, logs), KiroCrew's
#: home (store and installed-from-checkout gates). The supervisors' own
#: pass-through keys (``services._PASS_PATH_ENV``) are added to these.
UNIT_LOCATION_ENV = ("CLAUDE_CONFIG_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "KIROCREW_HOME")


def carried_env_keys() -> tuple:
    """Every key the unit captures from the environment that installs it."""
    svc = _import_services()
    passthrough = tuple(k for k in getattr(svc, "_PASS_PATH_ENV", ()) if k not in ("PATH",))
    seen: list = []
    for k in UNIT_OPTOUT_ENV + UNIT_LOCATION_ENV + passthrough:
        if k not in seen:
            seen.append(k)
    return tuple(seen)


#: Carried keys whose value is not a path (every other carried key must be absolute).
_NON_PATH_ENV = frozenset(UNIT_OPTOUT_ENV + ("LANG", "NEPTUNE_MEMORY_USER_LOGIN"))


def _carried_value(key: str, value: str) -> str:
    """*value* if a unit may hold it for *key*, else ``""`` (skipped).

    Unit values never carry a newline, quote or backslash (systemd quoting),
    and a location override must be an absolute path: a relative one would
    resolve against the job's cwd, not the shell's.
    """
    value = (value or "").strip()
    if not value or not _UNIT_VALUE_RE.fullmatch(value):
        return ""
    if key not in _NON_PATH_ENV and not value.startswith("/"):
        return ""
    return value


def unit_env(environ=None, *, strict: bool = False) -> dict:
    """The unit's environment: managed marker, a sane PATH, the control dir, and
    every carried key (:func:`carried_env_keys`) set in *environ* (the
    installing environment).

    The control dir goes through :func:`_carried_value` like every other
    location override. Unlike an optional override it is not
    silently dropped when invalid: a unit without it would run the daemon on
    the DEFAULT control dir, so with *strict* (the render/install path) an
    invalid value raises ValueError; otherwise (drift checks) it is skipped.
    """
    src = os.environ if environ is None else environ
    env = {MANAGED_ENV: "1", "PATH": sane_path(src)}
    raw = src.get(paths.CONTROL_DIR_ENV, "").strip()
    cdir = _carried_value(paths.CONTROL_DIR_ENV, raw)
    if cdir:
        env[paths.CONTROL_DIR_ENV] = cdir
    elif raw and strict:
        raise ValueError(f"{paths.CONTROL_DIR_ENV}={raw!r} must be an absolute path with no newline, "
                         "quote or backslash")
    for key in carried_env_keys():
        value = _carried_value(key, src.get(key, ""))
        if value:
            env[key] = value
    return env


def installed_unit_env() -> dict | None:
    """The environment recorded in the installed unit, or None when there is
    no readable unit."""
    path = unit_path()
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if _platform() == "darwin":
        import plistlib

        try:
            doc = plistlib.loads(raw)
        except Exception:  # noqa: BLE001 — a hand-edited or truncated plist
            return None
        env = doc.get("EnvironmentVariables") if isinstance(doc, dict) else None
        return {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}
    out: dict = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        m = re.fullmatch(r'Environment="([^="]+)=([^"]*)"', line.strip())
        if m:
            # Undo render_systemd's %% escaping so drift compares real values.
            out[m.group(1)] = m.group(2).replace("%%", "%")
    return out


def unit_env_drift(environ=None) -> list:
    """Carried keys whose value in *environ* differs from the installed unit's:
    ``[(key, here, in_unit)]`` (``""`` = unset). Empty when no unit is
    installed — there is nothing to drift from."""
    recorded = installed_unit_env()
    if recorded is None:
        return []
    want = unit_env(environ)
    # LANG is carried but not compared: a shell and the KiroCrew gateway often
    # differ only in locale, which changes nothing the daemon decides (N-5).
    keys = [k for k in carried_env_keys() if k != "LANG"] + [paths.CONTROL_DIR_ENV]
    return [(k, want.get(k, ""), recorded.get(k, "")) for k in keys if want.get(k, "") != recorded.get(k, "")]


def _check_unit_value(v: str) -> str:
    if not _UNIT_VALUE_RE.fullmatch(v):
        raise ValueError(f"refusing to write a unit value with a newline, quote or backslash: {v!r}")
    return v


def _systemd_value(v: str, *, exec_line: bool = False) -> str:
    """Escape a checked value for a systemd unit: ``%`` is a
    specifier in every setting, so a literal one is written ``%%``; ``$`` is
    expanded only in ``Exec*=`` command lines, so it is doubled only there."""
    v = _check_unit_value(v).replace("%", "%%")
    return v.replace("$", "$$") if exec_line else v


def render_plist(launcher: str | None = None) -> str:
    import plistlib

    launcher = launcher or _launcher()
    log = str(launchd_log_path())
    doc = {
        "Label": LABEL,
        "ProgramArguments": [launcher, "daemon", "run", "--managed"],
        "RunAtLoad": True,
        # Restart after a crash, never after a deliberate (exit 0) stop.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": THROTTLE_S,
        "ProcessType": "Background",
        "EnvironmentVariables": unit_env(strict=True),
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    return plistlib.dumps(doc, sort_keys=True).decode("utf-8")


def render_systemd(launcher: str | None = None) -> str:
    # No After=default.target in [Unit]: WantedBy=default.target already
    # orders default.target after this unit, so After= on it would be an
    # ordering cycle that systemd breaks by dropping a job (the daemon may then
    # not start at login).
    launcher = _systemd_value(launcher or _launcher(), exec_line=True)
    env_lines = "".join(f'Environment="{k}={_systemd_value(v)}"\n' for k, v in unit_env(strict=True).items())
    return f"""[Unit]
Description=NeptuneMemory control-center daemon (supervisors, telemetry, update checks)

[Service]
Type=simple
ExecStart="{launcher}" daemon run --managed
{env_lines}Restart=on-failure
RestartSec={THROTTLE_S}

[Install]
WantedBy=default.target
"""


# ------------------------------------------------------------ unit control


def _write_unit(path: Path, text: str) -> bool:
    """Write *path* (0600) when it differs. @returns True if changed."""
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fsutil.atomic_write_text(path, text, own=False, mode=0o600)
    os.chmod(path, 0o600)
    return True


def _launchd_loaded() -> bool:
    return _run(["launchctl", "print", _target()]).returncode == 0


def install(args=None) -> int:
    """Write the unit and (unless render-only) load it. Exit code."""
    as_json = bool(getattr(args, "json", False))
    try:
        if _platform() == "darwin":
            path, text = plist_path(), render_plist()
            launchd_log_path().parent.mkdir(parents=True, exist_ok=True)
        else:
            path, text = systemd_unit_path(), render_systemd()
    except (RuntimeError, ValueError, OSError) as exc:
        output.error(f"cannot render the daemon unit: {exc}")
        return EX_FAIL
    try:
        changed = _write_unit(path, text)
    except OSError as exc:  # an unwritable config dir is a failed step, not a traceback
        output.error(f"cannot write the daemon unit {path}: {exc}")
        return EX_FAIL
    loaded, note = False, ""
    if not _units_live():
        note = "render-only (NEPTUNE_MEMORY_NO_LAUNCHD/NO_SYSTEMD) — not loaded"
    elif _platform() == "darwin":
        # Swap like bin/setup: a loaded job keeps its old definition until booted out.
        if _launchd_loaded():
            if changed:
                _run(["launchctl", "bootout", _target()])
            else:
                loaded = True
        if not loaded:
            r = _run(["launchctl", "bootstrap", _domain(), str(path)])
            loaded = r.returncode == 0
            if not loaded:
                note = f"launchctl bootstrap failed: {r.stderr.strip()[:200]}"
    else:
        for cmd in (["systemctl", "--user", "daemon-reload"],
                    ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT]):
            r = _run(cmd)
            if r.returncode != 0:
                note = f"{' '.join(cmd[2:])} failed: {r.stderr.strip()[:200]}"
                break
        else:
            loaded = True
            if changed:
                _run(["systemctl", "--user", "restart", SYSTEMD_UNIT])
    ok = loaded or not _units_live()
    if as_json:
        output.emit_json({"daemon": {"unit": str(path), "changed": changed, "loaded": loaded, "note": note}})
    else:
        print(f"{getattr(args, 'indent', '')}daemon unit {'written' if changed else 'unchanged'}: {path}"
              + ("; loaded" if loaded else "") + (f" — {note}" if note else ""))
    return EX_OK if ok else EX_FAIL


def uninstall(args=None) -> int:
    """Unload (unless render-only) and remove the unit. Exit code."""
    as_json = bool(getattr(args, "json", False))
    path = unit_path()
    note = ""
    if _units_live():
        if _platform() == "darwin":
            if _launchd_loaded():
                r = _run(["launchctl", "bootout", _target()])
                if r.returncode != 0:
                    note = f"launchctl bootout failed: {r.stderr.strip()[:200]}"
        else:
            # No unit file: nothing was installed, and older systemd (219)
            # answers `disable` for a missing unit with "No such file or
            # directory", which would fail an uninstall that has nothing to do.
            if path.is_file() or path.is_symlink():
                r = _run(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT])
                if r.returncode != 0:
                    note = f"systemctl disable failed: {r.stderr.strip()[:200]}"
    removed = False
    # A unit systemd could not stop/disable is left in place, so the unit
    # never runs with no backing file and a re-run can finish the job
    #. The same holds for launchd: bootout runs only when the
    # job is loaded, so a failed one leaves a loaded job, and its plist stays
    # too.
    keep = bool(note)
    try:
        if not keep and (path.is_file() or path.is_symlink()):
            path.unlink()
            removed = True
        if not keep and _platform() != "darwin" and _units_live():
            _run(["systemctl", "--user", "daemon-reload"])
    except OSError as exc:
        note = f"cannot remove {path}: {exc.strerror or exc}"
    if as_json:
        output.emit_json({"daemon": {"unit": str(path), "removed": removed, "note": note}})
    else:
        verdict = "kept" if keep else ("removed" if removed else "was not installed")
        print(f"daemon unit {verdict}: {path}"
              + (f" — {note}" if note else ""))
    return EX_FAIL if note else EX_OK


# ----------------------------------------------------------- lock + pid probe


def _open_lock() -> int:
    fsutil.ensure_private_dir(paths.state_dir())
    fd = os.open(str(lock_path()), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    return fd


class LockError(OSError):
    """``flock`` failed for a reason other than contention (ENOLCK on NFS,
    ...): the lock can never be taken, so waiting for it would spin."""


#: EINTR retries before an interrupted flock is reported as a LockError.
_EINTR_RETRIES = 5


def _try_lock(fd: int) -> bool:
    """Take the lock without blocking: True when acquired, False on contention
    (EWOULDBLOCK/EAGAIN/EACCES). EINTR is retried; any other OSError raises
    :class:`LockError` (``update.checkout_lock`` likewise turns it
    into a clean refusal)."""
    for _attempt in range(_EINTR_RETRIES + 1):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (BlockingIOError, PermissionError):
            return False
        except InterruptedError:
            continue
        except OSError as exc:
            raise LockError(exc.errno, f"cannot lock the daemon lock {lock_path()}: "
                                       f"{exc.strerror or exc}") from exc
    raise LockError(errno.EINTR, f"cannot lock the daemon lock {lock_path()}: interrupted "
                                 f"{_EINTR_RETRIES + 1} times")


def lock_error() -> str:
    """Why the lock state cannot be read, or "" when it can (see :func:`lock_held`)."""
    try:
        _lock_probe()
    except LockError as exc:
        return exc.strerror or str(exc)
    return ""


def _lock_probe() -> bool:
    if not os.path.lexists(lock_path()):
        return False
    try:
        fd = _open_lock()
    except FileNotFoundError:
        return False  # removed since the check: nobody holds it
    except OSError as exc:
        # A lock we cannot open (a symlink planted there, EACCES) says nothing
        # about whether a daemon holds it: unknown, not "not held".
        raise LockError(exc.errno, f"cannot open the daemon lock {lock_path()}: "
                                   f"{exc.strerror or exc}") from exc
    try:
        if _try_lock(fd):
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        return True
    finally:
        os.close(fd)


def lock_held() -> bool | None:
    """Is a daemon holding the lock right now? (probe; never keeps the lock).
    True, False, or None when the lock state is unknown because ``flock``
    itself fails (ENOLCK, ...) - as ``update._lock_held`` reports it."""
    try:
        return _lock_probe()
    except LockError:
        return None


def read_pidfile() -> dict:
    data, _err = fsutil.read_json(pid_path(), own=True)
    return data if isinstance(data, dict) else {}


#: The Linux procfs root (tests point it at a fake layout).
_PROC = "/proc"


def _ps_args(pid: int) -> str:
    """*pid*'s command line, or "" when unknown: ``/proc/<pid>/cmdline`` on
    Linux, ``ps`` elsewhere. Slim Linux images have no
    ``ps``; reading only ``ps`` made :func:`live_holder` return 0 for a running
    daemon there, so ``status`` and ``signal_reload`` never found it.

    Another user's process is "" too, so a stale pidfile never makes
    :func:`live_holder` name it, and nothing signals it."""
    if Path(_PROC).is_dir():
        try:
            if os.stat(Path(_PROC) / str(int(pid))).st_uid != os.getuid():
                return ""
            raw = (Path(_PROC) / str(int(pid)) / "cmdline").read_bytes()
        except (OSError, ValueError):
            return ""
        return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    r = _run(["ps", "-ww", "-o", "uid=,args=", "-p", str(int(pid))], timeout=10)
    if r.returncode != 0:
        return ""
    uid, _, args = r.stdout.strip().partition(" ")
    return args.strip() if uid.isdigit() and int(uid) == os.getuid() else ""


def live_holder() -> int:
    """The verified pid of the running daemon, or 0 (m6: lock held AND argv
    matches). 0 too when the lock state is unknown: nothing is verified."""
    if lock_held() is not True:
        return 0
    pid = read_pidfile().get("pid")
    if not isinstance(pid, int) or pid <= 1:
        return 0
    return pid if "daemon run" in _ps_args(pid) else 0


def signal_reload() -> bool:
    """SIGHUP the running daemon (reload, and re-exec if the checkout moved)."""
    pid = live_holder()
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGHUP)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------- logging


def _log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} [{os.getpid()}] {msg}\n"
    try:
        sys.stderr.write(line)
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    try:
        fsutil.ensure_private_dir(paths.log_dir())
        p = log_path()
        if p.is_file() and not p.is_symlink() and p.stat().st_size > LOG_MAX_BYTES:
            os.replace(p, p.with_suffix(".log.1"))
        # Never a planted FIFO (it would hang the daemon) or link.
        with fsutil.open_private_append(p) as fh:
            fh.write(line.encode("utf-8", "replace"))
    except OSError:
        pass


def _tail(path: Path, n: int) -> list:
    """Last *n* lines, reading at most LOG_TAIL_MAX_BYTES from the end.

    Opened like :func:`_log` writes it: never through a symlink planted at the
    log path, and never blocking on a FIFO (fsutil.open_regular_readonly)."""
    try:
        with fsutil.open_regular_readonly(path) as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - LOG_TAIL_MAX_BYTES))
            data = fh.read()
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()[-n:]


# --------------------------------------------------------------------- jobs


def _import_services():
    """The services module (owned elsewhere), or None if it is not built yet."""
    try:
        return importlib.import_module("neptune_memory.control.services")
    except Exception:  # noqa: BLE001 — degrade, never crash the daemon
        return None


def _import_update():
    try:
        return importlib.import_module("neptune_memory.control.update")
    except Exception:  # noqa: BLE001
        return None


def _legacy(services, kind: str) -> list:
    try:
        lk = services.legacy_keepalives() if services is not None else {}
    except Exception:  # noqa: BLE001
        return []
    items = lk.get(kind) if isinstance(lk, dict) else None
    return list(items or [])


def _legacy_text(item) -> str:
    if isinstance(item, dict):
        return json.dumps(item)
    s = str(item)
    try:
        p = Path(s)
        if p.is_file() and p.stat().st_size < 1024 * 1024:
            return s + "\n" + p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return s


def legacy_owned_aliases(data: dict, legacy: list, graph_ids=()) -> set:
    """Graphs whose supervisor a legacy keep-alive runs.

    A keep-alive that names a registered graph id owns that graph. One that
    names none (an older plist, an unreadable crontab line) is assumed to own
    every graph: racing an unknown keep-alive is worse than skipping a tick.
    """
    if not legacy:
        return set()
    graphs = {a: str(e.get("graph_id", "")) for a, e in data.get("graphs", {}).items() if isinstance(e, dict)}
    owned: set = set()
    for gid in graph_ids or ():
        owned |= {a for a, g in graphs.items() if g and g == gid}
    for item in legacy:
        text = _legacy_text(item)
        hits = {a for a, gid in graphs.items() if gid and gid in text}
        owned |= hits if hits else set(graphs)
    return owned


def job_supervisors(data: dict, state: "_State | None" = None) -> str:
    services = _import_services()
    if services is None or not hasattr(services, "ensure_supervisor"):
        return "skipped: services module unavailable"
    owned = legacy_owned_aliases(data, _legacy(services, "supervisor"),
                                 _legacy(services, "supervisor_graph_ids"))
    sup_state = data.get("services", {}).get("supervisors") or {}
    started, skipped, failed = [], [], []
    for alias, entry in sorted(data.get("graphs", {}).items()):
        if state is not None and state.stop:
            skipped.append("the rest(daemon stopping)")
            break
        if not isinstance(entry, dict) or not entry.get("supervisor", True):
            continue
        if entry.get("graph_id") == "local":
            # The local test graph: worker-supervisor refuses a local endpoint
            # by design, so "ensured" would be untrue.
            skipped.append(f"{alias}(local test graph)")
            continue
        st = sup_state.get(alias) if isinstance(sup_state, dict) else None
        if isinstance(st, dict) and st.get("stopped_by_user"):
            skipped.append(f"{alias}(stopped)")
            continue
        if alias in owned:
            skipped.append(f"{alias}(legacy)")
            continue
        try:
            r = services.ensure_supervisor(alias)
            # services.ensure_supervisor never raises; it reports {ok, detail}.
            if isinstance(r, dict) and r.get("ok") is False:
                failed.append(f"{alias}: {str(r.get('detail') or 'not ok')[:80]}")
            else:
                started.append(alias)
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{alias}: {type(exc).__name__}")
            _log(f"supervisor {alias}: {exc}")
    parts = []
    if started:
        parts.append("ensured " + ",".join(started))
    if skipped:
        parts.append("skipped " + ",".join(skipped))
    if failed:
        parts.append("failed " + ",".join(failed))
    return "; ".join(parts) or "no supervisor graphs"


def job_autobind() -> str:
    """Bind harnesses installed since the last run (autobind; never raises)."""
    from . import autobind

    res = autobind.tick(force=True)  # the job table already paces it
    if res.get("skipped"):
        return f"skipped: {res['skipped']}"
    if res.get("error"):
        return f"error: {res['error']}"
    done = [f"{r.get('action')} {r.get('name')}" + ("" if r.get("ok") else " FAILED")
            for r in res.get("results", [])]
    return "; ".join(done) or "nothing to bind"


def job_telemetry(data: dict, state: "_State | None" = None) -> str:
    tel = data.get("settings", {}).get("telemetry") or {}
    if not (isinstance(tel, dict) and tel.get("upload") is True):
        return "skipped: upload off"
    if _legacy(_import_services(), "telemetry"):
        return "skipped: legacy telemetry keep-alive present"
    root = paths.checkout_root()
    py = paths.venv_python(root)
    script = root / "bin" / "telemetry-upload" if root else None
    if py is None or script is None or not script.is_file():
        return "skipped: no venv or bin/telemetry-upload"
    from . import envbuild

    results = []
    for alias, entry in sorted(data.get("graphs", {}).items()):
        if state is not None and state.stop:
            # One upload may still be running when SIGTERM lands (it is not
            # interrupted; the uploader saves its cursors atomically, so even
            # the service manager's kill loses nothing): start no more.
            results.append("rest:stopping")
            break
        try:
            env = envbuild.build(registry.validate_entry(entry), purpose="mcp")
            r = subprocess.run([str(py), str(script)], env=env, capture_output=True, text=True,
                               timeout=300, check=False, cwd=str(root))
            results.append(f"{alias}:{'ok' if r.returncode == 0 else r.returncode}")
        except (registry.RegistryError, OSError, subprocess.SubprocessError) as exc:
            results.append(f"{alias}:{type(exc).__name__}")
    return "uploaded " + ",".join(results) if results else "no graphs"


class _State:
    def __init__(self):
        self.stop = False
        self.reload = False
        self.in_sleep = False
        self.reexec = False
        self.head = ""


class _Wake(BaseException):
    """Raised by a signal handler to cut a sleep short."""


def job_update_check(data: dict, state: _State) -> str:
    upd = _import_update()
    if upd is None:
        return "skipped: update module unavailable"
    pol = upd.effective_policy(data)
    if pol == "off":
        return "skipped: policy off"
    root = paths.checkout_root()
    if root is None:
        return "skipped: no checkout"
    settings = (data.get("settings", {}).get("update") or {})
    consented = pol == "apply" and isinstance(settings, dict) and bool(settings.get("consent_at"))
    recover = getattr(upd, "recover", None)
    if consented and recover is not None:
        # An apply killed mid-way (e.g. at logout) is verified or rolled back
        # before anything else; with policy check the user is told instead
        # (check reports "interrupted"; doctor warns).
        try:
            rec = recover(root)
        except Exception as exc:  # noqa: BLE001 — busy / unreadable: try again next tick
            rec = None
            _log(f"update recovery deferred: {type(exc).__name__}: {exc}")
        if rec is not None:
            _log(f"update recovery: {rec.get('result')} — {rec.get('detail')}")
            for line in rec.get("steps", []) or []:
                _log(f"  {line}")
            if rec.get("result") in ("completed", "rolled-back"):
                state.reexec = True  # run the code that is now on disk
            return f"recover: {rec.get('result')}"
    res = upd.check(root)
    result = res.get("result", "?")
    if consented and res.get("applicable"):
        ap = upd.apply(root, {"interactive": False})
        _log(f"update apply: {ap.get('result')} — {ap.get('detail')}")
        for line in ap.get("commits", []) or []:
            _log(f"  {line}")
        if ap.get("result") == "applied":
            state.reexec = True
        return f"apply: {ap.get('result')}"
    return f"check: {result}"


def _git_head(root) -> str:
    if root is None:
        return ""
    try:
        # Hardened like every control-center git call into a checkout.
        r = subprocess.run(git_argv(root, "rev-parse", "HEAD"), capture_output=True, text=True,
                           timeout=10, check=False, env=git_env())
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


# ---------------------------------------------------------------------- run


def _write_snapshot(started_at: str, jobs: dict) -> None:
    tick = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # ``ticked_at`` mirrors ``last_tick`` for status.py, which reads that name.
    doc = {"schema": SNAPSHOT_SCHEMA, "pid": os.getpid(), "started_at": started_at,
           "last_tick": tick, "ticked_at": tick, "last_tick_epoch": time.time(), "jobs": jobs}
    try:
        fsutil.atomic_write_json(snapshot_path(), doc, own=True)
    except OSError as exc:
        _log(f"snapshot write failed: {exc}")


def _load_registry() -> dict:
    try:
        return registry.load()
    except registry.RegistryError as exc:
        _log(f"control.json unreadable: {exc}")
        return {"graphs": {}, "services": {}, "settings": {}}


def _run_due(data: dict, state: _State, jobs: dict, now: float, force_all: bool = False) -> None:
    for name, interval in JOBS:
        if state.stop:
            # SIGTERM arrived mid-batch (the handlers only cut a sleep short):
            # run no further job, so a stop is not held up by the rest of the
            # batch.
            return
        rec = jobs.setdefault(name, {"last_run": None, "last_result": None})
        last = rec.get("last_run_epoch")
        if not force_all and last is not None and now - last < interval:
            continue
        try:
            if name == "supervisors":
                result = job_supervisors(data, state)
            elif name == "autobind":
                result = job_autobind()
            elif name == "telemetry":
                result = job_telemetry(data, state)
            else:
                result = job_update_check(data, state)
        except Exception as exc:  # noqa: BLE001 — one job never kills the daemon
            result = f"error: {type(exc).__name__}: {exc}"
            _log(f"job {name}: {result}")
        rec.update(last_run=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), last_run_epoch=now,
                   last_result=str(result)[:300])


def _reexec(managed: bool) -> None:
    """Replace this process with the (updated) launcher's ``daemon run``.

    The re-exec keeps the CURRENT mode: a foreground run must stay foreground
    (Ctrl-C exits cleanly, a held lock refuses) rather than come back as a
    managed one.
    """
    launcher = _launcher()
    argv = [launcher, "daemon", "run"] + (["--managed"] if managed else [])
    _log(f"re-exec {' '.join(argv)}")
    env = dict(os.environ)
    if managed:
        env[MANAGED_ENV] = "1"
    else:
        env.pop(MANAGED_ENV, None)
    os.execve(launcher, argv, env)


def _signal_handlers(state: "_State"):
    """(on_term, on_hup) for *state*.

    A handler raises :class:`_Wake` only while a sleep is armed, and disarms it
    first (``in_sleep = False``), so at most one wake is raised per sleep and
    only inside :func:`_run_locked`'s guarded ``_sleep`` body. A second signal
    landing in the ``except`` clause, or after the sleep returned, only sets
    its flag: it can no longer escape as an uncaught BaseException and exit 1,
    which ``KeepAlive {SuccessfulExit: false}`` would answer with a relaunch
    after a deliberate stop.
    """

    def _on_term(_sig, _frm):
        state.stop = True
        if state.in_sleep:
            state.in_sleep = False
            raise _Wake()

    def _on_hup(_sig, _frm):
        state.reload = True
        if state.in_sleep:
            state.in_sleep = False
            raise _Wake()

    return _on_term, _on_hup


def run(*, once: bool = False, managed: bool = False) -> int:
    """The daemon loop. Exit 0 on SIGTERM / --once, 1 if a foreground run finds the lock held."""
    managed = managed or os.environ.get(MANAGED_ENV, "") == "1"
    state = _State()
    _on_term, _on_hup = _signal_handlers(state)

    prior = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGHUP, _on_hup)
    if not managed:
        signal.signal(signal.SIGINT, _on_term)
    try:
        return _run_locked(state, once=once, managed=managed)
    finally:
        # An in-process caller (tests, --once) gets its own handlers back.
        for sig, handler in prior.items():
            signal.signal(sig, handler)


def _run_locked(state: "_State", *, once: bool, managed: bool) -> int:

    def _sleep(secs: float) -> None:
        # Armed only inside the try; a handler disarms before raising, so the
        # one possible _Wake lands here (see _signal_handlers).
        try:
            state.in_sleep = True
            if not (state.stop or state.reload):
                time.sleep(secs)
            state.in_sleep = False
        except _Wake:
            pass

    try:
        fd = _open_lock()
    except OSError as exc:
        output.error(f"cannot open the daemon lock: {exc}")
        return EX_FAIL
    try:
        while True:
            try:
                if _try_lock(fd):
                    break
            except LockError as exc:
                # Not contention: the lock can never be taken, so waiting
                # would spin forever. Exit non-zero with the reason (r20).
                _log(f"daemon lock unavailable: {exc.strerror or exc}")
                output.error(exc.strerror or str(exc), "neptune-memory daemon logs")
                return EX_FAIL
            if not managed:
                holder = read_pidfile().get("pid", "?")
                output.error(f"another daemon is running (pid {holder})", "neptune-memory daemon status")
                return EX_FAIL
            _log("another daemon holds the lock — waiting")
            # A SIGHUP while waiting means nothing yet (the registry is read
            # once the lock is ours); left set, it would make _sleep return
            # at once and this loop spin.
            state.reload = False
            _sleep(LOCK_RETRY_S)
            if state.stop:
                return EX_OK
        started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        fsutil.atomic_write_json(pid_path(), {"pid": os.getpid(), "argv": sys.argv[:8],
                                              "started_at": started_at, "managed": managed}, own=True)
        root = paths.checkout_root()
        state.head = _git_head(root)
        _log(f"daemon started (managed={managed}, once={once})")
        jobs: dict = {}
        data = _load_registry()
        while not state.stop:
            if state.reload:
                state.reload = False
                data = _load_registry()
                head = _git_head(root)
                if head and state.head and head != state.head:
                    state.reexec = True
                _log("reloaded control.json")
            if not state.reexec:
                _run_due(data, state, jobs, time.time(), force_all=once)
                _write_snapshot(started_at, jobs)
            if state.reexec and not once and not state.stop:
                # A SIGTERM that landed while the update job applied an update
                # wins: stopping stays stopped (the new code runs on the next
                # start).
                _cleanup_pid()
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
                fd = -1
                try:
                    _reexec(managed)
                except (OSError, RuntimeError) as exc:
                    # The lock is already released: exit with a clear line and
                    # a failure status, so launchd/systemd start the daemon
                    # again, instead of a traceback.
                    _log(f"re-exec failed: {exc} — exiting"
                         + (" so the service manager restarts the daemon" if managed else ""))
                    return EX_FAIL
            if once:
                break
            _sleep(TICK_S)
        _log("daemon stopping")
        return EX_OK
    finally:
        if fd >= 0:
            _cleanup_pid()
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _cleanup_pid() -> None:
    try:
        if read_pidfile().get("pid") == os.getpid():
            pid_path().unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ status


def read_snapshot() -> dict:
    data, _err = fsutil.read_json(snapshot_path(), own=True)
    return data if isinstance(data, dict) else {}


def snapshot_age() -> float | None:
    snap = read_snapshot()
    epoch = snap.get("last_tick_epoch")
    if isinstance(epoch, (int, float)):
        return max(0.0, time.time() - float(epoch))
    try:
        return max(0.0, time.time() - snapshot_path().stat().st_mtime)
    except OSError:
        return None


def status() -> dict:
    installed = unit_path().is_file()
    loaded = None
    if installed and _units_live():
        if _platform() == "darwin":
            loaded = _launchd_loaded()
        else:
            loaded = _run(["systemctl", "--user", "is-active", "--quiet", SYSTEMD_UNIT]).returncode == 0
    holder = live_holder()
    lock_err = "" if holder else lock_error()
    snap = read_snapshot()
    # running: True/False, or None when the lock state is unknown (``flock``
    # itself fails, e.g. ENOLCK) - the same unknown ``loaded`` uses (r20).
    return {"unit": str(unit_path()), "installed": installed, "loaded": loaded,
            "running": None if lock_err else bool(holder), "pid": holder or None,
            "lock_error": lock_err, "snapshot_age_s": snapshot_age(),
            "jobs": snap.get("jobs", {}) if isinstance(snap.get("jobs"), dict) else {}}


def _drift_row(sec: str) -> dict | None:
    drift = unit_env_drift()
    if not drift:
        return None
    detail = "; ".join(f"{k}: here {h or '(unset)'}, unit {u or '(unset)'}" for k, h, u in drift[:6])
    return output.check("daemon environment", output.WARN,
                        "the installed unit was written from a different environment — the daemon "
                        f"does not see what this shell sets ({detail})",
                        "neptune-memory daemon install (rewrites the unit from this shell)", section=sec)


def doctor_rows() -> list:
    """Section ``services`` rows for the daemon."""
    sec = "services"
    st = status()
    if st["running"] is None:
        return [output.check("daemon", output.WARN, f"state unknown: {st['lock_error']}",
                             "neptune-memory daemon logs", section=sec)]
    if not st["installed"] and not st["running"]:
        return [output.check("daemon", output.SKIP, "not installed (optional)",
                             "neptune-memory daemon install", section=sec)]
    drift = _drift_row(sec) if st["installed"] else None
    if not st["running"]:
        rows = [output.check("daemon", output.WARN, f"installed ({st['unit']}) but not running",
                             "neptune-memory daemon start", section=sec)]
        return rows + ([drift] if drift else [])
    rows = [output.check("daemon", output.OK, f"running (pid {st['pid']})"
                         + ("" if st["installed"] else ", foreground — no unit installed"), section=sec)]
    age = st["snapshot_age_s"]
    if age is None or age > SNAPSHOT_STALE_S:
        rows.append(output.check("daemon snapshot", output.WARN,
                                 "no snapshot" if age is None else f"last tick {int(age)}s ago",
                                 "neptune-memory daemon logs", section=sec))
    else:
        rows.append(output.check("daemon snapshot", output.OK, f"last tick {int(age)}s ago", section=sec))
    if drift:
        rows.append(drift)
    return rows


# --------------------------------------------------------------------- CLI


def cmd_install(args) -> int:
    return install(args)


def cmd_uninstall(args) -> int:
    return uninstall(args)


def _start_stop_result(args, action: str, ok: bool, detail: str, remedy: str = "") -> int:
    """Report a start/stop outcome: one JSON document on stdout under
    ``--json`` (success and failure alike, as install/uninstall do), else the
    human line on stdout or the uniform error on stderr."""
    if not ok:
        output.error(detail, remedy)
    if getattr(args, "json", False):
        output.emit_json({"daemon": {"action": action, "ok": ok, "detail": detail, "remedy": remedy}})
    elif ok:
        print(detail)
    return EX_OK if ok else EX_FAIL


def cmd_start(args) -> int:
    if not unit_path().is_file():
        return _start_stop_result(args, "start", False, "the daemon unit is not installed",
                                  "neptune-memory daemon install")
    if not _units_live():
        return _start_stop_result(args, "start", False,
                                  "launchd/systemd control is disabled (NEPTUNE_MEMORY_NO_LAUNCHD/NO_SYSTEMD)",
                                  "run `neptune-memory daemon run` in the foreground")
    if _platform() == "darwin":
        r = (_run(["launchctl", "kickstart", _target()]) if _launchd_loaded()
             else _run(["launchctl", "bootstrap", _domain(), str(plist_path())]))
    else:
        r = _run(["systemctl", "--user", "start", SYSTEMD_UNIT])
    if r.returncode != 0:
        return _start_stop_result(args, "start", False, f"start failed: {r.stderr.strip()[:200]}")
    return _start_stop_result(args, "start", True, "daemon started")


# How long `daemon stop` waits for the managed job to release the lock before
# signalling a remaining (foreground) holder itself.
_STOP_SETTLE_S = 3.0


def cmd_stop(args) -> int:
    if unit_path().is_file() and _units_live():
        darwin = _platform() == "darwin"
        r = (_run(["launchctl", "kill", "TERM", _target()]) if darwin
             else _run(["systemctl", "--user", "stop", SYSTEMD_UNIT]))
        if r.returncode != 0 and not (darwin and not _launchd_loaded()):
            # The manager's stop failed: report it, never fall through to a
            # "daemon is not running" success. A launchd job that
            # is not loaded (launchctl kill exits 113) has nothing to stop, so
            # that case goes on to the no-manager path below.
            return _start_stop_result(args, "stop", False,
                                      f"stop failed: {(r.stderr or r.stdout).strip()[:200]}",
                                      "neptune-memory daemon logs")
        if r.returncode == 0:
            # The manager stopped ITS job, but the lock holder may be a
            # foreground `daemon run` started without a unit, which that
            # command never touches. Give the managed job a
            # moment to release the lock, then signal whoever still verifiably
            # holds it, as the no-manager path below does.
            deadline = time.monotonic() + _STOP_SETTLE_S
            pid = live_holder()
            while pid and time.monotonic() < deadline:
                time.sleep(0.2)
                pid = live_holder()
            if not pid:
                err = lock_error()
                return _start_stop_result(args, "stop", True, "daemon stopped" + (
                    f" (could not check for a foreground run: {err})" if err else ""))
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError as exc:
                return _start_stop_result(args, "stop", False,
                                          f"service stopped, but daemon pid {pid} still holds the lock "
                                          f"and cannot be signalled: {exc}")
            return _start_stop_result(args, "stop", True,
                                      f"daemon stopped; also sent SIGTERM to daemon pid {pid} "
                                      "(a foreground run still held the lock)")
    pid = live_holder()
    if not pid:
        err = lock_error()
        if err:
            return _start_stop_result(args, "stop", False, f"cannot tell whether the daemon is running: {err}",
                                      "neptune-memory daemon logs")
        return _start_stop_result(args, "stop", True, "daemon is not running")
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        return _start_stop_result(args, "stop", False, f"cannot signal pid {pid}: {exc}")
    return _start_stop_result(args, "stop", True, f"sent SIGTERM to daemon pid {pid}")


def cmd_status(args) -> int:
    st = status()
    if args.json:
        output.emit_json({"daemon": st})
        return EX_OK
    print(f"unit:     {'installed' if st['installed'] else 'not installed'} ({st['unit']})"
          + ("" if st["loaded"] is None else f", {'loaded' if st['loaded'] else 'not loaded'}"))
    if st["running"] is None:
        print(f"running:  unknown ({st['lock_error']})")
    else:
        print(f"running:  {'yes, pid ' + str(st['pid']) if st['running'] else 'no'}")
    age = st["snapshot_age_s"]
    print(f"snapshot: {'none' if age is None else f'{int(age)}s old'}")
    for name, rec in sorted(st["jobs"].items()):
        print(f"  {name:<13} {rec.get('last_run') or '-':<21} {rec.get('last_result') or ''}")
    return EX_OK


def cmd_run(args) -> int:
    return run(once=args.once, managed=args.managed)


def cmd_logs(args) -> int:
    n = max(1, min(int(args.n), 10000))
    candidates = [launchd_log_path(), log_path()] if _platform() == "darwin" else [log_path()]
    for p in candidates:
        if p.is_file():
            for line in _tail(p, n):
                print(line)
            return EX_OK
    if _platform() != "darwin" and _units_live():
        r = _run(["journalctl", "--user", "-u", SYSTEMD_UNIT, "-n", str(n), "--no-pager"])
        sys.stdout.write(r.stdout)
        return EX_OK if r.returncode == 0 else EX_FAIL
    print("no daemon log yet")
    return EX_OK


def register(sub, mcp_sub=None) -> None:
    p = sub.add_parser("daemon", help="the optional background daemon (supervisors, telemetry, update checks)")
    ds = p.add_subparsers(dest="daemon_cmd", metavar="<action>", parser_class=type(p))
    for name, fn, hlp in (("install", cmd_install, "install and load the per-user unit"),
                          ("uninstall", cmd_uninstall, "unload and remove the unit"),
                          ("start", cmd_start, "start the installed unit"),
                          ("stop", cmd_stop, "stop the daemon (stays stopped)")):
        sp = ds.add_parser(name, help=hlp)
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--yes", action="store_true", help=argparse_suppress())
        sp.set_defaults(func=fn)
    st = ds.add_parser("status", help="unit, lock holder, snapshot age, job results")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=cmd_status)
    r = ds.add_parser("run", help="run the daemon loop in the foreground")
    r.add_argument("--once", action="store_true", help="run every job once and exit")
    r.add_argument("--managed", action="store_true", help="started by launchd/systemd (wait for the lock)")
    r.set_defaults(func=cmd_run)
    lg = ds.add_parser("logs", help="tail the daemon log")
    lg.add_argument("-n", type=int, default=50)
    lg.set_defaults(func=cmd_logs)
    p.set_defaults(func=lambda a: (p.print_help(), EX_USAGE)[1])


def argparse_suppress():
    import argparse

    return argparse.SUPPRESS
