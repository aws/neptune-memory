# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Episode-index daemon fixes: umask after create_app, shutdown handler, and
the health-check socket path (episode_index __main__ and bin/setup)."""
import ast
import importlib
import os
import signal
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent


class TestUmaskAfterCreateApp:
    """#4: umask must be set AFTER create_app to avoid breaking mkdir."""

    def test_umask_after_create_app(self):
        """Parse __main__.py AST and verify os.umask call comes after create_app call."""
        src = (ROOT / "neptune_memory" / "episode_index" / "__main__.py").read_text()
        tree = ast.parse(src)

        # Find the main() function
        main_fn = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "main":
                main_fn = node
                break
        assert main_fn, "main() function not found"

        # Walk statements in order, find line of create_app and umask
        create_app_line = None
        umask_line = None
        for node in ast.walk(main_fn):
            if isinstance(node, ast.Call):
                # create_app(...)
                func = node.func
                if isinstance(func, ast.Name) and func.id == "create_app":
                    create_app_line = node.lineno
                elif isinstance(func, ast.Attribute) and func.attr == "umask":
                    umask_line = node.lineno

        assert create_app_line is not None, "create_app() call not found in main()"
        assert umask_line is not None, "os.umask() call not found in main()"
        assert umask_line > create_app_line, (
            f"os.umask (line {umask_line}) must come AFTER create_app (line {create_app_line})"
        )


class TestShutdownRegistered:
    """#3: _shutdown must be registered via atexit and SIGTERM."""

    def test_shutdown_registered_in_source(self):
        """Parse __main__.py and verify atexit.register is present with idempotency guard."""
        src = (ROOT / "neptune_memory" / "episode_index" / "__main__.py").read_text()
        assert "atexit" in src, "atexit not imported in __main__.py"
        assert "atexit.register" in src, "atexit.register not called in __main__.py"
        assert "_shutdown_done" in src, "No idempotency guard in shutdown handler"

    def test_shutdown_import(self):
        """_shutdown must be imported in __main__.py."""
        src = (ROOT / "neptune_memory" / "episode_index" / "__main__.py").read_text()
        assert "_shutdown" in src, "_shutdown not imported in __main__.py"

    def test_fd_captured_from_acquire_lock(self):
        """fd from _acquire_lock must be captured (not discarded)."""
        src = (ROOT / "neptune_memory" / "episode_index" / "__main__.py").read_text()
        # Must assign result: fd = _acquire_lock(...) or similar
        tree = ast.parse(src)
        found_assignment = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                if isinstance(node.value, ast.Call):
                    func = node.value.func
                    if isinstance(func, ast.Name) and func.id == "_acquire_lock":
                        found_assignment = True
                    elif isinstance(func, ast.Attribute) and func.attr == "_acquire_lock":
                        found_assignment = True
        assert found_assignment, "_acquire_lock() return value not captured"


class TestHealthCheckSocketPath:
    """#5: _health_check_daemon must respect NEPTUNE_MEMORY_EPISODE_INDEX_SOCK."""

    def test_health_check_uses_env_var(self):
        """bin/setup _health_check_daemon must use shared _sock_path from client.py."""
        src = (ROOT / "bin" / "setup").read_text()
        assert "_sock_path" in src, (
            "_health_check_daemon does not import _sock_path from client.py"
        )
