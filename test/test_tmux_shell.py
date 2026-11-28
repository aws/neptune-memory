#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tmux shell tests: bin/tmux/run-tests-safe.sh suites on an isolated tmux server.

These tests exercise the tmux bell system, window management, heat tracking,
installer, and setup scripts. The harness creates its own tmux server
(isolated socket, PATH shim) so no real sessions are touched.

Under pytest (the trusted lane) each registered suite, a
bin/tmux/test-<name>.sh file whose registry ``via`` is this file, is one
case: run-tests-safe.sh runs that suite alone, and the case passes when it
exits 0 and printed at least one check. The suites register agents in the
shard's local Neptune container; hosted graphs are refused by
run-tests-safe.sh.

As a script (``python test/test_tmux_shell.py [SUITE...]``) it runs the
named suites, or all of them, in one harness run and exits with its status.
The hosted unit-h lane runs it that way and counts each suite from the
output (tests/hosted_lanes.py, VIA_PARSERS).

Requires: tmux. In a CI shard (NM_SHARD_ID set) a missing tmux fails;
locally it skips.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HARNESS = PROJECT_ROOT / "bin" / "tmux" / "run-tests-safe.sh"
SELF = "test/test_tmux_shell.py"
#: One suite's wall clock: agent registration in the local graph takes a
#: few minutes on Fargate for the largest suites.
SUITE_TIMEOUT_S = 600
_SUITE_RE = re.compile(r"bin/tmux/test-([a-z][a-z-]*)\.sh")
#: A check line of the harness's suites (✓ pass, ✗ fail), colour codes aside.
_CHECK_RE = re.compile(r"^\s*(?:\x1b\[[0-9;]*m)*\s*[\u2713\u2717]")


def _registered_suites():
    """Suite names of the registry files this file wraps, in registry order."""
    sys.path.insert(0, str(PROJECT_ROOT))
    from tests import registry_lib
    names = []
    for e in registry_lib.entries(registry_lib.load()):
        if e.get("via") == SELF:
            m = _SUITE_RE.fullmatch(e["path"])
            assert m, f"{e['path']}: a {SELF} file is not a bin/tmux/test-<name>.sh suite"
            names.append(m.group(1))
    return names


def _need_tmux():
    if shutil.which("tmux"):
        return
    if os.path.isfile("/.dockerenv") or os.environ.get("NM_SHARD_ID"):
        pytest.fail("tmux is not installed in the CI image")
    pytest.skip("tmux not installed: install tmux to run these tests locally")


def _run(suites, timeout):
    return subprocess.run(
        ["bash", str(HARNESS), *suites], cwd=str(HARNESS.parent),
        env={**os.environ, "_TMUX_TEST_ISOLATED": "1"},
        capture_output=True, text=True, timeout=timeout)


SUITES = _registered_suites()


def test_every_registered_suite_is_in_the_harness():
    # run-tests-safe.sh refuses a suite it has no case for; a registered
    # suite it cannot run would otherwise only fail at run time.
    text = HARNESS.read_text(encoding="utf-8")
    missing = [s for s in SUITES if not re.search(rf"^\s+{re.escape(s)}\)", text, re.M)]
    assert SUITES and not missing, f"registered suites with no run-tests-safe.sh case: {missing}"


@pytest.mark.parametrize("suite", SUITES)
def test_suite(suite):
    _need_tmux()
    assert HARNESS.is_file(), f"{HARNESS} not found"
    try:
        r = _run([suite], SUITE_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        pytest.fail(f"suite {suite} did not finish in {SUITE_TIMEOUT_S}s; output ends:\n{out[-4000:]}")
    out = r.stdout + r.stderr
    checks = [ln for ln in out.splitlines() if _CHECK_RE.match(ln)]
    assert r.returncode == 0, f"suite {suite} exited {r.returncode}; output ends:\n{out[-4000:]}"
    assert checks, f"suite {suite} printed no check line; output ends:\n{out[-4000:]}"


def main():
    if not shutil.which("tmux"):
        if os.path.isfile("/.dockerenv") or os.environ.get("NM_SHARD_ID"):
            print("FAIL: tmux not installed in the CI image")
            sys.exit(1)
        print("SKIP: tmux not installed — install tmux to run these tests locally")
        sys.exit(0)
    if not HARNESS.is_file():
        print(f"FAIL: {HARNESS} not found")
        sys.exit(1)
    print(f"Running tmux shell tests via {HARNESS}")
    print(f"  tmux: {shutil.which('tmux')}")
    print()
    # Suite names on the command line run only those suites (the hosted
    # unit-h lane passes its registry group's hosted suites); none runs all.
    result = subprocess.run(
        ["bash", str(HARNESS), *(sys.argv[1:] or ["all"])], cwd=str(HARNESS.parent),
        env={**os.environ, "_TMUX_TEST_ISOLATED": "1"}, timeout=900)
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
