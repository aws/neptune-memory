# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R2: the public core works from an export tree with nothing internal.

The tree under test is chosen in this order:

1. ``NM_PUBLIC_CORE_EXPORT_TREE``: a directory ``oss-sync export`` wrote
   (the Stage C run points it at the real-tree export);
2. in the internal tree: the public export of HEAD that
   ``ci.sync.export_tree.build`` writes to a temporary directory (the
   default-deny selection of ``edition/export.d`` under the default open
   decisions, plus the ``.nm-public-export`` marker setup.py requires).
   ``oss-sync export`` (``ci/sync/export.py``, T30) is not used here: on the
   real tree its gate refuses until the Stage C scrub (license hashes,
   private markers), and the tree it writes carries no
   ``.nm-public-export``;
3. in the public tree: the checkout itself, which is an export.

On that tree:

* no KEEP-INTERNAL path of the coupling inventory, no path ``RESERVED_PATHS``
  (or, in the internal tree, ``edition/PATHS``) reserves for the internal
  edition, no companion package, and no file naming the internal tool
  server's ``@``-prefix (:data:`INTERNAL_TOOL_PREFIX`);
* ``pip install`` of the tree into a fresh venv, from public PyPI only,
  exits 0; every ``neptune_memory`` module imports there (a module that
  needs an optional extra, :data:`EXTRA_MODULES`, imports once that extra
  is installed), and the companion package does not (checked where its
  name is known, the internal tree);
* ``bin/setup --help`` exits 0 under that venv;
* the installed ``neptune-memory-mcp`` answers MCP ``initialize`` and
  ``tools/list`` over stdio with exactly the tools ``neptune_memory/server.py``
  in the tree registers.

Needs network access to pypi.org (registry lane H; trusted shards have no
internet). No graph (``NEPTUNE_GRAPH_ID=local``), no AWS credentials (a
minimal environment with a temporary HOME), no internal service.
"""
from __future__ import annotations

import ast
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
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_INDEX = "https://pypi.org/simple"
PUBLIC_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})
ENV_TREE = "NM_PUBLIC_CORE_EXPORT_TREE"
#: Seconds an MCP reply may take (a cold server import is a few seconds).
REPLY_TIMEOUT = 90.0


def _internal_tree():
    """``ci.sync.export_tree``, the export classifier's module, where it
    exists (the internal tree); None in the public tree."""
    if not (ROOT / "ci" / "sync" / "export_tree.py").is_file():
        return None
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from ci.sync import export_tree
    return export_tree


def _companion() -> str | None:
    """The internal companion package's name, known only where the export
    classifier is (the internal tree); None in the public tree, which must
    not name it (test/ci/test_public_lint.py)."""
    if not (ROOT / "ci" / "sync" / "export_tree.py").is_file():
        return None
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from ci.sync.export_tree import COMPANION
    return COMPANION


COMPANION = _companion()
#: The internal tool server's prefix in agent configs (test-plan R2). Built
#: from two parts so this public file does not itself contain it.
INTERNAL_TOOL_PREFIX = b"@builder" + b"-mcp"
#: Modules that need an optional extra of pyproject.toml: module ->
#: (extra, the top-level import a base install lacks). With ``pip install .``
#: such a module may fail only with that ModuleNotFoundError; the test then
#: installs the extra into a second venv and imports every module there.
EXTRA_MODULES = {"neptune_memory.web": ("web", "fastapi")}

#: Whole files and directories the coupling inventory
#: (features/github-oss/research/coupling-inventory.md) marks KEEP-INTERNAL
#: and that stay internal. Three of its KEEP-INTERNAL rows were scrubbed and
#: exported instead, so they are not here: setup.cfg (internal build keys dropped,
#: 3a1de945), integrations/kirocrew/test/test_admin.py (internal names
#: removed, 190013a8) and designs/ (its row allows a scrub).
KEEP_INTERNAL_FILES = (
    "Config",
    ".ci-p8-config.json",
    "AWS-CREDENTIALS.md",
    "CHANGELOG.md",
    "bin/test-container",
    "neptune_memory/auth_check.py",
    "tests/nm-test-runner",
    "test/test_auth_check.py",
    "test/test_sandbox_credential_hints.py",
    "test/test_setup_builder_mcp.py",
    "test/test_fargate_ci_lib.py",
    "features/fargate-ci-headless-auth.md",
) + tuple(getattr(_internal_tree(), "INTERNAL_ONLY_FILES", ()))
# The internal tree adds KEEP-INTERNAL files whose names no public file may
# spell (ci.sync.export_tree.INTERNAL_ONLY_FILES, T266).
KEEP_INTERNAL_DIRS = (
    "bin/tmux/templates/neptune-monorepo-worker/",
    ".kiro/steering/neptune-memory/skills/fargate-ci-setup/",
    "ci/",
    "docker/",
    "design/",
    "edition/",
    "features/github-oss/",
)
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>)\]]*")


# --- the tree ---------------------------------------------------------------


@pytest.fixture(scope="module")
def tree(tmp_path_factory) -> Path:
    given = os.environ.get(ENV_TREE)
    if given:
        path = Path(given).resolve()
        assert (path / "pyproject.toml").is_file(), f"{ENV_TREE}={given} is not an export tree"
        return path
    if (ROOT / "ci" / "sync" / "export_tree.py").is_file():
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from ci.sync import export_tree

        dest = tmp_path_factory.mktemp("r2") / "export"
        export_tree.build(dest, repo=ROOT, rev="HEAD")
        return dest
    return ROOT


def _files(root: Path) -> list[str]:
    out = []
    for p in root.rglob("*"):
        rel = p.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/") or "__pycache__" in rel:
            continue
        if p.is_file() or p.is_symlink():
            out.append(rel)
    return sorted(out)


def _globs(path: Path) -> list[str]:
    lines = path.read_text("utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


def _glob_re(glob: str) -> "re.Pattern[str]":
    """``RESERVED_PATHS`` / ``edition/PATHS`` syntax: ``*`` stays within a
    segment, ``**`` spans segments."""
    out, i = [], 0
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


# --- environment --------------------------------------------------------------


def _min_env(home: Path, path: str = "/usr/bin:/bin", **extra: str) -> dict:
    """A minimal environment: no AWS, NEPTUNE_*, KIRO*, PIP_*/UV_* or venv
    variable from the caller, and a HOME with no ~/.aws."""
    env = {"PATH": path, "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
    env.update(extra)
    return env


def _foreign_urls(log: str) -> list[str]:
    bad = []
    for url in _URL.findall(log):
        parts = urlsplit(url)
        if parts.scheme == "file" and not parts.hostname:
            continue
        if parts.scheme != "https" or parts.hostname not in PUBLIC_HOSTS:
            bad.append(url)
    return sorted(set(bad))


def _install(src: Path, work: Path, extras: str = "") -> Path:
    """A fresh venv in ``work`` with ``pip install src[extras]`` from public
    PyPI only (``--isolated``: no pip config or PIP_* variable is read)."""
    work.mkdir(parents=True, exist_ok=True)
    home = work / "home"
    home.mkdir(exist_ok=True)
    v = work / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(v)], check=True,
                   capture_output=True, timeout=300)
    target = f"{src}[{extras}]" if extras else str(src)
    proc = subprocess.run(
        [str(v / "bin" / "python"), "-m", "pip", "install", "-v", "--isolated",
         "--disable-pip-version-check", "--index-url", PUBLIC_INDEX, target],
        capture_output=True, text=True, timeout=1500, cwd=str(work), env=_min_env(home))
    log = proc.stdout + proc.stderr
    assert proc.returncode == 0, log[-4000:]
    assert _foreign_urls(log) == []
    return v


@pytest.fixture(scope="module")
def venv(tree, tmp_path_factory) -> Path:
    """A fresh venv with ``pip install <tree>`` (no extra)."""
    work = tmp_path_factory.mktemp("r2-venv")
    # Install from a copy so the build leaves nothing in the tree under test.
    # The copy keeps .git: the tree's .nm-public-export is constant text with
    # no manifest, so setup.py builds it only in git mode (a checkout whose
    # HEAD tracks the marker); a tree with no .git builds only as an sdist.
    src = work / "src"
    shutil.copytree(tree, src, symlinks=True)
    return _install(src, work)


# --- tests --------------------------------------------------------------------


def test_export_tree_has_no_keep_internal_path(tree):
    files = _files(tree)
    fileset = set(files)
    # Not vacuous: the tree holds the public core.
    for must in ("pyproject.toml", "RESERVED_PATHS", "bin/setup", "neptune_memory/server.py"):
        assert must in fileset, must
    assert [f for f in KEEP_INTERNAL_FILES if f in fileset] == []
    assert [f for f in files if f.startswith(KEEP_INTERNAL_DIRS)] == []
    if COMPANION:
        assert [f for f in files if f.split("/")[0] == COMPANION or f"/{COMPANION}/" in f] == []
    reserved = [_glob_re(g) for g in _globs(tree / "RESERVED_PATHS")]
    assert reserved, "RESERVED_PATHS has no glob"
    assert [f for f in files if any(r.match(f) for r in reserved)] == []
    if tree != ROOT and (ROOT / "edition" / "PATHS").is_file():
        internal = [_glob_re(g) for g in _globs(ROOT / "edition" / "PATHS")]
        assert [f for f in files if any(r.match(f) for r in internal)] == []
        # Not vacuous: the source the tree came from has the internal paths.
        src = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True,
                             text=True, check=True).stdout.splitlines()
        present = [f for f in KEEP_INTERNAL_FILES if f in src]
        assert len(present) >= 5, present
        assert any(f.startswith("edition/") for f in src)
    naming = [f for f in files
              if (tree / f).is_file() and INTERNAL_TOOL_PREFIX in (tree / f).read_bytes()]
    assert naming == []


_IMPORT_ALL = r"""
import importlib, json, pkgutil, sys, traceback
import neptune_memory
names, failed = [], {}
for m in pkgutil.walk_packages(neptune_memory.__path__, "neptune_memory."):
    if m.name.rsplit(".", 1)[-1] == "__main__":
        continue  # a __main__ module runs its program; it is run, not imported
    names.append(m.name)
for name in ["neptune_memory", *names]:
    try:
        importlib.import_module(name)
    except BaseException:
        failed[name] = traceback.format_exc()[-1500:]
companion = False
if len(sys.argv) > 1:
    try:
        importlib.import_module(sys.argv[1])
        companion = True
    except ImportError:
        pass
print(json.dumps({"modules": ["neptune_memory", *names], "failed": failed,
                  "companion": companion, "file": neptune_memory.__file__}))
"""


def _tree_modules(tree: Path) -> set[str]:
    out = set()
    for p in (tree / "neptune_memory").rglob("*.py"):
        parts = list(p.relative_to(tree).with_suffix("").parts)
        if parts[-1] == "__main__":
            continue
        if parts[-1] == "__init__":
            parts.pop()
        out.add(".".join(parts))
    return out


def _import_all(venv: Path, cwd: Path) -> dict:
    home = cwd / "home"
    home.mkdir(exist_ok=True)
    proc = subprocess.run(
        [str(venv / "bin" / "python"), "-c", _IMPORT_ALL, *([COMPANION] if COMPANION else [])],
        capture_output=True, text=True, timeout=600, cwd=str(cwd),
        env=_min_env(home, path=f"{venv / 'bin'}:/usr/bin:/bin", NEPTUNE_GRAPH_ID="local",
                     AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true"))
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_clean_venv_install_imports_every_module(tree, venv, tmp_path):
    doc = _import_all(venv, tmp_path)
    # The installed package, not the tree, was imported.
    assert str(venv) in doc["file"], doc["file"]
    # Every module of the tree's package was installed and tried.
    assert set(doc["modules"]) == _tree_modules(tree)
    assert len(doc["modules"]) >= 20, doc["modules"]
    assert doc["companion"] is False
    assert set(EXTRA_MODULES) <= set(doc["modules"]), "EXTRA_MODULES names a module the tree lacks"
    # With the base install, only a module that needs an optional extra may
    # fail, and only because that extra's distribution is not installed.
    unexpected = {m: tb for m, tb in doc["failed"].items()
                  if m not in EXTRA_MODULES
                  or f"No module named '{EXTRA_MODULES[m][1]}'" not in tb}
    assert unexpected == {}, "\n".join(f"{k}:\n{v}" for k, v in unexpected.items())
    # Each such module imports once its extra is installed (public PyPI only).
    extras = sorted({extra for m, (extra, _dist) in EXTRA_MODULES.items() if m in doc["failed"]})
    if extras:
        # A second venv, so the shared base venv stays a plain install.
        with_extras = _install(venv.parent / "src", tmp_path / "extras", ",".join(extras))
        again = _import_all(with_extras, tmp_path)
        assert again["failed"] == {}, "\n".join(f"{k}:\n{v}" for k, v in again["failed"].items())
        assert again["companion"] is False


def test_bin_setup_help_exits_zero(tree, venv, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        [str(venv / "bin" / "python"), str(tree / "bin" / "setup"), "--help"],
        capture_output=True, text=True, timeout=300, cwd=str(tmp_path),
        env=_min_env(home, path=f"{venv / 'bin'}:/usr/bin:/bin"))
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]
    assert "usage" in proc.stdout.lower(), proc.stdout[-2000:]


def _registered_tools(server_py: Path) -> list[str]:
    """Names of the module-level functions ``server.py`` decorates with
    ``@mcp.tool(...)``."""
    names = []
    for node in ast.parse(server_py.read_text("utf-8")).body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            call = dec.func if isinstance(dec, ast.Call) else dec
            if (isinstance(call, ast.Attribute) and call.attr == "tool"
                    and isinstance(call.value, ast.Name) and call.value.id == "mcp"):
                name = node.name
                if isinstance(dec, ast.Call):
                    for kw in dec.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                            name = kw.value.value
                names.append(name)
    return names


class _Stdio:
    """Line-delimited JSON-RPC over a child's stdin/stdout."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.lines: "queue.Queue[str | None]" = queue.Queue()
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
                raise AssertionError(f"no reply to request {rid} in {REPLY_TIMEOUT:.0f} s")
            try:
                line = self.lines.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                raise AssertionError(f"server exited (code {self.proc.wait()}) before replying to {rid}")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == rid:
                return msg


def test_tools_list_returns_public_count(tree, venv, tmp_path):
    expected = _registered_tools(tree / "neptune_memory" / "server.py")
    assert len(expected) == len(set(expected)) and len(expected) >= 50, expected
    run_dir = tmp_path / "run"
    state = run_dir / "neptune-memory-state"
    state.mkdir(parents=True, mode=0o700)
    (state / "session-id").write_text("s-0123456789ab\n")
    (state / "session-id").chmod(stat.S_IRUSR | stat.S_IWUSR)
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.Popen(
        [str(venv / "bin" / "neptune-memory-mcp")], cwd=str(run_dir),
        env=_min_env(home, path=f"{venv / 'bin'}:/usr/bin:/bin", NEPTUNE_GRAPH_ID="local",
                     AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true"),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        io = _Stdio(proc)
        io.send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                            "clientInfo": {"name": "r2-public-core", "version": "0"}}})
        init = io.reply(1)
        assert "result" in init, init
        io.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        io.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = io.reply(2)["result"]["tools"]
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=30)
        err = proc.stderr.read()
    names = sorted(t["name"] for t in tools)
    assert names == sorted(expected), (set(names) ^ set(expected), err[-2000:])


def test_registered_tools_reads_decorators_only(tmp_path):
    """The count source itself: module-level ``@mcp.tool`` functions, with an
    explicit ``name=``; other decorators and nested functions are not tools."""
    src = tmp_path / "server.py"
    src.write_text("@mcp.tool()\ndef A(): pass\n"
                   "@mcp.tool(name='Bee')\nasync def b(): pass\n"
                   "@other.tool()\ndef C(): pass\n"
                   "def outer():\n    @mcp.tool()\n    def D(): pass\n")
    assert _registered_tools(src) == ["A", "Bee"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
