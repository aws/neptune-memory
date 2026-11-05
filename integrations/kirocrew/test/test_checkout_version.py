# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the checkout freshness probe behind the Status card's version row.

Real git repositories in the isolated tmp tree — a stubbed ``subprocess.run``
would pin this suite to the exact argv the implementation happens to use, and
the states under test (ahead, behind, diverged, detached) are cheap to make
for real. ``ls-remote`` here talks to a local bare "origin", so no network.

@module test_checkout_version
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

import nmcore  # noqa: E402

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(not GIT, reason="git is not available")


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(  # noqa: S603
        [GIT, "-C", str(cwd), *args],
        capture_output=True, text=True, timeout=30, check=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
             "HOME": os.environ.get("HOME", "/tmp")},
    )
    return proc.stdout.strip()


@pytest.fixture()
def repos(tmp_path):
    """A bare origin on branch ``mainline`` and a checkout tracking it.

    The checkout carries the ``bin/setup`` marker ``_checkout_root`` requires,
    so pointing ``install_path`` at it makes it THE NeptuneMemory checkout.
    """
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=mainline", ".")
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "--initial-branch=mainline", ".")
    (seed / "bin").mkdir()
    (seed / "bin" / "setup").write_text("#!/bin/sh\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "seed")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "mainline")

    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "--branch", "mainline", str(origin), str(clone))
    _git(clone, "branch", "--set-upstream-to=origin/mainline", "mainline")
    return {"origin": origin, "seed": seed, "clone": clone}


def _probe(root: Path) -> dict:
    return nmcore.checkout_freshness({"install_path": str(root)}, timeout=15, fresh=True)


class TestStates:
    def test_current(self, repos):
        v = _probe(repos["clone"])
        assert v["state"] == "current", v
        assert v["local"] and v["local"] == v["remote"]
        assert v["branch"] == "mainline"
        assert v["on_mainline"] is True

    def test_behind_when_the_remote_moves(self, repos):
        (repos["seed"] / "new.txt").write_text("x", encoding="utf-8")
        _git(repos["seed"], "add", "-A")
        _git(repos["seed"], "commit", "-m", "remote moved")
        _git(repos["seed"], "push", "origin", "mainline")
        v = _probe(repos["clone"])
        assert v["state"] == "behind", v
        assert "Update code" in v["detail"]

    def test_ahead_on_local_commits(self, repos):
        (repos["clone"] / "local.txt").write_text("x", encoding="utf-8")
        _git(repos["clone"], "add", "-A")
        _git(repos["clone"], "commit", "-m", "local work")
        v = _probe(repos["clone"])
        assert v["state"] == "ahead", v

    def test_missing_when_there_is_no_checkout(self, tmp_path):
        v = _probe(tmp_path / "nope")
        assert v["state"] == "missing"
        assert "Fresh install" in v["detail"]

    def test_unknown_when_the_remote_is_gone(self, repos):
        _git(repos["clone"], "remote", "remove", "origin")
        v = _probe(repos["clone"])
        assert v["state"] == "unknown", v
        assert v["branch"] == "mainline"

    def test_a_side_branch_is_reported_and_not_on_mainline(self, repos):
        _git(repos["clone"], "checkout", "-b", "feature-x")
        v = _probe(repos["clone"])
        assert v["branch"] == "feature-x"
        assert v["mainline"] == "mainline"
        assert v["on_mainline"] is False

    def test_detached_head_is_named_not_errored(self, repos):
        sha = _git(repos["clone"], "rev-parse", "HEAD")
        _git(repos["clone"], "checkout", "--detach", sha)
        v = _probe(repos["clone"])
        assert v["branch"] == "(detached)"
        assert v["on_mainline"] is False


class TestCache:
    def test_the_result_is_cached_per_root_and_fresh_busts_it(self, repos, monkeypatch):
        cfg = {"install_path": str(repos["clone"])}
        nmcore.checkout_freshness(cfg, timeout=15, fresh=True)
        calls = []
        real = nmcore._checkout_freshness_uncached

        def counting(root, timeout):
            calls.append(root)
            return real(root, timeout)

        monkeypatch.setattr(nmcore, "_checkout_freshness_uncached", counting)
        nmcore.checkout_freshness(cfg, timeout=15)
        assert calls == [], "a warm cache must not re-probe the remote"
        nmcore.checkout_freshness(cfg, timeout=15, fresh=True)
        assert len(calls) == 1, "fresh=True must bust the cache"
