#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the KiroCrew app suite (integrations/kirocrew/test) in the trusted lane.

The app suite lives outside ``test/`` on purpose (it ships with the
integration). Its files have no trusted shard of their own: the trusted lane
counts them through this file, one case per suite file. Each case runs that
file in a pytest process of its own from the repository root, as the hosted
unit-h lane runs it (the suite's own ``conftest.py`` isolates HOME per
test), and passes when that run exits 0. A file that collects nothing exits
5 and fails.

A suite file that is not registered fails
``test_every_suite_file_is_registered``, so a new file cannot be skipped
silently.

As a script (``python test/test_kirocrew_suite.py``) it runs the whole
directory in one pytest process and exits with its code.

@module test_kirocrew_suite
"""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SUITE_DIR = ROOT / "integrations" / "kirocrew" / "test"
SELF = "test/test_kirocrew_suite.py"
#: One suite file's wall clock.
FILE_TIMEOUT_S = 600


def _registered_files():
    """The registry files this file wraps, in registry order."""
    sys.path.insert(0, str(ROOT))
    from tests import registry_lib
    return [e["path"] for e in registry_lib.entries(registry_lib.load()) if e.get("via") == SELF]


FILES = _registered_files()


def test_every_suite_file_is_registered():
    on_disk = sorted(p.relative_to(ROOT).as_posix() for p in SUITE_DIR.glob("test_*.py"))
    assert on_disk, f"kirocrew suite directory missing or empty: {SUITE_DIR}"
    missing = sorted(set(on_disk) - set(FILES))
    assert not missing, f"suite files with no via = {SELF!r} registry entry: {missing}"


@pytest.mark.parametrize("path", FILES)
def test_suite_file(path):
    try:
        r = subprocess.run([sys.executable, "-P", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                            path], cwd=str(ROOT), capture_output=True, text=True,
                           timeout=FILE_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        pytest.fail(f"{path} did not finish in {FILE_TIMEOUT_S}s; output ends:\n{out[-4000:]}")
    out = r.stdout + r.stderr
    assert r.returncode == 0, f"{path} exited {r.returncode}; output ends:\n{out[-4000:]}"


def main() -> int:
    if not SUITE_DIR.is_dir():
        print(f"FAIL: kirocrew suite directory missing: {SUITE_DIR}")
        return 1
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", str(SUITE_DIR)], cwd=str(ROOT))
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
