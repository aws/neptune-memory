#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tmux shell tests — runs bin/tmux/run-tests-safe.sh in an isolated tmux server.

These tests exercise the tmux bell system, window management, heat tracking,
installer, and setup scripts. The test harness creates its own tmux server
(isolated socket, PATH shim) so no real sessions are touched.

Requires: tmux installed in the container (Dockerfile.nm-test).
Uses the shard's local Neptune container: tmux-window-create registers
every agent in the graph. Hosted graphs are refused by
run-tests-safe.sh.
"""

import os
import shutil
import subprocess
import sys

def main():
    # Skip gracefully if tmux is not installed.
    # In Docker (Fargate CI), tmux MUST be installed — a missing tmux
    # means a broken image, so we hard-fail to avoid silent false-positives.
    # Locally, tmux may not be installed — skip with exit 0 and a warning.
    if not shutil.which("tmux"):
        in_docker = os.path.isfile("/.dockerenv") or os.environ.get("NM_SHARD_ID")
        if in_docker:
            print("FAIL: tmux not installed in Docker image (required by Dockerfile.nm-test)")
            sys.exit(1)
        print("SKIP: tmux not installed — install tmux to run these tests locally")
        sys.exit(0)

    # Locate run-tests-safe.sh relative to project root
    # In Docker: /app/bin/tmux/run-tests-safe.sh
    # Local:     {repo}/bin/tmux/run-tests-safe.sh
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    harness = os.path.join(project_root, "bin", "tmux", "run-tests-safe.sh")

    if not os.path.isfile(harness):
        print(f"FAIL: {harness} not found")
        sys.exit(1)

    print(f"Running tmux shell tests via {harness}")
    print(f"  tmux: {shutil.which('tmux')}")
    print()

    # The harness runs ~20 suites serially. 900 s: agent registration in the local graph takes ~3 min on
    # Fargate; the in-pane hook tests add ~10 s. Still catches a hang.
    # Suite names on the command line run only those suites (the hosted
    # unit-h lane passes its registry group's hosted suites); none runs all.
    suites = sys.argv[1:] or ["all"]
    result = subprocess.run(
        ["bash", harness, *suites],
        cwd=os.path.join(project_root, "bin", "tmux"),
        env={**os.environ, "_TMUX_TEST_ISOLATED": "1"},
        timeout=900,  # the suites now register agents in the local graph: ~3 min on Fargate
    )

    sys.exit(result.returncode)

if __name__ == "__main__":
    main()
