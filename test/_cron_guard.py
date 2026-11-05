# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep every test run away from the real crontab.

The user crontab is per-user, not per-HOME, so sandboxing HOME does not
protect it — and on a dev desktop it drives the real graph's supervisor
(`# neptune-memory-supervisor`), backups and credential refresh. A test run
once rewrote that line to a fake graph id and started a stray supervisor.

install() puts a `crontab` shim first on PATH for this process and every
child. The shim answers `crontab -l` with "no crontab" (exit 1, what cron
itself says for an empty table) and REFUSES every write, recording the
attempt — argv plus the calling process's command line — in a log. A test
that needs crontab behaviour must shim it itself; one that reaches the
shim's write path has found a production write path, and
violations() reports it so the run fails.
"""
import os
import stat
import tempfile
from pathlib import Path

_ENV_DIR = "NM_TEST_CRON_GUARD_DIR"

_SHIM = r"""#!/bin/sh
# NeptuneMemory test guard: never touch the real crontab.
if [ "$1" = "-l" ] && [ $# -eq 1 ]; then
  echo "no crontab for $(id -un 2>/dev/null || echo user)" >&2
  exit 1
fi
{
  printf 'argv:'; for a in "$@"; do printf ' %s' "$a"; done; printf '\n'
  printf 'caller: '; tr '\0' ' ' < /proc/$PPID/cmdline 2>/dev/null; printf '\n'
  printf 'cwd: %s\n---\n' "$(pwd)"
} >> "@LOG@"
echo "crontab write refused by NeptuneMemory test guard" >&2
exit 1
"""


def install() -> Path:
    """Idempotent: reuse the guard dir an ancestor process already installed."""
    existing = os.environ.get(_ENV_DIR)
    if existing and (Path(existing) / "crontab").exists():
        # Inherited — but a child may have reset PATH: keep the guard first.
        parts = os.environ.get("PATH", "").split(os.pathsep)
        if not parts or parts[0] != existing:
            os.environ["PATH"] = os.pathsep.join(
                [existing] + [p for p in parts if p and p != existing])
        return Path(existing)
    d = Path(tempfile.mkdtemp(prefix="nm-cron-guard-"))
    shim = d / "crontab"
    # Absolute log path baked in (no reliance on $0 resolution).
    shim.write_text(_SHIM.replace("@LOG@", str(d / "violations.log")))
    shim.chmod(stat.S_IRWXU)
    os.environ[_ENV_DIR] = str(d)
    os.environ["PATH"] = f"{d}{os.pathsep}{os.environ.get('PATH', '')}"
    return d


def violations() -> str:
    d = os.environ.get(_ENV_DIR)
    if not d:
        return ""
    log = Path(d) / "violations.log"
    return log.read_text() if log.exists() else ""
