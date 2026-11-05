# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep test runs out of production log and telemetry paths.

Tests used to write telemetry, audit records, supervisor.jsonl and
worker-metrics.jsonl under ~/.local/share/neptune-memory, mixing test
partitions and pytest traffic into production data. install() points every
such path at one temp dir before any test or subprocess starts; subprocesses
inherit it through the environment. Paths a caller has set explicitly are kept.
The dir is removed at exit by the process that created it (set
NM_KEEP_PATH_GUARD=1 to keep it for inspection).
"""
import atexit
import os
import shutil
import tempfile
from pathlib import Path

_ENV_DIR = "NM_TEST_PATH_GUARD_DIR"

# env var -> path relative to the guard dir
_PATHS = {
    "NEPTUNE_MEMORY_TELEMETRY_DIR": "telemetry",
    "NEPTUNE_MEMORY_AUDIT_DIR": "audit",
    "NEPTUNE_MEMORY_SUPERVISOR_LOG": "supervisor.jsonl",
    "NEPTUNE_MEMORY_WORKER_METRICS": "worker-metrics.jsonl",
    "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": "tool-events",
}
# Callers that build a subprocess env from scratch (env={...}) must start from
# os.environ, or they drop these paths.


def install() -> Path:
    """Idempotent: reuse the guard dir an ancestor process already installed."""
    existing = os.environ.get(_ENV_DIR)
    if existing and Path(existing).is_dir():
        d = Path(existing)
    else:
        d = Path(tempfile.mkdtemp(prefix="nm-path-guard-"))
        # Only the creating process cleans up; inheritors share the dir.
        if not os.environ.get("NM_KEEP_PATH_GUARD"):
            atexit.register(shutil.rmtree, str(d), True)
    os.environ[_ENV_DIR] = str(d)
    for var, rel in _PATHS.items():
        if not os.environ.get(var):
            os.environ[var] = str(d / rel)
    (d / "telemetry").mkdir(parents=True, exist_ok=True)
    (d / "audit").mkdir(parents=True, exist_ok=True)
    return d
