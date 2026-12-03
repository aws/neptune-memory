# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared isolation for the control-center suites (test_control_*.py).

Every control-center test runs against a throwaway HOME: the registry, the
backups, the daemon state, the kiro-cli agents dir, the Claude Code config
dir and the KiroCrew home all live under ``tmp_path``. Nothing a test does may
touch the developer's real ``~/.kiro``, ``~/.claude*``, ``~/.neptune-memory``
or ``~/.local`` (the goal contract's guardrail).

Tests that need a REAL harness binary that reads the real HOME for its login
(kiro-cli) keep HOME real but still redirect everything the control center
writes (``isolate(real_home=True)``) and use a workspace-local agent in a temp
project dir — never ``~/.kiro/agents``.

Usage::

    from _control_env import cc_env  # noqa: F401  (pytest fixture)

    def test_x(cc_env):
        cc_env.home, cc_env.control_dir, cc_env.run_cli(["graph", "list"])
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / "bin" / "neptune-memory"
sys.path.insert(0, str(REPO))

#: Whether this host has git. Some build hosts (AL2023 images) do not;
#: tests that drive real git repos skip there.
HAVE_GIT = shutil.which("git") is not None
needs_git = pytest.mark.skipif(not HAVE_GIT, reason="git is not installed")


def python_shim(path: Path) -> Path:
    """Write an executable *path* that runs the interpreter running the tests.

    A shell script, not a symlink: on some build hosts ``sys.executable``
    is a wrapper that starts the real interpreter through its dynamic loader,
    and a symlink to it under another name does not start.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    path.chmod(0o755)
    return path

#: Variables that would let a developer's real setup leak into a test.
_SCRUB = (
    "NEPTUNE_GRAPH_ID", "NEPTUNE_MEMORY_GRAPH", "NEPTUNE_ANALYTICS_ENDPOINT_URL",
    "NEPTUNE_MEMORY_S3_BUCKET", "NEPTUNE_MEMORY_AWS_PROFILE", "NEPTUNE_MEMORY_SCOPE_ID",
    "NEPTUNE_TASK_ID", "NEPTUNE_MEMORY_HOME", "NM_KIROCREW_DATA_DIR", "NM_KIROCREW_GATEWAY_PID",
    "KIROCREW_SESSION_KEY", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_CUSTOM_OAUTH_URL", "NEPTUNE_MEMORY_NO_AUTO_UPDATE",
    # Ambient AWS settings the control code reads from the environment
    #: cli.py's profile note (AWS_DEFAULT_PROFILE/AWS_PROFILE),
    # importers.ambient_region and doctor's region row (AWS_DEFAULT_REGION/
    # AWS_REGION), and envbuild's credential-sandbox probe
    # (SANDBOX_PASSTHROUGH_ENV). The CI image exports AWS_DEFAULT_REGION, and a
    # sandboxed developer shell exports the AWS file variables: either changes
    # what a test sees. A test that needs one sets it with monkeypatch.
    "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION",
    "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE",
    # services.index_socket_path prefers it over XDG_RUNTIME_DIR: a set one
    # would point a test at the developer's real episode-index socket.
    "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK",
)

#: Prefixes scrubbed the same way: AWS_ENDPOINT_URL / AWS_ENDPOINT_URL_<SVC>
#: (envbuild drops them in registry mode; a developer's localstack must not
#: reach any other path a test exercises).
_SCRUB_PREFIXES = ("AWS_ENDPOINT_URL",)


@dataclass
class CcEnv:
    root: Path
    home: Path
    control_dir: Path
    state_dir: Path
    claude_dir: Path
    kirocrew_home: Path
    episodes: Path

    def env(self, **extra) -> dict:
        e = dict(os.environ)
        e.update({k: str(v) for k, v in extra.items()})
        return e

    def run_cli(self, args, *, input_text: str | None = None, env_extra: dict | None = None,
                cwd: str | None = None, timeout: float = 120) -> subprocess.CompletedProcess:
        """Run the real launcher (bin/neptune-memory) as a subprocess."""
        return subprocess.run([str(LAUNCHER), *args], input=input_text, capture_output=True, text=True,
                              env=self.env(**(env_extra or {})), cwd=cwd or str(self.root),
                              timeout=timeout, check=False)

    def control_json(self) -> dict:
        p = self.control_dir / "control.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def safe_path(self) -> str:
        """PATH for a launcher subprocess that must find no harness CLI
        (kiro-cli, claude): the system dirs, after a dir holding only
        ``python3`` (the interpreter running the tests). The launcher needs
        Python 3.10-3.13, and a host's /usr/bin python3 can be older (the build
        fleet's is 3.7 or 3.9)."""
        shim = self.control_dir.parent / "pybin" / "python3"
        if not shim.exists():
            python_shim(shim)
        return f"{shim.parent}:/usr/bin:/bin"


def isolate(monkeypatch, tmp_path: Path, *, real_home: bool = False) -> CcEnv:
    for var in _SCRUB:
        monkeypatch.delenv(var, raising=False)
    # The edition's broker variables (none in the public edition).
    from neptune_memory.control import envbuild

    for var in envbuild.passthrough_env():
        monkeypatch.delenv(var, raising=False)
    for var in [k for k in os.environ if k.startswith(_SCRUB_PREFIXES)]:
        monkeypatch.delenv(var, raising=False)
    home = Path(os.path.expanduser("~")) if real_home else tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    if not real_home:
        monkeypatch.setenv("HOME", str(home))
    control = tmp_path / "control"
    state = tmp_path / "state"
    claude = tmp_path / "claude-config"
    crew = tmp_path / "kirocrew"
    episodes = tmp_path / "episodes"
    for d in (claude, crew, episodes):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", str(control))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    # Every other XDG_* the control code reads: the
    # episode-index socket (services.index_socket_path) and the systemd user
    # unit dir (services._systemd_user_dir, daemon). Left unset on macOS and
    # in CI, but a Linux desktop sets them to the real /run/user/<uid> and
    # ~/.config, which a test must never use. They live under the temp HOME
    # (XDG_CONFIG_HOME is its usual ~/.config, so units land where the suites
    # look for them); with a real HOME, under a dot dir of tmp_path instead.
    # Dot names, so no test's own tmp_path/<name> collides with them.
    xdg_base = tmp_path / ".xdg" if real_home else home
    runtime = xdg_base / ".xdg-runtime"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)  # 0700, as a real one is
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_base / ".config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("KIROCREW_HOME", str(crew))
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_DIR", str(episodes))
    # Units are rendered, never loaded into the real launchd/systemd.
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_LAUNCHD", "1")
    # No test binds the machine's real harness CLIs by accident; auto-bind tests opt in.
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_AUTO_BIND", "1")
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_SYSTEMD", "1")
    # The suites run from whatever checkout the developer has (often a linked
    # worktree on a feature branch): code-source checks see a usual checkout
    # unless a test says otherwise (the guard's own tests patch code_source).
    from neptune_memory.control import checkout as _checkout
    from neptune_memory.control import paths as _paths
    from neptune_memory.control import workeragent as _workeragent

    # setup, update and ensure_supervisor write the worker agent config into
    # THIS checkout (<repo>/.kiro/agents): a test aims that write at tmp_path,
    # which workeragent refuses as outside the checkout, so nothing reaches
    # the developer's tree. A fake checkout root a test builds is untouched.
    _real_config_path = _workeragent.config_path
    monkeypatch.setattr(_workeragent, "config_path", lambda root, agent: (
        tmp_path / ".repo-worker-agents" / f"{agent}.json"
        if Path(root).resolve() == REPO.resolve() else _real_config_path(root, agent)))
    monkeypatch.setattr(_checkout, "code_source", lambda root: {
        "root": str(root), "branch": "main", "sha": "0000000", "channel": "main", "worktree": False})
    # A checkout `neptune-memory setup` set up has a venv; a build host's
    # source tree has none. Code that needs this checkout's interpreter (hook
    # and supervisor spawns, doctor's install rows) then gets the running one,
    # so the suites test the same code on both.
    if _paths.venv_python(REPO) is None:
        real_venv_python = _paths.venv_python

        def _venv_python(root):
            if root is not None and os.path.realpath(root) == os.path.realpath(REPO):
                return Path(sys.executable)
            return real_venv_python(root)

        monkeypatch.setattr(_paths, "venv_python", _venv_python)
    return CcEnv(root=REPO, home=home, control_dir=control, state_dir=state, claude_dir=claude,
                 kirocrew_home=crew, episodes=episodes)


@pytest.fixture
def cc_env(monkeypatch, tmp_path):
    """Fully isolated: fake HOME and every control-center path under tmp_path."""
    return isolate(monkeypatch, tmp_path)


@pytest.fixture
def cc_env_real_home(monkeypatch, tmp_path):
    """Real HOME (for a logged-in kiro-cli), control-center paths still isolated."""
    return isolate(monkeypatch, tmp_path, real_home=True)
