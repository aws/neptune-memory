#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fake kiro-cli for tests — prints prompt then sleeps forever.

Must be launched with: exec -a kiro-cli python3 test/fake-kiro.py
so pane_current_command shows 'kiro-cli'.

Also sets /proc/pid/comm via prctl(PR_SET_NAME) so agent-ready checks
that read comm (not cmdline) see 'kiro-cli'.
"""
import ctypes, time, sys

# Set process name in /proc/pid/comm (Linux only, best-effort)
try:
    _libc = ctypes.CDLL("libc.so.6", use_errno=True)
    _libc.prctl(15, b"kiro-cli", 0, 0, 0)  # PR_SET_NAME = 15
except Exception:
    pass  # non-Linux or no libc — exec -a fallback is sufficient

print("›  ask a question or describe a task", flush=True)
# Read stdin like mini-agent (accepts pasted dispatch instructions)
while True:
    try:
        line = input()
        if line.strip():
            print(f"[fake-kiro] received: {line[:80]}", flush=True)
    except EOFError:
        break
    except KeyboardInterrupt:
        break
