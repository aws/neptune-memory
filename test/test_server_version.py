# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ServerVersion tool.

Every running install reports a version and a source identity through
the existing ``ServerVersion`` tool (no new MCP tool). The identity source
is the ``IDENTITY_SOURCE`` parameter (``auto``, ``sha``, ``build-stamp``,
``tree-hash``); the design leaves the choice open, so every value is
supported and tested. ``auto`` reports the commit SHA when ``.git`` exists, else the
build stamp.
"""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from neptune_memory import _identity  # noqa: E402
from neptune_memory.server import ServerVersion, mcp  # noqa: E402

# The registered tool count before code identity was added. Code identity
# must not add an MCP tool; change this only together with a reviewed tool
# addition.
EXPECTED_TOOL_COUNT = 56


def test_server_version_returns_valid_json():
    """ServerVersion returns parseable JSON with server and version fields."""
    result = ServerVersion()
    data = json.loads(result)
    assert "server" in data
    assert "version" in data
    assert data["server"] == "neptune-memory"


def test_server_version_is_semver_like():
    """Version string looks like semver (X.Y.Z) or reports unknown."""
    data = json.loads(ServerVersion())
    v = data["version"]
    if "unknown" not in v:
        parts = v.split(".")
        assert len(parts) >= 2, f"Expected semver-like version, got: {v}"
        assert parts[0].isdigit(), f"Major version not numeric: {v}"
        assert parts[1].isdigit(), f"Minor version not numeric: {v}"


def test_server_version_matches_pyproject():
    """Version matches pyproject.toml."""
    data = json.loads(ServerVersion())
    v = data["version"]
    if "unknown" in v:
        return  # Skip if not installed with metadata

    pyproject = os.path.join(os.path.dirname(__file__), "..", "pyproject.toml")
    if os.path.exists(pyproject):
        with open(pyproject) as f:
            for line in f:
                if line.strip().startswith("version"):
                    expected = line.split("=")[1].strip().strip('"')
                    assert v == expected, f"ServerVersion={v} != pyproject={expected}"
                    return


# ---------------------------------------------------------------- helpers

def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
               GIT_CONFIG_NOSYSTEM="1", HOME=str(cwd))
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


def _make_repo(path):
    """A tiny source tree with a package directory, committed once."""
    path.mkdir()
    (path / "neptune_memory").mkdir()
    (path / "neptune_memory" / "__init__.py").write_text('"""pkg."""\n')
    (path / "README.md").write_text("fixture\n")
    _git(path, "init", "-q", "-b", "main")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return _git(path, "rev-parse", "HEAD"), _git(path, "rev-parse", "HEAD^{tree}")


def _archive(repo, dest):
    """Export ``repo`` HEAD the way Fargate does: git archive, no .git."""
    dest.mkdir()
    tar = subprocess.run(["git", "-C", str(repo), "archive", "HEAD"],
                         check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=tar, check=True)
    assert not (dest / ".git").exists()


# ----------------------------------------------------- code identity tests

def test_git_clone_reports_commit_sha(tmp_path):
    origin = tmp_path / "origin"
    sha, tree = _make_repo(origin)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)

    ident = _identity.resolve(root=str(clone), source="auto", edition="oss")
    assert ident["source"] == "sha"
    assert ident["commit"] == sha
    assert ident["tree"] == tree
    assert ident["dirty"] is False

    # A tracked edit marks the install dirty: the SHA alone no longer names
    # the running code.
    (clone / "README.md").write_text("edited\n")
    assert _identity.resolve(root=str(clone), source="sha",
                             edition="oss")["dirty"] is True

    # The real server reports the same thing for this checkout.
    data = json.loads(ServerVersion())
    ident = data["identity"]
    if os.path.exists(os.path.join(ROOT, ".git")):
        assert ident["source"] == "sha"
        assert ident["commit"] == _git(ROOT, "rev-parse", "HEAD")
    else:
        # Fargate runs a git-archive export: there is no .git to read, and
        # the installed files still give a real identity.
        assert ident["source"] in ("build-stamp", "tree-hash"), ident
        assert ident["tree"]


def test_git_archive_install_reports_build_stamp(tmp_path):
    repo = tmp_path / "repo"
    sha, tree = _make_repo(repo)
    pkg_tree = _git(repo, "rev-parse", "HEAD:neptune_memory")
    export = tmp_path / "export"
    _archive(repo, export)

    # Unstamped (what Fargate ships and what bin/setup installs): no .git and
    # no stamp. auto still reports a real value: the git tree id of the
    # installed package files, which equals the commit's package subtree.
    bare = _identity.resolve(root=str(export), source="auto", edition="oss")
    assert bare["source"] == "tree-hash"
    assert bare["origin"] == "installed-files"
    assert bare["commit"] is None
    assert bare["tree"] == pkg_tree
    assert bare["tree_of"] == "package"
    assert bare["package_tree"] == pkg_tree
    assert "reason" not in bare
    # sha cannot be derived from files: unknown, with a reason, never a guess.
    no_sha = _identity.resolve(root=str(export), source="sha", edition="oss")
    assert no_sha["source"] == "unknown"
    assert no_sha["commit"] is None
    assert no_sha["reason"]
    assert no_sha["package_tree"] == pkg_tree

    # The export step (or setup.py build_py) stamps the tree from the
    # checkout it was cut from.
    stamp = _identity.write_build_stamp(
        os.path.join(str(export), "neptune_memory"), source_root=str(repo))
    assert stamp["commit"] == sha
    ident = _identity.resolve(root=str(export), source="auto", edition="oss")
    assert ident["source"] == "build-stamp"
    assert ident["commit"] == sha
    assert ident["tree"] == tree
    assert ident["built_at"]
    # The stamp file itself is not part of the package tree.
    assert ident["package_tree"] == pkg_tree


def test_package_tree_matches_git_tree_algorithm(tmp_path):
    """The installed-files hash is git's tree id, nested dirs and modes."""
    repo = tmp_path / "repo"
    _make_repo(repo)
    pkg = repo / "neptune_memory"
    (pkg / "sub").mkdir()
    (pkg / "sub" / "b.py").write_text("B = 1\n")
    (pkg / "sub" / "a-b.txt").write_bytes(b"\x00binary\n")
    (pkg / "sub.py").write_text("S = 1\n")   # sorts against dir "sub"
    tool = pkg / "tool.sh"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "more")
    # Build artefacts never count.
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"pyc")
    (pkg / "sub" / "b.pyc").write_bytes(b"pyc")
    (pkg / "empty").mkdir()
    assert _identity.package_tree(str(pkg)) == _git(
        repo, "rev-parse", "HEAD:neptune_memory")
    # A one-byte edit changes it.
    (pkg / "sub" / "b.py").write_text("B = 2\n")
    assert _identity.package_tree(str(pkg)) != _git(
        repo, "rev-parse", "HEAD:neptune_memory")


def test_editable_install_reports_sha_and_package_tree(tmp_path):
    """An editable install runs the checkout: sha plus the live package tree."""
    repo = tmp_path / "repo"
    sha, tree = _make_repo(repo)
    ident = _identity.resolve(root=str(repo), source="auto", edition="oss")
    assert (ident["source"], ident["commit"], ident["tree"]) == ("sha", sha, tree)
    assert ident["package_tree"] == _git(repo, "rev-parse", "HEAD:neptune_memory")
    # An uncommitted package edit is visible in the package tree.
    (repo / "neptune_memory" / "__init__.py").write_text("changed\n")
    edited = _identity.resolve(root=str(repo), source="auto", edition="oss")
    assert edited["dirty"] is True
    assert edited["package_tree"] != ident["package_tree"]

    # The real server (this test runs from an editable/source install) always
    # reports a real identity, never unknown.
    real = json.loads(ServerVersion())["identity"]
    assert real["source"] != "unknown", real
    assert real["package_tree"]


def _wheel_fixture(path):
    """A buildable repo: the real setup.py, _identity.py, edition.py and
    edition_stamp.py (setup.py loads edition_stamp.py by path)."""
    sha, _ = _make_repo(path)
    for rel in ("setup.py", "neptune_memory/_identity.py",
                "neptune_memory/edition.py", "neptune_memory/edition_stamp.py"):
        (path / rel).write_text(open(os.path.join(ROOT, rel)).read())
    (path / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=68.0"]\n'
        'build-backend = "setuptools.build_meta"\n'
        '[project]\nname = "nm-fixture"\nversion = "0.0.1"\n'
        '[tool.setuptools.packages.find]\ninclude = ["neptune_memory"]\n')
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "buildable")
    return _git(path, "rev-parse", "HEAD")


def _build_and_install_wheel(src, tmp_path, name):
    import zipfile
    dist = tmp_path / f"dist-{name}"
    env = {k: v for k, v in os.environ.items()
           if k != "NEPTUNE_MEMORY_BUILD_EDITION"}
    subprocess.run([sys.executable, "-m", "pip", "wheel", "-q", "--no-deps",
                    "--no-build-isolation", "-w", str(dist), str(src)],
                   check=True, capture_output=True, env=env)
    (whl,) = dist.glob("*.whl")
    site = tmp_path / f"site-{name}"
    zipfile.ZipFile(whl).extractall(site)
    return site


def test_wheel_install_reports_identity(tmp_path):
    """Wheels from a checkout carry a stamp; wheels from an export do not."""
    repo = tmp_path / "repo"
    sha = _wheel_fixture(repo)
    pkg_tree = _git(repo, "rev-parse", "HEAD:neptune_memory")

    site = _build_and_install_wheel(repo, tmp_path, "checkout")
    ident = _identity.resolve(root=str(site), source="auto", edition="oss")
    assert (ident["source"], ident["commit"]) == ("build-stamp", sha)
    assert ident["package_tree"] == pkg_tree

    # python -m build / an archive export has no .git, so no stamp: the
    # installed files still give a real tree hash.
    export = tmp_path / "export"
    _archive(repo, export)
    site2 = _build_and_install_wheel(export, tmp_path, "export")
    ident2 = _identity.resolve(root=str(site2), source="auto", edition="oss")
    assert ident2["source"] == "tree-hash"
    assert ident2["commit"] is None
    assert ident2["tree"] == ident2["package_tree"] == pkg_tree


def test_tree_hash_fails_when_stamp_has_no_tree(tmp_path):
    """A stamp with a commit but no tree must not report tree-hash success."""
    export = tmp_path / "export"
    (export / "neptune_memory").mkdir(parents=True)
    (export / "neptune_memory" / "__init__.py").write_text("x\n")
    (export / "neptune_memory" / _identity.STAMP_NAME).write_text(
        json.dumps({"commit": "a" * 40}))
    ident = _identity.resolve(root=str(export), source="tree-hash",
                              edition="oss")
    assert ident["source"] == "unknown"
    assert ident["tree"] is None
    assert "no tree" in ident["reason"]

    # The command line exits non-zero with a clear error.
    env = dict(os.environ, PYTHONPATH=ROOT)
    out = subprocess.run(
        [sys.executable, "-m", "neptune_memory._identity", "tree-hash",
         str(export)], capture_output=True, text=True, env=env, cwd=ROOT)
    assert out.returncode == 1, out
    assert "error:" in out.stderr and "no tree" in out.stderr
    assert json.loads(out.stdout)["source"] == "unknown"

    # A good value exits 0.
    ok = subprocess.run(
        [sys.executable, "-m", "neptune_memory._identity", "auto", ROOT],
        capture_output=True, text=True, env=env, cwd=ROOT)
    assert ok.returncode == 0, ok


def test_setup_build_py_writes_stamp(tmp_path):
    """setup.py's build_py hook stamps the built package copy."""
    repo = tmp_path / "repo"
    sha, _ = _make_repo(repo)
    build_lib = tmp_path / "build" / "lib"
    (build_lib / "neptune_memory").mkdir(parents=True)

    spec = importlib.util.spec_from_file_location(
        "nm_setup", os.path.join(ROOT, "setup.py"))
    nm_setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nm_setup)
    nm_setup.stamp_build(str(build_lib), source_root=str(repo))

    stamp_file = build_lib / "neptune_memory" / _identity.STAMP_NAME
    assert json.loads(stamp_file.read_text())["commit"] == sha
    # The source tree is never stamped.
    assert not (repo / "neptune_memory" / _identity.STAMP_NAME).exists()


@pytest.mark.parametrize("source", _identity.IDENTITY_SOURCES)
def test_every_identity_source_value_is_supported(tmp_path, source):
    """The identity choice is open: each IDENTITY_SOURCE value works on a clone and an export."""
    repo = tmp_path / "repo"
    sha, tree = _make_repo(repo)
    export = tmp_path / "export"
    _archive(repo, export)
    _identity.write_build_stamp(os.path.join(str(export), "neptune_memory"),
                                source_root=str(repo))

    for root, expect in ((repo, "sha"), (export, "build-stamp")):
        ident = _identity.resolve(root=str(root), source=source,
                                  edition="oss")
        assert ident["requested"] == source
        if source == "auto":
            assert ident["source"] == expect
        else:
            assert ident["source"] == source
        if source == "tree-hash":
            assert ident["tree"] == tree
            assert ident["tree_of"] == "commit"
        else:
            assert ident["commit"] == sha
        assert ident["package_tree"]
        # Success never comes with a null identifier.
        assert ident["tree"] if source == "tree-hash" else ident["commit"]


def test_identity_source_parameter_from_env(monkeypatch):
    monkeypatch.setenv(_identity.ENV_VAR, "tree-hash")
    assert _identity.requested_source() == "tree-hash"
    monkeypatch.setenv(_identity.ENV_VAR, "bogus")
    ident = _identity.resolve(root=ROOT, edition="oss")
    assert ident["source"] == "unknown"
    assert "bogus" in ident["reason"]


def test_site_packages_inside_unrelated_repo_is_not_misreported(tmp_path):
    """A root that is not the git toplevel must not borrow an outer repo SHA."""
    outer = tmp_path / "outer"
    _make_repo(outer)
    inner = outer / "venv" / "site-packages"
    (inner / "neptune_memory").mkdir(parents=True)
    (inner / "neptune_memory" / "__init__.py").write_text("inner\n")
    ident = _identity.resolve(root=str(inner), source="auto", edition="oss")
    assert ident["source"] != "sha"
    assert ident["commit"] is None
    # What it reports is the tree of the installed files, not the outer repo.
    assert ident["tree"] == ident["package_tree"]
    assert ident["tree"] != _git(outer, "rev-parse", "HEAD:neptune_memory")
    # No package directory at all: unknown, with a reason.
    empty = tmp_path / "nothing"
    empty.mkdir()
    gone = _identity.resolve(root=str(empty), source="auto", edition="oss")
    assert gone["source"] == "unknown" and gone["reason"]


def test_tools_list_count_unchanged():
    tools = asyncio.run(mcp.list_tools())
    names = [t.name for t in tools]
    assert len(names) == EXPECTED_TOOL_COUNT, sorted(names)
    assert "ServerVersion" in names
    assert not [n for n in names if "identity" in n.lower()]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
