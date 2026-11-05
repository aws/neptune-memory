# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/setup's _ensure_supervisor() waits for a slow-starting supervisor.

The worker supervisor imports the server module and then retries its lock
(up to ~1.5 s) before it holds supervisor.lock, so on a first install it can
take a few seconds to start. Setup used to sleep a fixed second and check
once, and reported "Worker supervisor may not have started (no lock file)"
for a supervisor that started fine (seen in the public-build E2E on a real
graph). The check now polls until the lock is held, or the supervisor exits,
or a deadline passes.

Hosted: a stub supervisor stands in for bin/worker-supervisor; no graph.
"""
import importlib.machinery
import importlib.util
import os
import shutil
import signal
import sys
import textwrap
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

STUB = textwrap.dedent("""\
    import fcntl, os, sys, time
    from pathlib import Path
    root = Path.home() / ".local" / "share" / "neptune-memory" / "dispatch" / os.environ["NEPTUNE_GRAPH_ID"]
    delay = float(os.environ["STUB_DELAY"])
    if delay < 0:
        sys.exit(3)                         # a supervisor that dies at start
    time.sleep(delay)
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(root / "supervisor.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    time.sleep(60)
""")


def _load_setup(tree):
    """Load a copy of bin/setup that lives in TREE, so its bin/ is the stub's."""
    loader = importlib.machinery.SourceFileLoader("bin_setup_sup_start", str(tree / "bin" / "setup"))
    spec = importlib.util.spec_from_loader("bin_setup_sup_start", loader)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def setup_mod(tmp_path, monkeypatch):
    tree = tmp_path / "tree"
    (tree / "bin").mkdir(parents=True)
    shutil.copy2(os.path.join(REPO, "bin", "setup"), tree / "bin" / "setup")
    (tree / "bin" / "worker-supervisor").write_text(STUB)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-supstart")
    monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    if REPO not in sys.path:
        monkeypatch.syspath_prepend(REPO)
    mod = _load_setup(tree)
    spawned = []
    real_popen = mod.subprocess.Popen

    def popen(*a, **k):
        p = real_popen(*a, **k)
        spawned.append(p)
        return p

    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    yield mod
    for p in spawned:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.wait(timeout=10)


def test_slow_supervisor_is_reported_started(setup_mod, monkeypatch, capsys):
    """A supervisor that takes 2.5 s to hold its lock is reported as started."""
    monkeypatch.setenv("STUB_DELAY", "2.5")
    assert setup_mod._ensure_supervisor() is True
    out = capsys.readouterr().out
    assert "Worker supervisor started" in out
    assert "may not have started" not in out


def test_supervisor_that_exits_is_reported_not_started(setup_mod, monkeypatch, capsys):
    """A supervisor that exits at start is reported at once, not after the deadline."""
    monkeypatch.setenv("STUB_DELAY", "-1")
    t0 = time.monotonic()
    assert setup_mod._ensure_supervisor() is False
    assert time.monotonic() - t0 < 5
    out = capsys.readouterr().out
    assert "Worker supervisor exited at start (exit 3)" in out
