# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The per-test hang watchdog (test/_hang_watchdog.py, wired in conftest.py).

Each case runs a throwaway pytest session in a subprocess, with this test
directory's conftest, a short NM_TEST_HANG_TIMEOUT, and one test that blocks.
"""
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
import _hang_watchdog  # noqa: E402


def _run(tmp_path, body, timeout_s="3", wall=120):
    d = tmp_path / "suite"
    d.mkdir()
    (d / "conftest.py").write_text(textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(TEST_DIR)!r})
        import pytest
        import _hang_watchdog
        _hang_watchdog.install()

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_protocol(item, nextitem):
            with _hang_watchdog.arm(item):
                yield
    """))
    (d / "test_hang_case.py").write_text(textwrap.dedent(body))
    env = dict(os.environ, NM_TEST_HANG_TIMEOUT=timeout_s)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         str(d / "test_hang_case.py")],
        capture_output=True, text=True, env=env, timeout=wall, cwd=str(d))


def test_a_hung_test_exits_70_with_its_id_and_stack(tmp_path):
    r = _run(tmp_path, """
        import threading
        def test_blocks_forever():
            threading.Event().wait()
    """)
    assert r.returncode == _hang_watchdog.EXIT_STATUS, (r.returncode, r.stderr[-2000:])
    assert "test_hang_case.py::test_blocks_forever still running after 3s" in r.stderr
    assert "in test_blocks_forever" in r.stderr  # the stuck frame is named


def test_a_stuck_forked_child_dumps_its_own_stack(tmp_path):
    # The Pool-under-fork shape: the parent waits on a child that never
    # returns. Both stacks must reach stderr.
    r = _run(tmp_path, """
        import os, time
        def child_waits_forever():
            while True:
                time.sleep(0.2)
        def test_parent_waits_on_child():
            pid = os.fork()
            if pid == 0:
                child_waits_forever()
            os.waitpid(pid, 0)
    """)
    assert r.returncode == _hang_watchdog.EXIT_STATUS, (r.returncode, r.stderr[-2000:])
    assert "=== child " in r.stderr
    masks = re.findall(r"=== signals (\d+): SigBlk:[0-9a-f]+ SigIgn:[0-9a-f]+ SigCgt:[0-9a-f]+ ===", r.stderr)
    assert len(masks) >= 2, r.stderr[-2000:]  # the parent and its child
    assert "in child_waits_forever" in r.stderr
    assert "in test_parent_waits_on_child" in r.stderr


def test_a_fast_test_is_untouched(tmp_path):
    r = _run(tmp_path, """
        import time
        def test_quick():
            time.sleep(0.1)
    """, timeout_s="2")
    assert r.returncode == 0, r.stderr[-2000:]
    assert "hang watchdog" not in r.stderr


def test_timeout_zero_disables(tmp_path):
    r = _run(tmp_path, """
        import time
        def test_slower_than_one_second():
            time.sleep(1.5)
    """, timeout_s="0")
    assert r.returncode == 0, r.stderr[-2000:]


@pytest.mark.parametrize("raw,want", [("5", 5), ("0", 0), ("-3", 0),
                                      ("x", _hang_watchdog.DEFAULT_TIMEOUT)])
def test_timeout_parsing(monkeypatch, raw, want):
    monkeypatch.setenv("NM_TEST_HANG_TIMEOUT", raw)
    assert _hang_watchdog._timeout() == want


def test_arming_adds_no_thread():
    # The suspected stall is fork() from a multi-threaded process; the
    # watchdog must not add a thread to every test.
    import threading
    before = threading.active_count()
    with _hang_watchdog.Watch("t", seconds=30):
        assert threading.active_count() == before
    assert threading.active_count() == before


def test_disarm_restores_the_previous_alarm_handler():
    import signal
    prev = signal.getsignal(signal.SIGALRM)
    with _hang_watchdog.Watch("t", seconds=30):
        assert signal.getsignal(signal.SIGALRM) != prev
    assert signal.getsignal(signal.SIGALRM) == prev
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_fire_does_no_buffered_io(monkeypatch, tmp_path):
    # the SIGALRM handler can interrupt a main thread that holds
    # a BufferedWriter lock (mid-print); buffered writes there can deadlock
    # or raise "reentrant call". _fire must use raw fd writes only.
    class Forbidden:
        def __getattr__(self, name):
            raise AssertionError(f"buffered stderr used in handler: {name}")
    monkeypatch.setattr(sys, "__stderr__", Forbidden())
    monkeypatch.setattr(sys, "stderr", Forbidden())
    out = tmp_path / "dump"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT, 0o600)
    monkeypatch.setattr(_hang_watchdog, "_real_err_fd", fd)
    monkeypatch.setattr(_hang_watchdog, "_children", lambda pid: [])

    class Exited(Exception):
        pass

    def fake_exit(code):
        raise Exited(code)
    monkeypatch.setattr(_hang_watchdog.os, "_exit", fake_exit)
    with pytest.raises(Exited):
        _hang_watchdog._fire("t::x", 5)
    os.close(fd)
    text = out.read_text()
    assert "t::x still running after 5s" in text
    assert "test_fire_does_no_buffered_io" in text  # this frame, via faulthandler
    assert "exiting 70" in text
