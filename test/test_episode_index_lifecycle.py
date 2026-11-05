# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for daemon lifecycle management: lock, check, shutdown."""
import fcntl
import os
import signal
import sys
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def _mock_tantivy(monkeypatch):
    """Mock tantivy so daemon.py can be imported without the native module."""
    mock_mod = MagicMock()
    monkeypatch.setitem(sys.modules, "tantivy", mock_mod)
    for mod_name in list(sys.modules):
        if "episode_index" in mod_name and "test" not in mod_name:
            monkeypatch.delitem(sys.modules, mod_name, raising=False)


def _import_lifecycle():
    from neptune_memory.episode_index.daemon import (
        _acquire_lock,
        _check_existing_daemon,
        _shutdown,
    )
    return _acquire_lock, _check_existing_daemon, _shutdown


# ---------------------------------------------------------------------------
# _acquire_lock tests
# ---------------------------------------------------------------------------


class TestAcquireLock:
    """Lock acquisition via flock."""

    def test_acquire_lock_succeeds_on_fresh_lockfile(self, tmp_path):
        """Fresh lockfile should be acquired successfully."""
        acquire, _, _ = _import_lifecycle()
        lock_path = str(tmp_path / "episode-index.lock")
        fd = acquire(lock_path)
        try:
            # PID should be written to lockfile
            with open(lock_path) as f:
                assert f.read().strip() == str(os.getpid())
        finally:
            os.close(fd)

    def test_acquire_lock_raises_when_already_held(self, tmp_path):
        """Second acquire on same lockfile must raise."""
        acquire, _, _ = _import_lifecycle()
        lock_path = str(tmp_path / "episode-index.lock")
        fd = acquire(lock_path)
        try:
            with pytest.raises(SystemExit):
                acquire(lock_path)
        finally:
            os.close(fd)


# ---------------------------------------------------------------------------
# _check_existing_daemon tests
# ---------------------------------------------------------------------------


class TestCheckExistingDaemon:
    """Detect whether a daemon is already running."""

    def test_returns_false_when_no_lockfile(self, tmp_path):
        """No lockfile means no daemon running."""
        _, check, _ = _import_lifecycle()
        lock_path = str(tmp_path / "episode-index.lock")
        sock_path = str(tmp_path / "episode-index.sock")
        assert check(lock_path, sock_path) is False

    def test_returns_true_when_daemon_running(self, tmp_path):
        """Running daemon with valid PID and health-check should return True."""
        _, check, _ = _import_lifecycle()
        lock_path = str(tmp_path / "episode-index.lock")
        sock_path = str(tmp_path / "episode-index.sock")
        # Write our own PID to simulate a running daemon
        with open(lock_path, "w") as f:
            f.write(str(os.getpid()))
        # Mock /proc check and health-check to succeed
        with patch("neptune_memory.episode_index.daemon._health_check", return_value=True):
            with patch("neptune_memory.episode_index.daemon._pid_is_daemon", return_value=True):
                assert check(lock_path, sock_path) is True

    def test_returns_false_when_pid_is_stale(self, tmp_path):
        """Stale PID (process gone) should return False."""
        _, check, _ = _import_lifecycle()
        lock_path = str(tmp_path / "episode-index.lock")
        sock_path = str(tmp_path / "episode-index.sock")
        # Write a PID that doesn't exist (use a very high number)
        with open(lock_path, "w") as f:
            f.write("4194300")
        assert check(lock_path, sock_path) is False


# ---------------------------------------------------------------------------
# _shutdown tests
# ---------------------------------------------------------------------------


class TestShutdown:
    """Clean shutdown sequence."""

    def test_shutdown_releases_lock_and_removes_lockfile(self, tmp_path):
        """Shutdown must release flock and remove lockfile."""
        acquire, _, shutdown = _import_lifecycle()
        lock_path = str(tmp_path / "episode-index.lock")
        fd = acquire(lock_path)
        # Mock index with writer
        mock_index = MagicMock()
        mock_writer = MagicMock()
        shutdown(mock_index, fd, lock_path, writer=mock_writer)
        # Lockfile should be removed
        assert not os.path.exists(lock_path)
        # Writer should have been committed, index closed
        mock_writer.commit.assert_called_once()
        mock_index.close.assert_called_once()



def test_second_start_against_a_held_lock_exits_zero(tmp_path):
    """the singleton guard exited 1, and the
    LaunchAgent's KeepAlive={SuccessfulExit: false} respawned it every 5s
    forever. "Another instance is healthy" is a success — exit 0 leaves the
    agent stopped."""
    import fcntl
    import os
    import subprocess
    import sys

    lock = tmp_path / "episode-index.sock.lock"
    fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # this test is the "other instance"
    try:
        r = subprocess.run(
            [sys.executable, "-c",
             "from neptune_memory.episode_index.daemon import _acquire_lock; "
             f"_acquire_lock({str(lock)!r})"],
            capture_output=True, text=True, timeout=30,
            # Prepend, don't replace: the package build puts dependencies
            # (tantivy, starlette) on PYTHONPATH, not in site-packages.
            env={**os.environ, "PYTHONPATH": os.pathsep.join(
                p for p in (str(Path(__file__).resolve().parent.parent),
                            os.environ.get("PYTHONPATH")) if p)},
        )
        assert r.returncode == 0, r.stderr
        assert "already running" in r.stderr
    finally:
        os.close(fd)
