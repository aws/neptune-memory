# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a test may hand a Python subprocess, and what a test host may lack.

Some runners give the interpreter its dependencies (mcp, boto3, pytest) only
on PYTHONPATH, not in its own site-packages. A child started with
``env["PYTHONPATH"] = str(ROOT)`` (the tree alone) or with no PYTHONPATH then
fails ``No module named 'mcp'`` / ``'pytest'``, although the same imports work
in-process. In a virtualenv with the dependencies installed the replacement
loses nothing, so the failure never shows there.

``child_pythonpath`` keeps the caller's own entries first, then the inherited
PYTHONPATH minus every directory that holds a ``neptune_memory`` package, so
no other copy (an installed build copy, another checkout) leaks into a child
that is meant to import one particular tree.

A source copy without ``.git`` (an archive or an export) and a host with no
``git`` binary are the other gaps. Tests that need one of those skip with the
reason, through the predicates below: tests run git through ``run_git`` (or
call ``require_git`` first), which skips the test with ``GIT_MISSING`` instead
of raising ``FileNotFoundError: 'git'``. A missing ``pip`` or a missing extra
is not skipped: the dev extra declares them, and their absence still fails.
"""
import os
import shutil
import subprocess
from pathlib import Path


def holds_neptune_memory(entry: str) -> bool:
    return (Path(entry) / "neptune_memory").exists()


def inherited_deps(pythonpath=None) -> list:
    """The inherited PYTHONPATH entries minus empty, missing and
    neptune_memory-holding ones (the parent's dependency path)."""
    raw = os.environ.get("PYTHONPATH", "") if pythonpath is None else pythonpath
    seen, out = set(), []
    for p in raw.split(os.pathsep):
        if p and p not in seen and os.path.isdir(p) and not holds_neptune_memory(p):
            seen.add(p)
            out.append(p)
    return out


def child_pythonpath(*first: str) -> str:
    """``first`` (the caller's own entries, in order) then the inherited deps."""
    head = [p for p in first if p]
    return os.pathsep.join(head + [p for p in inherited_deps() if p not in head])


GIT_MISSING = "git binary not available on this host"


def git_available() -> bool:
    """True when a ``git`` binary is on PATH."""
    return shutil.which("git") is not None


def require_git() -> None:
    """Skip the calling test (or fixture) when there is no ``git`` binary.
    Only for tests that cannot check anything without running git."""
    if not git_available():
        import pytest  # here, so the CI tools importing this module need no pytest
        pytest.skip(GIT_MISSING)


def run_git(args, **kwargs):
    """``subprocess.run(["git", *args], **kwargs)``, after ``require_git()``."""
    require_git()
    return subprocess.run(["git", *args], **kwargs)


def is_git_checkout(root) -> bool:
    """True when ``root`` itself is a git checkout (an archive or export of
    the source has no ``.git``) and a ``git`` binary can read it. ``root/.git``
    must exist, so a copy placed inside some other work tree does not count;
    with no git binary the answer is False even when ``.git`` exists.

    A ``.git`` that the git binary cannot read (dubious ownership, a broken
    repository, a timeout) raises instead of returning False: callers skip on
    False, and a real checkout must not turn its checks into silent skips."""
    if not os.path.exists(os.path.join(str(root), ".git")):
        return False
    if not git_available():
        return False
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"{root}/.git exists but git cannot read it: {e!r}") from e
    if r.returncode != 0 or r.stdout.strip() != "true":
        raise RuntimeError(f"{root}/.git exists but git cannot read it (rc={r.returncode}): "
                           f"{(r.stderr or r.stdout).strip()[:500]}")
    return True
