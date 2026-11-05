#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the KiroCrew app suite (integrations/kirocrew/test) for the Fargate shards.

The shard runner (``ci/fargate/run-shard.py``) accepts FILES under ``test/``
only — it reads each entry to decide pytest-vs-script and cannot take a
directory. The app suite lives outside ``test/`` on purpose (it ships with the
integration), so this wrapper is the shard-visible file: it subprocess-runs
the test runner over the whole directory and exits with its code.

The whole directory, not a file per suite, for the same reason as the
``test_all.py`` entry: a per-file list goes stale the moment someone adds a
suite, and a silently unregistered suite is the exact bug registration exists
to prevent.

Deliberately a SCRIPT, not a pytest module: the shard runner greps file
content for the pytest import to pick a runner, and this file must be executed
as ``python test_kirocrew_suite.py`` so the child process owns the directory
run. The suite's own ``conftest.py`` isolates HOME per test.

@module test_kirocrew_suite
"""
import subprocess
import sys
from pathlib import Path

SUITE_DIR = Path(__file__).resolve().parent.parent / "integrations" / "kirocrew" / "test"


def main() -> int:
    if not SUITE_DIR.is_dir():
        print(f"FAIL: kirocrew suite directory missing: {SUITE_DIR}")
        return 1
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(SUITE_DIR)],
        cwd=str(SUITE_DIR.parent.parent.parent),
    )
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
