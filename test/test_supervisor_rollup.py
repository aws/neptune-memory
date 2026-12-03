#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the SupervisorTick 60 s rollup (F3), SIGTERM flush,
NEPTUNE_MEMORY_SUPERVISOR_LOG override (F8) and graph-id validation (F7).

No graph container needed: the supervisor module is loaded in-process
with a fake monotonic clock and a recording emitter; phase_dispatch runs
against a temp dispatch root with Claim/TaskUpdate stubbed.

Run: uv run python test/test_supervisor_rollup.py   (or pytest)
"""
import importlib.machinery
import importlib.util
import os
import signal
import subprocess
from neptune_memory.dispatch import entry_name as _entry_name
import sys
import tempfile
import time
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="nm-sup-rollup-")
# Saved so the module-level overrides below don't leak into other test
# modules collected in the same pytest process (they broke AWS-profile
# lookups in test_stop_hook_tooltrap via HOME).
_SAVED_ENV = {k: os.environ.get(k) for k in (
    "NEPTUNE_MEMORY_TELEMETRY_DIR", "NEPTUNE_MEMORY_AUDIT_DIR",
    "NEPTUNE_MEMORY_SUPERVISOR_LOG", "NEPTUNE_MEMORY_WORKER_METRICS",
    "HOME", "NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL")}
# F8: never touch production paths — set before the module is imported.
os.environ["NEPTUNE_MEMORY_TELEMETRY_DIR"] = os.path.join(_TMP, "telemetry")
os.environ["NEPTUNE_MEMORY_AUDIT_DIR"] = os.path.join(_TMP, "audit")
os.environ["NEPTUNE_MEMORY_SUPERVISOR_LOG"] = os.path.join(_TMP, "supervisor.jsonl")
os.environ["NEPTUNE_MEMORY_WORKER_METRICS"] = os.path.join(_TMP, "worker-metrics.jsonl")
# The dispatch root (and run_loop's partition lock) live under $HOME, so
# point HOME at the temp dir and use a unique graph id: these tests must
# never contend with a real supervisor's partition.
os.environ["HOME"] = _TMP
os.environ["NEPTUNE_GRAPH_ID"] = f"ut-rollup-{os.getpid()}"
os.environ.pop("NEPTUNE_ANALYTICS_ENDPOINT_URL", None)

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
_SUP_PATH = str(_ROOT / "bin" / "worker-supervisor")

_loader = importlib.machinery.SourceFileLoader("worker_supervisor_ut", _SUP_PATH)
_spec = importlib.util.spec_from_loader("worker_supervisor_ut", _loader)
sup = importlib.util.module_from_spec(_spec)
_loader.exec_module(sup)

# Env the module and its subprocess tests need; restored for everyone else.
_TEST_ENV = {k: os.environ.get(k) for k in _SAVED_ENV}
for _k, _v in _SAVED_ENV.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v


import contextlib  # noqa: E402
from unittest import mock  # noqa: E402


def _with_test_env(fn):
    """Run fn with the module's isolated env applied (HOME, graph id, paths)."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with mock.patch.dict(os.environ, {k: v for k, v in _TEST_ENV.items() if v is not None}):
            for k, v in _TEST_ENV.items():
                if v is None:
                    os.environ.pop(k, None)
            return fn(*a, **kw)
    return wrapper


def _test_env(**extra):
    env = dict(os.environ)
    for k, v in _TEST_ENV.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    env.update(extra)
    return env


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, event, duration_ms=0, **props):
        self.calls.append((event, duration_ms, props))


def _stats(**kw):
    base = dict(duration_ms=10, queue_depth=0, active_workers=0, max_workers=8,
                oldest_pending_age_s=0, reconcile_ms=1, reap_ms=1, dispatch_ms=1,
                tasks_checked=0, tasks_claimed=0, waiting=0, future_gen=0,
                evicted_blocked=0, evicted_unclaimable=0, stale_unlinked=0)
    base.update(kw)
    return base


def _rollup():
    clk, rec = FakeClock(), Recorder()
    return sup._TickRollup(clock=clk, emit=rec), clk, rec


# ── Window emission ───────────────────────────────────────────────────

def test_one_emit_per_window():
    r, clk, rec = _rollup()
    for _ in range(59):            # ticks at t+1..t+59: still inside window
        clk.t += 1
        r.add(_stats())
    assert rec.calls == []
    clk.t += 1                     # t+60: window closes
    r.add(_stats())
    assert len(rec.calls) == 1
    assert rec.calls[0][0] == "SupervisorTick"
    assert rec.calls[0][2]["ticks"] == 60
    for _ in range(59):
        clk.t += 1
        r.add(_stats())
    assert len(rec.calls) == 1     # second window not yet closed
    clk.t += 1
    r.add(_stats())
    assert len(rec.calls) == 2
    assert rec.calls[1][2]["ticks"] == 60


def test_idle_windows_emit():
    r, clk, rec = _rollup()
    clk.t += 60
    r.add(_stats())                # fully idle tick: no queue, no workers
    assert len(rec.calls) == 1
    p = rec.calls[0][2]
    assert p["queue_depth_max"] == 0 and p["active_workers_max"] == 0
    assert p["ticks"] == 1


@_with_test_env
def test_aggregates():
    r, clk, rec = _rollup()
    r.add(_stats(duration_ms=50, queue_depth=7, active_workers=3,
                 oldest_pending_age_s=40, reconcile_ms=9, reap_ms=2,
                 dispatch_ms=30, tasks_checked=4, tasks_claimed=2,
                 waiting=5, future_gen=1, ready=2, dep_polls=1,
                 evicted_blocked=2, stale_unlinked=1))
    r.add(None)                    # failed tick
    clk.t += 60
    r.add(_stats(duration_ms=20, queue_depth=2, active_workers=5, max_workers=16,
                 reconcile_ms=3, reap_ms=8, dispatch_ms=5, tasks_checked=3,
                 tasks_claimed=1, evicted_unclaimable=4, stale_unlinked=2,
                 waiting=3, future_gen=2, ready=1, dep_polls=1))
    assert len(rec.calls) == 1
    event, dur, p = rec.calls[0]
    assert dur == 50               # slowest tick
    assert p["ticks"] == 3 and p["tick_errors"] == 1
    assert p["queue_depth_max"] == 7 and p["queue_depth_last"] == 2
    assert p["active_workers_max"] == 5 and p["active_workers_last"] == 5
    assert p["max_workers"] == 16
    assert p["oldest_pending_age_s_max"] == 40
    assert p["reconcile_ms_max"] == 9 and p["reap_ms_max"] == 8
    assert p["dispatch_ms_max"] == 30
    assert p["tasks_checked_sum"] == 7 and p["tasks_claimed_sum"] == 3
    assert "tasks_checked" not in p and "tasks_claimed" not in p
    assert "status" not in p       # only some ticks failed → not an error window
    assert "evicted_soft" not in p           # no soft eviction
    assert p["waiting_max"] == 5 and p["future_gen_max"] == 2   # gauges: max
    assert "waiting" not in p and "future_gen" not in p
    assert p["ready"] == 3 and p["dep_polls"] == 2              # sums
    assert p["evicted_blocked"] == 2
    assert p["evicted_unclaimable"] == 4 and p["stale_unlinked"] == 3
    assert "tasks_evicted" not in p
    assert p["partition"] == sup._dispatch_root().name


def test_window_resets_after_emit():
    r, clk, rec = _rollup()
    clk.t += 60
    r.add(_stats(queue_depth=9, tasks_checked=5))
    r.add(_stats(queue_depth=1, tasks_checked=1))
    r.flush()
    p = rec.calls[1][2]
    assert p["ticks"] == 1 and p["queue_depth_max"] == 1 and p["tasks_checked_sum"] == 1


def test_flush_partial_and_empty():
    r, clk, rec = _rollup()
    r.flush()
    assert rec.calls == []         # nothing accumulated → no emit
    r.add(_stats())
    r.flush()                      # partial window (run-once / exit)
    assert len(rec.calls) == 1 and rec.calls[0][2]["ticks"] == 1


def test_emit_failure_never_raises():
    def boom(*a, **k):
        raise RuntimeError("telemetry down")
    r = sup._TickRollup(clock=FakeClock(), emit=boom)
    r.add(_stats())
    r.flush()                      # must not raise
    r.add({"queue_depth": "garbage"})  # bad stats must not raise either


def test_all_ticks_failed_is_error():
    r, clk, rec = _rollup()
    r.add(None)
    r.add(None)
    r.flush()
    p = rec.calls[0][2]
    assert p["ticks"] == 2 and p["tick_errors"] == 2
    assert p["status"] == "error" and p["error_type"] == "other"
    assert p["queue_depth_last"] is None and p["active_workers_last"] is None


def test_last_tick_failed_nulls_last():
    r, clk, rec = _rollup()
    r.add(_stats(queue_depth=4, active_workers=2))
    r.add(None)
    r.flush()
    p = rec.calls[0][2]
    assert "status" not in p
    assert p["queue_depth_last"] is None and p["active_workers_last"] is None
    assert p["queue_depth_max"] == 4
    # A recovered final tick restores *_last.
    r.add(None)
    r.add(_stats(queue_depth=1, active_workers=1))
    r.flush()
    p = rec.calls[1][2]
    assert p["queue_depth_last"] == 1 and p["active_workers_last"] == 1


@contextlib.contextmanager
def _shutdown_flag_reset():
    sup._shutdown_requested = False
    try:
        yield
    finally:
        sup._shutdown_requested = False


def test_sigterm_handler_only_sets_flag():
    with _shutdown_flag_reset():
        assert sup._sigterm_handler(signal.SIGTERM, None) is None   # no raise
        assert sup._shutdown_requested is True
        sup._sigterm_handler(signal.SIGTERM, None)   # second one: still no raise
        assert sup._shutdown_requested is True


def _run_loop_with(monkey_tick, run_once):
    """Drive run_loop in-process with a stubbed tick and recording rollup."""
    rec = Recorder()
    orig_tick, orig_telem, orig_sleep = sup.tick, sup._telem, sup.time.sleep
    orig_sig = signal.getsignal(signal.SIGTERM)
    orig_hup = signal.getsignal(signal.SIGHUP)
    orig_usr1 = signal.getsignal(signal.SIGUSR1)
    if orig_hup is signal.SIG_IGN and not getattr(_run_loop_with, "keep_ign", False):
        signal.signal(signal.SIGHUP, signal.SIG_DFL)   # e.g. a nohup'd CI worker
    sup.tick = monkey_tick
    sup._telem = rec
    sup.time.sleep = lambda s: None

    class A:
        max_workers = 2
        worker_agent = "x"
        worker_options = ""
        worker_mode = "kiro"
    A.run_once = run_once
    exc = None
    sup._shutdown_requested = False
    try:
        sup.run_loop(A)
    except SystemExit as e:
        exc = e
    finally:
        sup.tick, sup._telem, sup.time.sleep = orig_tick, orig_telem, orig_sleep
        signal.signal(signal.SIGTERM, orig_sig)
        signal.signal(signal.SIGHUP, orig_hup)
        signal.signal(signal.SIGUSR1, orig_usr1)
        sup._shutdown_requested = False
        sup._reexec_requested = False
        sup._shutdown_signum = signal.SIGTERM
    return rec, exc


def _moved(start, head):
    """The readiness rule as a pure HEAD move (an installed fast-forward)."""
    return bool(head) and head != start


def _run_loop_with_heads(heads, execve=None, max_ticks=8, log=None, ready=_moved, on_tick=None):
    """run_loop with a scripted ``_checkout_head`` (start read first, then
    one read per tick boundary), ``_code_update_ready`` = *ready* (None: the
    real one) and a recorded ``os.execve``.
    @returns (ticks, execve calls, SystemExit or None)"""
    scripted = iter(heads or ())
    last = {"h": ""}
    ticks = []
    calls = []

    def head():
        last["h"] = next(scripted, last["h"])
        return last["h"]

    def tick(*a):
        ticks.append(1)
        if on_tick is not None:
            on_tick(len(ticks))
        if len(ticks) >= max_ticks:   # hard stop: a regression fails, not hangs
            sup._shutdown_requested = True
        return _stats()

    def record_execve(path, argv, env):
        calls.append((path, list(argv), dict(env)))
        if execve is not None:
            execve(path, argv, env)

    orig = sup._checkout_head, sup.CODE_CHECK_EVERY_S, sup._log, sup._code_update_ready
    if heads is not None:
        sup._checkout_head = head
    sup.CODE_CHECK_EVERY_S = 0.0
    if ready is not None:
        sup._code_update_ready = ready
    if log is not None:
        sup._log = log
    try:
        with mock.patch.object(sup.os, "execve", record_execve):
            _rec, exc = _run_loop_with(tick, run_once=False)
    finally:
        sup._checkout_head, sup.CODE_CHECK_EVERY_S, sup._log, sup._code_update_ready = orig
    return ticks, calls, exc


def _lock_is_free() -> bool:
    import fcntl
    fd = os.open(str(sup._dispatch_root() / "supervisor.lock"), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


A, B = "a" * 40, "b" * 40


@_with_test_env
def test_loop_reexecs_when_the_checkout_head_moves():
    """After an update the supervisor kept running the code it imported while
    starting new worker-loops. Exiting instead left hosts with no cron
    keepalive (macOS, cron-less Linux) with no supervisor at all. It re-execs
    itself, same argv and env, at the tick boundary once two consecutive
    checks read the same moved HEAD."""
    ticks, calls, exc = _run_loop_with_heads([A, A, B, B])
    assert exc is None
    assert len(ticks) == 2, ticks    # A (tick), B seen (tick), B confirmed: re-exec
    assert calls == [(sup.sys.executable,
                      [sup.sys.executable, "-I", "-c", sup._EXEC_TRAMPOLINE,
                       sup.sys.executable, sup._REAL, *sup.sys.argv[1:]],
                      dict(os.environ))]
    assert _lock_is_free()           # the new image can take the partition lock


@_with_test_env
def test_loop_does_not_reexec_while_head_flaps():
    """Mid-update (or a hand checkout back and forth) HEAD reads differently on
    consecutive checks: no restart until it reads the same moved HEAD twice."""
    ticks, calls, exc = _run_loop_with_heads([A, B, A, B, A, B, A, B, A], max_ticks=8)
    assert calls == []
    assert len(ticks) == 8
    assert isinstance(exc, SystemExit) and exc.code == 128 + signal.SIGTERM  # the hard stop


@_with_test_env
def test_loop_exits_cleanly_when_the_reexec_fails():
    """A failed exec (venv mid-rebuild) falls back to a clean exit, as before,
    so a keepalive or the app relaunches it."""
    logged = []

    def boom(path, argv, env):
        raise FileNotFoundError(2, "No such file or directory")

    ticks, calls, exc = _run_loop_with_heads(
        [A, B, B], execve=boom, log=lambda ev, task_id="", **kw: logged.append((ev, kw)))
    assert len(calls) == 1
    assert exc is None    # status 0, not the SIGTERM exit
    assert [ev for ev, _ in logged][-2:] == ["reexec_code_changed", "exit_code_changed"], logged
    assert _lock_is_free()


@_with_test_env
def test_meta_records_the_head_it_started_on():
    """The KiroCrew app compares supervisor.meta's ``head`` with the checkout
    HEAD: the version string alone does not change between two commits."""
    import json
    _run_loop_with_heads([A], max_ticks=1)
    meta = json.loads((sup._dispatch_root() / "supervisor.meta").read_text())
    assert meta["head"] == A
    assert meta["reexec"] == 1   # update apply signals SIGUSR1 only to these
    _run_loop_with(lambda *a: _stats(), run_once=True)   # run-once reads no HEAD
    meta = json.loads((sup._dispatch_root() / "supervisor.meta").read_text())
    assert meta["head"] == ""


@_with_test_env
def test_sigterm_during_the_reexec_teardown_wins():
    """The app's restart SIGTERMs the supervisor; if that lands after the HEAD
    check chose to re-exec, the process exits instead of coming back."""
    def log(ev, task_id="", **kw):
        if ev == "reexec_code_changed":
            sup._shutdown_requested = True   # as the handler would

    ticks, calls, exc = _run_loop_with_heads([A, B, B], log=log)
    assert calls == []
    assert isinstance(exc, SystemExit) and exc.code == 128 + signal.SIGTERM


@_with_test_env
def test_stop_signals_are_blocked_from_the_last_check_to_the_exec():
    """A SIGTERM between the teardown's check and execve ran the old image's
    handler and was lost with it, so a stopped supervisor came back on the
    new code. They are blocked over that
    window (a blocked signal stays pending across exec) and unblocked again
    when the exec fails."""
    masks = []

    def execve(path, argv, env):
        masks.append(signal.pthread_sigmask(signal.SIG_BLOCK, []))

    ticks, calls, exc = _run_loop_with_heads([A, B, B], execve=execve)
    assert len(calls) == 1 and exc is None
    assert {signal.SIGTERM, signal.SIGHUP} <= masks[0], masks
    assert not {signal.SIGTERM, signal.SIGHUP} & signal.pthread_sigmask(signal.SIG_BLOCK, [])


def _trampoline_run(tmp_path, pending: bool):
    """Exec _EXEC_TRAMPOLINE from a process with SIGTERM blocked (and pending
    when *pending*) onto a script that records its own signal mask."""
    marker = tmp_path / "target-ran"
    target = tmp_path / "target.py"
    target.write_text("import signal, sys\n"
                      "open(sys.argv[1], 'w').write(repr(sorted(signal.pthread_sigmask(signal.SIG_BLOCK, []))))\n")
    code = ("import os, signal, sys\n"
            "signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGTERM, signal.SIGHUP))\n"
            f"{'os.kill(os.getpid(), signal.SIGTERM)' if pending else 'pass'}\n"
            "os.execve(sys.executable, [sys.executable, '-I', '-c', sys.argv[1], sys.executable, *sys.argv[2:]],"
            " dict(os.environ))\n")
    r = subprocess.run([sys.executable, "-c", code, sup._EXEC_TRAMPOLINE, str(target), str(marker)],
                       capture_output=True, text=True, timeout=60)
    return r, marker


def test_a_stop_signal_pending_across_the_exec_ends_the_process(tmp_path):
    """The pending SIGTERM is delivered before the new image runs: the
    process ends by it and the target never starts."""
    r, marker = _trampoline_run(tmp_path, pending=True)
    assert r.returncode == -signal.SIGTERM, (r.returncode, r.stderr)
    assert not marker.exists()


def test_the_new_image_starts_with_the_stop_signals_unblocked(tmp_path):
    """With nothing pending the target runs, and its mask is clean (an
    older tree after a rollback could not unblock them itself)."""
    r, marker = _trampoline_run(tmp_path, pending=False)
    assert r.returncode == 0, r.stderr
    assert marker.read_text() == "[]"


@_with_test_env
def test_sigusr1_reexecs_on_the_same_head_and_survives_a_second_one():
    """An updater signals the supervisor to
    restart in place rather than stopping it and assuming a keepalive. The
    signal re-execs whatever HEAD reads; SIGUSR1 is ignored across the exec,
    so a second one before the new image's handler cannot kill it."""
    dispositions = []

    def execve(path, argv, env):
        dispositions.append(signal.getsignal(signal.SIGUSR1))

    ticks, calls, exc = _run_loop_with_heads(
        [A], execve=execve, on_tick=lambda n: n == 2 and os.kill(os.getpid(), signal.SIGUSR1))
    assert exc is None and len(ticks) == 2 and len(calls) == 1
    assert dispositions == [signal.SIG_IGN]


def _git_repo(tmp_path):
    """A real repo at commit A. @returns (repo, git, head)"""
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git is not installed")  # minimal build images ship none
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x",
                               "-c", "commit.gpgsign=false", *a],
                              check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    (repo / "f").write_text("a")
    git("add", "f")
    git("commit", "-qm", "A")
    return repo, git, lambda: git("rev-parse", "HEAD")


@contextlib.contextmanager
def _code_root(repo, prefix):
    saved = sup._CODE_ROOT, sup._INSTALL_PREFIX
    sup._CODE_ROOT, sup._INSTALL_PREFIX = str(repo), str(prefix)
    try:
        yield
    finally:
        sup._CODE_ROOT, sup._INSTALL_PREFIX = saved


def _stamp(prefix, head):
    (prefix / sup.INSTALLED_HEAD_STAMP).write_text(head + "\n")


def test_only_an_installed_fast_forward_is_an_update(tmp_path):
    """A developer's commit, rebase or bisect in the checkout the
    supervisor runs from must not restart it (churn, and a bisect can land on
    a tree that does not start). Only a fast-forward of the start commit that
    an update installed (the stamp names it) is one."""
    repo, git, head = _git_repo(tmp_path)
    prefix = tmp_path / "venv"
    prefix.mkdir()
    a = head()
    with _code_root(repo, prefix):
        (repo / "f").write_text("b")
        git("commit", "-qam", "B")          # a developer's commit: a descendant
        b = head()
        assert not sup._code_update_ready(a, b)          # no update installed it
        _stamp(prefix, a)
        assert not sup._code_update_ready(a, b)          # the stamp names another commit
        _stamp(prefix, b)
        assert sup._code_update_ready(a, b)              # update apply / app Update code
        git("commit", "-q", "--amend", "-m", "B'")      # a rebase rewrites B
        b2 = head()
        _stamp(prefix, b2)
        assert not sup._code_update_ready(b, b2)         # not a fast-forward of B
        git("checkout", "-q", a)                         # a bisect step back
        _stamp(prefix, a)
        assert not sup._code_update_ready(b, a)
        assert not sup._code_update_ready(a, a)          # unmoved
        assert not sup._code_update_ready(a, "")         # unknown


def test_the_checkout_venv_stamp_counts_when_the_process_runs_another_venv(tmp_path):
    """A supervisor running on an interpreter outside the checkout's venv
    reads that interpreter's stamp, while `update apply` of its checkout
    stamps ``<checkout>/.venv``: the watcher never fired. The checkout's own
    venv stamp counts too."""
    repo, git, head = _git_repo(tmp_path)
    other = tmp_path / "home-venv"
    other.mkdir()
    a = head()
    with _code_root(repo, other):
        (repo / "f").write_text("b")
        git("commit", "-qam", "B")
        b = head()
        assert not sup._code_update_ready(a, b)
        (repo / ".venv").mkdir()
        _stamp(repo / ".venv", b)
        assert sup._code_update_ready(a, b)
        assert sup._installed_head() == ""   # the venv it runs on has none


def test_installed_head_rejects_junk(tmp_path):
    with _code_root(tmp_path, tmp_path):
        assert sup._installed_head() == ""
        (tmp_path / sup.INSTALLED_HEAD_STAMP).write_text("not a sha\n")
        assert sup._installed_head() == ""
        _stamp(tmp_path, A)
        assert sup._installed_head() == A


@_with_test_env
def test_loop_does_not_reexec_on_dev_commits_rebases_or_bisects(tmp_path):
    """The loop with the real readiness rule and real git: commits, an amend
    and a checkout of an older commit under it never re-exec it; an update
    that installs a fast-forward does."""
    repo, git, head = _git_repo(tmp_path)
    prefix = tmp_path / "venv"
    prefix.mkdir()
    a = head()

    def dev(n):
        if n == 1:
            (repo / "f").write_text("b")
            git("commit", "-qam", "B")
        elif n == 3:
            git("commit", "-q", "--amend", "-m", "B'")
        elif n == 5:
            git("checkout", "-q", a)
            git("checkout", "-q", "-")

    with _code_root(repo, prefix):
        ticks, calls, exc = _run_loop_with_heads(None, ready=None, on_tick=dev, max_ticks=7)
        assert calls == [] and len(ticks) == 7
        b = head()
        git("checkout", "-q", a)    # start the next run on A

        def ff(n):
            if n == 1:
                git("merge", "-q", "--ff-only", b)
                _stamp(prefix, b)

        _, calls, exc = _run_loop_with_heads(None, ready=None, on_tick=ff, max_ticks=6)
        assert len(calls) == 1 and exc is None


@_with_test_env
def test_loop_keeps_running_when_head_is_unknown():
    ticks = []

    def tick(*a):
        ticks.append(1)
        if len(ticks) >= 3:
            sup._shutdown_requested = True
        return _stats()

    orig_head, orig_every = sup._checkout_head, sup.CODE_CHECK_EVERY_S
    sup._checkout_head = lambda: ""
    sup.CODE_CHECK_EVERY_S = 0.0
    try:
        _run_loop_with(tick, run_once=False)
    finally:
        sup._checkout_head, sup.CODE_CHECK_EVERY_S = orig_head, orig_every
    assert len(ticks) == 3


@_with_test_env
def test_flush_on_run_once():
    rec, exc = _run_loop_with(lambda *a: _stats(queue_depth=3), run_once=True)
    assert exc is None
    ticks = [c for c in rec.calls if c[0] == "SupervisorTick"]
    assert len(ticks) == 1 and ticks[0][2]["ticks"] == 1
    assert ticks[0][2]["queue_depth_last"] == 3


@_with_test_env
def test_flush_on_sigterm():
    n = {"i": 0}

    def t(*a):
        n["i"] += 1
        if n["i"] == 3:
            assert signal.getsignal(signal.SIGTERM) is sup._sigterm_handler
            os.kill(os.getpid(), signal.SIGTERM)   # handler only sets the flag
        return _stats()
    rec, exc = _run_loop_with(t, run_once=False)
    assert isinstance(exc, SystemExit) and exc.code == 128 + signal.SIGTERM
    assert n["i"] == 3                 # loop broke at the top of iteration 4
    ticks = [c for c in rec.calls if c[0] == "SupervisorTick"]
    assert len(ticks) == 1
    assert ticks[0][2]["ticks"] == 3   # the in-flight tick completes and is counted


@_with_test_env
def test_flush_on_sighup():
    n = {"i": 0}

    def t(*a):
        n["i"] += 1
        if n["i"] == 2:
            os.kill(os.getpid(), signal.SIGHUP)
        return _stats()
    logged = []
    saved_log = sup._log
    sup._log = lambda ev, task_id="", **kw: logged.append((ev, kw))
    try:
        rec, exc = _run_loop_with(t, run_once=False)
    finally:
        sup._log = saved_log
    assert isinstance(exc, SystemExit) and exc.code == 128 + signal.SIGHUP
    assert ("exit_sigterm", {"signal": int(signal.SIGHUP)}) in logged, logged
    assert sup._shutdown_signum == signal.SIGTERM   # reset by the helper
    ticks = [c for c in rec.calls if c[0] == "SupervisorTick"]
    assert len(ticks) == 1 and ticks[0][2]["ticks"] == 2


@_with_test_env
def test_dispatch_without_pending_dir_returns_counts_dict():
    root = sup._dispatch_root()
    assert str(root).startswith(_TMP)
    import shutil
    shutil.rmtree(root / "pending", ignore_errors=True)
    checked, claimed, counts = sup.phase_dispatch(1, "x", "", "kiro")
    assert (checked, claimed) == (0, 0)
    assert counts == sup._new_dispatch_counts()


@_with_test_env
def test_tick_skips_later_phases_after_shutdown_request():
    """A shutdown flagged during reconcile skips reap and reap_staging."""
    called = []
    saved = (sup.phase_reconcile, sup.phase_reap_staging, sup.phase_reap,
             sup.phase_dispatch)

    def reconcile():
        called.append("reconcile")
        sup._shutdown_requested = True
    sup.phase_reconcile = reconcile
    sup.phase_reap_staging = lambda: called.append("staging")
    sup.phase_reap = lambda: called.append("reap")
    sup.phase_dispatch = lambda *a: (called.append("dispatch") or (0, 0, {}))
    assert str(sup._dispatch_root()).startswith(_TMP)
    sup._ensure_dirs()
    try:
        with _shutdown_flag_reset():
            sup.tick(1, "x", "", "kiro")
    finally:
        (sup.phase_reconcile, sup.phase_reap_staging, sup.phase_reap,
         sup.phase_dispatch) = saved
    assert "staging" not in called and "reap" not in called, called


def _seed_active(n):
    root = sup._dispatch_root()
    assert str(root).startswith(_TMP), root
    sup._ensure_dirs()
    for d in ("active", "pids"):
        for f in (root / d).iterdir():
            f.unlink()
    iris = [f"task/T-{0xa0000000 + i:08x}" for i in range(n)]
    for iri in iris:
        (root / "active" / sup.encode_task_iri(iri)).touch()
    return root, iris


@_with_test_env
def test_reconcile_and_reap_stop_between_files_on_shutdown():
    """The flag set during the first file's graph call stops the loop."""
    for phase in (sup.phase_reconcile, sup.phase_reap):
        root, iris = _seed_active(3)
        seen, updates = [], []
        saved = (sup._get_task_state, sup.TaskUpdate, sup.find_pid)

        def status(iri):
            seen.append(iri)
            sup._shutdown_requested = True
            return sup.STATUS_ACTIVE, 0
        sup._get_task_state = status
        sup.TaskUpdate = lambda *a, **kw: updates.append((a, kw)) or "{}"
        sup.find_pid = lambda *a, **kw: None
        try:
            with _shutdown_flag_reset():
                phase()
        finally:
            sup._get_task_state, sup.TaskUpdate, sup.find_pid = saved
            for f in (root / "active").iterdir():
                f.unlink()
        assert len(seen) == 1, (phase.__name__, seen)
        # reconcile only reads; reap marks the one pid-less active task failed
        assert len(updates) == (1 if phase is sup.phase_reap else 0), (phase.__name__, updates)


@_with_test_env
def test_sighup_ignored_under_nohup_is_kept():
    assert str(sup._dispatch_root()).startswith(_TMP)
    orig = signal.getsignal(signal.SIGHUP)
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        seen = {}

        def t(*a):
            seen["h"] = signal.getsignal(signal.SIGHUP)
            return _stats()
        _run_loop_with.keep_ign = True
        try:
            _run_loop_with(t, run_once=True)
        finally:
            _run_loop_with.keep_ign = False
        assert seen["h"] is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, orig)


@_with_test_env
def test_ensure_running_forwards_path_overrides():
    captured = {}
    saved_popen = sup.subprocess.Popen
    sup.subprocess.Popen = lambda cmd, **kw: captured.update(kw)

    class A:
        max_workers = 1
        worker_agent = "x"
        worker_options = ""
        worker_mode = "kiro"
        allow_local = False
    over = {k: os.path.join(_TMP, "fwd", k) for k in sup._FORK_PATH_ENV}
    try:
        with mock.patch.dict(os.environ, {**over, "AWS_SECRET_ACCESS_KEY": "not-forwarded"}):
            assert str(sup._dispatch_root()).startswith(_TMP)
            sup._ensure_running(A)
    finally:
        sup.subprocess.Popen = saved_popen
    env = captured["env"]
    for k in ("NEPTUNE_MEMORY_HOME", "NEPTUNE_MEMORY_TELEMETRY_DIR",
              "NEPTUNE_MEMORY_AUDIT_DIR", "NEPTUNE_MEMORY_EPISODE_DIR",
              "NEPTUNE_MEMORY_SUPERVISOR_LOG", "NEPTUNE_MEMORY_WORKER_METRICS",
              "NEPTUNE_MEMORY_TOOL_EVENTS_DIR", "NEPTUNE_MEMORY_USER_LOGIN"):
        assert env.get(k) == over[k], k
    assert "AWS_SECRET_ACCESS_KEY" not in env


@_with_test_env
def test_second_sigterm_during_flush_does_not_abort():
    """A SIGTERM arriving inside flush() must not interrupt the emit."""
    n = {"i": 0}

    def t(*a):
        n["i"] += 1
        if n["i"] == 1:
            os.kill(os.getpid(), signal.SIGTERM)
        return _stats()
    emitted = []

    def rec(event, duration_ms=0, **props):
        os.kill(os.getpid(), signal.SIGTERM)   # second SIGTERM mid-emit
        emitted.append(props)
    orig_tick, orig_telem, orig_sleep = sup.tick, sup._telem, sup.time.sleep
    orig_sig = signal.getsignal(signal.SIGTERM)
    sup.tick, sup._telem, sup.time.sleep = t, rec, (lambda s: None)

    class A:
        max_workers = 2
        worker_agent = "x"
        worker_options = ""
        worker_mode = "kiro"
        run_once = False
    sup._shutdown_requested = False
    try:
        try:
            sup.run_loop(A)
        except SystemExit as e:
            assert e.code == 128 + signal.SIGTERM
        else:
            raise AssertionError("run_loop did not exit after SIGTERM")
    finally:
        sup.tick, sup._telem, sup.time.sleep = orig_tick, orig_telem, orig_sleep
        signal.signal(signal.SIGTERM, orig_sig)
        sup._shutdown_requested = False
    assert len(emitted) == 1 and emitted[0]["ticks"] == 1
    # Lock was closed in finally: a fresh LOCK_NB acquire succeeds.
    import fcntl
    fd = os.open(str(sup._dispatch_root() / "supervisor.lock"), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


@_with_test_env
def test_flush_on_error_exit():
    def t(*a):
        raise RuntimeError("graph down")
    rec, exc = _run_loop_with(t, run_once=False)
    assert isinstance(exc, SystemExit) and exc.code == 1
    ticks = [c for c in rec.calls if c[0] == "SupervisorTick"]
    assert len(ticks) == 1
    assert ticks[0][2]["ticks"] == 60 and ticks[0][2]["tick_errors"] == 60
    assert ticks[0][2]["status"] == "error" and ticks[0][2]["error_type"] == "other"
    assert ticks[0][2]["queue_depth_last"] is None


# ── phase_dispatch counters ───────────────────────────────────────────

@_with_test_env
def _dispatch_with(claim_results, statuses, failed_deps=None, pid=None,
                   gens=None, snapshot=None, poll_error=False, task_update=None,
                   block_ok=True, active_files=()):
    """Run phase_dispatch over one pending file per claim result.

    gens: per-file generation (default 0, the legacy bare name).
    snapshot: {iri: (status, gen, unfinished, failed_deps)} returned by the
    dependency poll; default = every task backlog at the file's generation
    with deps final, except failed_deps entries (unfinished, failed).
    Decorated so every caller is isolated: this helper unlinks queue
    files, and must never resolve the real dispatch root.
    Returns (iris, (checked, claimed, counts)); claims are recorded in
    _dispatch_with.claims and TaskUpdate calls in _dispatch_with.updates.
    """
    root = sup._dispatch_root()
    assert str(root).startswith(_TMP), f"refusing to touch non-test dispatch root {root}"
    sup._ensure_dirs()
    for d in ("pending", "active"):
        for f in (root / d).iterdir():
            f.unlink()
    for a_iri, a_gen in active_files:
        (root / "active" / _entry_name(a_iri, a_gen)).touch()
    iris = [f"task/T-{i:08x}" for i in range(len(claim_results))]
    gens = gens or [0] * len(iris)
    for iri, g in zip(iris, gens):
        (root / "pending" / _entry_name(iri, g)).touch()
    results = dict(zip(iris, claim_results))
    if snapshot is None:
        snapshot = {iri: (sup.STATUS_BACKLOG, g, len((failed_deps or {}).get(iri, [])),
                          list((failed_deps or {}).get(iri, [])))
                    for iri, g in zip(iris, gens)}
    _dispatch_with.claims, _dispatch_with.updates = [], []

    def _claim(task_id, gen=None, **_k):  # USI: named_session_id, mode
        _dispatch_with.claims.append((task_id, gen))
        return results[task_id]

    def _poll(ids):
        if poll_error:
            raise RuntimeError("graph down")
        return {i: snapshot[i] for i in ids if i in snapshot}

    saved = (sup.Claim, sup.TaskUpdate, sup._get_task_state, sup._dep_poll,
             sup.find_pid, sup._launch_worker, sup._get_task_assignment,
             sup._block_backlog)
    # Anonymous tasks: a failed assignment read now fails closed (r16), so
    # the helper states "unassigned" explicitly instead of relying on it.
    sup._get_task_assignment = lambda iri: None
    sup.Claim = _claim
    sup.TaskUpdate = task_update or (lambda **k: _dispatch_with.updates.append(k) or "{}")
    # The backlog-only block CAS is recorded like a TaskUpdate(blocked);
    # block_ok=False simulates a CAS miss (the task left backlog).
    sup._block_backlog = lambda iri, outcome: (
        sup.TaskUpdate(task_id=iri, status="blocked", outcome=outcome) and block_ok)
    sup._get_task_state = lambda iri: ((None, 0) if iri in statuses and statuses[iri] is None
                                       else (statuses.get(iri, sup.STATUS_ACTIVE),
                                             snapshot.get(iri, (None, 0))[1]))
    sup._dep_poll = _poll
    sup.find_pid = lambda iri: pid
    sup._launch_worker = lambda *a, **_k: 99999999  # USI: session_id
    sup._dep_polled, sup._dep_snapshot = set(), {}
    sup._dep_poll_age = sup.DEP_POLL_TICKS
    try:
        checked, claimed, counts = sup.phase_dispatch(8, "x", "", "strands")
        # Wall-clock timings are not part of the decision under test.
        for k in ("scan_ms", "dep_poll_ms"):
            counts[k] = 0
        return iris, (checked, claimed, counts)
    finally:
        (sup.Claim, sup.TaskUpdate, sup._get_task_state, sup._dep_poll,
         sup.find_pid, sup._launch_worker, sup._get_task_assignment,
         sup._block_backlog) = saved
        _dispatch_with.left = sorted(f.name for f in (root / "pending").iterdir())
        for d in ("pending", "active", "pids"):
            p = root / d
            if p.exists():
                for f in p.iterdir():
                    f.unlink()


def _zero(**kw):
    c = {k: 0 for k in sup._DISPATCH_COUNT_KEYS}
    c.update(kw)
    return c


def test_dispatch_eviction_counters():
    """No soft eviction: a waiting task's file stays; a failed
    dependency blocks the task and drops its file; an unclaimable one drops."""
    iris = [f"task/T-{i:08x}" for i in range(3)]
    snap = {iris[0]: (sup.STATUS_BACKLOG, 0, 1, []),
            iris[1]: (sup.STATUS_BACKLOG, 0, 1, ["task/T-00008024"]),
            iris[2]: (sup.STATUS_BACKLOG, 0, 0, [])}
    _, (checked, claimed, counts) = _dispatch_with(
        ['{"error": "deps_unsatisfied"}', '{"error": "deps_unsatisfied"}',
         '{"error": "not_found"}'],
        statuses={}, snapshot=snap)
    assert checked == 1 and claimed == 0          # only the ready one is claimed
    assert counts == _zero(waiting=1, evicted_blocked=1, evicted_unclaimable=1,
                           ready=1, dep_polls=1)
    assert _dispatch_with.left == [_entry_name(iris[0])]   # waiting file kept
    assert _dispatch_with.updates[0]["status"] == "blocked"


def test_dispatch_stale_unlinked_counters():
    iris = [f"task/T-{i:08x}" for i in range(3)]
    # 0: an older generation (stale_gen)
    # 1: already_claimed + moved away from active
    # 2: Claim ok but cancelled before accept (cancel race)
    statuses = {iris[1]: sup.STATUS_DONE, iris[2]: sup.STATUS_SUPERSEDED}
    _, (checked, claimed, counts) = _dispatch_with(
        ['{"error": "stale_gen"}', '{"error": "already_claimed"}', '{"ok": true}'],
        statuses=statuses)
    assert checked == 3 and claimed == 1
    assert counts["dropped_stale_gen"] == 1      # the stale_gen file
    assert counts["stale_unlinked"] == 2         # moved-away + cancel race
    assert counts["evicted_blocked"] == counts["evicted_unclaimable"] == 0


def test_dispatch_waits_while_a_worker_of_the_task_has_a_pid():
    """One worker per task: a pending file whose task still has a pid file
    is left for a later tick, not claimed and not unlinked."""
    _, (checked, claimed, counts) = _dispatch_with(
        ['{"ok": true}'], statuses={}, pid=(1, "/nonexistent"))
    assert checked == 0 and claimed == 0
    assert counts["deferred_old_worker"] == 1
    assert sum(counts.values()) == counts["dep_polls"] + 1


def test_dispatch_clears_dead_pid_with_no_active_entry():
    """A dead worker's pid with no active/ entry would hold the task back
    forever (nothing else walks pids/). Dispatch removes exactly that pid
    and leaves the pending file for the next tick (DispatchGen_v1
    NoPidWedge)."""
    removed = []
    saved_alive, saved_unlink = sup._worker_alive, sup.unlink_pid
    sup._worker_alive = lambda pid, path: False
    sup.unlink_pid = lambda iri, pid=None: removed.append((iri, pid)) or True
    try:
        iris, (checked, claimed, counts) = _dispatch_with(
            ['{"ok": true}'], statuses={}, pid=(424242, "/nonexistent"))
    finally:
        sup._worker_alive, sup.unlink_pid = saved_alive, saved_unlink
    assert checked == 0 and claimed == 0
    assert counts["dead_pid_cleared"] == 1
    assert removed == [(iris[0], 424242)]     # pid-matched, not task-wide


@_with_test_env
def test_dispatch_stops_after_launch_on_sigterm():
    """SIGTERM during a launch: phase_dispatch stops before the next file."""
    orig = sup.create_pid

    def create_pid(iri, pid):
        orig(iri, pid)
        sup._shutdown_requested = True    # as if SIGTERM arrived mid-launch
    with _shutdown_flag_reset():
        sup.create_pid = create_pid
        try:
            _, (checked, claimed, _c) = _dispatch_with(
                ['{"ok": true}', '{"ok": true}', '{"ok": true}'], statuses={})
        finally:
            sup.create_pid = orig
    assert checked == 1 and claimed == 1


@_with_test_env
def test_ensure_running_allowlists_agent_name():
    """NEPTUNE_MEMORY_AGENT_NAME survives the --ensure-running fork env."""
    captured = {}

    class P:
        pid = 1

    def fake_popen(cmd, **kw):
        captured.update(kw.get("env") or {})
        return P()
    with mock.patch.dict(os.environ, {"NEPTUNE_MEMORY_AGENT_NAME": "NeptuneMemory",
                                      "AWS_SECRET_ACCESS_KEY": "x"}), \
            mock.patch.object(sup.subprocess, "Popen", fake_popen):
        class A:
            max_workers = 1
            worker_agent = "x"
            worker_options = ""
            worker_mode = "kiro"
            allow_local = False
        try:
            sup._ensure_running(A)
        except SystemExit:
            pass
    assert captured, "_ensure_running did not fork (peer holds the lock?)"
    assert captured.get("NEPTUNE_MEMORY_AGENT_NAME") == "NeptuneMemory"
    assert "AWS_SECRET_ACCESS_KEY" not in captured


# ── F8 log override, F7 graph-id validation ───────────────────────────

def test_supervisor_log_override():
    assert str(sup._SUPERVISOR_LOG) == _TEST_ENV["NEPTUNE_MEMORY_SUPERVISOR_LOG"]
    sup._log("unit_test_probe")
    assert "unit_test_probe" in Path(sup._SUPERVISOR_LOG).read_text()


def _run_sup(gid):
    env = _test_env(NEPTUNE_GRAPH_ID=gid)
    return subprocess.run([sys.executable, _SUP_PATH, "--run-once"], env=env,
                          capture_output=True, text=True, timeout=60)


def test_startup_refuses_bad_graph_id():
    bad = "g-example001 NEPTUNE_MEMORY_AWS_PROFILE=neptune-memory "
    r = _run_sup(bad)
    assert r.returncode == 2, (r.returncode, r.stderr)
    assert "NEPTUNE_GRAPH_ID" in r.stderr and repr(bad) in r.stderr
    # No dispatch tree may be created for the malformed id.
    assert not any(" " in p.name for p in Path(_TMP).rglob("*"))


def test_validate_accepts_good_ids():
    old = os.environ.get("NEPTUNE_GRAPH_ID")
    try:
        for gid in ("local", "g-example001", "a.b_c-1"):
            os.environ["NEPTUNE_GRAPH_ID"] = gid
            sup._validate_graph_id()   # must not exit
        for gid in ("g-x y", "g;rm", "a=b", "g\n", ".", "..", "a..b", "..."):
            os.environ["NEPTUNE_GRAPH_ID"] = gid
            try:
                sup._validate_graph_id()
            except SystemExit as e:
                assert e.code == 2
            else:
                raise AssertionError(f"accepted bad id {gid!r}")
    finally:
        if old is None:
            os.environ.pop("NEPTUNE_GRAPH_ID", None)
        else:
            os.environ["NEPTUNE_GRAPH_ID"] = old




def _dead_pid() -> int:
    import subprocess
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def _reap_staging_case(slot_gen, task_gen, update=None):
    """One pre_break staging slot of a dead worker of generation slot_gen;
    the task is active at task_gen, with that generation's live worker's pid
    and active entry on disk. Returns (pids left, active entries left,
    TaskUpdate calls)."""
    root = sup._dispatch_root()
    assert str(root).startswith(_TMP), root
    sup._ensure_dirs()
    for d in ("active", "pids"):
        for f in (root / d).iterdir():
            f.unlink()
    from neptune_memory.dispatch import staging_slot_dir, entry_name
    iri = "task/T-00008003"
    (root / "active" / entry_name(iri, task_gen)).touch()
    if slot_gen != task_gen:
        (root / "active" / entry_name(iri, slot_gen)).touch()
    dead = _dead_pid()
    # Same generation: the pid file is the dead worker's own. Older slot: the
    # pid file belongs to the (live) current worker.
    owner = dead if slot_gen == task_gen else os.getpid()
    (root / "pids" / f"{sup.encode_task_iri(iri)}.{owner}").write_text("0")
    sd = staging_slot_dir(0)
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "info").write_text(
        f"WORKER_PID={dead}\nLABEL=x\nTASK_ID=T-00008003\n"
        f"GEN={slot_gen}\nPHASE=pre_break\n")
    updates = []
    saved = (sup._get_task_state, sup.TaskUpdate, sup._resolve_id)
    sup._get_task_state = lambda i: (sup.STATUS_ACTIVE, task_gen)
    sup.TaskUpdate = update or (lambda **k: updates.append(k) or "{}")
    sup._resolve_id = lambda t: "task/" + t
    try:
        sup.phase_reap_staging()
    finally:
        sup._get_task_state, sup.TaskUpdate, sup._resolve_id = saved
    left_pids = sorted(p.name for p in (root / "pids").iterdir())
    left_act = sorted(sup.split_entry(p.name)[1] for p in (root / "active").iterdir())
    for d in ("active", "pids"):
        for f in (root / d).iterdir():
            f.unlink()
    assert not sd.exists(), "slot must be released"
    return left_pids, left_act, updates


@_with_test_env
def test_reap_staging_dead_older_gen_leaves_current_worker_alone():
    """A dead gen-1 slot must not remove the gen-2 worker's pid or active
    entry, nor block the task (DispatchGen_v1 reapStagingBlind mutant)."""
    pids, act, updates = _reap_staging_case(slot_gen=1, task_gen=2)
    assert len(pids) == 1, "current worker's pid file must survive"
    assert act == [2], "only the dead generation's entry is removed"
    assert updates == []


@_with_test_env
def test_reap_staging_dead_current_gen_blocks_task():
    pids, act, updates = _reap_staging_case(slot_gen=2, task_gen=2)
    assert pids == [], "the dead worker's own pid file is removed"
    assert act == []
    assert [u["status"] for u in updates] == ["blocked"]


@_with_test_env
def test_already_claimed_relaunch_uses_the_entry_generation():
    """Crash after Claim, before rename: the next tick sees already_claimed
    and relaunches only if the task is active at THIS entry's generation,
    passing that generation on to the worker (GEN= in slot info)."""
    from neptune_memory.dispatch import entry_name
    root = sup._dispatch_root()
    assert str(root).startswith(_TMP), root
    sup._ensure_dirs()
    for d in ("pending", "active", "pids"):
        for f in (root / d).iterdir():
            f.unlink()
    iri = "task/T-00008020"
    for g in (1, 2):
        (root / "pending" / entry_name(iri, g)).touch()
    launched = []
    import neptune_memory.graph as _g
    saved = (sup.Claim, sup._get_task_state, sup.find_pid, sup._launch_worker,
             sup.create_pid, sup._get_task_assignment, _g._link_session_to_task,
             sup._dep_poll)
    sup.Claim = lambda task_id, gen=None, **_k: '{"error": "already_claimed"}'  # USI: named_session_id
    sup._get_task_state = lambda i: (sup.STATUS_ACTIVE, 2)
    sup._dep_poll = lambda ids: {i: (sup.STATUS_ACTIVE, 2, 0, []) for i in ids}
    sup._dep_polled, sup._dep_poll_age = set(), sup.DEP_POLL_TICKS
    sup.find_pid = lambda i: None
    sup._launch_worker = lambda iri_, agent, opts, mode, gen=0, **_k: launched.append(gen) or 99999999
    sup.create_pid = lambda i, p: None
    sup._get_task_assignment = lambda i: None  # anonymous (USI 3b lookup)
    # USI M2: the relaunch links its new run session first (fails closed).
    _g._link_session_to_task = lambda s, t: True
    _saved_resolve = sup._resolve_id
    sup._resolve_id = lambda i: i
    try:
        _checked, _claimed, counts = sup.phase_dispatch(8, "x", "", "strands")
    finally:
        sup._resolve_id = _saved_resolve
        (sup.Claim, sup._get_task_state, sup.find_pid, sup._launch_worker,
         sup.create_pid, sup._get_task_assignment, _g._link_session_to_task,
         sup._dep_poll) = saved
        left = sorted(p.name for p in (root / "active").iterdir())
        for d in ("pending", "active", "pids"):
            for f in (root / d).iterdir():
                f.unlink()
    assert launched == [2], launched
    assert left == [entry_name(iri, 2)], left
    assert counts["dropped_stale_gen"] == 1       # gen 1 dropped (poll: gen 2 is current)


@_with_test_env
def test_enqueue_capacity_counts_tasks_not_generations():
    """At MAX_PENDING tasks, a re-Submit of a task already queued still gets
    its new generation's file; only a NEW task is refused (ENOSPC)."""
    import errno
    import neptune_memory.dispatch as dq
    root = dq._ensure_dirs()
    assert str(root).startswith(_TMP), root
    for f in (root / "pending").iterdir():
        f.unlink()
    saved = dq.MAX_PENDING
    dq.MAX_PENDING = 1
    try:
        assert dq.enqueue("task/T-cap00001", 1)
        assert dq.enqueue("task/T-cap00001", 2), "re-Submit of a queued task refused"
        try:
            dq.enqueue("task/T-cap00002", 1)
            assert False, "a new task was admitted over capacity"
        except OSError as e:
            assert e.errno == errno.ENOSPC
    finally:
        dq.MAX_PENDING = saved
        for f in (root / "pending").iterdir():
            f.unlink()


@_with_test_env
def test_reap_staging_keeps_slot_when_blocking_fails():
    """If marking the task blocked fails, the slot is the only record left of
    the active task (pid and active entry are gone): keep it for a retry."""
    def boom(**k):
        raise RuntimeError("graph unavailable")
    from neptune_memory.dispatch import staging_slot_dir
    try:
        try:
            _reap_staging_case(slot_gen=2, task_gen=2, update=boom)
            assert False, "slot was released"
        except AssertionError as e:
            assert "slot must be released" in str(e), e
    finally:
        import shutil
        shutil.rmtree(staging_slot_dir(0), ignore_errors=True)


@_with_test_env
def test_reconcile_keeps_killing_after_retry():
    """A kill begun while the task was failed keeps escalating after the task
    is retried (backlog), instead of waiting on a SIGTERM-ignoring worker."""
    from neptune_memory.dispatch import entry_name
    root = sup._dispatch_root()
    assert str(root).startswith(_TMP), root
    sup._ensure_dirs()
    iri = "task/T-0000f008"
    (root / "active" / entry_name(iri, 1)).touch()
    kills = []
    saved = (sup._get_task_state, sup.find_pid, sup._kill_worker, sup.read_pid_starttime)
    sup._get_task_state = lambda i: (sup.STATUS_BACKLOG, 2)
    sup.find_pid = lambda i: (424243, "/nonexistent")
    sup.read_pid_starttime = lambda p: 0
    sup._kill_worker = lambda pid, st: kills.append(pid) or False
    sup._pending_kills[424243] = (0, 0.0)
    try:
        sup.phase_reconcile()
    finally:
        (sup._get_task_state, sup.find_pid, sup._kill_worker, sup.read_pid_starttime) = saved
        sup._pending_kills.pop(424243, None)
        for f in (root / "active").iterdir():
            f.unlink()
    assert kills == [424243], kills


# ── Dependency poll decisions (DispatchGen_v2 SupPick) ────

def test_poll_waiting_file_is_kept_not_claimed():
    """deps unfinished, none failed: no Claim, no unlink (no soft eviction)."""
    iri = "task/T-00000000"
    _, (checked, _c, counts) = _dispatch_with(
        ['{"ok": true}'], statuses={}, gens=[3],
        snapshot={iri: (sup.STATUS_BACKLOG, 3, 2, [])})
    assert checked == 0 and _dispatch_with.claims == []
    assert counts["waiting"] == 1
    assert _dispatch_with.left == [_entry_name(iri, 3)]


def test_poll_failed_dep_blocks_and_drops():
    iri = "task/T-00000000"
    _, (_k, _c, counts) = _dispatch_with(
        ['{"ok": true}'], statuses={}, gens=[2],
        snapshot={iri: (sup.STATUS_BACKLOG, 2, 1, ["task/T-00008024"])})
    assert _dispatch_with.claims == []
    assert counts["evicted_blocked"] == 1 and _dispatch_with.left == []
    assert _dispatch_with.updates == [{"task_id": iri, "status": "blocked",
                                       "outcome": "Dependency failed: task/T-00008024"}]


def test_poll_ready_file_is_claimed_at_its_generation():
    iri = "task/T-00000000"
    _, (checked, claimed, counts) = _dispatch_with(
        ['{"error": "deps_unsatisfied"}'], statuses={}, gens=[4],
        snapshot={iri: (sup.STATUS_BACKLOG, 4, 0, [])})
    assert _dispatch_with.claims == [(iri, 4)]
    # The poll was stale (Claim saw an unfinished dep): the file is kept.
    assert counts["ready"] == 1 and counts["waiting"] == 1
    assert _dispatch_with.left == [_entry_name(iri, 4)]


def test_poll_future_generation_is_never_dropped():
    """g > dispatch_gen: a Submit created the file and has not bumped yet
    (or died before the bump). Kept for every non-terminal status."""
    iris = [f"task/T-{i:08x}" for i in range(4)]
    snap = {iris[0]: (sup.STATUS_BACKLOG, 1, 0, []),
            iris[1]: (sup.STATUS_ACTIVE, 1, 0, []),
            iris[2]: (sup.STATUS_FAILED, 1, 0, []),
            iris[3]: (sup.STATUS_BLOCKED, 1, 0, [])}
    _, (_k, _c, counts) = _dispatch_with(['{"ok": true}'] * 4, statuses={},
                                         gens=[2] * 4, snapshot=snap)
    assert _dispatch_with.claims == []
    assert counts["future_gen"] == 4
    assert len(_dispatch_with.left) == 4


def test_poll_future_generation_of_terminal_task_is_dropped():
    """A done/superseded task never bumps again: its future file is inert."""
    iris = [f"task/T-{i:08x}" for i in range(2)]
    snap = {iris[0]: (sup.STATUS_DONE, 1, 0, []),
            iris[1]: (sup.STATUS_SUPERSEDED, 1, 0, [])}
    _, (_k, _c, counts) = _dispatch_with(
        ['{"ok": true}'] * 2, gens=[2, 2], snapshot=snap,
        statuses={iris[0]: sup.STATUS_DONE, iris[1]: sup.STATUS_SUPERSEDED})
    assert counts["stale_unlinked"] == 2 and _dispatch_with.left == []


def test_poll_future_file_of_terminal_task_kept_when_fresh_read_disagrees():
    """NMR D2: the poll says done, but the task was reset and re-submitted
    since; the fresh read says backlog, so its file is kept and the poll is
    forced to refresh."""
    iri = "task/T-00000000"
    snap = {iri: (sup.STATUS_DONE, 1, 0, [])}
    _, (_k, _c, counts) = _dispatch_with(['{"ok": true}'], gens=[2], snapshot=snap,
                                         statuses={iri: sup.STATUS_BACKLOG})
    assert counts["stale_unlinked"] == 0 and counts["future_gen"] == 1
    assert _dispatch_with.left == [_entry_name(iri, 2)]
    assert sup._dep_poll_age >= sup.DEP_POLL_TICKS


def test_poll_stale_generation_is_dropped():
    iri = "task/T-00000000"
    _, (_k, _c, counts) = _dispatch_with(
        ['{"ok": true}'], statuses={}, gens=[1],
        snapshot={iri: (sup.STATUS_BACKLOG, 2, 0, [])})
    assert _dispatch_with.claims == []
    assert counts["dropped_stale_gen"] == 1 and _dispatch_with.left == []


def test_claim_stale_gen_drops_a_passed_generation():
    """Poll said current, Claim says stale_gen (a newer Submit bumped since):
    the graph has passed this generation, so the file is dropped."""
    iri = "task/T-00000000"
    _, (_k, _c, counts) = _dispatch_with(
        ['{"error": "stale_gen"}'], statuses={iri: sup.STATUS_BACKLOG}, gens=[3],
        snapshot={iri: (sup.STATUS_BACKLOG, 3, 0, [])})
    assert _dispatch_with.claims == [(iri, 3)]
    assert counts["dropped_stale_gen"] == 1 and _dispatch_with.left == []


def test_claim_gen_consumed_drops_the_file():
    """Claim mark: the generation already ran (a stale Submit
    recreated its file, or a crash left it) -> evict_consumed, never run."""
    iri = "task/T-00000000"
    _, (_k, claimed, counts) = _dispatch_with(
        ['{"error": "gen_consumed"}'], statuses={iri: sup.STATUS_BACKLOG}, gens=[3],
        snapshot={iri: (sup.STATUS_BACKLOG, 3, 0, [])})
    assert _dispatch_with.claims == [(iri, 3)] and claimed == 0
    assert counts["evicted_consumed"] == 1 and _dispatch_with.left == []


def test_bare_file_is_migrated_not_claimed_blind():
    """A legacy bare file of a task at gen 5 is renamed to .g5 and, in the
    same tick, claimed at gen 5 (never gen-blind)."""
    iri = "task/T-00000000"
    _, (_k, _c, counts) = _dispatch_with(
        ['{"error": "deps_unsatisfied"}'], statuses={}, gens=[0],
        snapshot={iri: (sup.STATUS_BACKLOG, 5, 0, [])})
    assert _dispatch_with.claims == [(iri, 5)]
    assert counts["migrated_bare"] == 1
    assert _dispatch_with.left == [_entry_name(iri, 5)]


def test_bare_file_not_migrated_while_its_generation_is_active():
    """An interrupted migration left both names; .g5 was claimed and moved to
    active/. Re-linking bare -> .g5 would put a consumed generation back in
    pending/: the bare file is left for a later tick."""
    iri = "task/T-00000000"
    _, (_k, _c, counts) = _dispatch_with(
        ['{"ok": true}'], statuses={}, gens=[0],
        snapshot={iri: (sup.STATUS_BACKLOG, 5, 0, [])}, active_files=[(iri, 5)])
    assert counts["migrated_bare"] == 0 and _dispatch_with.claims == []
    assert _dispatch_with.left == [_entry_name(iri, 0)]


def test_bare_file_of_never_bumped_task_is_claimed_at_gen_0():
    """Gen 0 (never bumped): the bare name stays; Claim gets gen=0, not None,
    so the claim mark applies."""
    iri = "task/T-00000000"
    _dispatch_with(['{"error": "gen_consumed"}'], statuses={}, gens=[0],
                   snapshot={iri: (sup.STATUS_BACKLOG, 0, 0, [])})
    assert _dispatch_with.claims == [(iri, 0)]
    assert _dispatch_with.left == []


def test_block_cas_miss_keeps_the_file():
    """The block is a CAS on backlog: a miss (a Claim landed after the
    re-read) keeps the file and blocks nothing (mutant blockNoCas)."""
    iri = "task/T-00000000"
    _, (_k, _c, counts) = _dispatch_with(
        ['{"ok": true}'], statuses={}, gens=[2], block_ok=False,
        snapshot={iri: (sup.STATUS_BACKLOG, 2, 1, ["task/T-00008024"])})
    assert counts["evicted_blocked"] == 0 and counts["waiting"] == 1
    assert _dispatch_with.left == [_entry_name(iri, 2)]


@_with_test_env
def test_stale_failed_dep_refreshes_the_snapshot():
    """Re-read shows the failed dependency was retried: keep the file and
    write the fresh read into the snapshot (mutant noFreshUpdate)."""
    iri = "task/T-00000000"
    calls = []

    def poll(ids):
        calls.append(list(ids))
        if len(calls) == 1:
            return {iri: (sup.STATUS_BACKLOG, 2, 1, ["task/T-00008024"])}
        return {iri: (sup.STATUS_BACKLOG, 2, 1, [])}      # retried: waiting
    saved = sup._dep_poll
    root = sup._dispatch_root()
    assert str(root).startswith(tempfile.gettempdir()), root
    sup._dep_snapshot, sup._dep_polled = {}, set()
    sup._ensure_dirs()
    (root / "pending" / _entry_name(iri, 2)).touch()
    sup._dep_poll, sup._dep_poll_age = poll, sup.DEP_POLL_TICKS
    saved_find = sup.find_pid
    sup.find_pid = lambda i: None
    try:
        sup.phase_dispatch(8, "x", "", "strands")
        assert sup._dep_snapshot[iri][3] == [], sup._dep_snapshot
    finally:
        sup._dep_poll, sup.find_pid = saved, saved_find
        for f in (root / "pending").iterdir():
            f.unlink()


def test_poll_failure_drops_and_claims_nothing():
    iris = [f"task/T-{i:08x}" for i in range(2)]
    _, (checked, _c, counts) = _dispatch_with(
        ['{"ok": true}'] * 2, statuses={}, gens=[1, 0], poll_error=True)
    assert checked == 0 and _dispatch_with.claims == []
    assert len(_dispatch_with.left) == 2
    assert counts["dep_polls"] == 0


def test_poll_runs_once_per_interval_and_on_new_files():
    calls = []
    sup._dep_polled, sup._dep_snapshot = set(), {}
    sup._dep_poll_age = sup.DEP_POLL_TICKS
    saved = sup._dep_poll
    sup._dep_poll = lambda ids: calls.append(list(ids)) or {}
    try:
        a, b = "task/T-0000000a", "task/T-0000000b"
        assert sup._refresh_dep_snapshot({a}) is True          # first tick
        for _ in range(sup.DEP_POLL_TICKS - 1):
            assert sup._refresh_dep_snapshot({a}) is False     # cached
        assert sup._refresh_dep_snapshot({a}) is True          # interval
        assert sup._refresh_dep_snapshot({a, b}) is True       # new file: now
        assert calls == [[a], [a], [a, b]]
        # A re-Submit (new generation of a queued task) polls at once, once.
        assert sup._refresh_dep_snapshot({(a, 1)}) is True
        assert sup._refresh_dep_snapshot({(a, 1)}) is False
        assert sup._refresh_dep_snapshot({(a, 1), (a, 2)}) is True
        assert calls[-1] == [a], calls
    finally:
        sup._dep_poll = saved


def test_unclaimable_future_file_of_missing_task_is_dropped():
    """A deleted task's future file can never become claimable: drop it
    (otherwise it holds a MAX_PENDING slot forever)."""
    iri = "task/T-00000000"
    _, (_k, _c, counts) = _dispatch_with(
        ['{"error": "not_found"}'], statuses={iri: None}, gens=[2],
        snapshot={iri: (sup.STATUS_BACKLOG, 2, 0, [])})
    assert counts["evicted_unclaimable"] == 1 and _dispatch_with.left == []


@_with_test_env
def test_failed_dep_recovered_since_poll_is_not_blocked():
    """Fresh re-read before blocking: a dep retried since the poll keeps the file."""
    iri = "task/T-00000000"
    calls = []
    def poll(ids):
        calls.append(list(ids))
        if len(calls) == 1:
            return {iri: (sup.STATUS_BACKLOG, 2, 1, ["task/T-00008024"])}
        return {iri: (sup.STATUS_BACKLOG, 2, 1, [])}      # dep retried
    root = sup._dispatch_root()
    assert str(root).startswith(_TMP), root
    sup._ensure_dirs()
    (root / "pending" / _entry_name(iri, 2)).touch()
    saved = (sup._dep_poll, sup.TaskUpdate, sup.find_pid)
    upd = []
    sup._dep_poll, sup.TaskUpdate, sup.find_pid = poll, (lambda **k: upd.append(k)), (lambda i: None)
    sup._dep_polled, sup._dep_snapshot, sup._dep_poll_age = set(), {}, sup.DEP_POLL_TICKS
    try:
        _k, _c, counts = sup.phase_dispatch(8, "x", "", "strands")
        left = [f.name for f in (root / "pending").iterdir()]
    finally:
        sup._dep_poll, sup.TaskUpdate, sup.find_pid = saved
        for f in (root / "pending").iterdir():
            f.unlink()
    assert upd == [] and counts["evicted_blocked"] == 0 and counts["waiting"] == 1
    assert left == [_entry_name(iri, 2)]


def test_block_failure_does_not_abort_the_tick():
    iris = [f"task/T-{i:08x}" for i in range(2)]
    snap = {iris[0]: (sup.STATUS_BACKLOG, 0, 1, ["task/T-00008024"]),
            iris[1]: (sup.STATUS_BACKLOG, 0, 0, [])}
    saved = sup.TaskUpdate
    def boom(**k):
        raise RuntimeError("graph down")
    _, (checked, _c, counts) = _dispatch_with(
        ['{"ok": true}', '{"error": "not_found"}'], statuses={}, snapshot=snap,
        task_update=boom)
    assert checked == 1                       # the second file was still processed
    assert counts["evicted_blocked"] == 0
    assert sup.TaskUpdate is saved


def test_dispatch_capacity_stop_flags_a_saturated_tick():
    """capacity_stop is set when the loop stops at max_workers with files left."""
    _, (_k, claimed, counts) = _dispatch_with(['{"ok": true}'] * 9, statuses={},
                                              gens=[1] * 9)
    assert claimed == 8 and counts["capacity_stop"] == 1
    assert counts["launch_cap_stop"] == 0 and counts["throttle_ms"] == 0


def test_rollup_reports_queue_cost_fields():
    emitted = []
    r = sup._TickRollup(clock=lambda: 0.0, emit=lambda n, **p: emitted.append(p))
    base = {k: 0 for k in sup._DISPATCH_COUNT_KEYS}
    r.add(dict(base, scan_ms=7, dep_poll_ms=40, throttle_ms=3000, capacity_stop=1))
    r.add(dict(base, scan_ms=2, dep_poll_ms=0, throttle_ms=5000, capacity_stop=1))
    r.flush()
    p = emitted[0]
    assert p["scan_ms_max"] == 7 and p["dep_poll_ms_max"] == 40
    assert p["throttle_ms"] == 8000 and p["capacity_stop"] == 2
    assert "scan_ms" not in p and "dep_poll_ms" not in p


@_with_test_env
def test_tick_oldest_age_covers_files_the_scan_did_not_see(monkeypatch):
    """A file renamed after the scan (bare migration) or a failed
    scan must not report a stalled queue's oldest age as 0."""
    root = sup._dispatch_root()
    assert str(root).startswith(_TMP)
    sup._ensure_dirs()
    f = root / "pending" / _entry_name("task/T-0000abcd", 3)
    f.touch()
    old = time.time() - 600
    os.utime(f, (old, old))
    for name in ("phase_reconcile", "phase_reap_staging", "phase_reap"):
        monkeypatch.setattr(sup, name, lambda: None)
    monkeypatch.setattr(sup, "phase_dispatch",
                        lambda *a, **k: (0, 0, sup._new_dispatch_counts()))
    try:
        stats = sup.tick(8, "x", "", "strands")   # _last_scan stays empty
        assert stats["queue_depth"] == 1 and stats["oldest_pending_age_s"] >= 590
    finally:
        f.unlink()


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts the
    # same cases (T190). The old hand loop sat mid-file and ran only the
    # cases defined above it.
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
