#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression: episode-index paths must tolerate a symlinked $HOME.

Amazon dev desktops symlink /home/<user> -> /local/home/<user>. Deriving the
index path from a symlinked $HOME made _open_index's symlink guard reject that
benign ancestor, so the daemon never started. These are pure path/guard tests —
no Neptune container needed. Skips when the optional `tantivy` dependency
(episode-index extra) is absent, since daemon.py imports it at module top.

Each case is a pytest test; the cases skip when tantivy is absent.
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

# Test the WORKING-TREE source, not whatever neptune_memory is installed in
# site-packages (which may lag the checkout or omit the episode-index extra).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

tantivy = daemon = None
_IMPORT_ERROR = None
try:
    import tantivy  # noqa: F401  (episode-index extra)
    from neptune_memory.episode_index import daemon
except Exception as e:  # ImportError when the extra isn't installed
    _IMPORT_ERROR = f"{type(e).__name__}: {e}"

_failures = []


@pytest.fixture(autouse=True)
def _checks():
    """Skip without the extra; start each case with no failed checks.

    Every check of a case still runs (as in the script); the case ends
    with _assert_checks(), which fails it naming each failed check.
    """
    if _IMPORT_ERROR:
        pytest.skip(f"test_episode_index_symlink: {_IMPORT_ERROR}")
    _failures.clear()
    yield
    _failures.clear()


def _assert_checks():
    failed = list(_failures)
    assert not failed, f"{len(failed)} FAILED: {failed}"


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        _failures.append(name)


def _no_symlink_ancestor(path: str) -> bool:
    p = Path(path)
    return not any(part.is_symlink() for part in [p] + list(p.parents))


def test_paths_canonicalize_symlinked_home():
    with tempfile.TemporaryDirectory() as tmp:
        real_home = os.path.join(tmp, "real_home")
        os.makedirs(real_home)
        link_home = os.path.join(tmp, "link_home")
        os.symlink(real_home, link_home)  # /home/<user> -> /local/home/<user>
        old_home = os.environ.get("HOME")
        # Ensure the env overrides don't mask the default path under test.
        old_ip = os.environ.pop("NEPTUNE_MEMORY_EPISODE_INDEX_PATH", None)
        old_ed = os.environ.pop("NEPTUNE_MEMORY_EPISODE_DIR", None)
        os.environ["HOME"] = link_home
        try:
            ip = daemon._index_path()
            ed = daemon._episode_dir()
            check("index path resolves under the REAL home", ip.startswith(os.path.realpath(real_home)))
            check("index path has no symlinked ancestor", _no_symlink_ancestor(ip))
            check("episode dir has no symlinked ancestor", _no_symlink_ancestor(ed))
        finally:
            if old_home is not None:
                os.environ["HOME"] = old_home
            if old_ip is not None:
                os.environ["NEPTUNE_MEMORY_EPISODE_INDEX_PATH"] = old_ip
            if old_ed is not None:
                os.environ["NEPTUNE_MEMORY_EPISODE_DIR"] = old_ed
    _assert_checks()


def _schema():
    sb = tantivy.SchemaBuilder()
    sb.add_text_field("body", stored=True)
    return sb.build()


def test_open_index_succeeds_on_a_canonical_path():
    # The real fix lives in path derivation (_index_path realpaths $HOME), so
    # _open_index receives a canonical path and its strict guard passes.
    with tempfile.TemporaryDirectory() as tmp:
        idx_path = os.path.join(os.path.realpath(tmp), "episode-index")
        try:
            daemon._open_index(_schema(), idx_path)
            check("open_index creates the index on a canonical path", os.path.isdir(idx_path))
        except Exception as e:
            check(f"open_index succeeds on a canonical path (got {type(e).__name__}: {e})", False)
    _assert_checks()


def test_open_index_refuses_symlinked_ancestor():
    # The strict guard is intact: a symlink at ANY ancestor is refused, not
    # just at the leaf (preserves "never write through a planted symlink").
    with tempfile.TemporaryDirectory() as tmp:
        real_base = os.path.join(os.path.realpath(tmp), "real_base")
        os.makedirs(real_base)
        link_base = os.path.join(os.path.realpath(tmp), "link_base")
        os.symlink(real_base, link_base)  # a planted ancestor symlink
        idx_path = os.path.join(link_base, "sub", "episode-index")
        refused = False
        try:
            daemon._open_index(_schema(), idx_path)
        except RuntimeError as e:
            refused = "symlink" in str(e).lower()
        check("open_index refuses a symlinked ancestor", refused)
    _assert_checks()


def test_open_index_refuses_symlink_at_leaf():
    with tempfile.TemporaryDirectory() as tmp:
        real_base = os.path.join(os.path.realpath(tmp), "base")
        os.makedirs(real_base)
        elsewhere = os.path.join(os.path.realpath(tmp), "elsewhere")
        os.makedirs(elsewhere)
        # A pre-existing symlink where the index leaf would be must be refused.
        leaf = os.path.join(real_base, "episode-index")
        os.symlink(elsewhere, leaf)
        refused = False
        try:
            daemon._open_index(_schema(), leaf)
        except RuntimeError as e:
            refused = "symlink" in str(e).lower()
        check("open_index refuses a symlink at the leaf", refused)
    _assert_checks()


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
