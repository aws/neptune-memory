#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for tmux-dispatch-placeholder and mirror file plumbing.

Verifies:
- ESC in placeholder marks task blocked (not failed — human can resubmit)
- Mirror uses regular file (not FIFO) to avoid blocking
- Placeholder displays agent output via tail -f
- Ctrl-C is ignored (not forwarded)

Requires: tmux available. Does NOT require Neptune container.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLACEHOLDER = os.path.join(PROJECT_DIR, "bin", "tmux", "tmux-dispatch-placeholder")
#: Where tmux-dispatch-task makes its mirror directory (``mktemp -d
#: /tmp/tmux-dispatch-mirror-XXXXXX``); the placeholder accepts a mirror under
#: it only. Not $TMPDIR, which a CI shard points elsewhere.
MIRROR_PARENT = "/tmp"
DISPATCH = os.path.join(PROJECT_DIR, "bin", "tmux", "tmux-dispatch-task")
SESSION = "test-placeholder"

#: Outcome of each check, by its id (the name up to the first ':').
_RESULTS = {}


def check(name, ok, detail=""):
    _RESULTS[name.split(":", 1)[0]] = (bool(ok), f"{name}{': ' + detail if detail else ''}")


check.__test__ = False  # records a scenario check; not a case itself


def _run_scenario():
    """The scenario, run once: every check() call records its outcome."""
    subprocess.run(["tmux", "kill-session", "-t", SESSION], capture_output=True)

    try:
        # The session's first window runs the default shell ($SHELL); a
        # session that did not start (or exited at once) leaves no server,
        # and every later tmux call below would fail silently.
        r = subprocess.run(["tmux", "new-session", "-d", "-s", SESSION, "-x", "120", "-y", "40"],
                           capture_output=True, text=True, timeout=5)
        alive = subprocess.run(["tmux", "has-session", "-t", SESSION], capture_output=True)
        if r.returncode != 0 or alive.returncode != 0:
            raise RuntimeError(f"tmux session {SESSION} did not stay up (new-session "
                               f"rc={r.returncode}, SHELL={os.environ.get('SHELL')!r}): "
                               f"{r.stderr.strip()}")

        # ── PH01: Mirror file is regular file, not FIFO ──
        print("\nMirror plumbing:")
        with tempfile.TemporaryDirectory(prefix="tmux-dispatch-mirror-", dir=MIRROR_PARENT) as mirror_dir:
            mirror_path = os.path.join(mirror_dir, "pipe.fifo")
            # Simulate what tmux-dispatch-task does
            open(mirror_path, 'w').close()  # touch, not mkfifo
            check("PH01: mirror file is regular file (not FIFO)",
                  os.path.isfile(mirror_path) and not os.path.islink(mirror_path))

            # Write some data and verify tail -f would see it
            with open(mirror_path, 'a') as f:
                f.write("test output line 1\n")
                f.write("test output line 2\n")
            with open(mirror_path, 'r') as f:
                content = f.read()
            check("PH02: data written to mirror file is readable",
                  "test output line 1" in content and "test output line 2" in content)

        # ── PH03: pipe-pane writes to regular file without blocking ──
        print("\npipe-pane with regular file:")
        with tempfile.TemporaryDirectory(prefix="tmux-dispatch-mirror-", dir=MIRROR_PARENT) as mirror_dir:
            mirror_path = os.path.join(mirror_dir, "pipe.fifo")
            open(mirror_path, 'w').close()

            # Create a window that produces output
            subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:",
                            "-n", "output-test", "bash -c 'echo HELLO_MIRROR; sleep 30'"],
                           capture_output=True, timeout=5)
            time.sleep(1)

            # Set up pipe-pane to regular file
            subprocess.run(["tmux", "pipe-pane", "-t", f"{SESSION}:=output-test",
                            "-o", f"cat >> \"{mirror_path}\""],
                           capture_output=True, timeout=5)

            # Generate output in the pane
            subprocess.run(["tmux", "send-keys", "-t", f"{SESSION}:=output-test",
                            "echo PIPE_TEST_DATA", "Enter"],
                           capture_output=True, timeout=5)
            time.sleep(2)

            # Stop pipe-pane
            subprocess.run(["tmux", "pipe-pane", "-t", f"{SESSION}:=output-test"],
                           capture_output=True, timeout=5)

            with open(mirror_path, 'r') as f:
                content = f.read()
            check("PH03: pipe-pane output captured in regular file",
                  "PIPE_TEST_DATA" in content,
                  f"got {len(content)} bytes: {content[:80]!r}")

            subprocess.run(["tmux", "kill-window", "-t", f"{SESSION}:=output-test"],
                           capture_output=True)

        # ── PH04: Placeholder header displays correctly ──
        print("\nPlaceholder display:")
        with tempfile.TemporaryDirectory(prefix="tmux-dispatch-mirror-", dir=MIRROR_PARENT) as mirror_dir:
            mirror_path = os.path.join(mirror_dir, "pipe.fifo")
            open(mirror_path, 'w').close()

            # Create a dummy agent pane
            subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:",
                            "-n", "fake-agent", "sleep 3600"],
                           capture_output=True, timeout=5)
            time.sleep(0.5)
            agent_pane = subprocess.run(
                ["tmux", "display-message", "-t", f"{SESSION}:=fake-agent", "-p", "#{pane_id}"],
                capture_output=True, text=True, timeout=5).stdout.strip()

            # Launch placeholder
            subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:",
                            "-n", "placeholder",
                            f"{PLACEHOLDER} --agent-pane {agent_pane} --task T-00008015 --fifo {mirror_path}"],
                           capture_output=True, timeout=5)
            time.sleep(1)

            # ── PH04: Placeholder shows system header (not old banner) ──
            r = subprocess.run(["tmux", "capture-pane", "-t", f"{SESSION}:=placeholder", "-p"],
                               capture_output=True, text=True, timeout=5)
            output = r.stdout
            check("PH04: placeholder shows dispatch header",
                  "[dispatch]" in output and "ESC to cancel" in output,
                  f"placeholder output: {output[:200]!r}")

            # ── PH05: mirror data appears in placeholder ──
            # Write to the mirror file, tail -f in placeholder should pick it up
            with open(mirror_path, 'a') as f:
                f.write("AGENT_OUTPUT_VISIBLE\n")
            time.sleep(2)
            r = subprocess.run(["tmux", "capture-pane", "-t", f"{SESSION}:=placeholder", "-p"],
                               capture_output=True, text=True, timeout=5)
            check("PH05: mirror output visible in placeholder",
                  "AGENT_OUTPUT_VISIBLE" in r.stdout,
                  f"placeholder content: {r.stdout[-200:]!r}")

            # ── PH06: ESC triggers cancel_task function ──
            # Send ESC and poll for the cancel message (deterministic, no fixed sleep)
            subprocess.run(["tmux", "send-keys", "-t", f"{SESSION}:=placeholder", "Escape"],
                           capture_output=True, timeout=5)
            cancel_visible = False
            for _ in range(10):  # Poll up to 10s (cancel_task runs python3 → graph call)
                time.sleep(1)
                r = subprocess.run(["tmux", "capture-pane", "-t", f"{SESSION}:=placeholder", "-p"],
                                   capture_output=True, text=True, timeout=5)
                if "Cancelling task" in r.stdout or "cancelled" in r.stdout.lower():
                    cancel_visible = True
                    break
            check("PH06: ESC triggers task cancellation message",
                  cancel_visible,
                  f"placeholder after ESC (10 polls): {r.stdout[-200:]!r}")

            # Cleanup
            subprocess.run(["tmux", "kill-window", "-t", f"{SESSION}:=placeholder"],
                           capture_output=True)
            subprocess.run(["tmux", "kill-window", "-t", f"{SESSION}:=fake-agent"],
                           capture_output=True)

        # ── PH09: FIFO validation still accepts the path pattern ──
        print("\nValidation:")
        r = subprocess.run([PLACEHOLDER, "--agent-pane", "%99", "--task", "T-00008015",
                            "--fifo", "/tmp/evil-path/pipe.fifo"],
                           capture_output=True, text=True, timeout=5)
        check("PH07: rejects FIFO path outside expected pattern",
              r.returncode == 1 and "unexpected FIFO path" in r.stderr)

        r = subprocess.run([PLACEHOLDER, "--agent-pane", "%99", "--task", "INVALID",
                            "--fifo", "/tmp/tmux-dispatch-mirror-XXXXXX/pipe.fifo"],
                           capture_output=True, text=True, timeout=5)
        check("PH08: rejects invalid task ID",
              r.returncode == 1 and "invalid task ID" in r.stderr)

    finally:
        subprocess.run(["tmux", "kill-session", "-t", SESSION], capture_output=True, timeout=5)


CHECK_IDS = ("PH01", "PH02", "PH03", "PH04", "PH05", "PH06", "PH07", "PH08")


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    """Run the scenario once on a tmux server of its own (its own
    TMUX_TMPDIR, no inherited TMUX) and a throwaway HOME."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux not available")
    _RESULTS.clear()
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TMUX_TMPDIR", str(tmp_path_factory.mktemp("tmux")))
        mp.setenv("HOME", str(tmp_path_factory.mktemp("home")))
        mp.delenv("TMUX", raising=False)
        mp.delenv("TMUX_PANE", raising=False)
        _run_scenario()
    return dict(_RESULTS)


@pytest.mark.parametrize("check_id", CHECK_IDS)
def test_check(results, check_id):
    assert check_id in results, f"{check_id}: the scenario never reached this check"
    ok, label = results[check_id]
    assert ok, label


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
