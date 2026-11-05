# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/tmux/install symlinks tmux-window-create so it finds the checkout's .venv.

An installed copy in ~/.neptune-memory/bin cannot locate the repo, so its
neptune_memory import ran under a bare python3 and failed. The script now
follows its symlink back to bin/tmux/ (the bin/neptune-memory-mcp scheme)
and runs graph calls under $NM_ROOT/.venv/bin/python3; NEPTUNE_MEMORY_HOME
overrides the root.

Runs the real install with HOME in a temp dir (--no-cron), never the user's.
"""
import os
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
INSTALL = REPO / "bin" / "tmux" / "install"

pytestmark = pytest.mark.skipif(
    shutil.which("tmux") is None or shutil.which("jq") is None,
    reason="bin/tmux/install requires tmux and jq")


def _fake_venv_root(home):
    """A NEPTUNE_MEMORY_HOME whose .venv/bin/python3 exists (install checks it)."""
    root = home / "nmhome"
    py = root / ".venv" / "bin" / "python3"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("#!/bin/sh\nexec python3 \"$@\"\n"); py.chmod(0o755)
    return root


def _env(home, **extra):
    env = {"PATH": os.environ["PATH"], "HOME": str(home),
           "NEPTUNE_MEMORY_HOME": str(_fake_venv_root(home))}
    env.update(extra)
    return env


def _install(home):
    r = subprocess.run(["bash", str(INSTALL), "--no-cron"], env=_env(home),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    return home / ".neptune-memory" / "bin"


def test_window_create_is_linked_others_copied(tmp_path):
    bindir = _install(tmp_path)
    link = bindir / "tmux-window-create"
    assert link.is_symlink()
    assert link.resolve() == (REPO / "bin" / "tmux" / "tmux-window-create").resolve()
    # tmux-agent-scope imports neptune_memory too: linked the same way.
    scope_link = bindir / "tmux-agent-scope"
    assert scope_link.is_symlink()
    assert scope_link.resolve() == (REPO / "bin" / "tmux" / "tmux-agent-scope").resolve()
    other = bindir / "tmux-window-park"
    assert other.is_file() and not other.is_symlink()


def test_reinstall_does_not_write_through_a_link(tmp_path):
    """A copied script whose installed path is a symlink is replaced, not written through."""
    bindir = tmp_path / ".neptune-memory" / "bin"
    bindir.mkdir(parents=True)
    sentinel = tmp_path / "sentinel"
    sentinel.write_text("untouched\n")
    (bindir / "tmux-window-park").symlink_to(sentinel)
    _install(tmp_path)
    assert sentinel.read_text() == "untouched\n"
    assert not (bindir / "tmux-window-park").is_symlink()
    _install(tmp_path)  # idempotent re-run keeps the link
    assert (bindir / "tmux-window-create").is_symlink()


#: A template in the checkout, relative to bin/tmux/ (the script's own dir).
#: It does not exist relative to the test's cwd, so only the script's
#: checkout-relative lookup can find it.
CHECKOUT_TEMPLATE = "../../test/fixtures/tmux-template"


def test_linked_script_resolves_checkout(tmp_path):
    """Through the link, relative --template resolves in the checkout and the
    graph step uses $NEPTUNE_MEMORY_HOME/.venv (here missing -> registration
    fails naming the path, and the create exits non-zero)."""
    assert (INSTALL.parent / CHECKOUT_TEMPLATE / "template.json").is_file()
    assert not (tmp_path / CHECKOUT_TEMPLATE).exists()
    bindir = _install(tmp_path)
    nohome = tmp_path / "nohome"
    r = subprocess.run(
        [str(bindir / "tmux-window-create"), "--label", "lnk", "--dir",
         str(tmp_path / "d"), "--parked", "--template", CHECKOUT_TEMPLATE],
        env=_env(tmp_path, NEPTUNE_GRAPH_ID="local", NEPTUNE_MEMORY_HOME=str(nohome)),
        capture_output=True, text=True, timeout=60, cwd=tmp_path)
    assert r.returncode != 0
    assert "template directory not found" not in r.stderr, r.stderr
    assert f"no venv at {nohome}/.venv" in r.stderr, r.stderr


def test_install_refuses_without_venv(tmp_path):
    """The link would pin the fleet to a checkout that cannot run graph calls."""
    env = _env(tmp_path, NEPTUNE_MEMORY_HOME=str(tmp_path / "novenv"))
    r = subprocess.run(["bash", str(INSTALL), "--no-cron"], env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode != 0 and "No venv at" in r.stderr, r.stdout + r.stderr
    assert not (tmp_path / ".neptune-memory" / "bin" / "tmux-window-create").exists()


def test_install_replaces_regular_file_with_link(tmp_path):
    bindir = tmp_path / ".neptune-memory" / "bin"; bindir.mkdir(parents=True)
    (bindir / "tmux-window-create").write_text("old copy\n")
    r = subprocess.run(["bash", str(INSTALL), "--no-cron"], env=_env(tmp_path),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Replacing regular file" in r.stdout
    assert (bindir / "tmux-window-create").is_symlink()
    assert not list(bindir.glob(".tmux-window-create.*"))  # no temp left behind


def test_install_refuses_a_temporary_checkout(tmp_path):
    """Linking the fleet to a checkout under /tmp would break when it is deleted."""
    import tempfile
    top = pathlib.Path(tempfile.mkdtemp(dir="/tmp"))  # under /tmp whatever TMPDIR says
    try:
        repo = top / "checkout"
        shutil.copytree(REPO / "bin" / "tmux", repo / "bin" / "tmux", symlinks=True)
        home = tmp_path / "home"; home.mkdir()
        r = subprocess.run(["bash", str(repo / "bin" / "tmux" / "install"), "--no-cron"],
                           env=_env(home), capture_output=True, text=True, timeout=120)
        assert r.returncode != 0 and "temporary checkout" in r.stderr, r.stdout + r.stderr
        assert not (home / ".neptune-memory" / "bin" / "tmux-window-create").exists()
    finally:
        shutil.rmtree(top, ignore_errors=True)


def test_install_copies_pane_status_steering(tmp_path):
    """install puts the pane-status steering into ~/.kiro/steering/host/ verbatim, idempotently."""
    _install(tmp_path)
    dst = tmp_path / ".kiro" / "steering" / "host" / "tmux-pane-status.md"
    src = REPO / "bin" / "tmux" / "steering" / "tmux-pane-status.md"
    assert dst.read_bytes() == src.read_bytes()
    _install(tmp_path)  # re-run: still identical, no error
    assert dst.read_bytes() == src.read_bytes()
