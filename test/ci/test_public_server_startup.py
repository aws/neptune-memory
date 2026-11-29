# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The public MCP server starts and lists its tools (hosted lane).

The public export carries no internal-only module and no edition companion
(``RESERVED_PATHS``). A core module that imports one unconditionally makes
``bin/mcp-server`` die at startup for every public user, while every unit
test that imports the module from the full source tree still passes. This
file builds a tree with only the public server's files (no reserved path,
no ``edition/``), starts ``bin/mcp-server`` from it as a host would, and
speaks MCP over stdio: ``initialize``, ``tools/list`` and a
``ServerVersion`` call, which must report edition ``oss``.

No graph, no network, no AWS credentials: ``NEPTUNE_GRAPH_ID=local`` skips
the credential check, and ``ServerVersion`` touches no graph.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.pyproject_version import pyproject_version  # noqa: E402
from tests.fleet_env import child_pythonpath  # noqa: E402

#: Seconds a startup reply may take; the import of the server is the slow
#: part (a cold import is a few seconds on a hosted runner).
REPLY_TIMEOUT = 90.0
#: The public server registers this many tools today; fewer means a tool
#: module failed to register. A floor, so adding tools needs no edit here.
MIN_TOOLS = 50


def _reserved_globs() -> list[str]:
    """``RESERVED_PATHS`` globs (paths only the internal edition ships)."""
    lines = (ROOT / "RESERVED_PATHS").read_text("utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]


def _glob_re(glob: str) -> "re.Pattern[str]":
    """``RESERVED_PATHS`` glob syntax: ``*`` stays within one path segment,
    ``**`` spans any number of segments."""
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _reserved(rel: str, globs: list[str]) -> bool:
    return any(_glob_re(g).match(rel) for g in globs)


def _public_server_tree(dest: Path) -> list[str]:
    """Copy the files the public server runs from, minus every reserved path.

    Returns the reserved paths that were left out, so the test can show it
    really ran without them.
    """
    globs = _reserved_globs()
    skipped = []
    # The package alone: the agent-facing guide the server loads as its MCP
    # instructions is package data (neptune_memory/MCP_API_GUIDE.md), so the
    # server must start with no resources/ directory beside it, as an
    # installed package does.
    for top in ("neptune_memory",):
        for src in sorted((ROOT / top).rglob("*")):
            rel = src.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or not src.is_file():
                continue
            if _reserved(rel, globs):
                skipped.append(rel)
                continue
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, out)
    for rel in ("bin/mcp-server", "pyproject.toml"):
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, out)
    return skipped


def _write_session(run_dir: Path) -> None:
    """The run directory's session file, as a launcher writes it (0700 dir,
    0600 file): the server requires one before it serves."""
    state = run_dir / "neptune-memory-state"
    state.mkdir(mode=0o700)
    f = state / "session-id"
    f.write_text("s-0123456789ab\n")
    f.chmod(stat.S_IRUSR | stat.S_IWUSR)


class _Stdio:
    """Line-delimited JSON-RPC over a child's stdin/stdout."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, msg: dict) -> None:
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def reply(self, rid: int) -> dict:
        deadline = time.monotonic() + REPLY_TIMEOUT
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"no reply to request {rid} in "
                                     f"{REPLY_TIMEOUT:.0f} s")
            try:
                line = self.lines.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                raise AssertionError(
                    f"server exited (code {self.proc.wait()}) before "
                    f"replying to request {rid}")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == rid:
                return msg


def _module_name(rel: str) -> str:
    return rel[:-3].replace("/", ".")


#: Runs ``bin/mcp-server`` from the copied tree as ``__main__``, after
#: dropping a development (editable) install's import hooks: setuptools'
#: editable finder resolves ``neptune_memory.<name>`` from the checkout it was
#: installed from, so without this a module left out of the copy would still
#: import from the source tree and the test could not fail. It then checks
#: that none of the left-out modules can be found before the server starts.
_BOOTSTRAP = r"""
import importlib.util, json, runpy, sys
tree, absent = sys.argv[1], json.loads(sys.argv[2])
def _editable(obj):
    mod = getattr(obj, "__module__", "") or getattr(type(obj), "__module__", "")
    return "__editable__" in mod
sys.meta_path[:] = [f for f in sys.meta_path if not _editable(f)]
sys.path_hooks[:] = [h for h in sys.path_hooks if not _editable(h)]
sys.path_importer_cache.clear()
sys.path.insert(0, tree)
for name in absent:
    if importlib.util.find_spec(name) is not None:
        sys.exit(f"bootstrap: left-out module {name} is still importable")
sys.argv = [tree + "/bin/mcp-server"]
runpy.run_path(tree + "/bin/mcp-server", run_name="__main__")
"""


def _with_inherited_deps(env: dict) -> dict:
    """Append the inherited dependency path to ``env["PYTHONPATH"]``, after
    any entries the caller set there, and return ``env``.

    The inherited path is taken minus every entry that holds a neptune_memory
    copy (so nothing points back at the source tree): where the interpreter
    finds mcp only there, the child needs it (tests/fleet_env.py). In a
    virtualenv it is usually empty. A caller's own PYTHONPATH is merged, not left to replace
    the deps, or the child would again fail ``No module named 'mcp'``."""
    merged = child_pythonpath(*env.get("PYTHONPATH", "").split(os.pathsep))
    if merged:
        env["PYTHONPATH"] = merged
    return env


def test_caller_pythonpath_keeps_the_inherited_deps(tmp_path, monkeypatch):
    deps, own = tmp_path / "deps", tmp_path / "own"
    deps.mkdir()
    own.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(deps))
    env = _with_inherited_deps({"PYTHONPATH": str(own)})
    assert env["PYTHONPATH"].split(os.pathsep) == [str(own), str(deps)]


def _start(tmp_path: Path, *, session_file: bool,
           extra_env: dict | None = None):
    """Start ``bin/mcp-server`` from a public copy; returns (proc, tree)."""
    tree = tmp_path / "tree"
    skipped = _public_server_tree(tree)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    if session_file:
        _write_session(run_dir)
    home = tmp_path / "home"
    home.mkdir()
    # Only what a host's MCP entry sets: no companion, no host session
    # variables, no PYTHONPATH pointing back at the source tree.
    env = {
        "HOME": str(home),
        "PATH": os.path.dirname(sys.executable) + os.pathsep + "/usr/bin:/bin",
        "NEPTUNE_GRAPH_ID": "local",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": str(tmp_path),
        **(extra_env or {}),
    }
    _with_inherited_deps(env)
    proc = subprocess.Popen(
        [sys.executable, "-c", _BOOTSTRAP, str(tree),
         json.dumps([_module_name(p) for p in skipped
                     if p.startswith("neptune_memory/") and p.endswith(".py")])],
        cwd=str(run_dir), env=env, text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE)
    return proc, tree


@pytest.fixture
def public_server(tmp_path):
    proc, tree = _start(tmp_path, session_file=True)
    rpc = _Stdio(proc)
    try:
        yield rpc, tree
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        err = proc.stderr.read() if proc.stderr else ""
        if err.strip():
            print(err[-4000:], file=sys.stderr)


def test_public_server_starts_and_lists_tools(public_server):
    rpc, tree = public_server
    # The copy holds no reserved path (in the internal source tree the copy
    # leaves them out; in the public export they are absent already).
    globs = _reserved_globs()
    copied = [p.relative_to(tree).as_posix() for p in tree.rglob("*")
              if p.is_file()]
    assert copied and not [p for p in copied if _reserved(p, globs)]

    rpc.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "public-startup-test", "version": "1"}}})
    init = rpc.reply(1)
    assert "result" in init, init
    assert init["result"]["serverInfo"]["name"], init
    # serverInfo.version is NeptuneMemory's version (pyproject's
    # project.version), not the mcp library's, which FastMCP sends when the
    # low-level server has no version of its own.
    assert init["result"]["serverInfo"].get("version") == pyproject_version(
        str(tree)), init
    rpc.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    rpc.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = rpc.reply(2)["result"]["tools"]
    names = {t["name"] for t in tools}
    assert len(names) >= MIN_TOOLS, sorted(names)
    assert "ServerVersion" in names

    rpc.send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
        "name": "ServerVersion", "arguments": {}}})
    res = rpc.reply(3)["result"]
    assert not res.get("isError"), res
    version = json.loads(res["content"][0]["text"])
    assert version["identity"]["edition"] == "oss", version
    # initialize and ServerVersion report the same version.
    assert version["version"] == init["result"]["serverInfo"]["version"], (
        version, init)


def test_public_server_without_session_file_fails_with_setup_hint(tmp_path):
    """No session file and no host thread: the launcher contract was not met,
    so the server exits 1 with the "run bin/setup" message and no traceback
    (the public edition names no host thread)."""
    proc, _tree = _start(tmp_path, session_file=False)
    try:
        _out, err = proc.communicate(timeout=REPLY_TIMEOUT)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 1, err[-4000:]
    assert "bin/setup" in err, err[-4000:]
    assert "Traceback" not in err, err[-4000:]
