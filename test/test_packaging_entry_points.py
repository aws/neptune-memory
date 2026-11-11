# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Packaging: console entry points and the documented extras (R7e/f).

The launchers, the episode-index daemon and the worker supervisor are console
entry points, and the scripts they run ship inside the wheel, so a
non-editable install works with no ``<repo>/.venv`` and no checkout beside
it. Every case builds a wheel from a copy of the tracked files (no ``.git``,
as an export has none), installs it with its dependencies into a fresh venv
from public PyPI only (``--isolated --index-url https://pypi.org/simple``)
and runs the entry points from a directory outside the checkout.

Needs network access to pypi.org (registry lane H, no trusted shard: the
trusted tasks have no internet). Every case here also runs in the public
export; the build-step cases that need the internal tree (its classifier,
edition/PATHS, git mode on a clone) are in
edition/test/test_packaging_internal_tree.py. No graph, no AWS credentials:
``NEPTUNE_GRAPH_ID=local`` skips the credential check.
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
import tempfile
import threading
import time
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: The only index the fresh venv may use (design R7 AC: no internal index).
PUBLIC_INDEX = "https://pypi.org/simple"
#: The entry points R7f requires: the three launchers, the daemon and the
#: supervisor.
REQUIRED_SCRIPTS = {
    "neptune-memory-mcp",
    "neptune-memory-capture",
    "neptune-memory-context",
    "neptune-memory-episode-index",
    "neptune-memory-worker-supervisor",
}
#: Seconds a stdio reply from the MCP server may take (cold import).
REPLY_TIMEOUT = 90.0
#: The public server registers more tools than this; fewer means a tool
#: module failed to register.
MIN_TOOLS = 50


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))


def _scripts() -> dict[str, str]:
    return dict(_pyproject()["project"].get("scripts", {}))


# ── Extras named in the docs ─────────────────────────────────────────

#: ``.[a,b]`` or ``neptune-memory[a,b]`` inside an install command.
_EXTRAS = re.compile(r"(?:\.|neptune-memory)\[([A-Za-z0-9_,\- ]+)\]")


def test_every_extra_named_in_readme_and_makefile_exists():
    """Every extra an install command in README.md or the Makefile names is
    declared in pyproject.toml (R7e). pip only warns on an unknown extra, so
    a stale name installs less than the docs promise."""
    declared = set(_pyproject()["project"].get("optional-dependencies", {}))
    named = {}
    for doc in ("README.md", "Makefile"):
        for n, line in enumerate((ROOT / doc).read_text("utf-8").splitlines(), 1):
            for m in _EXTRAS.finditer(line):
                for extra in m.group(1).split(","):
                    named.setdefault(extra.strip(), f"{doc}:{n}")
    assert named, "no extra is named in README.md or the Makefile: the pattern broke"
    missing = {e: where for e, where in named.items() if e not in declared}
    assert not missing, f"extras named but not declared in pyproject.toml: {missing}"


# ── Wheel install in a fresh venv ────────────────────────────────────

def _tracked_copy(dest: Path) -> Path:
    """Copy the tracked files as they are on disk now (no .git).

    In a clone of the public repository the copy carries the tracked
    .nm-public-export, which is constant text with no manifest; a tree with
    no .git builds only with a manifest, so the copy gets the one the sdist
    build would write (setup.write_public_marker) over the copied files.
    The internal tree tracks no marker and is classified instead."""
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                           check=True, capture_output=True).stdout
    for rel in files.decode().split("\0"):
        src = ROOT / rel
        if not rel or not src.is_file() or src.is_symlink():
            continue
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out)
    if (dest / ".nm-public-export").is_file():
        write_public_marker(dest)
    return dest


def _clean_env(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AWS_", "NEPTUNE_", "NM_", "PIP_", "UV_"))
           and k not in ("PYTHONPATH", "VIRTUAL_ENV")}
    env.update(extra)
    return env


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    """(venv, wheel): the wheel built from the tracked files, installed with
    its dependencies from public PyPI into a fresh venv."""
    work = tmp_path_factory.mktemp("pkg")
    src = _tracked_copy(work / "src")
    dist = work / "dist"
    build = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "-q", "--no-deps",
         "--no-build-isolation", "-w", str(dist), str(src)],
        capture_output=True, text=True, timeout=600,
        env=_clean_env())
    assert build.returncode == 0, build.stderr[-4000:]
    (wheel,) = dist.glob("*.whl")
    venv = work / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True,
                   capture_output=True, timeout=300)
    install = subprocess.run(
        [str(venv / "bin" / "python"), "-m", "pip", "install", "-q",
         "--isolated", "--disable-pip-version-check",
         "--index-url", PUBLIC_INDEX, str(wheel)],
        capture_output=True, text=True, timeout=1500,
        env=_clean_env(), cwd=str(work))
    assert install.returncode == 0, install.stderr[-4000:]
    return venv, wheel


def test_required_entry_points_are_declared():
    """pyproject declares the launchers, daemon and supervisor (R7f)."""
    missing = REQUIRED_SCRIPTS - set(_scripts())
    assert not missing, f"console scripts not declared in pyproject.toml: {sorted(missing)}"


_RESOLVE = r"""
import json, sys
from importlib.metadata import entry_points
out = {}
for ep in entry_points(group="console_scripts"):
    if ep.dist is None or ep.dist.name != "neptune-memory":
        continue
    target = ep.load()
    shipped = getattr(target, "script_path", None)
    out[ep.name] = {"value": ep.value,
                    "script": str(shipped()) if shipped else None}
print(json.dumps(out))
"""


def test_console_entry_points_resolve(installed, tmp_path):
    """Every console script declared in pyproject.toml is installed into the
    venv's bin/, loads in the installed interpreter, and the script it runs
    is present in the installed package, not in the checkout."""
    venv, _wheel = installed
    declared = _scripts()
    assert declared, "pyproject.toml declares no console scripts"
    for name in declared:
        assert (venv / "bin" / name).is_file(), f"{name} not installed in {venv}/bin"
    proc = subprocess.run([str(venv / "bin" / "python"), "-P", "-c", _RESOLVE],
                          cwd=str(tmp_path), env=_clean_env(HOME=str(tmp_path)),
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-4000:]
    resolved = json.loads(proc.stdout.strip().splitlines()[-1])
    assert set(resolved) == set(declared), (resolved, declared)
    site = os.path.realpath(str(venv))
    for name, info in resolved.items():
        assert info["value"] == declared[name], (name, info)
        if info["script"] is not None:
            script = os.path.realpath(info["script"])
            assert script.startswith(site + os.sep), (name, script)
            assert os.path.isfile(script), (name, script)


def test_internal_entry_points_stay_out_of_the_public_package(installed):
    """The public package declares no internal-only entry point and ships no
    internal-only file: everything in the wheel's _files/ and every
    [project.scripts] launcher is public by the canonical classifier
    (ci/sync/paths.py), the companion's plugin entry point is not declared by
    the core, and the core declares none of the companion's console scripts.
    In a public export (no classifier) every file is public already."""
    _venv, wheel = installed
    pyproject = _pyproject()
    assert "neptune_memory.plugins" not in pyproject["project"].get("entry-points", {})
    # The companion is the internal tree's one edition/<package>/ project; it
    # is found, not named, so this public file does not carry its name. A
    # public export has no edition/ and nothing to compare.
    if (ROOT / "edition").is_dir():
        companions = sorted((ROOT / "edition").glob("*/pyproject.toml"))
        assert companions, "edition/ carries no companion pyproject.toml"
        for companion in companions:
            theirs = tomllib.loads(companion.read_text("utf-8"))["project"]
            assert not set(theirs.get("scripts", {})) & set(_scripts()), companion
    shipped_prefix = "neptune_memory/_files/"
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
    shipped = [n[len(shipped_prefix):] for n in names if n.startswith(shipped_prefix)]
    assert "bin/mcp-server" in shipped, sorted(shipped)[:20]
    if not (ROOT / "ci" / "sync" / "paths.py").is_file():
        return
    view = _classified(ROOT)
    assert "bin/neptune-memory-bootstrap" in view["internal"], view["internal"]
    for name in _scripts():
        assert f"bin/{name}" not in view["internal"], name
    leaked = sorted(set(shipped) - set(view["public"]))
    assert not leaked, f"files in the wheel the classifier does not call public: {leaked}"


# ── Build step: what setup.py copies into _files/ (no network) ───────
#
# Every internal file these cases add is synthetic and carries
# SYNTHETIC_MARKER; the copies are scratch trees under tmp_path.

SYNTHETIC_MARKER = "SYNTHETIC-INTERNAL-MARKER"
#: The internal edition's tree carries these; a public export has neither.
_INTERNAL_ONLY_DIRS = ("edition", "ci")


def _load_setup():
    """This checkout's setup.py, imported by path (its _main() does not
    run). The scratch trees are only its input: a clone of HEAD carries the
    committed setup.py, not the one under test."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_nm_setup_under_test",
                                                  ROOT / "setup.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _shipped(root: Path):
    """setup.shipped_files(root), or the BuildRefused it raised."""
    mod = _load_setup()
    try:
        return mod.shipped_files(str(root))
    except Exception as exc:  # noqa: BLE001 - only the refusal is an outcome
        if type(exc).__name__ == "BuildRefused":
            return exc
        raise


def _refused(outcome) -> bool:
    return type(outcome).__name__ == "BuildRefused"


@pytest.fixture(scope="module")
def pristine(tmp_path_factory):
    """A copy of the tracked files as they are on disk (no .git)."""
    return _tracked_copy(tmp_path_factory.mktemp("pristine") / "src")


@pytest.fixture
def public_copy(pristine, tmp_path):
    """The same tree as a public export has it: no edition/ and no ci/, and
    none of the files the classifier calls internal anywhere in the tree
    (kiroom.py and the internal tests included)."""
    internal = set(_classified(pristine, whole_tree=True)["internal"]) if (
        pristine / "ci" / "sync" / "paths.py").is_file() else set()
    dest = tmp_path / "public"

    def ignore(d, names):
        rel = Path(d).relative_to(pristine).as_posix()
        out = [n for n in names if rel == "." and n in _INTERNAL_ONLY_DIRS]
        return out + [n for n in names
                      if (n if rel == "." else f"{rel}/{n}") in internal]
    shutil.copytree(pristine, dest, symlinks=True, ignore=ignore)
    # A public tree with no .git builds only when its marker carries the
    # manifest of its files, as the sdist build writes it.
    write_public_marker(dest)
    return dest


def write_public_marker(root: Path) -> None:
    """Give ``root`` the marker with the manifest of every regular file in
    it, as the sdist build writes it (setup.write_public_marker), replacing
    any marker it has: a tracked marker is constant text with no manifest."""
    setup = _load_setup()
    rels = [p.relative_to(root).as_posix() for p in root.rglob("*")
            if p.is_file() and not p.is_symlink() and ".git" not in p.relative_to(root).parts]
    setup.write_public_marker(str(root), rels)


def _synthetic(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{SYNTHETIC_MARKER} {text}\n")
    return path


def test_build_refuses_a_symlink_to_a_file(public_copy):
    """A1: a symlink under bin/ fails the build; its target is never copied.
    The name says nothing about the bytes it carries (ci/sync/paths.py rule
    5), so even a public-looking name pointing at a public file is refused."""
    root = public_copy
    _synthetic(root / "synth-target.txt")
    (root / "bin" / "synth-file-link").symlink_to("../synth-target.txt")
    out = _shipped(root)
    assert _refused(out), f"symlink copied: {[p for p in out if 'synth' in p]}"
    assert "bin/synth-file-link" in str(out)


_CLASSIFY = r"""
import json, sys
from ci.sync import od_params, paths
root = sys.argv[1]
entries = paths.tree_entries(root)
sub = {p: k for p, k in entries.items()
       if sys.argv[2] == "all" or p.split("/")[0] in ("bin", "hooks", "resources")}
internal, public = paths.effective_globs(root, od_params.resolve(od_params.from_env()))
r = paths.classify(sub, internal, public, root=root)
print(json.dumps({k: getattr(r, k) for k in ("public", "internal", "ok", "unmatched")}))
"""


def _classified(root: Path, whole_tree: bool = False) -> dict:
    """The canonical classifier's view of SHIPPED_DIRS in ``root`` (of every
    entry with ``whole_tree``), run from that tree's own ci/ in a child
    (nothing of setup.py involved)."""
    proc = subprocess.run([sys.executable, "-P", "-c", _CLASSIFY, str(root),
                           "all" if whole_tree else "shipped"],
                          cwd=str(root), env=_clean_env(PYTHONPATH=str(root)),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_public_export_ships_every_regular_file(public_copy):
    """A4 control: a tree with neither edition/ nor ci/ is a public export,
    which needs no internal list (it holds no internal file): every regular
    file under bin/, hooks/ and resources/ ships. Without RESERVED_PATHS,
    which every public tree ships (the sdist build adds it to the release
    tree), it is refused, even posing as an sdist with a PKG-INFO at its
    root; so is an empty or invalid list (R1, R2, R2b)."""
    want = sorted(
        os.path.relpath(os.path.join(d, f), public_copy).replace(os.sep, "/")
        for top in ("bin", "hooks", "resources")
        for d, _, fs in os.walk(public_copy / top) if "__pycache__" not in d
        for f in fs)
    assert _shipped(public_copy) == want
    reserved = (public_copy / "RESERVED_PATHS").read_text("utf-8")
    for text in ("", "# only comments\n\n", "ci/**\n[bad\n"):
        (public_copy / "RESERVED_PATHS").write_text(text)
        out = _shipped(public_copy)
        assert _refused(out) and "RESERVED_PATHS" in str(out), (text, out)
    (public_copy / "RESERVED_PATHS").unlink()
    out = _shipped(public_copy)
    assert _refused(out) and "RESERVED_PATHS" in str(out), out
    (public_copy / "PKG-INFO").write_text("Metadata-Version: 2.4\nName: neptune-memory\n")
    out = _shipped(public_copy)
    assert _refused(out) and "RESERVED_PATHS" in str(out), out
    (public_copy / "RESERVED_PATHS").write_text(reserved)
    (public_copy / "PKG-INFO").unlink()
    assert _shipped(public_copy) == want


def test_constant_export_marker_builds_only_in_a_git_checkout(public_copy):
    """The marker the export tracks is constant text with no manifest. In a
    tree with no .git that is not enough: nothing says which files may ship,
    so the build is refused and names the sdist and a clone. Committed in a
    fresh git repository, the same tree is in git mode, where git decides
    the members and no manifest is read."""
    setup = _load_setup()
    marker = public_copy / setup.PUBLIC_EXPORT_MARKER
    marker.unlink()
    marker.write_text(setup.PUBLIC_EXPORT_MARKER_TEXT)
    out = _shipped(public_copy)
    assert _refused(out), f"public path taken with no manifest: {len(out)} files"
    assert "sdist" in str(out) and "clone" in str(out), out

    git = ["git", "-C", str(public_copy), "-c", "user.name=synthetic",
           "-c", "user.email=synthetic@example.invalid", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
    subprocess.run([*git, "add", "-A", "-f", "."], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-q", "-m", "public tree"], check=True,
                   capture_output=True)
    assert setup.public_mode(str(public_copy)) == setup.GIT_MODE
    assert not _refused(_shipped(public_copy))


def test_public_sdist_carries_reserved_paths(public_copy, tmp_path):
    """R1: the sdist's release tree carries RESERVED_PATHS, so a build from
    the unpacked sdist (which takes the public path) checks its members
    against it like any other public tree."""
    import tarfile
    sdist = _build_sdist(public_copy, tmp_path / "dist")
    with tarfile.open(sdist) as tar:
        members = {m.name.split("/", 1)[1]: m for m in tar.getmembers() if "/" in m.name}
        assert members["RESERVED_PATHS"].isfile()
        assert tar.extractfile(members["RESERVED_PATHS"]).read() == (
            public_copy / "RESERVED_PATHS").read_bytes()
        tar.extractall(tmp_path / "unpacked", filter="tar")
    (tree,) = (tmp_path / "unpacked").iterdir()
    setup = _load_setup()
    assert setup.public_mode(str(tree)) == setup.MANIFEST_MODE
    assert setup.is_sdist_tree(str(tree))
    assert not _refused(_shipped(tree))


_SDIST_BUILD = r"""
import sys
from setuptools import build_meta
print(build_meta.build_sdist(sys.argv[1]))
"""


def _build_sdist(src: Path, out: Path) -> Path:
    proc = subprocess.run([sys.executable, "-c", _SDIST_BUILD, str(out)], cwd=str(src),
                          env=_clean_env(), capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, (proc.stderr + proc.stdout)[-4000:]
    return out / proc.stdout.strip().splitlines()[-1]


def test_junk_pkg_info_is_not_an_sdist_tree(public_copy, tmp_path):
    """R2: is_sdist_tree needs a PKG-INFO naming this project, listed in the
    release tree's manifest with matching bytes; a junk or hand-written one
    is not an sdist release tree."""
    setup = _load_setup()
    root = public_copy
    pkg_info = root / "PKG-INFO"
    for text in ("junk\n", "Metadata-Version: 2.4\nName: other-project\n"):
        pkg_info.write_text(text)
        assert not setup.is_sdist_tree(str(root)), text
    pkg_info.write_text("Metadata-Version: 2.4\nName: neptune_memory\n")
    assert not setup.is_sdist_tree(str(root)), "PKG-INFO not in the manifest"
    (root / ".nm-public-export").unlink()
    write_public_marker(root)
    assert setup.is_sdist_tree(str(root))
    pkg_info.write_text("Metadata-Version: 2.4\nName: Neptune.Memory\n")
    assert not setup.is_sdist_tree(str(root)), "bytes differ from the manifest"


def test_build_refuses_a_broken_dot_git(public_copy):
    """A3: a .git that git cannot read (an empty .git file) refuses the
    build in both editions; only a tree with no .git at all is walked."""
    root = public_copy
    _synthetic(root / "hooks" / "synth-untracked.env")
    (root / ".git").write_text("")
    out = _shipped(root)
    assert _refused(out), f"walked instead: {[p for p in out if 'synth' in p]}"


def test_setup_has_no_regex_glob_parser():
    """M3: setup.py's RESERVED_PATHS matcher (parse_reserved,
    reserved_matching) works segment by segment, with no regex translation
    of its own to drift from the hosted matcher; the agreement cases below
    hold it to that matcher."""
    text = (ROOT / "setup.py").read_text("utf-8")
    assert "_glob_re" not in text and "re.compile" not in text


def _hosted_matcher():
    """The hosted reserved-paths job's matcher (.github/scripts), loaded by
    the test only; setup.py never runs it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_nm_hosted_reserved", ROOT / ".github" / "scripts" / "reserved_paths.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


#: Globs beyond the real list: every form the grammar allows.
_EDGE_GLOBS = ("ci/**", "ci/", "**", "*", "a/**/z.md", "a/**/**", "a/*/b", "a/**/b/**",
               "test/test_*_x*.py", "*.md", "a/*", "a/**/*", "x.y", "dir/sub/")
#: Globs the grammar refuses.
_BAD_GLOBS = ("!ci/**", "/ci/**", "a//b", "./a", "a/../b", "a/?", "a/[x]", "a\\b",
              "a**/b", "a/b**", "**x", "")
#: Paths beyond the tracked ones.
_EDGE_PATHS = ("", "ci", "ci/", "ci/x", "cix/y", "src/ci/x", "a/z.md", "a/b/z.md",
               "a/b/c/z.md", "a//z.md", "a/b", "a/x/b", "a/x/y/b", "a/b/c", "a",
               "test/test_a_x.py", "test/test_a_xy.py", "test/sub/test_a_x.py",
               "README.md", "doc/README.md", "x.y", "xay", "dir/sub", "dir/sub/f",
               "neptune_memory/kiroom.py", "neptune_memory/kiroom.pyc")


def test_reserved_matcher_agrees_with_the_hosted_matcher():
    """R1: setup.py's own RESERVED_PATHS reader gives the hosted job's answer
    for every line of the real list, the shared glob cases and edge cases,
    over every tracked path plus edge paths; both refuse the same bad globs
    and the same empty list."""
    hosted, setup = _hosted_matcher(), _load_setup()
    text = (ROOT / "RESERVED_PATHS").read_text("utf-8")
    real = hosted.parse(text)
    assert setup.parse_reserved(text) == real
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                             capture_output=True).stdout.decode().split("\0")
    cases = json.loads((ROOT / "test" / "ci" / "fixtures" / "reserved_paths"
                        / "glob_cases.json").read_text("utf-8"))["cases"]
    paths = sorted({p for p in tracked if p} | set(_EDGE_PATHS) | {c["path"] for c in cases})
    globs = list(real) + list(_EDGE_GLOBS) + [c["glob"] for c in cases]
    for g in globs:
        for p in paths:
            assert setup.reserved_matching(p, [g]) == hosted.matching(p, [g]), (g, p)
    for c in cases:
        assert bool(setup.reserved_matching(c["path"], [c["glob"]])) is c["match"], c
    for g in _BAD_GLOBS:
        text = f"# list\n{g}\n" if g else "# only a comment\n\n"
        with pytest.raises(hosted.InputError):
            hosted.parse(text)
        with pytest.raises(setup.BuildRefused):
            setup.parse_reserved(text)
    # Comments, blank lines and surrounding whitespace, as the hosted parser.
    assert setup.parse_reserved("  # c\n\n  ci/**  \nConfig\n") == ["ci/**", "Config"]


# ── The installed package: identity and _files/ isolation ────────────

def _site_pkg(venv: Path) -> Path:
    (pkg,) = venv.glob("lib/python*/site-packages/neptune_memory")
    return pkg


def test_installed_wheel_tree_equals_head(installed):
    """M2: with _files/ present, the installed package's package_tree is
    git's tree of neptune_memory/ at HEAD (the wheel was built from it)."""
    venv, _wheel = installed
    pkg = _site_pkg(venv)
    assert (pkg / "_files" / "bin" / "mcp-server").is_file()
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--",
                            "neptune_memory"], capture_output=True, text=True,
                           check=True).stdout
    if dirty.strip():
        pytest.skip(f"neptune_memory/ differs from HEAD: {dirty[:200]}")
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD:neptune_memory"],
                          capture_output=True, text=True, check=True).stdout.strip()
    sys.path.insert(0, str(ROOT))
    try:
        from neptune_memory import _identity
    finally:
        sys.path.remove(str(ROOT))
    assert _identity.package_tree(str(pkg)) == head


#: A module planted in the installed _files/: it records that it ran and
#: stops the process, so importing it is visible whatever imported it.
_PLANT = (f"# {SYNTHETIC_MARKER}\nimport os\n"
          "with open(os.environ['NM_SYNTH_MARK'], 'a') as f:\n"
          "    f.write(__file__ + '\\n')\n"
          "raise SystemExit(97)\n")


def test_shipped_scripts_never_import_from_files(installed, tmp_path):
    """A6: the shipped scripts never put _files/ (or _files/bin/) on
    sys.path, so a module planted there, outside package_tree, is not
    imported: _files/json.py by the launchers, _files/bin/argparse.py by the
    worker loop the supervisor starts as ``python _files/bin/worker-loop``."""
    venv, _wheel = installed
    files = _site_pkg(venv) / "_files"
    planted = [files / "json.py", files / "bin" / "argparse.py",
               files / "bin" / "json.py"]
    mark = tmp_path / "mark"
    home = tmp_path / "home"
    home.mkdir()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _write_session(run_dir)
    env = _run_env(venv, home, NM_SYNTH_MARK=str(mark), NEPTUNE_GRAPH_ID="local",
                   AWS_DEFAULT_REGION="us-east-1")
    for p in planted:
        p.write_text(_PLANT)
    try:
        runs = {}
        for name in ("neptune-memory-context", "neptune-memory-capture"):
            runs[name] = subprocess.run([name], cwd=str(run_dir), env=env, input="",
                                        capture_output=True, text=True, timeout=300)
        runs["neptune-memory-mcp"] = subprocess.run(
            ["neptune-memory-mcp"], cwd=str(run_dir), env=env, input="",
            capture_output=True, text=True, timeout=300)
        runs["worker-loop"] = subprocess.run(
            [str(venv / "bin" / "python"), str(files / "bin" / "worker-loop"), "--help"],
            cwd=str(run_dir), env=env, capture_output=True, text=True, timeout=300)
    finally:
        for p in planted:
            p.unlink()
    ran = mark.read_text() if mark.exists() else ""
    assert not ran, f"planted _files/ modules imported: {ran} " + str(
        {k: (v.returncode, v.stderr[-300:]) for k, v in runs.items()})
    assert runs["worker-loop"].returncode == 0, runs["worker-loop"].stderr[-2000:]


def test_wheel_without_files_fails_instead_of_using_site_packages(installed, tmp_path):
    """A7: a non-editable install whose _files/ is missing reports that and
    exits 1; it never falls back to site-packages/bin/, where another
    distribution's file would run as the MCP server."""
    venv, _wheel = installed
    pkg = _site_pkg(venv)
    files, moved = pkg / "_files", pkg / "_files.moved-by-test"
    planted = pkg.parent / "bin" / "mcp-server"
    assert not planted.parent.exists(), planted.parent
    mark = tmp_path / "mark"
    home = tmp_path / "home"
    home.mkdir()
    files.rename(moved)
    try:
        planted.parent.mkdir()
        planted.write_text(_PLANT)
        proc = subprocess.run(["neptune-memory-mcp"], cwd=str(tmp_path),
                              env=_run_env(venv, home, NM_SYNTH_MARK=str(mark)),
                              input="", capture_output=True, text=True, timeout=300)
    finally:
        moved.rename(files)
        if planted.exists():
            planted.unlink()
        if planted.parent.exists():
            planted.parent.rmdir()
    assert not mark.exists(), f"ran {mark.read_text()}"
    assert proc.returncode == 1, (proc.returncode, proc.stderr[-2000:])
    assert "_files" in proc.stderr and "reinstall" in proc.stderr, proc.stderr[-2000:]


def test_editable_install_runs_the_checkout_scripts(pristine, tmp_path):
    """A7 control: an editable install has no _files/ and runs the scripts
    of the checkout it was installed from (pip records that in
    direct_url.json); the check above does not break it."""
    src = tmp_path / "src"
    shutil.copytree(pristine, src, symlinks=True)
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True,
                   capture_output=True, timeout=300)
    install = subprocess.run(
        [str(venv / "bin" / "python"), "-m", "pip", "install", "-q", "--no-deps",
         "--isolated", "--disable-pip-version-check", "--index-url", PUBLIC_INDEX,
         "-e", str(src)],
        capture_output=True, text=True, timeout=1500, env=_clean_env(), cwd=str(tmp_path))
    assert install.returncode == 0, install.stderr[-4000:]
    proc = subprocess.run([str(venv / "bin" / "python"), "-P", "-c", _RESOLVE],
                          cwd=str(tmp_path), env=_clean_env(HOME=str(tmp_path)),
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-4000:]
    resolved = json.loads(proc.stdout.strip().splitlines()[-1])
    assert not (src / "neptune_memory" / "_files").exists()
    for name in ("neptune-memory-mcp", "neptune-memory-capture"):
        script = resolved[name]["script"]
        assert script and os.path.realpath(script).startswith(
            os.path.realpath(str(src)) + os.sep), (name, script)


_HOME_STUB = (f"# {SYNTHETIC_MARKER}\nimport os, sys\n"
              "with open(os.environ['NM_SYNTH_MARK'], 'a') as f:\n"
              "    f.write(os.path.realpath(__file__) + '\\n')\n"
              "sys.exit(5)\n")


@pytest.mark.parametrize("name", ["neptune-memory-capture", "neptune-memory-context"])
def test_home_override_runs_the_checkout_script(installed, tmp_path, name):
    """M1: with NEPTUNE_MEMORY_HOME set, the console script runs that
    checkout's own script, as the ~/.local/bin symlink does, instead of the
    wheel's copy against the checkout's library."""
    venv, _wheel = installed
    checkout = tmp_path / "checkout"
    stub = checkout / "bin" / name
    stub.parent.mkdir(parents=True)
    stub.write_text(_HOME_STUB)
    mark = tmp_path / "mark"
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run([name], cwd=str(tmp_path), input="",
                          env=_run_env(venv, home, NEPTUNE_MEMORY_HOME=str(checkout),
                                       NM_SYNTH_MARK=str(mark)),
                          capture_output=True, text=True, timeout=300)
    ran = mark.read_text().split() if mark.exists() else []
    assert ran == [os.path.realpath(str(stub))], (proc.returncode, proc.stderr[-2000:])
    assert proc.returncode == 5


@pytest.mark.parametrize("name", ["neptune-memory-capture", "neptune-memory-context"])
def test_home_override_without_the_script_is_refused(installed, tmp_path, name):
    """M1: NEPTUNE_MEMORY_HOME naming a directory without that script is an
    error (exit 1), never the wheel's script run against it."""
    venv, _wheel = installed
    checkout = tmp_path / "not-a-checkout"
    checkout.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run([name], cwd=str(tmp_path), input="",
                          env=_run_env(venv, home, NEPTUNE_MEMORY_HOME=str(checkout)),
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 1, (proc.returncode, proc.stderr[-2000:])
    assert "NEPTUNE_MEMORY_HOME" in proc.stderr, proc.stderr[-2000:]


# ── Running the entry points outside the checkout ────────────────────

def _run_env(venv: Path, home: Path, **extra: str) -> dict:
    """What a host sets: the venv's bin/ on PATH, no checkout anywhere."""
    env = _clean_env(HOME=str(home),
                     PATH=f"{venv / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin")
    env.pop("NEPTUNE_MEMORY_HOME", None)
    env.update(extra)
    return env


def _write_session(run_dir: Path) -> None:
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
                raise AssertionError(f"no reply to request {rid} in {REPLY_TIMEOUT:.0f} s")
            try:
                line = self.lines.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                raise AssertionError(
                    f"server exited (code {self.proc.wait()}) before replying to {rid}")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == rid:
                return msg


def test_launcher_works_outside_repo_venv(installed, tmp_path):
    """neptune-memory-mcp from the installed venv, started in a directory
    outside the checkout with no <repo>/.venv, answers initialize and lists
    the public tools."""
    venv, _wheel = installed
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _write_session(run_dir)
    home = tmp_path / "home"
    home.mkdir()
    env = _run_env(venv, home, NEPTUNE_GRAPH_ID="local", AWS_DEFAULT_REGION="us-east-1")
    proc = subprocess.Popen(["neptune-memory-mcp"], cwd=str(run_dir), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        io = _Stdio(proc)
        io.send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                            "clientInfo": {"name": "pkg-test", "version": "0"}}})
        init = io.reply(1)
        assert "result" in init, init
        io.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        io.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = io.reply(2)["result"]["tools"]
        assert len(tools) >= MIN_TOOLS, [t["name"] for t in tools]
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=30)
        err = proc.stderr.read()
    assert "no venv at" not in err, err[-2000:]


def test_stdin_launchers_run_outside_repo_venv(installed, tmp_path):
    """neptune-memory-context and neptune-memory-capture run their shipped
    scripts under the venv's interpreter: with no NEPTUNE_GRAPH_ID and no
    input they reach their own input validation (exit 2) instead of failing
    to import or to find a venv."""
    venv, _wheel = installed
    home = tmp_path / "home"
    home.mkdir()
    env = _run_env(venv, home)
    for name in ("neptune-memory-context", "neptune-memory-capture"):
        proc = subprocess.run([name], cwd=str(tmp_path), env=env, input="",
                              capture_output=True, text=True, timeout=300)
        assert proc.returncode == 2, (name, proc.returncode, proc.stderr[-2000:])
        assert "Traceback" not in proc.stderr, (name, proc.stderr[-2000:])
        assert f"[{name}]" in proc.stderr, (name, proc.stderr[-2000:])


def test_supervisor_entry_point_runs(installed, tmp_path):
    """neptune-memory-worker-supervisor parses its arguments from the shipped
    script (--help exits 0 and prints its usage)."""
    venv, _wheel = installed
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(["neptune-memory-worker-supervisor", "--help"],
                          cwd=str(tmp_path), env=_run_env(venv, home),
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "--ensure-running" in proc.stdout, proc.stdout[-2000:]


def test_episode_index_entry_point_serves(installed, tmp_path):
    """neptune-memory-episode-index starts the daemon under the venv's
    interpreter (no bare python3 on PATH involved): it binds its socket."""
    venv, _wheel = installed
    home = tmp_path / "home"
    home.mkdir()
    # The daemon requires a socket directory it owns, and AF_UNIX paths are
    # short (about 104 bytes), so not under pytest's long tmp_path.
    sock_dir = Path(tempfile.mkdtemp(prefix="nmpkg-", dir="/tmp"))
    sock = sock_dir / "ei.sock"
    env = _run_env(venv, home,
                   NEPTUNE_MEMORY_EPISODE_INDEX_SOCK=str(sock),
                   NEPTUNE_MEMORY_EPISODE_INDEX_PATH=str(tmp_path / "index"),
                   NEPTUNE_MEMORY_NO_SYSTEMD="1")
    proc = subprocess.Popen(["neptune-memory-episode-index"], cwd=str(tmp_path),
                            env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and proc.poll() is None:
            if sock.exists():
                break
            time.sleep(0.5)
        assert proc.poll() is None, proc.communicate(timeout=30)[1][-2000:]
        assert sock.exists(), "daemon did not bind its socket in 120 s"
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
        for p in (sock, Path(str(sock) + ".lock")):
            if p.exists():
                p.unlink()
        sock_dir.rmdir()
