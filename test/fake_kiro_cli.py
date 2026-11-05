#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fake kiro-cli for tests — shows as 'kiro-cli' in tmux pane_current_command.

tmux reads pane_current_command from /proc/{pid}/comm (Linux) or the
process table. exec -a only sets argv[0] which doesn't always update
/proc/pid/comm. This script uses prctl(PR_SET_NAME) to set the kernel
comm field, which tmux reads.

Usage in tmux:
    tmux new-window -d -t session: -n label "python3 test/fake_kiro_cli.py"

The process will show as 'kiro-cli' in:
    tmux display-message -t pane -p '#{pane_current_command}'
"""
import ctypes
import os
import signal
import sys
import time

def set_process_name(name: str):
    """Set the kernel process name (visible in /proc/self/comm and ps)."""
    # PR_SET_NAME = 15
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(15, name.encode()[:15], 0, 0, 0)
    except Exception:
        pass  # Best effort — fall back to argv[0] rename

def main():
    set_process_name("kiro-cli")
    # Also try to set argv[0] for ps display
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        # This is a no-op on most systems but doesn't hurt
    except Exception:
        pass

    # Block until killed (simulates kiro-cli sitting at prompt)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))

    # Read stdin to receive pasted dispatch instructions (like mini_agent_gd.py)
    # If this script is used just for agent-ready checks, it just sleeps.
    if len(sys.argv) > 1 and sys.argv[1] == "--interactive":
        while True:
            try:
                line = input()
                print(f"[fake-kiro] received: {line[:80]}", flush=True)
            except EOFError:
                break
    else:
        while True:
            time.sleep(3600)

if __name__ == "__main__":
    main()
