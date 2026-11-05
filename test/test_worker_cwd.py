#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test worker cwd behavior — can a Submit()-dispatched agent operate on a project directory?

This test does NOT require a graph container. It exercises the filesystem
permissions and cwd resolution that a real async worker encounters.

Scenarios tested:
1. Worker spawned with cwd=/tmp/run-dir CAN read/write the project dir via absolute paths
2. Worker spawned with cwd=/tmp/run-dir CANNOT find .kiro/ steering (no ancestor has it)
3. Worker spawned with cwd=project-dir CAN find .kiro/ steering
4. Worker spawned with cwd=project-dir CAN read/write project files with relative paths
5. Two workers sharing the same cwd can conflict on writes (motivation for serialization)

The test simulates what bin/worker-loop does: subprocess.Popen with explicit cwd and env.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_counts = {"pass": 0, "fail": 0}


def test(name):
    def decorator(fn):
        try:
            fn()
            print(f"  ✓ {name}")
            _counts["pass"] += 1
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            import traceback
            traceback.print_exc()
            _counts["fail"] += 1
    return decorator


# --- Helper: create a fake project workspace ---

def _create_fake_project(base_dir):
    """Create a minimal project structure with .kiro/ and AGENTS.md."""
    project = Path(base_dir) / "fake-project"
    project.mkdir(parents=True, exist_ok=True)

    # .kiro/steering
    kiro_dir = project / ".kiro" / "steering"
    kiro_dir.mkdir(parents=True, exist_ok=True)
    (kiro_dir / "test-steering.md").write_text("# Test Steering\nDo the right thing.\n")

    # .kiro/agents
    agents_dir = project / ".kiro" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)

    # AGENTS.md
    (project / "AGENTS.md").write_text("# Agent Bootstrap\nScope: S-test\n")

    # Source file
    src_dir = project / "src"
    src_dir.mkdir(exist_ok=True)
    (src_dir / "main.py").write_text("print('hello')\n")

    return project


# --- Helper script that simulates what the worker agent does ---

WORKER_SCRIPT = '''
import json, os, sys
from pathlib import Path

results = {}

# 1. Report cwd
results["cwd"] = os.getcwd()

# 2. Try to find .kiro/ by walking up from cwd
def find_kiro():
    p = Path.cwd()
    while p != p.parent:
        if (p / ".kiro").is_dir():
            return str(p / ".kiro")
        p = p.parent
    return None

results["kiro_found"] = find_kiro()

# 3. Try to read AGENTS.md from cwd
agents_md = Path("AGENTS.md")
results["agents_md_relative"] = agents_md.exists()

# 4. Try to read AGENTS.md from absolute path (passed via env)
target_dir = os.environ.get("TARGET_PROJECT_DIR", "")
if target_dir:
    abs_agents = Path(target_dir) / "AGENTS.md"
    results["agents_md_absolute"] = abs_agents.exists()

# 5. Try to write a file in cwd
try:
    Path("worker-output.txt").write_text("worker was here")
    results["write_cwd"] = True
except Exception as e:
    results["write_cwd"] = str(e)

# 6. Try to write a file in the target project dir
if target_dir:
    try:
        out = Path(target_dir) / "worker-output.txt"
        out.write_text("worker was here via absolute path")
        results["write_target_absolute"] = True
    except Exception as e:
        results["write_target_absolute"] = str(e)

# 7. Try to read src/main.py (relative — only works if cwd is project)
src_file = Path("src/main.py")
results["read_src_relative"] = src_file.exists()

# 8. Try to read src/main.py via absolute path
if target_dir:
    abs_src = Path(target_dir) / "src" / "main.py"
    results["read_src_absolute"] = abs_src.exists()

# 9. Check if .kiro/steering files are accessible
if results["kiro_found"]:
    steering_dir = Path(results["kiro_found"]) / "steering"
    results["steering_files"] = [f.name for f in steering_dir.iterdir()] if steering_dir.exists() else []
else:
    results["steering_files"] = []

print(json.dumps(results))
'''


def _run_worker_script(cwd, env_extra=None):
    """Run the worker script in a subprocess with the given cwd."""
    env = {**os.environ}
    if env_extra:
        env.update(env_extra)
    # Remove any existing NEPTUNE vars that would trigger graph connections
    for k in list(env.keys()):
        if k.startswith("NEPTUNE"):
            del env[k]

    proc = subprocess.Popen(
        [sys.executable, "-c", WORKER_SCRIPT],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(cwd), env=env,
        # This mirrors what worker-loop does:
        stdin=subprocess.DEVNULL, start_new_session=True
    )
    stdout, stderr = proc.communicate(timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(f"Worker script failed (rc={proc.returncode}): {stderr.decode()}")
    return json.loads(stdout.decode())


# ===========================================================================
# Tests
# ===========================================================================

print("\n" + "=" * 60)
print("  Worker CWD Behavior Tests")
print("=" * 60 + "\n")


@test("CWD-01: Worker in /tmp run-dir CANNOT find .kiro/ (no ancestor has it)")
def _():
    with tempfile.TemporaryDirectory() as base:
        project = _create_fake_project(base)
        run_dir = Path(tempfile.mkdtemp(prefix="worker-run-"))
        try:
            results = _run_worker_script(
                cwd=run_dir,
                env_extra={"TARGET_PROJECT_DIR": str(project)}
            )
            assert results["kiro_found"] is None, \
                f"Should NOT find .kiro/ from /tmp, but found: {results['kiro_found']}"
            assert results["agents_md_relative"] is False, \
                "Should NOT find AGENTS.md via relative path from /tmp"
        finally:
            # cleanup run_dir
            for f in run_dir.iterdir():
                f.unlink()
            run_dir.rmdir()


@test("CWD-02: Worker in /tmp run-dir CAN read project files via absolute path")
def _():
    with tempfile.TemporaryDirectory() as base:
        project = _create_fake_project(base)
        run_dir = Path(tempfile.mkdtemp(prefix="worker-run-"))
        try:
            results = _run_worker_script(
                cwd=run_dir,
                env_extra={"TARGET_PROJECT_DIR": str(project)}
            )
            assert results["agents_md_absolute"] is True, \
                "Should be able to read AGENTS.md via absolute path"
            assert results["read_src_absolute"] is True, \
                "Should be able to read src/main.py via absolute path"
        finally:
            for f in run_dir.iterdir():
                f.unlink()
            run_dir.rmdir()


@test("CWD-03: Worker in /tmp run-dir CAN write to project dir via absolute path")
def _():
    with tempfile.TemporaryDirectory() as base:
        project = _create_fake_project(base)
        run_dir = Path(tempfile.mkdtemp(prefix="worker-run-"))
        try:
            results = _run_worker_script(
                cwd=run_dir,
                env_extra={"TARGET_PROJECT_DIR": str(project)}
            )
            assert results["write_target_absolute"] is True, \
                f"Should be able to write to project dir: {results.get('write_target_absolute')}"
            # Verify the file actually exists
            written = project / "worker-output.txt"
            assert written.exists(), "Output file should exist in project dir"
            assert written.read_text() == "worker was here via absolute path"
        finally:
            for f in run_dir.iterdir():
                f.unlink()
            run_dir.rmdir()


@test("CWD-04: Worker with cwd=project-dir FINDS .kiro/ and AGENTS.md")
def _():
    with tempfile.TemporaryDirectory() as base:
        project = _create_fake_project(base)
        results = _run_worker_script(
            cwd=project,
            env_extra={"TARGET_PROJECT_DIR": str(project)}
        )
        assert results["kiro_found"] is not None, \
            "Should find .kiro/ when cwd is the project"
        assert str(project) in results["kiro_found"], \
            f"Found wrong .kiro/: {results['kiro_found']}"
        assert results["agents_md_relative"] is True, \
            "Should find AGENTS.md via relative path when cwd=project"
        assert results["read_src_relative"] is True, \
            "Should find src/main.py via relative path when cwd=project"


@test("CWD-05: Worker with cwd=project-dir CAN write with relative paths")
def _():
    with tempfile.TemporaryDirectory() as base:
        project = _create_fake_project(base)
        results = _run_worker_script(
            cwd=project,
            env_extra={"TARGET_PROJECT_DIR": str(project)}
        )
        assert results["write_cwd"] is True, \
            f"Should write to cwd: {results.get('write_cwd')}"
        written = project / "worker-output.txt"
        assert written.exists(), "Output file should exist in project (cwd)"


@test("CWD-06: Worker with cwd=project-dir gets steering files")
def _():
    with tempfile.TemporaryDirectory() as base:
        project = _create_fake_project(base)
        results = _run_worker_script(
            cwd=project,
            env_extra={"TARGET_PROJECT_DIR": str(project)}
        )
        assert "test-steering.md" in results["steering_files"], \
            f"Should find steering files: {results['steering_files']}"


@test("CWD-07: Worker-loop Popen pattern — cwd isolation matches production")
def _():
    """Replicate the exact Popen pattern from bin/worker-loop and verify cwd effect."""
    with tempfile.TemporaryDirectory() as base:
        project = _create_fake_project(base)
        run_dir = Path(tempfile.mkdtemp(prefix="worker-run-"))

        # Pattern 1: current worker-loop behavior (cwd=run_dir)
        # The agent is told "cd /path/to/project" in its task description
        # but its initial cwd is the run_dir
        script = f'''
import os, json, subprocess, sys
from pathlib import Path

# Simulate what the agent would do: try to cd to the project
target = "{project}"
try:
    os.chdir(target)
    results = {{
        "chdir_success": True,
        "new_cwd": os.getcwd(),
        "can_read_agents": Path("AGENTS.md").exists(),
        "can_find_kiro": (Path(".kiro")).is_dir(),
    }}
except Exception as e:
    results = {{"chdir_success": False, "error": str(e)}}

print(json.dumps(results))
'''
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, start_new_session=True,
            # This is what worker-loop does today:
            cwd=str(run_dir)
        )
        stdout, stderr = proc.communicate(timeout=10)
        try:
            for f in run_dir.iterdir():
                f.unlink()
            run_dir.rmdir()
        except OSError:
            pass

        assert proc.returncode == 0, f"Script failed: {stderr.decode()}"
        results = json.loads(stdout.decode())
        assert results["chdir_success"] is True, \
            f"Agent should be able to os.chdir to project: {results}"
        assert results["can_read_agents"] is True, \
            "After chdir, agent should see AGENTS.md"
        assert results["can_find_kiro"] is True, \
            "After chdir, agent should find .kiro/"


@test("CWD-08: Race — two workers writing same file in same dir conflict")
def _():
    """Demonstrate why we need serialization: concurrent writes corrupt state."""
    with tempfile.TemporaryDirectory() as base:
        project = _create_fake_project(base)
        target_file = project / "shared-state.txt"
        target_file.write_text("original")

        # Script that does read-modify-write (non-atomic)
        script = f'''
import time, os, sys
from pathlib import Path

f = Path("{target_file}")
# Read
content = f.read_text()
# Simulate work
time.sleep(0.1)
# Write (append worker identity)
worker_id = os.environ.get("WORKER_ID", "unknown")
f.write_text(content + f"\\nmodified by {{worker_id}}")
print(f"done: {{worker_id}}")
'''
        # Launch two workers concurrently targeting the same file
        procs = []
        for i in range(2):
            env = {**os.environ, "WORKER_ID": f"worker-{i}"}
            for k in list(env.keys()):
                if k.startswith("NEPTUNE"):
                    del env[k]
            p = subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(project), env=env,
                stdin=subprocess.DEVNULL, start_new_session=True
            )
            procs.append(p)

        for p in procs:
            p.wait(timeout=10)

        # Check result — one worker's write was lost (last-writer-wins)
        final = target_file.read_text()
        lines = [l for l in final.strip().split("\n") if l.startswith("modified")]
        # With concurrent non-atomic writes, only ONE worker's modification survives
        # (the second writer reads "original", sleeps, then overwrites what the first wrote)
        assert len(lines) == 1, \
            f"Expected exactly 1 modification to survive (race), got {len(lines)}: {final!r}"


# ===========================================================================
# Summary
# ===========================================================================

print(f"\n{'='*60}")
print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
print(f"{'='*60}\n")

if _counts["fail"]:
    sys.exit(1)
