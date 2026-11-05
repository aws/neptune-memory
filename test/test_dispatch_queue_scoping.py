# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression test: dispatch queue scoping by endpoint.

Verifies that the dispatch queue is isolated by NEPTUNE_ANALYTICS_ENDPOINT_URL
(host+port). This is a safety-critical invariant: _clean_dispatch_queue() kills
worker PIDs found in the queue, so it MUST be scoped to the test's own endpoint
and never cross-contaminate with workers belonging to other agents or graphs.

The scoping property guarantees:
  - Different endpoint URLs → different dispatch root directories
  - Operations (list_pending, list_active, find_pid) only see files in their root
  - The kill in _clean_dispatch_queue() is bounded to the correct root
"""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from neptune_memory.dispatch import (
    _dispatch_root,
    enqueue,
    list_pending,
    list_active,
    find_pid,
    unlink_pending,
    encode_task_iri,
)


class TestDispatchQueueScoping:
    """Verify dispatch queue directories are isolated by endpoint."""

    def test_different_ports_different_roots(self, tmp_path):
        """Two endpoints on different ports must produce different dispatch roots."""
        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9001",
            "HOME": str(tmp_path),
        }):
            root_a = _dispatch_root()

        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9002",
            "HOME": str(tmp_path),
        }):
            root_b = _dispatch_root()

        assert root_a != root_b, "Different ports must produce different roots"
        assert "9001" in str(root_a)
        assert "9002" in str(root_b)

    def test_different_graph_ids_different_roots(self, tmp_path):
        """Different graph IDs without endpoint URL produce different roots."""
        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "g-abc123",
            "HOME": str(tmp_path),
        }, clear=False):
            # Remove endpoint URL to use graph_id-based root
            env = dict(os.environ)
            env.pop("NEPTUNE_ANALYTICS_ENDPOINT_URL", None)
            with patch.dict(os.environ, env, clear=True):
                os.environ["NEPTUNE_GRAPH_ID"] = "g-abc123"
                os.environ["HOME"] = str(tmp_path)
                root_a = _dispatch_root()

            with patch.dict(os.environ, env, clear=True):
                os.environ["NEPTUNE_GRAPH_ID"] = "g-xyz789"
                os.environ["HOME"] = str(tmp_path)
                root_b = _dispatch_root()

        assert root_a != root_b, "Different graph IDs must produce different roots"

    def test_pending_files_scoped_to_root(self, tmp_path):
        """Files written to one dispatch root are invisible from another."""
        task_iri = "http://localhost:9001/task/T-test1234"

        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9001",
            "HOME": str(tmp_path),
        }):
            # Enqueue in port 9001's queue
            enqueue(task_iri)
            assert task_iri in list_pending()

        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9002",
            "HOME": str(tmp_path),
        }):
            # Port 9002's queue should be empty
            assert task_iri not in list_pending()
            assert list_pending() == []

    def test_pid_files_scoped_to_root(self, tmp_path):
        """PID files in one root are invisible from another root."""
        task_iri = "http://localhost:9001/task/T-test5678"

        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9001",
            "HOME": str(tmp_path),
        }):
            # Create a fake PID file
            root = _dispatch_root()
            pids_dir = root / "pids"
            pids_dir.mkdir(parents=True, exist_ok=True)
            pid_file = pids_dir / f"{encode_task_iri(task_iri)}.99999"
            pid_file.write_text("")

            # Visible from same root
            result = find_pid(task_iri)
            assert result is not None
            assert result[0] == 99999

        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9002",
            "HOME": str(tmp_path),
        }):
            # Invisible from different root
            result = find_pid(task_iri)
            assert result is None

    def test_clean_does_not_cross_roots(self, tmp_path):
        """Cleaning one root must not affect files in another root."""
        task_a = "http://localhost:9001/task/T-0000800e"
        task_b = "http://localhost:9002/task/T-0000801f"

        # Enqueue in both roots
        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9001",
            "HOME": str(tmp_path),
        }):
            enqueue(task_a)

        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9002",
            "HOME": str(tmp_path),
        }):
            enqueue(task_b)

        # Clean root for port 9001
        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9001",
            "HOME": str(tmp_path),
        }):
            for iri in list_pending():
                unlink_pending(iri)
            assert list_pending() == []

        # Port 9002's queue must be untouched
        with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "local",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9002",
            "HOME": str(tmp_path),
        }):
            assert task_b in list_pending()
