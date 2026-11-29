#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test that various process-name faking mechanisms work in tmux.

Verifies which approaches make tmux report a custom pane_current_command.
This test validates the mechanism used by dispatch and game-day shell tests.

Requires: tmux available.
Does NOT require Neptune container.
"""
import os
import shutil
import subprocess
import sys
import time

import pytest

SESSION = "test-process-name"

#: Outcome of each check, by its id (the name up to the first ':').
_RESULTS = {}


def check(name, ok):
    _RESULTS[name.split(":", 1)[0]] = (bool(ok), name)


check.__test__ = False  # records a scenario check; not a case itself


def _run_scenario():
    """The scenario, run once: every check() call records its outcome."""
    # Clean up any prior session
    subprocess.run(["tmux", "kill-session", "-t", SESSION], capture_output=True)

    try:
        # Create isolated test session
        subprocess.run(["tmux", "new-session", "-d", "-s", SESSION, "-x", "80", "-y", "24"],
                       capture_output=True, timeout=5)

        # Test 1: exec -a kiro-cli <python> (the mechanism the dispatch and
        # game-day tests use). exec -a sets argv[0] on the exec'd binary
        # directly — no bash -c wrapper, which would fork a child and lose the
        # override. A real executable, not sleep: where coreutils is one
        # multi-call program run through shebang wrappers (coreutils-single),
        # argv[0] becomes the wrapper's interpreter, "coreutils".
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:",
                        "-n", "exec-a-test",
                        f"exec -a kiro-cli {sys.executable} -c 'import time; time.sleep(3600)'"],
                       capture_output=True, timeout=5)
        time.sleep(2)
        r = subprocess.run(["tmux", "display-message", "-t", f"{SESSION}:=exec-a-test",
                            "-p", "#{pane_current_command}"],
                           capture_output=True, text=True, timeout=5)
        cmd_exec = r.stdout.strip()
        check(f"PN01: exec -a shows as kiro-cli (got: {cmd_exec})", cmd_exec in ("kiro-cli", "kiro"))

        # Test 2: plain bash does NOT show as kiro-cli (negative control)
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:",
                        "-n", "bash-test", "bash -c 'sleep 3600'"],
                       capture_output=True, timeout=5)
        time.sleep(1)
        r = subprocess.run(["tmux", "display-message", "-t", f"{SESSION}:=bash-test",
                            "-p", "#{pane_current_command}"],
                           capture_output=True, text=True, timeout=5)
        cmd_bash = r.stdout.strip()
        check(f"PN02: plain bash does NOT show as kiro-cli (got: {cmd_bash})",
              cmd_bash not in ("kiro-cli", "kiro"))

        # Test 3: sleep command shows as sleep (used in not-ready test)
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:",
                        "-n", "sleep-test", "sleep 3600"],
                       capture_output=True, timeout=5)
        time.sleep(1)
        r = subprocess.run(["tmux", "display-message", "-t", f"{SESSION}:=sleep-test",
                            "-p", "#{pane_current_command}"],
                           capture_output=True, text=True, timeout=5)
        cmd_sleep = r.stdout.strip()
        # The not-ready tests need a pane whose command is not kiro-cli. sleep
        # reports "sleep", or "coreutils" where coreutils is one multi-call
        # program (coreutils-single).
        check(f"PN03: sleep shows as sleep (got: {cmd_sleep})", cmd_sleep in ("sleep", "coreutils"))

        # Test 4: window stays alive after exec -a (pane is still there)
        r = subprocess.run(["tmux", "list-windows", "-t", SESSION, "-F", "#{window_name}"],
                           capture_output=True, text=True, timeout=5)
        windows = r.stdout.strip().split('\n')
        check(f"PN04: exec-a-test window still alive", "exec-a-test" in windows)

        # Test 5: bare "bash" (no sleep) — check if it stays alive or dies
        # This is the STG13 failure scenario: bare bash may exit immediately
        subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:",
                        "-n", "bare-bash-test", "bash"],
                       capture_output=True, timeout=5)
        time.sleep(2)
        r = subprocess.run(["tmux", "list-windows", "-t", SESSION, "-F", "#{window_name}"],
                           capture_output=True, text=True, timeout=5)
        windows = r.stdout.strip().split('\n')
        bare_alive = "bare-bash-test" in windows
        if bare_alive:
            r = subprocess.run(["tmux", "display-message", "-t", f"{SESSION}:=bare-bash-test",
                                "-p", "#{pane_current_command}"],
                               capture_output=True, text=True, timeout=5)
            bare_cmd = r.stdout.strip()
        else:
            bare_cmd = "<window died>"
        check(f"PN05: bare bash behavior documented (alive={bare_alive}, cmd={bare_cmd})", True)

    finally:
        subprocess.run(["tmux", "kill-session", "-t", SESSION], capture_output=True, timeout=5)


CHECK_IDS = ("PN01", "PN02", "PN03", "PN04", "PN05")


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
