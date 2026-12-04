# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host services: the worker supervisor, the episode index, telemetry, dispatch.

Thin, explicit wrappers over what the package already ships — never a second
implementation of the services themselves:

* **supervisor** — ``bin/worker-supervisor --ensure-running`` per graph, with
  an EXPLICIT environment (``envbuild.build``) and none of the
  ``--max-workers`` / ``--worker-agent`` / ``--worker-options`` flags, which
  would shadow ``config.yaml``. Health is read the
  way ``nmcore.supervisor_status`` reads it: heartbeat first, the flock probe
  only as a last resort (the probe can steal the lock from a supervisor
  mid-startup).
* **index** — the episode-index daemon: socket liveness; start prefers the
  launchd/systemd unit ``bin/setup`` installed.
* **telemetry** — ``bin/telemetry-install`` / ``bin/telemetry-upload``.
* **dispatch** — the queue files ``bin/dispatch-status`` reads, with ``--json``.

Status functions never raise: a host fault is a row, not a traceback.

@module neptune_memory.control.services
"""

from __future__ import annotations

import base64
import calendar
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import envbuild, fsutil, output, paths, registry

EX_OK, EX_FAIL, EX_USAGE, EX_CONFIG = 0, 1, 2, 78

#: Same thresholds as ``nmcore``: a tick every second means 10s absorbs a
#: loaded host; a held lock with a heartbeat older than 120s is a wedged loop.
HEARTBEAT_FRESH_S = 10.0
HEARTBEAT_WEDGED_S = 120.0

SUPERVISOR_LABEL = "com.amazon.neptune-memory.worker-supervisor"
SUPERVISOR_CRON_MARKER = "# neptune-memory-supervisor"
TELEMETRY_CRON_MARKER = "# neptune-memory-telemetry-upload"
INDEX_LABEL = "com.amazon.neptune-memory.episode-index"
INDEX_UNIT = "neptune-memory-episode-index.service"

#: Telemetry bytes waiting longer than this are an upload lag worth a warning
#: (the uploader runs every 5 minutes).
TELEMETRY_LAG_WARN_S = 3600.0
#: Most of upload-cursors.json telemetry_lag reads (one small entry per file).
TELEMETRY_CURSOR_MAX_BYTES = 4 * 1024 * 1024

_OUTCOME_WINDOW_S = 24 * 3600
_LOG_TAIL_BYTES = 256 * 1024
#: supervisor.meta / the legacy lock JSON are a few hundred bytes.
_LOCK_META_MAX_BYTES = 64 * 1024
_TASK_FILE_RE = re.compile(r"[A-Za-z0-9_-]+")
_PID_RE = re.compile(r"[0-9]{1,10}")
_GEN_RE = re.compile(r"g[0-9]{1,12}")


# ------------------------------------------------------------------ partition


def partition(entry: dict) -> Path:
    """The dispatch partition directory of a graph entry.

    Identical to ``neptune_memory.dispatch._dispatch_root`` (which reads the
    same two values from the environment the supervisor is launched with,
    ``supervisor_env``): an endpoint names the partition ``<host>_<port>``,
    otherwise the graph id does — after the same path-separator guard. The
    endpoint is the effective one envbuild exports, so the ``local`` graph
    without one is ``localhost_8192``. Raises ``ValueError`` on an id the guard rejects.
    """
    graph_id = str(entry.get("graph_id") or "")
    if not graph_id:
        raise ValueError("a graph id is required for dispatch partitions")
    if "/" in graph_id or "\\" in graph_id or ".." in graph_id:
        raise ValueError(f"graph id contains invalid characters: {graph_id!r}")
    ep = str(entry.get("endpoint_url") or "")
    if not ep and graph_id == "local" and not entry.get("passthrough"):
        # The supervisor's env comes from envbuild.build, which points the
        # `local` test graph at the sidecar when the entry names no endpoint;
        # dispatch._dispatch_root then partitions by that endpoint, so must we
        #.
        ep = envbuild.LOCAL_GRAPH_ENDPOINT
    if ep:
        from urllib.parse import urlparse

        parsed = urlparse(ep)
        name = f"{parsed.hostname or 'localhost'}_{parsed.port or 8182}"
    else:
        name = graph_id
    return paths.dispatch_base() / name


def _entry_for(alias_or_entry) -> tuple[str, dict, str]:
    """``(alias, entry, error)`` for an alias, an entry dict, or "" (resolved)."""
    if isinstance(alias_or_entry, dict):
        entry = alias_or_entry
        return "", entry, "" if entry.get("graph_id") else "the entry has no graph id"
    alias = str(alias_or_entry or "")
    res = registry.resolve(flag_alias=alias, harness="") if alias else registry.resolve(harness="")
    if not res.ok:
        return res.alias or alias, {}, res.describe()
    return res.alias, res.entry, ""


# ---------------------------------------------------------- process identity


#: The Linux procfs root (tests point it at a fake layout). Linux reads
#: process identity here and never runs ``ps``: slim images such as the
#: python:3.12-slim one have no ``ps``, and reading only ``ps``
#: turned the recycled-pid and zombie checks below off there.
_PROC = "/proc"


def _ps(pid: int, field: str) -> str:
    try:
        r = subprocess.run(["ps", "-o", f"{field}=", "-p", str(int(pid))], capture_output=True,
                           text=True, timeout=5, check=False, env={**os.environ, "LC_ALL": "C"})
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _proc_stat(pid: int) -> list:
    """``/proc/<pid>/stat`` fields after ``(comm)``, or [] when unreadable:
    index 0 is the state, index 19 the start time in clock ticks since boot.
    comm may hold spaces and parentheses, so split after the LAST ``)``."""
    try:
        raw = (Path(_PROC) / str(int(pid)) / "stat").read_bytes().decode("utf-8", "replace")
    except (OSError, ValueError):
        return []
    return raw[raw.rfind(")") + 2:].split()


def _boot_epoch() -> float | None:
    """The boot time (``btime`` in ``/proc/stat``), or None."""
    try:
        for line in (Path(_PROC) / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def pid_is_ours(pid: int) -> bool:
    """Whether *pid* runs as this user. Every process check and signal of
    the control center is about the user's own processes: another user's
    process must neither hold back this user's update nor be signalled when
    this code runs as root.

    Linux: the owner of ``/proc/<pid>``. Elsewhere, as a non-root user, a
    ``kill(pid, 0)`` that is allowed means the same user (POSIX: the sender's
    uid must match the target's); as root, ``ps -o uid=``."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 1:
        return False
    if Path(_PROC).is_dir():
        try:
            return os.stat(Path(_PROC) / str(pid)).st_uid == os.getuid()
        except OSError:
            return False
    if os.getuid() != 0:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    uid = _ps(pid, "uid")
    return uid.isdigit() and int(uid) == 0


def process_cmdline(pid: int) -> str:
    """*pid*'s command line ("" when not running or not this user's: see
    :func:`pid_is_ours`). /proc on Linux, else ``ps`` — without the ``ps``
    branch every identity check on macOS reads "not a supervisor" and
    nothing is ever stopped there (the nmcore lesson)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return ""
    if pid <= 1 or not pid_is_ours(pid):
        return ""  # on both branches: the ps one too
    proc = Path(_PROC) / str(pid) / "cmdline"
    if Path(_PROC).is_dir():
        try:
            return proc.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            return ""
    return _ps(pid, "command")


def process_start_epoch(pid: int) -> float | None:
    """When *pid* started (epoch seconds), or None if unknown.

    Linux: ``btime`` plus the stat start time over ``SC_CLK_TCK``. Elsewhere
    ``ps -o lstart=`` (1 s resolution, local time)."""
    if Path(_PROC).is_dir():
        fields, boot = _proc_stat(pid), _boot_epoch()
        try:
            return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK") if boot is not None else None
        except (IndexError, ValueError, OSError):
            return None
    raw = _ps(pid, "lstart")
    if not raw:
        return None
    try:
        return time.mktime(time.strptime(" ".join(raw.split()), "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def _process_state(pid: int) -> str:
    """*pid*'s state letter(s) (``Z`` = zombie), or "" when unknown."""
    if Path(_PROC).is_dir():
        fields = _proc_stat(pid)
        return fields[0] if fields else ""
    return _ps(pid, "stat")


def _pid_alive(pid: int) -> bool:
    """Alive, this user's (:func:`pid_is_ours`) and not a zombie (an exited
    child its parent has not reaped yet still answers ``kill 0``). Another
    user's process at a recorded pid (a recycled pid) is not ours to wait
    for or signal: it counts as gone."""
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, PermissionError, ValueError, OSError):
        return False
    return pid_is_ours(pid) and not _process_state(pid).startswith("Z")


# ------------------------------------------------------------- supervisor


def read_lock_meta(part: Path) -> dict:
    """``supervisor.meta`` (atomic), else the legacy JSON in the lock file.

    Read with fsutil.read_regular_bytes: a FIFO or link planted there never
    hangs ``status`` or ``stop_supervisor``."""
    for p in (part / "supervisor.meta", part / "supervisor.lock"):
        raw = fsutil.read_regular_bytes(p, _LOCK_META_MAX_BYTES)
        if not raw:
            continue
        try:
            meta = json.loads(raw.decode("utf-8", "replace").strip() or "null")
        except ValueError:
            continue
        if isinstance(meta, dict):
            return meta
    return {}


def _heartbeat_age(part: Path) -> float | None:
    try:
        return max(0.0, time.time() - (part / "heartbeat").stat().st_mtime)
    except OSError:
        return None


def _flock_held(lock_path: Path) -> bool:
    """Is the lock held by someone? Last resort — a grab can steal a lock
    from a supervisor mid-startup (whose acquire retries for that reason)."""
    import fcntl

    try:
        fd = os.open(str(lock_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        except OSError:
            return False
    finally:
        os.close(fd)


def _count(part: Path, sub: str) -> int:
    try:
        return len(os.listdir(part / sub))
    except OSError:
        return 0


def _log_roots() -> list:
    """The known roots a log path below them is built on. A root itself may be
    a symlink (a relocated data dir stays supported); nothing BELOW a root is
    ever followed (fsutil.open_regular_below)."""
    roots = [paths.dispatch_base(), paths.data_dir(), supervisor_log_path().parent]
    root = paths.checkout_root()
    if root is not None:
        roots.append(root)
    return roots


def _open_log(path: Path):
    """Open *path* below the longest known root it lies under (lexically), with
    no symlinked component followed; leaf-only guard under no known root."""
    best = None
    for root in _log_roots():
        try:
            rel = Path(path).relative_to(root)
        except ValueError:
            continue
        if rel.parts and (best is None or len(Path(root).parts) > len(best.parts)):
            best = Path(root)
    if best is None:
        return fsutil.open_regular_readonly(path)
    return fsutil.open_regular_below(best, path)


def launch_log_tail(part: Path, lines: int = 2) -> str:
    try:
        # <part> lives in the shared data tree another user may write: walk it
        # from the dispatch root, never through a symlinked partition dir.
        with fsutil.open_regular_below(paths.dispatch_base(), Path(part) / "launch.log") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 4096))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return " | ".join([ln.strip() for ln in text.splitlines() if ln.strip()][-lines:])


def supervisor_log_path() -> Path:
    env = os.environ.get("NEPTUNE_MEMORY_SUPERVISOR_LOG", "").strip()
    return Path(env) if env else paths.data_dir() / "supervisor.jsonl"


def read_tail(path: Path, max_bytes: int = _LOG_TAIL_BYTES) -> list:
    """The last *max_bytes* of a text file as lines (partial first line dropped).

    Never through a symlink or FIFO planted at *path*, nor through a symlinked
    component below the known root it lies under (_open_log).
    """
    try:
        with _open_log(path) as fh:
            size = os.fstat(fh.fileno()).st_size
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            return fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def recent_outcomes(part: Path) -> dict:
    """Worker outcomes in the last 24h from ``supervisor.jsonl`` (nmcore's tally).

    The queue dirs DRAIN on failure, so counts alone render a morning of dead
    workers as "0 pending, 0 active"; the event log is where the outcomes are.
    """
    counts = {"done": 0, "blocked": 0, "failed": 0, "crashed": 0, "launched": 0}
    cutoff = time.time() - _OUTCOME_WINDOW_S
    for line in read_tail(supervisor_log_path()):
        try:
            e = json.loads(line)
            ts = calendar.timegm(time.strptime(e.get("ts", ""), "%Y-%m-%dT%H:%M:%SZ"))
        except (ValueError, TypeError, OverflowError, AttributeError):
            continue
        if ts < cutoff:
            continue
        pf = e.get("partition")
        # A line without a partition belongs to no graph: counting it would
        # inflate every graph's tally from the shared log.
        if not pf or pf != part.name:
            continue
        event, gs = e.get("event", ""), str(e.get("graph_status", ""))
        if event == "launch":
            counts["launched"] += 1
        elif event == "reconcile_done":
            counts["done"] += 1
        elif event == "evict_blocked" or (event == "reconcile_stale" and gs.endswith("blocked")):
            counts["blocked"] += 1
        elif event == "reap_crashed":
            counts["crashed"] += 1
        elif (event == "reconcile_kill" and gs.endswith("failed")) or event in ("evict_unclaimable",
                                                                               "evict_soft"):
            counts["failed"] += 1
    return counts


def _meta_started_epoch(meta: dict) -> float | None:
    """The lock metadata's ``started`` stamp as epoch seconds, or None."""
    started = meta.get("started")
    if not isinstance(started, str):
        return None
    try:
        return calendar.timegm(time.strptime(started, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return None


def _pid_is_meta_original(pid: int, meta: dict) -> bool:
    """True only when *pid* provably did not start after the metadata was
    written (lstart has 1s resolution; the meta is written just after start).
    Unknown either side => False: a recycled pid cannot be ruled out."""
    meta_epoch = _meta_started_epoch(meta)
    proc_epoch = process_start_epoch(pid)
    return meta_epoch is not None and proc_epoch is not None and proc_epoch <= meta_epoch + 5


def foreign_supervisor(own: Path) -> dict:
    """A live supervisor bound to a DIFFERENT partition (the mis-bound incident:
    a leftover test-container env redirected the partition), judged by
    non-acquiring signals only — never a flock grab on a foreign partition."""
    base = paths.dispatch_base()
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return {}
    for name in names:
        part = base / name
        if part == own or not part.is_dir():
            continue
        meta = read_lock_meta(part)
        if not meta:
            continue
        hb = _heartbeat_age(part)
        pid = meta.get("pid")
        alive = hb is not None and hb < HEARTBEAT_FRESH_S
        if not alive and isinstance(pid, int) and pid > 1:
            # A stale heartbeat leaves only the pid, which may have been
            # recycled by ANOTHER live worker-supervisor on a busy host: the
            # same started-time guard as stop_supervisor decides, and an
            # unknown start time is not reported.
            alive = ("worker-supervisor" in process_cmdline(pid)
                     and _pid_is_meta_original(pid, meta))
        if alive:
            return {"partition": str(part), "graph_id": str(meta.get("graph_id") or ""),
                    "endpoint": str(meta.get("endpoint") or ""), "pid": pid}
    return {}


def _service_state(alias: str) -> dict:
    try:
        data = registry.load()
    except registry.RegistryError:
        return {}
    rec = (data.get("services", {}).get("supervisors") or {}).get(alias)
    return rec if isinstance(rec, dict) else {}


def supervisor_status(alias_or_entry="", *, scan_foreign: bool = True) -> dict:
    """Health of one graph's supervisor. Read-only; never raises.

    @returns ``{running, pid, heartbeat_age_s, wedged, active_workers, pending,
        partition, foreign_binding, launch_log_tail}`` plus ``alias``,
        ``graph_id``, ``outcomes_24h``, ``stopped_by_user`` and ``error``.
    """
    st = {"alias": "", "graph_id": "", "running": False, "pid": None, "heartbeat_age_s": None,
          "wedged": False, "active_workers": 0, "pending": 0, "partition": "",
          "foreign_binding": {}, "launch_log_tail": "", "outcomes_24h": {},
          "stopped_by_user": False, "error": ""}
    try:
        alias, entry, err = _entry_for(alias_or_entry)
        st["alias"], st["graph_id"] = alias, str(entry.get("graph_id") or "")
        if err:
            st["error"] = err
            return st
        part = partition(entry)
        st["partition"] = str(part)
        st["pending"] = _count(part, "pending")
        st["active_workers"] = _count(part, "active")
        st["outcomes_24h"] = recent_outcomes(part)
        st["stopped_by_user"] = bool(_service_state(alias).get("stopped_by_user")) if alias else False
        hb = _heartbeat_age(part)
        st["heartbeat_age_s"] = round(hb, 1) if hb is not None else None
        meta = read_lock_meta(part)
        pid = meta.get("pid") if isinstance(meta.get("pid"), int) else None
        if hb is not None and hb < HEARTBEAT_FRESH_S:
            st["running"] = True
        else:
            st["running"] = _flock_held(part / "supervisor.lock")
        if st["running"]:
            st["pid"] = pid
            st["wedged"] = hb is not None and hb > HEARTBEAT_WEDGED_S
        else:
            st["launch_log_tail"] = launch_log_tail(part)
            if scan_foreign:
                st["foreign_binding"] = foreign_supervisor(part)
    except Exception as exc:  # noqa: BLE001 — status never raises
        st["error"] = f"{type(exc).__name__}: {exc}"
    return st


def _set_stopped_by_user(alias: str, value: bool) -> None:
    def _apply(data):
        sups = data["services"].setdefault("supervisors", {})
        if not isinstance(sups, dict):
            sups = data["services"]["supervisors"] = {}
        rec = sups.setdefault(alias, {})
        if not isinstance(rec, dict):
            rec = sups[alias] = {}
        if value:
            rec["stopped_by_user"] = True
            rec["stopped_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        else:
            rec.pop("stopped_by_user", None)
            rec.pop("stopped_at", None)

    registry.mutate(_apply)


#: Path/config overrides the supervisor must inherit so it reads the same
#: config.yaml and writes where its launcher does (``_FORK_PATH_ENV`` in
#: bin/worker-supervisor; test isolation).
_PASS_PATH_ENV = (
    "NEPTUNE_MEMORY_HOME", "NEPTUNE_MEMORY_TELEMETRY_DIR", "NEPTUNE_MEMORY_AUDIT_DIR",
    "NEPTUNE_MEMORY_EPISODE_DIR", "NEPTUNE_MEMORY_SUPERVISOR_LOG", "NEPTUNE_MEMORY_WORKER_METRICS",
    "NEPTUNE_MEMORY_TOOL_EVENTS_DIR", "NEPTUNE_MEMORY_USER_LOGIN", "LANG",
    # worker-loop hands it to a launcher-form worker's MCP server, which must
    # read the supervisor's registry, not the default one (workeragent).
    paths.CONTROL_DIR_ENV,
)


def supervisor_env(entry: dict, environ=None) -> dict:
    """The explicit environment a detached supervisor gets.

    Minimal process basics + the registry graph's env — never the inherited
    shell env wholesale: a leftover ``NEPTUNE_ANALYTICS_ENDPOINT_URL`` once
    re-partitioned a supervisor onto a test container.
    """
    src = os.environ if environ is None else environ
    base = {"PATH": src.get("PATH", "/usr/bin:/bin"), "HOME": str(paths.home()),
            "USER": src.get("USER", "")}
    for key in _PASS_PATH_ENV:
        if src.get(key):
            base[key] = src[key]
    env = envbuild.build(entry, base=base, purpose="mcp")
    if entry.get("aws_profile") and not envbuild.in_credential_sandbox(env):
        env["NEPTUNE_MEMORY_AWS_PROFILE"] = str(entry["aws_profile"])
    return {k: v for k, v in env.items() if v != "" or k == "USER"}


def supervisor_argv(root: Path, py: Path) -> list:
    """No shadowing flags: max_workers / worker_agent / worker_options come from
    config.yaml, which any flag would silently override."""
    return [str(py), str(root / "bin" / "worker-supervisor"), "--ensure-running"]


def ensure_supervisor(alias_or_entry="") -> dict:
    """Launch ``--ensure-running`` (a no-op when one holds the partition).

    Clears ``stopped_by_user``. Never raises. @returns ``{ok, partition, detail}``
    """
    out = {"ok": False, "partition": "", "detail": "", "alias": ""}
    alias, entry, err = _entry_for(alias_or_entry)
    out["alias"] = alias
    if err:
        out["detail"] = err
        return out
    try:
        part = partition(entry)
    except ValueError as exc:
        out["detail"] = str(exc)
        return out
    out["partition"] = str(part)
    root = paths.checkout_root()
    py = paths.venv_python(root)
    if root is None or py is None:
        out["detail"] = "no usable checkout venv — run `neptune-memory setup`"
        return out
    if not (root / "bin" / "worker-supervisor").is_file():
        out["detail"] = f"no worker-supervisor in {root / 'bin'}"
        return out
    try:
        # The workers this supervisor starts fail every task without it.
        # Here as well as in setup and update: an install that older
        # code updated gets it on the daemon's next supervisors tick.
        from . import workeragent

        wa = workeragent.ensure(root)
        if not wa.get("ok"):
            out["warning"] = f"worker agent config: {wa.get('detail')}"
    except Exception as exc:  # noqa: BLE001 — contract: never raises
        out["warning"] = f"worker agent config: {type(exc).__name__}: {exc}"
    try:
        # Built before the launch `try`, which catches only OSError: envbuild
        # may raise anything (ValueError on a bad entry, ...) and this function
        # never raises.
        env = supervisor_env(entry)
    except Exception as exc:  # noqa: BLE001 — contract: never raises
        out["detail"] = f"could not build the supervisor environment: {exc}"
        return out
    log_fh = None
    target = subprocess.DEVNULL
    try:
        # A child that dies at startup must leave a trace; appended so a
        # crash loop's history survives the next relaunch.
        fsutil.ensure_private_dir(part)
        # Never through a planted symlink.
        log_fh = fsutil.open_private_append(part / "launch.log")  # the child keeps its own fd
        target = log_fh
    except OSError:
        pass
    try:
        subprocess.Popen(  # noqa: S603 — argv list, explicit env, no shell
            supervisor_argv(root, py), stdin=subprocess.DEVNULL, stdout=target, stderr=target,
            start_new_session=True, close_fds=True, cwd=str(root), env=env)
    except OSError as exc:
        out["detail"] = f"launch failed: {exc}"
        return out
    finally:
        if log_fh is not None:
            log_fh.close()
    if alias:
        try:
            _set_stopped_by_user(alias, False)
        except (registry.RegistryError, OSError) as exc:
            out["warning"] = f"could not clear stopped_by_user: {exc}"
    out.update(ok=True, detail=f"ensure-running launched for {alias or entry.get('graph_id')} "
                               f"(partition {part})")
    return out


def stop_supervisor(alias_or_entry="", *, timeout_s: float = 3.0, mark: bool = True) -> dict:
    """SIGTERM the partition's lock holder — only a verified worker-supervisor.

    PID-reuse safety: the recorded pid must (1) run a command line containing
    ``worker-supervisor`` and (2) not have started after the lock metadata was
    written; a recycled pid fails one or the other and is never signalled.
    Metadata without a parsable ``started`` time is refused too (the check
    cannot run). Sets ``stopped_by_user`` so the daemon does not relaunch it. Never raises.
    """
    out = {"ok": True, "stopped": False, "exited": False, "partition": "", "detail": "", "alias": ""}
    alias, entry, err = _entry_for(alias_or_entry)
    out["alias"] = alias
    if err:
        out.update(ok=False, detail=err)
        return out
    try:
        part = partition(entry)
    except ValueError as exc:
        out.update(ok=False, detail=str(exc))
        return out
    out["partition"] = str(part)
    marked = False
    if mark and alias:
        try:
            _set_stopped_by_user(alias, True)
            marked = True
        except (registry.RegistryError, OSError) as exc:
            out["warning"] = f"could not record stopped_by_user: {exc}"
    # The mark is the user's intent and is kept even when the signal is
    # refused: after they stop an unverifiable pid by hand the daemon must not
    # relaunch it (`status` still shows a live supervisor as running). A
    # refusal that leaves a live supervisor running says so.
    left = (" — left running and marked stopped — the daemon will not relaunch it; "
            f"`neptune-memory supervisor start --graph {alias}` clears that") if marked else ""
    meta = read_lock_meta(part)
    pid = meta.get("pid")
    if not isinstance(pid, int) or pid <= 1:
        out["detail"] = "no supervisor pid recorded — nothing to stop"
        return out
    out["pid"] = pid
    if not _pid_alive(pid):
        # A stale lock: nothing is left running, so this is not a refusal
        # (`supervisor stop` exits 0).
        out["detail"] = f"supervisor pid {pid} has already exited — nothing to stop"
        return out
    refusal = _signal_refusal(part, meta, pid, left)
    if refusal:
        out.update(detail=refusal, refused=True)
        return out
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        out["detail"] = f"pid {pid} exited before the signal"
        return out
    except OSError as exc:
        out.update(ok=False, detail=f"could not signal pid {pid}: {exc}")
        return out
    out["stopped"] = True
    deadline = time.time() + max(0.1, timeout_s)
    while time.time() < deadline:
        if not _pid_alive(pid):
            out.update(exited=True, detail=f"supervisor pid {pid} stopped (partition {part})")
            break
        time.sleep(0.1)
    else:
        out["detail"] = f"SIGTERM sent to pid {pid}; still shutting down after {timeout_s:.1f}s"
    keep = legacy_keepalives()
    gid = str(entry.get("graph_id") or "")
    if keep.get("supervisor") and (not keep.get("supervisor_graph_ids")
                                   or gid in keep["supervisor_graph_ids"]):
        out["warning"] = ("a legacy keep-alive (" + ", ".join(keep["supervisor"])
                          + ") will relaunch it within a minute — `bin/worker-install uninstall` "
                            "to retire it")
    return out


def reexec_supervisor(alias_or_entry="") -> dict:
    """Ask the partition's supervisor to restart in place on the code on disk
    (SIGUSR1: it re-execs at the next tick boundary, same pid and env, so no
    keepalive is needed). Only a supervisor whose metadata advertises it
    (``"reexec": 1``) is signalled, after the same recycled-pid checks as
    :func:`stop_supervisor`; an older one would die of the signal's default
    action. Never raises, never marks it stopped.

    @returns ``{ok, signalled, unsupported, refused, pid, partition, detail}``
    """
    out = {"ok": True, "signalled": False, "unsupported": False, "refused": False,
           "partition": "", "detail": ""}
    _alias, entry, err = _entry_for(alias_or_entry)
    if err:
        out.update(ok=False, detail=err)
        return out
    try:
        part = partition(entry)
    except ValueError as exc:
        out.update(ok=False, detail=str(exc))
        return out
    out["partition"] = str(part)
    meta = read_lock_meta(part)
    pid = meta.get("pid")
    if not isinstance(pid, int) or pid <= 1 or not _pid_alive(pid):
        out["detail"] = "no live supervisor recorded"
        return out
    out["pid"] = pid
    if meta.get("reexec") != 1:
        out.update(unsupported=True, detail=f"pid {pid} predates in-place restart")
        return out
    refusal = _signal_refusal(part, meta, pid)
    if refusal:
        out.update(ok=False, refused=True, detail=refusal)
        return out
    try:
        os.kill(pid, signal.SIGUSR1)
    except ProcessLookupError:
        out["detail"] = f"pid {pid} exited before the signal"
        return out
    except OSError as exc:
        out.update(ok=False, detail=f"could not signal pid {pid}: {exc}")
        return out
    out.update(signalled=True, detail=f"supervisor pid {pid} asked to restart in place")
    return out


def _signal_refusal(part: Path, meta: dict, pid: int, left: str = "") -> str:
    """Why *pid* must not be signalled as the partition's supervisor, or ""."""
    if "worker-supervisor" not in process_cmdline(pid):
        return f"pid {pid} is not a live worker-supervisor (exited, or recycled) — not signalled"
    started = meta.get("started")
    meta_epoch = None
    if isinstance(started, str):
        try:
            meta_epoch = calendar.timegm(time.strptime(started, "%Y-%m-%dT%H:%M:%SZ"))
        except (ValueError, OverflowError):
            meta_epoch = None
    if meta_epoch is None:
        # Every supervisor writes a `started` stamp to supervisor.meta
        # (bin/worker-supervisor), so metadata without a parsable one is
        # legacy-corrupt or tampered: the recycled-pid check cannot run and the
        # command line alone never authorises a signal.
        return (f"pid {pid}: the lock metadata in {part} has no parsable `started` time, "
                "so a recycled pid cannot be ruled out — not signalled. Check it is the "
                f"supervisor (`ps -o pid,lstart,command -p {pid}`) and stop it by hand "
                f"(`kill {pid}`)" + left)
    proc_epoch = process_start_epoch(pid)
    # Unknown start time: the recycled-pid check cannot run, so the
    # command line alone never authorises a signal. lstart has 1s
    # resolution and the meta is written just after start.
    if proc_epoch is None:
        return f"pid {pid}: start time unknown, cannot rule out a recycled pid — not signalled" + left
    if proc_epoch > meta_epoch + 5:
        return f"pid {pid} started after the lock metadata was written (recycled pid) — not signalled"
    return ""


# ---------------------------------------------------------- legacy keep-alives


def read_crontab() -> str:
    """``crontab -l`` (read-only). The ONLY place the crontab is read, so tests
    monkeypatch it; nothing in the control center ever writes the crontab."""
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5,
                           check=False, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def _launch_agents_dir() -> Path:
    return paths.home() / "Library" / "LaunchAgents"


def _systemd_user_dir() -> Path:
    env = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return (Path(env) if env else paths.home() / ".config") / "systemd" / "user"


_CRON_GRAPH_RE = re.compile(r"NEPTUNE_GRAPH_ID='([A-Za-z0-9._-]{1,64})'")


def legacy_keepalives() -> dict:
    """Keep-alives installed by the older tools. Never raises, never writes.

    @returns ``{"supervisor": [...], "telemetry": [...], "episode_index": [...],
        "supervisor_graph_ids": [...]}`` — each list names where it was found
        (a plist/unit path or ``crontab:<marker>``).
    """
    out = {"supervisor": [], "telemetry": [], "episode_index": [], "supervisor_graph_ids": []}
    try:
        sup_plist = _launch_agents_dir() / f"{SUPERVISOR_LABEL}.plist"
        if sup_plist.is_file():
            out["supervisor"].append(str(sup_plist))
            try:
                import plistlib

                with open(sup_plist, "rb") as fh:
                    doc = plistlib.load(fh)
                gid = str((doc.get("EnvironmentVariables") or {}).get("NEPTUNE_GRAPH_ID") or "")
                if registry.PACKAGE_GRAPH_ID_RE.fullmatch(gid):
                    out["supervisor_graph_ids"].append(gid)
            except Exception:  # noqa: BLE001 — an unreadable plist still counts as present
                pass
        for p in (_launch_agents_dir() / f"{INDEX_LABEL}.plist", _systemd_user_dir() / INDEX_UNIT):
            if p.is_file():
                out["episode_index"].append(str(p))
        tab = read_crontab()
        for line in tab.splitlines():
            if line.lstrip().startswith("#"):
                continue
            if SUPERVISOR_CRON_MARKER in line:
                out["supervisor"].append(f"crontab:{SUPERVISOR_CRON_MARKER}")
                m = _CRON_GRAPH_RE.search(line)
                if m and m.group(1) not in out["supervisor_graph_ids"]:
                    out["supervisor_graph_ids"].append(m.group(1))
            elif TELEMETRY_CRON_MARKER in line:
                out["telemetry"].append(f"crontab:{TELEMETRY_CRON_MARKER}")
    except Exception:  # noqa: BLE001
        pass
    return out


# --------------------------------------------------------------- episode index


def index_socket_path() -> str:
    """``neptune_memory.episode_index.client._sock_path``, mirrored."""
    explicit = os.environ.get("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK")
    if explicit:
        return explicit
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return os.path.join(runtime, "neptune-memory", "episode-index.sock")
    return str(paths.data_dir() / "episode-index.sock")


def _index_unit() -> dict:
    """The keep-alive unit bin/setup installed, if any: ``{kind, path, label}``."""
    plist = _launch_agents_dir() / f"{INDEX_LABEL}.plist"
    if sys.platform == "darwin" and plist.is_file():
        return {"kind": "launchd", "path": str(plist), "label": INDEX_LABEL}
    unit = _systemd_user_dir() / INDEX_UNIT
    if sys.platform != "darwin" and unit.is_file():
        return {"kind": "systemd", "path": str(unit), "label": INDEX_UNIT}
    return {}


def _socket_healthy(sock_path: str, timeout: float = 2.0) -> bool:
    import socket

    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(sock_path)
            s.sendall(b"GET /health HTTP/1.0\r\nHost: localhost\r\n\r\n")
            resp = s.recv(4096)
        finally:
            s.close()
        return b" 200" in resp.split(b"\r\n", 1)[0]
    except (OSError, ValueError):
        return False


def _index_keepalive_possible() -> bool:
    """Whether this host can keep the index alive (launchd, or a systemd
    with user units), as bin/setup's ``_ensure_daemon`` would."""
    if sys.platform == "darwin":
        return not _render_only("launchd")
    return not _render_only("systemd") and shutil.which("systemctl") is not None


def index_status() -> dict:
    """``{running, socket, pid, unit}``. Never raises."""
    st = {"running": False, "socket": "", "pid": None, "unit": {}, "error": ""}
    try:
        sock = index_socket_path()
        st["socket"] = sock
        st["unit"] = _index_unit()
        st["running"] = _socket_healthy(sock)
        # Never through a planted link, never blocking on a FIFO,
        # like read_lock_meta: a hung read would hang `status`/`doctor`.
        raw = fsutil.read_regular_bytes(Path(sock + ".lock"), _LOCK_META_MAX_BYTES)
        if raw:
            pid = raw.decode("utf-8", "replace").strip()
            if _PID_RE.fullmatch(pid):
                st["pid"] = int(pid)
    except Exception as exc:  # noqa: BLE001
        st["error"] = f"{type(exc).__name__}: {exc}"
    return st


def _render_only(kind: str) -> bool:
    var = "NEPTUNE_MEMORY_NO_LAUNCHD" if kind == "launchd" else "NEPTUNE_MEMORY_NO_SYSTEMD"
    return os.environ.get(var) == "1"


def _run(argv: list, timeout: float = 15) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, (r.stderr or r.stdout or "").strip()[:300]
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)


#: ``python -I -c _INDEX_BOOT <checkout>``: run ``neptune_memory.episode_index``
#: as ``-m`` would, from *<checkout>* (popped from argv first, so the daemon
#: sees no extra argument). Its command line still names the module, which
#: is what index_stop checks before signalling.
_INDEX_BOOT = ("import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
               "runpy.run_module('neptune_memory.episode_index', run_name='__main__', alter_sys=True)")


def index_start() -> dict:
    """Start the index: kick its unit if bin/setup installed one, else Popen."""
    unit = _index_unit()
    if unit:
        if unit["kind"] == "launchd":
            target = f"gui/{os.getuid()}/{unit['label']}"
            cmds = [["launchctl", "kickstart", "-k", target]]
            fallback = ["launchctl", "bootstrap", f"gui/{os.getuid()}", unit["path"]]
        else:
            cmds = [["systemctl", "--user", "start", unit["label"]]]
            fallback = None
        if _render_only(unit["kind"]):
            return {"ok": True, "skipped": True, "unit": unit, "commands": cmds,
                    "detail": f"{unit['kind']} disabled by environment — would run: "
                              + " ".join(cmds[0])}
        rc, msg = _run(cmds[0])
        if rc != 0 and fallback:  # not loaded yet: bootstrap the plist
            rc2, msg2 = _run(fallback)
            if rc2 == 0:
                return {"ok": True, "unit": unit, "detail": f"bootstrapped {unit['label']}"}
            msg = msg2 or msg
        return {"ok": rc == 0, "unit": unit,
                "detail": f"started {unit['label']}" if rc == 0 else f"{unit['kind']} start failed: {msg}"}
    if index_status()["running"]:
        return {"ok": True, "detail": "already running"}
    root = paths.checkout_root()
    py = paths.venv_python(root)
    if root is None or py is None:
        return {"ok": False, "detail": "no usable checkout venv — run `neptune-memory setup`"}
    env = dict(os.environ)
    # Like every other child: no PYTHON* steering and -I (no user site, no
    # cwd on sys.path), so a stray PYTHONPATH or PYTHONSTARTUP cannot shadow
    # the package in this long-lived daemon. -I also drops the cwd that put
    # this checkout on sys.path, so _INDEX_BOOT inserts it, as bin/mcp-server
    # does.
    for key in [k for k in env if k.startswith("PYTHON")]:
        del env[key]
    envbuild.drop_unexpanded_sandbox_env(env)
    log_fh = None
    target = subprocess.DEVNULL
    try:
        ld = fsutil.ensure_private_dir(paths.log_dir())
        log_fh = fsutil.open_private_append(ld / "episode-index.log")  # never through a symlink
        target = log_fh
    except OSError:
        pass
    try:
        proc = subprocess.Popen(  # noqa: S603
            [str(py), "-I", "-c", _INDEX_BOOT, str(root)], stdin=subprocess.DEVNULL, stdout=target,
            stderr=target, start_new_session=True, close_fds=True, cwd=str(root), env=env)
    except OSError as exc:
        return {"ok": False, "detail": f"launch failed: {exc}"}
    finally:
        if log_fh is not None:
            log_fh.close()
    return {"ok": True, "pid": proc.pid, "detail": f"launched episode-index daemon (pid {proc.pid}, no unit)"}


def _index_lock_held(lock: Path) -> bool:
    """Whether some process holds the episode-index daemon's flock (a probe:
    the lock is released at once if we got it). Unknown counts as held."""
    import fcntl

    try:
        fd = os.open(str(lock), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def index_stop(*, timeout_s: float = 3.0) -> dict:
    unit = _index_unit()
    if unit:
        if unit["kind"] == "launchd":
            cmd = ["launchctl", "bootout", f"gui/{os.getuid()}/{unit['label']}"]
        else:
            cmd = ["systemctl", "--user", "stop", unit["label"]]
        if _render_only(unit["kind"]):
            return {"ok": True, "skipped": True, "unit": unit, "commands": [cmd],
                    "detail": f"{unit['kind']} disabled by environment — would run: " + " ".join(cmd)}
        rc, msg = _run(cmd)
        return {"ok": rc == 0, "unit": unit,
                "detail": f"stopped {unit['label']}" if rc == 0 else f"{unit['kind']} stop failed: {msg}"}
    st = index_status()
    pid = st.get("pid")
    if not pid or pid <= 1:
        return {"ok": True, "stopped": False, "detail": "no daemon pid recorded — nothing to stop"}
    if "neptune_memory.episode_index" not in process_cmdline(pid):
        return {"ok": True, "stopped": False, "refused": True,
                "detail": f"pid {pid} is not a live episode-index daemon — not signalled"}
    # The command line alone can match a recycled pid (another index started
    # from a different socket, a shell that names the module): require, as
    # stop_supervisor does, that the pid did not start after the lock file
    # recorded it (the daemon writes its pid there at start), and that the
    # lock is still held.
    lock = Path(index_socket_path() + ".lock")
    try:
        lock_epoch = os.stat(lock, follow_symlinks=False).st_mtime
    except OSError:
        lock_epoch = None
    proc_epoch = process_start_epoch(pid)
    if lock_epoch is None or proc_epoch is None:
        return {"ok": True, "stopped": False, "refused": True,
                "detail": f"pid {pid}: start time or lock time unknown, cannot rule out a recycled pid — "
                          "not signalled"}
    if proc_epoch > lock_epoch + 5:
        return {"ok": True, "stopped": False, "refused": True,
                "detail": f"pid {pid} started after the index lock recorded it (recycled pid) — not signalled"}
    if not _index_lock_held(lock):
        return {"ok": True, "stopped": False, "refused": True,
                "detail": f"pid {pid}: the index lock is not held, so it is not the daemon — not signalled"}
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {"ok": True, "stopped": False, "detail": f"pid {pid} exited before SIGTERM"}
    except OSError as exc:
        return {"ok": False, "stopped": False, "detail": f"could not signal pid {pid}: {exc}"}
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if not _pid_alive(pid):
            return {"ok": True, "stopped": True, "detail": f"episode-index daemon pid {pid} stopped"}
        time.sleep(0.1)
    return {"ok": False, "stopped": True, "detail": f"pid {pid} did not exit within {timeout_s:g}s"}


def _unit_python(unit: dict) -> str:
    """The interpreter a keep-alive unit starts the daemon with ("" unknown)."""
    try:
        if unit.get("kind") == "launchd":
            import plistlib

            with open(unit["path"], "rb") as fh:
                args = plistlib.load(fh).get("ProgramArguments") or []
            return str(args[0]) if args else ""
        text, err = fsutil.read_text_file(Path(unit["path"]))
        for line in (text or "").splitlines() if not err else []:
            if line.strip().startswith("ExecStart="):
                words = line.split("=", 1)[1].split()
                return words[0] if words else ""
    except Exception:  # noqa: BLE001 — unknown, so not ours to restart
        return ""
    return ""


def _unit_main_pid(unit: dict) -> int | None:
    """The pid the service manager runs for *unit*: 0 when it runs none,
    None when the service manager could not be asked (failed or timed out),
    so the caller can tell "not this unit's daemon" from "cannot confirm".

    ``systemctl show -p MainPID`` (no ``--value``: systemd 219 lacks it) and
    ``launchctl print``'s ``pid = N`` line (``print`` failing means the agent
    is not loaded: it runs none)."""
    if unit.get("kind") == "launchd":
        try:
            r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{unit['label']}"],
                               capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        m = re.search(r"^\s*pid = ([0-9]+)\s*$", r.stdout or "", re.M) if r.returncode == 0 else None
    else:
        try:
            r = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", unit["label"]],
                               capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None
        m = re.search(r"^MainPID=([0-9]+)\s*$", r.stdout or "", re.M)
        if not m:
            return None
    return int(m.group(1)) if m else 0


def _runs_from_venv(python: str, root: Path) -> bool:
    """Whether *python* is ``<root>/.venv/bin/<python>`` (the venv dir compared
    by realpath: the interpreter itself links outside the venv)."""
    if not python:
        return False
    try:
        return os.path.realpath(os.path.dirname(os.path.dirname(python))) == os.path.realpath(root / ".venv")
    except (OSError, ValueError):
        return False


def index_restart_for_update(root: Path) -> dict:
    """Restart the episode-index daemon after an update of *root*. Never raises.

    The daemon is long-lived and the update quiesce gate does not wait for it,
    so after an apply it kept running the old indexing code beside the new
    hooks and clients, with no version check between them. It is restarted
    only when it runs THIS checkout's code (its unit's interpreter is this
    venv, or an unsupervised daemon's command line names this checkout) and is
    running now; another checkout's daemon is left alone. A restart is safe:
    the index rebuilds from the episode JSONL on start.

    @returns ``{ok, action, detail}``; action is ``restarted``, ``not-running``,
        ``not-ours`` or ``failed``.
    """
    out = {"ok": True, "action": "not-running", "detail": ""}
    try:
        root = Path(root)
        st = index_status()
        if not st["running"]:
            out["detail"] = "episode-index daemon not running"
            return out
        unit = _index_unit()
        if unit:
            python = _unit_python(unit)
            if not _runs_from_venv(python, root):
                out.update(action="not-ours", detail=f"{unit['label']} runs {python or 'an unknown interpreter'}, "
                                                     "not this checkout")
                return out
            if unit["kind"] == "launchd":
                cmd = ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{unit['label']}"]
            else:
                # try-restart: restarts only a running unit, never starts a stopped one.
                cmd = ["systemctl", "--user", "try-restart", unit["label"]]
            if _render_only(unit["kind"]):
                out.update(action="not-ours", detail=f"{unit['kind']} disabled by environment — would run: "
                                                     + " ".join(cmd))
                return out
            main = _unit_main_pid(unit)
            # An unreadable MainPID (None) is "cannot confirm", not a mismatch:
            # try-restart restarts the unit only if it runs, which it almost
            # always does when its socket answers, so a probe hiccup does not
            # turn every package-touching apply into a warning.
            if not st.get("pid") or main is None or main == st["pid"]:
                rc, msg = _run(cmd)
                unsure = " (its MainPID could not be read)" if main is None and st.get("pid") else ""
                out.update(ok=rc == 0, action="restarted" if rc == 0 else "failed",
                           detail=f"restarted {unit['label']}{unsure}" if rc == 0
                           else f"{unit['kind']} restart failed: {msg}")
                return out
            # The socket is served by a daemon the unit did not start (an
            # unsupervised one beside a stopped unit): a unit restart would
            # leave it on the old code, and index_stop/index_start
            # act on the unit, not on that pid. Say so; do not guess.
            out.update(ok=False, action="failed",
                       detail=f"the socket is served by pid {st['pid']}, which {unit['label']} did not start: "
                              f"stop pid {st['pid']}, then `neptune-memory index start`")
            return out
        pid = st.get("pid")
        cmdline = process_cmdline(pid) if pid else ""
        # The checkout by its given path and by its realpath, as the unit
        # branch (_runs_from_venv) and update.live_mcp_servers match it: a
        # daemon launched through a link, or by the realpath, is still ours.
        roots = {str(root), os.path.realpath(str(root))}
        venvs = tuple(str(Path(r) / ".venv") + os.sep for r in roots)
        # index_start passes the checkout as its own argument; bin/setup's
        # fallback starts <checkout>/.venv/bin/python -m ... (token-wise, so a
        # longer path that merely contains this one does not match).
        words = cmdline.split()
        if not words or not (any(r in words for r in roots) or any(w.startswith(venvs) for w in words)):
            out.update(action="not-ours", detail="the running episode-index daemon is not this checkout's")
            return out
        stopped = index_stop()
        if not stopped.get("stopped"):
            out.update(ok=False, action="failed", detail=stopped.get("detail") or "not stopped")
            return out
        started = index_start()
        out.update(ok=bool(started.get("ok")), action="restarted" if started.get("ok") else "failed",
                   detail=started.get("detail") or "")
    except Exception as exc:  # noqa: BLE001
        out.update(ok=False, action="failed", detail=f"{type(exc).__name__}: {exc}")
    return out


# ------------------------------------------------------------------ telemetry


def telemetry_base() -> Path:
    env = os.environ.get("NEPTUNE_MEMORY_TELEMETRY_DIR", "").strip()
    return Path(env) if env else paths.data_dir() / "telemetry"


def telemetry_lag() -> dict:
    """Bytes not yet uploaded and how long the oldest has waited. Never raises."""
    out = {"dir": "", "files": 0, "pending_bytes": 0, "oldest_pending_age_s": None,
           "cursor_age_s": None, "present": False}
    try:
        base = telemetry_base()
        out["dir"] = str(base)
        # The configured root may itself be a symlink (another volume): the
        # telemetry writer resolves it and checks containment against it. Below
        # the root nothing is followed — no symlinked directory or file — so a
        # link planted in the tree cannot make this measure files outside it
        #.
        if not base.is_dir():
            return out
        out["present"] = True
        cursors = {}
        cur = base / "upload-cursors.json"
        raw = fsutil.read_regular_bytes(cur, TELEMETRY_CURSOR_MAX_BYTES)  # no symlink, no FIFO
        if raw is not None:
            try:
                doc = json.loads(raw.decode("utf-8"))
                cursors = doc if isinstance(doc, dict) else {}
                out["cursor_age_s"] = round(max(0.0, time.time() - os.lstat(cur).st_mtime), 1)
            except (OSError, ValueError):
                pass
        now = time.time()
        # bin/telemetry-upload keys its cursors by each file's resolved path.
        # Below the base nothing is followed, so the resolved base gives the
        # same keys even when an ancestor is a symlink (/tmp on macOS).
        real_base = os.path.realpath(base)
        for dirpath, _dirnames, filenames in os.walk(real_base, followlinks=False):
            for name in filenames:
                if not name.endswith(".jsonl"):
                    continue
                p = Path(dirpath) / name
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                out["files"] += 1
                off = cursors.get(str(p), 0)
                off = off if isinstance(off, int) else 0
                pending = max(0, st.st_size - off) if off <= st.st_size else st.st_size
                if pending:
                    out["pending_bytes"] += pending
                    age = max(0.0, now - st.st_mtime)
                    if out["oldest_pending_age_s"] is None or age > out["oldest_pending_age_s"]:
                        out["oldest_pending_age_s"] = round(age, 1)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def telemetry_status() -> dict:
    keep = legacy_keepalives()
    root = paths.checkout_root()
    log = root / "telemetry-upload.log" if root else None
    return {"cron": keep.get("telemetry", []), "lag": telemetry_lag(),
            "log": str(log) if log else "", "log_tail": read_tail(log, 4096)[-3:] if log else []}


def _telemetry_run(action: str, entry: dict) -> tuple[int, str]:
    root = paths.checkout_root()
    py = paths.venv_python(root)
    if root is None or py is None:
        return EX_CONFIG, "no usable checkout venv — run `neptune-memory setup`"
    env = supervisor_env(entry)
    # bin/telemetry-install's cron line runs bare `python3`: put the venv first.
    env["PATH"] = f"{py.parent}{os.pathsep}{env.get('PATH', '')}"
    if action == "upload":
        argv = [str(py), str(root / "bin" / "telemetry-upload")]
    else:
        argv = [str(root / "bin" / "telemetry-install"), action]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=300, check=False,  # noqa: S603
                           cwd=str(root), env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return EX_FAIL, str(exc)
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


# ------------------------------------------------------------------- dispatch


def decode_task_iri(filename: str) -> str:
    """base64url file name → task IRI (a ``.g<gen>`` / ``.<pid>`` suffix dropped),
    exactly as ``bin/dispatch-status`` decodes it."""
    name = filename.partition(".")[0]
    if not _TASK_FILE_RE.fullmatch(name):
        raise ValueError(f"not a dispatch file name: {filename!r}")
    padded = name + "=" * (-len(name) % 4)
    return base64.urlsafe_b64decode(padded.encode()).decode("utf-8")


def dispatch_report(part: Path) -> dict:
    """One partition's queue files. Read-only; never raises; no graph calls."""
    rep = {"name": part.name, "path": str(part), "exists": part.is_dir(),
           "pending": [], "active": [], "pids": []}
    if not rep["exists"]:
        return rep
    for sub in ("pending", "active", "pids"):
        try:
            names = sorted(os.listdir(part / sub))
        except OSError:
            continue
        for f in names:
            item = {"file": f}
            try:
                if sub == "pids":
                    stem, _, pid = f.rpartition(".")
                    item["iri"] = decode_task_iri(stem or f)
                    if _PID_RE.fullmatch(pid):
                        item["pid"] = int(pid)
                        item["alive"] = _pid_alive(int(pid))
                    else:
                        item["pid"] = None
                        item["alive"] = False
                else:
                    item["iri"] = decode_task_iri(f)
                    gen = f.partition(".")[2] or "g0"
                    item["gen"] = gen if _GEN_RE.fullmatch(gen) else "?"
            except Exception as exc:  # noqa: BLE001
                item["error"] = f"decode error: {exc}"
            rep[sub].append(item)
    return rep


# ----------------------------------------------------------------- doctor rows


def _sup_row(alias: str) -> dict:
    st = supervisor_status(alias)
    name = f"supervisor {alias}"
    sec = "services"
    if st["error"]:
        return output.check(name, output.ERROR, st["error"], "neptune-memory graph list", sec)
    hb = st["heartbeat_age_s"]
    hb_txt = f"heartbeat {hb:.0f}s ago" if hb is not None else "no heartbeat yet"
    counts = f"{st['pending']} pending, {st['active_workers']} active"
    oc = st["outcomes_24h"] or {}
    bad = oc.get("blocked", 0) + oc.get("failed", 0) + oc.get("crashed", 0)
    if bad or oc.get("done"):
        counts += (f"; 24h: {oc.get('done', 0)} done, {oc.get('blocked', 0)} blocked, "
                   f"{oc.get('failed', 0)} failed, {oc.get('crashed', 0)} crashed")
    if st["running"]:
        who = f"pid {st['pid']}" if st["pid"] else "lock held"
        if st["wedged"]:
            return output.check(name, output.ERROR, f"lock held but {hb_txt} — wedged ({counts})",
                                f"neptune-memory supervisor stop --graph {alias} && "
                                f"neptune-memory supervisor start --graph {alias}", sec)
        if bad and not oc.get("done"):
            return output.check(name, output.WARN, f"running ({who}) but every recent worker failed — "
                                f"{counts}", "neptune-memory logs supervisor", sec)
        return output.check(name, output.OK, f"running ({who}) — {counts}, {hb_txt}", "", sec)
    if st["foreign_binding"]:
        fb = st["foreign_binding"]
        return output.check(name, output.ERROR,
                            f"a supervisor is bound elsewhere: {fb['partition']} "
                            f"(graph {fb.get('graph_id') or '?'}, endpoint {fb.get('endpoint') or '-'}, "
                            f"pid {fb.get('pid')}); none on {st['partition']}",
                            "stop the foreign supervisor, then `neptune-memory supervisor start "
                            f"--graph {alias}`", sec)
    if st["stopped_by_user"]:
        return output.check(name, output.WARN, f"stopped by you ({counts})",
                            f"neptune-memory supervisor start --graph {alias}", sec)
    detail = f"not running on {st['partition']} — {counts}"
    if st["launch_log_tail"]:
        detail += f"; last launch output: {st['launch_log_tail']}"
    return output.check(name, output.WARN, detail, f"neptune-memory supervisor start --graph {alias}", sec)


def doctor_rows() -> list:
    """The ``services`` section of ``neptune-memory doctor``. Never raises."""
    rows = []
    sec = "services"
    try:
        data = registry.load()
    except registry.RegistryError as exc:
        return [output.check("supervisors", output.ERROR, f"cannot read the registry: {exc}", "", sec)]
    enabled = [a for a, e in sorted(data["graphs"].items()) if isinstance(e, dict) and e.get("supervisor", True)]
    if not enabled:
        rows.append(output.check("supervisors", output.SKIP, "no graph with a supervisor enabled", "", sec))
    for alias in enabled:
        try:
            rows.append(_sup_row(alias))
        except Exception as exc:  # noqa: BLE001
            rows.append(output.check(f"supervisor {alias}", output.ERROR, f"{type(exc).__name__}: {exc}", "", sec))
    if enabled:
        from . import workeragent

        rows.append(workeragent.doctor_row())
    ix = index_status()
    unit = ix.get("unit") or {}
    # `neptune-memory setup` installs the keep-alive unit (bin/setup
    # --bootstrap-only runs _ensure_daemon); without one the daemon stops at
    # the next reboot and GraphSearch silently loses its keyword half.
    keepalive = _index_keepalive_possible()
    if ix["running"] and (unit or not keepalive):
        rows.append(output.check("episode index", output.OK, f"socket alive ({ix['socket']})"
                                 + (f", {unit['kind']} unit" if unit else ", no keep-alive on this host"), "", sec))
    elif ix["running"]:
        rows.append(output.check("episode index", output.WARN,
                                 f"socket alive ({ix['socket']}) but no keep-alive unit: it stops at the next reboot",
                                 "neptune-memory setup", sec))
    else:
        rows.append(output.check("episode index", output.WARN,
                                 f"not answering on {ix['socket']}" + (f" ({ix['error']})" if ix["error"] else "")
                                 + (f"; {unit['kind']} unit {unit['label']} installed" if unit else ""),
                                 "neptune-memory index start" if unit or not keepalive else "neptune-memory setup",
                                 sec))
    keep = legacy_keepalives()
    for kind, label in (("supervisor", "supervisor keep-alive"), ("telemetry", "telemetry keep-alive"),
                        ("episode_index", "episode-index keep-alive")):
        found = keep.get(kind) or []
        if len(found) > 1:
            rows.append(output.check(label, output.WARN, "duplicate keep-alives: " + ", ".join(found),
                                     "keep one (e.g. `bin/worker-install uninstall` for the cron/plist one)", sec))
        elif found:
            rows.append(output.check(label, output.OK, f"legacy: {found[0]}", "", sec))
    lag = telemetry_lag()
    if not lag["present"] and lag.get("error"):
        # A failure reading the telemetry dir, not its absence.
        rows.append(output.check("telemetry upload", output.WARN, lag["error"], "", sec))
    elif not lag["present"]:
        rows.append(output.check("telemetry upload", output.SKIP, f"no telemetry dir ({lag['dir']})", "", sec))
    elif lag["pending_bytes"] and (lag["oldest_pending_age_s"] or 0) > TELEMETRY_LAG_WARN_S:
        rows.append(output.check("telemetry upload", output.WARN,
                                 f"{lag['pending_bytes']} bytes waiting, oldest "
                                 f"{lag['oldest_pending_age_s'] / 3600:.1f}h"
                                 + ("" if keep.get("telemetry") else " (no upload job installed)"),
                                 "neptune-memory telemetry upload", sec))
    else:
        rows.append(output.check("telemetry upload", output.OK,
                                 f"{lag['files']} file(s), {lag['pending_bytes']} bytes pending", "", sec))
    return rows


# ------------------------------------------------------------------ commands


def _aliases_for(args) -> list:
    if getattr(args, "graph", ""):
        return [args.graph]
    try:
        data = registry.load()
    except registry.RegistryError:
        return []
    return [a for a, e in sorted(data["graphs"].items()) if isinstance(e, dict) and e.get("supervisor", True)]


def cmd_supervisor(args) -> int:
    action = args.sup_action or "status"
    if action == "status":
        aliases = _aliases_for(args)
        sts = [supervisor_status(a) for a in aliases]
        if not aliases:
            res = registry.resolve(harness="")
            if res.ok:
                sts = [supervisor_status(res.entry)]
        # A status that could not be read fails the command: a
        # named --graph that does not resolve is EX_CONFIG, as `dispatch
        # --graph` and `telemetry` return; with no --graph every graph is
        # still listed and any one that errored makes it EX_FAIL.
        rc = EX_OK
        if any(st["error"] for st in sts):
            rc = EX_CONFIG if getattr(args, "graph", "") else EX_FAIL
        if args.json:
            output.emit_json({"supervisors": sts})
            return rc
        if not sts:
            print("no graphs registered — run `neptune-memory setup`")
            return EX_OK
        for st in sts:
            label = st["alias"] or st["graph_id"]
            if st["error"]:
                print(f"{label}: {st['error']}")
                continue
            state = ("wedged" if st["wedged"] else "running") if st["running"] else (
                "stopped by you" if st["stopped_by_user"] else "not running")
            hb = st["heartbeat_age_s"]
            print(f"{label}: {state}" + (f" (pid {st['pid']})" if st["pid"] else "")
                  + f" — {st['pending']} pending, {st['active_workers']} active"
                  + (f", heartbeat {hb:.0f}s ago" if hb is not None else ""))
            print(f"  partition: {st['partition']}")
            if st["foreign_binding"]:
                print(f"  ! a supervisor is bound elsewhere: {st['foreign_binding']['partition']}")
            if st["launch_log_tail"] and not st["running"]:
                print(f"  last launch output: {st['launch_log_tail']}")
        return rc
    fn = ensure_supervisor if action == "start" else stop_supervisor
    res = fn(args.graph or "")
    if args.json:
        output.emit_json({"result": res})
    else:
        print(res["detail"])
        if res.get("warning"):
            print(f"  note: {res['warning']}")
    # A refused stop keeps ok=True (the call itself worked and the
    # stopped_by_user mark landed) but did not stop anything it found, so
    # the command fails.
    if action == "stop" and res.get("refused"):
        return EX_FAIL
    return EX_OK if res.get("ok") else EX_FAIL


def cmd_index(args) -> int:
    action = args.index_action or "status"
    res = {"status": index_status, "start": index_start, "stop": index_stop}[action]()
    if args.json:
        output.emit_json({"index": res})
        if action == "status":
            # index_status has no `ok` key; a populated `error` is the
            # failure signal.
            return EX_FAIL if res.get("error") else EX_OK
        return EX_OK if res.get("ok", True) else EX_FAIL
    if action == "status":
        print(f"episode index: {'running' if res['running'] else 'not running'} ({res['socket']})"
              + (f", pid {res['pid']}" if res.get("pid") else ""))
        if res.get("unit"):
            print(f"  unit: {res['unit']['kind']} {res['unit']['path']}")
        return EX_OK
    print(res.get("detail", ""))
    return EX_OK if res.get("ok") else EX_FAIL


def cmd_telemetry(args) -> int:
    action = args.tel_action or "status"
    if action == "status":
        st = telemetry_status()
        if args.json:
            output.emit_json({"telemetry": st})
            return EX_OK
        lag = st["lag"]
        print("upload job: " + (", ".join(st["cron"]) if st["cron"] else "not installed"))
        print(f"telemetry dir: {lag['dir']} — {lag['files']} file(s), {lag['pending_bytes']} bytes pending"
              + (f", oldest {lag['oldest_pending_age_s']:.0f}s" if lag.get("oldest_pending_age_s") else ""))
        return EX_OK
    alias, entry, err = _entry_for(args.graph or "")
    if err:
        output.error(err)
        return EX_CONFIG
    rc, text = _telemetry_run(action, entry)
    if args.json:
        output.emit_json({"action": action, "graph": alias, "exit_code": rc, "output": text[-4000:]})
    elif text:
        print(text)
    # The tool's own exit code: 78 (not configured) must stay 78, not collapse
    # to 1. A signal death (negative rc) has no exit code.
    return rc if 0 <= rc <= 255 else EX_FAIL


def cmd_dispatch(args) -> int:
    base = paths.dispatch_base()
    if args.graph:
        alias, entry, err = _entry_for(args.graph)
        if err:
            output.error(err)
            return EX_CONFIG
        try:
            parts = [partition(entry)]
        except ValueError as exc:
            output.error(str(exc))
            return EX_FAIL
    else:
        try:
            parts = sorted(base / d for d in os.listdir(base) if (base / d).is_dir())
        except OSError:
            parts = []
    reports = [dispatch_report(p) for p in parts]
    if args.json:
        output.emit_json({"base": str(base), "partitions": reports})
        return EX_OK
    if not reports:
        print(f"no dispatch queues under {base}")
        return EX_OK
    for rep in reports:
        print(f"{rep['name']}  ({rep['path']})")
        if not rep["exists"]:
            print("  (no queue directory)")
            continue
        for sub in ("pending", "active", "pids"):
            items = rep[sub]
            print(f"  {sub}/: " + (f"{len(items)} file(s)" if items else "(empty)"))
            for it in items:
                if "error" in it:
                    print(f"    {it['file']}  ({it['error']})")
                elif sub == "pids":
                    print(f"    {it['iri']}  pid={it.get('pid')} ({'ALIVE' if it.get('alive') else 'DEAD'})")
                else:
                    print(f"    {it['iri']}  {it.get('gen', '')}")
    return EX_OK


def register(sub, mcp_sub) -> None:
    del mcp_sub
    p = sub.add_parser("supervisor", help="the worker supervisor per graph (status, start, stop)")
    p.add_argument("sup_action", nargs="?", choices=("status", "start", "stop"), default="status")
    p.add_argument("--graph", default="", help="graph alias (default: every enabled graph / the current one)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_supervisor)

    p = sub.add_parser("index", help="the episode-index daemon (status, start, stop)")
    p.add_argument("index_action", nargs="?", choices=("status", "start", "stop"), default="status")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("telemetry", help="telemetry upload job (status, install, uninstall, upload)")
    p.add_argument("tel_action", nargs="?", choices=("status", "install", "uninstall", "upload"),
                   default="status")
    p.add_argument("--graph", default="", help="graph alias whose env the job runs with")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_telemetry)

    p = sub.add_parser("dispatch", help="dispatch queue files (pending, active, worker pids)")
    p.add_argument("disp_action", nargs="?", choices=("status",), default="status")
    p.add_argument("--graph", default="", help="graph alias (default: every partition)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_dispatch)
