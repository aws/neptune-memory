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
from tests.pyproject_version import pyproject_version  # noqa: E402
from tests.fleet_env import child_pythonpath, run_git  # noqa: E402

# The registered tool count before code identity was added. Code identity
# must not add an MCP tool; change this only together with a reviewed tool
# addition.
EXPECTED_TOOL_COUNT = 57

# setup.py's PUBLIC_EXPORT_MARKER: a build tree with no edition/ and no ci/
# is built unfiltered only when it carries this file.
_PUBLIC_EXPORT_MARKER = ".nm-public-export"


def _write_public_marker(root):
    """Give ``root`` the marker a public export carries, with the manifest
    of every regular file in it (setup.write_public_marker): setup.py's
    public path ships only files on that list."""
    spec = importlib.util.spec_from_file_location(
        "_nm_setup_marker", os.path.join(ROOT, "setup.py"))
    nm_setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nm_setup)
    rels = []
    for d, dirs, names in os.walk(root):
        dirs[:] = [x for x in dirs if x != ".git"]
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p) and not os.path.islink(p):
                rels.append(os.path.relpath(p, root).replace(os.sep, "/"))
    nm_setup.write_public_marker(str(root), rels)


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
    return run_git(["-C", str(cwd), *args], check=True,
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
    tar = run_git(["-C", str(repo), "archive", "HEAD"],
                  check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=tar, check=True)
    assert not (dest / ".git").exists()


# ----------------------------------------------------- code identity tests

def test_git_clone_reports_commit_sha(tmp_path):
    origin = tmp_path / "origin"
    sha, tree = _make_repo(origin)
    clone = tmp_path / "clone"
    run_git(["clone", "-q", str(origin), str(clone)], check=True)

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


def test_package_tree_skips_only_the_top_level_files_copy(tmp_path):
    """M2: package_tree leaves out the package's own _files/ (the scripts
    copy a built package carries, setup.py) and nothing else: a _files/
    directory below the top level is hashed like any other."""
    repo = tmp_path / "repo"
    _make_repo(repo)
    pkg = repo / "neptune_memory"
    (pkg / "sub" / "_files").mkdir(parents=True)
    (pkg / "sub" / "_files" / "data.txt").write_text("nested, tracked\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "nested _files")
    want = _git(repo, "rev-parse", "HEAD:neptune_memory")
    assert _identity.package_tree(str(pkg)) == want
    (pkg / "_files" / "bin").mkdir(parents=True)
    (pkg / "_files" / "bin" / "mcp-server").write_text("# shipped copy\n")
    assert _identity.package_tree(str(pkg)) == want
    (pkg / "sub" / "_files" / "data.txt").write_text("changed\n")
    assert _identity.package_tree(str(pkg)) != want


def test_git_tracks_nothing_under_the_files_copy():
    """M2: the name package_tree skips is reserved: no tracked file may
    live at neptune_memory/_files/, where it would be left out of the
    identity of every install."""
    if not os.path.exists(os.path.join(ROOT, ".git")):
        pytest.skip("not a git checkout")
    assert _git(ROOT, "ls-files", "--", "neptune_memory/_files") == ""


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
    # A public tree: setup.py builds one only when it carries this marker
    # and RESERVED_PATHS, which every public export ships.
    (path / "RESERVED_PATHS").write_text(open(os.path.join(ROOT, "RESERVED_PATHS")).read())
    _write_public_marker(path)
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


# ------------------------------------------- what a non-editable install ships

# The files a real build reads (the rest of the checkout never reaches a wheel).
#: RESERVED_PATHS: every public export ships it, and setup.py refuses a
#: marked tree without it (unless it is an sdist).
_REAL_BUILD_FILES = ("setup.py", "pyproject.toml", "setup.cfg", "LICENSE", "NOTICE",
                     "RESERVED_PATHS")

# Imports the installed copy only and reports what it loaded. -P keeps the
# script's directory off sys.path; the extracted wheel goes first, so it wins
# over an editable install of the checkout (setuptools appends its finder).
_INSTALLED_PROBE = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import neptune_memory
from neptune_memory import server, telemetry
print(json.dumps({"module": neptune_memory.__file__,
                  "instructions": server.mcp.instructions,
                  "server_version": server._SERVER_VERSION,
                  "telemetry_version": telemetry._SERVICE_VERSION,
                  # The serverInfo.version MCP initialize sends.
                  "initialize_version": server.mcp._mcp_server
                      .create_initialization_options().server_version}))
"""


def _real_tree_copy(dest):
    """Copy the real build inputs (no .git, as an export or sdist has none)."""
    import shutil
    dest.mkdir()
    for name in _REAL_BUILD_FILES:
        if os.path.exists(os.path.join(ROOT, name)):
            (dest / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(os.path.join(ROOT, name), dest / name)
    skip = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
    reserved = _reserved_ignore()

    def ignore(d, names):
        return set(skip(d, names)) | set(reserved(d, names))
    shutil.copytree(os.path.join(ROOT, "neptune_memory"), dest / "neptune_memory",
                    ignore=ignore)
    # The copy stands in for a public export, which carries this marker;
    # setup.py refuses a tree with no edition/, no ci/ and no marker.
    _write_public_marker(dest)
    return dest


def _reserved_ignore():
    """A copytree ignore callable dropping what RESERVED_PATHS reserves
    (kiroom.py in the internal tree): a public tree holds none of it, and
    setup.py's public path refuses it (setup.reserved_matching)."""
    spec = importlib.util.spec_from_file_location(
        "_nm_setup_reserved", os.path.join(ROOT, "setup.py"))
    nm_setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nm_setup)
    with open(os.path.join(ROOT, "RESERVED_PATHS"), encoding="utf-8") as f:
        globs = nm_setup.parse_reserved(f.read())

    def ignore(d, names):
        rel = os.path.relpath(d, ROOT).replace(os.sep, "/")
        return [n for n in names
                if nm_setup.reserved_matching(n if rel == "." else f"{rel}/{n}", globs)]
    return ignore


def _pyproject_version():
    return pyproject_version(ROOT)


def test_wheel_of_real_tree_ships_the_whole_package(tmp_path):
    """A wheel built from this tree carries every file of neptune_memory/.

    Data files (the MCP instructions guide) live inside the package and are
    declared as package data; a file the build drops is caught here by
    comparing the installed tree with the source tree, before the hosted
    install-smoke lane sees an import-time FileNotFoundError.
    """
    src = _real_tree_copy(tmp_path / "src")
    site = _build_and_install_wheel(src, tmp_path, "real")
    shipped = _identity.package_tree(str(site / "neptune_memory"))
    assert shipped == _identity.package_tree(str(src / "neptune_memory")), sorted(
        os.path.relpath(os.path.join(d, f), src / "neptune_memory")
        for d, _, fs in os.walk(src / "neptune_memory") for f in fs
        if "__pycache__" not in d and not f.endswith(".pyc")
        and not (site / "neptune_memory" / os.path.relpath(
            os.path.join(d, f), src / "neptune_memory")).exists())


def _keep_inherited_deps(env):
    """Set ``env["PYTHONPATH"]`` to the inherited dependency path (minus every
    entry that holds a neptune_memory copy), where the interpreter finds mcp
    only there (tests/fleet_env.py); leave it unset when that is empty."""
    deps = child_pythonpath()
    if deps:
        env["PYTHONPATH"] = deps


def test_installed_wheel_starts_without_the_checkout(tmp_path):
    """The installed package imports, loads its instructions and reports its
    version with no checkout beside it (no resources/, no pyproject.toml)."""
    site = _build_and_install_wheel(_real_tree_copy(tmp_path / "src"), tmp_path, "start")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AWS_", "NEPTUNE_", "NM_")) and k != "PYTHONPATH"}
    env.update(HOME=str(tmp_path), NEPTUNE_GRAPH_ID="local")
    # The inherited dependency path only, without any entry that holds a
    # neptune_memory copy, so the probe still sees no checkout.
    _keep_inherited_deps(env)
    proc = subprocess.run([sys.executable, "-P", "-c", _INSTALLED_PROBE, str(site)],
                          cwd=str(tmp_path), env=env, capture_output=True, text=True,
                          timeout=300)
    assert proc.returncode == 0, proc.stderr[-4000:]
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert os.path.realpath(report["module"]).startswith(os.path.realpath(str(site))), report
    from neptune_memory import server
    assert report["instructions"] == server._load_instructions()
    assert "NeptuneMemory" in report["instructions"]
    version = _pyproject_version()
    assert (report["server_version"], report["telemetry_version"],
            report["initialize_version"]) == (version, version, version)


# Builds an sdist in a child through the setuptools backend directly, like
# the wheel tests' --no-build-isolation: no network, no `build` package.
_SDIST_BUILD = r"""
import sys
from setuptools import build_meta
print(build_meta.build_sdist(sys.argv[1]))
"""


def _sdist_members(src, out):
    import tarfile
    env = {k: v for k, v in os.environ.items()
           if k != "NEPTUNE_MEMORY_BUILD_EDITION"}
    proc = subprocess.run([sys.executable, "-c", _SDIST_BUILD, str(out)], cwd=str(src),
                          env=env, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-4000:]
    name = proc.stdout.strip().splitlines()[-1]
    with tarfile.open(out / name) as tar:
        return {m.split("/", 1)[1] for m in tar.getnames() if "/" in m}


def test_sdist_of_real_tree_ships_the_guide(tmp_path):
    """The sdist carries neptune_memory/MCP_API_GUIDE.md, so a wheel built
    from it (what `python -m build` and pip do from PyPI) has the MCP
    instructions. The control build drops the package-data declaration and
    must lose the guide, which shows the check can fail."""
    members = _sdist_members(_real_tree_copy(tmp_path / "src"), tmp_path / "dist")
    assert "neptune_memory/MCP_API_GUIDE.md" in members, sorted(members)

    control = _real_tree_copy(tmp_path / "control")
    pyproject = (control / "pyproject.toml").read_text()
    stripped = pyproject.replace('neptune_memory = ["*.md"]\n', "")
    assert stripped != pyproject, "pyproject.toml no longer declares the guide as package data"
    (control / "pyproject.toml").write_text(stripped)
    # The edited tree needs its own manifest: setup.py ships only listed bytes.
    (control / _PUBLIC_EXPORT_MARKER).unlink()
    _write_public_marker(control)
    assert "neptune_memory/MCP_API_GUIDE.md" not in _sdist_members(
        control, tmp_path / "dist-control")


_FOREIGN_PYPROJECT = '[project]\nname = "some-other-project"\nversion = "9.9.9"\n'


def test_installed_wheel_ignores_a_foreign_pyproject_beside_it(tmp_path):
    """A pyproject.toml of another project next to the installed package
    (site-packages, a ``pip --target`` dir) must not set the version: every
    reader takes pyproject.toml only when its [project].name is ours."""
    site = _build_and_install_wheel(_real_tree_copy(tmp_path / "src"), tmp_path, "foreign")
    (site / "pyproject.toml").write_text(_FOREIGN_PYPROJECT)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AWS_", "NEPTUNE_", "NM_")) and k != "PYTHONPATH"}
    env.update(HOME=str(tmp_path), NEPTUNE_GRAPH_ID="local")
    # The inherited dependency path only, without any entry that holds a
    # neptune_memory copy, so the probe still sees no checkout.
    _keep_inherited_deps(env)
    probe = _INSTALLED_PROBE.replace(
        '"telemetry_version": telemetry._SERVICE_VERSION',
        '"telemetry_version": telemetry._SERVICE_VERSION, '
        '"tool_version": json.loads(server.ServerVersion())["version"]')
    proc = subprocess.run([sys.executable, "-P", "-c", probe, str(site)],
                          cwd=str(tmp_path), env=env, capture_output=True, text=True,
                          timeout=300)
    assert proc.returncode == 0, proc.stderr[-4000:]
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    version = _pyproject_version()
    assert (report["server_version"], report["telemetry_version"],
            report["tool_version"]) == (version, version, version), report


def test_package_version_reads_only_our_pyproject(tmp_path, monkeypatch):
    """The shared reader uses pyproject.toml when it names neptune-memory,
    else the installed metadata, else "unknown"."""
    import importlib.metadata as md
    ours = tmp_path / "ours"
    ours.mkdir()
    (ours / "pyproject.toml").write_text('[project]\nname = "neptune-memory"\nversion = "1.2.3"\n')
    assert _identity.package_version(root=str(ours)) == "1.2.3"

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "pyproject.toml").write_text(_FOREIGN_PYPROJECT)
    monkeypatch.setattr(md, "version", lambda name: {"neptune-memory": "4.5.6"}[name])
    assert _identity.package_version(root=str(foreign)) == "4.5.6"
    assert _identity.package_version(root=str(tmp_path / "missing")) == "4.5.6"

    def _absent(name):
        raise md.PackageNotFoundError(name)
    monkeypatch.setattr(md, "version", _absent)
    assert _identity.package_version(root=str(foreign)) == "unknown"


def test_package_version_without_a_toml_library(tmp_path, monkeypatch):
    """Python 3.10 has no tomllib and tomli is not a declared dependency:
    pyproject.toml must still answer when it names neptune-memory, and a
    foreign one must still be ignored."""
    import importlib.metadata as md
    # None in sys.modules makes ``import tomllib`` / ``import tomli`` raise.
    monkeypatch.setitem(sys.modules, "tomllib", None)
    monkeypatch.setitem(sys.modules, "tomli", None)
    monkeypatch.setattr(md, "version", lambda name: {"neptune-memory": "4.5.6"}[name])

    ours = tmp_path / "ours"
    ours.mkdir()
    (ours / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools"]\n\n'
        '[project]\nname = "neptune-memory"  # ours\nversion = "1.2.3"\n\n'
        '[tool.other]\nversion = "0.0.0"\n')
    assert _identity.package_version(root=str(ours)) == "1.2.3"

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "pyproject.toml").write_text(_FOREIGN_PYPROJECT)
    assert _identity.package_version(root=str(foreign)) == "4.5.6"


def test_tools_list_count_unchanged():
    tools = asyncio.run(mcp.list_tools())
    names = [t.name for t in tools]
    assert len(names) == EXPECTED_TOOL_COUNT, sorted(names)
    assert "ServerVersion" in names
    assert not [n for n in names if "identity" in n.lower()]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ── session_id ──────────────────────────────────

def _session_state(monkeypatch, tmp_path, sid=None):
    from neptune_memory import session_identity
    monkeypatch.setattr(session_identity, "_pinned", None)
    run = tmp_path / "run"
    (run / "neptune-memory-state").mkdir(parents=True)
    os.chmod(run / "neptune-memory-state", 0o700)
    if sid:
        f = run / "neptune-memory-state" / "session-id"
        f.write_text(f"session/{sid}\n")
        os.chmod(f, 0o600)
    monkeypatch.chdir(run)
    return session_identity


def test_server_version_reports_run_dir_session(monkeypatch, tmp_path):
    """The session file the launcher (or the KiroCrew shim) wrote in the
    server's run directory, as the short id."""
    _session_state(monkeypatch, tmp_path, "s-0123456789ab")
    assert json.loads(ServerVersion())["session_id"] == "s-0123456789ab"


def test_server_version_pinned_session_wins(monkeypatch, tmp_path):
    """A host-pinned session (KiRoom) is the server's session."""
    si = _session_state(monkeypatch, tmp_path, "s-0123456789ab")
    monkeypatch.setattr(si, "_pinned", "s-fedcba987654")
    assert json.loads(ServerVersion())["session_id"] == "s-fedcba987654"


def test_server_version_session_null_without_one(monkeypatch, tmp_path):
    """No session: the field is null and nothing is created."""
    _session_state(monkeypatch, tmp_path)
    data = json.loads(ServerVersion())
    assert "session_id" in data and data["session_id"] is None
    assert not (tmp_path / "run" / "neptune-memory-state" / "session-id").exists()
    assert set(data) == {"server", "version", "identity", "session_id"}
