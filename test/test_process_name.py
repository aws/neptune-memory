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
import subprocess
import sys
import time

SESSION = "test-process-name"

PASS = FAIL = 0
def check(name, ok):
    global PASS, FAIL
    if ok:
        print(f"  ✓ {name}"); PASS += 1
    else:
        print(f"  ✗ {name}"); FAIL += 1

# Precondition: tmux available
r = subprocess.run(["tmux", "-V"], capture_output=True)
if r.returncode != 0:
    print("SKIP: tmux not available")
    sys.exit(0)

# Clean up any prior session
subprocess.run(["tmux", "kill-session", "-t", SESSION], capture_output=True)

try:
    # Create isolated test session
    subprocess.run(["tmux", "new-session", "-d", "-s", SESSION, "-x", "80", "-y", "24"],
                   capture_output=True, timeout=5)

    # Test 1: exec -a kiro-cli sleep 3600 (the mechanism we use)
    # exec -a sets argv[0] on the exec'd binary directly — no bash -c wrapper
    # which would fork sleep as a child and lose the argv[0] override
    subprocess.run(["tmux", "new-window", "-d", "-t", f"{SESSION}:",
                    "-n", "exec-a-test",
                    "exec -a kiro-cli sleep 3600"],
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
    check(f"PN03: sleep shows as sleep (got: {cmd_sleep})", cmd_sleep == "sleep")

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

print(f"\n  Results: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
