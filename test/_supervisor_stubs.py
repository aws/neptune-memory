# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stub-loaded bin/worker-supervisor for unit tests (not a test module).

Imports the supervisor with mocked graph/server/dispatch/config modules so a
phase can be exercised without a graph. Kept from the retired
test_worker_supervisor.py (mainline replaced its tests with test_supervisor_e2e).
"""
import argparse
import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from unittest import mock

# ── Import worker-supervisor (no .py extension) via importlib ─────────

_SUPERVISOR_PATH = str(
    Path(__file__).resolve().parent.parent / "bin" / "worker-supervisor"
)


def _build_stubs():
    """Create stub modules for neptune_memory.* — reusable dict for patch.dict."""
    dispatch_stub = types.ModuleType("neptune_memory.dispatch")
    dispatch_stub._dispatch_root = mock.MagicMock(return_value=Path("/tmp/fake-dispatch"))
    dispatch_stub._ensure_dirs = mock.MagicMock()
    dispatch_stub.encode_task_iri = mock.MagicMock()
    dispatch_stub.decode_task_iri = mock.MagicMock()
    dispatch_stub.accept = mock.MagicMock()
    dispatch_stub.unlink_pending = mock.MagicMock()
    dispatch_stub.unlink_active = mock.MagicMock()
    dispatch_stub.migrate_bare = mock.MagicMock(return_value="migrated")
    dispatch_stub.create_pid = mock.MagicMock()
    dispatch_stub.find_pid = mock.MagicMock(return_value=None)
    dispatch_stub.split_entry = mock.MagicMock(side_effect=lambda f: (f, 0))
    dispatch_stub.list_active_entries = mock.MagicMock(return_value=[])
    dispatch_stub.unlink_pid = mock.MagicMock()
    dispatch_stub.list_pending = mock.MagicMock(return_value=[])
    dispatch_stub.list_active = mock.MagicMock(return_value=[])
    dispatch_stub.process_alive_with_pid_file = mock.MagicMock()
    dispatch_stub.read_pid_starttime = mock.MagicMock()
    dispatch_stub._read_starttime = mock.MagicMock()
    dispatch_stub.STAGING_POOL_SIZE = 4
    dispatch_stub.staging_slot_dir = mock.MagicMock(side_effect=lambda n: Path(f"/nonexistent/slot-{n}"))
    dispatch_stub.signal_worker = mock.MagicMock(return_value=False)
    dispatch_stub.worker_dead = mock.MagicMock(return_value=True)
    dispatch_stub.unlink_kill_marker = mock.MagicMock()
    # The supervisor writes this protocol number in supervisor.meta
    dispatch_stub.BACKFILL_V2_RUNNER = 1

    graph_stub = types.ModuleType("neptune_memory.graph")
    graph_stub._raw_query = mock.MagicMock(return_value=[])
    graph_stub._task_label_match = mock.MagicMock(return_value="TRUE")
    graph_stub._resolve_id = mock.MagicMock(side_effect=lambda x: x)
    graph_stub._link_session_to_task = mock.MagicMock()

    server_stub = types.ModuleType("neptune_memory.server")
    server_stub.Claim = mock.MagicMock(return_value='{"error": "not_found"}')
    server_stub.TaskUpdate = mock.MagicMock()
    server_stub.TaskGet = mock.MagicMock()

    vocab_stub = types.ModuleType("neptune_memory.vocab")
    vocab_stub.MEMORY_STATUS = "memory:status"
    vocab_stub.MEMORY_CLAIMED_AT = "memory:claimed_at"
    vocab_stub.MEMORY_DISPATCH_GEN = "memory:dispatch_gen"
    vocab_stub.DCTERMS_MODIFIED = "dcterms:modified"
    vocab_stub.DCTERMS_REQUIRES = "dcterms:requires"
    vocab_stub.STATUS_ACTIVE = "memory:status-active"
    vocab_stub.STATUS_BACKLOG = "memory:status-backlog"
    vocab_stub.STATUS_DONE = "memory:status-done"
    vocab_stub.STATUS_FAILED = "memory:status-failed"
    vocab_stub.STATUS_SUPERSEDED = "memory:status-superseded"
    vocab_stub.STATUS_BLOCKED = "memory:status-blocked"
    vocab_stub.SKOS_CONCEPT = "skos:Concept"
    vocab_stub.SKOS_PREF_LABEL = "skos:prefLabel"
    vocab_stub.RDFS_LABEL = "rdfs:label"
    vocab_stub.MEMORY_OUTCOME = "memory:outcome"
    vocab_stub.MEMORY_COMPLETED_AT = "memory:completed_at"
    vocab_stub.MEMORY_ASSIGNED_TO = "memory:assigned_to"

    config_stub = types.ModuleType("neptune_memory.config")
    config_stub.WORKER_BACKENDS = ("kiro", "kiro-v2", "kiro-v3", "strands")

    class _ConfigError(ValueError):
        pass
    config_stub.ConfigError = _ConfigError
    config_stub.get_supervisor_config = mock.MagicMock(return_value={
        "max_workers": 4,
        "worker_agent": "NeptuneMemory",
        "worker_options": "--trust-all-tools",
        "worker_mode": "kiro",
    })

    return {
        "neptune_memory": types.ModuleType("neptune_memory"),
        "neptune_memory.dispatch": dispatch_stub,
        "neptune_memory.graph": graph_stub,
        "neptune_memory.server": server_stub,
        "neptune_memory.vocab": vocab_stub,
        "neptune_memory.config": config_stub,
    }


def _load_supervisor():
    """Load bin/worker-supervisor as a module, stubbing heavy imports.

    Uses patch.dict(sys.modules, ...) so stubs are automatically cleaned
    up after loading — no persistent pollution of sys.modules.
    """
    stubs = _build_stubs()

    loader = importlib.machinery.SourceFileLoader(
        "worker_supervisor", _SUPERVISOR_PATH
    )
    spec = importlib.util.spec_from_loader(
        "worker_supervisor", loader, origin=_SUPERVISOR_PATH
    )
    mod = importlib.util.module_from_spec(spec)

    # The script uses __file__ for sys.path manipulation and Path resolution.
    mod.__file__ = _SUPERVISOR_PATH

    # Stubs are installed only during exec_module and cleaned up after.
    # The loaded module object retains references to the stub objects
    # it imported (in its own namespace), but sys.modules is restored.
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(mod)
    return mod


_sup = _load_supervisor()

