# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/worker-install renders a LaunchAgent with no supervisor settings.

The macOS counterpart of test_worker_install_cron.py. worker-supervisor reads
max_workers / worker_agent / worker_options / worker_command from
~/.neptune-memory/config.yaml as argparse defaults, and a flag on its command
line overrides config.yaml. So the LaunchAgent's ProgramArguments must carry
none of them, or config.yaml is silently shadowed for every supervisor that
launchd starts.

Runs on any OS: private ``uname`` (prints Darwin) and ``launchctl`` (records
its argv) shims go first on PATH, and HOME is a temp dir, so the plist is
written under it and the user's real LaunchAgents are never touched.
"""
import os
import pathlib
import plistlib
import shlex
import subprocess
import sys

# Also tells ci/fargate/run-shard.py to run this file under pytest (it runs
# files without this import as plain scripts, where nothing executes).
import pytest  # noqa: F401

REPO = pathlib.Path(__file__).resolve().parent.parent
WORKER_INSTALL = REPO / "bin" / "worker-install"
LABEL = "com.amazon.neptune-memory.worker-supervisor"
SETTING_FLAGS = ("--max-workers", "--worker-agent", "--worker-options", "--worker-mode")

FAKE_UNAME = """#!/bin/sh
[ "$1" = "-s" ] && { echo Darwin; exit 0; }
exec /usr/bin/uname "$@"
"""

FAKE_LAUNCHCTL = """#!/bin/sh
echo "$*" >> "$FAKE_LAUNCHCTL_LOG"
exit 0
"""


def _shim(path, text):
    path.write_text(text)
    path.chmod(0o700)


def _run_install(tmp_path, extra_env=None):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _shim(bindir / "uname", FAKE_UNAME)
    _shim(bindir / "launchctl", FAKE_LAUNCHCTL)
    # Same python3 shim as test_worker_install_cron.py: the repo may have no
    # .venv (package build fleet), and the bare python3 there lacks the package deps
    # the NEPTUNE_WORKER_MAX check imports.
    lines = ["#!/bin/sh"]
    for var in ("ENVROOT", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PYTHONHOME"):
        if os.environ.get(var):
            lines.append(f"{var}={shlex.quote(os.environ[var])}; export {var}")
    test_path = os.pathsep.join(p for p in sys.path if p)
    lines.append(f'PYTHONPATH="${{PYTHONPATH:+$PYTHONPATH{os.pathsep}}}"'
                 f"{shlex.quote(test_path)}; export PYTHONPATH")
    lines.append(f'exec {shlex.quote(sys.executable)} "$@"')
    _shim(bindir / "python3", "\n".join(lines) + "\n")
    log = tmp_path / "launchctl.log"
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "USER": os.environ.get("USER", "test"),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        "FAKE_LAUNCHCTL_LOG": str(log),
        "NEPTUNE_GRAPH_ID": "g-test0000",
    }
    env.update(extra_env or {})
    r = subprocess.run(["bash", str(WORKER_INSTALL), "install"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "LaunchAgent installed" in r.stdout, r.stdout + r.stderr
    plist = tmp_path / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    with open(plist, "rb") as fh:
        doc = plistlib.load(fh)
    assert "bootstrap" in log.read_text()
    return doc, r.stdout, r.stderr


def test_launch_agent_carries_no_supervisor_settings(tmp_path):
    doc, out, _ = _run_install(tmp_path)
    argv = doc["ProgramArguments"]
    assert argv[1].endswith("worker-supervisor") and argv[2:] == ["--ensure-running"], argv
    for flag in SETTING_FLAGS:
        assert not any(a.startswith(flag) for a in argv), argv
    assert doc["EnvironmentVariables"]["NEPTUNE_GRAPH_ID"] == "g-test0000"
    assert "config.yaml" in out


def test_legacy_env_overrides_are_not_baked_in(tmp_path):
    doc, _, _ = _run_install(tmp_path, extra_env={
        "NEPTUNE_WORKER_MAX": "7",
        "NEPTUNE_WORKER_AGENT": "Other",
        "NEPTUNE_WORKER_OPTIONS": "--trust-all-tools --model x",
    })
    argv = " ".join(doc["ProgramArguments"])
    for flag in SETTING_FLAGS:
        assert flag not in argv, argv
    assert "--model x" not in argv and "Other" not in argv


def test_worker_max_env_that_disagrees_with_config_warns(tmp_path):
    _, _, err = _run_install(tmp_path, extra_env={"NEPTUNE_WORKER_MAX": "7"})
    assert "NEPTUNE_WORKER_MAX=7 only sizes the live-dispatch staging pool" in err, err


def test_worker_max_env_matching_config_is_quiet(tmp_path):
    from neptune_memory.config import _DEFAULTS
    default_max = str(_DEFAULTS["supervisor"]["max_workers"])
    _, _, err = _run_install(tmp_path, extra_env={"NEPTUNE_WORKER_MAX": default_max})
    assert "NEPTUNE_WORKER_MAX" not in err, err
