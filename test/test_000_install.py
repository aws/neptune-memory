# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify pip install . works and key modules are importable."""
import os, subprocess, sys, tempfile

import pytest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULES = ["vocab", "ia_schema", "bootstrap", "graph", "server"]


def test_pip_install_and_import():
    """One case: pytest counts it (T190), so a failed step fails the case
    rather than returning False."""
    with tempfile.TemporaryDirectory(prefix="nm-install-") as venv_dir:
        # Create venv
        r = subprocess.run([sys.executable, "-m", "venv", venv_dir],
                           capture_output=True, text=True)
        assert r.returncode == 0, f"venv creation failed: {r.stderr}"

        pip = os.path.join(venv_dir, "bin", "pip")
        py = os.path.join(venv_dir, "bin", "python3")

        # Install
        r = subprocess.run([pip, "install", "--quiet", PROJECT],
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, f"pip install . failed:\n{r.stdout}\n{r.stderr}"

        # Import each module via neptune_memory.*
        import_lines = "; ".join(
            f"from neptune_memory import {m}" for m in MODULES)
        r = subprocess.run([py, "-c", import_lines],
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"import failed:\n{r.stderr}"

    print(f"PASS: pip install . succeeded, {len(MODULES)} modules importable")


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts the
    # same case (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
