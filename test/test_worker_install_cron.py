# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/worker-install renders a cron line with no supervisor settings.

worker-supervisor reads max_workers / worker_agent / worker_options /
worker_command from ~/.neptune-memory/config.yaml as argparse defaults, and a
flag on its command line overrides config.yaml. So the cron line must carry
none of them, or config.yaml is silently shadowed for every supervisor that
cron starts.

The test runs the real script against a private fake ``crontab`` placed first
on PATH (it stores what was installed in a file), never the user's crontab.
"""
import os
import pathlib
import shlex
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
WORKER_INSTALL = REPO / "bin" / "worker-install"
MARKER = "# neptune-memory-supervisor"
SETTING_FLAGS = ("--max-workers", "--worker-agent", "--worker-options", "--worker-mode")

FAKE_CRONTAB = """#!/usr/bin/env bash
# Minimal crontab stand-in: -l prints the store (or "no crontab"), - installs stdin.
store="$FAKE_CRONTAB_STORE"
case "$1" in
  -l) if [ -f "$store" ]; then cat "$store"; else echo "no crontab for $USER" >&2; exit 1; fi ;;
  -)  cat > "$store" ;;
  *)  echo "fake crontab: unsupported argv: $*" >&2; exit 2 ;;
esac
"""

pytestmark = pytest.mark.skipif(sys.platform == "darwin",
                                reason="macOS uses the LaunchAgent path, not cron")


def _run_install(tmp_path, extra_env=None, existing=None):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "crontab"
    shim.write_text(FAKE_CRONTAB)
    shim.chmod(0o700)
    # worker-install falls back to bare `python3` when the repo has no .venv
    # (the package build fleet). That python3 lacks the package's deps, so
    # its config.yaml lookup fails and the NEPTUNE_WORKER_MAX check reports
    # "unreadable". Put a python3 first on PATH that runs the interpreter
    # executing these tests, with the runtime env it needs: on the package build that
    # interpreter is reached through ENVROOT / LD_LIBRARY_PATH and finds its
    # deps only through sys.path, all of which this test's clean env drops.
    py_shim = bindir / "python3"
    lines = ["#!/bin/sh"]
    for var in ("ENVROOT", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PYTHONHOME"):
        if os.environ.get(var):
            lines.append(f"{var}={shlex.quote(os.environ[var])}; export {var}")
    test_path = os.pathsep.join(p for p in sys.path if p)
    lines.append(f'PYTHONPATH="${{PYTHONPATH:+$PYTHONPATH{os.pathsep}}}"'
                 f"{shlex.quote(test_path)}; export PYTHONPATH")
    lines.append(f'exec {shlex.quote(sys.executable)} "$@"')
    py_shim.write_text("\n".join(lines) + "\n")
    py_shim.chmod(0o700)
    # Fail here, with the shim's own error, rather than as a misleading
    # "unreadable" warning further down.
    probe = subprocess.run(
        [str(py_shim), "-c", "import yaml, neptune_memory.config"],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path),
             "PYTHONPATH": str(REPO)},
        capture_output=True, text=True, timeout=60)
    assert probe.returncode == 0, f"python3 shim cannot import deps: {probe.stderr}"
    store = tmp_path / "crontab.store"
    if existing is not None:
        store.write_text(existing)
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "USER": os.environ.get("USER", "test"),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "FAKE_CRONTAB_STORE": str(store),
        "NEPTUNE_GRAPH_ID": "g-test0000",
    }
    env.update(extra_env or {})
    r = subprocess.run(["bash", str(WORKER_INSTALL), "install"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = [l for l in store.read_text().splitlines() if MARKER in l]
    assert len(lines) == 1, store.read_text()
    return lines[0], store.read_text(), r.stderr


def test_cron_line_carries_no_supervisor_settings(tmp_path):
    line, _, _ = _run_install(tmp_path)
    assert "worker-supervisor' --ensure-running" in line
    for flag in SETTING_FLAGS:
        assert flag not in line, f"{flag} would override config.yaml: {line}"
    assert "NEPTUNE_GRAPH_ID='g-test0000'" in line  # values are shell-quoted (F7)


def test_legacy_env_overrides_are_not_baked_in(tmp_path):
    # NEPTUNE_WORKER_* predate config.yaml; they must not reintroduce flags
    # into the cron line (config.yaml is the one place to set these).
    line, _, _ = _run_install(tmp_path, extra_env={
        "NEPTUNE_WORKER_MAX": "7",
        "NEPTUNE_WORKER_AGENT": "Other",
        "NEPTUNE_WORKER_OPTIONS": "--trust-all-tools --model x",
    })
    for flag in SETTING_FLAGS:
        assert flag not in line, line
    assert "--model x" not in line and "Other" not in line


def test_reinstall_replaces_an_old_flagged_line_and_keeps_others(tmp_path):
    old = ("0 * * * * /usr/bin/true # unrelated\n"
           "* * * * * python3 /x/worker-supervisor --ensure-running --max-workers 32 "
           "--worker-agent NeptuneMemory --worker-options=\"--trust-all-tools\" "
           f"{MARKER}\n")
    line, whole, _ = _run_install(tmp_path, existing=old)
    assert "/usr/bin/true # unrelated" in whole
    for flag in SETTING_FLAGS:
        assert flag not in line, line


def test_worker_max_env_that_disagrees_with_config_warns(tmp_path):
    # HOME is tmp_path, so config.yaml is absent and max_workers is the
    # config.py default; 7 differs from it.
    _, _, err = _run_install(tmp_path, extra_env={"NEPTUNE_WORKER_MAX": "7"})
    assert "NEPTUNE_WORKER_MAX=7 only sizes the live-dispatch staging pool" in err, err
    assert "supervisor.max_workers" in err


def test_worker_max_env_matching_config_is_quiet(tmp_path):
    # config.yaml is absent under the test HOME, so max_workers is the default.
    from neptune_memory.config import _DEFAULTS
    default_max = str(_DEFAULTS["supervisor"]["max_workers"])
    _, _, err = _run_install(tmp_path, extra_env={"NEPTUNE_WORKER_MAX": default_max})
    assert "NEPTUNE_WORKER_MAX" not in err, err
