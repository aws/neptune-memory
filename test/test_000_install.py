# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify pip install . works and key modules are importable."""
import os, subprocess, sys, tempfile

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULES = ["vocab", "ia_schema", "bootstrap", "graph", "server"]


def test():
    with tempfile.TemporaryDirectory(prefix="nm-install-") as venv_dir:
        # Create venv
        r = subprocess.run([sys.executable, "-m", "venv", venv_dir],
                           capture_output=True, text=True)
        if r.returncode != 0:
            print(f"FAIL: venv creation failed: {r.stderr}")
            return False

        pip = os.path.join(venv_dir, "bin", "pip")
        py = os.path.join(venv_dir, "bin", "python3")

        # Install
        r = subprocess.run([pip, "install", "--quiet", PROJECT],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            print(f"FAIL: pip install . failed:\n{r.stdout}\n{r.stderr}")
            return False

        # Import each module via neptune_memory.*
        import_lines = "; ".join(
            f"from neptune_memory import {m}" for m in MODULES)
        r = subprocess.run([py, "-c", import_lines],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            print(f"FAIL: import failed:\n{r.stderr}")
            return False

    print(f"PASS: pip install . succeeded, {len(MODULES)} modules importable")
    return True


if __name__ == "__main__":
    ok = test()
    # One check; R12 needs a counted result line, not a "PASS:" line (T137).
    print(f"Results: {int(ok)} passed, {int(not ok)} failed")
    sys.exit(0 if ok else 1)
