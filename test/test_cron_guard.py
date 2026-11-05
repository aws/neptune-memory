# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The crontab guard is active for every test run."""
import os
import shutil
import subprocess

import pytest

import _cron_guard


def test_crontab_on_path_is_the_guard():
    found = shutil.which("crontab")
    assert found and os.path.dirname(found) == os.environ.get("NM_TEST_CRON_GUARD_DIR"), found


def test_list_reports_empty_and_write_is_refused_and_recorded(tmp_path):
    # A private copy of the shim, so this test's deliberate write lands in its
    # own log and never touches (or erases) the session's shared one.
    shim = tmp_path / "crontab"
    src = open(os.path.join(os.environ["NM_TEST_CRON_GUARD_DIR"], "crontab")).read()
    shim.write_text(src.replace(os.path.join(os.environ["NM_TEST_CRON_GUARD_DIR"], "violations.log"),
                                str(tmp_path / "violations.log")))
    shim.chmod(0o700)
    r = subprocess.run([str(shim), "-l"], capture_output=True, text=True)
    assert r.returncode == 1 and "no crontab" in r.stderr
    shared_before = _cron_guard.violations()
    r = subprocess.run([str(shim), "-r"], capture_output=True, text=True)
    assert r.returncode == 1
    assert "argv: -r" in (tmp_path / "violations.log").read_text()
    assert _cron_guard.violations() == shared_before


def test_write_via_path_lookup_is_recorded_in_the_shared_log(tmp_path):
    """The production shape: bare `crontab` resolved through PATH from another cwd."""
    # Never write through PATH unless PATH resolves to the guard (run alone
    # or with -k, a missing guard would otherwise replace a real crontab).
    found = shutil.which("crontab")
    assert found and os.path.dirname(found) == os.environ.get("NM_TEST_CRON_GUARD_DIR"), found
    before = _cron_guard.violations()
    log = os.path.join(os.environ["NM_TEST_CRON_GUARD_DIR"], "violations.log")
    try:
        r = subprocess.run(["sh", "-c", "echo x | crontab -"], cwd=tmp_path,
                           capture_output=True, text=True)
        assert r.returncode == 1
        after = _cron_guard.violations()
        assert after[len(before):].startswith("argv: -"), after[len(before):]
        assert not (tmp_path / "violations.log").exists()
    finally:
        # Always restore the shared log to what it held before this test, so
        # a failed assertion surfaces as itself, not as a session-wide
        # "crontab write attempted" (the suite runs sequentially).
        with open(log, "w") as f:
            f.write(before)


def test_a_planted_violation_fails_the_pytest_session(tmp_path):
    """End to end: a test that writes the crontab makes pytest exit non-zero.

    The child gets its OWN guard (guard env removed, PATH without the
    parent's guard dir), so its violation never lands in this session's log.
    """
    import sys
    test_dir = os.path.dirname(os.path.abspath(__file__))
    planted = tmp_path / "test_planted.py"
    # The planted test refuses to write unless PATH resolves to a guard, so a
    # child that failed to load the guard can never touch a real crontab.
    planted.write_text("import os, shutil, subprocess\n"
                       "def test_writes():\n"
                       "    found = shutil.which('crontab') or ''\n"
                       "    assert os.path.dirname(found) == os.environ.get('NM_TEST_CRON_GUARD_DIR'), found\n"
                       "    subprocess.run(['sh', '-c', 'echo x | crontab -'])\n")
    guard = os.environ["NM_TEST_CRON_GUARD_DIR"]
    env = {k: v for k, v in os.environ.items() if k != "NM_TEST_CRON_GUARD_DIR"}
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p != guard)
    # Prepend, never replace: the package build supplies pytest itself via PYTHONPATH.
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (test_dir, env.get("PYTHONPATH", "")) if p)
    # -p conftest loads this suite's conftest (guard install + sessionfinish)
    # for a test file outside test/. The child's guard is installed before
    # its test runs, so no real crontab is reachable.
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "-p", "conftest", str(planted)],
                       env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    assert r.returncode == 1, r.stdout[-2000:] + r.stderr[-2000:]
    # Only the child's sessionfinish prints this — proves the session failed
    # BECAUSE of the recorded write, not because the planted test errored.
    assert "crontab write attempted" in r.stderr + r.stdout, r.stdout[-2000:] + r.stderr[-2000:]


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-xvs", "-p", "no:cacheprovider"]))
