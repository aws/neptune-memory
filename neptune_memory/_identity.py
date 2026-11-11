# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Code identity of the running NeptuneMemory install.

``ServerVersion`` reports a version and a *source identity*, so anyone can
check which code an install runs. The design leaves the choice of identity
open, so the identity source is the
``IDENTITY_SOURCE`` parameter and every value is supported:

``auto`` (default)
    The commit SHA when the install root is a git checkout (``.git``
    exists and is the toplevel), else the build stamp, else the tree hash
    of the installed package files. ``auto`` is the default meta-value, not
    a fourth identity option.
``sha``
    The commit SHA, read from git, or from the build stamp when there is no
    ``.git`` (a ``git archive`` export or an installed wheel).
``build-stamp``
    The stamp written at build or export time (commit, tree, time), falling
    back to git on a checkout, which carries no stamp.
``tree-hash``
    The git tree id of the source commit, from git or from the stamp. With
    neither, the git tree id of the installed ``neptune_memory/`` files
    (``package_tree``). A stamp that carries no tree is an error, not a
    success with a null tree.

Every result also carries ``package_tree``: the git tree id of the
``neptune_memory/`` directory as installed, computed from the files with
git's own tree algorithm (SHA-1 object ids; ``__pycache__``, ``*.pyc``,
the build stamp and a built package's ``_files/`` copy of ``bin/``,
``hooks/`` and ``resources/`` are skipped, as are empty directories, which git cannot
store). It needs no producer, so a ``git archive`` export (what Fargate
ships) and an editable ``bin/setup`` install report a real value, and it
equals ``git rev-parse <commit>:neptune_memory`` when the installed files
match that commit. ``tree_of`` says whether ``tree`` names the commit's
root tree (``commit``) or the installed package (``package``).

The parameter is read from ``NEPTUNE_MEMORY_IDENTITY_SOURCE``; unset means
``auto``. An unknown value reports ``source: "unknown"`` with a reason; it
never guesses.

The build stamp is ``neptune_memory/_build_stamp.json`` in the *built or
exported* copy only. ``setup.py`` build_py writes it into ``build_lib``, and
an export step writes it with ``python -m neptune_memory._identity stamp
<package-dir> <source-checkout>``. The source tree is never stamped. A wheel
built by ``python -m build`` (sdist first, then a wheel in a temporary
directory) has no ``.git`` and so no stamp; only an in-tree ``pip wheel .``
stamps. It still reports ``package_tree``.

The dirty flag uses ``git status --untracked-files=no``: an untracked file,
even an imported ``.py``, does not mark a checkout dirty. It does change
``package_tree``, which hashes the files present.

The internal edition also reports ``upstream_commit``: the ``Upstream-Commit``
trailer of the newest vendoring commit (or the stamped copy of it). When no
trailer is reachable it reports ``upstream_commit: null`` with an
``upstream_reason``, so a missing vendored identity never looks like a public
build. Every result names its ``edition``. That value
is informational; the vendored-tree proof compares trees and never trusts the
trailer on its own.

This module uses the standard library only, so ``setup.py`` can load it
before the package is installed.
"""

import datetime
import hashlib
import json
import os
import re
import stat
import subprocess
import sys

#: Values the IDENTITY_SOURCE parameter accepts.
IDENTITY_SOURCES = ("auto", "sha", "build-stamp", "tree-hash")
DEFAULT_SOURCE = "auto"
ENV_VAR = "NEPTUNE_MEMORY_IDENTITY_SOURCE"
STAMP_NAME = "_build_stamp.json"
UPSTREAM_TRAILER = "Upstream-Commit"

#: Names skipped when hashing installed files: build output and the stamp.
_SKIP_DIRS = ("__pycache__",)
#: Skipped at the package's top level only: the bin/, hooks/ and resources/
#: copies a built package carries for its console scripts (setup.py,
#: console_scripts.FILES_DIR). They are not neptune_memory/ in git, so
#: hashing them would make package_tree differ from <commit>:neptune_memory.
_SKIP_TOP_DIRS = ("_files",)
_SKIP_SUFFIXES = (".pyc", ".pyo")
_SKIP_NAMES = (STAMP_NAME, f"{STAMP_NAME}.tmp")

_OID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_GIT_TIMEOUT_S = 5


def _default_root():
    # The directory holding the neptune_memory package: the repo root for a
    # checkout or export, site-packages for an installed wheel.
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PROJECT_NAME = "neptune-memory"

_TOML_TABLE = re.compile(r"^\s*\[\s*([^\]\s]+)\s*\]\s*(#.*)?$")
_TOML_STRING_KEY = re.compile(
    r"""^\s*(name|version)\s*=\s*(["'])([^"']+)\2\s*(#.*)?$""")


def _project_table(path):
    """``name`` and ``version`` of ``[project]`` in a pyproject.toml.

    Uses ``tomllib`` when present. Python 3.10 has none and ``tomli`` is not a
    declared dependency, so there a minimal line reader takes plain one-line
    quoted strings, which is how this project writes both keys. A value it
    cannot read is simply absent, and the caller falls back to metadata.
    """
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        tomllib = None
    if tomllib is not None:
        with open(path, "rb") as f:
            return tomllib.load(f).get("project") or {}
    project, table = {}, None
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = _TOML_TABLE.match(line)
            if m:
                table = m.group(1)
                continue
            if table == "project":
                m = _TOML_STRING_KEY.match(line)
                if m:
                    project.setdefault(m.group(1), m.group(3))
    return project


def package_version(root=None):
    """The NeptuneMemory version this install runs, or ``"unknown"``.

    A checkout or export has ``pyproject.toml`` beside the package and it is
    always current, so it wins, but only when its ``[project].name`` is
    ``neptune-memory``: an installed wheel sits in site-packages (or a
    ``pip --target`` dir), where a ``pyproject.toml`` there belongs to
    something else. Otherwise the installed distribution metadata answers.
    Server telemetry, telemetry.py and the ``ServerVersion`` tool all call
    this, so they cannot disagree.
    """
    path = os.path.join(root or _default_root(), "pyproject.toml")
    try:
        project = _project_table(path)
        if project.get("name") == PROJECT_NAME and isinstance(project.get("version"), str):
            return project["version"]
    except Exception:
        pass  # absent or unreadable: an installed package, use its metadata
    try:
        from importlib.metadata import version
        return version(PROJECT_NAME)
    except Exception:
        return "unknown"


def requested_source():
    """The IDENTITY_SOURCE parameter (unvalidated); ``auto`` when unset."""
    return os.environ.get(ENV_VAR) or DEFAULT_SOURCE


def _git(root, *args):
    """Run a read-only git command in ``root``; None on any failure.

    GIT_* variables are dropped so an inherited GIT_DIR or GIT_WORK_TREE
    cannot point the query at another repository, and core.fsmonitor is
    disabled so a repository config cannot run a command through it.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        out = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", root, *args],
            capture_output=True, text=True, env=env, timeout=_GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def _oid(value):
    return value if isinstance(value, str) and _OID.match(value) else None


def _git_identity(root):
    """``{commit, tree, dirty}`` when ``root`` is a git toplevel, else None.

    A root that merely sits inside some other repository (for example a
    site-packages directory under a checkout) is not a git install: borrowing
    the outer repository's SHA would misreport the running code.
    """
    if not os.path.lexists(os.path.join(root, ".git")):
        return None
    top = _git(root, "rev-parse", "--show-toplevel")
    if not top or os.path.realpath(top) != os.path.realpath(root):
        return None
    commit = _oid(_git(root, "rev-parse", "--verify", "HEAD^{commit}"))
    tree = _oid(_git(root, "rev-parse", "--verify", "HEAD^{tree}"))
    if not commit or not tree:
        return None
    status = _git(root, "status", "--porcelain", "--untracked-files=no")
    return {"commit": commit, "tree": tree,
            # Unknown status counts as dirty: the SHA alone is then not proof.
            "dirty": status is None or bool(status)}


def _git_upstream(root):
    """The Upstream-Commit trailer of the newest vendoring commit, or None."""
    out = _git(root, "log", "-n", "1", "-E",
               f"--grep=^{UPSTREAM_TRAILER}: ",
               f"--format=%(trailers:key={UPSTREAM_TRAILER},valueonly,"
               "separator=%x0a)")
    if not out:
        return None
    # A commit with several trailers names one upstream commit, the last.
    return _oid(out.splitlines()[-1].strip())


def _git_object(kind, data):
    return hashlib.sha1(b"%s %d\0" % (kind, len(data)) + data)


def _tree_entries(path, skip_dirs=()):
    """Git tree entries of ``path``: (sort key, mode, name, raw id) tuples.

    ``skip_dirs`` names directories skipped in ``path`` itself (not below).
    Returns None for a directory with nothing git could store.
    """
    entries = []
    for entry in os.scandir(path):
        name = entry.name
        if entry.is_symlink():
            target = os.fsencode(os.readlink(entry.path))
            entries.append((name, b"120000", name,
                            _git_object(b"blob", target).digest()))
        elif entry.is_dir():
            if name in _SKIP_DIRS or name in skip_dirs:
                continue
            sub = _tree_entries(entry.path)
            if sub is None:
                continue
            # Git sorts a tree as if its name ended in "/".
            entries.append((name + "/", b"40000", name, sub))
        elif entry.is_file():
            if name in _SKIP_NAMES or name.endswith(_SKIP_SUFFIXES):
                continue
            with open(entry.path, "rb") as f:
                blob = _git_object(b"blob", f.read()).digest()
            mode = (b"100755" if entry.stat().st_mode & stat.S_IXUSR
                    else b"100644")
            entries.append((name, mode, name, blob))
    if not entries:
        return None
    entries.sort(key=lambda e: os.fsencode(e[0]))
    body = b"".join(mode + b" " + os.fsencode(name) + b"\0" + oid
                    for _, mode, name, oid in entries)
    return _git_object(b"tree", body).digest()


def package_tree(pkg_dir):
    """The git tree id of the files in ``pkg_dir``, or None.

    Same result as ``git write-tree`` over those files (SHA-1 ids), minus
    build output, the stamp and the shipped-scripts copy (``_files/``, at
    the top level only; a nested ``_files`` is hashed). None when the
    directory is missing, unreadable or holds nothing git could store.

    Not covered: the scripts the console entry points execute
    (``_files/bin/mcp-server``, the capture and context launchers, the
    worker supervisor and worker loop, neptune_memory/console_scripts.py)
    are outside ``package_tree``, as ``bin/`` of a checkout always was. The
    scripts never put ``_files/`` on sys.path, so modules they import come
    from the hashed package, not from that copy.
    """
    try:
        raw = _tree_entries(pkg_dir, _SKIP_TOP_DIRS)
    except OSError:
        return None
    return raw.hex() if raw else None


def read_build_stamp(pkg_dir):
    """The validated stamp in ``pkg_dir``, or None when absent or malformed."""
    try:
        with open(os.path.join(pkg_dir, STAMP_NAME)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not _oid(data.get("commit")):
        return None
    stamp = {"commit": data["commit"], "tree": _oid(data.get("tree")),
             "dirty": data.get("dirty") is True,
             "built_at": data.get("built_at") if isinstance(
                 data.get("built_at"), str) else None}
    if _oid(data.get("upstream_commit")):
        stamp["upstream_commit"] = data["upstream_commit"]
    return stamp


def _edition(edition):
    if edition is not None:
        return edition
    from neptune_memory.edition import EDITION
    return EDITION


def write_build_stamp(pkg_dir, source_root, edition=None):
    """Stamp the built or exported package ``pkg_dir`` from ``source_root``.

    ``source_root`` must be the git checkout the copy was made from. Raises
    ValueError when it is not one, so a build never writes an empty stamp.
    Returns the stamp written.
    """
    ident = _git_identity(os.path.abspath(source_root))
    if ident is None:
        raise ValueError(f"{source_root} is not a git checkout; cannot stamp")
    stamp = dict(ident)
    stamp["built_at"] = datetime.datetime.now(datetime.timezone.utc) \
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    if _edition(edition) == "amazon":
        upstream = _git_upstream(os.path.abspath(source_root))
        if upstream:
            stamp["upstream_commit"] = upstream
    path = os.path.join(pkg_dir, STAMP_NAME)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(stamp, f, indent=1, sort_keys=True)
        f.write("\n")
    # Rename over any existing file; if build_lib links back to the source
    # tree this replaces the link instead of writing through it.
    os.replace(tmp, path)
    return stamp


def resolve(root=None, source=None, edition=None):
    """The source identity of the install at ``root``.

    Always returns ``requested``, ``source`` (the identifier kind reported,
    or ``unknown``), ``commit``, ``tree``, ``edition`` and ``package_tree``.
    ``origin`` says where the value came from (``git``, ``build-stamp`` or
    ``installed-files``); ``reason`` explains an unknown. The internal
    edition always adds ``upstream_commit`` (null with ``upstream_reason``
    when no trailer is reachable).
    """
    root = os.path.abspath(root or _default_root())
    requested = source or requested_source()
    out = {"requested": requested, "source": "unknown",
           "commit": None, "tree": None}
    if requested not in IDENTITY_SOURCES:
        out["reason"] = (f"{ENV_VAR}={requested!r} is not one of "
                         f"{', '.join(IDENTITY_SOURCES)}")
        return out

    pkg_dir = os.path.join(root, "neptune_memory")
    edition = _edition(edition)
    out["edition"] = edition
    out["package_tree"] = package_tree(pkg_dir)
    git = _git_identity(root)
    stamp = read_build_stamp(pkg_dir)
    if requested == "auto":
        kind = ("sha" if git else "build-stamp" if stamp else "tree-hash")
    else:
        kind = requested
    # A stamp is preferred only for build-stamp; every other kind reads the
    # live checkout first, because a stale stamp there would mislead.
    order = (stamp, git) if kind == "build-stamp" else (git, stamp)
    found = next((x for x in order if x), None)

    if found is None:
        if kind == "tree-hash" and out["package_tree"]:
            # No commit is known, but the installed files are: report their
            # tree, never a guessed commit.
            out.update(source="tree-hash", tree=out["package_tree"],
                       tree_of="package", origin="installed-files")
        else:
            out["reason"] = ("no .git checkout and no build stamp at this "
                             "root" + ("" if out["package_tree"] else
                                       ", and no package files to hash"))
    elif kind == "tree-hash" and not found.get("tree"):
        # A stamp (hand-made or older) with a commit but no tree must
        # not report tree-hash success with a null tree.
        out["reason"] = (f"tree-hash requested but the build stamp in "
                         f"{pkg_dir} has no tree")
    else:
        out.update(source=kind, commit=found["commit"],
                   tree=found.get("tree"), dirty=found["dirty"],
                   origin="git" if found is git else "build-stamp")
        if out["tree"]:
            out["tree_of"] = "commit"
        if found is stamp and stamp.get("built_at"):
            out["built_at"] = stamp["built_at"]

    if edition == "amazon":
        # Always present in the internal edition, so a build whose vendored
        # identity is missing never has the shape of a public build.
        if found is git:
            upstream, where = _git_upstream(root), "the git history"
        elif found is stamp:
            upstream, where = stamp.get("upstream_commit"), "the build stamp"
        else:
            upstream, where = None, "this install (no .git and no stamp)"
        out["upstream_commit"] = upstream
        if not upstream:
            out["upstream_reason"] = (f"internal edition, but no "
                                      f"{UPSTREAM_TRAILER} trailer in {where}")
    return out


def _main(argv):
    if len(argv) == 4 and argv[1] == "stamp":
        print(json.dumps(write_build_stamp(argv[2], argv[3]), sort_keys=True))
        return 0
    if len(argv) <= 3 and (len(argv) == 1 or argv[1] != "stamp"):
        # [SOURCE [ROOT]]: resolve and print. An identity that cannot be
        # produced exits 1 with the reason on stderr, so a script never
        # mistakes "unknown" for a value.
        ident = resolve(root=argv[2] if len(argv) == 3 else None,
                        source=argv[1] if len(argv) >= 2 else None)
        print(json.dumps(ident, sort_keys=True))
        if ident["source"] == "unknown":
            print(f"error: identity unknown: {ident['reason']}",
                  file=sys.stderr)
            return 1
        return 0
    print("usage: python -m neptune_memory._identity "
          "[SOURCE [ROOT]] | stamp PACKAGE_DIR SOURCE_CHECKOUT",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
