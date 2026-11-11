# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-test hang watchdog: a stuck test fails fast with every stack dumped.

Why: package-build dry runs of NeptuneMemory have stalled for hours with no output.
pytest has no timeout of its own and pytest-timeout is
not a dependency, so a test that blocks forever blocks the build forever and
leaves nothing to diagnose.

What it does, for every test (pytest_runtest_protocol):
  - After NM_TEST_HANG_TIMEOUT seconds (default 900; 0 disables) it writes the
    test id and the Python stack of every thread to stderr, asks every live
    child process to do the same (SIGUSR1, see below), waits a moment, and
    exits the run with status 70 so the build fails instead of hanging.
    Children are then SIGKILLed so none outlives the run. Everything is
    written with os.write / faulthandler to pytest's saved real stderr fd:
    no buffered I/O in the handler, and fd 2 may be a capture
    file that os._exit discards.
  - It is a SIGALRM timer, not a thread (see Watch): adding a thread would
    raise the very fork-from-a-threaded-process risk it is meant to catch.
  - SIGTERM (the build system or Fargate killing the run) also dumps all
    threads before the default action.

Children: os.register_at_fork makes every forked child (e.g. a
multiprocessing.Pool worker) register a faulthandler dump on SIGUSR1, so a
child stuck on a lock it inherited shows where it is stuck. A child that
execs a new program loses the handler; that is fine, it is no longer Python.
"""
import faulthandler
import os
import signal
import sys
import threading
import time

DEFAULT_TIMEOUT = 900
EXIT_STATUS = 70


def _timeout() -> int:
    try:
        return max(0, int(os.environ.get("NM_TEST_HANG_TIMEOUT", DEFAULT_TIMEOUT)))
    except ValueError:
        return DEFAULT_TIMEOUT


def _children(pid: int) -> list[int]:
    """All live descendants of pid (Linux /proc; empty elsewhere)."""
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        try:
            tasks = os.listdir(f"/proc/{p}/task")
        except OSError:
            continue
        for t in tasks:
            try:
                with open(f"/proc/{p}/task/{t}/children") as f:
                    kids = [int(k) for k in f.read().split()]
            except (OSError, ValueError):
                continue
            out.extend(kids)
            todo.extend(kids)
    return out


_real_err_fd = None  # set by conftest: pytest's saved copy of the real stderr


def _signal_masks(pid: int) -> str:
    """SigBlk/SigIgn/SigCgt of pid from /proc/<pid>/status (blocked, ignored
    and caught signal masks, hex), or the error."""
    try:  # raw os.read: no buffered I/O in the handler
        sfd = os.open(f"/proc/{pid}/status", os.O_RDONLY)
        try:
            text = os.read(sfd, 65536).decode(errors="replace")
        finally:
            os.close(sfd)
        return " ".join(line.replace("\t", "") for line in text.splitlines()
                        if line.startswith(("SigBlk:", "SigIgn:", "SigCgt:")))
    except OSError as e:
        return f"unreadable ({type(e).__name__})"


def _in_child():
    # A forked child inherits pytest's capture file on fd 2, which nobody
    # reads after os._exit; dump to the real stderr pytest saved instead.
    try:
        faulthandler.register(signal.SIGUSR1, all_threads=True,
                              file=_real_err_fd if _real_err_fd is not None
                              else sys.__stderr__)
    except (ValueError, OSError, RuntimeError):
        pass


def _say(fd: int, text: str):
    """Unbuffered write. The handler runs on the main thread, which may be
    inside a print or log write holding a BufferedWriter lock; any buffered
    I/O here (sys.stderr.write/flush) could deadlock on that lock.
    os.write to a raw fd takes no Python-level lock."""
    data = text.encode(errors="replace")
    while data:
        try:
            data = data[os.write(fd, data):]
        except InterruptedError:
            continue
        except OSError:
            return


def _fire(nodeid: str, seconds: int):
    # pytest's saved real stderr: fd 2 may be a capture file that os._exit
    # discards. No capture suspend here: that is buffered, lock-taking work.
    fd = _real_err_fd if _real_err_fd is not None else 2
    _say(fd, f"\n=== NM hang watchdog: {nodeid} still running after {seconds}s "
             f"(NM_TEST_HANG_TIMEOUT); pid {os.getpid()} stacks follow ===\n")
    faulthandler.dump_traceback(file=fd, all_threads=True)
    kids = _children(os.getpid())
    for q in [os.getpid()] + kids:
        _say(fd, f"=== signals {q}: {_signal_masks(q)} ===\n")
    for k in kids:
        try:
            with open(f"/proc/{k}/cmdline", "rb", buffering=0) as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")[:200]
        except OSError:
            cmd = "?"
        _say(fd, f"=== child {k}: {cmd} (SIGUSR1 -> its stacks, if Python) ===\n")
        try:
            os.kill(k, signal.SIGUSR1)
        except OSError:
            pass
    time.sleep(3 if kids else 0)
    for k in kids:  # nothing may outlive the run and hold the build's pipes
        try:
            os.kill(k, signal.SIGKILL)
        except OSError:
            pass
    _say(fd, f"=== NM hang watchdog: exiting {EXIT_STATUS} ===\n")
    os._exit(EXIT_STATUS)


_installed = False


def install():
    """Fork and SIGTERM hooks; once per process."""
    global _installed
    if _installed or not hasattr(os, "register_at_fork"):
        return
    _installed = True
    os.register_at_fork(after_in_child=_in_child)
    try:
        faulthandler.register(signal.SIGTERM, file=sys.__stderr__,
                              all_threads=True, chain=True)
    except (ValueError, OSError, RuntimeError):
        pass


class Watch:
    """Arm around one test; disarm on exit.

    SIGALRM (setitimer), not a thread: the suspected stall is fork() from a
    multi-threaded pytest (multiprocessing.Pool in test_slack_bridge_format),
    so the watchdog must not add a thread of its own. Python runs the handler
    in the main thread, and on POSIX a blocking lock/Event wait there is
    interrupted by the signal, which covers a parent stuck in Pool.map.
    A test that installs its own SIGALRM handler disarms the watchdog for
    itself; no test in this repo does.
    """

    def __init__(self, nodeid: str, seconds: int | None = None):
        self.nodeid = nodeid
        self.seconds = _timeout() if seconds is None else seconds
        self._prev = None

    def _on_alarm(self, signum, frame):
        _fire(self.nodeid, self.seconds)

    def __enter__(self):
        if self.seconds and hasattr(signal, "setitimer") \
                and threading.current_thread() is threading.main_thread():
            self._prev = signal.signal(signal.SIGALRM, self._on_alarm)
            signal.setitimer(signal.ITIMER_REAL, self.seconds)
        return self

    def __exit__(self, *exc):
        if self._prev is not None:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self._prev)
            self._prev = None
        return False


def arm(item) -> Watch:
    """Watch for one pytest item, wired to pytest's capture manager."""
    global _real_err_fd
    cm = item.config.pluginmanager.getplugin("capturemanager")
    if cm is not None:
        if _real_err_fd is None:
            # pytest internals (FDCapture.targetfd_save); absent -> a forked
            # child's dump goes to its fd 2, which may be a capture file.
            err = getattr(getattr(cm, "_global_capturing", None), "err", None)
            _real_err_fd = getattr(err, "targetfd_save", None)
    return Watch(item.nodeid)
