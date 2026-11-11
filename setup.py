# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory setuptools packaging shim.

Package metadata lives in pyproject.toml; package-build/test options live in
setup.cfg.

Edition stamping (R22b): when NEPTUNE_MEMORY_BUILD_EDITION is set at build
time, build_py rewrites the EDITION constant in the built copy of
neptune_memory/edition.py. The source tree keeps EDITION = "oss".

An editable install (pip install -e, uv sync) imports edition.py straight
from the source tree, so it cannot carry a non-oss edition. Such a build
exits non-zero rather than silently installing the public edition.

Code identity: build_py also writes neptune_memory/_build_stamp.json
into the built copy (commit, tree, build time) when the build runs from a git
checkout, so an installed wheel can report the commit it was built from
through ServerVersion. A build from a tree with no .git writes no stamp.

Shipped scripts (R7f): a non-editable build copies bin/, hooks/ and
resources/ into the built package as neptune_memory/_files/, and an sdist
carries them at its root, so the console entry points
(neptune_memory/console_scripts.py) work from a wheel with no checkout
beside it. In the internal edition's tree (it has edition/ or ci/) only the
files the canonical path classifier (ci/sync/paths.py, the one the public
export runs) calls public are copied; the build fails when that classifier
or its lists are missing, when a file does not classify cleanly, or when any
candidate is a symlink. A genuine public tree holds no internal file; a
hand-made one is refused only as far as shipped_files documents. In a clone of
the public repository (git mode: HEAD, index and history hold no edition/
and no ci/, HEAD tracks .nm-public-export), the public path ships a file (a package
module, a _files/ copy, an sdist member) only when git tracks it as a
regular file; contributor commits change files, so no frozen list can gate
them. A tree with no .git has no git to ask, so it builds only when its
.nm-public-export lists every file it holds with its sha256, and a file ships
only when it is on that list with matching bytes (manifest mode, public_mode).
Only the sdist build writes that manifest (write_public_marker, into the
sdist). The marker the export tracks (ci.sync.export_tree) is constant text
with no manifest, so it never changes between exports; a copy of a public
commit with no .git (a source archive) is refused, and builds from a clone of
the repository or from the sdist.

egg-info: the wheel's .dist-info and the sdist carry only the files
egg_info writes, and a symlink in the egg-info directory refuses the build,
on both paths.

sdist members: built from the internal tree, an sdist carries only the files
the same classifier calls public, plus the metadata the build writes
(sdist.make_distribution, sdist_members). This is the role of setuptools'
manifest template, done with the classifier instead of a second hand-kept
list. setuptools'
defaults (test/test*.py, every package module) would otherwise put internal
tests and modules in it. The wheel built from the internal tree still
carries every package module; only its _files/ copy is filtered.
"""

import functools
import importlib.util
import os
import shutil
import stat
import subprocess
import sys

#: Top-level directories shipped as package data in neptune_memory/_files/.
SHIPPED_DIRS = ("bin", "hooks", "resources")
#: Where they go inside the built package (console_scripts.FILES_DIR).
FILES_DIR = os.path.join("neptune_memory", "_files")
#: Top-level entries only the internal edition's tree carries. RESERVED_PATHS
#: reserves both wholesale (edition/**, ci/**), so a public export never has
#: either. Their absence on disk alone proves nothing (a work-tree rm, a
#: rename, a sparse checkout or a copy drops them), so is_public_export also
#: asks git and requires PUBLIC_EXPORT_MARKER.
_INTERNAL_MARKERS = ("edition", "ci")
#: The file ci.sync.export_tree writes at the root of every public export
#: (the constant PUBLIC_EXPORT_MARKER_TEXT), and the sdist writes into its own
#: tree with the manifest of its files. It is never tracked in the internal
#: repository, so a copy of the internal tree does not carry it.
PUBLIC_EXPORT_MARKER = ".nm-public-export"
PUBLIC_EXPORT_MARKER_TEXT = (
    "This tree is a public neptune-memory tree: every file in it is public.\n"
    "The public export generates this file; do not edit it. setup.py builds\n"
    "a tree with no edition/ and no ci/ only when this file is present. The\n"
    "sdist build adds a sha256 manifest of the sdist's files to its copy.\n")
#: What an internal tree needs to classify its files: the lists and the
#: canonical classifier (ci/sync/paths.py, design 5.2) that the export uses.
_INTERNAL_INPUTS = ("RESERVED_PATHS", "edition/PATHS", "ci/sync/__init__.py",
                    "ci/sync/paths.py", "ci/sync/od_params.py")
#: The classifier's modules, imported from the tree being built.
_CLASSIFIER_MODULES = ("ci", "ci.sync", "ci.sync.od_params", "ci.sync.paths")


class BuildRefused(Exception):
    """The build would ship something it must not; nothing was copied."""


def _edition_stamp():
    """Load neptune_memory/edition_stamp.py by path: the one stamp helper
    that bin/setup and the Fargate bootstrap also use (T111). It is
    stdlib-only, so this works before any dependency is installed, and by
    path so it never imports the neptune_memory package."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "neptune_memory", "edition_stamp.py")
    spec = importlib.util.spec_from_file_location("_nm_edition_stamp", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def requested_edition():
    """Return NEPTUNE_MEMORY_BUILD_EDITION, or None when it is unset.

    Exits non-zero on a value that is not a known edition.
    """
    stamp = _edition_stamp()
    try:
        return stamp.requested_edition()
    except stamp.EditionStampError as exc:
        sys.exit(str(exc))


def rewrite_edition(path):
    """Rewrite EDITION in ``path`` from NEPTUNE_MEMORY_BUILD_EDITION.

    No-op when the variable is unset. Exits non-zero on an unknown value or
    when the file does not hold exactly one EDITION assignment. The helper
    writes a new file and renames it over the old one, so a build_lib that
    links back to the source tree never stamps the checked-in edition.py.
    """
    value = requested_edition()
    if value is None:
        return
    stamp = _edition_stamp()
    try:
        stamp.rewrite_edition(path, value)
    except stamp.EditionStampError as exc:
        sys.exit(str(exc))


def _load_identity():
    """Load neptune_memory/_identity.py from this source tree by path.

    setup.py runs before the package is installed, and importing the
    package itself would pull in its dependencies; _identity uses the
    standard library only.
    """
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location(
        "_nm_identity", os.path.join(here, "neptune_memory", "_identity.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stamp_build(build_lib, source_root):
    """Write the code-identity build stamp into ``build_lib``/neptune_memory.

    No-op (returns None) when ``source_root`` is not a git checkout, for
    example a build from an sdist or a git archive export: there is no
    commit to name, and the identity then reports unknown, never a guess.
    """
    identity = _load_identity()
    pkg_dir = os.path.join(build_lib, "neptune_memory")
    try:
        return identity.write_build_stamp(
            pkg_dir, source_root, edition=requested_edition() or "oss")
    except ValueError:
        return None


def is_public_export(source_root):
    """True for a public tree (a public export or a clone of the public
    repository, or an sdist), whose files ship without classification;
    False for the internal edition's tree, whose files must be classified
    before they ship. See public_mode, which this wraps."""
    return public_mode(source_root) is not None


#: public_mode's answers for a public tree.
GIT_MODE = "git"
MANIFEST_MODE = "manifest"


def public_mode(source_root):
    """None for the internal edition's tree; GIT_MODE or MANIFEST_MODE for a
    public tree, naming the evidence its members are checked against.

    A tree is internal when edition/ or ci/ is on disk, or, in a git
    checkout, when the index or HEAD has anything under either (a work-tree
    rm, a rename or a sparse checkout leaves them tracked, and
    ``git rm --cached`` leaves them in HEAD). A tree with neither is
    public only when it carries PUBLIC_EXPORT_MARKER as a regular file.

    GIT_MODE: a git checkout with a commit at HEAD whose HEAD and index hold
    no edition/ and no ci/, with no commit in its history holding either
    (``git rev-list -1 HEAD -- edition ci`` is empty; a shallow clone is
    checked over the commits it has), and whose HEAD tracks the marker. This is a
    clone of the public repository or an export; it receives commits
    export_tree never wrote (a contributor's branch, a merged pull request),
    and its tracked marker is the constant text with no manifest, so no
    manifest is read: a member ships when git tracks it as a regular file
    (verify_public).

    MANIFEST_MODE: every other public tree (no .git, or a checkout with an
    unborn HEAD, where git holds no evidence). A member ships only when the
    marker's manifest lists it with matching bytes. The sdist build is the
    only writer of that manifest (write_public_marker), so in practice this
    is the unpacked sdist; any other such tree (a source archive of a public
    commit, carrying the constant marker) is refused by read_manifest.

    Raises BuildRefused when git cannot answer in a checkout, and when a tree
    without edition/ and ci/ has no marker (a copy of the internal tree with
    both removed looks exactly like that): both fail closed.
    """
    if any(os.path.lexists(os.path.join(source_root, d)) for d in _INTERNAL_MARKERS):
        return None
    git_state = None
    if os.path.lexists(os.path.join(source_root, ".git")):
        git_state = _git_internal_state(source_root)
        if git_state == "internal":
            return None
        if git_state.startswith("history:"):
            raise BuildRefused(
                f"{source_root} is a git checkout with no edition/ and no ci/ at "
                f"HEAD, but its history has edition/ or ci/ (commit "
                f"{git_state.split(':', 1)[1][:12]}), so it is a branch of the "
                "internal repository, not a clone of the public one; build "
                "from a complete internal checkout or from a tree "
                "ci.sync.export_tree wrote")
    if _disk_kind(os.path.join(source_root, PUBLIC_EXPORT_MARKER)) != "file":
        raise BuildRefused(
            f"{source_root} has no edition/ and no ci/, but no "
            f"{PUBLIC_EXPORT_MARKER} either, so it is not known to be a public "
            "export (a copy of the internal tree with both removed looks the "
            "same); build from a complete internal checkout or from a tree "
            "ci.sync.export_tree wrote")
    if git_state == "public" and PUBLIC_EXPORT_MARKER not in _git_head_paths(
            source_root, PUBLIC_EXPORT_MARKER):
        raise BuildRefused(
            f"{source_root} is a git checkout with no edition/ and no ci/, but "
            f"its HEAD does not track {PUBLIC_EXPORT_MARKER}, which every "
            "commit of the public repository carries; build from a clone of "
            "the public repository or from a tree ci.sync.export_tree wrote")
    # Every public tree ships RESERVED_PATHS (an export copies it, the sdist
    # build adds it to the release tree), and the public path checks each
    # member against it (refuse_reserved): a missing, empty or invalid list
    # refuses the build here.
    public_reserved_globs(source_root)
    if git_state == "public":
        return GIT_MODE
    read_manifest(source_root)
    return MANIFEST_MODE


#: Largest RESERVED_PATHS the public path reads (the hosted job's limit).
_RESERVED_MAX_BYTES = 64 * 1024


def _reserved_glob(glob):
    """``glob`` with a trailing ``/`` read as ``/**``, or BuildRefused when
    the RESERVED_PATHS grammar does not allow it. The grammar is the hosted
    reserved-paths job's (.github/scripts/reserved_paths.py, which setup.py
    never runs): ``*`` stays within one segment, ``**`` is a whole segment
    spanning any number of them; ``?``, ``[``, ``]``, ``\\``, a leading
    ``!`` or ``/``, and empty, ``.`` or ``..`` segments are invalid.
    test_reserved_matcher_agrees_with_the_hosted_matcher holds the two
    readers to the same answers."""
    if glob.endswith("/"):
        glob += "**"
    segs = glob.split("/")
    if (glob.startswith(("!", "/")) or any(s in ("", ".", "..") for s in segs)
            or set(glob) & set("?[]\\")
            or any("**" in s and s != "**" for s in segs)):
        raise BuildRefused(f"RESERVED_PATHS: {glob!r} is not a valid reserved glob")
    return glob


def parse_reserved(text):
    """The globs of a RESERVED_PATHS text, as the hosted job reads them:
    ``#`` comments and blank lines are skipped and each line is stripped and
    validated. Raises BuildRefused on an invalid glob or an empty list: a
    public tree's list must reserve something."""
    globs = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            _reserved_glob(line)
            globs.append(line)
    if not globs:
        raise BuildRefused("RESERVED_PATHS lists no reserved glob")
    return globs


def _segments_match(path_segs, glob_segs):
    """Whether ``path_segs`` match ``glob_segs`` (both lists of segments).

    A ``**`` with segments after it matches zero or more non-empty
    segments (the hosted ``(?:[^/]+/)*``); a final ``**`` matches the rest
    of the path, at least one segment of any content (``.*`` after the
    ``/``). Any other glob segment matches exactly one path segment, ``*``
    standing for any run of characters (fnmatchcase: the grammar leaves
    ``*`` as its only special character)."""
    import fnmatch
    if not glob_segs:
        return not path_segs
    head, rest = glob_segs[0], glob_segs[1:]
    if head == "**":
        if not rest:
            return bool(path_segs)
        for i in range(len(path_segs) + 1):
            if i and not path_segs[i - 1]:
                break
            if _segments_match(path_segs[i:], rest):
                return True
        return False
    return (bool(path_segs) and fnmatch.fnmatchcase(path_segs[0], head)
            and _segments_match(path_segs[1:], rest))


def reserved_matching(path, globs):
    """The members of ``globs`` (RESERVED_PATHS lines) that match ``path``
    (``/``-separated, relative to the tree's root)."""
    path_segs = path.split("/")
    return [g for g in globs if _segments_match(path_segs, _reserved_glob(g).split("/"))]


def public_reserved_globs(source_root):
    """The public tree's RESERVED_PATHS, parsed by setup.py itself
    (parse_reserved). Raises BuildRefused when it is missing, not a regular
    file, too large, not UTF-8, empty or invalid: every public tree ships
    it (an export copies it, the sdist build adds it), and the public path
    checks every member it ships against it (refuse_reserved)."""
    path = os.path.join(source_root, "RESERVED_PATHS")
    if _disk_kind(path) != "file":
        raise BuildRefused(
            f"{source_root} carries {PUBLIC_EXPORT_MARKER} but no RESERVED_PATHS as a "
            "regular file, which every public tree ships; build from a tree "
            "ci.sync.export_tree wrote, a clone of the public repository, or "
            "their sdist")
    with open(path, "rb") as f:
        data = f.read(_RESERVED_MAX_BYTES + 1)
    if len(data) > _RESERVED_MAX_BYTES:
        raise BuildRefused(f"{path} is larger than {_RESERVED_MAX_BYTES} bytes")
    try:
        return parse_reserved(data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise BuildRefused(f"{path} is not UTF-8") from exc
    except BuildRefused as exc:
        raise BuildRefused(f"{source_root}: {exc}") from exc


def refuse_reserved(source_root, rels, what):
    """Refuse when any member of ``rels`` is reserved by the public tree's
    RESERVED_PATHS: a reserved path is internal-only, so no public tree
    legitimately ships one, whatever its manifest or git says."""
    globs = public_reserved_globs(source_root)
    hits = [f"{rel} ({', '.join(m)})" for rel in sorted(set(rels))
            if (m := reserved_matching(rel, globs))]
    if hits:
        raise BuildRefused(
            f"{what} of the public tree {source_root} that its RESERVED_PATHS "
            f"reserves for the internal edition: {', '.join(hits[:20])}"
            + (f" (+{len(hits) - 20} more)" if len(hits) > 20 else ""))


#: The line that starts the manifest in PUBLIC_EXPORT_MARKER. After it, one
#: ``<sha256>  <path>`` line per file of the tree (the marker excluded),
#: sorted by path. Only write_public_marker (the sdist build) writes it; the
#: marker the export tracks has none.
MANIFEST_HEADER = "# manifest: sha256 and path of every file in this tree\n"


def _sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def public_marker_text(source_root, rels):
    """PUBLIC_EXPORT_MARKER's content for a tree holding ``rels``: the marker
    text, then the manifest of their sha256 sums."""
    lines = "".join(f"{_sha256(os.path.join(source_root, *rel.split('/')))}  {rel}\n"
                    for rel in sorted(set(rels)) if rel != PUBLIC_EXPORT_MARKER)
    return PUBLIC_EXPORT_MARKER_TEXT + MANIFEST_HEADER + lines


def write_public_marker(source_root, rels):
    """Write PUBLIC_EXPORT_MARKER with the manifest of ``rels`` into
    ``source_root``: the sdist's marker (sdist.make_release_tree), the one
    manifest a public tree with no .git builds from. Unlinks first: a
    release tree may hard-link a source file of that name (the constant
    marker a public clone tracks), which must never be written."""
    text = public_marker_text(source_root, rels)
    marker = os.path.join(source_root, PUBLIC_EXPORT_MARKER)
    if os.path.lexists(marker):
        os.unlink(marker)
    with open(marker, "w", encoding="utf-8") as f:
        f.write(text)


def read_manifest(source_root):
    """``{path: sha256}`` from the tree's PUBLIC_EXPORT_MARKER.

    Raises BuildRefused when the marker has no manifest or a malformed line:
    a hand-made marker (``touch .nm-public-export``) and the constant marker
    the export tracks list nothing, so the public path, which ships only
    listed files, refuses them.
    """
    with open(os.path.join(source_root, PUBLIC_EXPORT_MARKER), encoding="utf-8") as f:
        text = f.read()
    head, sep, body = text.partition(MANIFEST_HEADER)
    if not sep:
        raise BuildRefused(
            f"{source_root}/{PUBLIC_EXPORT_MARKER} holds no manifest of the files the "
            "tree may ship, and the tree has no .git to ask; build from a git "
            "clone of the repository (or a tree ci.sync.export_tree wrote, with "
            "its .git), or from its sdist")
    manifest = {}
    for n, line in enumerate(body.splitlines(), 1):
        sha, sep, rel = line.partition("  ")
        if not sep or len(sha) != 64 or not rel or rel in manifest:
            raise BuildRefused(
                f"{source_root}/{PUBLIC_EXPORT_MARKER}: manifest line {n} is malformed")
        manifest[rel] = sha
    if not manifest:
        raise BuildRefused(f"{source_root}/{PUBLIC_EXPORT_MARKER}: the manifest is empty")
    return manifest


def verify_manifest(source_root, rels, what):
    """Refuse unless every member of ``rels`` (``/``-separated, relative to
    ``source_root``) is a regular file listed in the tree's manifest with
    the sha256 the manifest gives. ``what`` names the members in the error."""
    manifest = read_manifest(source_root)
    unlisted, changed = [], []
    for rel in sorted(set(rels)):
        path = os.path.join(source_root, *rel.split("/"))
        if rel not in manifest:
            unlisted.append(rel)
        elif _disk_kind(path) != "file" or _sha256(path) != manifest[rel]:
            changed.append(rel)
    if unlisted or changed:
        parts = []
        if unlisted:
            parts.append(f"not in the manifest: {', '.join(unlisted[:20])}"
                         + (f" (+{len(unlisted) - 20} more)" if len(unlisted) > 20 else ""))
        if changed:
            parts.append(f"bytes differ from the manifest: {', '.join(changed[:20])}"
                         + (f" (+{len(changed) - 20} more)" if len(changed) > 20 else ""))
        raise BuildRefused(
            f"{what} of the public tree {source_root} that its "
            f"{PUBLIC_EXPORT_MARKER} manifest does not cover ({'; '.join(parts)}); "
            "the public path ships only the files the export wrote")


#: The project's name (pyproject.toml), normalised as PEP 503 does.
PROJECT_NAME = "neptune-memory"


def _normalised_name(name):
    out = []
    for ch in name.strip().lower():
        if ch in "-_.":
            if not out or out[-1] != "-":
                out.append("-")
        else:
            out.append(ch)
    return "".join(out)


def is_sdist_tree(source_root):
    """True for an unpacked sdist of this project: no .git, PKG-INFO and
    PUBLIC_EXPORT_MARKER at its root as regular files
    (sdist.make_release_tree writes both), PKG-INFO's ``Name`` is
    PROJECT_NAME, and the marker's manifest lists PKG-INFO with its bytes.
    A junk or hand-written PKG-INFO is not one."""
    pkg_info = os.path.join(source_root, "PKG-INFO")
    if (os.path.lexists(os.path.join(source_root, ".git"))
            or _disk_kind(pkg_info) != "file"
            or _disk_kind(os.path.join(source_root, PUBLIC_EXPORT_MARKER)) != "file"):
        return False
    with open(pkg_info, "rb") as f:
        head = f.read(1 << 16).decode("utf-8", "replace")
    names = [line.partition(":")[2] for line in head.splitlines()
             if line.lower().startswith("name:")]
    if len(names) != 1 or _normalised_name(names[0]) != PROJECT_NAME:
        return False
    try:
        manifest = read_manifest(source_root)
    except BuildRefused:
        return False
    return manifest.get("PKG-INFO") == _sha256(pkg_info)


def _git_run(source_root, *args):
    return subprocess.run(["git", "-C", source_root, *args],
                          capture_output=True, timeout=60)


def _git_internal_state(source_root):
    """``"internal"`` when git has anything under edition/ or ci/ in the
    index or in HEAD; ``"unborn"`` when it has neither and HEAD has no
    commit yet (a fresh ``git init``: no history to ask, so git is no
    evidence); ``"history:<commit>"`` when neither holds them but a commit
    behind HEAD did (a branch of the internal repository that deleted both);
    ``"public"`` otherwise. The index alone is not enough:
    ``git rm -r --cached edition ci`` empties it while HEAD still holds
    both. Raises BuildRefused when git fails."""
    git = functools.partial(_git_run, source_root)
    try:
        index = git("ls-files", "-z", "--", *_INTERNAL_MARKERS)
        if index.returncode != 0:
            raise subprocess.SubprocessError(index.stderr.decode(errors="replace").strip())
        if index.stdout.strip(b"\0"):
            return "internal"
        head = git("rev-parse", "--verify", "-q", "HEAD^{commit}")
        if head.returncode != 0:
            # Unborn HEAD only: anything else git says here is a failure.
            unborn = git("symbolic-ref", "-q", "HEAD")
            if unborn.returncode == 0 and git(
                    "rev-parse", "--verify", "-q", unborn.stdout.decode().strip()
            ).returncode != 0:
                return "unborn"
            raise subprocess.SubprocessError("rev-parse HEAD failed")
        if _git_head_paths(source_root, *_INTERNAL_MARKERS):
            return "internal"
        # History (T42 round 5, N1/N2): a branch of the internal repository
        # always has commits holding edition/ or ci/ behind it, whatever its
        # tip deletes; the public repository's history is export commits,
        # which never hold either. ``rev-list -1 HEAD -- edition ci`` names the
        # newest commit that touched either path, so any output means the
        # tree descends from the internal repository.
        #
        # Shallow clones: rev-list sees only the commits the clone has. A
        # shallow clone of the public repository (``--depth 1`` in CI) has no
        # such commit, so it stays in git mode and builds; refusing every
        # shallow clone would break that common case. The cost is a residual:
        # a shallow clone cut right after a commit that deletes edition/ and
        # ci/ hides the history. That takes a deliberate second step on top
        # of the deleting commit, the same class as a forged manifest
        # (manifest mode's residual); the vendoring CR is the check for both.
        touched = git("rev-list", "-1", "HEAD", "--", *_INTERNAL_MARKERS)
        if touched.returncode != 0:
            raise subprocess.SubprocessError(touched.stderr.decode(errors="replace").strip())
        if touched.stdout.strip():
            return "history:" + touched.stdout.decode().strip()
        return "public"
    except (OSError, subprocess.SubprocessError) as exc:
        raise BuildRefused(_git_failed(source_root, exc)) from exc


def _git_head_paths(source_root, *pathspecs):
    """The paths HEAD tracks under ``pathspecs``. Raises BuildRefused when
    git fails."""
    try:
        tree = _git_run(source_root, "ls-tree", "-r", "-z", "--name-only", "HEAD",
                        "--", *pathspecs)
        if tree.returncode != 0:
            raise subprocess.SubprocessError(tree.stderr.decode(errors="replace").strip())
    except (OSError, subprocess.SubprocessError) as exc:
        raise BuildRefused(_git_failed(source_root, exc)) from exc
    return {p for p in tree.stdout.decode("utf-8", "surrogateescape").split("\0") if p}


def _git_index_kinds(source_root):
    """``{path: kind}`` of every entry of the index, kind from its mode as
    _tracked reads it. Raises BuildRefused when git fails."""
    try:
        out = _git_run(source_root, "ls-files", "-s", "-z")
        if out.returncode != 0:
            raise subprocess.SubprocessError(out.stderr.decode(errors="replace").strip())
    except (OSError, subprocess.SubprocessError) as exc:
        raise BuildRefused(_git_failed(source_root, exc)) from exc
    kinds = {}
    for rec in out.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if rec:
            meta, _, rel = rec.partition("\t")
            kinds[rel] = {"120000": "symlink", "160000": "gitlink"}.get(meta.split()[0], "file")
    return kinds


def verify_tracked(source_root, rels, what):
    """GIT_MODE's member check: refuse unless every member of ``rels`` is in
    the index as a regular file and is a regular file on disk. An untracked
    file (a local scratch module, a stray output) never ships, as on the
    internal path; a tracked file edited in the work tree does, as a
    contributor's build expects."""
    kinds = _git_index_kinds(source_root)
    untracked, other = [], []
    for rel in sorted(set(rels)):
        if rel not in kinds:
            untracked.append(rel)
        elif kinds[rel] != "file" or _disk_kind(
                os.path.join(source_root, *rel.split("/"))) != "file":
            other.append(rel)
    if untracked or other:
        parts = []
        if untracked:
            parts.append(f"not tracked by git: {', '.join(untracked[:20])}"
                         + (f" (+{len(untracked) - 20} more)" if len(untracked) > 20 else ""))
        if other:
            parts.append(f"not a regular file: {', '.join(other[:20])}")
        raise BuildRefused(
            f"{what} of the public checkout {source_root} that git does not "
            f"track as regular files ({'; '.join(parts)}); commit or remove them")


def verify_public(source_root, rels, what):
    """The public path's member check: no member is reserved by the tree's
    RESERVED_PATHS (refuse_reserved), and each is backed by the evidence
    public_mode names, the manifest (verify_manifest) or git
    (verify_tracked)."""
    refuse_reserved(source_root, rels, what)
    if public_mode(source_root) == GIT_MODE:
        verify_tracked(source_root, rels, what)
    else:
        verify_manifest(source_root, rels, what)


def _load_classifier(source_root):
    """``(paths, od_params)``: ci/sync/paths.py and ci/sync/od_params.py of
    ``source_root``, the classifier the export itself runs.

    They are imported from ``source_root`` only (a module of that name
    loaded from anywhere else refuses the build), and sys.path and
    sys.modules are left as they were. Raises BuildRefused when an input is
    missing or does not load: an internal tree that cannot be classified
    does not build.
    """
    missing = [rel for rel in _INTERNAL_INPUTS
               if not os.path.isfile(os.path.join(source_root, *rel.split("/")))]
    if missing:
        raise BuildRefused(
            f"{source_root} is an internal-edition tree (it has edition/ or "
            f"ci/) but {', '.join(missing)} is missing, so its files cannot "
            "be classified; build from a complete checkout or from the "
            "public export")
    import importlib
    saved = {n: sys.modules.pop(n) for n in _CLASSIFIER_MODULES
             if n in sys.modules}
    sys.path.insert(0, source_root)
    try:
        paths = importlib.import_module("ci.sync.paths")
        od_params = importlib.import_module("ci.sync.od_params")
    except Exception as exc:  # noqa: BLE001 - any failure refuses the build
        raise BuildRefused(
            f"the path classifier in {source_root}/ci/sync does not load: "
            f"{type(exc).__name__}: {exc}") from exc
    finally:
        if sys.path and sys.path[0] == source_root:
            del sys.path[0]
        for n in _CLASSIFIER_MODULES:
            sys.modules.pop(n, None)
        sys.modules.update(saved)
    want = os.path.realpath(os.path.join(source_root, "ci", "sync")) + os.sep
    for mod in (paths, od_params):
        if not os.path.realpath(mod.__file__).startswith(want):
            raise BuildRefused(
                f"{mod.__name__} loaded from {mod.__file__}, not from {want}")
    return paths, od_params


def _classify(source_root, tops=None):
    """Classify the tree at ``source_root`` (only entries under ``tops``
    when given) with the canonical classifier and the export's effective
    globs and OD values (NM_OD_*, default internal).

    Returns ``(entries, report, reserved)``: the ``{path: kind}`` listing,
    the classifier's Report and a predicate for RESERVED_PATHS matches.
    Raises BuildRefused when the classifier, a list or git cannot be used.
    """
    paths, od_params = _load_classifier(source_root)
    try:
        values = od_params.resolve(od_params.from_env())
        internal, public = paths.effective_globs(source_root, values)
        reserved = paths.load_globs(os.path.join(source_root, "RESERVED_PATHS"))
    except (paths.GlobSyntaxError, OSError, ValueError) as exc:
        raise BuildRefused(f"cannot read the path lists: {exc}") from exc
    use_git = os.path.lexists(os.path.join(source_root, ".git"))
    # A .git that git cannot read is a failure, never "not a checkout": the
    # walk would list untracked and ignored files too.
    if use_git and not paths._is_git_toplevel(source_root):
        raise BuildRefused(_git_failed(source_root, "rev-parse --show-toplevel failed"))
    try:
        listed = paths.tree_entries(source_root, use_git)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BuildRefused(_git_failed(source_root, exc)) from exc
    entries = {p: k for p, k in listed.items()
               if tops is None or p.split("/")[0] in tops}
    report = paths.classify(entries, internal, public, root=source_root)
    return entries, report, lambda p: bool(paths.matching(p, reserved))


def _internal_shipped(source_root):
    """The files of SHIPPED_DIRS that the canonical classifier calls public.

    Raises BuildRefused on anything the export would also refuse (an
    unclassified path, a collision, a non-regular entry, a strip marker),
    on a RESERVED_PATHS match among them, and on an empty result.
    """
    entries, report, is_reserved = _classify(source_root, SHIPPED_DIRS)
    links = sorted(f"{p} ({k})" for p, k in entries.items() if k != "file")
    if links:
        raise BuildRefused(
            "only regular files ship in neptune_memory/_files/; replace or "
            "remove these entries: " + ", ".join(links))
    if not report.ok:
        raise BuildRefused(
            "the files to ship do not classify cleanly (the export would "
            "refuse them too):\n" + report.format())
    hits = [p for p in report.public if is_reserved(p)]
    if hits:
        raise BuildRefused(
            "classified public but reserved by RESERVED_PATHS: " + ", ".join(hits))
    return sorted(report.public)


def sdist_members(source_root, files, egg_info_dir):
    """The members of ``files`` (setuptools' sdist file list, relative to
    the current directory) an sdist built from ``source_root`` may carry.

    In a public export every member stays. In the internal edition's tree a
    member stays only when the canonical classifier calls it public (a
    regular file, no strip marker, not in RESERVED_PATHS) or it is one of
    the files egg_info writes into ``egg_info_dir`` (_EGG_INFO_FILES; a
    symlink there refuses the build); everything else is dropped:
    setuptools adds test/test*.py and every package module by default,
    whatever the edition lists say. Raises BuildRefused like shipped_files.

    On both paths the egg-info members are filtered the same way: only
    _EGG_INFO_FILES stay, and a symlink there refuses the build.
    """
    public_tree = is_public_export(source_root)
    if not public_tree:
        entries, report, is_reserved = _classify(source_root)
        strips = {m.path for m in report.strip_markers}
        public = {p for p in report.public
                  if entries.get(p) == "file" and p not in strips and not is_reserved(p)}
    ei = os.path.relpath(os.path.abspath(egg_info_dir), source_root)
    _check_egg_info(os.path.join(source_root, ei))
    keep = []
    for f in files:
        rel = os.path.relpath(os.path.abspath(f), source_root)
        if os.path.dirname(rel) == ei:
            # Only what egg_info writes: the directory is gitignored and
            # survives between builds, so anything else in it is a stray.
            if os.path.basename(rel) in _EGG_INFO_FILES:
                keep.append(f)
        elif public_tree or rel.replace(os.sep, "/") in public:
            keep.append(f)
    if public_tree:
        # The public path ships only what the export (or the sdist build)
        # listed; PKG-INFO at an sdist's root (is_sdist_tree checked it) is
        # rewritten by the build, and the marker is written into the release
        # tree afresh.
        listed = [os.path.relpath(os.path.abspath(f), source_root).replace(os.sep, "/")
                  for f in keep]
        skip = {PUBLIC_EXPORT_MARKER} | ({"PKG-INFO"} if is_sdist_tree(source_root) else set())
        verify_public(source_root,
                      [r for r in listed if os.path.dirname(r) != ei.replace(os.sep, "/")
                       and r not in skip],
                      "sdist members")
    return keep


def public_build_modules(source_root, build_lib):
    """Verify (verify_public) every file build_py put in ``build_lib``
    (package modules and data): not reserved, and tracked by git or listed
    in the manifest with its source bytes matching. _files/ and _build_stamp.json, which this setup.py writes
    afterwards, are left out. No-op for the internal tree."""
    if not is_public_export(source_root):
        return
    # check_build_lib (run first) holds each shipped copy to its source's
    # bytes, so verifying the source verifies what ships.
    verify_public(source_root, _build_lib_rels(build_lib), "package files")


def _build_lib_rels(build_lib):
    """The files build_py leaves in ``build_lib`` that this setup.py checks:
    all but bytecode and what it writes itself afterwards (_files/,
    _build_stamp.json)."""
    rels = []
    for d, dirs, names in os.walk(build_lib):
        dirs[:] = [x for x in dirs if x != "__pycache__"]
        for n in names:
            rel = os.path.relpath(os.path.join(d, n), build_lib).replace(os.sep, "/")
            if (rel.startswith(FILES_DIR.replace(os.sep, "/") + "/")
                    or rel == "neptune_memory/_build_stamp.json"
                    or rel.endswith((".pyc", ".pyo"))):
                continue
            rels.append(rel)
    return rels


def check_build_lib(source_root, build_lib):
    """Refuse unless every file in ``build_lib`` (as _build_lib_rels lists
    them) has a regular source file at the same path with the same bytes.

    The source checks (verify_public, the classifier) look at the source
    tree, but the wheel is made from build_lib, which survives between
    builds: a copy with no source left (a deleted or a planted module) would
    ship. build_py runs with force set, so a copy whose source still exists
    is fresh; this check catches the rest. Runs on both paths."""
    orphans, changed = [], []
    for rel in sorted(_build_lib_rels(build_lib)):
        src = os.path.join(source_root, *rel.split("/"))
        built = os.path.join(build_lib, *rel.split("/"))
        if _disk_kind(src) != "file":
            orphans.append(rel)
        elif _disk_kind(built) != "file" or _sha256(built) != _sha256(src):
            changed.append(rel)
    if orphans or changed:
        parts = []
        if orphans:
            parts.append(f"no source file: {', '.join(orphans[:20])}")
        if changed:
            parts.append(f"bytes differ from the source: {', '.join(changed[:20])}")
        raise BuildRefused(
            f"{build_lib} holds files the source tree does not ({'; '.join(parts)}); "
            "remove the stale build directory and rebuild")


def filtered_egg_info(egg_info_dir, dest):
    """Copy the _EGG_INFO_FILES of ``egg_info_dir`` into ``dest`` (a new
    directory) and return ``dest``: what the wheel's .dist-info is made from.

    setuptools' bdist_wheel copies every top-level file of the egg-info
    directory, following symlinks; the directory is gitignored and survives
    between builds, so a stray file left there would ship. Raises
    BuildRefused on a symlink anywhere in ``egg_info_dir`` (_check_egg_info).
    """
    _check_egg_info(egg_info_dir)
    os.makedirs(dest)
    for name in sorted(os.listdir(egg_info_dir)):
        src = os.path.join(egg_info_dir, name)
        if name in _EGG_INFO_FILES and _disk_kind(src) == "file":
            shutil.copy2(src, os.path.join(dest, name), follow_symlinks=False)
    return dest


#: The files setuptools' egg_info command writes into *.egg-info/.
_EGG_INFO_FILES = frozenset((
    "PKG-INFO", "SOURCES.txt", "top_level.txt", "dependency_links.txt",
    "entry_points.txt", "requires.txt", "not-zip-safe"))


def _check_egg_info(path):
    """Refuse a symlink anywhere in the egg-info directory, the directory
    itself included: the sdist release tree would carry its target's bytes."""
    if os.path.islink(path):
        raise BuildRefused(f"{path} is a symlink; remove it and rebuild")
    links = []
    for d, dirs, names in os.walk(path):
        for n in dirs + names:
            if os.path.islink(os.path.join(d, n)):
                links.append(os.path.relpath(os.path.join(d, n), path))
    if links:
        raise BuildRefused(
            f"{path} holds symlinks ({', '.join(sorted(links))}); only regular "
            "files egg_info writes ship, so remove them and rebuild")


def check_license_files(source_root, rels):
    """Refuse unless every license-files entry (``rels``, relative to
    ``source_root``, as setuptools resolves them) is a regular file, and,
    on the public path, passes verify_public. setuptools copies them into
    the wheel's dist-info/licenses/ and the sdist following symlinks, so a
    symlinked LICENSE would ship its target's bytes. Runs on both paths."""
    rels = [os.path.relpath(os.path.join(source_root, r), source_root).replace(os.sep, "/")
            for r in rels]
    bad = [f"{r} ({_disk_kind(os.path.join(source_root, *r.split('/'))) or 'missing'})"
           for r in rels if _disk_kind(os.path.join(source_root, *r.split("/"))) != "file"]
    if bad:
        raise BuildRefused(
            "license-files must be regular files (a symlink ships its target's "
            f"bytes in dist-info/licenses/): {', '.join(bad)}; replace them and rebuild")
    if rels and is_public_export(source_root):
        verify_public(source_root, rels, "license files")


def _git_failed(source_root, why):
    return (f"{source_root} has a .git but git cannot list its files ({why}); "
            "fix git (safe.directory, GIT_DIR, the git binary) or build from a "
            "tree with no .git, such as an export")


def _tracked(source_root):
    """``{path: kind}`` of the tracked entries under SHIPPED_DIRS, or None
    when there is no .git at all (an sdist or an export), where every entry
    present ships. Raises BuildRefused when there is a .git and git fails. ``kind`` comes from the index mode (120000 is a
    symlink, 160000 a gitlink), as ci/sync/paths.py reads it."""
    if not os.path.lexists(os.path.join(source_root, ".git")):
        return None
    try:
        out = subprocess.run(
            ["git", "-C", source_root, "ls-files", "-s", "-z", "--",
             *SHIPPED_DIRS],
            capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        # Never fall back to walking the disk: it would ship untracked and
        # ignored files (.env files, local credentials, stray output).
        raise BuildRefused(_git_failed(source_root, exc)) from exc
    entries = {}
    for rec in out.decode("utf-8", "surrogateescape").split("\0"):
        if not rec:
            continue
        meta, _, rel = rec.partition("\t")
        mode = meta.split()[0]
        entries[rel] = {"120000": "symlink", "160000": "gitlink"}.get(mode, "file")
    return entries


def _walked(source_root):
    """``{path: kind}`` of every entry under SHIPPED_DIRS on disk. A link to
    a directory is listed, never followed."""
    entries = {}
    for top in SHIPPED_DIRS:
        for d, dirs, files in os.walk(os.path.join(source_root, top)):
            keep = []
            for x in sorted(dirs):
                if x == "__pycache__":
                    continue
                if os.path.islink(os.path.join(d, x)):
                    entries[os.path.relpath(os.path.join(d, x), source_root)
                            .replace(os.sep, "/")] = "symlink"
                else:
                    keep.append(x)
            dirs[:] = keep
            for f in files:
                entries[os.path.relpath(os.path.join(d, f), source_root)
                        .replace(os.sep, "/")] = "file"
    return entries


def _disk_kind(path):
    """``file``, ``symlink`` or ``other`` from lstat (never follows a link),
    or None when the entry is gone (deleted in the work tree)."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        return "symlink"
    return "file" if stat.S_ISREG(mode) else "other"


def shipped_files(source_root):
    """Relative paths (``/``-separated) of the files the package ships under
    _files/.

    An internal-edition tree ships what the canonical classifier
    (ci/sync/paths.py) calls public, so the build and the export cannot
    disagree (_internal_shipped). A genuine public export (is_public_export)
    holds no internal file, so its files are not classified: its tracked
    regular files of SHIPPED_DIRS ship, or every regular file present when
    there is no git (an sdist), minus build output; each must pass verify_public: not reserved by the tree's
    RESERVED_PATHS, which setup.py reads itself (it never runs a matcher the
    tree supplies, such as .github/scripts/reserved_paths.py), and tracked
    by git (git mode) or in the manifest with matching bytes (manifest
    mode). A forged manifest is one shell pipeline away, so it guards
    against stray and modified files, not against a hand-made tree.

    What refuses a copy of the internal tree, and what does not:
    RESERVED_PATHS is partial by design (ci/sync/gen_reserved_paths.py
    withholds internal names, such as neptune_memory/bootstrap_engine/** and
    the internal credential helper, from every public file), so the check
    refuses only the *published* reserved paths. In git mode the history
    check in _git_internal_state refuses a branch of the internal
    repository. Manifest mode has no such signal: a deliberately forged
    manifest over a hand-made archive (edition/ and ci/ removed, the
    published reserved files removed, RESERVED_PATHS kept) ships the
    withheld internal files. That residual is the vendoring CR's to catch
    (design 5.7.2), not this build's.

    Raises BuildRefused when any candidate is not a regular file: a symlink
    (to a file or a directory), a gitlink or anything else. A link's name
    says nothing about the bytes it carries, so ci/sync/paths.py never
    classifies one as public (its rule 5), and the copy step never follows
    one.
    """
    if not is_public_export(source_root):
        return _internal_shipped(source_root)
    entries = _tracked(source_root)
    if entries is None:
        entries = _walked(source_root)
    keep, refused = [], []
    for rel in sorted(entries):
        parts = rel.split("/")
        if "__pycache__" in parts or rel.endswith((".pyc", ".pyo")):
            continue
        kind = entries[rel]
        if kind == "file":
            kind = _disk_kind(os.path.join(source_root, *parts))
            if kind is None:
                continue
        if kind != "file":
            refused.append(f"{rel} ({kind})")
            continue
        keep.append(rel)
    if refused:
        raise BuildRefused(
            "only regular files ship in neptune_memory/_files/; replace or "
            "remove these entries: " + ", ".join(refused))
    verify_public(source_root, keep, "files for neptune_memory/_files/")
    return keep


def copy_shipped(source_root, dest_dir):
    """Copy shipped_files(source_root) into dest_dir, keeping their modes.

    Returns the copied relative paths.
    """
    rels = shipped_files(source_root)
    for rel in rels:
        out = os.path.join(dest_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(out), exist_ok=True)
        # Never follow a link: shipped_files refused every link it saw, and a
        # link swapped in since then is copied as a link, not as its target.
        shutil.copy2(os.path.join(source_root, *rel.split("/")), out,
                     follow_symlinks=False)
    return rels


def _copy_or_exit(source_root, dest_dir):
    """copy_shipped, ending the build with the reason when it is refused."""
    try:
        return copy_shipped(source_root, dest_dir)
    except BuildRefused as exc:
        sys.exit(f"neptune-memory build refused: {exc}")


def _main():
    # setuptools is imported here, not at module level, so rewrite_edition can
    # be imported and tested without setuptools installed.
    from setuptools import setup
    from setuptools.command.bdist_wheel import bdist_wheel as _bdist_wheel
    from setuptools.command.build_py import build_py as _build_py
    from setuptools.command.egg_info import egg_info as _egg_info
    from setuptools.command.sdist import sdist as _sdist

    source_root = os.path.dirname(os.path.abspath(__file__))

    class egg_info(_egg_info):
        """egg_info that refuses a symlink in the egg-info directory before
        it writes there (a write would follow the link) and after, so no
        later step (install_egg_info copies the directory following links)
        reads a link's target. Every build, wheel or sdist, runs it."""

        def run(self):
            try:
                check_license_files(source_root,
                                    self.distribution.metadata.license_files or [])
                if os.path.lexists(self.egg_info):
                    _check_egg_info(self.egg_info)
                super().run()
                _check_egg_info(self.egg_info)
            except BuildRefused as exc:
                sys.exit(f"neptune-memory build refused: {exc}")

    class bdist_wheel(_bdist_wheel):
        """bdist_wheel whose .dist-info is made only from the files egg_info
        writes (filtered_egg_info), on both paths."""

        def egg2dist(self, egginfo_path, distinfo_path):
            import tempfile
            with tempfile.TemporaryDirectory(prefix="nm-egg-info-") as tmp:
                try:
                    clean = filtered_egg_info(
                        egginfo_path, os.path.join(tmp, os.path.basename(egginfo_path)))
                except BuildRefused as exc:
                    sys.exit(f"neptune-memory build refused: {exc}")
                super().egg2dist(clean, distinfo_path)
            # super() removed the filtered copy it was given; remove the
            # original too, as it would have, so it is not archived.
            if os.path.isdir(egginfo_path) and not os.path.islink(egginfo_path):
                shutil.rmtree(egginfo_path)
            elif os.path.lexists(egginfo_path):
                os.unlink(egginfo_path)

    class sdist(_sdist):
        """sdist that carries the shipped scripts, so a wheel built from it
        ships them too, and, built from the internal tree, nothing the
        canonical classifier does not call public (sdist_members)."""

        def make_distribution(self):
            ei = self.get_finalized_command("egg_info")
            try:
                keep = sdist_members(source_root, self.filelist.files, ei.egg_info)
            except BuildRefused as exc:
                sys.exit(f"neptune-memory build refused: {exc}")
            if keep != self.filelist.files:
                self.filelist.files = keep
                # SOURCES.txt was written before this filter: list only what
                # the sdist carries, so it names no internal path either.
                manifest = os.path.join(ei.egg_info, "SOURCES.txt")
                with open(manifest, "w", encoding="utf-8") as f:
                    f.write("".join(p.replace(os.sep, "/") + "\n" for p in keep))
            super().make_distribution()

        def make_release_tree(self, base_dir, files):
            super().make_release_tree(base_dir, files)
            _copy_or_exit(source_root, base_dir)
            # RESERVED_PATHS goes with the sdist, so a build from it checks
            # its members like any public tree (refuse_reserved). Both
            # paths require it as a regular file before this runs.
            listing = os.path.join(source_root, "RESERVED_PATHS")
            if _disk_kind(listing) != "file":
                sys.exit(f"neptune-memory build refused: {listing} is not a regular file")
            dest = os.path.join(base_dir, "RESERVED_PATHS")
            if os.path.lexists(dest):
                os.unlink(dest)
            shutil.copy2(listing, dest, follow_symlinks=False)
            # Every member is public (sdist_members), so a wheel built from
            # this sdist takes the public path; is_public_export requires the
            # marker for that, with the manifest of the release tree's files
            # (write_public_marker unlinks a hard-linked source file first).
            rels = []
            for d, _dirs, names in os.walk(base_dir):
                for n in names:
                    if _disk_kind(os.path.join(d, n)) == "file":
                        rels.append(os.path.relpath(os.path.join(d, n), base_dir)
                                    .replace(os.sep, "/"))
            write_public_marker(base_dir, rels)

    class build_py(_build_py):
        """build_py that stamps the build edition into the built package."""

        def run(self):
            value = requested_edition()
            # Editable installs run build_py with editable_mode set and then
            # import from the source tree, whose EDITION is always "oss".
            if value not in (None, "oss") and getattr(
                    self, "editable_mode", False):
                sys.exit(
                    f"NEPTUNE_MEMORY_BUILD_EDITION={value} cannot be applied "
                    "to an editable install (pip install -e, uv sync): it "
                    "imports neptune_memory/edition.py from the source tree, "
                    "which is always \"oss\". Build a wheel instead "
                    "(pip wheel . / python -m build).")
            if not getattr(self, "editable_mode", False):
                # build/lib survives between builds and build_py skips a
                # copy that is newer than its source: copy every file again,
                # so what ships is what the source holds now.
                self.force = True
            super().run()
            if not getattr(self, "editable_mode", False):
                # On the public path every module and data file built must
                # be one the export listed (kiroom.py in a hand-made tree is
                # not); an editable install ships no copy.
                try:
                    check_build_lib(source_root, self.build_lib)
                    public_build_modules(source_root, self.build_lib)
                except BuildRefused as exc:
                    sys.exit(f"neptune-memory build refused: {exc}")
                # An editable install reads git live from the source tree.
                stamp_build(self.build_lib, source_root)
                # An editable install runs the scripts from the checkout
                # (console_scripts.files_root), so only a built copy ships them.
                files = os.path.join(self.build_lib, FILES_DIR)
                shutil.rmtree(files, ignore_errors=True)
                _copy_or_exit(source_root, files)
            if value is None:
                return
            target = os.path.join(self.build_lib, "neptune_memory",
                                  "edition.py")
            if not os.path.exists(target):
                sys.exit(f"NEPTUNE_MEMORY_BUILD_EDITION={value}: build_py "
                         f"produced no {target} to stamp")
            rewrite_edition(target)

    setup(cmdclass={"build_py": build_py, "sdist": sdist, "egg_info": egg_info,
                    "bdist_wheel": bdist_wheel})


if __name__ == "__main__":
    _main()
